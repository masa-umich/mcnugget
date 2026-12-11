# Synnax telemetry backup

Run from `utilities/synnax_sync` with Python 3.11+ and uv on PATH. The reader uses
the 0.49.0 Python client and the writer uses 0.62.0. Each script has its own uv
dependency pin. The launcher and its importable function use only the standard library.

Set environment variables for both endpoints. Supply passwords through the process
environment or service manager. The scripts do not load a .env file.

| Source | Destination | Value |
| --- | --- | --- |
| SOURCE_HOST | DESTINATION_HOST | Hostname or IP |
| SOURCE_PORT | DESTINATION_PORT | Port, default 9090 |
| SOURCE_USERNAME | DESTINATION_USERNAME | Required |
| SOURCE_PASSWORD | DESTINATION_PASSWORD | Required |
| SOURCE_SECURE | DESTINATION_SECURE | Defaults to true. Use false for insecure local servers |

## Run a backup

Times are Unix nanoseconds, inclusive start and exclusive end. Omit the end to
use the current time. Repeat `--channel` to select several channels. The reader
adds their timestamp indexes. By default it copies all stored user telemetry,
excluding virtual channels and Core's `sy_` channels.

```sh
python sync.py --start 1700000000000000000 --end 1700001500000000000 --channel demo_0
python sync.py --last-hours 12
```

All commands are non-interactive. A scheduler can invoke the second command
with the environment above. Failures return a nonzero exit code. Allow enough
temporary disk space for the entire uncompressed interval. For an autosequence
with the repository root on the Python path, call after closing the data writer.

```python
from utilities.synnax_sync.sync import backup

backup(start_ns, end_ns, channels=["demo_0", "demo_1"])
```

To keep a copy for later upload, give the reader a new directory path. The writer
can run on another machine with only the destination variables configured.

```sh
uv run reader.py export 1700000000000000000 1700001500000000000
uv run writer.py export
```

The reader writes numbered NumPy archives of up to 250,000 rows per index
group, then a versioned JSON manifest. Each group's ordered columns give the
index first, then the values, with names and Synnax types. The writer resolves
local keys by name and creates missing channels. Only import trusted exports.

### Draft limitations

- Designed for aligned numeric telemetry with strictly increasing timestamps.
  Uneven shared indexes and object arrays fail the export. Ranges, aliases,
  and device configuration are outside the backup.
- Use a dedicated destination and one writer at a time. Each chunk can resume
  after an identical prefix. Conflicting values, schema mismatches and gaps
  within existing data stop the upload. Completed chunks remain in place.
  Keep the same channel selection for overlapping runs. Adding a sibling to
  an already copied index cannot backfill its historical values.
- The 0.49 client needs a private API for discovery. When changing client
  versions, check discovery and the reader/writer integration test.

## Podman test

Use disposable servers. The 0.62 server needs a valid license. Export
`SYNNAX_LICENSE_KEY` and set `SYNNAX_TEST_DESTINATION_MAC` to the registered
test MAC for a machine-bound license. Commands below use a POSIX shell.

```sh
podman run -d --name sync49src -p 127.0.0.1:19498:9090 docker.io/synnaxlabs/synnax:0.49.8 --listen 0.0.0.0:9090 --insecure
podman run -d --name sync49dst -p 127.0.0.1:19620:9090 --mac-address "$SYNNAX_TEST_DESTINATION_MAC" --env SYNNAX_LICENSE_KEY docker.io/synnaxlabs/synnax:0.62.0 --listen 0.0.0.0:9090 --insecure --no-driver
# Once both servers are ready
uv run --with synnax==0.49.0 python integration.py
```

The integration test simulates an autosequence, calls backup in a finally
block, then repeats an overlapping interval with stdin closed and verifies
the destination with its own client.

For the bulk test, use fresh servers and a new export directory. The proxy
limits upstream TCP traffic to 100 Mbit/s on localhost. It does not model WAN latency.

```sh
export SOURCE_HOST=127.0.0.1 SOURCE_PORT=19498 SOURCE_SECURE=false
export DESTINATION_HOST=127.0.0.1 DESTINATION_PORT=19620 DESTINATION_SECURE=false
export SOURCE_USERNAME=synnax SOURCE_PASSWORD=seldon
export DESTINATION_USERNAME=synnax DESTINATION_PASSWORD=seldon
uv run --with synnax==0.49.0 python simulation.py seed 60
uv run reader.py export 1700000000000000000 1700001500000000000
python benchmark.py export
uv run --with synnax==0.62.0 python simulation.py verify 60
podman rm -f sync49src sync49dst
```

On Windows with Podman, 15 million rows (1.08 GB) uploaded in 94.53 s
including writer startup. Readback verified every timestamp and all eight
float64 columns.
