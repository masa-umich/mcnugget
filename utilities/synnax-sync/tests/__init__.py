"""Tests for Synnax Sync."""
"""Connection defaults for disposable Synnax test containers."""

import os

CORE_HOST = "127.0.0.1"
CORE_PORT = 9090
CORE_USER = "synnax"
CORE_PASSWORD = "seldon"
SOURCE_PORT = 19091
DESTINATION_PORT = 19092


def core_options(port: int) -> dict:
    return dict(
        host=CORE_HOST, port=port, username=CORE_USER,
        password=CORE_PASSWORD, secure=False,
    )


def test_environment(source_port: int, destination_port: int) -> dict[str, str]:
    env = dict(os.environ)
    for side, port in (("SOURCE", source_port), ("DESTINATION", destination_port)):
        prefix = f"SYNNAX_SYNC_{side}_"
        env.pop(f"{prefix}VERSION", None)
        env.update({
            f"{prefix}{key.upper()}": str(value)
            for key, value in core_options(port).items()
        })
    return env
