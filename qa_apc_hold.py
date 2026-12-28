"""Bounded TP2 handoff references. Never assign KV addresses or copy tensor data.

Only the engine core owns Holds. A rank completion is an observation, not a
grant. Native get_computed_blocks and allocate_slots remain authoritative.
"""

from __future__ import annotations

import json
import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

STRIDE = 64
PAGE_BYTES = 32768 * 13
GROUPS = 4
MAX_BLOCKS = 256
MAX_AGE_NS = 30_000_000_000


def signature(value):
    return sha256(
        json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


def folder():
    return Path(os.environ["HESTIA_QA_SOCKET"]).parent


def shard_file(tag, rank):
    return folder() / f"finished-{tag}-{rank}"


def seal(request_id, tokens, group_ids):
    return [
        signature(segment)
        for segment in (
            os.environ["HESTIA_QA_INSTANCE"],
            request_id,
            list(tokens),
            group_ids,
        )
    ]


def checked_layout(config):
    groups = config.kv_cache_groups
    return (
        len(groups) == GROUPS
        and config.kv_cache_layout == "LBNHC"
        and config.cache_hit_alignment_tokens == STRIDE
        and config.hash_block_size == STRIDE
        and not config.prefix_cache_retention_interval
        and all(
            g.block_size == STRIDE
            and len(g.kv_cache_specs) == 13
            and all(s.page_size_bytes == 32768 for s in g.kv_cache_specs.values())
            for g in groups
        )
    )


class ShardError(RuntimeError):
    """No new work is safe after the workers or physical block metadata disagree."""


def attest(records, binding, pages):
    ordered = sorted(records, key=lambda item: item["rank"])
    if (
        [r["rank"] for r in ordered] != [0, 1]
        or {r["device"] for r in ordered} != {0, 1}
        or len({r["pid"] for r in ordered}) != 2
        or len({r["tensors"] for r in ordered}) != 1
        or any(
            r["binding"] != binding
            or r["pages"] != pages
            or r["complete"] is not True
            or r["bytes"] != pages * PAGE_BYTES
            for r in ordered
        )
    ):
        failures = [
            dict(
                rank=r["rank"],
                device=r["device"],
                count=r["pages"],
                bytes=r["bytes"],
                segments=[i == j for i, j in zip(binding, r["binding"])],
                shape=r["tensors"] == ordered[0]["tensors"],
            )
            for r in ordered
        ]
        raise ShardError(f"inconsistent TP completion {pages} {failures}")
    return signature(ordered)


@dataclass(frozen=True)
class Snapshot:
    stem: tuple
    blocks: tuple
    proof: str
    expires: int


class Holds:
    """Scheduler-thread-only ownership. One reference per physical block."""

    def __init__(self, pool, pages, emit, clock=time.monotonic_ns):
        self.pool, self.pages, self.emit, self.clock = pool, pages, emit, clock
        self.limit = min(MAX_BLOCKS, (pages - 1) // 4)
        self.held = OrderedDict()
        self.owners = {}
        self.peak = 0

    def drop(self, scope, reason):
        snap = self.held.pop(scope, None)
        if snap is None:
            return
        retired = []
        for block in reversed(snap.blocks):
            owners = self.owners[block.block_id]
            owners.remove(scope)
            if not owners:
                del self.owners[block.block_id]
                retired.append(block)
        if any(b.ref_cnt < 1 for b in retired):
            raise ShardError("lost protected block")
        self.pool.free_blocks(retired)
        self.emit("release", reason=reason, freed=len(retired), held=len(self.owners))

    def flush(self, reason):
        for key in list(self.held):
            self.drop(key, reason)

    def expire(self):
        now = self.clock()
        for k, snap in list(self.held.items()):
            if snap.expires <= now:
                self.drop(k, "expiry")

    def reclaim(self, revoked):
        for scope in tuple(self.held):
            if revoked(scope):
                self.drop(scope, "revoked")

    def reserve(self, floor):
        self.expire()
        while self.held and self.pool.get_num_free_blocks() < floor:
            self.drop(next(iter(self.held)), "pressure")

    def capture(self, scope, stem, blocks, proof, tag):
        if not blocks or len(blocks) > self.limit or len(self.held) >= MAX_BLOCKS:
            return False
        if len(blocks) != len({b.block_id for b in blocks}) or any(
            b.is_null or b.ref_cnt < 1 or b.block_hash is None for b in blocks
        ):
            raise ShardError("unowned input block")
        self.drop(scope, "replaced")
        taken = [b for b in blocks if b.block_id not in self.owners]
        while len(taken) + len(self.owners) > self.limit:
            self.drop(next(iter(self.held)), "limit")
            taken = [b for b in blocks if b.block_id not in self.owners]
        self.pool.touch(taken)
        for b in blocks:
            self.owners.setdefault(b.block_id, set()).add(scope)
        self.held[scope] = Snapshot(
            tuple(stem), tuple(blocks), proof, self.clock() + MAX_AGE_NS
        )
        self.peak = max(self.peak, len(self.owners))
        self.emit(
            "hold",
            trace=tag,
            blocks=len(blocks),
            added=len(taken),
            held=len(self.owners),
            peak=self.peak,
            proof=proof,
            shards=2,
            rank_bytes=len(self.owners) * PAGE_BYTES,
        )
        return True

    def handoff(self, scope, tokens, live_groups, hit, tag):
        """Only called after native allocation succeeded. Never add hits here."""
        snap = self.held.get(scope)
        if not snap:
            return
        n = 0
        for a, b in zip(snap.stem, tokens):
            if a != b:
                break
            n += 1
        common = min(n, max(0, len(tokens) - 1)) // STRIDE
        owned = {id(b) for b in snap.blocks}
        width = len(snap.stem) // STRIDE
        matches = []
        if len(live_groups) == GROUPS and width * GROUPS == len(snap.blocks):
            for group, blocks in enumerate(live_groups):
                contiguous = 0
                for i, block in enumerate(blocks[: min(common, hit // STRIDE, width)]):
                    if block is not snap.blocks[group * width + i]:
                        break
                    contiguous += 1
                matches.append(contiguous)
        if any(b.ref_cnt < 2 for g in live_groups for b in g if id(b) in owned):
            raise ShardError("handoff before native ownership")
        self.emit(
            "handoff",
            trace=tag,
            common=common * STRIDE,
            hit=hit,
            groups=matches,
            bound=min(matches, default=0) * STRIDE,
        )
        self.drop(scope, "native_owner")
