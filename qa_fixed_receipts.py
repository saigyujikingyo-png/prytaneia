"""Offline check of a whole synthetic QA run, not a source of business facts.

Checks consistency and coverage against these local cases, including the request
boundaries. A plain receipt log is not attestation of the machine or the model.
"""

from dataclasses import asdict
from hashlib import sha256
import json
import math
from pathlib import Path
import statistics
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_codex_runtime import CODEX_SHA256
from office_fixed import TEXT_TASKS
from office_fixed_codex import Recommendation
from office_fixed_review import preview
from office_models import GLIMMER, _unique
from qa_fixed import FixedGlimmer
from qa_fixed_followup import suite
from qa_model_candidates import parse, require


def digest(obj):
    return sha256(encode(obj).encode()).hexdigest()


def sample(card, raw, expected):
    """Statistics are independent: grammatical, admitted, expected by the test."""
    schema = card.response_format()["json_schema"]["schema"]["properties"]
    try:
        ans = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, TypeError, RecursionError):
        ans = None
    shape = bool(
        type(ans) is dict
        and set(ans) == set(schema)
        and type(ans["evidence"]) is int
        and all(ans[k] in field["enum"] for k, field in schema.items())
    )
    ok = False
    form = None
    try:
        admitted = card.accept(raw)
    except ValueError:
        pass
    else:
        require(shape, "Validator accepted a non-schema object")
        form = asdict(preview(lambda: card, Recommendation(card.revision, **admitted)))
        ok = admitted["result"] == expected
    return dict(shape=shape, admitted=form is not None, passed=ok), form


def _timing(items, key):
    data = sorted(x[key] for x in items)
    return dict(
        median_ms=statistics.median(data),
        p95_ms=data[math.ceil(0.95 * len(data)) - 1],
        max_ms=max(data),
    )


def _score(items):
    return dict(
        total=len(items),
        **{k: sum(x[k] for x in items) for k in ("shape", "admitted", "passed")},
    )


def review(records):
    api = FixedGlimmer("http://127.0.0.1:1/v1")
    data = suite()
    entries = iter(records)

    def read(event):
        row = next(entries, None)
        require(
            type(row) is dict and row.get("event") == event,
            "Incomplete or reordered run",
        )
        return row

    cfg = read("config")
    key = digest([[k, c.revision] for k, c, _ in data])
    require(
        cfg["codex"] == CODEX_SHA256
        and cfg["model"] == GLIMMER.served
        and cfg["revision"] == GLIMMER.revision
        and cfg["count"] == len(data)
        and cfg["manifest"] == key,
        "Unexpected local profile or sample set",
    )
    require(read("launch")["model"] == GLIMMER.served, "Different server model")
    ready = read("ready")
    require(ready["model_len"] == 8192, "Unexpected context")
    manifest = read("manifest")
    require(
        manifest["digest"] == key and manifest["n"] == len(data),
        "Unexpected peer sample set",
    )
    results = []
    for i, (k, card, gold) in enumerate(data):
        raw = read("sample")
        graded = read("checked")
        body = api._request_body({"card": card}, False)
        require(
            raw["case"] == graded["case"] == k
            and raw["n"] == i
            and raw["revision"] == card.revision
            and raw["body"] == digest(body)
            and graded["task"] == card.task
            and graded["gold"] == gold,
            "Case, request or expectation changed",
        )
        require(
            all(type(r["ms"]) is int and 0 <= r["ms"] <= 120000 for r in (raw, graded)),
            "Invalid duration",
        )
        require(("raw" in raw) != ("error" in raw), "Ambiguous response record")
        text = raw.get("raw")
        flags, form = sample(card, text, gold)
        require(
            all(graded[name] is value for name, value in flags.items()),
            "Receipt disagrees with strict check",
        )
        results.append(
            dict(
                case=k,
                task=card.task,
                free=card.task in TEXT_TASKS,
                mode=(
                    "rules"
                    if card.task not in TEXT_TASKS
                    else "clarify"
                    if card.clarification
                    else "language"
                ),
                gold=gold,
                raw=text,
                form=form,
                ms=graded["ms"],
                generation_ms=raw["ms"],
                **flags,
            )
        )
    require(read("submitted")["n"] == len(data), "Short run")
    end = read("closed")
    require(end["idle"] is True and end["code"] == 0, "Engine release unverified")
    summary = read("summary")
    sentinel = object()
    require(next(entries, sentinel) is sentinel, "Trailing records")
    score = _score(results)
    failed = [r["case"] for r in results if not r["passed"]]
    require(
        summary["failed"] == failed and all(summary[k] == v for k, v in score.items()),
        "Wrong final count",
    )
    by = {
        task: _score([r for r in results if r["task"] == task])
        for task in sorted({r["task"] for r in results})
    }
    score.update(
        failed=failed,
        by_task=by,
        by_mode={
            mode: _score([r for r in results if r["mode"] == mode])
            for mode in sorted({r["mode"] for r in results})
        },
        generate=_timing(results, "generation_ms"),
        turn=_timing(results, "ms"),
        manifest=key,
        synthetic=True,
    )
    return score, results


def read_run(lines):
    rows = []
    for line in lines:
        require(0 < len(line) <= 8192 and len(rows) < 512, "Unexpected record size")
        rows.append(parse(line))
    return review(rows)


if __name__ == "__main__":
    print(encode(read_run(iter(lambda: sys.stdin.buffer.readline(8193), b""))[0]))
