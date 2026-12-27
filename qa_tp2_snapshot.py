"""Read-only, offline check of a materialized Office TP2 snapshot before loading."""

import argparse
from collections import Counter
from hashlib import sha256
import json
from math import prod
from pathlib import Path

from qa_model_candidates import TP2_SOURCES, parse, require


# Bytes per stored element, not the number of decoded values in packed weights.
ELEMENT_BYTES = {
    "U8": 1,
    "I8": 1,
    "F8_E4M3": 1,
    "F8_E5M2": 1,
    "U16": 2,
    "I16": 2,
    "BF16": 2,
    "F16": 2,
    "F32": 4,
    "I32": 4,
    "U32": 4,
    "F64": 8,
    "I64": 8,
}


def check_header(handle, size, shard, remaining, by_dtype):
    handle.seek(0)
    header_size = int.from_bytes(handle.read(8), "little")
    require(0 < header_size <= min(100_000_000, size - 8), "header size")
    header = parse(handle.read(header_size))
    header.pop("__metadata__", None)
    payload_size = size - 8 - header_size
    intervals = []
    for name, data in header.items():
        require(remaining.pop(name, None) == shard, "unexpected tensor or shard")
        dtype = data["dtype"]
        start, stop = data["data_offsets"]
        shape = data["shape"]
        require(
            dtype in ELEMENT_BYTES
            and isinstance(shape, list)
            and all(type(n) is int and 0 <= n <= 2**63 - 1 for n in shape)
            and type(start) is int
            and type(stop) is int
            and 0 <= start <= stop <= payload_size
            and stop - start == prod(shape) * ELEMENT_BYTES[dtype],
            "tensor shape or offsets",
        )
        intervals.append((start, stop))
        by_dtype[dtype] += stop - start
    pos = 0
    for start, stop in sorted(intervals):
        require(start == pos, "noncontiguous tensor data")
        pos = stop
    require(pos == payload_size, "trailing shard bytes")
    return payload_size


def verify_files(root, spec):
    """Match pinned files, every indexed tensor, and full SHA-256 per shard."""
    require(root.is_dir() and not root.is_symlink(), "snapshot directory")
    found = set()
    for path in root.rglob("*"):
        require(not path.is_symlink(), "unexpected link")
        if not path.is_dir():
            require(path.is_file(), "special file")
            found.add(path.relative_to(root).as_posix())
    require(found == set(spec["files"]), "snapshot inventory")
    by_dtype = Counter()
    total = payload = 0
    # The pinned Muse main index counts its five complete shard files. All
    # other pinned indices (including the drafter) count tensor bytes only.
    # Never choose a convention from the unverified index or tolerate padding.
    included = spec.get("index_header_bytes", 0)
    require(type(included) is int and included >= 0, "invalid index header bytes")
    declared = spec["payload_bytes"] + included
    if included:
        shards = sum(
            f["bytes"]
            for name, f in spec["files"].items()
            if name.endswith(".safetensors")
        )
        require(declared == shards, "wrong total shard size")
    hashes = {}
    # Authenticate the index and metadata before using them.
    order = sorted(found, key=lambda n: (n.endswith(".safetensors"), n))
    for name in order:
        meta = spec["files"][name]
        path = root / name
        stat = path.stat()
        require(stat.st_size == meta["bytes"], f"size mismatch {name}")
        with path.open("rb") as handle:
            check = sha256()
            for block in iter(lambda: handle.read(4 << 20), b""):
                check.update(block)
            digest = check.hexdigest()
            require(digest == meta["sha256"], f"digest mismatch {name}")
            hashes[name] = digest
            total += stat.st_size
            if name == "config.json":
                handle.seek(0)
                require(
                    parse(handle.read())["architectures"] == [spec["architecture"]],
                    "architecture",
                )
            elif name == "model.safetensors.index.json":
                handle.seek(0)
                index = parse(handle.read())
                remaining = index["weight_map"]
                require(
                    len(remaining) == spec["indexed_tensors"]
                    and type(index["metadata"]["total_size"]) is int
                    and index["metadata"]["total_size"] == declared
                    and set(remaining.values())
                    == {n for n in found if n.endswith(".safetensors")},
                    "index metadata",
                )
            elif name.endswith(".safetensors"):
                payload += check_header(handle, stat.st_size, name, remaining, by_dtype)
        now = path.stat()
        require(
            (stat.st_ino, stat.st_dev, stat.st_ctime_ns)
            == (now.st_ino, now.st_dev, now.st_ctime_ns),
            "snapshot changed while reading",
        )
    require(
        not remaining and payload == spec["payload_bytes"], "incomplete tensor coverage"
    )
    return dict(
        revision=spec["revision"],
        architecture=spec["architecture"],
        indexed_tensors=spec["indexed_tensors"],
        payload_bytes=payload,
        bytes_by_storage_dtype=dict(by_dtype),
        snapshot_bytes=total,
        sha256=hashes,
    )


def verify_snapshot(root, checkpoint):
    sources = parse(TP2_SOURCES.read_bytes())
    require(checkpoint in sources, "unregistered TP2 checkpoint")
    return dict(checkpoint=checkpoint, **verify_files(root, sources[checkpoint]))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--checkpoint", required=True)
    args = parser.parse_args()
    print(json.dumps(verify_snapshot(args.snapshot, args.checkpoint), sort_keys=True))
