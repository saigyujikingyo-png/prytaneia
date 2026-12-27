"""Separate low/medium trials with native Glimmer reasoning and no answer prefill.

Reuse only the frozen synthetic messages, schemas and graders. Never persist
reasoning or feed an inference result to a tool. Keep all failed attempts.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

from qa_glimmer import FORMATS, digest, request as verified, row_check
from qa_glimmer_codex import Meter
from qa_glimmer_monitor import get, watch
from qa_glimmer_pressure import _write, describe
from qa_glimmer_wire import (
    ALIAS,
    BUDGET,
    CHAT,
    MEDIUM_DIAGNOSTIC,
    EFFORT_PANELS as PANELS,
    request,
)
from qa_model_candidates import parse, require
from qa_model_regression import status, workloads


def output_limit(effort, medium_diagnostic):
    require(effort in ("low", "medium"), "unknown effort")
    require(
        type(medium_diagnostic) is bool
        and (not medium_diagnostic or effort == "medium"),
        "diagnostic requires medium",
    )
    return MEDIUM_DIAGNOSTIC if medium_diagnostic else BUDGET


def payload(record, schema, effort, *, medium_diagnostic=False):
    limit = output_limit(effort, medium_diagnostic)
    verified(record)
    body = dict(
        model=ALIAS,
        messages=record["messages"],
        temperature=0,
        stream=True,
        stream_options={"include_usage": True},
        max_completion_tokens=limit,
        chat_template_kwargs=dict(current_date="", reasoning_effort=effort),
    )
    if schema:
        body["response_format"] = FORMATS[schema]()
        require(digest(body["response_format"]) == schema, "schema drift")
    return body


def mark(row, case, seen):
    event, text = row["event"], row["text"]
    require(row["id"] == case[0]["id"], "wrong source")
    if event["state"] != "returned":
        require(text is None, "incomplete answer")
        return dict(status=event["state"])
    require(
        isinstance(text, str)
        and text
        and sha256(text.encode()).hexdigest() == event["answer_hash"],
        "answer mismatch",
    )
    return status(
        dict(
            state="returned",
            usage=dict(response_id_sha256=event["id"]),
            text_sha256=event["answer_hash"],
        ),
        text,
        case,
        seen,
    )


def review(rows, name, dataset, seen):
    cases, grade, width, schema = dataset
    require(len(rows) == len(cases) and width == 10, "incomplete panel")
    outcomes = [mark(r, c, seen) for r, c in zip(rows, cases, strict=True)]
    stats = describe(
        [
            dict(r["event"], exact=s["status"] == "exact")
            for r, s in zip(rows, outcomes, strict=True)
        ]
    )
    stats["states"] = dict(Counter(s["status"] for s in outcomes))
    stats["reasoning_reencoded"] = (
        sum(r["event"]["retokenized"]["reasoning"] for r in rows)
        if all("retokenized" in r["event"] for r in rows)
        else None
    )
    stats["verified_prompts"] = sum(
        r["event"].get("usage", {}).get("prompt") == r["planned"] for r in rows
    )
    for key in ("missed_conflict", "false_conflict", "filled_absent"):
        stats[key] = sum(s.get(key, False) for s in outcomes)
    if name in ("views", "clarified"):
        data = grade([dict(id=r["id"], text=r["text"]) for r in rows], cases)
        stats.update(
            draft_interference=data["same_team"],
            source_check=data["source_check"],
            spot_checks={str(i): outcomes[i - 1] for i in (31, 86)},
        )
    elif name == "capacity":
        stats["sheet_exceptions"] = [
            row_check(c, r["text"])
            for r, c, s in zip(rows, cases, outcomes, strict=True)
            if s["status"] != "exact"
        ]
    return stats


def collect(port, target, effort, tok, *, medium_diagnostic=False):
    limit = output_limit(effort, medium_diagnostic)
    # Original 384-token plans, claims and scores remain byte-compatible.
    label = {"diagnostic_max_completion_tokens": limit} if medium_diagnostic else {}
    listing = parse(get(port, "/v1/models"))["data"]
    require(
        len(listing) == 1
        and listing[0]["id"] == ALIAS
        and listing[0]["max_model_len"] == 8192,
        "wrong test service",
    )
    target.mkdir(mode=0o700)
    data = workloads()
    seen = set()
    for name in PANELS:
        cases, _, width, schema = data[name]
        root = target / name
        root.mkdir(mode=0o700)
        plan = []
        for record, _, _ in cases:
            body = payload(record, schema, effort, medium_diagnostic=medium_diagnostic)
            text = tok.apply_chat_template(
                body["messages"],
                tokenize=False,
                add_generation_prompt=True,
                **body["chat_template_kwargs"],
            )
            tokens = len(tok.encode(text, add_special_tokens=False))
            require(0 < tokens <= 8192 - limit, "prompt overflow")
            plan.append((record["id"], tokens, body))
        _write(
            root / "plan.json",
            dict(
                effort=effort,
                schema=schema,
                **label,
                cases=[
                    dict(id=key, planned=n, payload=digest(body))
                    for key, n, body in plan
                ],
            ),
        )

        def run(item):
            key, n, body = item
            event, text, call = request(
                port,
                CHAT,
                body,
                timeout=240,
                tokenizer=tok,
                medium_diagnostic=medium_diagnostic,
            )
            require(call is None, "unrequested tool")
            return dict(id=key, planned=n, event=event, text=text)

        rows = []
        with (
            watch(port, root) as monitor,
            ThreadPoolExecutor(max_workers=width) as pool,
        ):
            for i in range(0, len(plan), width):
                batch = plan[i : i + width]
                _write(root / f"wave-{i}-intent.json", [key for key, _, _ in batch])
                outputs = list(pool.map(run, batch))
                _write(root / f"wave-{i}-results.json", outputs)
                rows.extend(outputs)
                require(
                    monitor[-1].get("num_preemptions_total", 0)
                    == monitor[0].get("num_preemptions_total", 0),
                    "preempted",
                )
                if not any(
                    r["event"]["state"] in ("returned", "truncated") for r in outputs
                ):
                    break
        if len(rows) != len(cases):
            _write(
                root / "incomplete.json", dict(attempted=len(rows), planned=len(cases))
            )
            print(name, "stopped after unavailable wave", len(rows), flush=True)
            continue
        stats = review(rows, name, data[name], seen)
        _write(root / "summary.json", stats)
        print(name, stats["states"], stats["verified_prompts"], flush=True)
    complete = all((target / k / "summary.json").exists() for k in PANELS)
    _write(
        target / "result.json",
        dict(complete=complete, effort=effort, panels=PANELS, **label),
    )
    return complete


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--metadata", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--port", type=int, required=True)
    cli.add_argument("--effort", choices=("low", "medium"), required=True)
    cli.add_argument(
        "--medium-diagnostic",
        action="store_true",
        help="Separate tool-free medium run at 1536 tokens. Do not pool with the fixed 384-token baseline.",
    )
    args = cli.parse_args()
    require(
        collect(
            args.port,
            args.out,
            args.effort,
            Meter(args.metadata).tokenizer,
            medium_diagnostic=args.medium_diagnostic,
        ),
        "incomplete trial",
    )
