"""Pair already verified synthetic TP2 receipts with Gemma. No inference or routing."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile

from central import encode
from office_models import GEMMA
from qa_model_candidates import ROOT, parse, require
from qa_model_loopback import COMPARISON_SHA256, OPTIONS_SHA256, SCHEMA_SHA256, WIDTHS
from qa_model_workload import grade, panel, score
from qa_tp2_notes import grade_notes, notes, read_fields
from qa_tp2_options import panel as options, resolve, score as score_options
from qa_tp2_replay import check_office, layout
from qa_tp2_results import capacity_cases, digest
from qa_tp2_views import anchored, grade_views, views


SOURCE = ROOT / "benchmarks/office-tp2"
PIN = "c4548a31bf2ec270cc73275d58f855983633933b28219dfac9a9b69dc43f45d4"
BASE = "gemma4-31b"
ARCHIVED = (BASE, "qwen3.8-27b", "qwen4-35b-a3b")


def workloads():
    compare, excerpts, numbered = list(panel()), list(notes()), list(options())
    docs = capacity_cases()
    return {
        **{f"c{n}": (compare, score, n, None) for n in WIDTHS},
        "structured": (compare, score, 10, COMPARISON_SHA256),
        "free": (excerpts, grade_notes, 10, None),
        "typed": (excerpts, grade_notes, 10, SCHEMA_SHA256),
        "options": (numbered, score_options, 10, None),
        "views": (list(views()), grade_views, 10, SCHEMA_SHA256),
        "clarified": (list(views(True)), grade_views, 10, SCHEMA_SHA256),
        "two": (docs, None, 2, None),
        "capacity": (docs, None, 10, None),
        "choices": (numbered, score_options, 10, OPTIONS_SHA256),
    }


def pinned(path, pin, limit=1 << 20):
    with path.open("rb") as f:
        data = f.read(limit + 1)
    require(len(data) <= limit and sha256(data).hexdigest() == pin, f"pin {path.name}")
    return data


def archive(path, pin, *, supplement=False):
    with ZipFile(BytesIO(pinned(path, pin, 4 << 20))) as z:
        names = set(z.namelist())
        if supplement:
            expected = {
                f"{m}/{p}"
                for m in ARCHIVED
                for p in ("attempts.jsonl", "returns.json", "score.json", "waves.json")
            }
        else:
            expected = layout("prefix/attempts.jsonl" in names)
        require(
            names == expected
            and len(z.infolist()) == len(names)
            and all(i.file_size <= 1 << 20 for i in z.infolist()),
            "archive layout",
        )
        return {k: z.read(k) for k in sorted(names)}


def track(event, ids):
    server = event["usage"]["response_id_sha256"]
    require(
        re.fullmatch("[a-f0-9]{64}", server) and server not in ids,
        "duplicate or invalid response ID",
    )
    ids.add(server)


def status(event, answer, case, ids):
    record, target, info = case
    state = event["state"]
    if state == "unknown":
        require(
            answer is None
            and "usage" not in event
            and "text_sha256" not in event
            and event["error"],
            "unknown result",
        )
        return dict(status=state)
    track(event, ids)
    if state == "no_answer":
        require(
            answer is None
            and "text_sha256" not in event
            and (
                event["reason"] == "length"
                or (event["reason"] == "stop" and event["first_content_ns"] is None)
            ),
            "empty result",
        )
        return dict(status=state, reason=event["reason"])
    require(
        state == "returned"
        and type(answer) is str
        and answer
        and digest(answer) == event["text_sha256"],
        "answer binding",
    )
    result = dict(status="invalid", sha256=event["text_sha256"])
    if type(info) is int:
        exact = answer.strip() == target
    elif "action" in target:
        g = grade(answer, target)
        if not g["format"]:
            return result
        exact = g["exact"]
        result.update(
            missed_conflict=g["missed_conflict"], false_conflict=g["false_conflict"]
        )
    else:
        fields = read_fields(
            resolve(answer, info["options"]) if "options" in info else answer
        )
        if fields is None:
            return result
        exact = fields == target
        result["filled_absent"] = any(
            target[k] is None and fields[k] is not None for k in target
        )
        if "step" in info:
            # Literal source matching does not establish the business meaning.
            result["anchored_fill"] = result["filled_absent"] and anchored(
                fields, record, info["kind"]
            )
    result["status"] = "exact" if exact else "wrong"
    return result


def terminals_by_wave(events, keys, offset, width):
    # Long-document trials queue ten requests per batch even with two active slots.
    size = width or 10
    index = {}
    it = iter(events)
    for start in range(0, len(keys), size):
        wave = (offset + start) // size + 1
        batch = keys[start : start + size]
        intents = (
            [dict(state="intent", id=k, wave=wave) for k in batch]
            if width
            else [dict(state="intent", ids=batch, wave=wave)]
        )
        require([next(it, None) for _ in intents] == intents, "intent order")
        responses = [next(it, None) for _ in batch]
        require(
            all(r and r.get("wave") == wave for r in responses)
            and {r.get("id") for r in responses} == set(batch),
            "terminal coverage",
        )
        index.update((r["id"], r) for r in responses)
        if not width:
            end = next(it, None)
            require(
                end and end["state"] == "wave" and end["wave"] == wave, "document wave"
            )
    require(next(it, None) is None, "extra terminal")
    return index


def panel_rows(files, name, spec, identity, report, ids, *, folder=None):
    """Join by ID within each signed-off panel, never by completion order."""
    cases, grader, width, schema = spec
    keys = [r["id"] for r, _, _ in cases]
    require(
        len(keys) == len(set(keys))
        and keys == [digest(encode(r["messages"])) for r, _, _ in cases],
        "prompt IDs",
    )
    expected = dict(checkpoint=identity["checkpoint"], revision=identity["revision"])
    if grader:
        expected["requests_sha256"] = digest(
            "".join(encode(r) + "\n" for r, _, _ in cases)
        )
    parts = [folder or name]
    if name == "c4" and "prefix/attempts.jsonl" in files:
        parts.insert(0, "prefix")
    rows, terminals, sizes = [], {}, []
    prior = None
    for part in parts:
        raw = files[f"{part}/attempts.jsonl"]
        declaration, *events = map(parse, raw.splitlines())
        require(
            declaration["state"] == "declared"
            and all(declaration[k] == v for k, v in expected.items()),
            "wrong model or panel",
        )
        if grader:
            require(
                declaration.get("schema_sha256") == schema
                and declaration["concurrency"] == width
                and declaration["enable_thinking"] is False
                and declaration["measure_tokens"] is True
                and declaration.get("prior_sha256") == prior
                and declaration.get("offset", 0) == len(rows),
                "wrong run settings",
            )
            block = parse(files[f"{part}/returns.json"])
            require(all(block[k] == v for k, v in expected.items()), "return binding")
            items = block["rows"]
        else:
            require(declaration.get("slots", 10) == width, "wrong slots")
            items = [
                dict(id=e["id"], text=e["text"])
                for e in events
                if e["state"] not in ("intent", "wave")
            ]
        expected_ids = keys[len(rows) : len(rows) + len(items)]
        require(
            items
            and [x["id"] for x in items] == expected_ids
            and all(set(x) == {"id", "text"} for x in items),
            "receipt coverage",
        )
        require(
            part != "prefix" or (len(items) < len(keys) and len(items) % width == 0),
            "prefix split",
        )
        terminals.update(
            terminals_by_wave(
                events, expected_ids, len(rows), width if grader else None
            )
        )
        rows.extend(items)
        sizes.append(len(items))
        prior = sha256(raw).hexdigest()

    require(len(rows) == len(keys), "incomplete panel")
    observed = {}
    for row, case in zip(rows, cases, strict=True):
        key = row["id"]
        event = terminals[key]
        outcome = status(event, row["text"], case, ids)
        if not grader:
            require(
                event["asked"] == case[2]
                and event["exact"] is (outcome["status"] == "exact"),
                "document answer",
            )
        observed[key] = outcome
    counts = Counter(r["status"] for r in observed.values())
    if grader:
        scored = grader(rows, cases)
        require(
            encode(scored) == encode({k: report[k] for k in scored})
            and report["segments"] == sizes
            and report["concurrency"] == width,
            "score differs",
        )
        official = report["breakdown"]["all"]
        require(official["format"] == counts["exact"] + counts["wrong"], "format total")
    else:
        require(all(report[k] == v for k, v in expected.items()), "document model")
        official = report
    require(
        official["requests"] == len(rows)
        and official["exact"] == counts["exact"]
        and report["unknown"] == counts["unknown"]
        and report["terminal_no_answer" if grader else "no_answer"]
        == counts["no_answer"],
        "result totals",
    )
    if grader is grade_views:
        require(
            sum(x.get("anchored_fill", False) for x in observed.values())
            == report["source_check"].get("filled_when_hidden", 0),
            "source total",
        )
    return observed


def read_run(path, pin, specs, ids):
    require(path.suffix == ".json", "expected a verified .json report")
    report = parse(pinned(path, pin))
    identity = {k: report[k] for k in ("checkpoint", "revision", "receipts_sha256")}
    require(
        type(identity["checkpoint"]) is str
        and identity["checkpoint"].strip()
        and re.fullmatch("[a-f0-9]{40}", identity["revision"]),
        "model identity",
    )
    files = archive(path.with_suffix(".zip"), identity["receipts_sha256"])
    start = len(ids)
    panels = {
        k: panel_rows(files, k, spec, identity, report["panels"][k], ids)
        for k, spec in specs.items()
        if k != "choices"
    }
    business = parse(files["business/result.json"])
    track(business, ids)
    require(
        check_office(business, identity["checkpoint"]) == report["panels"]["business"]
        and len(ids) - start == report["unique_server_ids"],
        "run coverage",
    )
    return dict(identity, report_sha256=pin), panels


def read_choices(spec, pins, sources, tables, ids):
    receipt = parse(pinned(SOURCE / "choices.json", pins["choices.json"]))
    require(receipt["receipts_sha256"] == pins["choices.zip"], "choice receipts")
    files = archive(SOURCE / "choices.zip", pins["choices.zip"], supplement=True)
    for label in ARCHIVED:
        raw = files[f"{label}/score.json"]
        model = receipt["models"][label]
        summary = parse(raw)
        require(
            model["score_sha256"] == sha256(raw).hexdigest()
            and summary["schema_sha256"] == model["schema_sha256"] == OPTIONS_SHA256
            and summary["checkpoint"] == model["model"] == sources[label]["checkpoint"]
            and summary["revision"] == model["revision"] == sources[label]["revision"],
            "choice binding",
        )
        start = len(ids)
        tables[label]["choices"] = panel_rows(
            files, "choices", spec, summary, summary["options"], ids, folder=label
        )
        require(len(ids) - start == summary["unique_server_ids"], "choice coverage")


def transitions(pairs):
    return dict(Counter(f"{x}→{y}" for x, y in pairs))


def reading(r, flag):
    if flag not in r:
        return r["status"]
    return "yes" if r[flag] else "no"


def paired(rows, label):
    totals = Counter(kept=0, lost=0, gained=0, neither=0)
    scenarios = defaultdict(list)
    outcomes = []
    risks = defaultdict(list)
    for row in rows:
        old, new = row["answers"][BASE], row["answers"][label]
        outcomes.append((old["status"], new["status"]))
        a, b = (state == "exact" for state in outcomes[-1])
        change = ("kept" if b else "lost") if a else ("gained" if b else "neither")
        totals[change] += 1
        if "case" in row:
            scenarios[row["case"]].append((a, b))
        if "expected_action" in row:
            flags = (
                ("missed_conflict",)
                if row["expected_action"] == "coordinate"
                else ("false_conflict",)
            )
        elif row.get("missing"):
            flags = (
                ("filled_absent", "anchored_fill")
                if "step" in row
                else ("filled_absent",)
            )
        else:
            flags = ()
        for flag in flags:
            risks[flag].append((reading(old, flag), reading(new, flag)))
    result = dict(requests=len(rows), **totals, changes=transitions(outcomes))
    if scenarios:
        result["every_variant"] = transitions(
            (
                "all" if all(x for x, _ in cases) else "not_all",
                "all" if all(y for _, y in cases) else "not_all",
            )
            for cases in scenarios.values()
        )
    if risks:
        result["risks"] = {k: transitions(v) for k, v in risks.items()}
    return result


def compare(candidate=None, candidate_sha256=None):
    require(
        (candidate is None) == (candidate_sha256 is None),
        "supply a verified report and its SHA-256 together",
    )
    specs = workloads()
    pins = {
        name: h
        for h, name in (
            line.split()
            for line in pinned(SOURCE / "SHA256SUMS", PIN).decode().splitlines()
        )
    }
    sources = {}
    tables = {}
    ids = set()
    names = ARCHIVED if candidate is None else (BASE,)
    for name in names:
        info, data = read_run(
            SOURCE / (name + ".json"), pins[name + ".json"], specs, ids
        )
        require(info["receipts_sha256"] == pins[name + ".zip"], "receipt manifest")
        sources[name], tables[name] = info, data
    require(
        (sources[BASE]["checkpoint"], sources[BASE]["revision"])
        == (GEMMA.repository, GEMMA.revision),
        "baseline changed",
    )
    if candidate is None:
        read_choices(specs["choices"], pins, sources, tables, ids)
    else:
        sources["candidate"], tables["candidate"] = read_run(
            candidate, candidate_sha256, specs, ids
        )
        del specs["choices"]

    lines = []
    comparisons = {label: {} for label in tables if label != BASE}
    for name, (cases, *_) in specs.items():
        batch = []
        for index, (record, target, meta) in enumerate(cases, 1):
            key = record["id"]
            answers = {k: table[name][key] for k, table in tables.items()}
            info = (
                dict(asked=meta)
                if type(meta) is int
                else {k: v for k, v in meta.items() if k != "options"}
            )
            if type(target) is dict and "action" in target:
                info.update(expected_action=target["action"])
            elif type(target) is dict:
                info.update(missing=sorted(k for k, v in target.items() if v is None))
            row = dict(panel=name, ordinal=index, id=key, answers=answers, **info)
            batch.append(row)
            lines.append(encode(row) + "\n")
        for label, summary in comparisons.items():
            summary[name] = paired(batch, label)
    body = "".join(lines).encode()
    return dict(
        baseline=BASE,
        manifest_sha256=PIN,
        sources=sources,
        comparisons=comparisons,
        numbered_supplement="PAIRED" if candidate is None else "NOT_PAIRED",
        rows=len(lines),
        rows_sha256=sha256(body).hexdigest(),
    ), body


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument(
        "--candidate",
        type=Path,
        help="Verified synthetic replay .json with a sibling .zip",
    )
    cli.add_argument("--candidate-sha256")
    args = cli.parse_args()
    summary, body = compare(args.candidate, args.candidate_sha256)
    args.out.mkdir(mode=0o700)
    with (args.out / "rows.jsonl").open("xb") as f:
        f.write(body)
    with (args.out / "summary.json").open("xb") as f:
        f.write((encode(summary) + "\n").encode())
