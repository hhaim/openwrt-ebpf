#!/usr/bin/env python3
"""Configure, compile and export NanoPi R5S OpenWrt firmware."""

import argparse
import hashlib
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from settings import DEFAULT_REF, DEFAULT_REPO

PACKAGES = {
    "bpftool-full", "ip-full", "kmod-sched-bpf", "libbpf", "luci",
    "tc-full", "xdp-loader", "xdp-monitor", "xdpdump",
}
BUILD_FLAGS = (
    "CONFIG_TARGET_rockchip=y",
    "CONFIG_TARGET_rockchip_armv8=y",
    "CONFIG_TARGET_rockchip_armv8_DEVICE_friendlyarm_nanopi-r5s=y",
    "CONFIG_TARGET_ROOTFS_EXT4FS=y",
    "CONFIG_TARGET_ROOTFS_SQUASHFS=y",
    "CONFIG_TARGET_ROOTFS_PARTSIZE=256",
    "# CONFIG_KERNEL_DEBUG_INFO_REDUCED is not set",
)
REQUIRED_CONFIG = ("CONFIG_KERNEL_DEBUG_INFO", "CONFIG_KERNEL_DEBUG_INFO_BTF", "CONFIG_KERNEL_BPF_EVENTS")
KERNEL_FLAGS = ("CONFIG_BPF", "CONFIG_BPF_SYSCALL", "CONFIG_BPF_JIT", "CONFIG_DEBUG_INFO_BTF", "CONFIG_BPF_EVENTS")
PROVENANCE = {
    "resolved.config", "requested-packages.txt", "openwrt-commit.txt", "feed-revisions.txt",
    "PRIVATE-BOOTSTRAP-WARNING.txt", "unavailable-packages.txt", "xdp-tools-configure.patch",
    "migration-report.json", "router-packages.txt", "package-migration.json",
}


def run(*command, cwd=None, **options):
    return subprocess.run(command, cwd=cwd, check=True, **options)


def capture(*command, cwd=None):
    return run(*command, cwd=cwd, stdout=subprocess.PIPE, text=True).stdout.strip()


def require_flags(config, flags):
    for flag in flags:
        if f"{flag}=y" not in config:
            raise ValueError(f"Required kernel setting is missing: {flag}")


def image_metadata(clean):
    matches = sorted(clean.glob("*squashfs-sysupgrade.img.gz.metadata.json"))
    if len(matches) != 1:
        raise ValueError("Expected exactly one finalized clean SquashFS image metadata file.")
    return matches[0]


def prepare_command(project, inputs, metadata, overlay, report):
    return [
        sys.executable, project / "scripts/prepare-config.py", inputs / "backup.tar.gz",
        inputs / "router-board.json", overlay, "--old-defaults", inputs / "original-defaults.json",
        "--new-defaults", inputs / "new-defaults.json", "--new-image-metadata", metadata, "--report", report,
    ]


@contextmanager
def configuration_overlay(project, inputs, source, output, configured):
    overlay = source / "files"
    if overlay.exists() or overlay.is_symlink():
        raise ValueError("The OpenWrt source already has a files/ overlay. Preserve or move it first.")
    if not configured:
        yield
        return
    try:
        run(*prepare_command(project, inputs, image_metadata(project / "output/clean"),
                             overlay, output / "migration-report.json"))
        yield
    finally:
        if overlay.is_dir():
            shutil.rmtree(overlay)


def requested_packages(project, inputs, source, output, configured):
    packages = PACKAGES.copy()
    inventory = inputs / "packages.txt"
    if configured and inventory.is_file():
        resolved = output / "router-packages.txt"
        run(sys.executable, project / "scripts/resolve-packages.py", inventory, source / "tmp/.packageinfo",
            "--output", resolved, "--report", output / "package-migration.json")
        for line in resolved.read_text().splitlines():
            package = re.sub(r"\s", "", line.partition("#")[0])
            if not package:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.+-]+", package):
                raise ValueError("Invalid package name in package inventory.")
            if package not in {"kernel", "ip-tiny", "tc-tiny", "bpftool-minimal"}:
                packages.add(package)
    return sorted(packages)


def make_with_retry(source, jobs, target):
    try:
        run("make", f"-j{jobs}", target, cwd=source)
    except subprocess.CalledProcessError:
        print(f"make {target} failed in parallel. Retrying serially.", file=sys.stderr, flush=True)
        run("make", "-j1", "V=s", target, cwd=source)


