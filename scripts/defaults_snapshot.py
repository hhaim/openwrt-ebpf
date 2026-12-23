"""Create identity-tagged defaults JSON from extracted image files."""
import argparse
import base64
import gzip
import io
import json
import os
from pathlib import Path, PurePosixPath
import tarfile


def snapshot(board, archive_data, source):
    with gzip.GzipFile(fileobj=io.BytesIO(archive_data)) as stream:
        unpacked = stream.read(64 * 1024 * 1024 + 1)
    if len(unpacked) > 64 * 1024 * 1024:
        raise ValueError("Defaults archive exceeds 64 MiB.")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(unpacked), mode="r:") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not path.parts or path.parts[0] not in ("etc", "root"):
                raise ValueError("Unsafe defaults archive path.")
            if member.isdir():
                continue
            name = str(path)
            if name in files:
                raise ValueError("Duplicate defaults path.")
            if member.isfile():
                if member.size > 16 * 1024 * 1024:
                    raise ValueError("Defaults file exceeds 16 MiB.")
                files[name] = {"kind": "file", "data": base64.b64encode(archive.extractfile(member).read()).decode(),
                               "mode": member.mode & 0o777}
            else:
                # Record links/special files as non-mergeable; never extract them.
                files[name] = {"kind": "non-regular"}
    return {"schema": 1, "board": board, "source": source,
            "complete_roots": ["etc", "root"] if source == "image-offline" else [], "files": files}


def save_snapshot(board, archive_data, source, output):
    result = snapshot(board, archive_data, source)
    output = Path(output)
    output.write_text(json.dumps(result, indent=2) + "\n")
    output.chmod(0o600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("board_json")
    parser.add_argument("output")
    parser.add_argument("--source", choices=("rom", "image-offline"), required=True)
    args = parser.parse_args()
    os.umask(0o077)
    save_snapshot(json.loads(Path(args.board_json).read_text()), Path(args.archive).read_bytes(), args.source, args.output)
