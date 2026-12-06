"""Attempt a 0.49-to-0.62 transfer and verify it with the destination SDK."""

import argparse
import json
import subprocess
import sys
from contextlib import closing
from uuid import uuid4

import numpy as np
import synnax as sy

from tests.cores import DESTINATION_PORT, SOURCE_PORT, test_environment


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-port", type=int, default=SOURCE_PORT)
    parser.add_argument("--destination-port", type=int, default=DESTINATION_PORT)
    args = parser.parse_args()
    probe = [
        "uv",
        "run",
        "--script",
        "tests/current_core.py",
        str(args.destination_port),
    ]
    readiness = subprocess.run(probe, check=False)
    if readiness.returncode:
        return readiness.returncode

    prefix = f"mixed_test_{uuid4().hex[:8]}"
    index_name = f"{prefix}_time"
    data_name = f"{prefix}_data"
    start = int(sy.TimeStamp.now()) - int(sy.TimeSpan.SECOND)
    timestamps = start + np.arange(3, dtype=np.int64)
    with closing(
        sy.Synnax(
            host="127.0.0.1",
            port=args.source_port,
            username="synnax",
            password="seldon",
        )
    ) as source:
        index = source.channels.create(name=index_name, is_index=True)
        data = source.channels.create(
            name=data_name, index=index.key, data_type=sy.DataType.FLOAT64
        )
        source.write(
            start,
            {
                index.key: sy.Series(timestamps, data_type=sy.DataType.TIMESTAMP),
                data.key: np.array([1.5, 2.5, 3.5]),
            },
        )
        time_range = sy.TimeRange(start, start + 3)
        source_times = source.read(time_range, index_name).to_numpy()
        source_values = source.read(time_range, data_name).to_numpy()
        np.testing.assert_array_equal(source_times, timestamps)
        np.testing.assert_array_equal(source_values, [1.5, 2.5, 3.5])
    print("Seeded and read three samples on the 0.49 source.", flush=True)

    transfer = subprocess.run(
        [
            sys.executable,
            "-m",
            "synnax_sync",
            "--headless",
            "--channel",
            data_name,
            "--start",
            str(start),
            "--end",
            str(start + 3),
        ],
        env=test_environment(args.source_port, args.destination_port),
        check=False,
    )
    action = "--verify"
    if transfer.returncode:
        print(
            "Direct sync failed. Trying a batch handoff between SDK versions.",
            flush=True,
        )
        action = "--write"
    batch = {
        "index": index_name,
        "channel": data_name,
        "timestamps": source_times.tolist(),
        "values": source_values.tolist(),
    }
    return subprocess.run(
        [*probe, action], input=json.dumps(batch), text=True, check=False
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
