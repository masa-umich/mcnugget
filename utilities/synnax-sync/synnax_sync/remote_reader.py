"""Use a reader subprocess when the source requires a different SDK."""

from collections.abc import Generator
from contextlib import contextmanager
from subprocess import PIPE, Popen, TimeoutExpired

import synnax as sy

from .reader import receive, send
from .sdk import ChannelInfo, sdk_entrypoint, sdk_environment


class RemoteReader:
    def __init__(self, process: Popen):
        assert process.stdin is not None and process.stdout is not None
        self._requests = process.stdin
        self._replies = process.stdout
        self._failed = False

    def _request(self, message: dict) -> dict:
        try:
            send(self._requests, message)
            response = receive(self._replies)
            if response is None:
                raise RuntimeError("Synnax reader exited without replying")
            if "error" in response:
                raise RuntimeError(f"Synnax reader: {response['error']}")
        except (OSError, RuntimeError, ValueError):
            self._failed = True
            raise
        return response

    def list_channels(self) -> list[ChannelInfo]:
        return [
            ChannelInfo(**entry)
            for entry in self._request({"action": "channels"})["channels"]
        ]

    def iter_series(
        self, key: int, bounds: sy.TimeRange, chunk_size: int
    ) -> Generator[sy.Series]:
        reply = self._request({
            "action": "open",
            "key": key,
            "start": int(bounds.start),
            "end": int(bounds.end),
            "chunk_size": chunk_size,
        })
        handle = reply["handle"]
        done = False
        try:
            while True:
                reply = self._request({"action": "next", "handle": handle})
                if reply.get("done"):
                    done = True
                    return
                payload = self._replies.read(reply["size"])
                if len(payload) != reply["size"]:
                    self._failed = True
                    raise RuntimeError("Synnax reader returned a truncated series")
                time_range = sy.TimeRange(*reply["bounds"]) if reply["bounds"] else None
                yield sy.Series(payload, data_type=reply["data_type"], time_range=time_range)
        finally:
            if not (done or self._failed):
                self._request({"action": "close", "handle": handle})


@contextmanager
def open_reader(release: str, options: dict):
    with Popen(
        sdk_entrypoint(release, "synnax_sync.reader:main"),
        env=sdk_environment(),
        stdin=PIPE,
        stdout=PIPE,
    ) as process:
        assert process.stdin is not None
        reader = RemoteReader(process)
        try:
            reader._request(options)
            yield reader
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except TimeoutExpired:
                process.kill()
                process.wait()
