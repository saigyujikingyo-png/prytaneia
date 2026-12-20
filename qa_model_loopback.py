"""Optional synthetic loopback runner for an already authorized server. No automatic retry."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import sha256
import json
import os
from pathlib import Path
import time

from central import encode
from inference import IncompleteAnswer, LocalChat, messages
from qa_model_candidates import ROOT, checkpoint_revision, parse, require


SAMPLE = ROOT / "docs/prytaneia/model-token-samples.json"
WIDTHS = (1, 4, 8, 10)


NOTES_SHA256 = "6e2ad5e70958fd8b0e15e05d7496f98b0a94741c366a064477b918804f871a9d"


def read_prompts(path, panel="comparisons"):
    # Only a complete, pinned, answer-free synthetic panel is accepted.
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    panels = {
        "notes": (NOTES_SHA256, 72),
        "clarified": (
            "891dcb0e27960f03fc818eb3fa60144c8a5e48603ef07715fc76985c0b4d6772",
            216,
        ),
        "views": (
            "b8dfcf9d00f5e5481057fa0d7e0b3c3d551e6830dd325da5def41ba999eb708b",
            216,
        ),
        "options": (
            "99c622b661de75c8238b4b665d2b9bee9ae3e25a24315b0148c683a814ae3037",
            72,
        ),
        "comparisons": (parse(SAMPLE.read_bytes())["request_sha256"], 192),
    }
    require(panel in panels, "invalid panel")
    pin, count = panels[panel]
    require(digest == pin, "unexpected requests")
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
    require(len({i for i, _ in runs}) == len(runs) == count, "prompt count")
    return digest, runs


class TokenStats:
    """Retain aggregate usage and an input fingerprint, never full prompt tokens."""

    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        self.prompt_sha256 = None
        self.prompt_count = self.completion_count = None
        self.request_id = None

    def observe(self, model, response_id, ids, usage):
        require(model == self.checkpoint, "unexpected served model")
        require(type(response_id) is str and 0 < len(response_id) <= 256, "response ID")
        response_id = sha256(response_id.encode()).hexdigest()
        if self.request_id is None:
            self.request_id = response_id
        require(response_id == self.request_id, "mixed streams")
        if ids is not None:
            require(
                self.prompt_sha256 is None
                and type(ids) is list
                and ids
                and all(type(i) is int and 0 <= i < 2**31 for i in ids),
                "bad prompt tokens",
            )
            self.prompt_sha256 = sha256(encode(ids).encode()).hexdigest()
            self.prompt_count = len(ids)
        if usage is not None:
            require(
                self.completion_count is None
                and type(usage) is dict
                and self.prompt_count is not None
                and type(usage.get("prompt_tokens")) is int
                and usage["prompt_tokens"] == self.prompt_count
                and type(usage.get("completion_tokens")) is int
                and 0 < usage["completion_tokens"] <= 384
                and type(usage.get("total_tokens")) is int
                and usage["total_tokens"]
                == self.prompt_count + usage["completion_tokens"],
                "invalid usage",
            )
            self.completion_count = usage["completion_tokens"]

    def receipt(self):
        require(self.completion_count is not None, "missing server usage")
        return dict(
            response_id_sha256=self.request_id,
            prompt_ids_sha256=self.prompt_sha256,
            prompt_tokens=self.prompt_count,
            completion_tokens=self.completion_count,
        )


def extraction_schema():
    pair = dict(
        type="array",
        prefixItems=[dict(type="integer"), dict(type="string")],
        minItems=2,
        maxItems=2,
        items=False,
    )
    value = dict(anyOf=[dict(type="null"), pair])
    schema = dict(
        type="object",
        properties=dict(need=value, supply=value),
        required=["need", "supply"],
        additionalProperties=False,
    )
    return dict(
        type="json_schema",
        json_schema=dict(name="note_fields", schema=schema, strict=True),
    )


SCHEMA_SHA256 = sha256(encode(extraction_schema()).encode()).hexdigest()


def comparison_format():
    """Output shape only. No per-order values, source IDs or rules for correctness."""
    schema = dict(
        type="object",
        properties=dict(
            action=dict(
                type="string", enum=["coordinate", "none", "wait", "check_inputs"]
            ),
            evidence=dict(type="array", items=dict(type="integer"), maxItems=2),
            gap=dict(anyOf=[dict(type="null"), dict(type="string")]),
        ),
        required=["action", "evidence", "gap"],
        additionalProperties=False,
    )
    return dict(
        type="json_schema", json_schema=dict(name="compare", schema=schema, strict=True)
    )


COMPARISON_SHA256 = sha256(encode(comparison_format()).encode()).hexdigest()


def options_format():
    """Require two integer positions. No valid indices or per-prompt choices."""
    schema = dict(type="array", items=dict(type="integer"), minItems=2, maxItems=2)
    return dict(
        type="json_schema", json_schema=dict(name="choices", schema=schema, strict=True)
    )


OPTIONS_SHA256 = sha256(encode(options_format()).encode()).hexdigest()


class StructuredNotes(LocalChat):
    """Constrain shape only for a separate synthetic arm, never choose field values."""

    output_format = staticmethod(extraction_schema)

    def _request_body(self, run, measure):
        body = super()._request_body(run, measure)
        body["response_format"] = self.output_format()
        return body


class StructuredComparison(StructuredNotes):
    output_format = staticmethod(comparison_format)


class StructuredOptions(StructuredNotes):
    output_format = staticmethod(options_format)


def measure_one(
    key, run, port, checkpoint, queued_ns, measure_tokens=False, adapter_class=LocalChat
):
    """One connection per prompt. A failed stream never becomes an answer."""
    first = None

    def on_content(_, part):
        nonlocal first
        if first is None:
            first = time.monotonic_ns()

    # LocalChat's historical option emits only enable_thinking=False.
    adapter = adapter_class(
        f"http://127.0.0.1:{port}/v1",
        checkpoint,
        qwen_no_thinking=True,
        on_first_text=on_content,
    )
    stats = TokenStats(checkpoint) if measure_tokens else None
    started = time.monotonic_ns()
    answer = None
    try:
        candidate = adapter.generate(
            run, lambda: True, observe_tokens=stats.observe if stats else None
        )
        metadata = stats.receipt() if stats else None
        answer = candidate
    except Exception as error:
        finished = time.monotonic_ns()
        fields = dict(state="unknown", error=type(error).__name__)
        # A final stop without text and a truncated completion both fail grading.
        # Only a bound terminal usage receipt can separate these from transport loss.
        if (
            isinstance(error, IncompleteAnswer)
            and stats
            and stats.completion_count is not None
            and error.reason in ("stop", "length")
        ):
            fields = dict(state="no_answer", reason=error.reason, usage=stats.receipt())
    else:
        finished = time.monotonic_ns()
        fields = dict(state="returned", text_sha256=sha256(answer.encode()).hexdigest())
        if metadata is not None:
            fields["usage"] = metadata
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


def completed_prefix(path, expected, keys, checkpoint, width, digest):
    """Return the next unissued offset. Never retry any intent, even an unknown one."""
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected, "prior journal hash")
    rows = list(map(parse, raw.splitlines()))
    declaration = rows[0]
    require(
        declaration.get("state") == "declared"
        and declaration["checkpoint"] == checkpoint
        and declaration["revision"] == checkpoint_revision(checkpoint)
        and declaration["concurrency"] == width
        and declaration["requests_sha256"] == digest
        and declaration.get("measure_tokens") is True
        and declaration["enable_thinking"] is False
        and "prior_sha256" not in declaration
        and "schema_sha256" not in declaration,
        "prior run",
    )
    entries = rows[1:]
    require(
        0 < len(entries) < len(keys) * 2 and len(entries) % (2 * width) == 0,
        "partial or full prior wave",
    )
    for start in range(0, len(entries), width * 2):
        wave = start // (2 * width) + 1
        batch = keys[start // 2 : start // 2 + width]
        require(
            entries[start : start + width]
            == [dict(state="intent", id=k, wave=wave) for k in batch],
            "prior intents",
        )
        terminal = entries[start + width : start + 2 * width]
        require(
            {t["id"] for t in terminal} == set(batch)
            and all(
                t["wave"] == wave and t["state"] in ("returned", "unknown", "no_answer")
                for t in terminal
            ),
            "prior terminals",
        )
        require(
            any(t["state"] == "unknown" for t in terminal)
            == (start + 2 * width == len(entries)),
            "prior stop",
        )
    return len(entries) // 2


def collect(
    prompts,
    checkpoint,
    port,
    out,
    *,
    concurrency=1,
    measure_tokens=False,
    prior_log=None,
    prior_sha256=None,
    panel="comparisons",
    notes_schema=False,
    comparison_schema=False,
    options_schema=False,
):
    require(
        type(concurrency) is int and concurrency in WIDTHS, "unsupported client width"
    )
    require(
        not notes_schema
        or (
            panel in ("notes", "views", "clarified")
            and measure_tokens
            and prior_log is None
        ),
        "separate measured notes arm required",
    )
    require(
        not comparison_schema
        or (
            panel == "comparisons"
            and measure_tokens
            and prior_log is None
            and concurrency == 10
        ),
        "separate measured comparison required",
    )
    require(
        panel not in ("views", "clarified") or (notes_schema and concurrency == 10),
        "paired view arm",
    )
    require(
        not options_schema
        or (
            panel == "options"
            and measure_tokens
            and prior_log is None
            and concurrency == 10
        ),
        "separate measured options required",
    )
    if notes_schema:
        adapter, schema = StructuredNotes, SCHEMA_SHA256
    elif comparison_schema:
        adapter, schema = StructuredComparison, COMPARISON_SHA256
    elif options_schema:
        adapter, schema = StructuredOptions, OPTIONS_SHA256
    else:
        adapter, schema = LocalChat, None
    digest, requests = read_prompts(prompts, panel)
    revision = checkpoint_revision(checkpoint)
    require(type(port) is int and 1 <= port <= 65535, "invalid loopback port")
    envelope = dict(
        checkpoint=checkpoint,
        revision=revision,
        requests_sha256=digest,
        rows=[],
    )
    offset = 0
    if prior_log is not None or prior_sha256 is not None:
        require(
            measure_tokens and prior_log is not None and prior_sha256 is not None,
            "prior measurement",
        )
        offset = completed_prefix(
            prior_log,
            prior_sha256,
            [k for k, _ in requests],
            checkpoint,
            concurrency,
            digest,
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
            **({"measure_tokens": True} if measure_tokens else {}),
            **({"schema_sha256": schema} if schema is not None else {}),
            **({"prior_sha256": prior_sha256, "offset": offset} if offset else {}),
            concurrency=concurrency,
        )
        for start in range(offset, len(requests), concurrency):
            batch = requests[start : start + concurrency]
            wave = start // concurrency + 1
            # All intents are durable before the first submission of the wave.
            queued = time.monotonic_ns()
            for key, _ in batch:
                log(state="intent", id=key, wave=wave)
            futures = [
                clients.submit(
                    measure_one,
                    key,
                    run,
                    port,
                    checkpoint,
                    queued,
                    measure_tokens,
                    adapter,
                )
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
            # of an unknown call and stop. A terminal no-answer is kept as null.
            envelope["rows"].extend(dict(id=k, text=results[k]) for k, _ in batch)
            waves.append(dict(wave=wave, **wave_stats(samples)))
            if waves[-1]["unknown"]:
                break
    with (out / "returns.json").open("x", encoding="utf-8") as f:
        json.dump(envelope, f, ensure_ascii=False, allow_nan=False)
        f.write("\n")
    not_started = len(requests) - offset - len(envelope["rows"])
    complete = not_started == 0 and all(r["text"] is not None for r in envelope["rows"])
    with (out / "waves.json").open("x", encoding="utf-8") as f:
        json.dump(
            dict(
                requests_sha256=digest,
                concurrency=concurrency,
                complete=complete,
                not_started=not_started,
                **({"prior_sha256": prior_sha256, "offset": offset} if offset else {}),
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
    parser.add_argument(
        "--panel",
        choices=("comparisons", "notes", "options", "views", "clarified"),
        default="comparisons",
    )
    parser.add_argument("--prompts", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--concurrency", choices=WIDTHS, type=int, default=1)
    parser.add_argument(
        "--measure-tokens",
        action="store_true",
        help="Require vLLM prompt IDs and usage on every complete stream",
    )
    parser.add_argument(
        "--prior-log", type=Path, help="Closed journal of attempted leading waves"
    )
    parser.add_argument("--prior-sha256")
    parser.add_argument("--notes-schema", action="store_true")
    parser.add_argument("--comparison-schema", action="store_true")
    parser.add_argument("--options-schema", action="store_true")
    args = parser.parse_args()
    if not collect(
        args.prompts,
        args.checkpoint,
        args.port,
        args.out,
        concurrency=args.concurrency,
        measure_tokens=args.measure_tokens,
        panel=args.panel,
        notes_schema=args.notes_schema,
        comparison_schema=args.comparison_schema,
        options_schema=args.options_schema,
        prior_log=args.prior_log,
        prior_sha256=args.prior_sha256,
    ):
        raise SystemExit(
            "Missing answers. Preserve the journal and never repeat an attempted prompt."
        )
