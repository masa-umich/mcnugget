#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "numpy",
#     "synnax==0.62.1",
# ]
# ///

"""Copy Synnax channels, then merge ranges and metadata into the destination."""

import argparse
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from graphlib import TopologicalSorter

import numpy as np
import synnax as sy


# Legacy source index name -> destination index name.
INDEX_ALIASES = {"gse_ai_time": "gse_sensor_time"}
NODE_METRICS = re.compile(r"sy_node_\d+_metrics(?:_|$)")
CHUNK_SIZE = 500_000
MAX_COVERAGE_INTERVALS = 64
WRITE_ERRORS = (sy.ValidationError, sy.ContiguityError, sy.NotFoundError)


# @dataclass builds the constructor from the fields listed under each class.
@dataclass
class ChannelPair:
    source: sy.Channel
    target: sy.Channel
    already_exists: bool


@dataclass
class SampleCounts:
    copied: int = 0
    missed: int = 0

    def write(self, target, start, series):
        target.write(start, series)
        self.copied += len(series)

    def report_missed(self, channel, series, missed):
        self.missed += missed
        print(
            f" ! {channel.name}: could not copy {missed} of {len(series)} "
            f"samples at {int(series.time_range.start)}"
        )


@dataclass
class IndexStatus:
    """What the data channels need to know after their index has been copied."""

    source: sy.Channel
    destination: sy.Channel
    time_range: sy.TimeRange | None = None
    incomplete: bool = False
    has_extra_timestamps: bool = False


def synnax_login(host: str, port: int, user: str, password: str) -> sy.Synnax:
    try:
        return sy.Synnax(
            host=host,
            port=port,
            username=user,
            password=password,
        )
    except Exception as error:
        raise Exception(
            f"Could not connect to Synnax at {host}:{port}, "
            "are you sure you're connected?"
        ) from error


def source_channels(source: sy.Synnax) -> list[sy.Channel]:
    channels = []

    for channel in source.channels.retrieve():
        # Virtual channels have no stored samples to copy.
        if channel.virtual or NODE_METRICS.match(channel.name):
            continue

        channels.append(channel)

    return channels


def recent_window(
    source: sy.Synnax, channels: list[sy.Channel], span: sy.TimeSpan
) -> sy.TimeRange:
    index_keys = []
    for channel in channels:
        if channel.is_index:
            index_keys.append(channel.key)

    if not index_keys:
        raise SystemExit("No source indexes to determine the latest recording.")

    latest = source.read_latest(index_keys, n=1)
    last_timestamp = None

    for series in latest.series:
        if len(series) == 0:
            continue

        timestamp = int(series[-1])
        if last_timestamp is None or timestamp > last_timestamp:
            last_timestamp = timestamp

    if last_timestamp is None:
        raise SystemExit("No recorded source samples to determine the sync window.")

    # Synnax excludes the end of a time range. Include the newest sample.
    end = last_timestamp + 1
    start = max(0, end - int(span))
    return sy.TimeRange(start, end)


def channels_by_destination_name(channels: list[sy.Channel]) -> dict[str, sy.Channel]:
    # Create and copy indexes first so data channels can use their destination keys.
    index_channels = []
    data_channels = []
    for channel in channels:
        if channel.is_index:
            index_channels.append(channel)
        else:
            data_channels.append(channel)

    sources_by_destination_name = {}
    for channel in index_channels + data_channels:
        name = channel.name
        if channel.is_index:
            name = INDEX_ALIASES.get(channel.name, channel.name)

        if name in sources_by_destination_name:
            other_channel = sources_by_destination_name[name]
            raise ValueError(
                f"Source channels {other_channel.name!r} and {channel.name!r} "
                f"both map to {name!r}. Check INDEX_ALIASES and source names."
            )

        sources_by_destination_name[name] = channel

    return sources_by_destination_name


