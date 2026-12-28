"""Locked, lab-only scheduler. Native vLLM owns allocation, hits and eviction."""

import json
import os
import re
import time
from hashlib import sha256

from vllm.v1.core.kv_cache_utils import BlockHash, make_block_hash_with_group_id
from vllm.v1.request import RequestStatus
from qa_apc_hold import (
    STRIDE,
    Holds,
    ShardError,
    checked_layout,
    shard_file,
    seal,
    attest,
    folder,
    signature,
)
from vllm.v1.core.sched.async_scheduler import AsyncScheduler


def _trace(req):
    match = re.search(r"chatcmpl-([nhps][a-f0-9]{24})", req.request_id)
    if not match:
        raise ValueError("unbound request")
    return match.group(1)


def private_outputs(req):
    # Keep the native hashes for *every* complete input block. New decode
    # blocks are disposable. Do not serve output KV to a later prompt.
    native = req._block_hasher
    unique = os.urandom(32)

    def continuation(request):
        return [
            BlockHash(sha256(unique + bytes(key)).digest()) for key in native(request)
        ]

    req._block_hasher = continuation


def revoked(scope):
    return (folder() / ("discard-" + signature(["discard", scope]))).exists()


class LabScheduler(AsyncScheduler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        m = self.kv_cache_manager
        c = self.kv_cache_config
        if (
            not m.enable_caching
            or self.connector is not None
            or self.parallel_config.tensor_parallel_size != 2
            or self.parallel_config.world_size != 2
            or not self.scheduler_config.async_scheduling
            or self.vllm_config.speculative_config
            or self.vllm_config.num_hash_lookahead_tokens
            or self.cache_config.prefix_caching_hash_algo != "sha256"
        ):
            raise RuntimeError("unsupported scheduler")
        self.probe = os.environ.get("HESTIA_QA_PROBE") == "1"
        self.report = os.environ["HESTIA_QA_REPORT"]
        self.hash_size = m.block_pool.hash_block_size
        self.log(
            "layout",
            scheduler=type(self).__name__,
            asynchronous=True,
            tp=2,
            tokens=self.block_size,
            hash_tokens=self.hash_size,
            pages=c.num_blocks,
            alignment=c.cache_hit_alignment_tokens,
            layout=c.kv_cache_layout,
            kv=self.cache_config.cache_dtype,
            mode=type(m.coordinator).__name__,
            partial=m.coordinator.enable_partial_hash_hits,
            retention=c.prefix_cache_retention_interval,
            groups=[
                dict(
                    manager=type(a).__name__,
                    block=b.block_size,
                    layers=len(b.kv_cache_specs),
                    per_layer=sorted(
                        set(s.page_size_bytes for s in b.kv_cache_specs.values())
                    ),
                    kinds=sorted(
                        set(type(s).__name__ for s in b.kv_cache_specs.values())
                    ),
                    window=getattr(a, "num_retained_tokens", None),
                )
                for a, b in zip(
                    m.coordinator.single_type_managers, c.kv_cache_groups, strict=True
                )
            ],
        )
        self.holds = None
        self.public = os.environ.get("HESTIA_QA_STAGE") == "D"
        self.spans = {}
        self._nonce = os.urandom(32)
        if os.environ.get("HESTIA_QA_STAGE") in ("C", "D"):
            signatures = [
                (type(a).__name__, getattr(a, "num_retained_tokens", None))
                for a in m.coordinator.single_type_managers
            ]
            if (
                not checked_layout(c)
                or m.coordinator.enable_partial_hash_hits
                or self.defer_block_free
                or self.block_size != STRIDE
                or self.hash_size != STRIDE
                or self.cache_config.cache_dtype != "bfloat16"
                or signatures
                != [("SlidingWindowManager", 2047)] * 3
                + [("FullAttentionManager", None)]
            ):
                raise ShardError("unsupported Glimmer TP2 layout")
            self.holds = Holds(m.block_pool, c.num_blocks, self.log)
            self.alloc = m.allocate_slots
            m.allocate_slots = self.allocate
        if self.probe:
            self.original = m.get_computed_blocks
            m.get_computed_blocks = self.lookup

    def log(self, kind, **data):
        with open(self.report, "a", encoding="utf-8") as f:
            print(json.dumps(dict(kind=kind, t=time.monotonic_ns(), **data)), file=f)

    def add_request(self, request):
        tag = _trace(request)
        if (
            request.prompt_token_ids is None
            or request.prompt_embeds is not None
            or request.lora_request is not None
            or request.mm_features
            or request.resumable
            or not request._block_hasher
            or request.pooling_params is not None
            or not re.fullmatch("[0-9a-f]{64}", request.cache_salt or "")
        ):
            raise ValueError("unsupported input")
        if tag[0] in ("p", "s"):
            if not self.public:
                raise ValueError("shared admission to a private-only engine")
            from qa_apc_segment import splice
            from qa_apc_gate import claim

            try:
                public, stop = claim(
                    os.environ["HESTIA_QA_SOCKET"],
                    tag,
                    request.cache_salt,
                    request.prompt_token_ids,
                )
                count = splice(request, public, stop, self.hash_size)
            except (OSError, ValueError, PermissionError, TypeError, AttributeError):
                # No partial mutation on error. Preserve original private salt.
                count = 0
                self.log("private_fallback", trace=tag)
            if count:
                self.spans[tag] = count
                if self.probe:
                    self.log("segment", trace=tag, end=stop, blocks=count)
        private_outputs(request)
        if self.probe:
            self.log("enqueue", trace=tag, n=request.num_tokens)
        return super().add_request(request)

    def observe_pages(self, request, groups, phase):
        # Anonymous, per-run page aliases. No raw keys, tokens or salts.
        tag = _trace(request)
        if not self.public or not self.probe or tag not in self.spans:
            return
        width = len(request.prompt_token_ids) // STRIDE
        pages = []
        for group, blocks in enumerate(groups):
            aliases = []
            for idx, b in enumerate(blocks[:width]):
                if b.is_null or b.block_hash is None:
                    aliases.append(None)
                    continue
                key = make_block_hash_with_group_id(request.block_hashes[idx], group)
                if b.block_hash != key or b.block_hash_num_tokens != (idx + 1) * STRIDE:
                    raise ShardError("cache index crossed its approved boundary")
                aliases.append(
                    sha256(
                        self._nonce + b.block_id.to_bytes(8, "big") + bytes(key)
                    ).hexdigest()[:24]
                )
            pages.append(aliases)
        self.log(phase, trace=tag, pages=pages, blocks=self.spans[tag])

    def lookup(self, request, *args, **kwargs):
        blocks, hit, junction = self.original(request, *args, **kwargs)
        self.observe_pages(request, blocks.blocks, "borrowed")
        self.log(
            "lookup",
            trace=_trace(request),
            hit=hit,
            junction=junction,
            groups=[sum(not b.is_null for b in group) for group in blocks.blocks],
        )
        return blocks, hit, junction

    def allocate(
        self, request, num_new_tokens, num_new_computed_tokens=0, *args, **kwargs
    ):
        # Give a full incoming prompt priority and keep slack for active decodes.
        # Do not drop a hit between lookup and allocation. Native slots first.
        result = self.alloc(
            request, num_new_tokens, num_new_computed_tokens, *args, **kwargs
        )
        if result is not None and request.cache_salt in self.holds.held:
            groups = self.kv_cache_manager.get_blocks(request.request_id).blocks
            self.holds.handoff(
                request.cache_salt,
                request.prompt_token_ids,
                groups,
                num_new_computed_tokens,
                _trace(request),
            )
        return result

    def schedule(self, *args, **kwargs):
        if self.holds:
            # Deadline is observed in the scheduler thread, before any new
            # allocations. No background thread touches the native free list.
            self.holds.reclaim(revoked)
            self.holds.reserve(
                4
                * (
                    self.max_num_scheduled_tokens // STRIDE
                    + 2 * self.max_num_running_reqs
                )
            )
        return super().schedule(*args, **kwargs)

    def _free_request_blocks(self, request):
        tag = _trace(request)
        if tag in self.spans:
            self.observe_pages(
                request,
                self.kv_cache_manager.get_blocks(request.request_id).blocks,
                "returned",
            )
            self.spans.pop(tag)
        if self.holds and tag[0] in ("h", "s"):
            self.complete(request)
        return super()._free_request_blocks(request)

    def complete(self, request):
        tag = _trace(request)
        paths = [shard_file(tag, r) for r in (0, 1)]
        tokens = request.prompt_token_ids
        count = (len(tokens) - 1) // STRIDE
        try:
            if (
                revoked(request.cache_salt)
                or request.status != RequestStatus.FINISHED_STOPPED
                or request.num_preemptions
                or request.num_nans_in_logits
                or request.num_computed_tokens < len(tokens)
                or not self._request_blocks_can_be_freed(request)
                or not count
                or 4 * count > self.holds.limit
            ):
                self.log(
                    "skip", trace=tag, reason="ineligible", status=request.status.name
                )
                return
            if not any(f.exists() for f in paths):
                self.log("skip", trace=tag, reason="no_complete_prefill")
                return
            m = self.kv_cache_manager
            groups = [g[:count] for g in m.get_blocks(request.request_id).blocks]
            if any(len(g) != count or any(b.is_null for b in g) for g in groups):
                self.log("skip", trace=tag, reason="sliding_eviction")
                return
            ids = [[b.block_id for b in g] for g in groups]
            try:
                proof = attest(
                    [json.loads(f.read_bytes()) for f in paths],
                    seal(request.request_id, tokens, ids),
                    self.holds.pages,
                )
            except Exception as exc:
                self.holds.flush("quarantine")
                raise ShardError("invalid or missing rank receipt") from exc
            pool = m.block_pool
            for group, blocks in enumerate(groups):
                for idx, b in enumerate(blocks):
                    key = make_block_hash_with_group_id(
                        request.block_hashes[idx], group
                    )
                    if (
                        b.block_hash != key
                        or b.block_hash_num_tokens != (idx + 1) * STRIDE
                        or not pool.cached_block_hash_to_block.contain(key, b.block_id)
                    ):
                        raise ShardError("native complete page mismatch")
            self.holds.capture(
                request.cache_salt,
                tokens[: count * STRIDE],
                [b for g in groups for b in g],
                proof,
                tag,
            )
        finally:
            for f in paths:
                f.unlink(missing_ok=True)

    def _preempt_request(self, *args, **kwargs):
        if self.holds:
            self.holds.flush("preemption")
        return super()._preempt_request(*args, **kwargs)

    def reset_prefix_cache(self, *args, **kwargs):
        if self.holds:
            self.holds.flush("reset")
        return super().reset_prefix_cache(*args, **kwargs)

    def shutdown(self):
        if self.holds:
            self.holds.flush("shutdown")
            if self.holds.owners:
                raise ShardError("unreleased handoff")
            self.log("drain", held=0, peak=self.holds.peak)
        return super().shutdown()
