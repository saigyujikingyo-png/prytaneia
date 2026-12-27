"""Lab-only Hestia launch recipes. No model downloads or production selection.

The caller owns the host pair lock, a new private output root, and the two
idle devices. Preparing the launch is offline. Executing also requires the
pinned matching vLLM environment. Never pass through extra engine options.
"""

from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import stat
import sys

from office_models import GLIMMER, GLIMMER_ENGINE, prepare
from qa_model_candidates import TP2_SOURCES, parse, require
from qa_tp2_snapshot import verify_files
from qa_glimmer_weights import inspect

ASSISTANT = "meta-models/Muse-Glimmer-1.5-30B-NVFP4-assistant"
REVISION = "29586efd3008f8df8f0c6fd573ec283e3cd85e43"
ASSISTANT_ENTRY = "4b07f6e9115cfe8fc17b609f1feaa1ba408192caa80df978ac15760481f068b4"
WINDOWS = (8192, 32768, 131072, 262144, 294912)
MIXED = "nvfp4_swa_fp8"
BF16 = "bfloat16"
CAPS = (128, 512, 2048)
MODES = ("glimmer", "glimmer-tools")


def _readonly(root):
    require(
        root.is_absolute() and root.is_dir() and root.resolve(strict=True) == root,
        "canonical model root required",
    )
    for item in [root, *root.rglob("*")]:
        flags = item.lstat().st_mode
        require(
            (stat.S_ISDIR(flags) or stat.S_ISREG(flags)) and not flags & 0o222,
            "writable or linked model entry",
        )


def verify_assistant(root):
    _readonly(root)
    pin = parse(TP2_SOURCES.with_name("glimmer15-assistant.lock.json").read_bytes())
    require(set(pin) == {ASSISTANT}, "drafter manifest")
    spec = pin[ASSISTANT]
    serialized = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    require(
        sha256(serialized).hexdigest() == ASSISTANT_ENTRY
        and spec["revision"] == REVISION,
        "drafter changed",
    )
    verified = verify_files(root, spec)
    cfg = parse((root / "config.json").read_bytes())
    d = cfg["dflash_config"]
    require(
        d["block_size"] == 16
        and cfg["num_target_layers"] == 52
        and d["target_layer_ids"] == [1, 13, 25, 37, 49]
        and cfg["quantization_config"]["quant_algo"] == "W4A16_NVFP4",
        "incompatible drafter",
    )
    return verified


def recipe(
    weights, port, mode, window=8192, kv=BF16, assistant=None, *, share_prefill=None
):
    require(
        mode in MODES
        and type(window) is int
        and window in WINDOWS
        and kv in (BF16, MIXED),
        "unknown arm",
    )
    require(
        share_prefill is None
        or (
            type(share_prefill) is int
            and share_prefill in CAPS
            and mode == "glimmer"
            and window >= 32768
            and kv == MIXED
            and assistant is None
        ),
        "shared prefill requires a separate mixed-cache pressure trial",
    )
    _readonly(weights)
    verified, argv = prepare(weights, port, GLIMMER.key)
    alias = "hestia-glimmer15" if mode == "glimmer-tools" else GLIMMER.served
    for option, value in [
        ("--served-model-name", alias),
        ("--kv-cache-dtype", kv),
        ("--max-model-len", str(window)),
    ]:
        argv[argv.index(option) + 1] = value
    if share_prefill:
        # Bound one long prefill when other work is waiting in this pinned build.
        # Leave the single-queue 8192 budget and every default recipe unchanged.
        argv.extend(["--long-prefill-token-threshold", str(share_prefill)])
    draft = None
    if assistant is not None:
        draft = verify_assistant(assistant)
        argv += [
            "--speculative-config",
            json.dumps(
                dict(
                    method="dflash",
                    model=str(assistant),
                    draft_tensor_parallel_size=2,
                    num_speculative_tokens=15,
                ),
                separators=(",", ":"),
            ),
        ]
    if mode == "glimmer-tools":
        argv += [
            "--reasoning-parser",
            "muse_glimmer",
            "--tool-call-parser",
            "muse_glimmer",
            "--enable-auto-tool-choice",
        ]
    return dict(
        mode=mode,
        quantization=inspect(weights),
        draft_quantization=inspect(assistant, draft=True) if draft else None,
        alias=alias,
        model=GLIMMER.served,
        revision=GLIMMER.revision,
        engine=GLIMMER_ENGINE,
        verified=verified,
        draft=draft,
        kv=kv,
        window=window,
        argv=argv,
    )


def launch(plan):
    require(version("vllm") == plan["engine"], "wrong vLLM binary")
    require(
        os.environ.get("CUDA_VISIBLE_DEVICES") == "0,1",
        "reserve exactly devices 0 and 1",
    )
    for key in ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY", "VLLM_NO_USAGE_STATS"):
        require(os.environ.get(key) == "1", "offline runtime required")
    require(plan["argv"][0] == sys.executable, "interpreter changed")
    print(json.dumps(plan, sort_keys=True), flush=True)
    os.execv(sys.executable, plan["argv"])


if __name__ == "__main__":
    import argparse

    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--weights", type=Path, required=True)
    cli.add_argument("--assistant", type=Path)
    cli.add_argument("--port", type=int, required=True)
    cli.add_argument("--mode", choices=MODES, required=True)
    cli.add_argument("--window", type=int, choices=WINDOWS, default=8192)
    cli.add_argument("--kv", choices=(BF16, MIXED), default=BF16)
    cli.add_argument("--serve-synthetic", action="store_true")
    cli.add_argument("--share-prefill", nargs="?", const=2048, choices=CAPS, type=int)
    args = cli.parse_args()
    plan = recipe(
        args.weights,
        args.port,
        args.mode,
        args.window,
        args.kv,
        args.assistant,
        share_prefill=args.share_prefill,
    )
    if args.serve_synthetic:
        launch(plan)
    else:
        print(json.dumps(plan, sort_keys=True))