def setup_channels(
    destination: sy.Synnax, channels: list[sy.Channel]
) -> list[ChannelPair]:
    sources = channels_by_destination_name(channels)
    existing_channels = {}
    destination_names = {}

    for channel in destination.channels.retrieve():
        if channel.name in sources and channel.name in existing_channels:
            raise ValueError(f"Multiple destination channels named {channel.name!r}")

        existing_channels[channel.name] = channel
        destination_names[channel.key] = channel.name

    channel_pairs = []
    destination_index_keys = {}

    for name, channel in sources.items():
        index_key = 0
        if not channel.is_index and channel.index:
            index_key = destination_index_keys[channel.index]

        target = existing_channels.get(name)
        already_exists = target is not None
        if not already_exists:
            target = destination.channels.create(
                name=name,
                data_type=channel.data_type,
                is_index=channel.is_index,
                index=index_key,
                retrieve_if_name_exists=True,
            )

        if (
            target.virtual
            or target.data_type != channel.data_type
            or target.is_index != channel.is_index
            or (not channel.is_index and target.index != index_key)
        ):
            raise ValueError(
                f"Incompatible destination channel {name!r} for source {channel.name!r}. "
                f"Expected type={channel.data_type}, is_index={channel.is_index}, "
                f"index={destination_names.get(index_key)}, virtual=False. "
                f"Found type={target.data_type}, is_index={target.is_index}, "
                f"index={destination_names.get(target.index)}, virtual={target.virtual}."
            )

        if channel.is_index:
            destination_index_keys[channel.key] = target.key

        destination_names[target.key] = target.name
        channel_pairs.append(ChannelPair(channel, target, already_exists))

    return channel_pairs


def iter_channel_series(cluster, channel, time_range):
    # Yield one series at a time so long recordings don't have to fit in memory.
    with cluster.open_iterator(
        time_range, channel.key, chunk_size=CHUNK_SIZE
    ) as iterator:
        for frame in iterator:
            for series in frame.series:
                yield series


def read_range(cluster, channel, time_range) -> sy.MultiSeries:
    try:
        return channel.read(time_range)
    except sy.NotFoundError:
        # A failed range lookup doesn't prove the whole interval is empty.
        parts = list(iter_channel_series(cluster, channel, time_range))
        return sy.MultiSeries(parts)


def destination_coverage(destination, target, bounds):
    """Keep only interval boundaries so we can skip data we've already copied."""
    starts = []
    ends = []
    next_position = None

    for series in iter_channel_series(destination, target, bounds):
        if len(series) == 0:
            continue

        start = int(series.time_range.start)
        end = int(series.time_range.end)
        position = int(series.alignment)

        # Consecutive positions on the same index have no intervening sample,
        # even when their timestamps are far apart.
        if ends and (start <= ends[-1] or position == next_position):
            ends[-1] = max(ends[-1], end)
        else:
            starts.append(start)
            ends.append(end)

        next_position = position + len(series)

    return starts, ends


def missing_ranges(starts, ends, bounds):
    # For fragmented channels, a single sequential scan costs less than
    # opening thousands of iterators. Check coverage per series in that case.
    if len(starts) > MAX_COVERAGE_INTERVALS:
        yield bounds
        return

    # zip pairs each covered start with its corresponding end.
    gap_start = bounds.start
    for covered_start, covered_end in zip(starts, ends):
        if gap_start < covered_start:
            yield sy.TimeRange(gap_start, covered_start)

        gap_start = covered_end

    if gap_start < bounds.end:
        yield sy.TimeRange(gap_start, bounds.end)


def source_parts(source, channel, starts, ends, bounds):
    for time_range in missing_ranges(starts, ends, bounds):
        for series in iter_channel_series(source, channel, time_range):
            if len(series) == 0:
                continue

            # bisect_right skips every interval ending at or before this series.
            span = series.time_range
            interval = bisect_right(ends, int(span.start))
            overlaps = interval < len(starts) and starts[interval] < span.end

            if overlaps and starts[interval] <= span.start and ends[interval] >= span.end:
                continue

            yield series, overlaps


def sample_positions(series: sy.Series) -> np.ndarray:
    # Synnax packs the domain and offset into one unsigned 64-bit alignment.
    # arange gives each sample a number starting at 0. The alignment multiple
    # tells us how many index positions separate consecutive samples.
    first_position = np.uint64(series.alignment)
    step = np.uint64(series.alignment_multiple)
    sample_numbers = np.arange(len(series), dtype=np.uint64)
    return first_position + sample_numbers * step


