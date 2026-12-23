import unittest
from contextlib import nullcontext
from importlib import import_module
from unittest.mock import Mock, patch

import numpy as np
import synnax as sy

sync = import_module("sync-channels")


def index_samples(timestamps, bounds):
    values = np.array(timestamps, dtype=np.int64)
    start, end = np.searchsorted(values, [int(bounds.start), int(bounds.end)])
    if start == end:
        return sy.MultiSeries([])
    return sy.MultiSeries(
        [sy.Series(values[start:end], time_range=bounds, alignment=int(start))]
    )


class SyncIndexTest(unittest.TestCase):
    def sync_across_chunks(self, destination_times, *, fail_gap_lookup=False):
        source_times = [10, 20, 30, 40]
        window = sy.TimeRange(10, 41)
        source_index = Mock(
            key=1, read=lambda bounds: index_samples(source_times, bounds)
        )
        target_index = Mock(
            key=2, read=lambda bounds: index_samples(destination_times, bounds)
        )
        source_data = Mock(key=3)
        target_data = Mock()
        target_data.read.return_value = sy.MultiSeries([])

        # Data straddles the boundary between the two source index chunks.
        data = sy.Series(
            np.array([200, 300]), time_range=sy.TimeRange(20, 31), alignment=1
        )
        index_frames = [
            sy.Frame({1: source_index.read(sy.TimeRange(10, 21))}),
            sy.Frame({1: source_index.read(sy.TimeRange(30, 41))}),
        ]
        source = Mock()
        source.open_iterator.side_effect = [
            nullcontext(index_frames),
            nullcontext([sy.Frame({3: data})]),
        ]

        def open_destination(bounds, key, chunk_size):
            if fail_gap_lookup:
                raise sy.ValidationError("gap lookup failed")
            parts = target_index.read(bounds).series
            return nullcontext([sy.Frame({key: part}) for part in parts])

        destination = Mock(open_iterator=open_destination)

        index = sync.sync_index(
            source,
            destination,
            sync.ChannelPair(source_index, target_index, True),
            sync.SampleCounts(),
            window,
        )
        sync.sync_data_channel(
            source,
            destination,
            sync.ChannelPair(source_data, target_data, False),
            index,
            sync.SampleCounts(),
            window,
        )
        return [
            (start, series.to_numpy().tolist())
            for (start, series), _ in target_data.write.call_args_list
        ]

    def test_extra_timestamp_splits_data_write(self):
        for extra in (21, 25, 29):
            with self.subTest(extra=extra):
                writes = self.sync_across_chunks([10, 20, extra, 30, 40])
                self.assertEqual(writes, [(20, [200]), (30, [300])])

    def test_failed_gap_lookup_requires_timestamp_matching(self):
        with patch("builtins.print") as warning:
            writes = self.sync_across_chunks([10, 20, 25, 30, 40], fail_gap_lookup=True)
        self.assertIn("gap lookup failed", warning.call_args.args[0])
        self.assertEqual(writes, [(20, [200]), (30, [300])])

    def test_empty_gap_preserves_single_write(self):
        writes = self.sync_across_chunks([10, 20, 30, 40])
        self.assertEqual(writes, [(20, [200, 300])])
