"""Compare the pinned, loopback-only Glimmer profile to archived synthetic Gemma runs."""

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from hashlib import sha256
import os
from pathlib import Path
import time

from central import encode
from inference import messages
from office_models import GLIMMER, ProfileChat
from qa_model_candidates import ROOT, parse, require
from qa_model_loopback import (
    comparison_format,
    extraction_schema,
    measure_one,
    options_format,
)
from qa_tp2_results import distribution
from qa_model_regression import BASE, compare, paired, pinned, status, workloads


TEMPLATE = ROOT / "benchmarks/glimmer-template.json"
TEMPLATE_SHA256 = "1bcc3772d3d7313d910cf62a1c95a75bc2a32dc88f305c11607d4e7885e3e783"


def digest(data):
    return sha256(encode(data).encode()).hexdigest()


FORMATS = {
    digest(fn()): fn for fn in (comparison_format, extraction_schema, options_format)
}


def request(record):
    """Use only the original question and evidence. Targets never enter the prompt."""
    view = parse(record["messages"][1]["content"])
    run = dict(
        subject=view["case"],
        owner=view["desk"],
        topics=view["requested_topics"],
        question=view["question"],
        facts=view["team_facts"] + view["private_facts"],
    )
    require(
        digest(messages(run)) == record["id"] == digest(record["messages"]),
        "prompt drift",
    )
    return run


def adapter(schema):
    """Preserve each panel's output constraint, and use Glimmer's own final channel."""
    output = FORMATS[schema] if schema else None

    class Trial(ProfileChat):
        def __init__(self, base, checkpoint, *, qwen_no_thinking, on_first_text):
            require(checkpoint == GLIMMER.served, "wrong checkpoint")
            super().__init__(base, GLIMMER.key)
            self.on_first_text = on_first_text

        def _request_body(self, run, measure):
            body = super()._request_body(run, measure)
            if output:
                body["response_format"] = output()
            return body

    return Trial


def plan():
    # The two-slot long-sheet trial queues ten requests at a time.
    for name, (cases, _, width, schema) in workloads().items():
        size = 10 if name == "two" else width
        for offset in range(0, len(cases), size):
            batch = cases[offset : offset + size]
            yield (
                dict(
                    panel=name,
                    model=GLIMMER.served,
                    offset=offset,
                    width=width,
                    schema_sha256=schema,
                    ids=[r["id"] for r, _, _ in batch],
                ),
                batch,
            )


def collect(port, path, *, scheduler=False):
    """One attempt per panel and prompt. Never re-open a partial receipt for append."""
    require(type(port) is int and 0 < port < 65536, "invalid port")
    path.mkdir(mode=0o700)
    with ExitStack() as sessions, (path / "receipts.jsonl").open("x") as out:

        def record(value):
            print(encode(value), file=out, flush=True)
            os.fsync(out.fileno())

        for wave, batch in plan():
            if scheduler and wave["offset"] == 0:
                from qa_glimmer_monitor import watch

                sessions.close()
                dest = path / wave["panel"]
                dest.mkdir(mode=0o700)
                metrics = sessions.enter_context(watch(port, dest))
            if scheduler:
                name = "num_preemptions_total"
                require(
                    metrics[-1].get(name, 0) - metrics[0].get(name, 0) < 2,
                    "repeated preemption",
                )
            runs = [(r["id"], request(r)) for r, _, _ in batch]
            record(wave)
            with ThreadPoolExecutor(max_workers=wave["width"]) as clients:
                started = time.monotonic_ns()
                factory = adapter(wave["schema_sha256"])
                results = [
                    clients.submit(
                        measure_one,
                        key,
                        run,
                        port,
                        GLIMMER.served,
                        started,
                        True,
                        factory,
                    )
                    for key, run in runs
                ]
                rows = [f.result() for f in results]
            for event, answer in rows:
                record(dict(event=event, answer=answer))
            # Do not generate a queue of failures when the model goes offline.
            require(
                any(evt["state"] != "unknown" for evt, _ in rows), "wave unavailable"
            )
    return sha256((path / "receipts.jsonl").read_bytes()).hexdigest()


def timing(events):
    """Separate queue time from time to first text. Never count a lost stream as a fast answer."""
    completed = []
    for event in events:
        wait, elapsed, first = (
            event[k] for k in ("client_wait_ns", "elapsed_ns", "first_content_ns")
        )
        require(
            type(wait) is int
            and wait >= 0
            and type(elapsed) is int
            and elapsed > 0
            and (first is None or (type(first) is int and 0 <= first <= elapsed)),
            "invalid timing",
        )
        if event["state"] == "unknown":
            continue
        usage = event["usage"]
        count = usage["completion_tokens"]
        prompt = usage["prompt_tokens"]
        require(
            type(count) is int
            and 0 < count <= 384
            and type(prompt) is int
            and 0 < prompt <= 8192 - 384,
            "invalid token count",
        )
        if event["state"] == "returned":
            require(first is not None, "no first text")
            completed.append(event)
    return dict(
        queue_ns=distribution(x["client_wait_ns"] for x in completed),
        first_text_ns=distribution(x["first_content_ns"] for x in completed),
        elapsed_ns=distribution(x["elapsed_ns"] for x in completed),
        queued_to_end_ns=distribution(
            x["elapsed_ns"] + x["client_wait_ns"] for x in completed
        ),
        output_tokens=distribution(x["usage"]["completion_tokens"] for x in completed),
    )