def index_positions(index_data: sy.MultiSeries) -> np.ndarray:
    positions = []
    for part in index_data.series:
        positions.append(sample_positions(part))

    # Join the parts in the same order as index_data.to_numpy() timestamps.
    return np.concatenate(positions)


def find_matches(sorted_values, requested_values):
    # searchsorted returns where each value would be inserted. In a gap,
    # that's the next value, so we still need to check for an exact match.
    offsets = np.searchsorted(sorted_values, requested_values)

    # Values past the end have offset len(sorted_values). Only use the
    # in-bounds offsets when looking up values in the array.
    in_bounds = offsets < len(sorted_values)
    matches = np.zeros(len(requested_values), dtype=bool)
    candidates = sorted_values[offsets[in_bounds]]
    matches[in_bounds] = candidates == requested_values[in_bounds]
    return offsets, matches


def write_runs(target, series, timestamps, slots, counts):
    """Write consecutive samples together. Negative slots mark samples to skip."""

    def write_segment(start, end):
        # Each retry uses the same series and timestamps, just a smaller slice.
        try:
            counts.write(target, int(timestamps[start]), series[start:end])
            return 0
        except WRITE_ERRORS as error:
            message = str(error).lower()
            can_split = (
                isinstance(error, sy.ContiguityError)
                or "discontinuous" in message
                or "start timestamp" in message
                or "time range not found" in message
            )

            if end - start == 1 or not can_split:
                print(f" ! {target.name} at {timestamps[start]}: {error}")
                return end - start

        midpoint = (start + end) // 2
        missed = write_segment(start, midpoint)
        missed += write_segment(midpoint, end)
        return missed

    # np.diff subtracts neighboring slot numbers. The slices [:-1] and [1:]
    # select the left and right samples of each pair. Both must be wanted
    # since even a skipped slot (-1) can be followed by slot 0.
    wanted = slots >= 0
    consecutive = (np.diff(slots) == 1) & wanted[:-1] & wanted[1:]

    # Each joined pair removes a possible start on the right and end on the
    # left. NumPy's ~ flips True and False for every element of the array.
    starts = wanted.copy()
    ends = wanted.copy()
    starts[1:] = wanted[1:] & ~consecutive
    ends[:-1] = wanted[:-1] & ~consecutive

    # flatnonzero gives the sample numbers marked True. Python slices exclude
    # the end, so stop one sample past the last member of each run.
    start_indices = np.flatnonzero(starts)
    end_indices = np.flatnonzero(ends) + 1

    missed = 0
    for start, end in zip(start_indices, end_indices):
        missed += write_segment(int(start), int(end))

    return missed


def sync_index_part(pair: ChannelPair, series, destination, counts):
    """Return the missed count and whether the destination has extra timestamps."""
    timestamps = series.to_numpy()

    if not pair.already_exists:
        try:
            counts.write(pair.target, int(timestamps[0]), series)
            return 0, False
        except WRITE_ERRORS:
            pass  # Check for partial writes before retrying.

    stored = read_range(destination, pair.target, series.time_range)
    stored_timestamps = stored.to_numpy(dtype=np.int64)

    # array_equal checks that both arrays contain the same timestamps in order.
    if np.array_equal(timestamps, stored_timestamps):
        return 0, False

    offsets, already_stored = find_matches(stored_timestamps, timestamps)
    has_extra_timestamps = np.count_nonzero(already_stored) != len(stored_timestamps)

    # Each offset counts stored timestamps before this source timestamp.
    # Adding it to the sample number breaks the run at destination-only times.
    slots = np.arange(len(timestamps)) + offsets
    slots[already_stored] = -1

    missed = write_runs(pair.target, series, timestamps, slots, counts)
    return missed, has_extra_timestamps


def destination_has_samples(destination, target, bounds):
    # A long gap between source recordings can contain a full recording here.
    with destination.open_iterator(bounds, target.key, chunk_size=1) as iterator:
        return any(len(part) for frame in iterator for part in frame.series)


