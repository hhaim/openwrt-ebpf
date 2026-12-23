import hashlib
import gzip
import subprocess
import shutil
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import image_defaults as defaults

BOARD = {"board_name": defaults.BOARD, "model": "FriendlyElec NanoPi R5S",
         "release": {"distribution": "OpenWrt", "version": "24.10.8", "revision": "r-original", "target": defaults.TARGET}}


class ImageDefaultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def download(self, image=b"reference image", expected=None):
        calls = []
        filename = "openwrt-24.10.8-rockchip-armv8-friendlyarm_nanopi-r5s-squashfs-sysupgrade.img.gz"
        checksum = expected or hashlib.sha256(image).hexdigest()
        def reply(url, **kwargs):
            calls.append(url)
            data = (checksum + "  " + filename + "\n").encode() if url.endswith("sha256sums") else image
            return io.BytesIO(data)
        with patch.object(defaults, "urlopen", reply):
            result = defaults.download_original(BOARD, self.root)
        return result, calls

    def test_original_download_uses_collected_version_not_new_build_version(self):
        (image, origin), calls = self.download()
        self.assertTrue(all("/releases/24.10.8/targets/rockchip/armv8/" in url for url in calls))
        self.assertNotIn("25.12", origin)
        self.assertEqual(image.read_bytes(), b"reference image")
        _, cached_calls = self.download()
        self.assertEqual(len(cached_calls), 1)  # Checksum still checked; cached image reused.

    def test_download_checksum_mismatch_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "official SHA256"):
            self.download(expected="0" * 64)
        self.assertFalse(list(self.root.rglob("*.img.gz")))

    def test_vendor_wrong_target_and_path_injection_are_rejected_before_download(self):
        for key, value in (("distribution", "FriendlyWrt"), ("target", "x86/64"), ("version", "../../image")):
            board = {**BOARD, "release": {**BOARD["release"], key: value}}
            with patch.object(defaults, "urlopen") as request:
                with self.assertRaises(ValueError):
                    defaults.download_original(board, self.root)
                request.assert_not_called()

    def test_partition_extraction_uses_mbr_and_checks_bounds(self):
        data = bytearray(2048)
        data[510:512] = b"\x55\xaa"
        data[462 + 4] = 0x83  # Second partition, arbitrary offset.
        struct.pack_into("<II", data, 462 + 8, 2, 2)
        data[1024:1028] = b"hsqs"
        image = self.root / "disk.img"
        image.write_bytes(data)
        output = self.root / "root.part"
        defaults.root_partition(image, output)
        self.assertEqual(output.read_bytes(), data[1024:])
        struct.pack_into("<II", data, 462 + 8, 2, 100)
        image.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "out-of-bounds"):
            defaults.root_partition(image, self.root / "bad.part")
        self.assertFalse((self.root / "bad.part").exists())

    def test_offline_generation_uses_image_scripts_and_fake_hardware_without_host_root(self):
        root = self.root / "root"
        root.mkdir()
        cid = "0123456789abcdef0123456789abcdef"
        with patch.object(defaults.shutil, "which", return_value="/usr/bin/qemu-aarch64-static"), \
             patch.object(defaults.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "generated"
            self.assertEqual(defaults.generate(root, BOARD, cid), "generated")
        args = run.call_args.args[0]
        self.assertEqual(args[:4], ["proot", "-0", "-r", str(root)])
        self.assertIn("/bin/board_detect", args[-1])
        self.assertIn("/bin/config_generate", args[-1])
        self.assertNotIn("sudo", args)
        self.assertNotIn("/dev:/dev", args)
        self.assertNotIn("/proc:/proc", args)
        self.assertEqual((root / "sys/class/block/mmcblk1/device/cid").read_text(), cid + "\n")
        self.assertEqual((root / "tmp/sysinfo/board_name").read_text(), defaults.BOARD + "\n")
        self.assertIn("12_network-generate-ula", args[-1])
        self.assertIn("14_network-generate-duid", args[-1])

    def test_failed_default_hook_does_not_produce_success(self):
        root = self.root / "root"
        root.mkdir()
        with patch.object(defaults.shutil, "which", return_value="qemu"), patch.object(defaults.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stdout = "Offline default hook failed: service"
            run.return_value.stderr = ""
            with self.assertRaisesRegex(ValueError, "no baseline saved"):
                defaults.generate(root, BOARD, "0" * 32)

    @unittest.skipUnless(os.environ.get("FWTOOL_TEST_BINARY") or shutil.which("fwtool"), "Needs real fwtool")
    def test_same_version_with_wrong_revision_is_rejected_before_generation(self):
        fwtool = os.environ.get("FWTOOL_TEST_BINARY") or shutil.which("fwtool")
        image = self.root / "original.img.gz"
        image.write_bytes(gzip.compress(b"disk payload"))
        metadata = self.root / "metadata.json"
        metadata.write_text(json.dumps({"supported_devices": [defaults.BOARD], "version": {
            "dist": "OpenWrt", "version": "24.10.8", "revision": "r-different", "target": defaults.TARGET}}))
        subprocess.run([fwtool, "-I", str(metadata), str(image)], check=True)
        with patch.object(defaults.shutil, "which", return_value="available"), patch.object(defaults, "generate") as generate:
            with self.assertRaisesRegex(ValueError, "exact collected firmware identity"):
                defaults.extract_defaults(image, fwtool, BOARD, {"mmc_cid": "0" * 32},
                                          self.root / "defaults.json", self.root, "official-download")
            generate.assert_not_called()
        self.assertFalse((self.root / "defaults.json").exists())

    def test_missing_cid_stops_before_tools_or_image_are_used(self):
        with self.assertRaisesRegex(ValueError, "Missing R5S eMMC CID"):
            defaults.extract_defaults("missing.img.gz", "fwtool", BOARD, {}, "out.json", self.root, "download")


if __name__ == "__main__":
    unittest.main()
