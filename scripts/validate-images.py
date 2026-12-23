#!/usr/bin/env python3
"""Validate OpenWrt metadata and decompress an R5S image without changing it."""
import gzip
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def validate_image(image, fwtool, output):
    image, output = Path(image), Path(output)
    raw = output / image.name.removesuffix(".gz")
    if raw == image:
        raise ValueError("Expected a gzip image.")
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        copied = Path(temporary) / "image.img.gz"
        metadata = Path(temporary) / "metadata.json"
        shutil.copyfile(image, copied)
        # fwtool verifies trailer CRCs and removes metadata/signature chunks.
        # Truncation is applied only to the temporary copy.
        subprocess.run([str(fwtool), "-i", str(metadata), "-t", str(copied)], check=True)
        info = json.loads(metadata.read_text())
        if "friendlyarm,nanopi-r5s" not in info.get("supported_devices", []):
            raise ValueError("Image metadata does not identify the NanoPi R5S.")
        if info.get("version", {}).get("target") != "rockchip/armv8":
            raise ValueError("Image metadata has the wrong OpenWrt target.")
        created = False
        try:
            with gzip.open(copied, "rb") as compressed, raw.open("xb") as decompressed:
                created = True
                shutil.copyfileobj(compressed, decompressed, length=1024 * 1024)
        except (OSError, EOFError):
            if created:
                raw.unlink(missing_ok=True)
            raise
        shutil.copyfile(metadata, output / (image.name + ".metadata.json"))
    print(f"Validated metadata and gzip payload: {image.name}; SD image: {raw.name}")


def main():
    fwtool, output, *images = sys.argv[1:]
    if not images:
        sys.exit("No images supplied for validation.")
    for image in images:
        try:
            validate_image(image, fwtool, output)
        except (OSError, EOFError, ValueError, subprocess.CalledProcessError) as error:
            sys.exit(f"Image validation failed for {image}: {error}")


if __name__ == "__main__":
    main()
