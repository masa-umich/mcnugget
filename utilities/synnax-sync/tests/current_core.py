# /// script
# requires-python = ">=3.13"
# dependencies = ["numpy>=2,<3", "synnax==0.62.0"]
# ///
"""Verify a small transfer using the destination's own SDK."""

import argparse
import json
import sys
from contextlib import closing

import numpy as np
import synnax as sy


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument(
        "--verify", action="store_true", help="verify a batch from stdin"
    )
    parser.add_argument(
        "--write", action="store_true", help="write the batch before verifying it"
    )
    args = parser.parse_args()
    try:
        with closing(
            sy.Synnax(
                host="127.0.0.1", port=args.port, username="synnax", password="seldon"
            )
        ) as client:
            client.channels.retrieve(limit=1)
            if not (args.verify or args.write):
                print("Synnax 0.62 API can read destination channel metadata.")
                return 0
            batch = json.load(sys.stdin)
            index_name = batch["index"]
            data_name = batch["channel"]
            timestamps = np.array(batch["timestamps"], dtype=np.int64)
            values = np.array(batch["values"], dtype=np.float64)
            start = int(timestamps[0])
            time_range = sy.TimeRange(start, int(timestamps[-1]) + 1)
            if args.write:
                # Use separate channels in case the legacy client made a partial write.
                index_name += "_handoff"
                data_name += "_handoff"
                index = client.channels.create(name=index_name, is_index=True)
                channel = client.channels.create(
                    name=data_name, index=index.key, data_type=sy.DataType.FLOAT64
                )
                client.write(
                    start,
                    {
                        index.key: sy.Series(
                            timestamps, data_type=sy.DataType.TIMESTAMP
                        ),
                        channel.key: values,
                    },
                )
            np.testing.assert_array_equal(
                client.read(time_range, index_name).to_numpy(), timestamps
            )
            np.testing.assert_array_equal(
                client.read(time_range, data_name).to_numpy(), values
            )
    except sy.MissingLicense:
        print(
            "The 0.62 destination has no active license. Activate it in Synnax "
            "Console or restart with the full signed key in mcnugget/.env "
            "(SYNNAX_LICENSE_KEY).",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # noqa: BLE001 - Show the Core's API failure in this probe.
        print(f"Synnax 0.62 API: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print("Verified copied timestamps and values with the Synnax 0.62 SDK.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
