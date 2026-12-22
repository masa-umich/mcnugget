#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "numpy",
#     "synnax==0.62.1",
# ]
# ///

# This is a slightly hacky script I am making to copy and merge synnax channel data

import argparse
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from graphlib import TopologicalSorter

import numpy as np
import synnax as sy


NODE_METRICS = re.compile(r"sy_node_\d+_metrics(?:_|$)")
# Legacy source index name -> destination index name.
INDEX_ALIASES = {"gse_ai_time": "gse_sensor_time"}
CHUNK_SIZE = 500_000
WRITE_ERRORS = (sy.ValidationError, sy.ContiguityError, sy.NotFoundError)


def synnax_login(host:str, port: int, user: str, password: str) -> sy.Synnax:
    try:
        client = sy.Synnax(
            host=host, # always local host for now
            port=port,
            username=user,
            password=password,
        )
    except Exception as e:
        raise Exception(f"Could not connect to Synnax at localhost:{port}, are you sure you're connected?")
    return client


@dataclass
class SampleCounts:
    copied: int = 0
    missed: int = 0

    def write(self, target, start, series):
        target.write(start, series)
        self.copied += len(series)


def positions(series):
    # Alignment is a packed unsigned 64-bit (domain, offset) pair.
    return np.uint64(series.alignment) + np.arange(
        len(series), dtype=np.uint64
    ) * np.uint64(series.alignment_multiple)


def lookup(sorted_values, keys):
    """Find exact matches without rounding timestamps in a gap."""
    offsets = np.searchsorted(sorted_values, keys)
    found = offsets < sorted_values.size
    found[found] = sorted_values[offsets[found]] == keys[found]
    return offsets, found


def read_range(cluster, channel, tr):
    """A failed range lookup doesn't prove the whole interval is empty."""
    try:
        return channel.read(tr)
    except sy.NotFoundError:
        with cluster.open_iterator(tr, channel.key, chunk_size=CHUNK_SIZE) as it:
            return sy.MultiSeries([part for frame in it for _, part in frame.items()])


def write_runs(target, series, stamps, slots, counts):
    """Negative slots are already present or unavailable. Split at every gap."""
    def retry(lo, hi):
        try:
            counts.write(target, int(stamps[lo]), series[lo:hi])
            return 0
        except WRITE_ERRORS as exc:
            message = str(exc).lower()
            can_split = (
                isinstance(exc, sy.ContiguityError)
                or "discontinuous" in message
                or "start timestamp" in message
                or "time range not found" in message
            )
            if hi - lo == 1 or not can_split:
                print(f" ! {target.name} at {stamps[lo]}: {exc}")
                return hi - lo
            mid = (lo + hi) // 2
            return retry(lo, mid) + retry(mid, hi)

    wanted = slots >= 0
    consecutive = (np.diff(slots) == 1) & wanted[:-1] & wanted[1:]
    starts = np.flatnonzero(wanted & ~np.r_[False, consecutive])
    ends = np.flatnonzero(wanted & ~np.r_[consecutive, False]) + 1
    return sum(retry(int(lo), int(hi)) for lo, hi in zip(starts, ends))


def recover_series(target, series, source_index, dest_index, *, src, dest, counts):
    """Match samples by timestamp, using alignments only within each cluster."""
    tr = series.time_range
    if source_index is None:
        print(f" ! {target.name}: missing index for retry")
        return len(series)

    source = read_range(src, source_index, tr)
    if not len(source):
        return len(series)
    source_positions = np.concatenate([positions(part) for part in source.series])
    offsets, valid = lookup(source_positions, positions(series))
    stamps = np.zeros(len(series), dtype=np.int64)
    stamps[valid] = source.to_numpy()[offsets[valid]]

    index = read_range(dest, dest_index, tr)
    if not len(index):
        return len(series)
    offsets, found = lookup(index.to_numpy(), stamps)
    valid &= found
    missed = len(series) - int(valid.sum())
    occupied = read_range(dest, target, tr).series
    if occupied:
        # Map each occupied interval into destination index positions.
        dest_positions = np.concatenate([positions(part) for part in index.series])
        present = np.zeros(len(index), dtype=bool)
        for part in occupied:
            lo = np.searchsorted(dest_positions, np.uint64(part.alignment))
            hi = np.searchsorted(dest_positions, np.uint64(int(part.alignment) + len(part)))
            present[lo:hi] = True
        valid[valid] = ~present[offsets[valid]]

    # Synnax interprets a zero start as unspecified for a data-only write.
    # Never shift that sample onto the following timestamp.
    zero = valid & (stamps == 0)
    if zero.any():
        print(f" ! {target.name}: cannot write a data-only sample at timestamp 0")
        missed += int(zero.sum())
        valid[zero] = False

    # Split writes at index boundaries even when the timestamps are adjacent.
    boundaries = np.cumsum([len(part) for part in index.series[:-1]])
    slots = offsets + np.searchsorted(boundaries, offsets, side="right")
    slots[~valid] = -1
    return missed + write_runs(target, series, stamps, slots, counts)


