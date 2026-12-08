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
- The mixed check needs a [signed Synnax license](https://docs.synnaxlabs.com/reference/enterprise/license). Ask your organization's Synnax Portal admin for access. Run `just cores-up-mixed`, open the destination in Console, and follow **Activate on the portal**. Download the key for the destination container, which uses MAC `02:5a:00:00:00:62`.
- Put `SYNNAX_LICENSE_KEY='your-signed-key'` in the Git-ignored `mcnugget/.env`,
  then restart the mixed pair. An exported `SYNNAX_LICENSE_KEY` takes precedence.

## What runs

`just test` starts and removes two disposable 0.49.8 Cores. The mixed check
attempts a transfer from 0.49.8 to 0.62.0 and checks the destination with the
0.62 SDK in a separate uv environment. If direct sync fails, it tries handing
the samples to the 0.62 SDK to write. Test ports are `19091` and `19092` on loopback.