def sync_index(source, destination, pair: ChannelPair, counts, window) -> IndexStatus:
    index = IndexStatus(pair.source, pair.target)

    for series in iter_channel_series(source, pair.source, window):
        if len(series) == 0:
            continue

        # A data write may span two index chunks. Any destination timestamp
        # between them would shift the values after the gap.
        if (
            pair.already_exists
            and not index.has_extra_timestamps
            and not index.incomplete
            and index.time_range is not None
            and index.time_range.end < series.time_range.start
        ):
            gap = sy.TimeRange(index.time_range.end, series.time_range.start)
            try:
                index.has_extra_timestamps = destination_has_samples(
                    destination, pair.target, gap
                )
            except WRITE_ERRORS as error:
                print(f" ! Could not check {index.destination.name} in {gap}: {error}")
                index.incomplete = True

        # Remember the full span of the source index for its data channels.
        if index.time_range is None:
            index.time_range = series.time_range
        else:
            index.time_range = sy.TimeRange(index.time_range.start, series.time_range.end)

        try:
            missed, has_extra_timestamps = sync_index_part(
                pair, series, destination, counts
            )
            if has_extra_timestamps:
                index.has_extra_timestamps = True

        except WRITE_ERRORS as error:
            start = int(series.time_range.start)
            print(f" ! Could not recover {index.source.name} at {start}: {error}")
            missed = len(series)

        if missed:
            index.incomplete = True
            counts.report_missed(index.source, series, missed)

    return index


def occupied_positions(index_data, stored_data):
    positions = index_positions(index_data)
    occupied = np.zeros(len(index_data), dtype=bool)

    for part in stored_data.series:
        # Convert each stored alignment interval into a slice of the index.
        first_position = int(part.alignment)
        next_position = first_position + len(part)
        start = np.searchsorted(positions, np.uint64(first_position))
        end = np.searchsorted(positions, np.uint64(next_position))
        occupied[start:end] = True

    return occupied


def recover_series(target, series, index, source, destination, counts):
    # Alignments are local to each cluster. Use the source index to look up
    # the timestamp of each sample, then match timestamps on the destination.
    if index is None:
        print(f" ! {target.name}: missing index for retry")
        return len(series)

    source_index = read_range(source, index.source, series.time_range)
    if len(source_index) == 0:
        return len(series)

    source_offsets, has_timestamp = find_matches(
        index_positions(source_index), sample_positions(series)
    )

    # A boolean array selects only the samples marked True. Leave placeholders
    # for missing timestamps so every array still lines up with the source data.
    timestamps = np.zeros(len(series), dtype=np.int64)
    source_timestamps = source_index.to_numpy()
    timestamps[has_timestamp] = source_timestamps[source_offsets[has_timestamp]]

    destination_index = read_range(destination, index.destination, series.time_range)
    if len(destination_index) == 0:
        return len(series)

    offsets, on_destination = find_matches(destination_index.to_numpy(), timestamps)

    # & checks both conditions for each sample. Already copied samples count
    # as successful, so count missing timestamps before excluding stored data.
    to_write = has_timestamp & on_destination
    missed = len(series) - int(np.count_nonzero(to_write))

    stored_data = read_range(destination, target, series.time_range)
    if stored_data.series:
        occupied = occupied_positions(destination_index, stored_data)
        # Only matched samples have valid offsets into the destination index.
        matched_samples = np.flatnonzero(to_write)
        matched_offsets = offsets[matched_samples]
        to_write[matched_samples] = ~occupied[matched_offsets]

    # Synnax interprets a zero start as unspecified for a data-only write.
    # Never shift that sample onto the following timestamp.
    zero_timestamp = to_write & (timestamps == 0)
    if zero_timestamp.any():
        print(f" ! {target.name}: cannot write a data-only sample at timestamp 0")
        missed += int(np.count_nonzero(zero_timestamp))
        to_write[zero_timestamp] = False

    # Insert a gap between index parts even when timestamps are adjacent.
    # Counting the boundaries at or before each offset gives us the number
    # of gaps to add to that slot.
    boundaries = []
    samples_so_far = 0
    for part in destination_index.series[:-1]:
        samples_so_far += len(part)
        boundaries.append(samples_so_far)

    gaps = np.searchsorted(boundaries, offsets, side="right")
    slots = offsets + gaps
    slots[~to_write] = -1

    missed += write_runs(target, series, timestamps, slots, counts)
    return missed


