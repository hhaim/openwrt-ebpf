"""Collect a read-only OpenWrt backup over SSH and write validated inputs."""

from datetime import datetime, timezone
import gzip
import io
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import tempfile

from image_defaults import HARDWARE_COMMAND
from settings import ssh_target

PACKAGE_COMMAND = """if command -v apk >/dev/null 2>&1; then
    apk info
elif command -v opkg >/dev/null 2>&1; then
    packages="$(opkg list-installed)" || exit $?
    printf '%s\\n' "$packages" | awk '{print $1}'
else
    echo 'Neither apk nor opkg was found' >&2
    exit 1
fi"""


def write_inputs(output, board, cid, packages, backup, diagnostics=b""):
    if not isinstance(board, dict) or board.get("board_name") != "friendlyarm,nanopi-r5s":
        raise ValueError("The collected board identity is not a NanoPi R5S.")
    if not re.fullmatch(r"[a-fA-F0-9]{32}", cid):
        raise ValueError("Missing or invalid R5S eMMC CID.")
    packages = sorted(set(packages.split()))
    if not packages:
        raise ValueError("Router returned an empty installed-package list. Existing inputs were preserved.")
    if any(not re.fullmatch(r"[A-Za-z0-9_.+-]+", name) for name in packages):
        raise ValueError("Router package inventory contains an invalid package name.")
    try:
        # Read through EOF so a corrupt gzip footer also fails validation.
        with gzip.GzipFile(fileobj=io.BytesIO(backup)) as compressed:
            unpacked = compressed.read(64 * 1024 * 1024 + 1)
        if len(unpacked) > 64 * 1024 * 1024:
            raise ValueError("Unpacked router backup exceeds 64 MiB.")
        with tarfile.open(fileobj=io.BytesIO(unpacked), mode="r:") as archive:
            if not any(member.isfile() and PurePosixPath(member.name) == PurePosixPath("etc/config/network")
                       for member in archive):
                raise ValueError("Backup is missing the network configuration.")
    except (tarfile.TarError, EOFError, OSError) as error:
        raise ValueError("Router backup is incomplete or invalid.") from error

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    output.chmod(0o700)
    with tempfile.TemporaryDirectory(dir=output, prefix=".collect-") as directory:
        stage = Path(directory)
        for name, data in {
            "router-board.json": (json.dumps(board, indent=2) + "\n").encode(),
            "router-hardware.json": (json.dumps({"schema": 1, "mmc_cid": cid}, indent=2) + "\n").encode(),
            "router-info.txt": diagnostics,
            "packages.txt": ("\n".join(packages) + "\n").encode(),
            "backup.tar.gz": backup,
        }.items():
            file = stage / name
            file.write_bytes(data)
            file.chmod(0o600)
        for file in stage.iterdir():
            file.replace(output / file.name)
    print(f"Saved private router inputs in {output}.")


def collect_ssh(host, output):
    command = ["ssh", "-o", "StrictHostKeyChecking=yes", "--", ssh_target(host)]

    def read(remote_command):
        return subprocess.check_output([*command, remote_command])

    print(f"Saving router inputs to {output}")
    board = json.loads(read("ubus call system board"))
    cid = read(HARDWARE_COMMAND).decode().strip()
    try:
        diagnostics = read("ubus call system board; echo; cat /etc/openwrt_release; echo; df -h; echo; ip link show")
    except subprocess.CalledProcessError:
        print("Warning: optional system diagnostics failed.", file=sys.stderr)
        diagnostics = f"Collected via SSH at {datetime.now(timezone.utc).isoformat()}\n".encode()
    packages = read(PACKAGE_COMMAND).decode()
    if not packages.strip():
        raise ValueError("Router returned an empty installed-package list. Existing inputs were preserved.")
    write_inputs(output, board, cid, packages, read("sysupgrade -b -"), diagnostics)
