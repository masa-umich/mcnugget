"""Seed or verify synthetic telemetry on the disposable Podman servers."""

import sys

import numpy as np
import synnax as sy

START = 1_700_000_000_000_000_000
STEP = 100_000
ROWS = 250_000


def simulate(client, batches, verify):
    def channel(name, **kwargs):
        if verify:
            return client.channels.retrieve(name)
        return client.channels.create(name=name, **kwargs)

    clock = channel("demo_time", data_type="timestamp", is_index=True)
    sensors = [
        channel(f"demo_{j}", data_type="float64", index=clock.key) for j in range(8)
    ]
    for batch in range(batches):
        n = np.arange(batch * ROWS, (batch + 1) * ROWS)
        timestamps = START + STEP * n
        data = {clock.key: timestamps}
        for j, sensor in enumerate(sensors):
            data[sensor.key] = n.astype(np.float64) + j / 8
        start = int(timestamps[0])
        if verify:
            frame = client.read(sy.TimeRange(start, start + STEP * ROWS), list(data))
            for key, expected in data.items():
                np.testing.assert_array_equal(frame[key].to_numpy(), expected)
        else:
            client.write(start, data)
    print(f"{batches * ROWS:,} rows, {batches * ROWS * 72:,} bytes")


if __name__ == "__main__":
    mode, count = sys.argv[1:]
    if mode not in ("seed", "verify"):
        raise ValueError("expected seed or verify")
    verify = mode == "verify"
    client = sy.Synnax(
        host="127.0.0.1",
        port=19620 if verify else 19498,
        username="synnax",
        password="seldon",
        secure=False,
    )
    simulate(client, int(count), verify)
