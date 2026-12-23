#!/usr/bin/env python3
"""Build and migrate NanoPi R5S OpenWrt on a remote Linux host."""

import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile

from build_firmware import image_metadata, prepare_command
from flash_sd import flash
from router_backup import collect_ssh
from settings import DEFAULT_REF, DEFAULT_REPO, PROJECT, Settings, ssh_target

BUILDER_IMAGE = "openwrt-r5s-builder:25.12"
NATIVE_PACKAGES = """
bash binutils bison build-essential bzip2 ca-certificates clang file flex g++
gawk gettext git jq libelf-dev libncurses-dev libssl-dev libxml-parser-perl
make patch perl python3 python3-dev python3-pyelftools python3-setuptools proot
qemu-user-static squashfs-tools rsync subversion swig time unzip wget xsltproc
zlib1g-dev zstd
""".split()


def require_linux(regular_user=False):
    if sys.platform != "linux":
        raise ValueError("This command requires Linux. SSH into BUILD_SERVER and rerun it there.")
    if regular_user and os.geteuid() == 0:
        raise ValueError("Run as a regular Linux user. Use DOCKER_SUDO=1 if Docker requires sudo.")


def run(*arguments, **options):
    return subprocess.run(arguments, check=True, **options)


@contextmanager
def lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".openwrt.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another OpenWrt command is using this working directory.") from error
        yield


def sync(settings, host_arg):
    host = ssh_target(host_arg or settings.get("BUILD_SERVER"))
    directory = settings.get("BUILD_SERVER_DIR", "openwrt-r5s")
    target = PurePosixPath(directory)
    if (not re.fullmatch(r"/?[A-Za-z0-9_][A-Za-z0-9_./-]*", directory)
            or ".." in target.parts or str(target) == "/"):
        raise ValueError("BUILD_SERVER_DIR must be a safe absolute path or a path relative to the SSH home.")
    source = settings.project
    files = [".gitignore", ".env.example", "README.md", "AGENTS.md", ".agent/README.md",
             "inputs/README.md", "inputs/packages.example.txt", "scripts/Dockerfile", "scripts/.dockerignore"]
    for folder in ("scripts", "tests"):
        files.extend(str(path.relative_to(source)) for path in sorted((source / folder).glob("*.py")))
    if any((source / file).resolve() != source / file or not (source / file).is_file()
           for file in files):
        raise ValueError("Sync expects regular project files with no symlinks.")
    run("ssh", "-o", "StrictHostKeyChecking=yes", "--", host, f"mkdir -p -- {target}")
    run("rsync", "-avR", "-e", "ssh -o StrictHostKeyChecking=yes", "--", *files, f"{host}:{target}/", cwd=source)