def coverage(dest, target, bounds=sy.TimeRange.MAX):
    """Keep only interval boundaries, not the destination's sample buffers."""
    starts, ends = [], []
    next_position = None
    with dest.open_iterator(bounds, target.key, chunk_size=CHUNK_SIZE) as it:
        for frame in it:
            for _, part in frame.items():
                if not len(part):
                    continue
                start, end = int(part.time_range.start), int(part.time_range.end)
                # Consecutive positions on the same index have no intervening
                # sample, even when their timestamps are far apart.
                if ends and (start <= ends[-1] or int(part.alignment) == next_position):
                    ends[-1] = max(ends[-1], end)
                else:
                    starts.append(start)
                    ends.append(end)
                next_position = int(part.alignment) + len(part)
    return starts, ends


def missing_ranges(starts, ends, bounds=sy.TimeRange.MAX):
    # For fragmented channels, a single sequential scan costs less than
    # opening thousands of iterators. Check coverage per series in that case.
    if len(starts) > 64:
        yield bounds
        return
    for start, end in zip([bounds.start, *ends], [*starts, bounds.end]):
        if start < end:
            yield sy.TimeRange(start, end)


def sync_index_part(target, series, existing, *, dest, counts):
    """Return missed samples and whether data needs exact timestamp matching."""
    stamps = series.to_numpy()
    if not existing:
        try:
            counts.write(target, int(stamps[0]), series)
            return 0, False
        except WRITE_ERRORS:
            pass  # Check for partial writes before retrying.

    stored = read_range(dest, target, series.time_range).to_numpy(dtype=np.int64)
    if np.array_equal(stamps, stored):
        return 0, False
    offsets, present = lookup(stored, stamps)
    extra = int(present.sum()) != stored.size
    # Break at existing destination timestamps, including ones absent at source.
    slots = np.arange(len(stamps)) + offsets
    slots[present] = -1
    return write_runs(target, series, stamps, slots, counts), extra


def source_parts(src, ch, starts, ends, bounds):
    for tr in missing_ranges(starts, ends, bounds):
        with src.open_iterator(tr, ch.key, chunk_size=CHUNK_SIZE) as iterator:
            for frame in iterator:
                for _, series in frame.items():
                    if not len(series):
                        continue
                    span = series.time_range
                    pos = bisect_right(ends, int(span.start))
                    overlap = pos < len(starts) and starts[pos] < span.end
                    if overlap and starts[pos] <= span.start and ends[pos] >= span.end:
                        continue
                    yield series, overlap


def source_channels(src: sy.Synnax) -> list[sy.Channel]:
    # Virtual channels have no stored samples to copy.
    return [
        ch for ch in src.channels.retrieve()
        if not ch.virtual and not NODE_METRICS.match(ch.name)
    ]


def recent_window(
    src: sy.Synnax, channels: list[sy.Channel], span: sy.TimeSpan
) -> sy.TimeRange:
    indexes = [ch.key for ch in channels if ch.is_index]
    if not indexes:
        raise SystemExit("No source indexes to determine the latest recording.")
    latest = src.read_latest(indexes, n=1)
    last = max((int(s[-1]) for _, s in latest.items() if len(s)), default=None)
    if last is None:
        raise SystemExit("No recorded source samples to determine the sync window.")
    # Synnax excludes the end of a time range. Include the newest sample.
    end = last + 1
    return sy.TimeRange(max(0, end - int(span)), end)


