#!/usr/bin/env python3
"""Download/extract firmware defaults and generate R5S first-boot settings offline."""
import argparse
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen

from defaults_snapshot import snapshot

BOARD = "friendlyarm,nanopi-r5s"
TARGET = "rockchip/armv8"
HARDWARE_COMMAND = "cat /sys/class/block/mmcblk1/device/cid"
OFFLINE_SCRIPT = r'''
# Default hooks intentionally use failing probes; match boot's non-errexit shell.
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
/bin/board_detect || exit 1
/bin/config_generate || exit 1
cd /etc/uci-defaults
for file in *; do
  [ -f "$file" ] || continue
  # Random identities must be generated on the router, not in the offline sandbox.
  case "$file" in 12_network-generate-ula|14_network-generate-duid) continue ;; esac
  echo "Applying image default hook: $file"
  ( . "./$file" ) || { echo "Offline default hook failed: $file" >&2; exit 1; }
done
uci commit || exit 1
test -s /etc/config/network || exit 1
test -s /etc/config/system || exit 1
'''


def digest(path):
    checksum = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def fetch(url, path):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".download")
    try:
        with urlopen(url, timeout=60) as source, temporary.open("wb") as target:
            total = 0
            while chunk := source.read(1024 * 1024):
                total += len(chunk)
                if total > 512 * 1024 * 1024:
                    raise ValueError("Reference download exceeds 512 MiB.")
                target.write(chunk)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def release_identity(board):
    release = board.get("release", {})
    if board.get("board_name") != BOARD or release.get("distribution") != "OpenWrt" or release.get("target") != TARGET:
        raise ValueError("Expected official OpenWrt on a NanoPi R5S, rockchip/armv8.")
    if not re.fullmatch(r"(?:24\.10|25\.12)\.\d+", release.get("version", "")) or not release.get("revision"):
        raise ValueError("Reference download requires an exact supported release version and revision.")
    return tuple(release.get(key) for key in ("distribution", "version", "revision", "target"))


def download_original(board, cache):
    release_identity(board)
    version = board["release"]["version"]
    filename = f"openwrt-{version}-rockchip-armv8-friendlyarm_nanopi-r5s-squashfs-sysupgrade.img.gz"
    base = f"https://downloads.openwrt.org/releases/{version}/targets/{TARGET}/"
    folder = Path(cache) / version
    folder.mkdir(parents=True, exist_ok=True)
    fetch(base + "sha256sums", folder / "sha256sums")
    checksums = {}
    for line in (folder / "sha256sums").read_text().splitlines():
        fields = line.split(maxsplit=1)
        if len(fields) == 2 and re.fullmatch(r"[0-9a-f]{64}", fields[0]):
            checksums[fields[1].lstrip(" *")] = fields[0]
    if filename not in checksums:
        raise ValueError("Official release has no matching R5S SquashFS image.")
    image = folder / filename
    if not image.exists() or digest(image) != checksums[filename]:
        fetch(base + filename, image)
    if digest(image) != checksums[filename]:
        image.unlink()
        raise ValueError("Downloaded reference image failed its official SHA256 checksum.")
    return image, base + filename


def root_partition(image, output):
    # R5S images use an MBR. Locate SquashFS by partition magic, not a hardcoded offset.
    size = Path(image).stat().st_size
    matches = []
    with Path(image).open("rb") as stream:
        table = stream.read(512)
        if len(table) != 512 or table[510:512] != b"\x55\xaa":
            raise ValueError("Invalid R5S MBR disk image.")
        for index in range(4):
            kind = table[446 + index * 16 + 4]
            start, count = struct.unpack_from("<II", table, 446 + index * 16 + 8)
            if not count:
                continue
            if kind == 0xee or start < 1 or (start + count) * 512 > size:
                raise ValueError("Unsupported or out-of-bounds image partition.")
            stream.seek(start * 512)
            if stream.read(4) == b"hsqs":
                matches.append((start * 512, count * 512))
        if len(matches) != 1:
            raise ValueError("Expected exactly one SquashFS root partition.")
        offset, length = matches[0]
        stream.seek(offset)
        with Path(output).open("xb") as target:
            while length:
                chunk = stream.read(min(length, 1024 * 1024))
                if not chunk:
                    raise ValueError("Truncated root partition.")
                target.write(chunk)
                length -= len(chunk)


def generate(root, board, cid):
    root = Path(root)
    for name in ("tmp", "proc", "sys", "dev", "etc", "root"):
        path = root / name
        if path.is_symlink():
            raise ValueError("Unexpected top-level image symlink: " + name)
        path.mkdir(exist_ok=True)
    # Only directories need owner-write access; preserve original file modes.
    for directory, _, _ in os.walk(root, followlinks=False):
        Path(directory).chmod(0o700)
    for name, value in {
        "tmp/sysinfo/board_name": BOARD + "\n",
        "tmp/sysinfo/model": board.get("model", "FriendlyElec NanoPi R5S") + "\n",
        "sys/class/block/mmcblk1/device/cid": cid + "\n",
        "proc/mounts": "/dev/root / squashfs ro 0 0\n",
    }.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    (root / "proc/sys/net/ipv6").mkdir(parents=True)
    (root / "tmp/.uci").mkdir()
    (root / "tmp/run").mkdir()
    command = ["proot", "-0", "-r", str(root), "-w", "/", "-q", shutil.which("qemu-aarch64-static")]
    for device in ("null", "urandom", "random"):
        command += ["-b", f"/dev/{device}:/dev/{device}"]
    result = subprocess.run(command + ["/bin/sh", "-c", OFFLINE_SCRIPT], capture_output=True, text=True,
                            timeout=300, env={**os.environ, "PROOT_NO_SECCOMP": "1"})
    if result.returncode:
        raise ValueError("Offline defaults generation failed; no baseline saved:\n" + result.stdout + result.stderr)
    return result.stdout


