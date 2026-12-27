"""Reviewed, local TP2 text profiles. Importing this module cannot start inference."""

import argparse
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import MappingProxyType

from inference import LocalChat
from office_hestia import VERSION as POLICY_VERSION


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

    @property
    def codex_adapter(self):
        if self.key == "gemma":
            return self.codex_v1_adapter
        return f"codex-{CODEX_VERSION}-{POLICY_VERSION}:{self.adapter}"

    @property
    def codex_v1_adapter(self):
        return f"codex-{CODEX_VERSION}-v1:{self.adapter}"


CODEX_VERSION = "0.171.0"

# Only reviewed tags. An entry binds its entire file list, including the tokenizer
# and template. Do not infer launch permission from a benchmark inventory.
GLIMMER = Profile(
    "glimmer",
    "meta-models/Muse-Glimmer-1.5-30B-NVFP4",
    "10be8b0abc62ea899ac715f7d9ad29517b203604",
    "f145c00798c6cdc6d4f12990c5a08020e90040329a18140b91c2c40ef996c414",
    "0.88",
    "glimmer15-nvfp4.lock.json",
)
# Upstream merge build with the packed embedding loader for this checkpoint.
GLIMMER_ENGINE = "0.36.0rc1.dev463+gdb427dc2d"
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


# Only current profiles may start, run or receive a handover. Retired
# identities remain recognizable for their existing attempts and receipts.
DEFAULT_PROFILE = GLIMMER
PROFILES = _registry(DEFAULT_PROFILE, QWEN38)
RETIRED_HARNESSES = frozenset(
    f"codex-{CODEX_VERSION}-{version}:{p.adapter}"
    for p in PROFILES.values()
    for version in ("v1", "v2")
)
RETIRED_NAMES = RETIRED_HARNESSES | frozenset((GEMMA.adapter, GEMMA.codex_adapter))
RETIRED_NOTICE = "Gemma is retired. Start Glimmer with its verified snapshot."


def is_retired_model(value):
    """Recognize legacy keys, qualified names, and the TP2/CLI adapter IDs."""
    return (
        isinstance(value, str)
        and re.search(r"(?:^|[^a-z0-9])gemma[0-9]*(?:$|[^a-z0-9])", value.casefold())
        is not None
    )


def model_argument(value):
    """Reject retired IDs even through the operator's generic local HTTP option."""
    if value in RETIRED_HARNESSES:
        raise argparse.ArgumentTypeError("Retired Hestia policy")
    if is_retired_model(value):
        raise argparse.ArgumentTypeError(RETIRED_NOTICE)
    return value


# Harness changes require the same owner review and ambiguity checks as
# a model change, even if the weights are identical.
PROFILE_NAMES = RETIRED_NAMES | frozenset(
    name for p in PROFILES.values() for name in (p.adapter, p.codex_adapter)
)


def profile(key):
    if is_retired_model(key):
        raise ValueError(RETIRED_NOTICE)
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
        super().__init__(
            base, self.profile.served, qwen_no_thinking=self.profile is not GLIMMER
        )
        if base != f"http://127.0.0.1:{self.port}/v1":
            raise ValueError("Local profile requires http://127.0.0.1:PORT/v1")
        # A generic HTTP job cannot resume here, even with the same model ID.
        self.name = self._adapter()

    def _adapter(self):
        return self.profile.adapter

    def configured(self):
        return (
            PROFILES.get(self.profile.key) is self.profile
            and self.model == self.profile.served
            and self.name == self._adapter()
            and self.qwen_no_thinking is (self.profile is not GLIMMER)
        )

    def health(self):
        # No network calls while the API rechecks a view under the commit lock.
        return {"status": "configured"}

    def _template(self, body):
        if self.profile is GLIMMER:
            # Muse normally starts by generating a recipient. Continue the
            # official final-answer channel so JSON constraints apply to the
            # first generated token. Suppress the implicit wall date for
            # reproducible synthetic prompts and historical evidence.
            body["messages"].append({"role": "assistant", "content": ""})
            body.update(
                add_generation_prompt=False,
                continue_final_message=True,
                chat_template_kwargs={"reasoning_effort": "low", "current_date": ""},
                skip_special_tokens=False,
                max_completion_tokens=body.pop("max_tokens"),
            )
        else:
            body["chat_template_kwargs"] = {"enable_thinking": False}
        return body

    def _request_body(self, run, measure):
        return self._template(super()._request_body(run, measure))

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
        if self.profile is GLIMMER:
            # Exactly one sequence was requested. Empty choices are allowed
            # for a usage trailer. Never splice two candidates into one draft.
            choices = event.get("choices")
            if not isinstance(choices, list) or len(choices) > 1:
                raise ValueError("ambiguous Muse choices")
            for choice in choices:
                if (
                    not isinstance(choice, dict)
                    or type(choice.get("index")) is not int
                    or choice["index"] != 0
                    or not isinstance(choice.get("delta"), dict)
                ):
                    raise ValueError("unexpected Muse choice")
                delta = choice["delta"]
                if delta.get("role") not in (None, "assistant") or any(
                    delta.get(k)
                    for k in (
                        "tool_calls",
                        "function_call",
                        "reasoning",
                        "reasoning_content",
                        "refusal",
                    )
                ):
                    raise ValueError("unexpected Muse response channel")
        return event, current

    def generate(self, run, current, *, observe_tokens=None):
        result = super().generate(run, current, observe_tokens=observe_tokens)
        # Check the assembled text too. A control sequence may span SSE frames.
        if self.profile is GLIMMER:
            if not result.strip():
                raise ValueError("empty Muse response")
            if "<|" in result or "\x00" in result:
                raise ValueError("unexpected Muse control sequence")
        return result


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
    if selected is GLIMMER:
        argv.extend(["--chat-template-content-format", "string"])
    return checked, argv


def _glimmer_engine():
    # The verifier normally runs with -S. Ask the exact isolated interpreter
    # that will serve the model, keeping site packages out of the verifier.
    try:
        installed = subprocess.check_output(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "from importlib.metadata import version; print(version('vllm'))",
            ],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return installed.strip() == GLIMMER_ENGINE.encode()


def launch():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--profile",
        type=model_argument,
        choices=tuple(PROFILES),
        default=DEFAULT_PROFILE.key,
        help="Local TP2 model (default: glimmer)",
    )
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
        selected = profile(args.profile)
        if args.serve_synthetic and selected is GLIMMER and not _glimmer_engine():
            parser.error(f"Glimmer requires the reviewed vLLM {GLIMMER_ENGINE}")
        verified, argv = prepare(args.weights, args.port, selected.key)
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