def compile_firmware(project, inputs, source, output, ref, repo, jobs, configured, expected_commit, validate_only):
    if not re.fullmatch(r"[1-9][0-9]*", jobs):
        raise ValueError("JOBS must be a positive integer.")
    if not (source / ".git").exists():
        source.parent.mkdir(parents=True, exist_ok=True)
        run("git", "clone", "--", repo, source)
    if capture("git", "status", "--porcelain", cwd=source):
        raise ValueError("OpenWrt source has local changes. Preserve them in a separate checkout.")
    run("git", "remote", "set-url", "origin", repo, cwd=source)
    run("git", "fetch", "--force", "--tags", "origin", cwd=source)
    commit = capture("git", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}", cwd=source)
    if expected_commit and commit != expected_commit:
        raise ValueError("Source commit differs from the clean image. Refusing the merge.")
    run("git", "checkout", "--detach", commit, cwd=source)
    output.mkdir(parents=True, exist_ok=True)
    if configured:
        output.chmod(0o700)

    stamp = build_stamp(source)
    stamp.unlink(missing_ok=True)
    (output / "BUILD-SHA256SUMS").unlink(missing_ok=True)
    with configuration_overlay(project, inputs, source, output, configured):
        run("./scripts/feeds", "update", "-a", cwd=source)
        run("./scripts/feeds", "install", "-a", cwd=source)
        packages = requested_packages(project, inputs, source, output, configured)
        config_file = source / ".config"
        config_file.write_text("\n".join((*BUILD_FLAGS, *(flag + "=y" for flag in REQUIRED_CONFIG),
                                           *(f"CONFIG_PACKAGE_{package}=y" for package in packages))) + "\n")
        run("make", "defconfig", cwd=source)
        config = set(config_file.read_text().splitlines())
        require_flags(config, REQUIRED_CONFIG)
        if "CONFIG_KERNEL_DEBUG_INFO_REDUCED=y" in config:
            raise ValueError("Reduced debug information is incompatible with BTF.")
        missing = [package for package in packages if f"CONFIG_PACKAGE_{package}=y" not in config]
        unavailable = output / "unavailable-packages.txt"
        if missing:
            unavailable.write_text("\n".join(missing) + "\n")
            raise ValueError(f"Requested packages unavailable for {ref}. See unavailable-packages.txt.")
        unavailable.unlink(missing_ok=True)

        shutil.copyfile(config_file, output / "resolved.config")
        (output / "requested-packages.txt").write_text("\n".join(packages) + "\n")
        (output / "openwrt-commit.txt").write_text(commit + "\n")
        (output / "build-ref.txt").write_text(ref + "\n")
        feeds = [f"{feed.name} {capture('git', 'rev-parse', 'HEAD', cwd=feed)}"
                 for feed in sorted((source / "feeds").glob("*")) if (feed / ".git").exists()]
        (output / "feed-revisions.txt").write_text("\n".join(feeds) + "\n" if feeds else "")
        warning = output / "PRIVATE-BOOTSTRAP-WARNING.txt"
        if configured:
            warning.write_text("PRIVATE FIRMWARE: contains configuration, passwords and keys from the router.\n")
        else:
            warning.unlink(missing_ok=True)
        if validate_only:
            print("Configuration validation complete. Firmware compilation was skipped.")
            return

        make_with_retry(source, jobs, "download")
        patch_output = output / "xdp-tools-configure.patch"
        patch_output.unlink(missing_ok=True)
        xdp = source / "package/network/utils/xdp-tools/Makefile"
        if xdp.is_file() and "PKG_VERSION:=1.6.3" in xdp.read_text().splitlines():
            run("make", "-j1", "V=s", "package/network/utils/xdp-tools/prepare", cwd=source)
            run(sys.executable, project / "scripts/fix-xdp-tools.py", source, patch_output)
        make_with_retry(source, jobs, "world")
        stamp.write_text(build_identity(output, commit, configured))
        export_images(project, source, output, ref, configured)


def build_stamp(source):
    relative = capture("git", "rev-parse", "--git-path", "openwrt-r5s-built", cwd=source)
    return source / relative


def build_identity(output, commit, configured):
    config_hash = hashlib.sha256((output / "resolved.config").read_bytes()).hexdigest()
    return f"{commit} {config_hash} {int(configured)}\n"


def is_artifact(path):
    return ("friendlyarm_nanopi-r5s" in path.name or path.suffix == ".manifest" or
            path.name in {"sha256sums", "profiles.json"})


