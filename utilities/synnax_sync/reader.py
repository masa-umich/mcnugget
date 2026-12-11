# /// script
# requires-python = ">=3.11"
# dependencies = ["synnax==0.49.0", "numpy"]
# ///
"""Export a half-open nanosecond interval into a new directory."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

import numpy as np
import synnax as sy

from connection import connect


def discover(client):
    # 0.49's public retrieve([]) short-circuits without contacting Core.
    from synnax.channel.retrieve import _Request, _Response, send_required

    transport = client.channels._retriever._retriever._client
    return send_required(transport, "/channel/retrieve", _Request(), _Response).channels


def groups(client, names):
    channels = discover(client)
    indexes = {ch.key: ch for ch in channels if ch.is_index}
    wanted = set(names)
    selected = defaultdict(list)
    seen = set()
    for ch in channels:
        if ch.virtual or ch.name.startswith("sy_"):
            continue
        if wanted and ch.name not in wanted:
            continue
        if ch.name in seen:
            raise ValueError(f"Ambiguous channel name: {ch.name}")
        seen.add(ch.name)
        group = selected[ch.index]
        if not ch.is_index:
            group.append(ch)
    if wanted - seen:
        raise ValueError(f"Unknown or unsupported channels: {sorted(wanted - seen)}")
    for key, values in selected.items():
        index = indexes[key]
        if sum(ch.name == index.name for ch in channels) != 1:
            raise ValueError(f"Ambiguous index name: {index.name}")
        yield [index, *values]


def export(client, folder, start, end, names):
    if start >= end:
        raise ValueError("start must precede end")
    schema = list(groups(client, names))
    folder.mkdir()
    manifest = {"version": 1, "start": start, "end": end, "groups": []}
    for number, group in enumerate(schema):
        columns = [[ch.name, str(ch.data_type)] for ch in group]
        keys = [ch.key for ch in group]
        chunks = 0
        with client.open_iterator(
            sy.TimeRange(start, end), keys, chunk_size=250_000
        ) as frames:
            for frame in frames:
                if any(key not in frame or not len(frame[key]) for key in keys):
                    raise ValueError(f"Missing samples on shared index {group[0].name}")
                arrays = [frame[key].to_numpy() for key in keys]
                if len({len(a) for a in arrays}) != 1 or any(
                    a.dtype.hasobject for a in arrays
                ):
                    raise ValueError(f"Unaligned or object data for {columns}")
                np.savez(folder / f"{number}-{chunks}.npz", *arrays)
                chunks += 1
        manifest["groups"].append({"columns": columns, "chunks": chunks})
        print(f"Read {chunks} chunks for {group[0].name}", flush=True)
    # The writer only accepts completed exports.
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("start", type=int)
    parser.add_argument("end", type=int)
    parser.add_argument("channels", nargs="*")
    args = parser.parse_args()
    export(connect("SOURCE"), args.folder, args.start, args.end, args.channels)
