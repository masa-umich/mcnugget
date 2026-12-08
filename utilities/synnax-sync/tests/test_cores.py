import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.cores import (
    CURRENT_VERSION,
    LICENSE_VAR,
    MAC_VAR,
    _destination_settings,
    _start,
)


class LicenseConfigurationTest(unittest.TestCase):
    def test_mixed_destination_uses_bridge_networking_for_fixed_mac(self):
        mac = "02:00:00:00:00:01"
        with (
            patch("tests.cores._destination_settings", return_value=("test key", mac)),
            patch("tests.cores._wait_for_port"),
            patch("tests.cores.subprocess.run") as run,
        ):
            _start("podman", CURRENT_VERSION)

        source_cmd, destination_cmd = (call.args[0] for call in run.call_args_list)
        self.assertNotIn("--mac-address", source_cmd)
        network = destination_cmd.index("--network")
        self.assertEqual(
            destination_cmd[network : network + 4],
            ["--network", "bridge", "--mac-address", mac],
        )
        self.assertNotIn(LICENSE_VAR, run.call_args_list[0].kwargs["env"])
        self.assertEqual(run.call_args_list[1].kwargs["env"][LICENSE_VAR], "test key")

    def test_only_latest_core_gets_license_and_shell_overrides_file(self):
        with TemporaryDirectory() as directory:
            root_env = Path(directory) / ".env"
            key = "test key ${literal}"
            root_env.write_text(
                f"{LICENSE_VAR}='{key}'\n{MAC_VAR}=file-mac\nSYNNAX_SYNC_UNRELATED=test\n",
                encoding="utf-8-sig",
            )
            with (
                patch("tests.cores.ROOT_ENV", root_env),
                patch.dict(os.environ, {}, clear=True),
            ):
                self.assertEqual(_destination_settings(), (key, "file-mac"))
                self.assertNotIn(LICENSE_VAR, os.environ)

                os.environ.update({LICENSE_VAR: "shell test key", MAC_VAR: "shell-mac"})
                self.assertEqual(
                    _destination_settings(), ("shell test key", "shell-mac"),
                )
