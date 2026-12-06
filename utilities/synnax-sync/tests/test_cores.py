import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.cores import (
    CURRENT_CORE_MAC,
    CURRENT_VERSION,
    LICENSE_VAR,
    SOURCE_VERSION,
    _container_environment,
    _start,
)


class LicenseConfigurationTest(unittest.TestCase):
    def test_mixed_destination_uses_bridge_networking_for_fixed_mac(self):
        with (
            patch("tests.cores._container_environment", return_value={}),
            patch("tests.cores._wait_for_port"),
            patch("tests.cores.subprocess.run") as run,
        ):
            _start("podman", CURRENT_VERSION)

        source_cmd, destination_cmd = (call.args[0] for call in run.call_args_list)
        self.assertNotIn("--mac-address", source_cmd)
        network = destination_cmd.index("--network")
        self.assertEqual(
            destination_cmd[network : network + 4],
            ["--network", "bridge", "--mac-address", CURRENT_CORE_MAC],
        )

    def test_only_latest_core_gets_license_and_shell_overrides_file(self):
        with TemporaryDirectory() as directory:
            root_env = Path(directory) / ".env"
            key = "test key ${literal}"
            root_env.write_text(
                f"{LICENSE_VAR}='{key}'\nSYNNAX_SYNC_UNRELATED=test\n",
                encoding="utf-8-sig",
            )
            with (
                patch("tests.cores.ROOT_ENV", root_env),
                patch.dict(os.environ, {}, clear=True),
            ):
                env = _container_environment("podman", CURRENT_VERSION)
                self.assertEqual(env, {LICENSE_VAR: key})
                self.assertNotIn(LICENSE_VAR, os.environ)

                os.environ[LICENSE_VAR] = "shell test key"
                self.assertEqual(
                    _container_environment("docker", CURRENT_VERSION)[LICENSE_VAR],
                    "shell test key",
                )
                self.assertNotIn(
                    LICENSE_VAR, _container_environment("docker", SOURCE_VERSION)
                )
