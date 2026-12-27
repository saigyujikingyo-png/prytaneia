# Hardware qualification

## Current Hestia experiment

The [Glimmer study](../prytaneia/glimmer15-lab.md) measured one NVFP4 model split across two RTX PRO 4000 Blackwell GPUs. For new local synthetic Codex jobs use [Glimmer 1.5 30B](../prytaneia/glimmer.md) with the pinned engine, an 8,192-token window and BF16 KV. Gemma is retired. The [earlier candidates](../prytaneia/model-selection.md) and [three-model comparison](../prytaneia/tp2-results.md) provide historical baselines. No model has production approval.

The [target host check](../prytaneia/target-host.md) includes process memory limits, the two observed PCIe links, synthetic CUDA transfers in both directions and an independent ten-desk HTTP exercise. Use [the optional driver check](../../qa_gpu_pair.py) only on an authorized idle pair. The samples separate host staging and peer calls. The later study reports measured TP2 placement, throughput, queueing and observed device memory separately from that hardware check.

All recipes below belong to their original experiments. The Qwen3 native page manager has a checkpoint-specific gate. The old Qwen4 launcher, tokenizer and layout checks cannot qualify any current candidate.

## Locked Qwen3 regression

[model-lock.json](../../model-lock.json) pins fourteen files and the official linux/amd64 vLLM 0.18.0 image. The historical data in `benchmarks/blackwell.json` and `benchmarks/engine-snapshots.json` remains unchanged. Historical single-card evidence cannot establish business outcomes, stable tail latency, a dual-card deployment or performance of a different model.

```sh
python3 -B blackwell.py fetch "$MODEL"
python3 -B blackwell.py check "$MODEL"
IMAGE=$(python3 -c 'import json; print(json.load(open("model-lock.json"))["vllm_image"])')
docker pull --platform linux/amd64 "$IMAGE"
bash tools/alpha_gpu.sh "$MODEL" "$NEW_RESULT_DIR"
bash tools/alpha_gpu.sh "$MODEL" "$NEW_LEGACY_RESULT_DIR" --legacy-probes
```

The [independent GPU replay](../../benchmarks/alpha-v1/qwen3-gpu/README.md) completed on the workstation. Cache pressure lowered the revised request's observed first-token median from 28.930 to 22.228 ms. Whole-scenario median was 775.802 ms for stock and 782.001 ms for Office. The additional probes each start a fresh server. They preserve six true prompt-token receipts and the observed FP4 GEMM signatures for a separate single-request trace.

The script uses one RTX PRO 4000, a locked read-only checkpoint and source tree, six CPU cores, private IPC and no external container network. It records the board, separate exit status per suite, first-position arrays, native page counts, comparative latency and per-request private results. The HTTP regression runs the server and clients on loopback inside the same container. The private profile has APC and physical leases disabled and exercises 1/2/4/8 submitted jobs through a single supervised child. Its exact-date gate, observed first text and completed response are distinct from per-kernel measurements.

The first independent non-root container stopped during PyTorch import because the image did not register the caller's numeric UID in its account database. Setting a synthetic process username and a writable compiler cache preserved the UID and the offline network boundary. The corrected import observed PyTorch 2.10.0+cu129, vLLM 0.18.0, FlashInfer 0.6.6 and compute capability 12.0. That import alone executed no model forward.

If a locked dependency is missing, preserve the original failure before changing the runner. A source-only or tokenizer-only result is not a model forward. Do not substitute a different wheel or checkpoint under the original result.

## Archived Qwen4 preflight

The former deployment plan paired two RTX PRO 4000 Blackwell boards with Qwen4-35B-A3B NVFP4. The preflight host had one such card. A pair of independent Spark/GB10 systems each has one GPU and unified memory. Neither environment qualifies the dual discrete-card deployment. License, public checkpoint filenames, model revision, byte counts, per-file hashes and architecture-specific container digests are pinned [here](../../hardware/qwen4-nvfp4.lock.json). All 35 locked files totaling 46,920,530,524 bytes passed [local verification](../../benchmarks/alpha-v1/qwen4-preflight.json). The [independent header and index check](../../benchmarks/alpha-v1/qwen4-layout.json) counted 124,267 tensors in 11 weight shards, with 20,480,458,756 payload bytes in n-gram embeddings and 26,380,735,992 in the remaining tensors. Peak per-device allocations and reserved KV memory must be measured.

