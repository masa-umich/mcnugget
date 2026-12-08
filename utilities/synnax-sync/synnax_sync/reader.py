"""Read-only worker. Messages are JSON lines followed by any raw series bytes."""

import json
import sys
from contextlib import closing, redirect_stdout
from dataclasses import asdict
from itertools import count
from typing import BinaryIO

import synnax as sy

from .sdk import CoreReader, connect


def send(pipe: BinaryIO, message: dict, data: bytes = b"") -> None:
    pipe.write(json.dumps(message).encode() + b"\n")
    if data:
        pipe.write(data)
    pipe.flush()


def receive(pipe: BinaryIO) -> dict | None:
    line = pipe.readline()
    return json.loads(line) if line else None


def _serve(requests: BinaryIO, replies: BinaryIO) -> None:
    options = receive(requests)
    if options is None:
        return
    with closing(connect(options)) as client:
        reader = CoreReader(client)
        send(replies, {"ready": True})
        streams = {}
        handles = count()
        try:
            while (request := receive(requests)) is not None:
                match request["action"]:
                    case "channels":
                        send(replies, {"channels": [asdict(ch) for ch in reader.list_channels()]})
                    case "open":
                        handle = next(handles)
                        streams[handle] = reader.iter_series(
                            request["key"],
                            sy.TimeRange(request["start"], request["end"]),
                            request["chunk_size"],
                        )
                        send(replies, {"handle": handle})
                    case "next":
                        handle = request["handle"]
                        series = next(streams[handle], None)
                        if series is None:
                            del streams[handle]
                            send(replies, {"done": True})
                        else:
                            bounds = series.time_range
                            header = {
                                "size": len(series.data),
                                "data_type": str(series.data_type),
                                "bounds": (
                                    [int(bounds.start), int(bounds.end)] if bounds is not None
                                    else None
                                ),
                            }
                            send(replies, header, series.data)
                    case "close":
                        streams.pop(request["handle"]).close()
                        send(replies, {"closed": True})
                    case action:
                        raise ValueError(f"Unknown reader action {action!r}")
        finally:
            for stream in streams.values():
                stream.close()


def main() -> int:
    replies = sys.stdout.buffer
    with redirect_stdout(sys.stderr):
        try:
            _serve(sys.stdin.buffer, replies)
        except Exception as exc:
            send(replies, {"error": str(exc) or type(exc).__name__})
            return 1
    return 0
