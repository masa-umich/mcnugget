# /// script
# requires-python = ">=3.11"
# dependencies = ["synnax==0.62.0", "numpy"]
# ///
"""Import a completed reader export by channel name."""

import argparse
import json
from pathlib import Path
from time import monotonic

import numpy as np
import synnax as sy

from connection import connect


def resolve(client, catalog, columns):
    keys = []
    for name, dtype in columns:
        matches = [ch for ch in catalog if ch.name == name]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous destination channel: {name}")
        if matches:
            ch = matches[0]
            if (
                ch.virtual
                or str(ch.data_type) != dtype
                or ch.is_index != (not keys)
                or (keys and ch.index != keys[0])
            ):
                raise ValueError(f"Incompatible destination channel: {name}")
        else:
            link = {"index": keys[0]} if keys else {"is_index": True}
            ch = client.channels.create(name=name, data_type=dtype, **link)
            catalog.append(ch)
        keys.append(ch.key)
    return keys


def write_chunk(client, keys, arrays):
    times = arrays[0]
    if not len(times) or np.any(times[1:] <= times[:-1]):
        raise ValueError("Expected strictly increasing timestamps")
    # Resume only across an identical prefix. Never overwrite conflicting data.
    interval = sy.TimeRange(int(times[0]), int(times[-1]) + 1)
    existing = client.read(interval, keys)
    offset = len(existing[keys[0]])
    for key, array in zip(keys, arrays, strict=True):
        if len(array) != len(times) or not np.array_equal(
            existing[key].to_numpy(), array[:offset], equal_nan=array.dtype.kind == "f"
        ):
            raise ValueError(
                f"Conflicting or incomplete data for key {key} in {interval}"
            )
    if offset < len(times):
        client.write(int(times[offset]), {k: a[offset:] for k, a in zip(keys, arrays)})
    return len(times) - offset


def upload(client, folder):
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf8"))
    if manifest["version"] != 1:
        raise ValueError("Unsupported export version")
    catalog = client.channels.retrieve()
    total = sum(group["chunks"] for group in manifest["groups"])
    done = rows = 0
    start = monotonic()
    for number, group in enumerate(manifest["groups"]):
        if not group["chunks"]:
            continue
        keys = resolve(client, catalog, group["columns"])
        for chunk in range(group["chunks"]):
            with np.load(folder / f"{number}-{chunk}.npz", allow_pickle=False) as data:
                rows += write_chunk(client, keys, [data[name] for name in data.files])
            done += 1
            eta = (monotonic() - start) * (total - done) / done
            print(f"Processed {done}/{total} chunks, ETA {eta:.0f}s", flush=True)
    print(f"Wrote {rows:,} new rows")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    upload(connect("DESTINATION"), args.folder)
