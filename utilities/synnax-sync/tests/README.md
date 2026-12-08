# Synnax Sync tests

## Usage

Run from the `synnax-sync` directory.

```text
just unit
just test
just test docker
just test --interactive
just test docker -i
just cores-up
just cores-down
```

`just test-mixed` starts the mixed-version pair, runs the check, and removes
the containers even if the check fails. On Windows, run it from PowerShell
using Windows installations of `just` and `uv`. Podman can use its WSL-backed
machine while the check runs in Windows Python.

To keep the pair running for license activation or inspection, use the
individual commands and run `just cores-down` when finished.

```text
just cores-up-mixed
just mixed-check
just cores-down
```

Pass `docker` after any container recipe to use Docker.

For the live demo, connect Synnax Console 0.49 to `127.0.0.1:19092` as `synnax`
with password `seldon` and TLS off. Open a live line plot of
`sync_demo_temperature` with a one-minute window, then press Enter in the
terminal. After the tests, press Enter or Ctrl+C to stop the Cores.

## Requirements

- [uv](https://docs.astral.sh/uv/) and Python 3.13 or newer.
- Just 1.46 or later. Install with `uv tool install rust-just`.
- [Podman](https://podman.io/) or [Docker](https://www.docker.com/), with its engine running and support for Linux AMD64 containers.

## Mixed-version license

The mixed check needs a [signed Synnax license](https://docs.synnaxlabs.com/reference/enterprise/license).
Put `SYNNAX_LICENSE_KEY='your-signed-key'` in the Git-ignored `.env` at the
repository root. For a machine-bound license, set
`SYNNAX_TEST_DESTINATION_MAC='your-licensed-mac'` in the same file. Shell
variables take precedence. The container engine assigns a MAC when the setting
is absent, which works with a floating license.

To obtain a machine-bound key, choose a locally administered unicast MAC and
set `SYNNAX_TEST_DESTINATION_MAC` before starting the pair. Run
`just cores-up-mixed`, connect Console to `127.0.0.1:19092`, and select
**Activate on the portal**. Download the issued key, save it, and restart the
pair to load it.

## What runs

`just test` starts and removes two disposable 0.49.8 Cores. The mixed check runs
the normal CLI against a 0.49.8 source and a 0.62.0 destination. It verifies the
copied timestamps and values with the 0.62 SDK and checks that repeating the
transfer writes zero samples. Test ports are `19091` and `19092` on loopback.