def row_check(case, answer):
    """Locate an absent, invented or adjacent synthetic row. No inferred corrections."""
    record, expected, wanted = case
    require(type(wanted) is int, "not a sheet")
    (source,) = request(record)["facts"]
    rows = source["text"].splitlines()
    require(
        len(rows) == 320 and rows[wanted].split()[4] == expected,
        "sheet target mismatch",
    )
    if answer is None:
        return dict(requested=wanted, status="unavailable")
    hits = [n for n, row in enumerate(rows) if row.split()[4] == answer.strip()]
    if len(hits) != 1:
        return dict(requested=wanted, status="ambiguous" if hits else "not_on_sheet")
    (found,) = hits
    return dict(
        requested=wanted,
        returned=found,
        status="matched" if wanted == found else "wrong_row",
    )


def score(path, pin):
    """Verify every join before grading. The baseline archive stays immutable."""
    require(path.stat().st_size <= 64 << 20, "oversized receipt")
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == pin, "unexpected receipt digest")
    template = parse(pinned(TEMPLATE, TEMPLATE_SHA256))
    require(template["profile"] == GLIMMER.served, "different tokenizer release")
    manifest, baseline = compare()
    previous = iter(map(parse, baseline.splitlines()))
    records = iter(map(parse, raw.splitlines()))
    used, groups, lines, inputs = set(), {}, [], {}
    events = defaultdict(list)
    subset = defaultdict(list)
    mismatches = defaultdict(list)
    for wave, batch in plan():
        require(next(records, None) == wave, "unexpected trial wave")
        name = wave["panel"]
        for i, case in enumerate(batch, wave["offset"] + 1):
            row = next(previous)
            receipt = next(records, None)
            require(isinstance(receipt, dict), "missing trial receipt")
            event = receipt["event"]
            require(
                (row["panel"], row["ordinal"], row["id"]) == (name, i, case[0]["id"])
                and event["id"] == row["id"],
                "unmatched answer",
            )
            candidate = status(event, receipt["answer"], case, used)
            events[name].append(event)
            if name in ("two", "capacity"):
                check = row_check(case, receipt["answer"])
                if check["status"] != "matched":
                    mismatches[name].append(dict(ordinal=i, **check))
            if name in ("views", "clarified"):
                subset[name].append(dict(id=row["id"], text=receipt["answer"]))
            if event["state"] != "unknown":
                usage = event["usage"]
                inputs.setdefault(name, []).append(
                    [row["id"], usage["prompt_tokens"], usage["prompt_ids_sha256"]]
                )
            row["answers"] = {BASE: row["answers"][BASE], GLIMMER.key: candidate}
            groups.setdefault(name, []).append(row)
            lines.append(encode(row) + "\n")
    require(list(records) == [] and list(previous) == [], "extra rows")
    data = "".join(lines).encode()
    summary = {}
    for name, rows in groups.items():
        pair = paired(rows, GLIMMER.key)
        observed = inputs.get(name, [])
        pair["prompt_tokens_verified"] = len(observed) == len(rows)
        if pair["prompt_tokens_verified"]:
            require(
                digest(observed) == template["panels"][name]["sha256"],
                "unexpected rendered prompts",
            )
        for key in (BASE, GLIMMER.key):
            pair[key] = dict(Counter(r["answers"][key]["status"] for r in rows))
        pair["returned"] = timing(events[name])
        if name in ("two", "capacity"):
            pair["sheet_exceptions"] = mismatches[name]
        if name in subset:
            cases, grade, _, _ = workloads()[name]
            result = grade(subset[name], cases)
            pair["draft_interference"] = result["same_team"]
            pair["source_check"] = result["source_check"]
            pair["missing_supply"] = {
                "requests": sum("supply" in r["missing"] for r in rows),
                "filled": sum(
                    r["answers"][GLIMMER.key].get("filled_absent", False) for r in rows
                ),
            }
            pair["spot_checks"] = {
                str(i): rows[i - 1]["answers"][GLIMMER.key] for i in (31, 86)
            }
        summary[name] = pair
    return dict(
        model=GLIMMER.served,
        synthetic=True,
        baseline_rows_sha256=manifest["rows_sha256"],
        receipts_sha256=pin,
        rows=len(lines),
        all_inputs_verified=all(
            info["prompt_tokens_verified"] for info in summary.values()
        ),
        rows_sha256=sha256(data).hexdigest(),
        panels=summary,
    ), data


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = cli.add_subparsers(dest="action", required=True)
    fetch = sub.add_parser("collect")
    fetch.add_argument("--port", type=int, required=True)
    fetch.add_argument("--out", type=Path, required=True)
    fetch.add_argument("--scheduler", action="store_true")
    report = sub.add_parser("score")
    report.add_argument("--receipts", type=Path, required=True)
    report.add_argument("--sha256", required=True)
    report.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    if args.action == "collect":
        print(collect(args.port, args.out, scheduler=args.scheduler))
    else:
        result, content = score(args.receipts, args.sha256)
        args.out.mkdir(mode=0o700)
        (args.out / "summary.json").write_text(encode(result) + "\n")
        (args.out / "rows.jsonl").write_bytes(content)
