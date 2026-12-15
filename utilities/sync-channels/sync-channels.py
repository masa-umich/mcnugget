#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "numpy",
#     "synnax==0.62.1",
# ]
# ///

# This is a slightly hacky script I am making to copy and merge synnax channel data

import re
from bisect import bisect_right

import numpy as np
import synnax as sy


NODE_METRICS = re.compile(r"sy_node_\d+_metrics(?:_|$)")
CHUNK_SIZE = 500_000
WRITE_ERRORS = (sy.ValidationError, sy.ContiguityError, sy.NotFoundError)


def synnax_login(port: int, user: str, password: str) -> sy.Synnax:
    try:
        client = sy.Synnax(
            host="localhost", # always local host for now
            port=port,
            username=user,
            password=password,
        )
    except Exception as e:
        raise Exception(f"Could not connect to Synnax at localhost:{port}, are you sure you're connected?")
    return client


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


def write_runs(target, series, stamps, slots):
    """Negative slots are already present or unavailable. Split at every gap."""
    def retry(lo, hi):
        try:
            target.write(int(stamps[lo]), series[lo:hi])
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


def recover_series(target, series, source_index, dest_index, *, src, dest):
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
    return missed + write_runs(target, series, stamps, slots)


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


def sync_index_part(target, series, existing, *, dest):
    """Return missed samples and whether data needs exact timestamp matching."""
    stamps = series.to_numpy()
    if not existing:
        try:
            target.write(int(stamps[0]), series)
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
    return write_runs(target, series, stamps, slots), extra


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


def sync_channels(src: sy.Synnax, dest: sy.Synnax) -> int:
    # Virtual channels have no stored samples to copy.
    channels = [
        ch for ch in src.channels.retrieve()
        if not ch.virtual and not NODE_METRICS.match(ch.name)
    ]
    # Resolve each source index locally, then match it by name on the destination.
    indexes = {ch.key: ch for ch in channels if ch.is_index}
    existing = {ch.name: ch for ch in dest.channels.retrieve()}
    targets = {}
    channels.sort(key=lambda ch: not ch.is_index)

    for ch in channels:
        index = 0
        if not ch.is_index and ch.index:
            index = targets[indexes[ch.index].name].key
        target = existing.get(ch.name) or dest.channels.create(
            name=ch.name,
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
            raise ValueError(f"Incompatible destination channel: {ch.name}")
        targets[ch.name] = target

    # Index coverage must be established before using time ranges to skip data.
    missed = 0
    incomplete = set()
    mixed = set()
    index_bounds = {}
    for ch in channels:
        print(f" > Copying {ch.name}...")
        target = targets[ch.name]
        source_index = indexes.get(ch.index)
        dest_index = targets[source_index.name] if source_index else None
        starts, ends = [], []
        bounds = sy.TimeRange.MAX
        if (
            not ch.is_index and source_index and ch.name in existing
            and ch.index not in incomplete
        ):
            bounds = index_bounds.get(ch.index, sy.TimeRange.MAX)
            starts, ends = coverage(dest, target, bounds)

        for series, overlap in source_parts(src, ch, starts, ends, bounds):
            start = int(series.time_range.start)
            try:
                if ch.is_index:
                    first = index_bounds.get(ch.key, series.time_range).start
                    index_bounds[ch.key] = sy.TimeRange(first, series.time_range.end)
                    lost, extra = sync_index_part(
                        target, series, ch.name in existing, dest=dest
                    )
                    if extra:
                        mixed.add(ch.key)
                else:
                    if (
                        start and not overlap
                        and ch.index not in mixed and ch.index not in incomplete
                    ):
                        try:
                            target.write(start, series)
                            continue
                        except WRITE_ERRORS as exc:
                            print(f" ! Retrying {ch.name} at {start} in segments: {exc}")
                    lost = recover_series(
                        target, series, source_index, dest_index, src=src, dest=dest
                    )
            except WRITE_ERRORS as exc:
                print(f" ! Could not recover {ch.name} at {start}: {exc}")
                lost = len(series)
            if lost:
                if ch.is_index:
                    incomplete.add(ch.key)
                print(f" ! {ch.name}: could not copy {lost} of {len(series)} samples at {start}")
                missed += lost
    return missed


def main():
    print(" > Logging in...")
    src_cluster = synnax_login(8080, "synnax", "seldon")
    dest_cluster = synnax_login(9090, "root", "[REDACTED]")
    print(" > Logged in successfully!")
    missed = sync_channels(src_cluster, dest_cluster)
    print(f" > Sync complete. {missed} samples could not be copied.")

if __name__ == "__main__":
    main()
