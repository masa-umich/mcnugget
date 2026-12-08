"""Match channels and copy stored samples between Synnax Cores."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass

import numpy as np
import synnax as sy
from synnax.framer.writer import WriterMode

from .sdk import INSTALLED_SDK, ChannelInfo, CoreReader, Reader

Channel = sy.Channel | ChannelInfo

DEFAULT_CHUNK_SIZE = 100_000


@dataclass
class SyncResult:
    channels: int = 0
    samples_written: int = 0
    bytes_written: int = 0


@dataclass(frozen=True)
class PlannedChannel:
    source: Channel
    destination: Channel | None
    index_name: str | None


def _can_copy(channel: Channel) -> bool:
    # In Synnax 0.49 the Core's own node metrics are stored but aren't marked internal.
    return (
        not channel.internal
        and not channel.virtual
        and not channel.expression
        and not re.fullmatch(r"sy_node_\d+_metrics_.*", channel.name)
    )


def _plan_channels(
    source: Reader, destination: Reader, names: Iterable[str] | None
) -> list[PlannedChannel]:
    source_channels = source.list_channels()
    source_counts = Counter(channel.name for channel in source_channels)
    selected = {
        channel.name: channel for channel in source_channels if _can_copy(channel)
    }
    if isinstance(names, str):
        names = [names]
    if names is not None:
        names = list(dict.fromkeys(names))
        unavailable = set(names) - selected.keys()
        if unavailable:
            raise ValueError(
                f"Unknown or non-archivable source channels: {', '.join(sorted(unavailable))}"
            )
        selected = {name: selected[name] for name in names}

    source_by_key = {channel.key: channel for channel in source_channels}
    index_names = {}
    for channel in list(selected.values()):
        if channel.is_index:
            continue
        index = source_by_key.get(channel.index)
        if index is None or not index.is_index or not _can_copy(index):
            raise ValueError(f"Source channel {channel.name!r} has no archivable index")
        selected[index.name] = index
        index_names[channel.name] = index.name

    destination_channels = destination.list_channels()
    destination_counts = Counter(channel.name for channel in destination_channels)
    destination_by_name = {channel.name: channel for channel in destination_channels}
    ordered = sorted(
        selected.values(), key=lambda channel: (not channel.is_index, channel.name)
    )

    plan = []
    for channel in ordered:
        name = channel.name
        if INSTALLED_SDK == "0.49" and channel.data_type in {"string", "json", "bytes"}:
            raise ValueError(f"Synnax 0.49 cannot store variable-length channel {name!r}")
        if source_counts[name] > 1 or destination_counts[name] > 1:
            raise ValueError(f"Channel name {name!r} is ambiguous")
        index_name = index_names.get(name)
        existing = destination_by_name.get(name)
        if existing is not None:
            index = (
                destination_by_name.get(index_name) if index_name is not None else None
            )
            _validate_channel(channel, existing, index)
        plan.append(PlannedChannel(channel, existing, index_name))
    return plan


def _prepare_channels(
    destination: sy.Synnax, plan: list[PlannedChannel]
) -> list[tuple[Channel, Channel]]:
    prepared = {}
    pairs = []
    for entry in plan:
        channel = entry.source
        target = entry.destination
        if target is None:
            index = prepared[entry.index_name] if entry.index_name is not None else None
            target = destination.channels.create(
                name=channel.name,
                data_type=channel.data_type,
                is_index=channel.is_index,
                index=index.key if index is not None else 0,
                retrieve_if_name_exists=True,
            )
            _validate_channel(channel, target, index)
        prepared[channel.name] = target
        pairs.append((channel, target))
    return pairs


def _validate_channel(
    source: Channel, destination: Channel, index: Channel | None
) -> None:
    if (
        not _can_copy(destination)
        or source.data_type != destination.data_type
        or source.is_index != destination.is_index
        or (not source.is_index and (index is None or destination.index != index.key))
    ):
        raise ValueError(
            f"Destination channel {source.name!r} has incompatible metadata"
        )


def _index_parts(
    reader: Reader, key: int, time_range: sy.TimeRange, chunk_size: int
) -> list[np.ndarray]:
    with closing(reader.iter_series(key, time_range, chunk_size)) as series:
        return [part.to_numpy() for part in series]


def _join_timestamps(parts: list[np.ndarray]) -> np.ndarray:
    if len(parts) == 1:
        return parts[0]
    return np.concatenate(parts) if parts else np.empty(0, dtype=np.int64)


def _series_timestamps(
    reader: Reader, channel: Channel, series: sy.Series, chunk_size: int
) -> np.ndarray:
    if channel.is_index:
        return series.to_numpy()
    if series.time_range is None:
        raise ValueError(f"Missing timestamps for channel {channel.name!r}")
    return _join_timestamps(
        _index_parts(reader, channel.index, series.time_range, chunk_size)
    )


def _sample_view(series: sy.Series) -> np.ndarray:
    # Compare raw samples so a retry also preserves floating-point NaN payloads.
    if series.data_type.is_variable:
        return np.fromiter(series, dtype=object, count=len(series))
    width = len(series.data) // len(series)
    return np.frombuffer(series.data, dtype=f"V{width}")


def _missing_samples(
    destination: Reader,
    channel: Channel,
    source_series: sy.Series,
    timestamps: np.ndarray,
    time_range: sy.TimeRange,
    chunk_size: int,
) -> np.ndarray:
    missing = np.ones(len(source_series), dtype=bool)
    source_samples = _sample_view(source_series)
    with closing(
        destination.iter_series(channel.key, time_range, chunk_size)
    ) as batches:
        for existing in batches:
            existing_timestamps = _series_timestamps(
                destination, channel, existing, chunk_size
            )
            positions = np.searchsorted(timestamps, existing_timestamps)
            if (
                len(positions) != len(existing)
                or np.any(positions >= len(timestamps))
                or not np.array_equal(timestamps[positions], existing_timestamps)
            ):
                raise ValueError(
                    f"Destination timestamps conflict on channel {channel.name!r}"
                )
            if not np.array_equal(source_samples[positions], _sample_view(existing)):
                raise ValueError(
                    f"Destination samples conflict on channel {channel.name!r}"
                )
            missing[positions] = False
    return missing


def _missing_runs(
    missing: np.ndarray, index_parts: list[np.ndarray]
) -> Iterator[tuple[int, int]]:
    # A data-only writer must stay within a contiguous destination index series.
    offset = 0
    for part in index_parts:
        stop = offset + len(part)
        edges = np.flatnonzero(
            np.diff(missing[offset:stop], prepend=False, append=False)
        )
        for start, end in edges.reshape(-1, 2):
            yield offset + int(start), offset + int(end)
        offset = stop


def _copy_series(
    source: Reader,
    destination: CoreReader,
    source_channel: Channel,
    destination_channel: Channel,
    series: sy.Series,
    chunk_size: int,
    writer_mode: WriterMode,
) -> Iterator[tuple[int, int]]:
    timestamps = _series_timestamps(source, source_channel, series, chunk_size)
    if len(timestamps) != len(series) or np.any(timestamps[1:] <= timestamps[:-1]):
        raise ValueError(
            f"Cannot align source samples on channel {source_channel.name!r}"
        )

    time_range = sy.TimeRange(int(timestamps[0]), int(timestamps[-1]) + 1)
    missing = _missing_samples(
        destination, destination_channel, series, timestamps, time_range, chunk_size
    )
    if not np.any(missing):
        return

    if destination_channel.is_index:
        index_parts = [timestamps]
    else:
        index_parts = _index_parts(
            destination, destination_channel.index, time_range, chunk_size
        )
        if not np.array_equal(_join_timestamps(index_parts), timestamps):
            raise ValueError(
                f"Destination index conflicts on channel {destination_channel.name!r}"
            )

    variable = series.data_type.is_variable
    if not variable:
        sample_width = len(series.data) // len(series)
    for start, end in _missing_runs(missing, index_parts):
        if variable:
            data = series[start:end].data
        else:
            data = series.data[start * sample_width : end * sample_width]
        with destination.client.open_writer(
            start=int(timestamps[start]),
            channels=[destination_channel.key],
            mode=writer_mode,
            err_on_unauthorized=True,
            strict=True,
        ) as writer:
            writer.write(
                {destination_channel.key: sy.Series(data, data_type=series.data_type)}
            )
            writer.commit()
        yield end - start, len(data)


def sync(
    source: sy.Synnax | Reader,
    destination: sy.Synnax,
    time_range: sy.TimeRange,
    channels: Iterable[str] | None = None,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    stream_writes: bool = False,
    on_progress: Callable[[SyncResult], None] | None = None,
    on_start: Callable[[int], None] | None = None,
) -> SyncResult:
    """Copy samples in [start, end) using already connected Synnax clients.

    Channels are matched by name. Existing identical samples are skipped, and
    conflicting samples raise an error. Each completed write can be retried safely.
    Set stream_writes to publish newly copied samples to live subscribers.
    """
    if time_range.start >= time_range.end or chunk_size <= 0:
        raise ValueError("Use a start before end and a positive chunk size")
    source_reader = CoreReader(source) if isinstance(source, sy.Synnax) else source
    if isinstance(source_reader, CoreReader) and source_reader.client is destination:
        raise ValueError("Connect to separate source and destination clusters")
    destination_reader = CoreReader(destination)
    plan = _plan_channels(source_reader, destination_reader, channels)
    pairs = _prepare_channels(destination, plan)
    writer_mode = WriterMode.PERSIST_STREAM if stream_writes else WriterMode.PERSIST
    if on_start is not None:
        on_start(len(pairs))
    result = SyncResult()
    for source_channel, destination_channel in pairs:
        with closing(
            source_reader.iter_series(source_channel.key, time_range, chunk_size)
        ) as batches:
            for series in batches:
                for samples, size in _copy_series(
                    source_reader,
                    destination_reader,
                    source_channel,
                    destination_channel,
                    series,
                    chunk_size,
                    writer_mode,
                ):
                    result.samples_written += samples
                    result.bytes_written += size
                    if on_progress is not None:
                        on_progress(result)
        result.channels += 1
        if on_progress is not None:
            on_progress(result)
    return result
