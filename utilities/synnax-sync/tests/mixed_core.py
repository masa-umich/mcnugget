"""Test version selection, mixed-version transfer, and retry."""

import argparse
import json
import subprocess
import sys
from contextlib import closing
from dataclasses import asdict, dataclass
from uuid import uuid4

import numpy as np
import synnax as sy

from synnax_sync.sdk import sdk_entrypoint, sdk_environment
from tests import DESTINATION_PORT, SOURCE_PORT, core_options, test_environment


@dataclass(frozen=True)
class Samples:
    index: str
    channel: str
    start: int
    count: int = 100_003

    @property
    def end(self) -> int:
        return self.start + self.count

    def timestamps(self) -> np.ndarray:
        return self.start + np.arange(self.count, dtype=np.int64)

    def values(self) -> np.ndarray:
        return np.arange(self.count, dtype=np.float64) + 0.5

    def verify(self, client: sy.Synnax) -> None:
        bounds = sy.TimeRange(self.start, self.end)
        np.testing.assert_array_equal(
            client.read(bounds, self.index).to_numpy(), self.timestamps()
        )
        np.testing.assert_array_equal(
            client.read(bounds, self.channel).to_numpy(), self.values()
        )


def verify_destination() -> int:
    request = json.load(sys.stdin)
    try:
        with closing(sy.Synnax(**core_options(request["port"]))) as client:
            if "samples" in request:
                Samples(**request["samples"]).verify(client)
                print("Verified copied timestamps and values with the 0.62 SDK.")
            else:
                client.channels.retrieve(limit=1)
    except sy.MissingLicense:
        print(
            "The 0.62 destination needs an active license. See tests/README.md.",
            file=sys.stderr,
        )
        return 1
    return 0


def _seed(port: int) -> Samples:
    prefix = f"mixed_test_{uuid4().hex[:8]}"
    samples = Samples(
        f"{prefix}_time", f"{prefix}_data",
        int(sy.TimeStamp.now()) - int(sy.TimeSpan.SECOND),
    )
    with closing(sy.Synnax(**core_options(port))) as source:
        index = source.channels.create(name=samples.index, is_index=True)
        data = source.channels.create(
            name=samples.channel, index=index.key, data_type=sy.DataType.FLOAT64
        )
        source.write(
            samples.start,
            {
                index.key: sy.Series(samples.timestamps(), data_type=sy.DataType.TIMESTAMP),
                data.key: samples.values(),
            },
        )
        samples.verify(source)
    print("Seeded and verified samples on the 0.49 source.", flush=True)
    return samples


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-port", type=int, default=SOURCE_PORT)
    parser.add_argument("--destination-port", type=int, default=DESTINATION_PORT)
    args = parser.parse_args()

    def probe(**request) -> int:
        return subprocess.run(
            sdk_entrypoint("0.62", "tests.mixed_core:verify_destination"),
            env=sdk_environment(),
            input=json.dumps({"port": args.destination_port, **request}),
            text=True,
            check=False,
        ).returncode

    if status := probe():
        return status
    samples = _seed(args.source_port)
    command = [
        sys.executable, "-m", "synnax_sync", "--headless", "--channel", samples.channel,
        "--start", str(samples.start), "--end", str(samples.end),
    ]
    env = test_environment(args.source_port, args.destination_port)
    for expected in (2 * samples.count, 0):
        transfer = subprocess.run(
            command, env=env, check=False, stdout=subprocess.PIPE, text=True
        )
        print(transfer.stdout, end="", flush=True)
        if transfer.returncode:
            return transfer.returncode
        if f"wrote {expected:,} samples" not in transfer.stdout:
            raise AssertionError(f"Expected the sync to write {expected} samples")
    return probe(samples=asdict(samples))


if __name__ == "__main__":
    raise SystemExit(main())
