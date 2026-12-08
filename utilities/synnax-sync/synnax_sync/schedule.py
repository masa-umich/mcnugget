"""Track scheduled backups and calculate their catch-up windows."""

import hashlib
import json
import sys
from calendar import monthrange
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

import synnax as sy
from filelock import FileLock

MAX_SCHEDULED_LOOKBACK_MONTHS = 3
DEFAULT_LOOKBACK = 24 * sy.TimeSpan.HOUR
DEFAULT_STATE_DIR = Path(".synnax-sync-state")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
NANOSECONDS_PER_SECOND = 1_000_000_000


@contextmanager
def scheduled_window(
    directory: Path,
    source: dict,
    destination: dict,
    channels: list[str] | None,
    end: int,
    *,
    dry_run: bool,
) -> Iterator[tuple[int, int]]:
    checkpoint = _state_path(directory, source, destination, channels)
    if dry_run:
        yield _scheduled_start(checkpoint, end), end
        return

    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    # Serialize all channel selections that write to this route.
    route_lock = _state_path(directory, source, destination, None).with_suffix(".lock")
    with FileLock(route_lock, timeout=0):
        end = int(sy.TimeStamp.now())
        yield _scheduled_start(checkpoint, end), end
        _save_checkpoint(checkpoint, end)


def _state_path(
    directory: Path, source: dict, destination: dict, channels: list[str] | None
) -> Path:
    # Keep schedules for different endpoint pairs and channel selections independent.
    fields = ("host", "port", "username", "secure")
    route = [
        [endpoint[field] for field in fields] for endpoint in (source, destination)
    ]
    selection = sorted(set(channels)) if channels is not None else None
    key = hashlib.sha256(json.dumps([route, selection]).encode()).hexdigest()
    return directory / f"{key}.checkpoint"


def _lookback_limit(end: int) -> int:
    seconds, nanoseconds = divmod(end, NANOSECONDS_PER_SECOND)
    date = EPOCH + timedelta(seconds=seconds)
    year, month = divmod(
        date.year * 12 + date.month - 1 - MAX_SCHEDULED_LOOKBACK_MONTHS, 12
    )
    month += 1
    earlier = date.replace(
        year=year, month=month, day=min(date.day, monthrange(year, month)[1])
    )
    return (
        (earlier - EPOCH) // timedelta(seconds=1)
    ) * NANOSECONDS_PER_SECOND + nanoseconds


def _read_checkpoint(state_path: Path) -> int | None:
    try:
        return int(state_path.read_text(encoding="ascii"))
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f"Invalid backup checkpoint in {state_path}") from exc


def _scheduled_start(state_path: Path, end: int) -> int:
    default_start = end - int(DEFAULT_LOOKBACK)
    previous_end = _read_checkpoint(state_path)
    if previous_end is None:
        return default_start
    limit = _lookback_limit(end)
    if previous_end < limit:
        print(
            f"Checkpoint is older than the {MAX_SCHEDULED_LOOKBACK_MONTHS}-month "
            "catch-up limit. Use an explicit time range for older data.",
            file=sys.stderr,
        )
    return max(limit, min(previous_end, default_start))


def _save_checkpoint(state_path: Path, end: int) -> None:
    previous_end = _read_checkpoint(state_path)
    if previous_end is not None and previous_end >= end:
        return

    pending = None
    try:
        with NamedTemporaryFile(
            mode="w", dir=state_path.parent, encoding="ascii", delete=False
        ) as file:
            pending = Path(file.name)
            file.write(f"{end}\n")
        pending.replace(state_path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
