"""Start disposable Core containers for local integration tests."""

import argparse
import os
import shutil
import socket
import subprocess
import sys
from time import monotonic, sleep

SOURCE_PORT = 19091
DESTINATION_PORT = 19092
SOURCE_VERSION = "0.49.8"
CURRENT_VERSION = "0.62.0"
LABEL = "org.masa.synnax-sync.tests=true"
SOURCE_CONTAINER = "masa-synnax-sync-test-source"
DESTINATION_CONTAINER = "masa-synnax-sync-test-destination"
CURRENT_CORE_MAC = "02:5a:00:00:00:62"


def _wait_for_port(port: int) -> None:
    deadline = monotonic() + 45
    while monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return
        except OSError:
            sleep(0.25)
    raise RuntimeError(f"Core did not open loopback port {port}")


def _stop(engine: str, names: list[str]) -> None:
    if names:
        subprocess.run([engine, "stop", *names], check=True)


def _start(engine: str, destination_version: str) -> list[str]:
    running = []
    try:
        for name, port, version in (
            (SOURCE_CONTAINER, SOURCE_PORT, SOURCE_VERSION),
            (DESTINATION_CONTAINER, DESTINATION_PORT, destination_version),
        ):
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
                f"127.0.0.1:{port}:9090",
            ]
            if version == CURRENT_VERSION:
                options.extend(["--mac-address", CURRENT_CORE_MAC])
                if os.getenv("SYNNAX_LICENSE_KEY"):
                    options.extend(["--env", "SYNNAX_LICENSE_KEY"])
            subprocess.run(
                [
                    engine,
                    "run",
                    *options,
                    f"docker.io/synnaxlabs/synnax:{version}",
                    "--listen=0.0.0.0:9090",
                    "--insecure",
                    "--no-driver",
                    "--mem",
                ],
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


def test_environment(source_port: int, destination_port: int) -> dict[str, str]:
    env = dict(os.environ)
    for side, port in (("SOURCE", source_port), ("DESTINATION", destination_port)):
        prefix = f"SYNNAX_SYNC_{side}_"
        env.update(
            {
                f"{prefix}HOST": "127.0.0.1",
                f"{prefix}PORT": str(port),
                f"{prefix}USERNAME": "synnax",
                f"{prefix}PASSWORD": "seldon",
                f"{prefix}SECURE": "false",
            }
        )
    return env


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "start-mixed", "stop", "test"])
    parser.add_argument("engine")
    args = parser.parse_args()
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

    version = CURRENT_VERSION if args.action == "start-mixed" else SOURCE_VERSION
    names = _start(engine, version)
    if args.action != "test":
        print(f"Source on port {SOURCE_PORT}, destination on port {DESTINATION_PORT}")
        return 0

    try:
        result = subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            check=False,
            env=test_environment(SOURCE_PORT, DESTINATION_PORT),
        )
        return result.returncode
    finally:
        _stop(engine, names)


if __name__ == "__main__":
    raise SystemExit(main())
