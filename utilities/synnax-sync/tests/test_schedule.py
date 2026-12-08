import os
import sys
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import synnax as sy

from synnax_sync import SyncResult
from synnax_sync.cli import _parse_timestamp, main
from synnax_sync.schedule import (
    DEFAULT_LOOKBACK,
    _save_checkpoint,
    _scheduled_start,
    _state_path,
)


class ScheduleTest(unittest.TestCase):
    def test_first_run_overlap_and_calendar_month_limit(self):
        end = _parse_timestamp("2026-05-31T12:34:56.123456789Z")
        first_start = end - int(DEFAULT_LOOKBACK)
        with TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "test.checkpoint"
            self.assertEqual(_scheduled_start(checkpoint, end), first_start)

            _save_checkpoint(checkpoint, end - int(12 * sy.TimeSpan.HOUR))
            self.assertEqual(_scheduled_start(checkpoint, end), first_start)

            previous_end = _parse_timestamp("2026-04-05T10:00:00Z")
            checkpoint.write_text(str(previous_end), encoding="ascii")
            self.assertEqual(_scheduled_start(checkpoint, end), previous_end)

            checkpoint.write_text(
                str(_parse_timestamp("2025-01-01T00:00:00Z")), encoding="ascii"
            )
            with redirect_stderr(StringIO()) as errors:
                self.assertEqual(
                    _scheduled_start(checkpoint, end),
                    _parse_timestamp("2026-02-28T12:34:56.123456789Z"),
                )
            self.assertIn("3-month catch-up limit", errors.getvalue())

    def test_checkpoint_is_scoped_and_only_advances_after_success(self):
        source = {
            "host": "source",
            "port": 19091,
            "username": "synnax",
            "secure": False,
        }
        destination = {**source, "host": "destination"}
        env = {
            "SYNNAX_SYNC_SOURCE_HOST": source["host"],
            "SYNNAX_SYNC_SOURCE_PORT": str(source["port"]),
            "SYNNAX_SYNC_SOURCE_PASSWORD": "source-test-password",
            "SYNNAX_SYNC_SOURCE_VERSION": "0.49",
            "SYNNAX_SYNC_DESTINATION_HOST": destination["host"],
            "SYNNAX_SYNC_DESTINATION_PORT": str(destination["port"]),
            "SYNNAX_SYNC_DESTINATION_PASSWORD": "destination-test-password",
            "SYNNAX_SYNC_DESTINATION_VERSION": "0.49",
        }
        args = ["synnax-sync", "--headless", "--channel", "temperature"]
        with (
            TemporaryDirectory() as directory,
            chdir(directory),
            patch.dict(os.environ, env, clear=True),
            patch("synnax_sync.cli.sy.Synnax"),
            patch("synnax_sync.cli._preview") as preview,
            patch("synnax_sync.cli.sync", return_value=SyncResult()) as copy,
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
        ):
            state_dir = Path(".synnax-sync-state")
            checkpoint = _state_path(state_dir, source, destination, ["temperature"])
            self.assertNotEqual(
                checkpoint, _state_path(state_dir, source, destination, None)
            )

            with patch.object(sys, "argv", [*args, "--dry-run"]):
                self.assertEqual(main(), 0)
            preview.assert_called_once()
            copy.assert_not_called()
            self.assertFalse(state_dir.exists())

            with patch.object(sys, "argv", args):
                self.assertEqual(main(), 0)
                first_end = int(checkpoint.read_text(encoding="ascii"))
                self.assertEqual(first_end, copy.call_args.args[2].end)

                copy.side_effect = RuntimeError("destination disconnected")
                self.assertEqual(main(), 1)
                self.assertEqual(int(checkpoint.read_text(encoding="ascii")), first_end)

            copy.side_effect = None
            with patch.object(sys, "argv", [*args, "--start", "1", "--end", "2"]):
                self.assertEqual(main(), 0)
            self.assertEqual(int(checkpoint.read_text(encoding="ascii")), first_end)
