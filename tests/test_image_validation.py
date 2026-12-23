import gzip
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("validate_images", ROOT / "scripts/validate-images.py")
validate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validate)
FWTOOL = os.environ.get("FWTOOL_TEST_BINARY") or shutil.which("fwtool")


@unittest.skipUnless(FWTOOL, "Set FWTOOL_TEST_BINARY to the compiled OpenWrt host fwtool")
class ImageValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "export"
        self.output.mkdir()
        self.image = self.root / "r5s.img.gz"
        self.payload = b"disk image payload\0" * 4096

    def create(self, compressed=None, signed=False, board="friendlyarm,nanopi-r5s"):
        self.image.write_bytes(gzip.compress(self.payload) if compressed is None else compressed)
        metadata = self.root / "metadata.json"
        metadata.write_text(json.dumps({"metadata_version": "1.1", "supported_devices": [board],
                                       "version": {"target": "rockchip/armv8"}}))
        subprocess.run([FWTOOL, "-I", str(metadata), str(self.image)], check=True)
        if signed:
            signature = self.root / "signature"
            signature.write_bytes(b"fixture signature chunk")
            subprocess.run([FWTOOL, "-S", str(signature), str(self.image)], check=True)

    def test_metadata_and_optional_signature_are_removed_only_from_a_copy(self):
        self.create(signed=True)
        original = self.image.read_bytes()
        with self.assertRaises(gzip.BadGzipFile):
            gzip.decompress(original)
        validate.validate_image(self.image, FWTOOL, self.output)
        self.assertEqual(self.image.read_bytes(), original)
        self.assertEqual((self.output / "r5s.img").read_bytes(), self.payload)
        self.assertEqual(json.loads((self.output / "r5s.img.gz.metadata.json").read_text())["version"]["target"],
                         "rockchip/armv8")

    def test_valid_metadata_cannot_hide_a_corrupt_or_truncated_gzip_payload(self):
        for compressed in (gzip.compress(self.payload)[:-2], gzip.compress(self.payload)[:-8] + b"\0" * 8):
            with self.subTest(compressed=compressed[-8:]):
                self.create(compressed)
                with self.assertRaises((OSError, EOFError)):
                    validate.validate_image(self.image, FWTOOL, self.output)
                self.assertFalse((self.output / "r5s.img").exists())

    def test_unknown_trailing_bytes_and_broken_metadata_are_rejected(self):
        self.create()
        self.image.write_bytes(self.image.read_bytes() + b"unexpected trailing data")
        with self.assertRaises(subprocess.CalledProcessError):
            validate.validate_image(self.image, FWTOOL, self.output)
        self.create()
        data = bytearray(self.image.read_bytes())
        data[-20] ^= 1
        self.image.write_bytes(data)
        with self.assertRaises(subprocess.CalledProcessError):
            validate.validate_image(self.image, FWTOOL, self.output)
        self.assertFalse((self.output / "r5s.img").exists())

    def test_other_device_is_rejected(self):
        self.create(board="another,board")
        with self.assertRaisesRegex(ValueError, "R5S"):
            validate.validate_image(self.image, FWTOOL, self.output)
        self.assertFalse((self.output / "r5s.img").exists())

    def test_existing_export_is_not_deleted_or_overwritten(self):
        self.create()
        raw = self.output / "r5s.img"
        raw.write_bytes(b"existing export")
        with self.assertRaises(FileExistsError):
            validate.validate_image(self.image, FWTOOL, self.output)
        self.assertEqual(raw.read_bytes(), b"existing export")

    def test_finalizer_exports_completed_images_without_running_make(self):
        source = self.root / "cache"
        artifact = source / "bin/targets/rockchip/armv8"
        artifact.mkdir(parents=True)
        images = []
        for filesystem in ("ext4", "squashfs"):
            self.create(signed=True)
            path = artifact / f"openwrt-rockchip-armv8-friendlyarm_nanopi-r5s-{filesystem}-sysupgrade.img.gz"
            shutil.copyfile(self.image, path)
            images.append((path, path.read_bytes()))
        tool = source / "staging_dir/host/bin/fwtool"
        tool.parent.mkdir(parents=True)
        shutil.copyfile(FWTOOL, tool)
        tool.chmod(0o755)
        kernel = source / "build_dir/target-aarch64/linux-rockchip_armv8/linux-6.12/.config"
        kernel.parent.mkdir(parents=True)
        kernel.write_text("\n".join(name + "=y" for name in
                          ("CONFIG_BPF", "CONFIG_BPF_SYSCALL", "CONFIG_BPF_JIT",
                           "CONFIG_DEBUG_INFO_BTF", "CONFIG_BPF_EVENTS")) + "\n")
        for name, text in {"openwrt-commit.txt": "fixture-commit\n", "resolved.config": "config\n",
                           "requested-packages.txt": "bpftool-full\n"}.items():
            (self.output / name).write_text(text)
        binaries = self.root / "bin"
        binaries.mkdir()
        git = binaries / "git"
        git.write_text("#!/bin/sh\necho fixture-commit\n")
        git.chmod(0o755)
        make = binaries / "make"
        make.write_text("#!/bin/sh\nexit 97\n")
        make.chmod(0o755)
        if not shutil.which("sha256sum"):
            checksum = binaries / "sha256sum"
            checksum.write_text(f"#!{sys.executable}\n" + '''import hashlib, pathlib, sys
if sys.argv[1] == "-c":
    for line in pathlib.Path(sys.argv[2]).read_text().splitlines():
        digest, name = line.split("  ", 1)
        assert hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest() == digest
else:
    for name in sys.argv[1:]:
        print(hashlib.sha256(pathlib.Path(name).read_bytes()).hexdigest() + "  " + name)
''')
            checksum.chmod(0o755)
        result = subprocess.run(["bash", str(ROOT / "scripts/finalize-images.sh")],
                                env={**os.environ, "PROJECT_DIR": str(ROOT), "SOURCE_DIR": str(source),
                                     "OUTPUT_DIR": str(self.output), "OPENWRT_REF": "v25.12.5",
                                     "PATH": str(binaries) + ":" + os.environ["PATH"]},
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for path, original in images:
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual((self.output / path.name.removesuffix(".gz")).read_bytes(), self.payload)
        self.assertTrue((self.output / "BUILD-SHA256SUMS").is_file())
        self.assertEqual((self.output / "build-ref.txt").read_text(), "v25.12.5\n")


if __name__ == "__main__":
    unittest.main()