def sync_channels(
    src: sy.Synnax, dest: sy.Synnax, channels: list[sy.Channel], window: sy.TimeRange
) -> dict[str, SampleCounts]:
    # Resolve each source index locally, then match it by name on the destination.
    indexes = {ch.key: ch for ch in channels if ch.is_index}
    channels.sort(key=lambda ch: not ch.is_index)
    sources_by_dest_name = {}
    for ch in channels:
        name = INDEX_ALIASES.get(ch.name, ch.name) if ch.is_index else ch.name
        if name in sources_by_dest_name:
            raise ValueError(
                f"Source channels {sources_by_dest_name[name].name!r} and {ch.name!r} "
                f"both map to {name!r}. Check INDEX_ALIASES and source names."
            )
        sources_by_dest_name[name] = ch

    existing = {}
    dest_names = {}
    for ch in dest.channels.retrieve():
        if ch.name in sources_by_dest_name and ch.name in existing:
            raise ValueError(f"Multiple destination channels named {ch.name!r}")
        existing[ch.name] = ch
        dest_names[ch.key] = ch.name
    targets = {}

    for name, ch in sources_by_dest_name.items():
        index = 0
        if not ch.is_index and ch.index:
            index = targets[indexes[ch.index].name].key
        target = existing.get(name) or dest.channels.create(
            name=name,
            data_type=ch.data_type,
            is_index=ch.is_index,
            index=index,
            retrieve_if_name_exists=True,
        )
        if (
            target.virtual
            or target.data_type != ch.data_type
            or target.is_index != ch.is_index
            or (not ch.is_index and target.index != index)
        ):
            raise ValueError(
                f"Incompatible destination channel {name!r} for source {ch.name!r}. "
                f"Expected type={ch.data_type}, is_index={ch.is_index}, "
                f"index={dest_names.get(index)}, virtual=False. "
                f"Found type={target.data_type}, is_index={target.is_index}, "
                f"index={dest_names.get(target.index)}, virtual={target.virtual}."
            )
        dest_names[target.key] = target.name
        targets[ch.name] = target

    # Index coverage must be established before using time ranges to skip data.
    results = {}
    incomplete = set()
    mixed = set()
    index_bounds = {}
    for ch in channels:
        target = targets[ch.name]
        counts = results[ch.name] = SampleCounts()
        mapping = f" -> {target.name}" if target.name != ch.name else ""
        print(f" > Copying {ch.name}{mapping}...")
        source_index = indexes.get(ch.index)
        dest_index = targets[source_index.name] if source_index else None
        starts, ends = [], []
        bounds = window
        if (
            not ch.is_index and source_index and target.name in existing
            and ch.index not in incomplete
        ):
            bounds = index_bounds.get(ch.index, window).clamp(window)
            starts, ends = coverage(dest, target, bounds)

        for series, overlap in source_parts(src, ch, starts, ends, bounds):
            start = int(series.time_range.start)
            try:
                if ch.is_index:
                    first = index_bounds.get(ch.key, series.time_range).start
                    index_bounds[ch.key] = sy.TimeRange(first, series.time_range.end)
                    lost, extra = sync_index_part(
                        target, series, target.name in existing, dest=dest, counts=counts
                    )
                    if extra:
                        mixed.add(ch.key)
                else:
                    if (
                        start and not overlap
                        and ch.index not in mixed and ch.index not in incomplete
                    ):
                        try:
                            counts.write(target, start, series)
                            continue
                        except WRITE_ERRORS as exc:
                            print(f" ! Retrying {ch.name} at {start} in segments: {exc}")
                    lost = recover_series(
                        target, series, source_index, dest_index, src=src, dest=dest, counts=counts
                    )
            except WRITE_ERRORS as exc:
                print(f" ! Could not recover {ch.name} at {start}: {exc}")
                lost = len(series)
            if lost:
                if ch.is_index:
                    incomplete.add(ch.key)
                print(f" ! {ch.name}: could not copy {lost} of {len(series)} samples at {start}")
                counts.missed += lost
    return results


def range_identity(rng, parent):
    return rng.name, int(rng.time_range.start), int(rng.time_range.end), parent