def sync_data_channel(source, destination, pair: ChannelPair, index, counts, window):
    starts = []
    ends = []
    bounds = window

    # Skipping whole time ranges is safe only after copying the source index.
    if pair.already_exists and index is not None and not index.incomplete:
        if index.time_range is not None:
            bounds = index.time_range.clamp(window)

        starts, ends = destination_coverage(destination, pair.target, bounds)

    needs_matching = index is not None and (
        index.incomplete or index.has_extra_timestamps
    )

    for series, overlaps in source_parts(source, pair.source, starts, ends, bounds):
        start = int(series.time_range.start)

        # When the indexes agree, one start time is enough for the whole series.
        if start != 0 and not overlaps and not needs_matching:
            try:
                counts.write(pair.target, start, series)
                continue
            except WRITE_ERRORS as error:
                print(f" ! Retrying {pair.source.name} at {start} in segments: {error}")

        try:
            missed = recover_series(
                pair.target, series, index, source, destination, counts
            )
        except WRITE_ERRORS as error:
            print(f" ! Could not recover {pair.source.name} at {start}: {error}")
            missed = len(series)

        if missed:
            counts.report_missed(pair.source, series, missed)


def sync_channels(
    source: sy.Synnax,
    destination: sy.Synnax,
    channels: list[sy.Channel],
    window: sy.TimeRange,
) -> dict[str, SampleCounts]:
    channel_pairs = setup_channels(destination, channels)
    indexes = {}
    results = {}

    for pair in channel_pairs:
        channel = pair.source
        counts = SampleCounts()
        results[channel.name] = counts

        if pair.target.name == channel.name:
            print(f" > Copying {channel.name}...")
        else:
            print(f" > Copying {channel.name} -> {pair.target.name}...")

        if channel.is_index:
            indexes[channel.key] = sync_index(source, destination, pair, counts, window)
        else:
            index = indexes.get(channel.index)
            sync_data_channel(source, destination, pair, index, counts, window)

    return results


def source_ranges(source, window):
    ranges_by_key = {}
    for source_range in source.ranges.retrieve():
        ranges_by_key[source_range.key] = source_range

    if window == sy.TimeRange.MAX:
        return ranges_by_key

    # Keep original range boundaries and the ancestors of overlapping ranges.
    selected = {}
    for source_range in ranges_by_key.values():
        if not source_range.time_range.overlaps_with(window):
            continue

        current = source_range
        while current is not None and current.key not in selected:
            selected[current.key] = current
            current = ranges_by_key.get(current.parent)

    return selected


def range_identity(recording, parent_key):
    start = int(recording.time_range.start)
    end = int(recording.time_range.end)
    return recording.name, start, end, parent_key


def sync_metadata(source_range, target):
    metadata = source_range.meta_data.get([])
    if not metadata:
        return 0, 0

    stored = target.meta_data.get([])
    additions = {}
    for field, value in metadata.items():
        if field not in stored:
            additions[field] = value

    if additions:
        target.meta_data.set(additions)

    conflicts = 0
    for field, value in metadata.items():
        if field in stored and stored[field] != value:
            conflicts += 1
            print(
                f" ! Range {source_range.name!r} kept destination metadata for {field!r}"
            )

    return len(additions), conflicts


def sync_labels(source_range, target, source_labels, destination_labels, destination):
    missing_labels = set()

    for label_key in source_range.labels:
        label = source_labels[label_key]
        if label.name not in destination_labels:
            destination_labels[label.name] = destination.labels.create(
                name=label.name, color=label.color
            )

        destination_key = destination_labels[label.name].key
        if destination_key not in target.labels:
            missing_labels.add(destination_key)

    if missing_labels:
        # add_label takes one argument per key. The * passes them all in one call.
        target.add_label(*missing_labels)


