#!/usr/bin/env python3
"""Apply only router changes relative to identity-matched defaults."""
import argparse
import base64
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tarfile

from config_diff import render_preview
from uci_merge import Conflict, MISSING, merge_accounts, merge_uci, merge_value


def identity(board):
    release = board.get("release", {})
    if board.get("board_name") != "friendlyarm,nanopi-r5s":
        raise ValueError("Defaults and backup must come from a NanoPi R5S.")
    if release.get("distribution") != "OpenWrt" or not str(release.get("version", "")).startswith(("24.10.", "25.12.")):
        raise ValueError("Automatic merge supports official OpenWrt 24.10/25.12 only.")
    if not release.get("revision") or release.get("target") != "rockchip/armv8":
        raise ValueError("Board JSON must include the exact release revision and rockchip/armv8 target.")
    return tuple(release.get(key) for key in ("distribution", "version", "revision", "target"))


def defaults(path):
    document = json.loads(Path(path).read_text())
    if document.get("schema") != 1 or document.get("source") not in ("rom", "image-offline"):
        raise ValueError("Unsupported defaults JSON; use the defaults collector.")
    identity(document["board"])
    roots = document.get("complete_roots", [])
    if roots and (document["source"] != "image-offline" or roots != ["etc", "root"]):
        raise ValueError("Only an image-offline snapshot can declare complete image defaults.")
    total = 0
    for name, entry in document["files"].items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] not in ("etc", "root") or str(path) != name:
            raise ValueError("Unsafe defaults JSON path.")
        if entry.get("kind") == "file":
            data = base64.b64decode(entry["data"], validate=True)
            mode = entry["mode"]
            if type(mode) is not int or not 0 <= mode <= 0o777 or len(data) > 16 * 1024 * 1024:
                raise ValueError("Invalid defaults file mode or size.")
            total += len(data)
            entry["bytes"] = data
        elif entry.get("kind") != "non-regular":
            raise ValueError("Unsupported defaults entry.")
    if total > 64 * 1024 * 1024:
        raise ValueError("Defaults exceed 64 MiB.")
    return document


def baseline(document, name):
    if any(str(parent) in document["files"] for parent in PurePosixPath(name).parents):
        raise Conflict("default-parent-is-not-a-directory: " + name)
    entry = document["files"].get(name)
    if entry is None:
        if PurePosixPath(name).parts[0] in document["complete_roots"]:
            return MISSING
        raise Conflict("missing-default: extract matching image defaults for " + name)
    if entry["kind"] != "file":
        raise Conflict("non-regular-default: " + name)
    return entry["bytes"], entry["mode"]


def excluded(name):
    return name in ("etc/openwrt_release", "etc/openwrt_version", "etc/os-release", "etc/board.json",
                    "etc/urandom.seed", "etc/machine-id", "root/.ash_history") or name.startswith(
                        ("etc/opkg/", "etc/apk/", "etc/backup/", "etc/dropbear/dropbear_")) or (
                            name.startswith("etc/ssh/ssh_host_") and name.endswith(("_key", "_key.pub")))


def read_backup(backup):
    files, seen, total = {}, set(), 0
    with tarfile.open(backup, "r:gz") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not path.parts:
                raise ValueError("Unsafe archive path.")
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError("Backup contains a link or special file; review it before merging.")
            name = str(path)
            if name in seen:
                raise ValueError("Duplicate archive path.")
            seen.add(name)
            if path.parts[0] not in ("etc", "root"):
                raise ValueError("Custom backup path requires review: " + name)
            total += member.size
            if member.size > 16 * 1024 * 1024 or total > 64 * 1024 * 1024:
                raise ValueError("Configuration backup exceeds size limits.")
            files[name] = (archive.extractfile(member).read(), member.mode & 0o777)
    if "etc/config/network" not in seen:
        raise ValueError("Backup is missing etc/config/network.")
    for name in files:
        if any(str(parent) in files for parent in PurePosixPath(name).parents):
            raise ValueError("Backup contains a file/directory path conflict.")
    return files


