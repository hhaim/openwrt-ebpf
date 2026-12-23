import base64
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prepare = load("prepare_config", "prepare-config.py")
rpc = load("collect_rpc", "collect-router-rpc.py")
from defaults_snapshot import snapshot
BOARD = {"board_name": "friendlyarm,nanopi-r5s", "release": {"distribution": "OpenWrt", "version": "24.10.8", "revision": "r-old", "target": "rockchip/armv8"}}


def archive(files, link=None):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size, member.mode = len(data), 0o600
            tar.addfile(member, io.BytesIO(data))
        if link:
            member = tarfile.TarInfo(link)
            member.type, member.linkname = tarfile.SYMTYPE, "/etc/shadow"
            tar.addfile(member)
    return output.getvalue()


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.board = self.root / "board.json"
        self.board.write_text(json.dumps(BOARD))

    def prepare(self, data):
        backup = self.root / "backup.tar.gz"
        backup.write_bytes(data)
        files = {"etc/config/network": b"config interface 'lan'\n option ipaddr '192.0.2.1'\n",
                 "etc/config/firewall": b"config defaults\n option input 'REJECT'\n",
                 "etc/shadow": b"root:*:0:0:99999:7:::\n"}
        for kind in ("old", "new"):
            (self.root / (kind + ".json")).write_text(json.dumps(snapshot(BOARD, archive(files), "image-offline")))
        metadata = {"supported_devices": [BOARD["board_name"]],
                    "version": {"dist": "OpenWrt", **{k: BOARD["release"][k] for k in ("version", "revision", "target")}}}
        (self.root / "image.json").write_text(json.dumps(metadata))
        return prepare.prepare(backup, self.board, self.root / "overlay", self.root / "old.json",
                               self.root / "new.json", self.root / "image.json")

    def test_delta_config_and_credentials_without_old_package_feeds(self):
        self.prepare(archive({"etc/config/network": b"config interface 'lan'\n option ipaddr '198.51.100.1'\n",
                              "etc/config/firewall": b"config defaults\n option input 'ACCEPT'\n",
                              "etc/shadow": b"root:private:0:0:99999:7:::\n", "etc/opkg/custom.conf": b"old feed"}))
        self.assertIn(b"ACCEPT", (self.root / "overlay/etc/config/firewall").read_bytes())
        self.assertIn(b"private", (self.root / "overlay/etc/shadow").read_bytes())
        self.assertFalse((self.root / "overlay/etc/opkg/custom.conf").exists())
        self.assertEqual(os.stat(self.root / "overlay/etc/shadow").st_mode & 0o777, 0o600)

    def test_reject_unsafe_paths_links_and_vendor_before_extracting(self):
        for data in (archive({"../escape": b"x"}), archive({"etc/config/network": b"n"}, "etc/link")):
            with self.assertRaises(ValueError):
                self.prepare(data)
            self.assertFalse((self.root / "overlay").exists())
        self.board.write_text(json.dumps({**BOARD, "release": {"distribution": "FriendlyWrt", "version": "24.10.8", "revision": "r-old", "target": "rockchip/armv8"}}))
        with self.assertRaises(ValueError):
            self.prepare(archive({"etc/config/network": b"n"}))

    def collect(self, truncated=False, packages="luci\nbusybox\n"):
        calls = []
        data = archive({"etc/config/network": b"network"})
        if truncated:
            data = data[:-2]

        def reply(request, **kwargs):
            payload = json.loads(request.data)
            _, obj, method, args = payload["params"]
            calls.append((obj, method, args))
            if (obj, method) == ("session", "login"):
                result = {"ubus_rpc_session": "a" * 32}
            elif (obj, method) == ("system", "board"):
                result = BOARD
            elif (obj, method) == ("file", "exec"):
                command = args["params"][1]
                self.assertIn(command, (rpc.PACKAGE_COMMAND, "sysupgrade -b - | base64", rpc.HARDWARE_COMMAND))
                result = {"code": 0, "stdout": packages if command == rpc.PACKAGE_COMMAND else "0123456789abcdef0123456789abcdef\n" if command == rpc.HARDWARE_COMMAND else base64.b64encode(data).decode()}
            else:
                self.assertEqual((obj, method), ("session", "destroy"))
                result = {}
            return io.BytesIO(json.dumps({"id": payload["id"], "result": [0, result]}).encode())

        with patch.object(rpc, "urlopen", reply):
            rpc.collect(rpc.Rpc("https://example.invalid/ubus"), "root", "test-password", self.root / "inputs")
        hardware = json.loads((self.root / "inputs/router-hardware.json").read_text())
        self.assertEqual(hardware["mmc_cid"], "0123456789abcdef0123456789abcdef")
        self.assertFalse((self.root / "inputs/original-defaults.json").exists())
        return calls

    def test_rpc_collects_private_backup_and_uses_only_backup_commands(self):
        calls = self.collect()
        self.assertEqual(calls[-1][:2], ("session", "destroy"))
        self.assertEqual(os.stat(self.root / "inputs/backup.tar.gz").st_mode & 0o777, 0o600)
        for file in (self.root / "inputs").iterdir():
            self.assertNotIn(b"test-password", file.read_bytes())
            self.assertNotIn(b"a" * 32, file.read_bytes())

    def test_rpc_rejects_truncated_gzip_instead_of_saving_partial_backup(self):
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.collect(truncated=True)
        self.assertFalse((self.root / "inputs/backup.tar.gz").exists())

    def test_rpc_rejects_empty_inventory_without_replacing_existing_inputs(self):
        inputs = self.root / "inputs"
        inputs.mkdir()
        for name in ("packages.txt", "backup.tar.gz"):
            (inputs / name).write_bytes(b"existing")
        with self.assertRaisesRegex(ValueError, "empty installed-package list"):
            self.collect(packages=" \n")
        for name in ("packages.txt", "backup.tar.gz"):
            self.assertEqual((inputs / name).read_bytes(), b"existing")
        self.assertFalse((inputs / "router-board.json").exists())

    def test_dependency_check_never_installs_without_explicit_flag(self):
        result, log = self.dependency_check([])
        self.assertEqual(result.returncode, 1)
        self.assertIn("--install", result.stderr)
        self.assertEqual(log, "")

    def test_dependency_install_requests_sudo_only_for_missing_package(self):
        result, log = self.dependency_check(["--install"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("dependencies are installed", result.stdout)
        self.assertIn("install -y --no-install-recommends python3-pyelftools", log)
        if os.geteuid() != 0:
            self.assertEqual(log.count("sudo "), 2)

    def dependency_check(self, arguments):
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        commands = {
            "uname": "echo Linux",
            "dpkg": "echo amd64",
            "dpkg-query": '''if [ "$3" = python3-pyelftools ] && [ ! -f "$DEPS_STATE" ]; then exit 1; fi
echo 'install ok installed' ''',
            "apt-get": '''echo "apt-get $*" >> "$DEPS_LOG"
if [ "$1" = install ]; then touch "$DEPS_STATE"; fi''',
            "sudo": '''echo "sudo $*" >> "$DEPS_LOG"
exec "$@"''',
        }
        for name, code in commands.items():
            path = bin_dir / name
            path.write_text("#!/bin/sh\n" + code + "\n")
            path.chmod(0o755)
        log = self.root / "calls.log"
        env = {**os.environ, "PATH": str(bin_dir) + ":" + os.environ["PATH"],
               "DEPS_LOG": str(log), "DEPS_STATE": str(self.root / "installed")}
        result = subprocess.run([sys.executable, "-c",
                                 "import os, runpy, sys; sys.path.insert(0, os.path.dirname(sys.argv[1])); sys.platform = 'linux'; runpy.run_path(sys.argv.pop(1), run_name='__main__')",
                                 str(ROOT / "scripts/openwrt.py"), "check", "--native", *arguments],
                                env=env, capture_output=True, text=True)
        return result, log.read_text() if log.exists() else ""


if __name__ == "__main__":
    unittest.main()
