"""Synnax Sync tests. See README.md for local Core setup."""

import os
import subprocess
import sys
import unittest
from contextlib import chdir, closing, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch
from uuid import uuid4

import numpy as np
import synnax as sy

from synnax_sync import SyncResult, sync
from synnax_sync.cli import _parse_timestamp, main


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


class ConfigurationTest(unittest.TestCase):
    def test_cli_overrides_environment_and_cwd_dotenv(self):
        with TemporaryDirectory() as directory, chdir(directory):
            Path(".env").write_text(
                "SYNNAX_SYNC_DESTINATION_HOST=archive\n"
                "SYNNAX_SYNC_SOURCE_HOST=source-in-file\n"
                "SYNNAX_SYNC_SOURCE_PORT=19091\n"
                "SYNNAX_SYNC_SOURCE_PASSWORD=\x27file ${PASSWORD}\x27\n"
                "SYNNAX_SYNC_SOURCE_SECURE=true\n"
                "SYNNAX_SYNC_DESTINATION_PASSWORD=destination-in-file\n",
                encoding="utf-8-sig",
            )
            with (
                patch.dict(
                    os.environ,
                    {
                        "SYNNAX_SYNC_SOURCE_HOST": "source-in-env",
                        "SYNNAX_SYNC_SOURCE_PORT": "19093",
                    },
                    clear=True,
                ),
                patch.object(
                    sys,
                    "argv",
                    [
                        "synnax-sync",
                        "--headless",
                        "--source-port",
                        "19092",
                        "--no-source-secure",
                    ],
                ),
                patch("synnax_sync.cli.sy.Synnax") as connect_cores,
                patch("synnax_sync.cli.sync", return_value=SyncResult()),
                redirect_stdout(StringIO()),
            ):
                self.assertEqual(main(), 0)

        self.assertEqual(
            connect_cores.call_args_list,
            [
                call(
                    host="source-in-env",
                    port=19092,
                    username="synnax",
                    password="file ${PASSWORD}",
                    secure=False,
                    cache_channels=False,
                ),
                call(
                    host="archive",
                    port=9090,
                    username="synnax",
                    password="destination-in-file",
                    secure=False,
                    cache_channels=False,
                ),
            ],
        )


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
                        sy.TimeRange(int(timestamps[3]), int(timestamps[9])),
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

            def run_cli(*extra: str) -> str:
                result = subprocess.run(
                    [*command, *extra],
                    check=False,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout

            preview = run_cli("--dry-run")
            self.assertIn(f"reuse  {temp.name}", preview)
            self.assertIn(f"create {status.name}", preview)
            self.assertIn("No samples read or written", preview)
            self.assertEqual(destination.channels.retrieve([status.name]), [])

            for expected in (17, 0):
                self.assertIn(f"wrote {expected} samples", run_cli())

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

            # Simulate missed scheduled runs with a sample outside the normal window.
            older = start - int(48 * sy.TimeSpan.HOUR)
            source.write(
                older,
                {
                    index.key: sy.Series(older, data_type=sy.DataType.TIMESTAMP),
                    temp.key: np.array([9.5]),
                },
            )
            with TemporaryDirectory() as state_dir:
                scheduled_command = [
                    sys.executable,
                    "-m",
                    "synnax_sync",
                    "--headless",
                    "--channel",
                    temp.name,
                    "--state-dir",
                    state_dir,
                ]

                def run_scheduled() -> str:
                    result = subprocess.run(
                        scheduled_command,
                        check=False,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    return result.stdout

                self.assertIn("wrote 0 samples", run_scheduled())
                (checkpoint,) = Path(state_dir).glob("*.checkpoint")
                checkpoint.write_text(
                    str(older - int(sy.TimeSpan.HOUR)), encoding="ascii"
                )
                self.assertIn("wrote 2 samples", run_scheduled())
                self.assertGreater(int(checkpoint.read_text(encoding="ascii")), older)
                self.assertEqual(
                    list(destination.read(sy.TimeRange(older, older + 1), temp.name)),
                    [9.5],
                )


if __name__ == "__main__":
    unittest.main()
