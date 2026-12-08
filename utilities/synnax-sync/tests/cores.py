"""Start disposable Core containers for local integration tests."""

import argparse
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

from dotenv import dotenv_values

from tests import (
    CORE_HOST, CORE_PASSWORD, CORE_PORT, CORE_USER, DESTINATION_PORT, SOURCE_PORT,
    test_environment,
)
from tests.console_demo import run_console_demo

SOURCE_VERSION = "0.49.8"
CURRENT_VERSION = "0.62.0"
LABEL = "org.masa.synnax-sync.tests=true"
SOURCE_CONTAINER = "masa-synnax-sync-test-source"
DESTINATION_CONTAINER = "masa-synnax-sync-test-destination"
ROOT_ENV = Path(__file__).resolve().parents[3] / ".env"
LICENSE_VAR = "SYNNAX_LICENSE_KEY"
MAC_VAR = "SYNNAX_TEST_DESTINATION_MAC"


def _wait_for_port(port: int) -> None:
    deadline = monotonic() + 45
    while monotonic() < deadline:
        try:
            with socket.create_connection((CORE_HOST, port), timeout=1):
                return
        except OSError:
            sleep(0.25)
    raise RuntimeError(f"Core did not open loopback port {port}")


def _stop(engine: str, names: list[str]) -> None:
    if names:
        subprocess.run([engine, "stop", *names], check=True)


def _destination_settings() -> tuple[str | None, str | None]:
    file = dotenv_values(ROOT_ENV, encoding="utf-8-sig", interpolate=False)
    return (
        os.environ.get(LICENSE_VAR, file.get(LICENSE_VAR)),
        os.environ.get(MAC_VAR, file.get(MAC_VAR)),
    )


def _container_environment(engine: str, license_key: str | None) -> dict[str, str]:
    env = dict(os.environ)
    if not license_key:
        env.pop(LICENSE_VAR, None)
        return env
    env[LICENSE_VAR] = license_key
    if os.name != "nt" and engine.lower().endswith(".exe"):
        # WSL forwards explicitly listed variables to Windows Docker/Podman.
        forwarded = env.get("WSLENV", "").split(":") if env.get("WSLENV") else []
        if not any(entry.split("/")[0] == LICENSE_VAR for entry in forwarded):
            env["WSLENV"] = ":".join([*forwarded, LICENSE_VAR])
    return env


def _start(engine: str, destination_version: str) -> list[str]:
    license_key, mac = (
        _destination_settings() if destination_version == CURRENT_VERSION else (None, None)
    )
    running = []
    try:
        for name, port, version in (
            (SOURCE_CONTAINER, SOURCE_PORT, SOURCE_VERSION),
            (DESTINATION_CONTAINER, DESTINATION_PORT, destination_version),
        ):
            current = version == CURRENT_VERSION
            env = _container_environment(engine, license_key if current else None)
            options = [
                "--detach",
                "--rm",
                "--name",
                name,
                "--label",
                LABEL,
                "--platform",
                "linux/amd64",
                "--publish",
                f"{CORE_HOST}:{port}:{CORE_PORT}",
            ]
            if current and mac:
                # Rootless Podman defaults to networking that cannot set a fixed MAC.
                options.extend(["--network", "bridge", "--mac-address", mac])
            if current and license_key:
                options.extend(["--env", LICENSE_VAR])
            subprocess.run(
                [
                    engine,
                    "run",
                    *options,
                    f"docker.io/synnaxlabs/synnax:{version}",
                    f"--listen=0.0.0.0:{CORE_PORT}",
                    "--insecure",
                    "--no-driver",
                    "--mem",
                ],
                env=env,
                check=True,
            )
            running.append(name)
            _wait_for_port(port)
    except (OSError, RuntimeError, subprocess.CalledProcessError, KeyboardInterrupt):
        for name in running:
            subprocess.run([engine, "logs", "--tail", "20", name], check=False)
        _stop(engine, running)
        raise
    return running


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["start", "start-mixed", "stop", "test", "test-mixed"]
    )
    parser.add_argument("engine")
    parser.add_argument("-i", "--interactive", action="store_true")
    args = parser.parse_args()
    if args.interactive and args.action != "test":
        parser.error("--interactive requires the test action")
    if not (engine := shutil.which(args.engine)):
        parser.error(f"Container engine {args.engine!r} was not found on PATH")

    if args.action == "stop":
        result = subprocess.run(
            [engine, "ps", "--filter", f"label={LABEL}", "--format", "{{.Names}}"],
            check=True,
            capture_output=True,
            text=True,
        )
        _stop(engine, result.stdout.split())
        return 0

    version = (
        CURRENT_VERSION
        if args.action in {"start-mixed", "test-mixed"}
        else SOURCE_VERSION
    )
    names = _start(engine, version)
    if args.action in {"start", "start-mixed"}:
        print(f"Source on port {SOURCE_PORT}, destination on port {DESTINATION_PORT}")
        return 0

    try:
        if args.action == "test-mixed":
            return subprocess.run(
                [sys.executable, "-m", "tests.mixed_core"], check=False
            ).returncode

        if args.interactive:
            print(
                f"Synnax Console: source {CORE_HOST}:{SOURCE_PORT}, "
                f"destination {CORE_HOST}:{DESTINATION_PORT}\n"
                f"Username {CORE_USER}, password {CORE_PASSWORD}, TLS off."
            )
            run_console_demo(SOURCE_PORT, DESTINATION_PORT)
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            check=False,
            env=test_environment(SOURCE_PORT, DESTINATION_PORT),
        )
        if args.interactive:
            print(f"Tests finished with exit code {result.returncode}.")
            input("Press Enter or Ctrl+C to stop the Cores...")
        return result.returncode
    except KeyboardInterrupt:
        print("\nStopping test Cores.", file=sys.stderr)
        return 130
    except EOFError:
        print("\nInteractive tests require a terminal with input.", file=sys.stderr)
        return 1
    finally:
        _stop(engine, names)


if __name__ == "__main__":
    raise SystemExit(main())
