#!/usr/bin/env python3
"""Map installed library ABI names to the new OpenWrt build package names."""
import argparse
import json
from pathlib import Path
import re
import sys


def resolve(names, metadata):
    packages, abi_packages = set(), set()
    for block in metadata.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        name = fields.get("Package")
        if name:
            packages.add(name)
            if fields.get("ABI-Version"):
                abi_packages.add(name)
    if not packages:
        raise ValueError("New OpenWrt package metadata is empty; install feeds first.")
    requested, mappings = set(), []
    for line in names.splitlines():
        name = line.split("#", 1)[0].strip()
        if not name:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+", name):
            raise ValueError("Invalid package name in collected inventory.")
        chosen = name
        if name not in packages:
            candidates = [package for package in abi_packages if name.startswith(package)
                          and re.fullmatch(r"[0-9]+", name[len(package):])]
            if len(candidates) > 1:
                raise ValueError("Ambiguous installed ABI package: " + name)
            if candidates:
                chosen = candidates[0]
                mappings.append({"installed": name, "requested": chosen})
        # Unknown names remain requested so the build's unavailable-package guard fails.
        requested.add(chosen)
    if not requested:
        raise ValueError("Collected package inventory is empty.")
    return sorted(requested), mappings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory")
    parser.add_argument("metadata")
    parser.add_argument("--output", required=True)
    parser.add_argument("--report", required=True)
    args = parser.parse_args()
    try:
        requested, mappings = resolve(Path(args.inventory).read_text(), Path(args.metadata).read_text())
        Path(args.output).write_text("\n".join(requested) + "\n")
        Path(args.report).write_text(json.dumps({"schema": 1, "mappings": mappings}, indent=2) + "\n")
    except (OSError, ValueError) as error:
        sys.exit(str(error))
    print(f"Resolved {len(mappings)} installed library ABI names; original inventory retained.")


if __name__ == "__main__":
    main()