def prepare(backup, board_file, destination, old_defaults, new_defaults, new_image_metadata, report=None, preview=False, diff_file=None):
    board = json.loads(Path(board_file).read_text())
    old, new = defaults(old_defaults), defaults(new_defaults)
    if identity(old["board"]) != identity(board):
        raise ValueError("Original defaults do not match the collected firmware identity.")
    metadata = json.loads(Path(new_image_metadata).read_text())
    target = metadata.get("version", {})
    if "friendlyarm,nanopi-r5s" not in metadata.get("supported_devices", []) or identity(new["board"]) != tuple(
            target.get(key) for key in ("dist", "version", "revision", "target")):
        raise ValueError("New defaults do not match the clean image metadata.")
    destination = Path(destination)
    if not preview and (destination.exists() or destination.is_symlink()):
        raise ValueError("Overlay destination already exists; preserve or remove it first.")
    files = read_backup(backup)
    results, entries, conflicts = {}, [], []
    accounts = {"etc/passwd": 7, "etc/shadow": 9, "etc/group": 4, "etc/gshadow": 4}
    for name, live in files.items():
        entry = {"path": name}
        entries.append(entry)
        if excluded(name):
            entry["action"] = "keep-new-generated-or-firmware-file"
            continue
        try:
            before = baseline(old, name)
            if live == before:
                entry["action"] = "keep-new-default"
                continue
            target = baseline(new, name)
            if name.startswith("etc/config/"):
                if target is MISSING and before is not MISSING:
                    raise Conflict("changed-config-file-removed-in-new-release")
                data, changes = merge_uci(before[0] if before is not MISSING else b"", live[0],
                                          target[0] if target is not MISSING else b"", config_name=name)
                mode = merge_value(before[1] if before is not MISSING else MISSING, live[1],
                                   target[1] if target is not MISSING else MISSING)
                if mode is MISSING:
                    mode = live[1]
                merged = (data, mode)
                entry["changes"] = changes
            elif name in accounts and before is not MISSING and target is not MISSING:
                data, changes = merge_accounts(before[0], live[0], target[0], accounts[name])
                merged = (data, merge_value(before[1], live[1], target[1]))
                entry["changes"] = changes
            elif before is not MISSING and target is not MISSING:
                merged = (merge_value(before[0], live[0], target[0]), merge_value(before[1], live[1], target[1]))
            else:
                merged = merge_value(before, live, target)
            if merged is MISSING or merged == target:
                entry["action"] = "keep-new-default"
            else:
                results[name] = merged
                entry["action"] = "apply-user-delta"
        except (Conflict, UnicodeError, ValueError) as error:
            # Do not include parser exception text: it may quote private values.
            reason = str(error) if isinstance(error, Conflict) else "unsupported-file-syntax"
            entry.update(action="conflict", reason=reason)
            conflicts.append(name)
    document = {"schema": 1, "status": "conflicts" if conflicts else "ready", "files": entries,
                "note": "Missing backup files are not inferred as deletions; backup coverage is selective."}
    if report:
        report = Path(report)
        report.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        report.write_text(json.dumps(document, indent=2) + "\n")
        report.chmod(0o600)
    if preview:
        text = render_preview(files, old, new, results, entries, baseline)
        if diff_file:
            diff_file = Path(diff_file)
            diff_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            diff_file.write_text(text)
            diff_file.chmod(0o600)
        print(text, end="")
    if conflicts:
        raise ValueError("Migration conflicts; no overlay written. Review migration-report.json: " + ", ".join(conflicts))
    if preview:
        return document
    destination.mkdir(parents=True, mode=0o700)
    for name, (data, mode) in results.items():
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
    # OpenWrt copies even the overlay root mode into the rootfs. Keep / and /etc traversable
    # while private file modes and /root remain restricted.
    for directory, _, _ in os.walk(destination):
        path = Path(directory)
        relative = path.relative_to(destination)
        path.chmod(0o700 if relative.parts and relative.parts[0] == "root" else 0o755)
    print(f"Prepared {len(results)} files containing user changes; retained new defaults elsewhere.")
    return document


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("backup", "board_file", "destination"):
        parser.add_argument(name)
    for name in ("old-defaults", "new-defaults", "new-image-metadata", "report"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--preview", action="store_true", help="Show diffs without writing an overlay")
    parser.add_argument("--diff-file", help="Save private preview text (requires --preview)")
    args = parser.parse_args()
    if args.diff_file and not args.preview:
        parser.error("--diff-file requires --preview")
    os.umask(0o077)
    try:
        prepare(**vars(args))
    except (OSError, ValueError, KeyError, tarfile.TarError) as error:
        sys.exit(str(error))
