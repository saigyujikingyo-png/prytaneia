"""Pinned synthetic-only variants. No arbitrary vLLM options or public bind."""

import argparse
import json
import os
import sys
from hashlib import sha256
from importlib.metadata import distribution
from pathlib import Path

# -I isolates site packages and the environment. Only the attested overlay and
# reviewed synthetic suite are added, also in spawned engine/TP workers.
if __name__ in ("__main__", "__mp_main__"):
    sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path.cwd())]

from office_models import GLIMMER, GLIMMER_ENGINE, prepare
from qa_glimmer_tp2_matrix import plan

LOCK = {
    "v1/worker/extensible_kv_cache.py": "6f8ea710cb0ba3a86a54866ffdd1b7d07dab9cf0bc6f27a0aae7f384b231c629",
    "v1/engine/core.py": "5fffbe5628313c86f9bf80449c1fb2036e27c82e8caecbe18166031a8a1de12d",
    "v1/core/kv_cache_coordinator.py": "6f6f4fa8e89c84a1679d6e9e1a6bd3ad8c435bdc66c5ef9a2924009ed994fff2",
    "v1/core/single_type_kv_cache_manager.py": "4c4ce45849549aee47f3073abdcba4c54aaf0cbcbc61f68e03a43a5f72dab0a0",
    "v1/core/sched/output.py": "c195013a5b379ad7910f5a6010c5462e41ba000b226396f59b391e2b974e0f09",
    "v1/worker/gpu_worker.py": "ee16d10bfb7c02b6a06b72f3d474335c8408e4da2422374f8840ff5525308d81",
    "v1/core/sched/scheduler.py": "9a9dd328c0118def68e4da08216796d3f0da2f2f116b9b1e4a21987e41fca3b2",
    "v1/core/kv_cache_manager.py": "7d9a91a5c6c9a47ec9428f251b547b42459c12cba6f5223b3a269c69ec1862f6",
    "v1/core/kv_cache_utils.py": "9b2b1974bb8bd8b34b522e5a29b20d10e1d49110c12e105c3d107980e2f02d38",
    "v1/core/sched/async_scheduler.py": "e5bbb50bffd21672493288361160354938fd0c45588ab6ae2197ab7d7dfcba91",
    "v1/core/block_pool.py": "e33f5333835043822c8a4250eba9ba5ce365d6acfe4bc58380abcf0eb801fd11",
    "v1/request.py": "d4d76f8fe04452018bf74995ddf9d48e9b0ad2d9ed9793b86604c014e812e8ff",
}


def verify():
    wheel = distribution("vllm")
    if wheel.version != GLIMMER_ENGINE or any(
        sha256(wheel.locate_file("vllm/" + key).read_bytes()).hexdigest() != pin
        for key, pin in LOCK.items()
    ):
        raise RuntimeError("unreviewed vLLM build")


def treatment(arm, stage):
    rows = [r for r in plan() if r["id"] == arm + "-c10"]
    if (
        len(rows) != 1
        or stage not in ("A", "B", "C", "D")
        or (stage in ("C", "D") and arm != "G0-p1r0")
        or rows[0]["prefix_caching"] != (stage != "A")
    ):
        raise ValueError("unqualified control")
    return rows[0]


def flags(base, arm, stage):
    item = treatment(arm, stage)
    argv = list(base)
    if not item["enforce_eager"]:
        argv.remove("--enforce-eager")
        argv += [
            "--compilation-config",
            json.dumps(dict(mode=3, cudagraph_mode=item["graph_mode"])),
        ]
    if item["allow_custom_all_reduce"]:
        argv.remove("--disable-custom-all-reduce")
    if item["prefix_caching"]:
        argv.remove("--disable-prefix-caching")
        argv += [
            "--enable-prefix-caching",
            "--enable-prompt-tokens-details",
            "--middleware",
            "qa_apc_gate.Guard",
            "--scheduler-cls",
            "qa_apc_scheduler.LabScheduler",
        ]
    if stage in ("C", "D"):
        argv += ["--worker-cls", "qa_apc_worker.QualifiedGPU"]
    return argv


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--arm", default="G0-p0r0")
    parser.add_argument("--stage", default="A")
    parser.add_argument("--serve-synthetic", action="store_true", required=True)
    args = parser.parse_args()
    if (
        not sys.flags.isolated
        or not __debug__
        or os.environ.get("CUDA_VISIBLE_DEVICES") != "0,1"
    ):
        raise ValueError("use isolated Python and the two designated devices")
    if args.stage != "A" and not Path(os.environ["HESTIA_QA_SOCKET"]).is_socket():
        raise ValueError("missing host authority")
    verify()
    variant = os.environ.get("HESTIA_QA_WINDOW", "short")
    if variant == "short":
        checked, base = prepare(args.weights, args.port, GLIMMER.key)
    else:
        from qa_glimmer_engine import MIXED, recipe

        if (
            variant not in ("mixed32", "mixed294")
            or args.stage not in ("A", "B")
            or not args.arm.startswith("G0-")
        ):
            raise ValueError("unverified window or shard layout")
        run = recipe(
            args.weights,
            args.port,
            "glimmer",
            32768 if variant == "mixed32" else 294912,
            MIXED,
            share_prefill=512,
        )
        checked, base = run["verified"], run["argv"]
    argv = flags(base, args.arm, args.stage)
    if os.environ.get("HESTIA_QA_DIALOGUE") == "1":
        if variant != "mixed294":
            raise ValueError("dialogue requires the qualified long recipe")
        argv += [
            "--reasoning-parser",
            "muse_glimmer",
            "--tool-call-parser",
            "muse_glimmer",
            "--enable-auto-tool-choice",
        ]
    if os.environ.get("HESTIA_QA_CONTEST") == "1":
        if args.arm != ("G0-p0r0" if args.stage == "A" else "G0-p1r0"):
            raise ValueError("unsupported arena")
        argv += ["--num-gpu-blocks-override", "1024"]
    print(
        json.dumps(
            dict(
                verified=checked,
                argv=argv,
                stage=args.stage,
                window_trial=variant,
                arm=args.arm,
                model=GLIMMER.served,
                version=GLIMMER_ENGINE,
            )
        ),
        flush=True,
    )
    os.environ.update(
        CUDA_DEVICE_ORDER="PCI_BUS_ID",
        HF_HUB_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        HF_DATASETS_OFFLINE="1",
        VLLM_NO_USAGE_STATS="1",
        DO_NOT_TRACK="1",
        VLLM_HOST_IP="127.0.0.1",
        GLOO_SOCKET_IFNAME="lo",
        NCCL_SOCKET_IFNAME="lo",
        NCCL_IB_DISABLE="1",
        HESTIA_QA_STAGE=args.stage,
        HESTIA_QA_INSTANCE=os.urandom(16).hex(),
    )
    sys.argv = [argv[4], *argv[5:]]
    from vllm.entrypoints.launchers.api_server.entry import main as start

    start()


if __name__ == "__main__":
    main()
