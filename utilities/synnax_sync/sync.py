"""Back up Synnax telemetry using two isolated uv scripts."""

import argparse
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def backup(start: int, end: int, channels: list[str] | None = None) -> None:
    """Copy [start, end) in Unix nanoseconds. Raises on either subprocess failure."""
    if start >= end:
        raise ValueError("start must precede end")
    with tempfile.TemporaryDirectory(prefix="synnax-sync-") as temp:
        folder = Path(temp) / "export"
        subprocess.run(
            [
                "uv",
                "run",
                HERE / "reader.py",
                folder,
                str(start),
                str(end),
                *(channels or []),
            ],
            check=True,
        )
        subprocess.run(["uv", "run", HERE / "writer.py", folder], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    window = parser.add_mutually_exclusive_group(required=True)
    window.add_argument("--start", type=int, help="inclusive Unix nanoseconds")
    window.add_argument(
        "--last-hours", type=int, help="look back from end (defaults to now)"
    )
    parser.add_argument(
        "--end", type=int, help="exclusive Unix nanoseconds (default now)"
    )
    parser.add_argument("--channel", action="append", help="channel name, repeatable")
    args = parser.parse_args()
    end = time.time_ns() if args.end is None else args.end
    start = (
        args.start
        if args.start is not None
        else end - args.last_hours * 3_600_000_000_000
    )
    if start >= end:
        parser.error("start must precede end")
    backup(start, end, args.channel)


if __name__ == "__main__":
    main()
