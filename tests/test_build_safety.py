from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import build_firmware
import flash_sd


class BuildSafetyTests(unittest.TestCase):
    def test_configured_cache_cannot_be_exported_as_clean(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            output = root / "output"
            source.mkdir()
            output.mkdir()
            (output / "resolved.config").write_text("CONFIG_KERNEL_DEBUG_INFO_BTF=y\n")
            (output / "requested-packages.txt").write_text("luci\n")
            commit = "d" * 40
            (output / "openwrt-commit.txt").write_text(commit)
            stamp = source / "stamp"
            stamp.write_text(build_firmware.build_identity(output, commit, configured=True))
            with patch.object(build_firmware, "capture", return_value=commit), \
                    patch.object(build_firmware, "build_stamp", return_value=stamp):
                with self.assertRaisesRegex(ValueError, "which firmware variant"):
                    build_firmware.export_images(root, source, output, "v25.12.6", configured=False)

    def test_ssd_like_system_disk_does_not_reach_confirmation(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "firmware.img"
            image.write_bytes(bytes(510) + b"\x55\xaa")
            with patch.object(flash_sd.stat, "S_ISBLK", return_value=True), \
                    patch.object(flash_sd, "run") as run, \
                    patch.object(flash_sd, "disk_info", return_value={"rm": False, "tran": "sata"}), \
                    patch("builtins.input") as confirmation:
                with self.assertRaisesRegex(ValueError, "removable disk"):
                    flash_sd.flash(image, "/dev/null")
                confirmation.assert_not_called()
                run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
