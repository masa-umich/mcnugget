# Synnax Sync tests

## Usage

Run from the `synnax-sync` directory.

```text
just unit
just test
just test docker
just cores-up
just cores-down
```

```text
just cores-up-mixed
just mixed-check
just cores-down
```

Pass `docker` after any container recipe to use Docker.

## Requirements

- [uv](https://docs.astral.sh/uv/) and Python 3.13 or newer.
- Just. Install with `uv tool install rust-just`.
- [Podman](https://podman.io/) or [Docker](https://www.docker.com/), with its engine running and support for Linux AMD64 containers.
- The mixed check needs a [signed Synnax license](https://docs.synnaxlabs.com/reference/enterprise/license). Set `SYNNAX_LICENSE_KEY` for destination MAC `02:5a:00:00:00:62` before starting the mixed pair.

## What runs

`just test` starts and removes two disposable 0.49.8 Cores. The mixed check
attempts a transfer from 0.49.8 to 0.62.0 and checks the destination with the
0.62 SDK in a separate uv environment. If direct sync fails, it tries handing
the samples to the 0.62 SDK to write. Test ports are `19091` and `19092` on loopback.
