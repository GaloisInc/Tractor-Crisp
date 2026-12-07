"""Report the number and total size of MVIR node files by stored kind."""

import argparse
from collections import Counter
from collections.abc import Iterator
import os
from pathlib import Path, PurePosixPath
import re
import tarfile
from typing import BinaryIO

from cbor import cbor

from crisp.node_id import NodeId


SHARD_NAME = re.compile(r"[0-9a-f]{2}")
NODE_NAME = re.compile(rf"[0-9a-f]{{{2 * NodeId.LENGTH - 2}}}")


def read_kind(stream: BinaryIO, name: str) -> str:
    # As in Node._get, the first CBOR value is metadata stored as key/value pairs.
    try:
        metadata = dict(cbor.load(stream))
        kind = metadata["kind"]
        if not isinstance(kind, str):
            raise ValueError("kind must be a string")
    except Exception as exc:
        raise ValueError(f"{name}: invalid MVIR metadata ({exc})") from exc
    return kind


def directory_nodes(storage: Path) -> Iterator[tuple[str, int]]:
    nodes = storage / "nodes"
    if not nodes.exists():
        return  # MVIR creates the nodes directory on the first write.
    for shard in nodes.iterdir():
        if not SHARD_NAME.fullmatch(shard.name) or not shard.is_dir(follow_symlinks=False):
            continue
        for path in shard.iterdir():
            if NODE_NAME.fullmatch(path.name) and path.is_file(follow_symlinks=False):
                with path.open("rb") as stream:
                    yield read_kind(stream, str(path)), os.fstat(stream.fileno()).st_size


def archive_nodes(path: Path) -> Iterator[tuple[str, int]]:
    found_storage = False
    with tarfile.open(path, "r|gz", stream=True) as archive:
        for member in archive:
            parts = PurePosixPath(member.name).parts
            if "crisp-storage" in (parts if member.isdir() else parts[:-1]):
                found_storage = True
            if not member.isfile() or parts[-4:-2] != ("crisp-storage", "nodes"):
                continue
            shard, name = parts[-2:]
            if SHARD_NAME.fullmatch(shard) and NODE_NAME.fullmatch(name):
                with archive.extractfile(member) as stream:
                    yield read_kind(stream, member.name), member.size
    if not found_storage:
        raise ValueError(f"{path}: archive does not contain a crisp-storage directory")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("storage", type=Path, help="MVIR directory or .tar.gz containing crisp-storage")
    args = parser.parse_args()
    storage = args.storage

    counts: Counter[str] = Counter()
    sizes: Counter[str] = Counter()
    try:
        nodes = directory_nodes(storage) if storage.is_dir() else archive_nodes(storage)
        for kind, size in nodes:
            counts[kind] += 1
            sizes[kind] += size
    except (OSError, ValueError, tarfile.TarError) as exc:
        parser.exit(1, f"{exc}\n")

    print("kind\tfiles\tbytes")
    for kind in sorted(counts):
        print(f"{kind}\t{counts[kind]}\t{sizes[kind]}")


if __name__ == "__main__":
    main()
