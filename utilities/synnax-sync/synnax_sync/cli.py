"""Copy stored Synnax samples between clusters."""

import argparse
import json
import os
import re
import subprocess
import sys
from contextlib import ExitStack, closing
from datetime import datetime, timedelta
from getpass import getpass
from pathlib import Path
from time import monotonic

import synnax as sy
from dotenv import dotenv_values
from filelock import Timeout
from tqdm import tqdm

from .remote_reader import open_reader
from .schedule import (
    DEFAULT_LOOKBACK,
    DEFAULT_STATE_DIR,
    EPOCH,
    NANOSECONDS_PER_SECOND,
    scheduled_window,
)
from .sdk import (
    INSTALLED_SDK,
    SDK_RELEASES,
    CoreReader,
    Reader,
    connect,
    core_sdk,
    sdk_entrypoint,
    sdk_environment,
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
    source: Reader,
    destination: Reader,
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
    }


def _add_cli_arguments(
    parser: argparse.ArgumentParser, settings: dict[str, str]
) -> None:
    for side in ("source", "destination"):
        env = f"SYNNAX_SYNC_{side.upper()}"
        secure = settings.get(f"{env}_SECURE", "").lower()
        parser.add_argument(f"--{side}-host", default=settings.get(f"{env}_HOST"))
        parser.add_argument(
            f"--{side}-version",
            choices=SDK_RELEASES,
            default=settings.get(f"{env}_VERSION"),
            help=f"override automatic API version detection for the {side}",
        )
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

        source_sdk = core_sdk(source_options, args.source_version)
        destination_sdk = core_sdk(destination_options, args.destination_version)
        job = dict(
            source_options=source_options,
            destination_options=destination_options,
            source_sdk=source_sdk,
            destination_sdk=destination_sdk,
            start=start,
            end=end,
            scheduled=args.headless and args.start is None and args.end is None,
            headless=args.headless,
            dry_run=args.dry_run,
            channels=args.channel,
            state_dir=str(args.state_dir),
        )
        if destination_sdk != INSTALLED_SDK:
            return subprocess.run(
                sdk_entrypoint(
                    destination_sdk,
                    "synnax_sync.cli:_run_job_from_stdin",
                    dependencies=("filelock>=3,<4", "python-dotenv>=1,<2", "tqdm>=4.67,<5"),
                ),
                env=sdk_environment(),
                input=json.dumps(job),
                text=True,
                check=False,
            ).returncode
        return _run_job(**job)
    except KeyboardInterrupt:
        print("Sync interrupted. Re-run the same time range to resume.", file=sys.stderr)
        return 130
    except Exception as exc:  # Synnax can also return plain Exception.
        print(f"Sync failed: {exc}", file=sys.stderr)
        return 1


def _run_job_from_stdin() -> int:
    return _run_job(**json.load(sys.stdin))


def _run_job(
    *,
    source_options: dict,
    destination_options: dict,
    source_sdk: str,
    destination_sdk: str,
    start: int,
    end: int,
    scheduled: bool,
    headless: bool,
    dry_run: bool,
    channels: list[str] | None,
    state_dir: str,
) -> int:
    start_clock = monotonic()
    try:
        if INSTALLED_SDK != destination_sdk:
            raise RuntimeError(f"Expected Synnax SDK {destination_sdk}, got {INSTALLED_SDK}")
        with ExitStack() as stack:
            if scheduled:
                start, end = stack.enter_context(
                    scheduled_window(
                        Path(state_dir), source_options, destination_options, channels,
                        end, dry_run=dry_run,
                    )
                )

            if source_sdk == destination_sdk:
                source = CoreReader(stack.enter_context(closing(connect(source_options))))
            else:
                source = stack.enter_context(open_reader(source_sdk, source_options))
            destination = stack.enter_context(closing(connect(destination_options)))
            time_range = sy.TimeRange(start, end)
            if dry_run:
                _preview(source, CoreReader(destination), time_range, channels)
                return 0

            progress = stack.enter_context(
                tqdm(
                    unit="channel", miniters=0, mininterval=0.5,
                    disable=headless or not sys.stderr.isatty(),
                )
            )

            def update(result: SyncResult) -> None:
                progress.set_postfix_str(
                    f"{result.bytes_written / 1_000_000:,.1f} MB written", refresh=False
                )
                progress.update(result.channels - progress.n)

            result = sync(
                source,
                destination,
                time_range,
                channels,
                on_start=lambda total: progress.reset(total=total),
                on_progress=update,
            )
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
