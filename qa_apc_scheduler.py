"""Locked, lab-only scheduler. Native vLLM owns allocation, hits and eviction."""

import json
import os
import re
import time
from hashlib import sha256

from vllm.v1.core.kv_cache_utils import BlockHash
from vllm.v1.core.sched.async_scheduler import AsyncScheduler


def _trace(req):
    match = re.search(r"chatcmpl-([nh][a-f0-9]{24})", req.request_id)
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
        private_outputs(request)
        if self.probe:
            self.log("enqueue", trace=tag, n=request.num_tokens)
        return super().add_request(request)

    def lookup(self, request, *args, **kwargs):
        blocks, hit, junction = self.original(request, *args, **kwargs)
        self.log(
            "lookup",
            trace=_trace(request),
            hit=hit,
            junction=junction,
            groups=[sum(not b.is_null for b in group) for group in blocks.blocks],
        )
        return blocks, hit, junction
