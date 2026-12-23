import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


class RouterCollectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()
        self.log = self.root / "ssh.jsonl"
        backup = self.root / "fixture.tar.gz"
        with tarfile.open(backup, "w:gz") as archive:
            data = b"fixture network"
            member = tarfile.TarInfo("etc/config/network")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        ssh = self.bin / "ssh"
        ssh.write_text(f"#!{sys.executable}\n" + '''import json, os, subprocess, sys
command = sys.argv[-1]
assert sys.argv[-2] == "root@192.0.2.1"
with open(os.environ["SSH_LOG"], "a") as log:
    log.write(json.dumps(command) + "\\n")
if command.startswith("ubus call system board"):
    if ";" in command and os.environ.get("FAIL_DIAGNOSTICS"):
        print("optional diagnostics unavailable", file=sys.stderr)
        sys.exit(7)
    print('{"board_name":"friendlyarm,nanopi-r5s"}')
elif "mmcblk1/device/cid" in command:
    print("0123456789abcdef0123456789abcdef")
elif command.lstrip().startswith("if command -v apk"):
    sys.exit(subprocess.run(["/bin/sh", "-c", command]).returncode)
else:
    assert command == "sysupgrade -b -"
    with open(os.environ["BACKUP_FIXTURE"], "rb") as backup:
        sys.stdout.buffer.write(backup.read())
''')
        ssh.chmod(0o755)
        self.env = {**os.environ, "PATH": str(self.bin) + ":" + os.environ["PATH"],
                    "INPUT_DIR": str(self.inputs), "SSH_LOG": str(self.log),
                    "BACKUP_FIXTURE": str(backup)}

    def manager(self, name, output, code=0):
        path = self.bin / name
        command = "info" if name == "apk" else "list-installed"
        path.write_text(f"#!{sys.executable}\n" +
                        f"import sys\nassert sys.argv[1:] == [{command!r}]\n"
                        f"sys.stdout.write({output!r})\nsys.exit({code})\n")
        path.chmod(0o755)

    def collect(self):
        return subprocess.run([sys.executable, str(ROOT / "scripts/openwrt.py"), "backup",
                               "--ssh", "root@192.0.2.1"], env=self.env,
                              capture_output=True, text=True)

    def test_apk_names_are_collected_without_parsing_versions(self):
        self.manager("apk", "xdp-tools\nbusybox\nluci\nbusybox\n")
        result = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.inputs / "packages.txt").read_text(),
                         "busybox\nluci\nxdp-tools\n")
        self.assertTrue((self.inputs / "backup.tar.gz").is_file())
        commands = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertIn("apk info", commands[3])
        self.assertNotIn("apk list", commands[3])
        self.assertEqual(commands[-1], "sysupgrade -b -")
        self.assertEqual((self.inputs / "packages.txt").stat().st_mode & 0o777, 0o600)

    def test_optional_diagnostics_failure_does_not_prevent_backup(self):
        self.manager("apk", "busybox\nluci\n")
        self.env["FAIL_DIAGNOSTICS"] = "1"
        result = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("optional system diagnostics failed", result.stderr)
        self.assertIn("Saving router inputs to " + str(self.inputs.resolve()), result.stdout)
        self.assertTrue((self.inputs / "backup.tar.gz").is_file())
        self.assertEqual((self.inputs / "packages.txt").read_text(), "busybox\nluci\n")
        commands = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertIn("ip link show", commands[2])
        self.assertNotIn("-brief", commands[2])

    def test_opkg_names_are_collected_without_versions(self):
        self.manager("opkg", "luci - 1.0\nbusybox - 1.2.3-r4\n")
        result = self.collect()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.inputs / "packages.txt").read_text(), "busybox\nluci\n")

    def test_empty_inventory_preserves_existing_package_list_and_backup(self):
        self.manager("apk", " \n")
        for name in ("packages.txt", "backup.tar.gz"):
            (self.inputs / name).write_bytes(b"existing")
        result = self.collect()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("empty installed-package list", result.stderr)
        for name in ("packages.txt", "backup.tar.gz"):
            self.assertEqual((self.inputs / name).read_bytes(), b"existing")

    def test_package_manager_failure_is_not_hidden_by_output_processing(self):
        for manager in ("apk", "opkg"):
            with self.subTest(manager=manager):
                self.manager(manager, "busybox\n", code=7)
                result = self.collect()
                self.assertEqual(result.returncode, 7, result.stderr)
                self.assertFalse((self.inputs / "packages.txt").exists())
                self.assertFalse((self.inputs / "backup.tar.gz").exists())
                (self.bin / manager).unlink()


if __name__ == "__main__":
    unittest.main()
