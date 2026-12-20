"""Reviewed, local TP2 text profiles. Importing this module cannot start inference."""

import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from types import MappingProxyType

from inference import LocalChat


@dataclass(frozen=True)
class Profile:
    """Use a new key for a changed recipe. A served ID includes the exact revision."""

    key: str
    repository: str
    revision: str
    entry_sha256: str
    memory: str
    # Optional sibling of the original inventory. Two revisions of the
    # same repository can coexist without rewriting a measured snapshot.
    manifest: str | None = None

    @property
    def served(self):
        return f"{self.repository}@{self.revision}"

    @property
    def adapter(self):
        return f"{self.key}-tp2:{self.served}"


# Only reviewed tags. An entry binds its entire file list, including the tokenizer
# and template. Do not infer launch permission from a benchmark inventory.
GEMMA = Profile(
    "gemma",
    "nvidia/Gemma-4-31B-IT-NVFP4",
    "4135a98a9b728a548947683219633b25682223ac",
    "3ea29985d4f2ba090ffee18c4c77064472e4c78f7adcb4ded93ef135fb667c6d",
    "0.92",
)
QWEN38 = Profile(
    "qwen38",
    "nvidia/Qwen3.8-27B-NVFP4",
    "482ca0f3832238542f8f5295dde86b5f22711d80",
    "3622141ec536059fe26cd49142823d99ff0f731fdd8912f4de759c47d5c58c54",
    "0.88",
)


def _registry(*profiles):
    keys = {}
    names = set()
    for item in profiles:
        if (
            item.key in keys
            or item.key in {"off", "reference", "http", "native"}
            or not re.fullmatch("[a-z][a-z0-9-]{0,37}", item.key)
            or item.served in names
            or not re.fullmatch("[0-9a-f]{40}", item.revision)
            or not re.fullmatch("[0-9a-f]{64}", item.entry_sha256)
            or (
                item.manifest is not None
                and not re.fullmatch(
                    r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*\.json", item.manifest
                )
            )
        ):
            raise ValueError("Invalid or ambiguous local profile")
        keys[item.key] = item
        names.add(item.served)
    return MappingProxyType(keys)


PROFILES = _registry(GEMMA, QWEN38)
PROFILE_NAMES = frozenset(p.adapter for p in PROFILES.values())


def profile(key):
    if not isinstance(key, str) or key not in PROFILES:
        raise ValueError("Unknown local profile")
    return PROFILES[key]


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate model response field")
    return obj


class ProfileChat(LocalChat):
    """Synthetic-only local TP2 adapter. An alias is not proof of remote weights."""

    def __init__(self, base, key):
        self.profile = profile(key)
        super().__init__(base, self.profile.served, qwen_no_thinking=True)
        if base != f"http://127.0.0.1:{self.port}/v1":
            raise ValueError("Local profile requires http://127.0.0.1:PORT/v1")
        # A generic HTTP job cannot resume here, even with the same model ID.
        self.name = self.profile.adapter

    def configured(self):
        return (
            PROFILES.get(self.profile.key) is self.profile
            and self.model == self.profile.served
            and self.name == self.profile.adapter
            and self.qwen_no_thinking is True
        )

    def health(self):
        # No network calls while the API rechecks a view under the commit lock.
        return {"status": "configured"}

    def _preflight(self, conn):
        if not self.configured():
            raise ValueError("inconsistent local profile")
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
            and data[0].get("id") == self.profile.served
        ):
            raise ValueError("unexpected model listing")

    def _decode_event(self, payload, prior_id):
        event = json.loads(payload, object_pairs_hook=_unique)
        if not isinstance(event, dict) or event.get("model") != self.profile.served:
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


def prepare(snapshot, port, key):
    """Verify a local, immutable snapshot before constructing the fixed server command."""
    from qa_model_candidates import TP2_SOURCES, parse, require
    from qa_tp2_snapshot import verify_files

    require(type(port) is int and 1 <= port <= 65535, "invalid loopback port")
    selected = profile(key)
    manifest = TP2_SOURCES
    if selected.manifest is not None:
        manifest = manifest.with_name(selected.manifest)
    spec = parse(manifest.read_bytes())[selected.repository]
    frozen = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    require(
        sha256(frozen).hexdigest() == selected.entry_sha256
        and spec["revision"] == selected.revision,
        "unexpected profile manifest",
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
        selected.served,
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
        selected.memory,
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


def launch(fixed=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    if fixed is None:
        parser.add_argument("--profile", choices=tuple(PROFILES), required=True)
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
        if fixed is None:
            selected = profile(args.profile)
            verified, argv = prepare(args.weights, args.port, selected.key)
        else:
            selected, verifier = fixed
            verified, argv = verifier(args.weights, args.port)
    except (ValueError, KeyError, OSError) as exc:
        parser.error(str(exc))
    print(
        json.dumps(
            dict(model=selected.served, verified=verified, argv=argv), sort_keys=True
        ),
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


def main():
    launch()


if __name__ == "__main__":
    main()
