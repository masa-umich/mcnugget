"""Select the SDK that matches a Core's API version."""

import json
import os
from collections.abc import Generator
from dataclasses import dataclass, fields
from importlib.metadata import version
from pathlib import Path
from typing import Protocol
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import synnax as sy

SDK_RELEASES = {"0.49": "0.49.0", "0.62": "0.62.0"}
INSTALLED_SDK = ".".join(version("synnax").split(".")[:2])

_BOOTSTRAP = """
import sys
from importlib import import_module

sys.path.append(sys.argv[1])
module, function = sys.argv[2].split(":")
raise SystemExit(getattr(import_module(module), function)())
"""


@dataclass(frozen=True)
class ChannelInfo:
    name: str
    key: int
    index: int
    is_index: bool
    internal: bool
    virtual: bool
    expression: str | None
    data_type: str


_CHANNEL_FIELDS = tuple(field.name for field in fields(ChannelInfo))


class Reader(Protocol):
    def list_channels(self) -> list[ChannelInfo]: ...

    def iter_series(
        self, key: int, bounds: sy.TimeRange, chunk_size: int
    ) -> Generator[sy.Series]: ...


class CoreReader:
    def __init__(self, client: sy.Synnax):
        self.client = client

    def list_channels(self) -> list[ChannelInfo]:
        channels = (
            self.client.channels.retrieve(["*"])
            if INSTALLED_SDK == "0.49" else self.client.channels.retrieve()
        )
        return [
            ChannelInfo(**{field: getattr(channel, field) for field in _CHANNEL_FIELDS})
            for channel in channels
        ]

    def iter_series(
        self, key: int, bounds: sy.TimeRange, chunk_size: int
    ) -> Generator[sy.Series]:
        with self.client.open_iterator(bounds, [key], chunk_size=chunk_size) as frames:
            for frame in frames:
                yield from (series for series in frame.series if len(series))


def core_sdk(options: dict, override: str | None) -> str:
    if override:
        if override not in SDK_RELEASES:
            raise ValueError(f"Unsupported Synnax SDK override {override!r}")
        return override
    if not options:
        # The original CLI allows an implicit source from the legacy SDK config.
        return "0.49"
    scheme = "https" if options["secure"] else "http"
    host = options["host"]
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    path = "/api/v1/connectivity/check/"
    request = Request(
        f"{scheme}://{host}:{options['port']}{path}",
        data=b"{}",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=5) as response:
            reported = json.load(response)["node_version"]
    except HTTPError as exc:
        if exc.code == 404 and exc.read().strip() == f"Cannot POST {path}".encode():
            # The 0.49 Core predates the unauthenticated version endpoint.
            return "0.49"
        raise
    release = ".".join(reported.lstrip("v").split(".")[:2])
    if release not in SDK_RELEASES:
        raise ValueError(f"Unsupported Synnax Core version {reported!r}")
    return release


def sdk_entrypoint(
    release: str, entrypoint: str, *, dependencies: tuple[str, ...] = ()
) -> list[str]:
    command = [
        "uv", "run", "--isolated", "--no-project",
        "--python", "3.13", "--with", f"synnax=={SDK_RELEASES[release]}",
    ]
    for dependency in dependencies:
        command.extend(("--with", dependency))
    package_root = str(Path(__file__).resolve().parents[1])
    return [
        *command, "--", "python", "-I", "-u", "-c", _BOOTSTRAP,
        package_root, entrypoint,
    ]


def sdk_environment() -> dict[str, str]:
    return {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"VIRTUAL_ENV", "PYTHONPATH"}
    }


def connect(options: dict) -> sy.Synnax:
    if INSTALLED_SDK == "0.49" and options:
        return sy.Synnax(**options, cache_channels=False)
    return sy.Synnax(**options)


