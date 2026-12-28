"""Real-token boundary preflight for host-constructed synthetic requests only."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


def measure(tok, body):
    import copy
    import secrets
    from office_apc import digest
    from inference import data_json

    def render(packet):
        return tok.apply_chat_template(
            packet["messages"],
            tokenize=False,
            add_generation_prompt=False,
            continue_final_message=True,
            **packet["chat_template_kwargs"],
        )

    def encode(text):
        return tok.encode(text, add_special_tokens=False)

    # Render the complete chat twice. No part of the question can participate
    # in the reference render. Never count a token crossing the boundary.
    untainted = copy.deepcopy(body)
    user = untainted["messages"][1]
    raw = user["content"]
    view = json.loads(raw)
    if (
        user["role"] != "user"
        or "available" in view
        or "calculation" in view
        or list(view)
        not in (
            ["question", "requested_topics", "evidence"],
            ["question", "requested_topics", "evidence", "numbers"],
            ["evidence", "requested_topics", "question"],
            ["evidence", "requested_topics", "numbers", "question"],
        )
        or data_json(view) != raw
    ):
        raise ValueError("unsupported phase or unstable encoding")
    sentinel = "Q" + secrets.token_hex(24)
    view["question"] = sentinel
    user["content"] = data_json(view)
    prefix, sep, tail = render(untainted).partition(sentinel)
    full = render(body)
    if not sep or sentinel in tail or not full.startswith(prefix):
        raise ValueError("question altered the trusted prefix")
    # Tokenize the complete prefix render independently and require exact
    # tokens AND exact bytes before the private suffix.
    actual = encode(full)
    allowed = encode(prefix)
    stop = 0
    for a, b in zip(actual[:-1], allowed):
        if a != b:
            break
        stop += 1
    if not stop or not prefix.startswith(
        tok.decode(
            actual[:stop], skip_special_tokens=False, clean_up_tokenization_spaces=False
        )
    ):
        raise ValueError("non-reversible shared tokens")
    start = copy.deepcopy(body)
    start["messages"][1]["content"] = sentinel
    header = render(start).partition(sentinel)[0]
    if not full.startswith(header):
        raise ValueError("unstable system template")
    system = 0
    for a, b in zip(actual[:stop], encode(header)):
        if a != b:
            break
        system += 1
    return dict(
        full=digest(actual),
        length=len(actual),
        public_end=stop,
        diagnostics=dict(system=system, ids=actual),
    )


def precompute(weights, checked, bodies, *, diagnostics=None):
    """Tokenization lives in a CPU child. Bind each proof to the exact request."""
    from office_apc import digest
    from office_apc_public import TokenProof
    from qa_apc_probe import profile

    indexed = {digest(packet): packet for packet in bodies}
    raw = json.dumps(list(indexed.values())).encode()
    child = subprocess.run(
        [
            sys.executable,
            "-IB",
            str(Path(__file__).resolve()),
            str(weights),
            str(Path(sys.modules["office_models"].__file__).resolve().parent),
        ],
        input=raw,
        capture_output=True,
        timeout=180,
        env={
            **os.environ,
            "CUDA_VISIBLE_DEVICES": "",
            "HF_HUB_OFFLINE": "1",
            "TOKENIZERS_PARALLELISM": "false",
        },
    )
    if child.returncode:
        last = child.stderr.splitlines()[-1].split(b":")[0] if child.stderr else b""
        raise ValueError(("offline tokenizer failed", last[:42]))
    rows = json.loads(child.stdout)
    verified = {}
    for key, row in zip(indexed, rows, strict=True):
        extra = row.pop("diagnostics")
        verified[key] = TokenProof(**row)
        if diagnostics is not None:
            diagnostics[key] = dict(**extra, **row)

    def prepared(wire, expected):
        if (
            expected != profile(checked, expected.adapter)
            or digest(wire) not in verified
        ):
            raise PermissionError("no matching prepared prompt")
        return verified[digest(wire)]

    return prepared


if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parent), sys.argv[2]]
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(
        sys.argv[1], local_files_only=True, trust_remote_code=False
    )
    print(json.dumps([measure(tokenizer, p) for p in json.load(sys.stdin)]))