def sync_ranges(src: sy.Synnax, dest: sy.Synnax, window: sy.TimeRange):
    ranges = {r.key: r for r in src.ranges.retrieve()}
    if window != sy.TimeRange.MAX:
        # Keep original range boundaries and the ancestors of overlapping ranges.
        selected = {}
        for r in ranges.values():
            if not r.time_range.overlaps_with(window):
                continue
            current = r
            while current is not None and current.key not in selected:
                selected[current.key] = current
                current = ranges.get(current.parent)
        ranges = selected
    if not ranges:
        print(" > No matching source ranges.")
        return

    # A range name can be reused. Match each destination range at most once.
    existing = defaultdict(list)
    for r in dest.ranges.retrieve():
        existing[range_identity(r, r.parent)].append(r)
    labels = {label.key: label for label in src.labels.retrieve()}
    dest_labels = {label.name: label for label in dest.labels.retrieve()}
    parents = {}
    created = reused = failed = conflicts = fields_copied = 0
    order = TopologicalSorter({
        r.key: [r.parent] if r.parent in ranges else [] for r in ranges.values()
    })
    for key in order.static_order():
        r = ranges[key]
        if r.parent is not None and r.parent not in parents:
            print(f" ! Missing parent for range {r.name!r}, skipping it.")
            failed += 1
            continue
        parent = parents.get(r.parent)
        try:
            matches = existing[range_identity(r, parent)]
            if matches:
                target = matches.pop()
                reused += 1
            else:
                target = dest.ranges.create(
                    name=r.name, time_range=r.time_range, parent=parent, color=r.color
                )
                created += 1
            parents[key] = target.key

            metadata = r.meta_data.get([])
            if metadata:
                stored = target.meta_data.get([])
                additions = {k: v for k, v in metadata.items() if k not in stored}
                if additions:
                    target.meta_data.set(additions)
                    fields_copied += len(additions)
                for k in metadata.keys() & stored.keys():
                    if metadata[k] != stored[k]:
                        conflicts += 1
                        print(f" ! Range {r.name!r} kept destination metadata for {k!r}")

            if target.color is None and r.color is not None:
                dest.ranges.set_color(target.key, r.color)
            missing_labels = set()
            for label_key in r.labels:
                label = labels[label_key]
                if label.name not in dest_labels:
                    dest_labels[label.name] = dest.labels.create(
                        name=label.name, color=label.color
                    )
                dest_key = dest_labels[label.name].key
                if dest_key not in target.labels:
                    missing_labels.add(dest_key)
            if missing_labels:
                target.add_label(*missing_labels)
        except (sy.Error, KeyError) as exc:
            failed += 1
            print(f" ! Could not fully sync range {r.name!r} ({r.key}): {exc}")
    print(
        f" > Ranges: {created:,} created, {reused:,} reused, {failed:,} incomplete. "
        f"Metadata: {fields_copied:,} fields copied, {conflicts:,} conflicts."
    )


def print_summary(results):
    print(" > Samples by source channel (including indexes)")
    for name, counts in results.items():
        print(f"   {name}: {counts.copied:,} copied, {counts.missed:,} missed")
    copied = sum(c.copied for c in results.values())
    missed = sum(c.missed for c in results.values())
    print(f" > Total samples copied: {copied:,}. {missed:,} samples could not be copied.")


def parse_timespan(value: str) -> sy.TimeSpan:
    match = re.fullmatch(r"([0-9]+)([a-z]+)", value)
    if not match or match[2] not in sy.TimeSpan.UNITS:
        raise argparse.ArgumentTypeError("expected a timespan such as 1d, 6h or 30m")
    try:
        span = int(match[1]) * sy.TimeSpan.UNITS[match[2]]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timespan is too large") from exc
    if span == 0:
        raise argparse.ArgumentTypeError("timespan must be positive")
    return span


def main():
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
    args = parser.parse_args()

    print(" > Logging in...")
    src_cluster = synnax_login("localhost", 9090, "synnax", "seldon")
    channels = [] if args.all and args.ranges_only else source_channels(src_cluster)
    window = sy.TimeRange.MAX
    if not args.all:
        window = recent_window(src_cluster, channels, args.timespan)
        print(f" > Sync window: {window}")
    dest_cluster = synnax_login("masamirror.ddns.net", 9090, "root", "[REDACTED]")
    print(" > Logged in successfully!")
    results = None
    if not args.ranges_only:
        results = sync_channels(src_cluster, dest_cluster, channels, window)
    try:
        print(" > Copying ranges and metadata...")
        sync_ranges(src_cluster, dest_cluster, window)
    finally:
        if results is not None:
            print_summary(results)


if __name__ == "__main__":
    main()
