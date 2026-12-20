"""Chosen Hestia model. No model import, network or GPU work at import time."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from inference import LocalChat


MODEL = "nvidia/Gemma-4-31B-IT-NVFP4"
REVISION = "4135a98a9b728a548947683219633b25682223ac"
SERVED = f"{MODEL}@{REVISION}"
# Pin only the chosen entry. Changes to the other two candidates are unrelated.
ENTRY_SHA256 = "3ea29985d4f2ba090ffee18c4c77064472e4c78f7adcb4ded93ef135fb667c6d"


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate model response field")
    return obj


class GemmaChat(LocalChat):
    """Synthetic-only local TP2 adapter. An alias is not proof of remote weights."""

    def __init__(self, base):
        super().__init__(base, SERVED, qwen_no_thinking=True)
        if base != f"http://127.0.0.1:{self.port}/v1":
            raise ValueError("Gemma requires http://127.0.0.1:PORT/v1")
        # A generic HTTP job cannot resume here, even with the same model ID.
        self.name = "gemma-tp2:" + SERVED

    def health(self):
        # No network calls while the API rechecks a view under the commit lock.
        return {"status": "configured"}

    @staticmethod
    def _preflight(conn):
        # Same socket and same revocation watchdog as the following request.
        conn.request("GET", "/v1/models", headers={"Accept": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200 or response.will_close:
                raise ValueError("expected a persistent model connection")
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError("oversized model list")
        listing = json.loads(raw, object_pairs_hook=_unique)
        data = listing.get("data") if isinstance(listing, dict) else None
        if not (
            isinstance(data, list)
            and len(data) == 1
            and isinstance(data[0], dict)
            and data[0].get("id") == SERVED
        ):
            raise ValueError("unexpected model listing")

    def _decode_event(self, payload, prior_id):
        event = json.loads(payload, object_pairs_hook=_unique)
        if not isinstance(event, dict) or event.get("model") != SERVED:
            raise ValueError("unexpected model or revision")
        current = event.get("id")
        if not (
            isinstance(current, str)
            and 0 < len(current) <= 256
            and current.isascii()
            and current.isprintable()
            and current.strip()
            and (prior_id is None or current == prior_id)
        ):
            raise ValueError("missing or changed stream identity")
        return event, current


def prepare(snapshot, port):
    """Verify a local, immutable snapshot before constructing the fixed server command."""
    from qa_model_candidates import TP2_SOURCES, parse, require
    from qa_tp2_snapshot import verify_files

    require(type(port) is int and 1 <= port <= 65535, "invalid loopback port")
    spec = parse(TP2_SOURCES.read_bytes())[MODEL]
    frozen = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    require(
        sha256(frozen).hexdigest() == ENTRY_SHA256 and spec["revision"] == REVISION,
        "unexpected Gemma manifest",
    )
    checked = verify_files(snapshot, spec)
    argv = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "vllm.entrypoints.openai.api_server",
        "--model",
        str(snapshot.resolve(strict=True)),
        "--served-model-name",
        SERVED,
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--tensor-parallel-size",
        "2",
        "--dtype",
        "bfloat16",
        "--kv-cache-dtype",
        "bfloat16",
        "--max-model-len",
        "8192",
        "--max-num-batched-tokens",
        "8192",
        "--max-num-seqs",
        "10",
        "--enforce-eager",
        "--gpu-memory-utilization",
        "0.92",
        "--seed",
        "0",
        "--language-model-only",
        "--disable-prefix-caching",
        "--disable-custom-all-reduce",
        "--shutdown-timeout",
        "40",
        "--disable-uvicorn-access-log",
        "--disable-log-requests",
    ]
    return checked, argv


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--serve-synthetic",
        action="store_true",
        help="start the verified, loopback-only server instead of just checking files",
    )
    args = parser.parse_args()
    if args.serve_synthetic and os.environ.get("CUDA_VISIBLE_DEVICES") != "0,1":
        parser.error(
            "explicitly select the two authorized devices with CUDA_VISIBLE_DEVICES=0,1"
        )
    try:
        verified, argv = prepare(args.weights, args.port)
    except (ValueError, KeyError, OSError) as exc:
        parser.error(str(exc))
    print(
        json.dumps(dict(model=SERVED, verified=verified, argv=argv), sort_keys=True),
        flush=True,
    )
    if args.serve_synthetic:
        env = dict(
            os.environ,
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
        )
        os.execve(argv[0], argv, env)


if __name__ == "__main__":
    main()
