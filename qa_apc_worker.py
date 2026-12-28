"""Completion probes on the pinned two-rank Glimmer runner, synthetic only."""

import json
import os
import re

import torch
from vllm.v1.worker.gpu_worker import Worker

from qa_apc_hold import (
    GROUPS,
    PAGE_BYTES,
    STRIDE,
    ShardError,
    checked_layout,
    seal,
    shard_file,
    signature,
)


class QualifiedGPU(Worker):
    def initialize_from_config(self, kv_cache_config):
        result = super().initialize_from_config(kv_cache_config)
        self.verify_allocation(kv_cache_config)
        return result

    def extend_kv_cache(self, num_blocks):
        # The VMM reservation can be larger than the memory actually committed
        # after warmup. Inspect the final bindings on each worker, not its plan.
        result = super().extend_kv_cache(num_blocks)
        store = self.model_runner.extensible_kv_cache
        if (
            store.num_committed_blocks != num_blocks
            or store.physical_bytes != store.physical_bytes_for(num_blocks)
            or self.model_runner.kv_cache_config.num_blocks != num_blocks
        ):
            raise ShardError("incomplete virtual memory commitment")
        self.verify_allocation(self.model_runner.kv_cache_config)
        return result

    def verify_allocation(self, kv_cache_config):
        self._pages = kv_cache_config.num_blocks
        caches = self.model_runner.kv_caches
        physical = {t.data_ptr(): t.numel() * t.element_size() for t in caches}
        self._sizes = [
            (list(t.shape), str(t.dtype), t.numel() * t.element_size()) for t in caches
        ]
        if (
            not checked_layout(kv_cache_config)
            or self.rank not in (0, 1)
            or self.device.index != self.rank
            or len(self._sizes) != 52
            or any(t.device != self.device or t.dtype != torch.bfloat16 for t in caches)
            or sum(physical.values()) != self._pages * PAGE_BYTES
        ):
            raise ShardError(
                f"unreviewed physical KV layout {self._pages} {len(caches)} {len(physical)} {sum(physical.values())} {self._sizes[:2]}"
            )
        self._shape = signature(self._sizes)

    def execute_model(self, scheduler_output):
        # Only a contiguous prefill that fits the first dispatched step is
        # eligible. Resumes, chunked prefill and speculative tokens are excluded.
        observed = []
        for entry in scheduler_output.scheduled_new_reqs:
            match = re.search(r"chatcmpl-([hs][a-f0-9]{24})", entry.req_id)
            if not match:
                continue
            tokens = entry.prompt_token_ids
            count = (len(tokens) - 1) // STRIDE
            ids = [g[:count] for g in entry.block_ids]
            if (
                not count
                or len(ids) != GROUPS
                or any(len(g) != count for g in ids)
                or entry.num_computed_tokens
                + scheduler_output.num_scheduled_tokens[entry.req_id]
                < len(tokens)
            ):
                continue
            observed.append((match.group(1), seal(entry.req_id, tokens, ids)))
        result = super().execute_model(scheduler_output)
        if observed:
            # At this point the forward kernels have been launched. Synchronize
            # all streams on the rank before issuing a completion receipt.
            torch.cuda.synchronize(self.device)
            for tag, binding in observed:
                dest = shard_file(tag, self.rank)
                temp = dest.with_suffix(".tmp")
                with temp.open("x", encoding="ascii") as f:
                    json.dump(
                        dict(
                            binding=binding,
                            rank=self.rank,
                            device=self.device.index,
                            pid=os.getpid(),
                            tensors=self._shape,
                            pages=self._pages,
                            bytes=self._pages * PAGE_BYTES,
                            complete=True,
                        ),
                        f,
                    )
                # One-use receipt. Fail closed on a duplicate completion.
                os.link(temp, dest)
                temp.unlink()
        return result
