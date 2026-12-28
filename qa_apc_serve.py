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
        or stage not in ("A", "B")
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
    checked, base = prepare(args.weights, args.port, GLIMMER.key)
    argv = flags(base, args.arm, args.stage)
    print(
        json.dumps(
            dict(
                verified=checked,
                argv=argv,
                stage=args.stage,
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
    )
    sys.argv = [argv[4], *argv[5:]]
    from vllm.entrypoints.launchers.api_server.entry import main as start

    start()


if __name__ == "__main__":
    main()
