"""Copy stored Synnax samples between clusters."""

import argparse
import os
import re
import sys
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
from getpass import getpass
from pathlib import Path
from time import monotonic

import synnax as sy
from dotenv import dotenv_values
from filelock import FileLock, Timeout
from tqdm import tqdm

from .schedule import (
    DEFAULT_LOOKBACK,
    DEFAULT_STATE_DIR,
    EPOCH,
    NANOSECONDS_PER_SECOND,
    _save_checkpoint,
    _scheduled_start,
    _state_path,
)
from .transfer import SyncResult, _plan_channels, sync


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
