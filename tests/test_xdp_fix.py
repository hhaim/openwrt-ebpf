import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("fix_xdp", ROOT / "scripts/fix-xdp-tools.py")
fix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fix)

# Reproduce the two upstream detection tests, including the fallback lookup.
CONFIGURE = '''#!/bin/sh
if ! command -v $BPFTOOL &>/dev/null; then
    BPFTOOL=$(whereis -b bpftool | awk '{print $2}')
fi
if command -v $BPFTOOL &>/dev/null && $BPFTOOL gen help 2>&1 | grep 'gen skeleton.*name' >/dev/null; then
    :
else
    BPFTOOL=
fi
printf 'RESULT=%s\\n' "$BPFTOOL"
'''


class XdpFixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.package = self.root / "build_dir/target-aarch64/xdp-tools-1.6.3"
        self.package.mkdir(parents=True)
        self.configure = self.package / "configure"
        self.configure.write_text(CONFIGURE)
        self.configure.chmod(0o755)
        self.report = self.root / "fix.patch"

    @unittest.skipUnless(shutil.which("dash"), "Regression reproducer requires dash")
    def test_dash_misses_staged_bpftool_before_fix_and_detects_it_after(self):
        binaries = self.root / "bin"
        binaries.mkdir()
        tool = binaries / "staged-bpftool"
        tool.write_text('#!/bin/sh\necho "gen skeleton FILE [name OBJECT_NAME]" >&2\n')
        tool.chmod(0o755)
        whereis = binaries / "whereis"
        whereis.write_text('#!/bin/sh\necho "bpftool:"\n')
        whereis.chmod(0o755)
        env = {**os.environ, "BPFTOOL": str(tool),
               "PATH": str(binaries) + ":" + os.environ["PATH"]}

        def detect():
            result = subprocess.run([shutil.which("dash"), str(self.configure)],
                                    env=env, capture_output=True, text=True, check=True)
            return next(line for line in result.stdout.splitlines() if line.startswith("RESULT="))

        self.assertEqual(detect(), "RESULT=")
        fix.repair(self.package, self.report)
        self.assertEqual(detect(), "RESULT=" + str(tool))
        self.assertTrue(os.stat(self.configure).st_mode & 0o111)

    def test_only_xdp_stamps_are_invalidated_and_successful_rebuild_is_retained(self):
        for name in (".configured_hash", ".built", ".prepared_hash", "cached.o"):
            (self.package / name).write_text("keep")
        kernel = self.package.parent / "linux-rockchip_armv8/.built"
        kernel.parent.mkdir()
        kernel.write_text("kernel-cache")
        fix.repair(self.package, self.report)
        self.assertFalse((self.package / ".configured_hash").exists())
        self.assertFalse((self.package / ".built").exists())
        self.assertEqual((self.package / "cached.o").read_text(), "keep")
        self.assertTrue((self.package / ".prepared_hash").exists())
        self.assertEqual(kernel.read_text(), "kernel-cache")
        patch = self.report.read_bytes()
        (self.package / ".built").write_text("completed")
        (self.package / "config.mk").write_text("BPFTOOL:=/staged/bpftool\n")
        fix.repair(self.package, self.report)
        self.assertEqual((self.package / ".built").read_text(), "completed")
        self.assertEqual(self.report.read_bytes(), patch)

    def test_interrupted_repair_recovers_and_unexpected_source_is_untouched(self):
        self.configure.write_text(CONFIGURE.replace(fix.BROKEN, fix.PORTABLE))
        (self.package / "config.mk").write_text("BPFTOOL:=\n")
        (self.package / ".configured_hash").touch()
        fix.repair(self.package, self.report)
        self.assertFalse((self.package / ".configured_hash").exists())
        self.configure.write_text("unexpected source\n")
        (self.package / ".built").touch()
        with self.assertRaises(ValueError):
            fix.repair(self.package, self.report)
        self.assertEqual(self.configure.read_text(), "unexpected source\n")
        self.assertTrue((self.package / ".built").exists())


if __name__ == "__main__":
    unittest.main()
