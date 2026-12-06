# Synnax Sync

Copy historical channel data from a source Synnax Core to a destination Core. The
utility matches channels by name and creates missing destination channels with
the source data type and index. It copies all stored user channels by default.
Virtual channels, calculated channels, and Core metrics are excluded.

The utility uses the Synnax 0.49 Python client, matching McNugget's `mclib`.
Use it with Synnax 0.49.x servers. See the Synnax guides for
[reading data](https://docs.synnaxlabs.com/reference/client/read-data) and
[writing data](https://docs.synnaxlabs.com/reference/client/write-data).

## Manual backup

Run from this directory with [uv](https://docs.astral.sh/uv/).

```sh
uv run synnax-sync --source-host daq-host --destination-host archive-host \
    --destination-secure --start 2026-12-05T13:00:00Z --end 2026-12-05T14:00:00Z
```

The start is inclusive and the end is exclusive. Both accept ISO 8601
timestamps with a timezone or integer Unix nanoseconds. The end defaults to
now, and the start defaults to 24 hours before the end. Pass `--channel NAME`
once per channel to select a subset. A selected data channel brings its index
with it.

Both endpoints default to port `9090` and username `synnax`. In a terminal,
the command prompts for any password you haven't configured. Omit the source
host in an interactive run to use the saved Synnax login. Use `--source-secure`
or `--destination-secure` to enable TLS for that endpoint. You can also run
the standalone script with `uv run synnax_sync.py` or `./synnax_sync.py` on POSIX.

Re-running a time range skips samples that already match and fills in missing
samples. An incompatible channel definition or conflicting sample stops the
backup with an error. Earlier writes remain available. Configure the destination
as a historical archive and resolve any conflicts before retrying the time range.

## Configure both Cores with a `.env` file

Copy `.env.example` to `.env` and edit the settings for each Core. Set each
`SECURE` value to `true` if that Core uses TLS. The template uses loopback
addresses and separate ports for local testing.

```sh
cp .env.example .env
uv run synnax-sync
```

Synnax Sync reads `.env` from the current working directory automatically.
For each setting, CLI flags take precedence over exported shell variables,
which take precedence over `.env`. Fill in `SYNNAX_SYNC_SOURCE_HOST` and
`SYNNAX_SYNC_DESTINATION_HOST` for your two Cores. Git ignores `.env` and files
such as `.env.local`. To supply settings from a different file, use
`uv run --env-file path/to/file synnax-sync`.

## Scheduled backup

Set these environment variables in the service configuration or in your
`.env` file.

| Suffix | Purpose |
| --- | --- |
| `HOST` | Core hostname or IP |
| `PORT` | Core port, defaults to `9090` |
| `USERNAME` | Account name, defaults to `synnax` |
| `PASSWORD` | Account password |
| `SECURE` | Set to `true` for TLS |

Use the prefixes `SYNNAX_SYNC_SOURCE_` and `SYNNAX_SYNC_DESTINATION_` for each
set of variables. Run the following command with this directory as the working
directory.

```sh
uv run --locked synnax-sync --headless
```

Headless runs require both hosts and passwords and finish with a summary.
Failures return a nonzero exit code. The 24-hour default overlaps consecutive
12-hour runs. After an outage longer than the lookback, use an explicit time
range to backfill.

## Import from Python

Add the project to your script's uv environment. From an autosequence directory
under `autosequences/`, run:

```sh
uv add --editable ../../utilities/synnax-sync
```

Call `sync` after the simulator or recording task has finished committing the
samples. The caller provides and owns the two Synnax clients.

```python
import synnax as sy
from synnax_sync import sync

# source and destination are connected sy.Synnax clients.
start = sy.TimeStamp.now()
try:
    run_sequence()
finally:
    result = sync(source, destination, sy.TimeRange(start, sy.TimeStamp.now()))
    print(f"Archived {result.samples_written:,} samples")
```

If you reuse Synnax clients across runs where channel definitions can change,
connect with `cache_channels=False`.

## Local integration test

Start two disposable Synnax 0.49.x cores on ports `19091` and `19092` with
separate data directories. See the [Synnax deployment quick start](https://docs.synnaxlabs.com/reference/core/quick-start).
Set `SYNNAX_SYNC_SOURCE_PORT`, `SYNNAX_SYNC_DESTINATION_PORT`,
`SYNNAX_SYNC_SOURCE_PASSWORD`, and `SYNNAX_SYNC_DESTINATION_PASSWORD` for these
cores. The test connects to loopback using the `synnax` username and creates
synthetic channels on both servers.

```sh
uv run --locked python -m unittest -v
```