def extract_defaults(image, fwtool, board, hardware, output, cache, origin):
    cid = hardware.get("mmc_cid", "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{32}", cid):
        raise ValueError("Missing R5S eMMC CID. Rerun the read-only working-router collector.")
    cid = cid.lower()
    for tool in ("unsquashfs", "proot", "qemu-aarch64-static"):
        if not shutil.which(tool):
            raise ValueError(f"Missing {tool}; run python3 scripts/openwrt.py tools on Linux.")
    image_hash = digest(image)
    engine = hashlib.sha256(Path(__file__).read_bytes() + Path(__file__).with_name("defaults_snapshot.py").read_bytes()).hexdigest()
    provenance = {"sha256": image_hash, "origin": origin, "mmc_cid_sha256": hashlib.sha256(cid.encode()).hexdigest(), "engine": engine}
    output = Path(output)
    if output.exists():
        existing = json.loads(output.read_text())
        if existing.get("source") == "image-offline" and existing.get("image") == provenance and release_identity(existing["board"]) == release_identity(board):
            print(f"Reusing image-derived defaults: {output}")
            return existing
    Path(cache).mkdir(parents=True, exist_ok=True)
    spec = importlib.util.spec_from_file_location("validate_images", Path(__file__).with_name("validate-images.py"))
    validator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(validator)
    with tempfile.TemporaryDirectory(dir=cache) as temporary:
        stage = Path(temporary)
        validator.validate_image(image, fwtool, stage)
        metadata = json.loads((stage / (Path(image).name + ".metadata.json")).read_text())
        version = metadata.get("version", {})
        if release_identity(board) != tuple(version.get(key) for key in ("dist", "version", "revision", "target")):
            raise ValueError("Reference image does not match the exact collected firmware identity; provide the original custom image if applicable.")
        partition = stage / "root.part"
        root_partition(stage / Path(image).name.removesuffix(".gz"), partition)
        root = stage / "root"
        subprocess.run(["unsquashfs", "-no-progress", "-no-xattrs", "-excludes", "-d", str(root), str(partition), "dev"],
                       check=True, stdout=subprocess.DEVNULL)
        log = generate(root, board, cid)
        archive_data = io.BytesIO()
        with tarfile.open(fileobj=archive_data, mode="w:gz", dereference=False) as archive:
            for name in ("etc", "root"):
                archive.add(root / name, arcname=name)
        result = snapshot(board, archive_data.getvalue(), "image-offline")
        result["image"] = provenance
        result["generation"] = {"method": "image board_detect/config_generate and uci-defaults via proot/QEMU",
                                "preserved_sentinels": ["network.globals.ula_prefix=auto", "network.globals.dhcp_default_duid=auto"], "log": log}
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_output = output.with_suffix(".tmp")
    temporary_output.write_text(json.dumps(result, indent=2) + "\n")
    temporary_output.chmod(0o600)
    temporary_output.replace(output)
    print(f"Saved image-derived defaults: {output}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("original", "new", "all"))
    parser.add_argument("--project", default="/project")
    parser.add_argument("--inputs", type=Path, help="Router input directory")
    parser.add_argument("--cache", default="/defaults-cache")
    parser.add_argument("--fwtool", default="/work/build/openwrt/staging_dir/host/bin/fwtool")
    parser.add_argument("--image", help="Exact original SquashFS image instead of official download")
    parser.add_argument("--sha256", help="Required SHA256 when using --image")
    args = parser.parse_args()
    if bool(args.image) != bool(args.sha256):
        parser.error("--image and --sha256 must be used together")
    os.umask(0o077)
    project = Path(args.project)
    inputs = args.inputs or project / "inputs"
    board = json.loads((inputs / "router-board.json").read_text())
    release_identity(board)
    hardware = json.loads((inputs / "router-hardware.json").read_text())
    if args.kind in ("original", "all"):
        if args.image:
            image, origin = Path(args.image), "provided-original-image"
            if digest(image) != args.sha256.lower():
                raise ValueError("Provided original image checksum mismatch.")
        else:
            image, origin = download_original(board, args.cache)
        extract_defaults(image, args.fwtool, board, hardware, inputs / "original-defaults.json", args.cache, origin)
    if args.kind in ("new", "all"):
        clean = project / "output/clean"
        subprocess.run(["sha256sum", "-c", "BUILD-SHA256SUMS"], cwd=clean, check=True, stdout=subprocess.DEVNULL)
        images = list(clean.glob("*squashfs-sysupgrade.img.gz"))
        if len(images) != 1:
            raise ValueError("Expected exactly one finalized clean SquashFS image.")
        metadata = json.loads((clean / (images[0].name + ".metadata.json")).read_text())["version"]
        new_board = {**board, "release": {"distribution": metadata["dist"], **{k: metadata[k] for k in ("version", "revision", "target")}}}
        extract_defaults(images[0], args.fwtool, new_board, hardware, inputs / "new-defaults.json", args.cache, "local-clean-image")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error