def sync_ranges(source: sy.Synnax, destination: sy.Synnax, window: sy.TimeRange):
    ranges = source_ranges(source, window)
    if not ranges:
        print(" > No matching source ranges.")
        return

    # A range name can be reused. Group matches by name, time and parent.
    # defaultdict(list) starts an empty list for each new combination.
    existing_ranges = defaultdict(list)
    for target in destination.ranges.retrieve():
        identity = range_identity(target, target.parent)
        existing_ranges[identity].append(target)

    source_labels = {}
    for label in source.labels.retrieve():
        source_labels[label.key] = label

    destination_labels = {}
    for label in destination.labels.retrieve():
        destination_labels[label.name] = label

    # Each parent must have a destination key before we can copy its children.
    order = TopologicalSorter()
    for source_range in ranges.values():
        if source_range.parent in ranges:
            order.add(source_range.key, source_range.parent)
        else:
            order.add(source_range.key)

    destination_keys = {}
    created = 0
    reused = 0
    failed = 0
    fields_copied = 0
    conflicts = 0

    for key in order.static_order():
        source_range = ranges[key]
        parent_key = destination_keys.get(source_range.parent)
        if source_range.parent is not None and parent_key is None:
            print(f" ! Missing parent for range {source_range.name!r}, skipping it.")
            failed += 1
            continue

        try:
            identity = range_identity(source_range, parent_key)
            matches = existing_ranges[identity]
            if matches:
                # Remove the match so we reuse each destination range at most once.
                target = matches.pop()
                reused += 1
            else:
                target = destination.ranges.create(
                    name=source_range.name,
                    time_range=source_range.time_range,
                    parent=parent_key,
                    color=source_range.color,
                )
                created += 1

            destination_keys[key] = target.key

            added_fields, conflicting_fields = sync_metadata(source_range, target)
            fields_copied += added_fields
            conflicts += conflicting_fields

            if target.color is None and source_range.color is not None:
                destination.ranges.set_color(target.key, source_range.color)

            sync_labels(
                source_range, target, source_labels, destination_labels, destination
            )

        except (sy.Error, KeyError) as error:
            failed += 1
            print(f" ! Could not fully sync range {source_range.name!r} ({key}): {error}")

    print(
        f" > Ranges: {created:,} created, {reused:,} reused, {failed:,} incomplete. "
        f"Metadata: {fields_copied:,} fields copied, {conflicts:,} conflicts."
    )


def print_summary(results):
    copied = 0
    missed = 0

    print(" > Samples by source channel (including indexes)")
    for name, counts in results.items():
        print(f"   {name}: {counts.copied:,} copied, {counts.missed:,} missed")
        copied += counts.copied
        missed += counts.missed

    print(f" > Total samples copied: {copied:,}. {missed:,} samples could not be copied.")


def parse_timespan(value: str) -> sy.TimeSpan:
    # Split a duration like "30m" into the number and its unit.
    match = re.fullmatch(r"([0-9]+)([a-z]+)", value)
    if not match or match.group(2) not in sy.TimeSpan.UNITS:
        raise argparse.ArgumentTypeError("expected a timespan such as 1d, 6h or 30m")

    amount, unit = match.groups()
    try:
        span = int(amount) * sy.TimeSpan.UNITS[unit]
    except ValueError as error:
        raise argparse.ArgumentTypeError("timespan is too large") from error

    if span == 0:
        raise argparse.ArgumentTypeError("timespan must be positive")

    return span


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync Synnax channels and ranges.",
        usage="%(prog)s [-h] [--ranges-only] (timespan | --all)",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--ranges-only",
        action="store_true",
        help="Only copy ranges and metadata. A timespan still reads source timestamps.",
    )

    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "timespan",
        nargs="?",
        type=parse_timespan,
        help="Look back from the latest source sample. Use a positive integer "
        "with d, h, m, s, ms, us or ns (e.g. 1d). Includes overlapping ranges.",
    )
    scope.add_argument(
        "--all",
        action="store_true",
        help="Copy all channels and ranges for all time.",
    )

    return parser.parse_args()


def main():
    args = parse_args()

    print(" > Logging in...")
    source = synnax_login("localhost", 9090, "synnax", "seldon")

    # Even a ranges-only sync needs the latest index timestamp for a timespan.
    channels = []
    if not (args.all and args.ranges_only):
        channels = source_channels(source)

    window = sy.TimeRange.MAX
    if not args.all:
        window = recent_window(source, channels, args.timespan)
        print(f" > Sync window: {window}")

    destination = synnax_login("masamirror.ddns.net", 9090, "root", "[REDACTED]")
    print(" > Logged in successfully!")

    results = None
    if not args.ranges_only:
        results = sync_channels(source, destination, channels, window)

    try:
        print(" > Copying ranges and metadata...")
        sync_ranges(source, destination, window)
    finally:
        if results is not None:
            print_summary(results)


if __name__ == "__main__":
    main()
