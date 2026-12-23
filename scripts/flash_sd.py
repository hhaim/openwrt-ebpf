"""Write a verified R5S image to an explicitly selected Linux SD card."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import subprocess


def disk_info(device):
    fields = "PATH,SIZE,TYPE,RM,TRAN,MAJ:MIN,MOUNTPOINTS"
    output = subprocess.check_output(["lsblk", "--json", "--bytes", "--tree", "--output", fields, "--", device], text=True)
    disks = json.loads(output)["blockdevices"]
    if len(disks) != 1 or disks[0]["type"] != "disk" or disks[0]["path"] != str(device):
        raise ValueError("Select a whole Linux block disk.")
    return disks[0]


def mounts(disk):
    yield from (mount for mount in disk.get("mountpoints", []) if mount)
    for child in disk.get("children", []):
        yield from mounts(child)


def run(*arguments):
    subprocess.run(arguments, check=True)


@contextmanager
def pause_automount():
    unit = "udisks2.service"
    enabled = subprocess.run(["systemctl", "is-enabled", unit], capture_output=True, text=True)
    state = enabled.stdout.strip()
    if state == "not-found" or (not state and "No such file" in enabled.stderr):
        yield  # Headless Linux without this automounter.
        return
    if not state:
        raise ValueError("Could not check the Linux automounter state.")
    active = subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0
    added_mask = state not in {"masked", "masked-runtime"}
    try:
        if added_mask:
            run("sudo", "systemctl", "mask", "--runtime", "--now", unit)
        elif active:
            run("sudo", "systemctl", "stop", unit)
        yield
    finally:
        if added_mask:
            run("sudo", "systemctl", "unmask", "--runtime", unit)
            if active:
                run("sudo", "systemctl", "start", unit)


def flash(image, device):
    image = Path(image).resolve(strict=True)
    device = Path(device).resolve(strict=True)
    if image.suffix != ".img" or not image.is_file() or image.stat().st_size == 0:
        raise ValueError("Select a nonempty exported .img file.")
    with image.open("rb") as stream:
        mbr = stream.read(512)
    if len(mbr) != 512 or mbr[510:] != b"\x55\xaa":
        raise ValueError("Image lacks an MBR signature.")
    if not device.is_relative_to("/dev") or not stat.S_ISBLK(device.stat().st_mode):
        raise ValueError("Select a block device under /dev.")
    size = image.stat().st_size
    disk = disk_info(device)
    if not disk.get("rm") and disk.get("tran") != "usb":
        raise ValueError("Select a removable disk or a USB SD card reader.")
    if disk["size"] < size:
        raise ValueError("SD card is smaller than the image.")
    run("lsblk", "-o", "PATH,SIZE,MODEL,RM,TRAN,TYPE,MOUNTPOINTS", "--", device)
    if input(f"To erase this SD card, type {device}: ") != str(device):
        raise ValueError("Cancelled.")

    with pause_automount():
        current = disk_info(device)
        if any(current[key] != disk[key] for key in ("maj:min", "size", "rm", "tran")):
            raise ValueError("Disk changed after confirmation.")
        mounted = list(mounts(current))
        if any(not mount.startswith(("/media/", "/run/media/")) for mount in mounted):
            raise ValueError("Refusing to erase a disk with system, swap, or unexpected mounts.")
        for mount in sorted(set(mounted), key=len, reverse=True):
            run("sudo", "umount", "--", mount)
        current = disk_info(device)
        if current["maj:min"] != disk["maj:min"] or current["size"] != disk["size"] or list(mounts(current)):
            raise ValueError("Disk changed or still has mounted partitions.")
        run("sudo", "wipefs", "--all", "--", device)
        run("sudo", "dd", f"if={image}", f"of={device}", "bs=4M", "conv=fsync", "status=progress")
        run("sudo", "blockdev", "--flushbufs", "--", device)
        run("sudo", "cmp", "-n", str(size), "--", image, device)
        print("Verified byte for byte.")
        input("Remove the SD card, then press Enter to restore automount. ")
