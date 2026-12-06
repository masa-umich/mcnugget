"""Integration test for two local Synnax cores. See README.md for setup."""

import os
import subprocess
import sys
import unittest
from contextlib import closing
from uuid import uuid4

import numpy as np
import synnax as sy

from synnax_sync import _parse_timestamp, sync


def connect(side: str) -> sy.Synnax:
    return sy.Synnax(
        host="127.0.0.1",
        port=int(os.environ[f"SYNNAX_SYNC_{side}_PORT"]),
        username="synnax",
        password=os.environ[f"SYNNAX_SYNC_{side}_PASSWORD"],
        cache_channels=False,
    )


def simulate_temperature() -> list[float]:
    temperature = 20.0
    readings = []
    for _ in range(12):
        temperature += (50.0 - temperature) / 10
        readings.append(temperature)
    return readings


class TimestampTest(unittest.TestCase):
    def test_nanosecond_precision_and_timezone(self):
        self.assertEqual(
            _parse_timestamp("1970-01-01T01:00:00.123456789+01:00"), 123456789
        )
        self.assertEqual(_parse_timestamp("123456789"), 123456789)


@unittest.skipUnless(
    all(
        os.environ.get(f"SYNNAX_SYNC_{side}_{field}")
        for side in ("SOURCE", "DESTINATION")
        for field in ("PORT", "PASSWORD")
    ),
    "Set local Synnax ports and passwords to run the integration test",
)
class SyncIntegrationTest(unittest.TestCase):
    def test_simulated_sequence_and_headless_sync(self):
        prefix = f"sync_test_{uuid4().hex[:8]}"
        with (
            closing(connect("SOURCE")) as source,
            closing(connect("DESTINATION")) as destination,
        ):
            # Different creation order gives the same channel name different keys.
            index = source.channels.create(name=f"{prefix}_time", is_index=True)
            temp = source.channels.create(
                name=f"{prefix}_temp", index=index.key, data_type=sy.DataType.FLOAT64
            )
            status = source.channels.create(
                name=f"{prefix}_status", index=index.key, data_type=sy.DataType.UINT8
            )
            destination.channels.create(name=f"{prefix}_placeholder", is_index=True)
            destination.channels.create(name=index.name, is_index=True)
            if destination.channels.retrieve(index.name).key + 1 == temp.key:
                destination.channels.create(name=f"{prefix}_offset", is_index=True)
            start = int(sy.TimeStamp.now()) - 10**9
            timestamps = start + np.arange(12) * 1_000_000
            temperatures = np.array(simulate_temperature())
            statuses = np.arange(4, 9, dtype=np.uint8)
            time_range = sy.TimeRange(start, int(timestamps[-1]) + 1)

            def run_sequence():
                try:
                    source.write(
                        start,
                        {
                            index.key: sy.Series(
                                timestamps, data_type=sy.DataType.TIMESTAMP
                            ),
                            temp.key: temperatures,
                        },
                    )
                    source.write(int(timestamps[4]), {status.key: statuses})
                finally:
                    # An autosequence can call the module when its simulated run ends.
                    result = sync(
                        source,
                        destination,
                        sy.TimeRange(start, int(timestamps[6])),
                        [temp.name],
                        chunk_size=3,
                    )
                return result

            first = run_sequence()
            self.assertEqual(first.samples_written, 12)
            self.assertNotEqual(destination.channels.retrieve(temp.name).key, temp.key)
            self.assertEqual(destination.channels.retrieve([status.name]), [])

            env = {
                **os.environ,
                "SYNNAX_SYNC_SOURCE_HOST": "127.0.0.1",
                "SYNNAX_SYNC_DESTINATION_HOST": "127.0.0.1",
            }
            command = [
                sys.executable,
                "-m",
                "synnax_sync",
                "--headless",
                "--start",
                str(int(time_range.start)),
                "--end",
                str(int(time_range.end)),
                "--channel",
                temp.name,
                "--channel",
                status.name,
            ]
            for expected in (17, 0):
                run = subprocess.run(
                    command,
                    check=False,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn(f"wrote {expected} samples", run.stdout)

            # Discover stored channels without a filter and leave existing samples intact.
            self.assertEqual(sync(source, destination, time_range).samples_written, 0)
            np.testing.assert_array_equal(
                destination.read(time_range, index.name).to_numpy(), timestamps
            )
            np.testing.assert_array_equal(
                destination.read(time_range, temp.name).to_numpy(), temperatures
            )
            np.testing.assert_array_equal(
                destination.read(time_range, status.name).to_numpy(), statuses
            )

            conflicting = f"{prefix}_conflict"
            source_conflict = source.channels.create(
                name=conflicting, index=index.key, data_type=sy.DataType.FLOAT64
            )
            destination_conflict = destination.channels.create(
                name=conflicting,
                index=destination.channels.retrieve(index.name).key,
                data_type=sy.DataType.FLOAT64,
            )
            source.write(start, {source_conflict.key: np.array([1.0])})
            destination.write(start, {destination_conflict.key: np.array([2.0])})
            with self.assertRaisesRegex(ValueError, "Destination samples conflict"):
                sync(source, destination, time_range, [conflicting])
            self.assertEqual(list(destination.read(time_range, conflicting)), [2.0])


if __name__ == "__main__":
    unittest.main()
