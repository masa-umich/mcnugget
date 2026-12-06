"""Copy paced synthetic data so test observers can watch Synnax Console."""

from contextlib import closing
from time import sleep

import numpy as np
import synnax as sy

from synnax_sync import SyncResult, sync

CHANNEL_NAME = "sync_demo_temperature"
INDEX_NAME = "sync_demo_time"
SAMPLE_COUNT = 24
SAMPLE_INTERVAL = 250 * sy.TimeSpan.MILLISECOND


def run_console_demo(source_port: int, destination_port: int) -> None:
    with (
        closing(
            sy.Synnax(
                host="127.0.0.1", port=source_port, username="synnax", password="seldon"
            )
        ) as source,
        closing(
            sy.Synnax(
                host="127.0.0.1",
                port=destination_port,
                username="synnax",
                password="seldon",
            )
        ) as destination,
    ):
        for core in (source, destination):
            index = core.channels.create(name=INDEX_NAME, is_index=True)
            core.channels.create(
                name=CHANNEL_NAME, index=index.key, data_type=sy.DataType.FLOAT64
            )

        print(
            f"Open {CHANNEL_NAME} on the destination Core in Synnax Console. "
            "Use a live line plot with a one-minute window."
        )
        input("Press Enter to start the demo and tests...")

        # Place the whole range just before the transfer so it is eligible to copy.
        end = int(sy.TimeStamp.now())
        start = end - SAMPLE_COUNT * int(SAMPLE_INTERVAL)
        timestamps = start + np.arange(SAMPLE_COUNT, dtype=np.int64) * int(
            SAMPLE_INTERVAL
        )
        temperatures = 22.0 + 3.0 * np.sin(np.linspace(0, 2 * np.pi, SAMPLE_COUNT))
        source.write(
            start,
            {
                INDEX_NAME: sy.Series(timestamps, data_type=sy.DataType.TIMESTAMP),
                CHANNEL_NAME: temperatures,
            },
        )

        displayed = 0

        def show_progress(result: SyncResult) -> None:
            nonlocal displayed
            copied = result.samples_written - SAMPLE_COUNT
            if copied > displayed:
                print(
                    f"Transferred {copied}/{SAMPLE_COUNT} temperature samples.",
                    flush=True,
                )
                displayed = copied
                if copied < SAMPLE_COUNT:
                    sleep(0.5)

        sync(
            source,
            destination,
            sy.TimeRange(start, end),
            [CHANNEL_NAME],
            chunk_size=2,
            stream_writes=True,
            on_progress=show_progress,
        )
