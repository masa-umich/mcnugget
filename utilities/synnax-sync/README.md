# Synnax Sync

## Run a backup

From this directory, copy `.env.example` to `.env` and set both Cores' hosts,
ports, and credentials. Install [uv](https://docs.astral.sh/uv/) and use Synnax
0.49.x or 0.62.x.

```text
uv run --locked synnax-sync --dry-run
uv run --locked synnax-sync
uv run --locked synnax-sync --start 2026-12-05T13:00:00Z --end 2026-12-05T14:00:00Z --channel temperature
uv run --locked synnax-sync --help
```

Flags override exported environment variables, which override `.env` in the
working directory. Without a time range, a manual run backs up the past 24 hours.
Repeat `--channel` to select multiple channels. Start is inclusive and end is
exclusive.

The CLI detects each Core's API version. If the destination needs a different
SDK from the one installed, uv launches the transfer in an isolated Python
environment with the matching SDK. When the Cores use different API versions,
the source runs in a read-only subprocess while the transfer handles writes
and checkpoints. The additional environments may need package downloads on
their first run.

Use `--source-version` or `--destination-version` with `0.49` or `0.62` when
automatic detection is unavailable. The corresponding environment variables
are `SYNNAX_SYNC_SOURCE_VERSION` and `SYNNAX_SYNC_DESTINATION_VERSION`.
The CLI treats the legacy Core response for a missing version endpoint as 0.49.

## Run on a schedule

Set both passwords in `.env` or the service environment and use a stable working
directory on every run.

```text
uv run --locked synnax-sync --headless --dry-run
uv run --locked synnax-sync --headless
uv run --locked synnax-sync --headless --state-dir ./.synnax-sync-state/archive
```

The first scheduled run looks back 24 hours. Later runs catch up from the last
successful backup, up to three months. Edit `MAX_SCHEDULED_LOOKBACK_MONTHS` at
the top of `synnax_sync/schedule.py` to change the limit. Use an explicit
`--start` for older backfills.

## Run from Python

From an autosequence directory under `autosequences/`:

```text
uv add --editable ../../utilities/synnax-sync
```

```python
import synnax as sy
from synnax_sync import sync

# source and destination are connected Synnax clients.
start = sy.TimeStamp.now()
try:
    run_sequence()
finally:
    sync(source, destination, sy.TimeRange(start, sy.TimeStamp.now()))
```

## Run tests

```text
just unit
just test
just test docker
just test --interactive
just test-mixed
```

See the [test instructions](tests/README.md) for Windows and mixed-version
license setup.
