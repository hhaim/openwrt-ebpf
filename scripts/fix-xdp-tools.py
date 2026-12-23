#!/usr/bin/env python3
"""Repair xdp-tools 1.6.3 shell detection while retaining other build outputs."""
import difflib
from pathlib import Path
import re
import sys

BROKEN = 'command -v $BPFTOOL &>/dev/null'
PORTABLE = 'command -v "$BPFTOOL" >/dev/null 2>&1'


def repair(package_dir, report):
    package_dir = Path(package_dir)
    configure = package_dir / "configure"
    original = configure.read_text()
    if original.count(BROKEN) == 2:
        patched = original.replace(BROKEN, PORTABLE)
    elif BROKEN not in original and original.count(PORTABLE) == 2:
        patched = original
        original = patched.replace(PORTABLE, BROKEN)
    else:
        raise ValueError("Unexpected xdp-tools configure script; refusing to modify it.")

    changed = patched != configure.read_text()
    config = package_dir / "config.mk"
    missing_bpftool = config.exists() and re.search(
        r"^BPFTOOL\s*:?=\s*$", config.read_text(), re.MULTILINE)
    if changed:
        configure.write_text(patched)
    if changed or missing_bpftool:
        # OpenWrt will rerun configuration/compilation for this package only.
        for pattern in (".configured*", ".built*"):
            for stamp in package_dir.glob(pattern):
                if stamp.is_file():
                    stamp.unlink()
        print("Repaired xdp-tools; its configuration and compilation will rerun.")
    else:
        print("xdp-tools portability fix already applied; retaining its build stamps.")

    Path(report).write_text("".join(difflib.unified_diff(
        original.splitlines(True), patched.splitlines(True),
        fromfile="a/configure", tofile="b/configure")))


def main():
    source = Path(sys.argv[1])
    packages = list((source / "build_dir").glob("target-*/xdp-tools-1.6.3/configure"))
    if len(packages) != 1:
        sys.exit("Expected one prepared xdp-tools 1.6.3 directory; refusing an ambiguous repair.")
    try:
        repair(packages[0].parent, sys.argv[2])
    except ValueError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
