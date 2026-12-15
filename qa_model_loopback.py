"""Optional synthetic loopback runner for an already authorized server. No automatic retry."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import time

from central import encode
from inference import LocalChat, messages
from qa_model_candidates import SOURCES, ROOT, parse, require


SAMPLE = ROOT / "docs/prytaneia/model-token-samples.json"


def read_prompts(path):
    # Only the complete published answer-free synthetic panel is accepted.
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    require(
        digest == parse(SAMPLE.read_bytes())["request_sha256"], "unexpected requests"
    )
    runs = []
    for line in raw.splitlines():
        row = parse(line)
        chat = row["messages"]
        require(sha256(encode(chat).encode()).hexdigest() == row["id"], "prompt ID")
        view = parse(chat[1]["content"])
        run = dict(
            subject=view["case"],
            owner=view["desk"],
            topics=view["requested_topics"],
            question=view["question"],
            facts=view["team_facts"] + view["private_facts"],
        )
        require(messages(run) == chat, "Office rendering changed")
        runs.append((row["id"], run))
    require(len({i for i, _ in runs}) == len(runs) == 192, "prompt count")
    return digest, runs


def collect(prompts, checkpoint, port, out):
    digest, requests = read_prompts(prompts)
    sources = parse(SOURCES.read_bytes())
    require(checkpoint in sources, "unknown checkpoint")
    require(type(port) is int and 1 <= port <= 65535, "invalid loopback port")
    envelope = dict(
        checkpoint=checkpoint,
        revision=sources[checkpoint]["revision"],
        requests_sha256=digest,
        rows=[],
    )

    def on_content(_, part):
        nonlocal first
        if first is None:
            first = time.monotonic_ns()

    # LocalChat's historical option emits only enable_thinking=False.
    adapter = LocalChat(
        f"http://127.0.0.1:{port}/v1",
        checkpoint,
        qwen_no_thinking=True,
        on_first_text=on_content,
    )
    out.mkdir(mode=0o700, exist_ok=False)
    with (out / "attempts.jsonl").open("x") as journal:

        def log(**event):
            journal.write(encode(event) + "\n")
            journal.flush()
            os.fsync(journal.fileno())

        log(
            state="declared",
            checkpoint=checkpoint,
            revision=envelope["revision"],
            requests_sha256=digest,
            port=port,
            enable_thinking=False,
        )
        for key, run in requests:
            log(state="intent", id=key)
            first = None
            start = time.monotonic_ns()
            try:
                text = adapter.generate(run, lambda: True)
            except Exception as error:
                # The local process may have seen the request. Do not retry or
                # promote partial deltas into a returned answer.
                log(
                    state="unknown",
                    id=key,
                    error=type(error).__name__,
                    elapsed_ns=time.monotonic_ns() - start,
                )
                envelope["rows"].append(dict(id=key, text=None))
                break
            log(
                state="returned",
                id=key,
                elapsed_ns=time.monotonic_ns() - start,
                first_content_ns=first - start if first is not None else None,
                text_sha256=sha256(text.encode()).hexdigest(),
            )
            envelope["rows"].append(dict(id=key, text=text))
    with (out / "returns.json").open("x") as f:
        json.dump(envelope, f, ensure_ascii=False, allow_nan=False)
        f.write("\n")
    return len(envelope["rows"]) == len(requests) and all(
        row["text"] is not None for row in envelope["rows"]
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompts", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not collect(args.prompts, args.checkpoint, args.port, args.out):
        raise SystemExit(
            "Stopped at the first missing completion. Preserve the private output directory."
        )
