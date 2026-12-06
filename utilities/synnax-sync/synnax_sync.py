#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "filelock>=3,<4",
#     "numpy>=2,<3",
#     "python-dotenv>=1,<2",
#     "synnax>=0.49,<0.50",
#     "tqdm>=4.67,<5",
# ]
# ///

"""Copy stored Synnax samples between clusters."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from calendar import monthrange
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from getpass import getpass
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

import numpy as np
import synnax as sy
from dotenv import dotenv_values
from filelock import FileLock, Timeout
from synnax.framer.writer import WriterMode
from tqdm import tqdm

DEFAULT_CHUNK_SIZE = 100_000
MAX_SCHEDULED_LOOKBACK_MONTHS = 3
DEFAULT_LOOKBACK = 24 * sy.TimeSpan.HOUR
DEFAULT_STATE_DIR = Path(".synnax-sync-state")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
NANOSECONDS_PER_SECOND = 1_000_000_000


@dataclass
class SyncResult:
    channels: int = 0
    samples_written: int = 0
    bytes_written: int = 0


@dataclass(frozen=True)
class PlannedChannel:
    source: sy.Channel
    destination: sy.Channel | None
    index_name: str | None


def _can_copy(channel: sy.Channel) -> bool:
    # In Synnax 0.49 the Core's own node metrics are stored but aren't marked internal.
    return (
        not channel.internal
        and not channel.virtual
        and not channel.expression
        and not re.fullmatch(r"sy_node_\d+_metrics_.*", channel.name)
    )


def _plan_channels(
    source: sy.Synnax, destination: sy.Synnax, names: Iterable[str] | None
) -> list[PlannedChannel]:
    source_channels = source.channels.retrieve(["*"])
    source_counts = Counter(channel.name for channel in source_channels)
    selected = {
        channel.name: channel for channel in source_channels if _can_copy(channel)
    }
    if isinstance(names, str):
        names = [names]
    if names is not None:
        names = list(dict.fromkeys(names))
        unavailable = set(names) - selected.keys()
        if unavailable:
            raise ValueError(
                f"Unknown or non-archivable source channels: {', '.join(sorted(unavailable))}"
            )
        selected = {name: selected[name] for name in names}

    source_by_key = {channel.key: channel for channel in source_channels}
    index_names = {}
    for channel in list(selected.values()):
        if channel.is_index:
            continue
        index = source_by_key.get(channel.index)
        if index is None or not index.is_index or not _can_copy(index):
            raise ValueError(f"Source channel {channel.name!r} has no archivable index")
        selected[index.name] = index
        index_names[channel.name] = index.name

    destination_channels = destination.channels.retrieve(["*"])
    destination_counts = Counter(channel.name for channel in destination_channels)
    destination_by_name = {channel.name: channel for channel in destination_channels}
    ordered = sorted(
        selected.values(), key=lambda channel: (not channel.is_index, channel.name)
    )

    plan = []
    for channel in ordered:
        name = channel.name
        if source_counts[name] > 1 or destination_counts[name] > 1:
            raise ValueError(f"Channel name {name!r} is ambiguous")
        index_name = index_names.get(name)
        existing = destination_by_name.get(name)
        if existing is not None:
            index = (
                destination_by_name.get(index_name) if index_name is not None else None
            )
            _validate_channel(channel, existing, index)
        plan.append(PlannedChannel(channel, existing, index_name))
    return plan


def _prepare_channels(
    destination: sy.Synnax, plan: list[PlannedChannel]
) -> list[tuple[sy.Channel, sy.Channel]]:
    prepared = {}
    pairs = []
    for entry in plan:
        channel = entry.source
        target = entry.destination
        if target is None:
            index = prepared[entry.index_name] if entry.index_name is not None else None
            target = destination.channels.create(
                name=channel.name,
                data_type=channel.data_type,
                is_index=channel.is_index,
                index=index.key if index is not None else 0,
                retrieve_if_name_exists=True,
            )
            _validate_channel(channel, target, index)
        prepared[channel.name] = target
        pairs.append((channel, target))
    return pairs


def _validate_channel(
    source: sy.Channel, destination: sy.Channel, index: sy.Channel | None
) -> None:
    if (
        not _can_copy(destination)
        or source.data_type != destination.data_type
        or source.is_index != destination.is_index
        or (not source.is_index and (index is None or destination.index != index.key))
    ):
        raise ValueError(
            f"Destination channel {source.name!r} has incompatible metadata"
        )


def _iter_series(
    client: sy.Synnax, key: int, time_range: sy.TimeRange, chunk_size: int
) -> Iterator[sy.Series]:
    with client.open_iterator(time_range, [key], chunk_size=chunk_size) as iterator:
        for frame in iterator:
            for series in frame.series:
                if len(series):
                    yield series


def _index_parts(
    client: sy.Synnax, key: int, time_range: sy.TimeRange, chunk_size: int
) -> list[np.ndarray]:
    return [
        series.to_numpy()
        for series in _iter_series(client, key, time_range, chunk_size)
    ]


def _join_timestamps(parts: list[np.ndarray]) -> np.ndarray:
    if len(parts) == 1:
        return parts[0]
    return np.concatenate(parts) if parts else np.empty(0, dtype=np.int64)


def _series_timestamps(
    client: sy.Synnax, channel: sy.Channel, series: sy.Series, chunk_size: int
) -> np.ndarray:
    if channel.is_index:
        return series.to_numpy()
    if series.time_range is None:
        raise ValueError(f"Missing timestamps for channel {channel.name!r}")
    return _join_timestamps(
        _index_parts(client, channel.index, series.time_range, chunk_size)
    )


def _sample_view(series: sy.Series) -> np.ndarray:
    # Compare raw samples so a retry also preserves floating-point NaN payloads.
    width = len(series.data) // len(series)
    return np.frombuffer(series.data, dtype=f"V{width}")


def _missing_samples(
    destination: sy.Synnax,
    channel: sy.Channel,
    source_series: sy.Series,
    timestamps: np.ndarray,
    time_range: sy.TimeRange,
    chunk_size: int,
) -> np.ndarray:
    missing = np.ones(len(source_series), dtype=bool)
    source_samples = _sample_view(source_series)
    with closing(
        _iter_series(destination, channel.key, time_range, chunk_size)
    ) as batches:
        for existing in batches:
            existing_timestamps = _series_timestamps(
                destination, channel, existing, chunk_size
            )
            positions = np.searchsorted(timestamps, existing_timestamps)
            if (
                len(positions) != len(existing)
                or np.any(positions >= len(timestamps))
                or not np.array_equal(timestamps[positions], existing_timestamps)
            ):
                raise ValueError(
                    f"Destination timestamps conflict on channel {channel.name!r}"
                )
            if not np.array_equal(source_samples[positions], _sample_view(existing)):
                raise ValueError(
                    f"Destination samples conflict on channel {channel.name!r}"
                )
            missing[positions] = False
    return missing


def _missing_runs(
    missing: np.ndarray, index_parts: list[np.ndarray]
) -> Iterator[tuple[int, int]]:
    # A data-only writer must stay within a contiguous destination index series.
    offset = 0
    for part in index_parts:
        stop = offset + len(part)
        edges = np.flatnonzero(
            np.diff(missing[offset:stop], prepend=False, append=False)
        )
        for start, end in edges.reshape(-1, 2):
            yield offset + int(start), offset + int(end)
        offset = stop


def _copy_series(
    source: sy.Synnax,
    destination: sy.Synnax,
    source_channel: sy.Channel,
    destination_channel: sy.Channel,
    series: sy.Series,
    chunk_size: int,
) -> Iterator[tuple[int, int]]:
    timestamps = _series_timestamps(source, source_channel, series, chunk_size)
    if len(timestamps) != len(series) or np.any(timestamps[1:] <= timestamps[:-1]):
        raise ValueError(
            f"Cannot align source samples on channel {source_channel.name!r}"
        )

    time_range = sy.TimeRange(int(timestamps[0]), int(timestamps[-1]) + 1)
    missing = _missing_samples(
        destination, destination_channel, series, timestamps, time_range, chunk_size
    )
    if not np.any(missing):
        return

    if destination_channel.is_index:
        index_parts = [timestamps]
    else:
        index_parts = _index_parts(
            destination, destination_channel.index, time_range, chunk_size
        )
        if not np.array_equal(_join_timestamps(index_parts), timestamps):
            raise ValueError(
                f"Destination index conflicts on channel {destination_channel.name!r}"
            )

    sample_width = len(series.data) // len(series)
    for start, end in _missing_runs(missing, index_parts):
        data = series.data[start * sample_width : end * sample_width]
        with destination.open_writer(
            start=int(timestamps[start]),
            channels=[destination_channel.key],
            mode=WriterMode.PERSIST,
            err_on_unauthorized=True,
            strict=True,
        ) as writer:
            writer.write(
                {destination_channel.key: sy.Series(data, data_type=series.data_type)}
            )
            writer.commit()
        yield end - start, len(data)


def sync(
    source: sy.Synnax,
    destination: sy.Synnax,
    time_range: sy.TimeRange,
    channels: Iterable[str] | None = None,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    on_progress: Callable[[SyncResult], None] | None = None,
    on_start: Callable[[int], None] | None = None,
) -> SyncResult:
    """Copy samples in [start, end) using already connected Synnax clients.

    Channels are matched by name. Existing identical samples are skipped, and
    conflicting samples raise an error. Each completed write can be retried safely.
    """
    if time_range.start >= time_range.end or chunk_size <= 0:
        raise ValueError("Use a start before end and a positive chunk size")
    if source is destination:
        raise ValueError("Connect to separate source and destination clusters")
    plan = _plan_channels(source, destination, channels)
    pairs = _prepare_channels(destination, plan)
    if on_start is not None:
        on_start(len(pairs))
    result = SyncResult()
    for source_channel, destination_channel in pairs:
        with closing(
            _iter_series(source, source_channel.key, time_range, chunk_size)
        ) as batches:
            for series in batches:
                for samples, size in _copy_series(
                    source,
                    destination,
                    source_channel,
                    destination_channel,
                    series,
                    chunk_size,
                ):
                    result.samples_written += samples
                    result.bytes_written += size
                    if on_progress is not None:
                        on_progress(result)
        result.channels += 1
        if on_progress is not None:
            on_progress(result)
    return result


def _parse_timestamp(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        pass

    try:
        match = re.fullmatch(
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
            r"(?:[.,](\d{1,9}))?(?:Z|[+-]\d{2}:\d{2})",
            value,
        )
        if match is None:
            raise ValueError("Expected a full timestamp with a timezone")
        timestamp = datetime.fromisoformat(value)
        elapsed = timestamp - EPOCH
        nanoseconds = int((match[1] or "").ljust(9, "0"))
        return (elapsed // timedelta(seconds=1)) * NANOSECONDS_PER_SECOND + nanoseconds
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "Use epoch nanoseconds or an ISO 8601 timestamp with a timezone"
        ) from exc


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


def _scheduled_start(state_path: Path, end: int) -> int:
    default_start = end - int(DEFAULT_LOOKBACK)
    try:
        previous_end = int(state_path.read_text(encoding="ascii"))
    except FileNotFoundError:
        return default_start
    except ValueError as exc:
        raise ValueError(f"Invalid backup checkpoint in {state_path}") from exc
    limit = _lookback_limit(end)
    if previous_end < limit:
        print(
            f"Checkpoint is older than the {MAX_SCHEDULED_LOOKBACK_MONTHS}-month "
            "catch-up limit. Use an explicit time range for older data.",
            file=sys.stderr,
        )
    return max(limit, min(previous_end, default_start))


def _save_checkpoint(state_path: Path, end: int) -> None:
    try:
        previous_end = int(state_path.read_text(encoding="ascii"))
    except FileNotFoundError:
        previous_end = None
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


def _preview(
    source: sy.Synnax,
    destination: sy.Synnax,
    time_range: sy.TimeRange,
    channels: list[str] | None,
) -> None:
    plan = _plan_channels(source, destination, channels)
    print(f"Backup window [{time_range.start}, {time_range.end})")
    print("Channels planned for backup:")
    for entry in plan:
        action = "create" if entry.destination is None else "reuse"
        index = f"  (index: {entry.index_name})" if entry.index_name is not None else ""
        print(f"  {action:6} {entry.source.name}{index}")
    print(f"{len(plan)} channels in preview. No samples read or written.")


def _connection_options(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    side: str,
    password: str | None,
) -> dict:
    host = getattr(args, f"{side}_host")
    if not host:
        if side == "source" and not args.headless and sys.stdin.isatty():
            return {}
        parser.error(
            f"Set --{side}-host or SYNNAX_SYNC_{side.upper()}_HOST "
            "in the environment or a .env file in the working directory."
        )
    if not password:
        if args.headless or not sys.stdin.isatty():
            parser.error(
                f"Set SYNNAX_SYNC_{side.upper()}_PASSWORD for non-interactive use"
            )
        password = getpass(f"{side.capitalize()} Synnax password: ")
        if not password:
            parser.error(f"Empty password for {side}")

    return {
        "host": host,
        "port": getattr(args, f"{side}_port"),
        "username": getattr(args, f"{side}_username"),
        "password": password,
        "secure": getattr(args, f"{side}_secure"),
        # The source may recreate a channel between backups.
        "cache_channels": False,
    }


def _add_cli_arguments(
    parser: argparse.ArgumentParser, settings: dict[str, str]
) -> None:
    for side in ("source", "destination"):
        env = f"SYNNAX_SYNC_{side.upper()}"
        secure = settings.get(f"{env}_SECURE", "").lower()
        parser.add_argument(f"--{side}-host", default=settings.get(f"{env}_HOST"))
        parser.add_argument(
            f"--{side}-port", type=int, default=settings.get(f"{env}_PORT", "9090")
        )
        parser.add_argument(
            f"--{side}-username", default=settings.get(f"{env}_USERNAME", "synnax")
        )
        parser.add_argument(
            f"--{side}-secure",
            action=argparse.BooleanOptionalAction,
            default=secure in {"1", "true", "yes"},
            help=f"use TLS for the {side} connection",
        )
    parser.add_argument("--start", type=_parse_timestamp, help="inclusive start")
    parser.add_argument(
        "--end", type=_parse_timestamp, help="exclusive end (default now)"
    )
    parser.add_argument(
        "--channel", action="append", help="channel to copy (repeatable, default all)"
    )
    parser.add_argument(
        "--headless", action="store_true", help="disable prompts and the progress bar"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview the time window and channel changes",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=settings.get("SYNNAX_SYNC_STATE_DIR", DEFAULT_STATE_DIR),
        help="scheduled checkpoint directory (default .synnax-sync-state)",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Connection settings come from flags, the environment, then .env in the working directory.",
    )
    try:
        file_settings = dotenv_values(".env", encoding="utf-8-sig", interpolate=False)
    except (OSError, UnicodeError) as exc:
        parser.error(f"Could not read .env: {exc}")
    settings = {key: value for key, value in file_settings.items() if value is not None}
    settings.update(os.environ)
    _add_cli_arguments(parser, settings)
    args = parser.parse_args()

    end = args.end if args.end is not None else int(sy.TimeStamp.now())
    start = args.start if args.start is not None else end - int(DEFAULT_LOOKBACK)
    if start >= end:
        parser.error("--start must be before --end")

    start_clock = monotonic()
    try:
        source_options = _connection_options(
            parser, args, "source", settings.get("SYNNAX_SYNC_SOURCE_PASSWORD")
        )
        destination_options = _connection_options(
            parser,
            args,
            "destination",
            settings.get("SYNNAX_SYNC_DESTINATION_PASSWORD"),
        )
        if source_options and (source_options["host"], source_options["port"]) == (
            destination_options["host"],
            destination_options["port"],
        ):
            parser.error("Use separate source and destination endpoints")

        with ExitStack() as stack:
            checkpoint = None
            if args.headless and args.start is None and args.end is None:
                checkpoint = _state_path(
                    args.state_dir, source_options, destination_options, args.channel
                )
                if not args.dry_run:
                    checkpoint.parent.mkdir(parents=True, exist_ok=True)
                    route_lock = _state_path(
                        args.state_dir, source_options, destination_options, None
                    ).with_suffix(".lock")
                    stack.enter_context(FileLock(route_lock, timeout=0))
                    end = int(sy.TimeStamp.now())
                start = _scheduled_start(checkpoint, end)

            source = stack.enter_context(closing(sy.Synnax(**source_options)))
            destination = stack.enter_context(closing(sy.Synnax(**destination_options)))
            time_range = sy.TimeRange(start, end)
            if args.dry_run:
                _preview(source, destination, time_range, args.channel)
                return 0

            progress = stack.enter_context(
                tqdm(unit="channel", disable=args.headless or not sys.stderr.isatty())
            )

            last_refresh = monotonic()

            def update(result: SyncResult) -> None:
                nonlocal last_refresh
                if not progress.disable:
                    progress.set_postfix_str(
                        f"{result.bytes_written / 1_000_000:,.1f} MB written",
                        refresh=False,
                    )
                    if result.channels > progress.n:
                        progress.update(result.channels - progress.n)
                    elif monotonic() - last_refresh >= 1:
                        progress.refresh()
                        last_refresh = monotonic()

            result = sync(
                source,
                destination,
                time_range,
                args.channel,
                on_start=lambda total: progress.reset(total=total),
                on_progress=update,
            )
            if checkpoint is not None:
                _save_checkpoint(checkpoint, end)
    except KeyboardInterrupt:
        print(
            "Sync interrupted. Re-run the same time range to resume.", file=sys.stderr
        )
        return 130
    except Timeout:
        print(
            "A scheduled backup is already running for this configuration.",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 - Synnax also returns plain Exception.
        print(f"Sync failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"Checked {result.channels} channels and wrote {result.samples_written:,} "
        f"samples ({result.bytes_written:,} bytes) in {monotonic() - start_clock:.1f} s."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
