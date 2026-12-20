"""Optional synthetic loopback runner for an already authorized server. No automatic retry."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
import json
import os
from pathlib import Path
import time

from central import encode
from inference import LocalChat, messages
from qa_model_candidates import SOURCES, ROOT, parse, require


SAMPLE = ROOT / "docs/prytaneia/model-token-samples.json"
WIDTHS = (1, 4, 8, 10)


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


def measure_one(key, run, port, checkpoint, queued_ns):
    """One connection per prompt. A failed stream never becomes an answer."""
    first = None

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
    started = time.monotonic_ns()
    answer = None
    try:
        answer = adapter.generate(run, lambda: True)
    except Exception as error:
        finished = time.monotonic_ns()
        fields = dict(state="unknown", error=type(error).__name__)
    else:
        finished = time.monotonic_ns()
        fields = dict(state="returned", text_sha256=sha256(answer.encode()).hexdigest())
    event = dict(
        **fields,
        id=key,
        client_wait_ns=started - queued_ns,
        elapsed_ns=finished - started,
        first_content_ns=first - started if first is not None else None,
    )
    return event, answer


def wave_stats(rows):
    # Observed client call overlap, independent of the server's scheduling.
    signals = []
    for r in rows:
        start = r["client_wait_ns"]
        signals.extend([(start, 1), (start + r["elapsed_ns"], -1)])
    active = peak = 0
    for _, delta in sorted(signals):
        active += delta
        peak = max(peak, active)
    return dict(
        requests=len(rows),
        peak_calls=peak,
        last_call_ns=max(at for at, _ in signals),
        unknown=sum(row["state"] == "unknown" for row in rows),
    )


def collect(prompts, checkpoint, port, out, *, concurrency=1):
    require(
        type(concurrency) is int and concurrency in WIDTHS, "unsupported client width"
    )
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
    out.mkdir(mode=0o700, exist_ok=False)
    waves = []
    with (
        (out / "attempts.jsonl").open("x", encoding="utf-8") as journal,
        ThreadPoolExecutor(max_workers=concurrency) as clients,
    ):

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
            concurrency=concurrency,
        )
        for start in range(0, len(requests), concurrency):
            batch = requests[start : start + concurrency]
            wave = len(waves) + 1
            # All intents are durable before the first submission of the wave.
            queued = time.monotonic_ns()
            for key, _ in batch:
                log(state="intent", id=key, wave=wave)
            futures = [
                clients.submit(measure_one, key, run, port, checkpoint, queued)
                for key, run in batch
            ]
            results = {}
            samples = []
            for future in as_completed(futures):
                event, answer = future.result()
                log(wave=wave, **event)
                results[event["id"]] = answer
                samples.append(event)
            # Preserve public panel order, regardless of reply order. Drain peers
            # of a failed call but never advance to another wave or retry.
            envelope["rows"].extend(dict(id=k, text=results[k]) for k, _ in batch)
            waves.append(dict(wave=wave, **wave_stats(samples)))
            if waves[-1]["unknown"]:
                break
    with (out / "returns.json").open("x", encoding="utf-8") as f:
        json.dump(envelope, f, ensure_ascii=False, allow_nan=False)
        f.write("\n")
    complete = len(envelope["rows"]) == len(requests) and not any(
        w["unknown"] for w in waves
    )
    with (out / "waves.json").open("x", encoding="utf-8") as f:
        json.dump(
            dict(
                requests_sha256=digest,
                concurrency=concurrency,
                complete=complete,
                not_started=len(requests) - len(envelope["rows"]),
                waves=waves,
            ),
            f,
            sort_keys=True,
            indent=2,
        )
        f.write("\n")
    return complete


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompts", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--concurrency", choices=WIDTHS, type=int, default=1)
    args = parser.parse_args()
    if not collect(
        args.prompts, args.checkpoint, args.port, args.out, concurrency=args.concurrency
    ):
        raise SystemExit(
            "Stopped after the first incomplete wave. Preserve the private output directory."
        )