class Workflow:
    def __init__(self, settings, native):
        self.settings = settings
        self.project = settings.project
        self.inputs = settings.path("INPUT_DIR", "inputs")
        self.output = self.project / "output"
        self.scripts = self.project / "scripts"
        self.native = native
        self.source = settings.path("SOURCE_DIR", ".work/linux/openwrt")
        self.work = settings.path("BUILDER_DIR", ".work/docker")
        self.image = settings.get("BUILDER_IMAGE", BUILDER_IMAGE)
        self.docker = ["sudo", "docker"] if settings.flag("DOCKER_SUDO") == "1" else ["docker"]

    def check(self, install=False):
        if self.native:
            missing = self.missing_native()
            if missing and not install:
                raise ValueError("Missing dependencies: " + ", ".join(missing) + ". Run check --native --install.")
            if missing:
                self.apt_install(missing)
                if self.missing_native():
                    raise ValueError("Some Linux dependencies are still unavailable.")
            print("Linux build dependencies are installed.")
        else:
            if install and not self.docker_ready():
                if not shutil.which("docker"):
                    self.apt_install(["docker.io"])
                run(*self.privileged(), "systemctl", "start", "docker")
            if not self.docker_ready():
                raise ValueError("Docker is unavailable. Use check --install, set DOCKER_SUDO=1, or ask your administrator.")
            print("Docker is available.")

    @staticmethod
    def privileged():
        return [] if os.geteuid() == 0 else ["sudo"]

    def apt_install(self, packages):
        if not shutil.which("apt-get"):
            raise ValueError("Automatic installation supports Debian/Ubuntu Linux with apt-get.")
        privileged = self.privileged()
        run(*privileged, "apt-get", "update")
        run(*privileged, "apt-get", "install", "-y", "--no-install-recommends", *packages)

    @staticmethod
    def missing_native():
        if not shutil.which("dpkg-query"):
            raise ValueError("The native dependency check requires Debian/Ubuntu Linux.")
        packages = NATIVE_PACKAGES.copy()
        if subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip() == "amd64":
            packages.extend(("gcc-multilib", "g++-multilib"))
        missing = []
        for package in packages:
            result = subprocess.run(["dpkg-query", "-W", "-f=${Status}", package], capture_output=True, text=True)
            if result.returncode or result.stdout.strip() != "install ok installed":
                missing.append(package)
        return missing

    def docker_ready(self):
        return bool(shutil.which("docker")) and subprocess.run(
            [*self.docker, "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode == 0

    def tools(self):
        self.check()
        run(*self.docker, "build", "--file", self.scripts / "Dockerfile", "--tag", self.image, self.scripts)

    def container(self, entrypoint, volumes=(), variables=None, workdir=None):
        command = [*self.docker, "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}",
                   "--env", "PYTHONDONTWRITEBYTECODE=1", "--entrypoint", entrypoint]
        if workdir:
            command += ["--workdir", workdir]
        for host, guest, mode in volumes:
            if ":" in str(host):
                raise ValueError("Docker bind mount paths cannot contain a colon.")
            command += ["--volume", f"{host}:{guest}:{mode}"]
        for key, value in (variables or {}).items():
            command += ["--env", f"{key}={value}"]
        return [*command, self.image]

    def project_volumes(self, input_mode="ro", output_mode="ro"):
        return [(self.scripts, "/project/scripts", "ro"),
                (self.inputs, "/project/inputs", input_mode),
                (self.output, "/project/output", output_mode)]

    def verify(self, directory):
        if self.native:
            run("sha256sum", "-c", "BUILD-SHA256SUMS", cwd=directory)
        else:
            run(*self.container("sha256sum", [(directory, "/output", "ro")], workdir="/output"),
                "-c", "BUILD-SHA256SUMS")

    def firmware(self, configured=False, expected="", export=False, ref=None):
        variant = "configured" if configured else "clean"
        output = self.output / variant
        saved_ref = output / "build-ref.txt"
        if export and saved_ref.is_file():
            ref = saved_ref.read_text().strip()
        ref = ref or self.settings.get("OPENWRT_REF", DEFAULT_REF)
        self.inputs.mkdir(parents=True, exist_ok=True, mode=0o700)
        output.mkdir(parents=True, exist_ok=True)
        if configured:
            output.chmod(0o700)
        variables = {
            "OPENWRT_REF": ref, "OPENWRT_REPO": self.settings.get("OPENWRT_REPO", DEFAULT_REPO),
            "EXPECTED_OPENWRT_COMMIT": expected, "INCLUDE_ROUTER_INPUTS": str(int(configured)),
            "VALIDATE_ONLY": self.settings.flag("VALIDATE_ONLY"),
        }
        if self.native:
            if not export:
                self.check()
            variables.update(PROJECT_DIR=str(self.project), SOURCE_DIR=str(self.source), INPUT_DIR=str(self.inputs),
                             OUTPUT_DIR=str(output), JOBS=self.settings.jobs(4))
            command = [sys.executable, self.scripts / "build_firmware.py"]
        else:
            if export:
                self.check()
                if not (self.work / "build/openwrt").is_dir():
                    raise ValueError("The Docker build cache is missing. Check BUILDER_DIR.")
            else:
                self.tools()
                (self.work / "build/.home").mkdir(parents=True, exist_ok=True)
            variables.update(HOME="/work/build/.home", OUTPUT_DIR=f"/project/output/{variant}")
            if not export:
                default_jobs = os.cpu_count() or 1
                variables["JOBS"] = self.settings.jobs(default_jobs)
            volumes = [*self.project_volumes(output_mode="rw"), (self.work, "/work", "ro" if export else "rw")]
            command = [*self.container("python3", volumes, variables), "/project/scripts/build_firmware.py"]
            variables = {}
        env = {**os.environ, **variables, "PYTHONDONTWRITEBYTECODE": "1"}
        if export:
            run(*command, "--export", env=env)
        else:
            logs = self.project / "build-logs"
            logs.mkdir(exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(dir=logs, mode="wb", prefix=f"{variant}-", suffix=".log", delete=False) as log:
                print(f"Build log: {log.name}", flush=True)
                with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
                    assert process.stdout is not None
                    for chunk in iter(process.stdout.read1, b""):
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                        log.write(chunk)
                    code = process.wait()
                    if code:
                        raise subprocess.CalledProcessError(code, command)
        if export or self.settings.flag("VALIDATE_ONLY") != "1":
            self.verify(output)

    def defaults(self, kind, image=None, checksum=None):
        if bool(image) != bool(checksum):
            raise ValueError("--image and --sha256 must be used together.")
        cache = self.project / ".work/defaults"
        for directory in (self.inputs, self.output, cache):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        options = [kind]
        if self.native:
            command = [sys.executable, self.scripts / "image_defaults.py", "--project", self.project,
                       "--inputs", self.inputs, "--cache", cache,
                       "--fwtool", self.source / "staging_dir/host/bin/fwtool"]
        else:
            self.check()
            volumes = [*self.project_volumes(input_mode="rw"), (self.work, "/work", "ro"),
                       (cache, "/defaults-cache", "rw")]
            if image:
                volumes.append((image.resolve(strict=True), "/original.img.gz", "ro"))
                image = "/original.img.gz"
            command = [*self.container("python3", volumes), "/project/scripts/image_defaults.py"]
        if image:
            options += ["--image", image, "--sha256", checksum]
        run(*command, *options)

    def merge(self, preview, image=None, checksum=None):
        clean = self.output / "clean"
        for name in ("BUILD-SHA256SUMS", "build-ref.txt", "openwrt-commit.txt"):
            if not (clean / name).is_file():
                raise ValueError("Clean artifacts are missing. Run build or export first.")
        metadata = image_metadata(clean)
        names = ["backup.tar.gz", "router-board.json", "router-hardware.json"]
        if not preview:
            names.append("packages.txt")
        for name in names:
            path = self.inputs / name
            if not path.is_file():
                raise ValueError(f"Missing file: {path}")
            if not path.stat().st_size or (name == "packages.txt" and not path.read_text().strip()):
                raise ValueError(f"Empty file: {path}")
        if not self.native:
            self.check()
        self.verify(clean)
        self.defaults("all", image, checksum)
        if not preview:
            self.firmware(configured=True, ref=(clean / "build-ref.txt").read_text().strip(),
                          expected=(clean / "openwrt-commit.txt").read_text().strip())
            return
        preview_dir = self.output / "preview"
        preview_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        preview_dir.chmod(0o700)
        if self.native:
            command = prepare_command(self.project, self.inputs, metadata, preview_dir / "unused-overlay",
                                      preview_dir / "migration-report.json")
            diff = preview_dir / "configuration.diff"
        else:
            project = Path("/project")
            preview_path = Path("/preview")
            command = self.container("python3", [*self.project_volumes(), (preview_dir, "/preview", "rw")])
            command += prepare_command(project, project / "inputs", project / "output/clean" / metadata.name,
                                       preview_path / "unused-overlay", preview_path / "migration-report.json")[1:]
            diff = preview_path / "configuration.diff"
        run(*command, "--preview", "--diff-file", diff)


def parser_for_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", help="Sync shareable files to BUILD_SERVER").add_argument("--host")
    check = commands.add_parser("check", help="Check Linux build dependencies")
    check.add_argument("--install", action="store_true")
    commands.add_parser("tools", help="Build the Docker tooling image")
    build = commands.add_parser("build", help="Build clean eBPF-enabled firmware")
    build.add_argument("--validate-only", action="store_true")
    export = commands.add_parser("export", help="Export existing compiler artifacts")
    export.add_argument("--configured", action="store_true")
    defaults = commands.add_parser("defaults", help="Extract old and new firmware defaults")
    defaults.add_argument("kind", nargs="?", choices=("original", "new", "all"), default="all")
    merge = commands.add_parser("merge", help="Preview or build the configured image")
    merge.add_argument("--diff", action="store_true")
    for command in (check, build, export, defaults, merge):
        command.add_argument("--native", action="store_true")
    for command in (defaults, merge):
        command.add_argument("--image", type=Path)
        command.add_argument("--sha256")
    backup = commands.add_parser("backup", help="Collect a read-only router backup")
    transport = backup.add_mutually_exclusive_group()
    transport.add_argument("--ssh")
    transport.add_argument("--rpc", nargs="?", const="", help="Use HTTPS RPC, with an optional URL")
    backup.add_argument("--output", type=Path)
    flash_cmd = commands.add_parser("flash", help="Write an image to an SD card attached to Linux")
    flash_cmd.add_argument("--image", type=Path)
    flash_cmd.add_argument("--device", required=True)
    return parser


def main():
    parser = parser_for_cli()
    args = parser.parse_args()
    command = args.command
    os.umask(0o077)
    try:
        if command in {"check", "tools", "build", "export", "defaults", "merge", "flash"}:
            require_linux(regular_user=command in {"build", "export", "defaults", "merge", "tools"})
        settings = Settings()
        if command == "sync":
            sync(settings, args.host)
            return
        if command == "backup":
            output = args.output or settings.path("INPUT_DIR", "inputs")
            with lock(PROJECT / ".work"):
                if args.rpc is None:
                    collect_ssh(args.ssh or settings.get("ROUTER_SSH"), output)
                else:
                    options = [args.rpc] if args.rpc else []
                    run(sys.executable, PROJECT / "scripts/collect-router-rpc.py", *options, "--output", output)
            return
        if command == "flash":
            flash(args.image or settings.path("FLASH_IMAGE"), args.device)
            return
        workflow = Workflow(settings, getattr(args, "native", False))
        if args.command == "build" and args.validate_only:
            settings.values["VALIDATE_ONLY"] = "1"
        with lock(PROJECT / ".work") if command in {"build", "export", "defaults", "merge"} else nullcontext():
            if command == "check":
                workflow.check(args.install)
            elif command == "tools":
                workflow.tools()
            elif command == "build":
                workflow.firmware()
            elif command == "export":
                workflow.firmware(configured=args.configured, export=True)
            elif command == "defaults":
                workflow.defaults(args.kind, args.image, args.sha256)
            else:
                workflow.merge(args.diff, args.image, args.sha256)
    except subprocess.CalledProcessError as error:
        parser.exit(error.returncode if error.returncode > 0 else 1, f"{Path(error.cmd[0]).name} failed.\n")
    except (OSError, ValueError, EOFError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
