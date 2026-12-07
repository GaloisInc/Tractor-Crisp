"""Report the number and total size of MVIR node files by stored kind."""

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterator
import csv
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile
from typing import BinaryIO, NamedTuple

from cbor import cbor

from crisp.mvir import FileNode, IndexEntry, TreeNode
from crisp.node_id import NodeId


SHARD_NAME = re.compile(r"[0-9a-f]{2}")
NODE_NAME = re.compile(rf"[0-9a-f]{{{2 * NodeId.LENGTH - 2}}}")

type StorageNode = tuple[tuple[str, ...], NodeId]
type Group = tuple[str, str, str, str]


class StorageEntry(NamedTuple):
    node: StorageNode
    name: str
    stream: BinaryIO
    size: int


def read_metadata(entry: StorageEntry) -> dict:
    # As in Node._get, the first CBOR value is metadata stored as key/value pairs.
    try:
        metadata = dict(cbor.load(entry.stream))
        if not isinstance(metadata["kind"], str):
            raise ValueError("kind must be a string")
    except Exception as exc:
        raise ValueError(f"{entry.name}: invalid MVIR metadata ({exc})") from exc
    return metadata


def directory_entries(storage: Path, section: str) -> Iterator[StorageEntry]:
    base = storage / section
    if not base.exists():
        return  # MVIR creates the nodes and index directories on demand.
    for shard in base.iterdir():
        if not SHARD_NAME.fullmatch(shard.name) or not shard.is_dir(follow_symlinks=False):
            continue
        for path in shard.iterdir():
            if NODE_NAME.fullmatch(path.name) and path.is_file(follow_symlinks=False):
                node_id = NodeId.from_str(shard.name + path.name)
                with path.open("rb") as stream:
                    yield StorageEntry(((), node_id), str(path), stream, os.fstat(stream.fileno()).st_size)


def archive_entries(path: Path, section: str) -> Iterator[StorageEntry]:
    found_storage = False
    with tarfile.open(path, "r|gz", stream=True) as archive:
        for member in archive:
            parts = PurePosixPath(member.name).parts
            if "crisp-storage" in (parts if member.isdir() else parts[:-1]):
                found_storage = True
            if not member.isfile() or parts[-4:-2] != ("crisp-storage", section):
                continue
            shard, name = parts[-2:]
            if SHARD_NAME.fullmatch(shard) and NODE_NAME.fullmatch(name):
                node_id = NodeId.from_str(shard + name)
                with archive.extractfile(member) as stream:
                    yield StorageEntry((parts[:-3], node_id), member.name, stream, member.size)
    if not found_storage:
        raise ValueError(f"{path}: archive does not contain a crisp-storage directory")


def summarize(storage: Path) -> tuple[Counter[Group], Counter[Group]]:
    entries = directory_entries if storage.is_dir() else archive_entries
    references: dict[StorageNode, IndexEntry] = {}
    tree_file_groups: dict[StorageNode, dict[bytes, str | None]] = defaultdict(dict)

    # Read the index first so archive member order does not affect the lookups.
    for entry in entries(storage, "index"):
        if entry.size == 0 or entry.node in references:
            continue
        try:
            reference = IndexEntry.from_cbor(cbor.load(entry.stream))
        except Exception as exc:
            raise ValueError(f"{entry.name}: invalid MVIR index entry ({exc})") from exc
        references[entry.node] = reference
        if reference.kind == TreeNode.KIND:
            scope, node_id = entry.node
            tree_file_groups[scope, reference.node_id][node_id.raw] = None

    counts: Counter[Group] = Counter()
    sizes: Counter[Group] = Counter()
    tree_files: list[tuple[StorageNode, IndexEntry, int]] = []
    missing_trees = set(tree_file_groups)
    for entry in entries(storage, "nodes"):
        metadata = read_metadata(entry)
        kind = metadata["kind"]
        if kind == TreeNode.KIND and entry.node in tree_file_groups:
            missing_trees.discard(entry.node)
            file_groups = tree_file_groups[entry.node]
            for path, raw_id in metadata["files"]:
                if raw_id in file_groups and file_groups[raw_id] is None:
                    file_path = PurePosixPath(path)
                    file_groups[raw_id] = file_path.suffix or file_path.name

        reference = references.get(entry.node) if kind == FileNode.KIND else None
        if reference is None:
            group = (kind, "", "", "")
        elif reference.kind == TreeNode.KIND:
            tree_files.append((entry.node, reference, entry.size))
            continue
        else:
            group = (kind, reference.kind, reference.key, "")
        counts[group] += 1
        sizes[group] += entry.size

    for (scope, node_id), reference, size in tree_files:
        tree = (scope, reference.node_id)
        if tree in missing_trees:
            storage_root = "/".join(scope) if scope else storage
            raise FileNotFoundError(
                f"{storage_root}: file node {node_id} refers to missing tree node {reference.node_id}"
            )
        extension_or_name = tree_file_groups[tree][node_id.raw] or ""
        group = (FileNode.KIND, reference.kind, reference.key, extension_or_name)
        counts[group] += 1
        sizes[group] += size
    return counts, sizes


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="File groups use the first saved MVIR index entry and the first matching tree path.",
    )
    parser.add_argument("storage", type=Path, help="MVIR directory or .tar.gz containing crisp-storage")
    args = parser.parse_args()
    try:
        counts, sizes = summarize(args.storage)
    except (OSError, ValueError, tarfile.TarError) as exc:
        parser.exit(1, f"{exc}\n")

    output = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    output.writerow(("kind", "files", "bytes", "referrer_kind", "metadata_key", "extension_or_name"))
    for group in sorted(counts):
        kind, referrer_kind, metadata_key, extension_or_name = group
        output.writerow((kind, counts[group], sizes[group], referrer_kind, metadata_key, extension_or_name))


if __name__ == "__main__":
    main()