def export_images(project, source, output, ref, configured):
    for name in ("resolved.config", "requested-packages.txt", "openwrt-commit.txt"):
        if not (output / name).is_file() or not (output / name).stat().st_size:
            raise ValueError(f"Missing build metadata: {name}. Run the build first.")
    commit = capture("git", "rev-parse", "HEAD", cwd=source)
    if (commit != (output / "openwrt-commit.txt").read_text().strip() or
            commit != capture("git", "rev-parse", "--verify", "--end-of-options", ref + "^{commit}", cwd=source)):
        raise ValueError("Cached source does not match the saved build ref.")
    stamp = build_stamp(source)
    if not stamp.is_file() or stamp.read_text() != build_identity(output, commit, configured):
        raise ValueError("Cache cannot prove which firmware variant was compiled. Rebuild the requested variant.")
    kernel = list((source / "build_dir").glob("**/linux-rockchip_armv8/linux-*/.config"))
    if len(kernel) != 1:
        raise ValueError("Expected exactly one compiled R5S kernel configuration.")
    require_flags(set(kernel[0].read_text().splitlines()), KERNEL_FLAGS)
    artifact_dir = source / "bin/targets/rockchip/armv8"
    images = []
    for filesystem in ("ext4", "squashfs"):
        matches = list(artifact_dir.glob(f"*friendlyarm_nanopi-r5s-{filesystem}-sysupgrade.img.gz"))
        if len(matches) != 1:
            raise ValueError(f"Expected exactly one R5S {filesystem} image.")
        images.extend(matches)
    fwtool = source / "staging_dir/host/bin/fwtool"
    if not os.access(fwtool, os.X_OK):
        raise ValueError("OpenWrt host fwtool was not found.")

    with tempfile.TemporaryDirectory(prefix=".export-", dir=output) as temp:
        stage = Path(temp)
        run(sys.executable, project / "scripts/validate-images.py", fwtool, stage, *images)
        for artifact in artifact_dir.iterdir():
            if artifact.is_file() and is_artifact(artifact) and not (stage / artifact.name).exists():
                shutil.copyfile(artifact, stage / artifact.name)
        shutil.copyfile(kernel[0], stage / "kernel.config")
        (stage / "build-ref.txt").write_text(ref + "\n")
        files = sorted({entry.name for entry in stage.iterdir()} |
                       {name for name in PROVENANCE if (output / name).is_file()})
        manifest = output / "BUILD-SHA256SUMS"
        manifest.unlink(missing_ok=True)
        for previous in output.iterdir():
            if previous.is_file() and is_artifact(previous) and previous.name not in files:
                previous.unlink()
        for entry in stage.iterdir():
            entry.replace(output / entry.name)
        with (stage / manifest.name).open("w") as stream:
            run("sha256sum", "--", *files, cwd=output, stdout=stream)
        run("sha256sum", "-c", stage / manifest.name, cwd=output)
        (stage / manifest.name).replace(manifest)
    print(f"Exported and verified R5S images in {output}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", action="store_true", help="Export existing image artifacts only")
    args = parser.parse_args()
    if sys.platform != "linux" or os.geteuid() == 0:
        parser.exit(1, "Run the firmware build on Linux as a regular user.\n")
    project = Path(os.environ.get("PROJECT_DIR", "/project"))
    source = Path(os.environ.get("SOURCE_DIR", "/work/build/openwrt"))
    output = Path(os.environ.get("OUTPUT_DIR", str(project / "output/clean")))
    ref = os.environ.get("OPENWRT_REF", DEFAULT_REF)
    configured = os.environ.get("INCLUDE_ROUTER_INPUTS") == "1"
    if configured:
        os.umask(0o077)
    inputs = Path(os.environ.get("INPUT_DIR", str(project / "inputs")))
    try:
        if args.export:
            export_images(project, source, output, ref, configured)
        else:
            compile_firmware(project, inputs, source, output, ref, os.environ.get("OPENWRT_REPO", DEFAULT_REPO),
                             os.environ.get("JOBS", str(os.cpu_count() or 1)), configured,
                             os.environ.get("EXPECTED_OPENWRT_COMMIT"), os.environ.get("VALIDATE_ONLY") == "1")
    except subprocess.CalledProcessError as error:
        parser.exit(error.returncode if error.returncode > 0 else 1, f"{Path(error.cmd[0]).name} failed.\n")
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
