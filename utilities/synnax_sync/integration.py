"""Integration tests. Requires the two disposable servers described in README.md."""

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

import numpy as np
import synnax as sy

from sync import backup


class BackupTest(unittest.TestCase):
    def setUp(self):
        for prefix, port in (("SOURCE", 19498), ("DESTINATION", 19620)):
            os.environ.update(
                {
                    f"{prefix}_HOST": "127.0.0.1",
                    f"{prefix}_PORT": str(port),
                    f"{prefix}_SECURE": "false",
                    f"{prefix}_USERNAME": "synnax",
                    f"{prefix}_PASSWORD": "seldon",
                }
            )
        self.name = f"test_{time.time_ns()}"
        self.start = time.time_ns() - 10_000_000_000

    def simulate_sequence(self):
        source = sy.Synnax(
            host="127.0.0.1",
            port=19498,
            secure=False,
            username="synnax",
            password="seldon",
        )
        index = source.channels.create(
            name=self.name + "_time", is_index=True, data_type="timestamp"
        )
        channels = [
            source.channels.create(
                name=self.name + suffix, index=index.key, data_type="float32"
            )
            for suffix in ("_a", "_b")
        ]
        try:
            source.write(
                self.start,
                {
                    index.key: self.start + np.arange(10, dtype=np.int64),
                    channels[0].key: np.arange(10, dtype=np.float32),
                    channels[1].key: np.zeros(10, dtype=np.float32),
                },
            )
        finally:
            backup(self.start + 1, self.start + 6, [self.name + "_a"])

    def test_sequence_then_headless_overlap(self):
        self.simulate_sequence()
        subprocess.run(
            [
                sys.executable,
                Path(__file__).with_name("sync.py"),
                "--start",
                str(self.start + 1),
                "--end",
                str(self.start + 9),
                "--channel",
                self.name + "_a",
            ],
            check=True,
            stdin=subprocess.DEVNULL,
        )
        # Verify with the destination API in its own environment.
        subprocess.run(
            [
                "uv",
                "run",
                "--with",
                "synnax==0.62.0",
                "python",
                __file__,
                "verify",
                self.name,
                str(self.start),
            ],
            check=True,
        )


def verify_sequence(name, start):
    client = sy.Synnax(
        host="127.0.0.1", port=19620, secure=False, username="synnax", password="seldon"
    )
    channels = {
        ch.name: ch for ch in client.channels.retrieve() if ch.name.startswith(name)
    }
    assert set(channels) == {name + "_time", name + "_a"}
    clock, value = channels[name + "_time"], channels[name + "_a"]
    assert value.index == clock.key and str(value.data_type) == "float32"
    data = client.read(sy.TimeRange(start, start + 10), [clock.key, value.key])
    np.testing.assert_array_equal(data[clock.key].to_numpy(), start + np.arange(1, 9))
    np.testing.assert_array_equal(data[value.key].to_numpy(), np.arange(1, 9))


if __name__ == "__main__":
    if sys.argv[1:2] == ["verify"]:
        verify_sequence(sys.argv[2], int(sys.argv[3]))
    else:
        unittest.main()
