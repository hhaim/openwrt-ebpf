import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent


class DockerWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / "kit"
        shutil.copytree(ROOT / "scripts", self.project / "scripts")
        for name in (".agent", "inputs", "tests"):
            shutil.copytree(ROOT / name, self.project / name, ignore=shutil.ignore_patterns("__pycache__"))
        for name in (".env.example", ".gitignore", "AGENTS.md", "README.md"):
            shutil.copy2(ROOT / name, self.project / name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.log = self.root / "calls.jsonl"
        docker = self.bin / "docker"
        docker.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
args = sys.argv[1:]
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
if os.environ.get("DOCKER_NEEDS_SUDO") and not os.environ.get("FAKE_SUDO"):
    sys.exit(13)
if args == ["info"] and os.environ.get("DOCKER_UNAVAILABLE"):
    sys.exit(1)
if "INCLUDE_ROUTER_INPUTS=0" in args and os.environ.get("DOCKER_FAIL_BUILD"):
    sys.exit(17)
''')
        docker.chmod(0o755)
        for name, code in {"uname": "echo Linux", "sudo": "exit 97", "apt-get": "exit 97"}.items():
            path = self.bin / name
            path.write_text("#!/bin/sh\n" + code + "\n")
            path.chmod(0o755)
        self.env = {**os.environ, "PATH": str(self.bin) + ":" + os.environ["PATH"],
                    "DOCKER_LOG": str(self.log)}
        for key in ("JOBS", "BUILDER_DIR", "BUILDER_IMAGE", "INCLUDE_ROUTER_INPUTS",
                    "VALIDATE_ONLY", "EXPECTED_OPENWRT_COMMIT", "DOCKER_SUDO",
                    "DOCKER_NEEDS_SUDO", "FAKE_SUDO"):
            self.env.pop(key, None)

    def run_script(self, name, *arguments, **environment):
        return subprocess.run([sys.executable, "-c",
                               "import os, runpy, sys; sys.path.insert(0, os.path.dirname(sys.argv[1])); sys.platform = 'linux'; runpy.run_path(sys.argv.pop(1), run_name='__main__')",
                               str(self.project / "scripts/openwrt.py"), name, *arguments],
                              env={**self.env, **environment}, capture_output=True, text=True)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    @unittest.skipIf(os.geteuid() == 0, "Compiler runner intentionally refuses root")
    def test_clean_build_uses_scripts_context_host_disk_cores_and_user(self):
        result = self.run_script("build", VALIDATE_ONLY="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        build = next(call for call in calls if call[0] == "build")
        self.assertEqual(build[-1], str(self.project / "scripts"))
        compile_call = next(call for call in calls if "INCLUDE_ROUTER_INPUTS=0" in call)
        self.assertIn(f"JOBS={os.cpu_count() or 1}", compile_call)
        self.assertIn("OUTPUT_DIR=/project/output/clean", compile_call)
        self.assertEqual(compile_call[compile_call.index("--user") + 1],
                         f"{os.getuid()}:{os.getgid()}")
        self.assertIn(str(self.project / ".work/docker") + ":/work:rw", compile_call)
        self.assertTrue((self.project / ".work/docker/build/.home").is_dir())
        self.assertFalse(any(call[0] == "volume" for call in calls))

    @unittest.skipIf(os.geteuid() == 0, "Compiler runner intentionally refuses root")
    def test_build_failure_is_propagated_through_log_pipe(self):
        result = self.run_script("build", VALIDATE_ONLY="1", JOBS="2",
                                 DOCKER_FAIL_BUILD="1")
        self.assertEqual(result.returncode, 17, result.stderr)

    def merge_inputs(self):
        clean = self.project / "output/clean"
        clean.mkdir(parents=True)
        originals = {"BUILD-SHA256SUMS": "fixture", "build-ref.txt": "v25.12.5\n",
                     "openwrt-commit.txt": "fixed-source-commit\n"}
        for name, value in originals.items():
            (clean / name).write_text(value)
        inputs = self.project / "inputs"
        inputs.mkdir(exist_ok=True)
        (inputs / "packages.txt").write_text("luci\n")
        for name in ("backup.tar.gz", "router-board.json", "router-hardware.json", "original-defaults.json", "new-defaults.json"):
            (inputs / name).write_text("fixture")
        (clean / "r5s-squashfs-sysupgrade.img.gz.metadata.json").write_text("fixture")
        return clean, originals

    @unittest.skipIf(os.geteuid() == 0, "Compiler runner intentionally refuses root")
    def test_merge_checks_clean_artifacts_and_pins_source_commit(self):
        clean, originals = self.merge_inputs()
        result = self.run_script("merge", VALIDATE_ONLY="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        verify = next(call for call in calls if "sha256sum" in call and "--workdir" in call)
        self.assertIn(str(clean) + ":/output:ro", verify)
        compile_call = next(call for call in calls if "INCLUDE_ROUTER_INPUTS=1" in call)
        self.assertIn("EXPECTED_OPENWRT_COMMIT=fixed-source-commit", compile_call)
        self.assertIn("OUTPUT_DIR=/project/output/configured", compile_call)
        for name, value in originals.items():
            self.assertEqual((clean / name).read_text(), value)

    def test_sudo_diff_uses_existing_image_read_only_inputs_and_no_build_cache(self):
        self.enable_sudo_docker()
        clean, originals = self.merge_inputs()
        result = self.run_script("merge", "--diff")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        preview = calls[-1]
        self.assertIn("--preview", preview)
        self.assertIn("--diff-file", preview)
        self.assertIn(str(self.project / "scripts") + ":/project/scripts:ro", preview)
        self.assertIn(str(self.project / "output/preview") + ":/preview:rw", preview)
        self.assertEqual(preview[preview.index("--entrypoint") + 1], "python3")
        self.assertEqual(preview[preview.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")
        self.assertFalse(any(call[0] == "build" for call in calls))
        self.assertFalse((self.project / "output/configured").exists())
        self.assertEqual((self.project / "output/preview").stat().st_mode & 0o777, 0o700)
        self.assert_all_docker_calls_use_sudo()
        for name, value in originals.items():
            self.assertEqual((clean / name).read_text(), value)

    def test_diff_accepts_missing_or_empty_package_inventory(self):
        self.merge_inputs()
        packages = self.project / "inputs/packages.txt"
        for value in (None, "", " \n"):
            with self.subTest(value=value):
                if value is None:
                    packages.unlink()
                else:
                    packages.write_text(value)
                result = self.run_script("merge", "--diff")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--preview", self.calls()[-1])

    def test_image_build_rejects_missing_or_empty_package_inventory_before_docker(self):
        self.merge_inputs()
        packages = self.project / "inputs/packages.txt"
        for value, message in ((None, "Missing file:"), ("", "Empty file:"), (" \n", "Empty file:")):
            with self.subTest(value=value):
                if value is None:
                    packages.unlink()
                else:
                    packages.write_text(value)
                result = self.run_script("merge")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(message + " " + str(packages), result.stderr)
                self.assertFalse(self.log.exists())

    def test_diff_still_requires_nonempty_router_backup_at_absolute_path(self):
        self.merge_inputs()
        backup = self.project / "inputs/backup.tar.gz"
        backup.write_bytes(b"")
        result = self.run_script("merge", "--diff")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Empty file: " + str(backup), result.stderr)
        self.assertFalse(self.log.exists())

    def test_defaults_wrapper_uses_container_tools_and_read_only_firmware_cache(self):
        self.enable_sudo_docker()
        self.merge_inputs()
        result = self.run_script("defaults", "original")
        self.assertEqual(result.returncode, 0, result.stderr)
        call = self.calls()[-1]
        self.assertEqual(call[-2:], ["/project/scripts/image_defaults.py", "original"])
        self.assertIn(str(self.project / ".work/docker") + ":/work:ro", call)
        self.assertIn(str(self.project / ".work/defaults") + ":/defaults-cache:rw", call)
        self.assertIn(str(self.project / "scripts") + ":/project/scripts:ro", call)
        self.assertFalse(any(args[0] == "build" for args in self.calls()))
        self.assert_all_docker_calls_use_sudo()

    def test_docker_check_is_read_only_and_install_is_noop_when_ready(self):
        result = self.run_script("check", DOCKER_UNAVAILABLE="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("administrator", result.stderr)
        result = self.run_script("check", "--install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Docker is available", result.stdout)

    def enable_sudo_docker(self):
        self.sudo_log = self.root / "sudo.jsonl"
        self.env.update(DOCKER_SUDO="1", DOCKER_NEEDS_SUDO="1", SUDO_LOG=str(self.sudo_log))
        sudo = self.bin / "sudo"
        sudo.write_text(f"#!{sys.executable}\n" + '''import json, os, sys
with open(os.environ["SUDO_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
os.environ["FAKE_SUDO"] = "1"
os.execvp(sys.argv[1], sys.argv[1:])
''')
        sudo.chmod(0o755)

    def assert_all_docker_calls_use_sudo(self):
        sudo_calls = [json.loads(line) for line in self.sudo_log.read_text().splitlines()]
        self.assertEqual([call[1:] for call in sudo_calls], self.calls())
        self.assertTrue(all(call[0] == "docker" for call in sudo_calls))

    @unittest.skipIf(os.geteuid() == 0, "Compiler runner intentionally refuses root")
    def test_sudo_docker_build_keeps_regular_compiler_uid(self):
        self.enable_sudo_docker()
        self.test_clean_build_uses_scripts_context_host_disk_cores_and_user()
        self.assert_all_docker_calls_use_sudo()

    @unittest.skipIf(os.geteuid() == 0, "Compiler runner intentionally refuses root")
    def test_sudo_docker_merge_uses_sudo_for_verification_and_build(self):
        self.enable_sudo_docker()
        self.test_merge_checks_clean_artifacts_and_pins_source_commit()
        self.assert_all_docker_calls_use_sudo()

    @unittest.skipIf(os.geteuid() == 0, "Export runner intentionally refuses root")
    def test_sudo_export_uses_existing_image_and_read_only_cache(self):
        self.enable_sudo_docker()
        cache = self.project / ".work/docker"
        (cache / "build/openwrt").mkdir(parents=True)
        result = self.run_script("export")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertFalse(any(call[0] == "build" for call in calls))
        run = next(call for call in calls if call[-1] == "--export")
        self.assertEqual(run[-2:], ["/project/scripts/build_firmware.py", "--export"])
        self.assertIn(str(cache) + ":/work:ro", run)
        self.assertEqual(run[run.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")
        self.assert_all_docker_calls_use_sudo()

    def test_sync_uses_local_env_and_copies_only_shareable_files(self):
        for name, body in {"rsync": 'printf "%s\\n" "$@" > "$RSYNC_LOG"', "ssh": "exit 0"}.items():
            command = self.bin / name
            command.write_text("#!/bin/sh\n" + body + "\n")
            command.chmod(0o755)
        log = self.root / "rsync.log"
        (self.project / ".env").write_text("BUILD_SERVER=user@builder.example.invalid\nBUILD_SERVER_DIR=r5s-kit\n")
        result = self.run_script("sync", RSYNC_LOG=str(log))
        self.assertEqual(result.returncode, 0, result.stderr)
        args = log.read_text().splitlines()
        self.assertEqual(args[-1], "user@builder.example.invalid:r5s-kit/")
        self.assertIn("scripts/openwrt.py", args)
        self.assertIn(".env.example", args)
        self.assertNotIn(".env", args)
        self.assertNotIn("inputs/backup.tar.gz", args)
        log.unlink()
        result = self.run_script("sync", "--host", "-bad;host", RSYNC_LOG=str(log))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(log.exists())

    def test_non_linux_build_stops_before_docker(self):
        result = subprocess.run([sys.executable, "-c",
                                 "import os, runpy, sys; sys.path.insert(0, os.path.dirname(sys.argv[1])); sys.platform = 'darwin'; runpy.run_path(sys.argv.pop(1), run_name='__main__')",
                                 str(self.project / "scripts/openwrt.py"), "build"],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("requires Linux", result.stderr)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