```sh
python3 -B office_hardware.py stage --directory "$QWEN4"
python3 -B office_hardware.py preflight --directory "$QWEN4" --profile dual-rtx
# On the allocated single GB10:
python3 -B office_hardware.py preflight --directory "$QWEN4" --profile spark
Q4_IMAGE=$(python3 -c 'import json;l=json.load(open("hardware/qwen4-nvfp4.lock.json"));print(l["container_repo"]+"@"+l["images"]["arm64"])')
docker pull --platform linux/arm64 "$Q4_IMAGE"
bash tools/alpha_spark.sh "$QWEN4" "$NEW_SPARK_RESULT_DIR"
```

[The published checkpoint](https://huggingface.co/RadixArk/Qwen4-35B-A3B-NVFP4/tree/b5e5f103d0413640b83981af5b9cb932fd0e6d53) and [the SGLang recipe](https://docs.sglang.io/cookbook/autoregressive/Qwen/Qwen4-35B-A3B) are the starting point. Preflight merely reads local software, hardware and the staged files. It never starts a model. The original Spark smoke plan uses a single GB10, TP=1, short synthetic inputs, no MTP and the ARM image digest. The enterprise TP=2 profile needs actual PCIe/P2P/NCCL topology, host offload, peak memory, concurrency and numerical measurements. A shared memory budget is insufficient evidence for two discrete cards.

### Historical Qwen4 dual-board recipe

Use `nvidia-smi topo -m` and the bound device IDs to record the actual PCIe paths first. Check P2P support in both directions. Start with tensor parallelism 2, two occupied boards visible to a single local service, a 2,048-token context, four in-flight requests and no speculative decode. The official cookbook documents host offload for the large PLE embedding table on a desktop configuration. The following is an **unrun proposal for two SM120 cards** and has its own outcome. Preserve the actual backend, per-rank allocation, P2P or host staging, host RSS, prefill, concurrent TTFT and realized answer quality.

```sh
# In the pinned AMD64 SGLang container on the selected pair, after checking local inventory
python3 -m sglang.launch_server --model-path /model --trust-remote-code --served-model-name qwen4-office \
  --host 127.0.0.1 --tp-size 2 --ple-offload-embedding --context-length 2048 \
  --max-running-requests 4 --qsa-indexer-dtype fp8_e4m3 --disable-radix-cache \
  --linear-attn-prefill-backend flashinfer --linear-attn-decode-backend flashinfer \
  --mamba-ssm-dtype bfloat16
```

Run `python3 tools/qwen4_layout.py --directory "$QWEN4" --output "$NEW_LAYOUT_JSON"` to independently check the bytes assigned to n-gram embedding tensors in the actual eleven shards. Static payload accounting can guide offload choices. It cannot establish resident memory or latency. A single Spark does not exercise this TP=2 path. [SGLang hardware-specific recipes](https://docs.sglang.io/cookbook/autoregressive/Qwen/Qwen4-35B-A3B).

For text-only protocol checks on CPU, install Transformers 4.57.6, tokenizers 0.22.1, tiktoken 0.12.0 and blobfile 3.0.0 in a dedicated environment. Run `HF_HUB_OFFLINE=1 python qa_qwen4_tokenizer.py --directory "$QWEN4" --out "$NEW_JSON"`. The test executes the checkpoint's two verified tokenizer modules and the conventional JSON/Jinja tokenizer on the same synthetic messages. It does not import the multimodal processor or touch a GPU. On 4.57 the general auto-loader also checks the unused grammar dependency, and the compatibility directory declares the newer TokenizersBackend name. The CPU fixture calls the vendor class and the explicit JSON fast-tokenizer class directly. The first role-count fixture failed because the published non-thinking preset prepends a system message. The final fixture explicitly verifies the ordered roles and retained all token IDs from that original run.

Do not carry the single-card vLLM native page manager into QSA/GDN or speculative mode. Approved tests use no real company data, external transactions or telemetry. Remote tokenizer code, if required by a backend, must come from the immutable reviewed checkpoint in an offline container. Keep each hardware result with its actual platform and model.
