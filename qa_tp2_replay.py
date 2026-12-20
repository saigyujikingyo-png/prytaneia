"""Recompute one published synthetic TP2 result offline without extracting the ZIP."""

from argparse import ArgumentParser
from hashlib import sha256
from io import BytesIO
import re
from pathlib import Path
from zipfile import Path as ZipPath, ZipFile

from central import encode
from qa_model_candidates import checkpoint_revision, parse, require
from qa_model_loopback import SCHEMA_SHA256, COMPARISON_SHA256, WIDTHS
from qa_model_workload import panel
from qa_tp2_notes import grade_notes, notes, read_fields
from qa_tp2_office import synthetic_sheet
from qa_tp2_options import panel as choices, score as score_options
from qa_tp2_results import (
    capacity_cases,
    compared_to_serial,
    evaluate_group,
    read_capacity,
    tokens_for,
)
from qa_tp2_views import grade_views, views


def layout(split):
    groups = [
        "c1",
        "c4",
        "c8",
        "c10",
        "structured",
        "free",
        "typed",
        "options",
        "views",
        "clarified",
    ]
    if split:
        groups.append("prefix")
    return {
        *(
            f"{g}/{name}"
            for g in groups
            for name in ("attempts.jsonl", "returns.json", "waves.json")
        ),
        "capacity/attempts.jsonl",
        "two/attempts.jsonl",
        "business/result.json",
    }


def check_office(result, checkpoint):
    """Cross-check the application record. Only the finance stream has usage."""
    data = result["private_file"]
    times = result["clock_ns"]
    require(
        result["synthetic"] is True
        and result["checkpoint"] == checkpoint
        and result["starts"] == {"buyer": 1, "sales-b": 1, "finance": 1}
        and result["outcomes"]
        == {
            "buyer": "closed",
            "field": "published",
            "finance": "published",
            "sales-b": "obsolete",
        }
        and result["results"]
        == {"buyer": "Obsolete", "sales-b": "Obsolete", "finance": "complete"}
        and result["withheld_mail"] == 2
        and result["mail_after_loss"] == 0
        and len(result["desks_ns"]) == 10
        and data["other_reader_status"] == 404
        and data["bytes"] == (250 << 20)
        and data["sha256"]
        == "efd93ea885b899bbd14804a9f5a36e2dd85f2a9fd02da63b7d2cfcf5bb88ca5e",
        "private file or withdrawal record",
    )
    for who in ("buyer", "sales-b"):
        require(
            times["private_upload_paused"]
            < times[who + "_begin"]
            < times[who + "_first"]
            < times["field"]
            <= times["revoke"]
            <= times["revoked"]
            <= times["cancelled"]
            <= times[who + "_end"]
            and who + "_timeout" not in times,
            "timing of withdrawal",
        )
    require(
        times["cancelled"]
        <= times["finance_begin"]
        < times["finance_first"]
        <= times["finance_end"]
        and times["cancelled"]
        <= times["private_upload_resumed"]
        <= times["private_upload_received"],
        "queued delivery order",
    )
    expected = synthetic_sheet().splitlines()[147].split()[4]
    if result["exact"]:
        require(
            result["answer_sha256"] == sha256(expected.encode()).hexdigest(),
            "finance answer digest",
        )
    return dict(
        file_bytes=data["bytes"],
        desks=len(result["desks_ns"]),
        mail_after_loss=0,
        finance_exact=result["exact"],
        finance_prompt_tokens=result["usage"]["prompt_tokens"],
    )


def compare_clarification(left, right):
    """Pair once by logical view. Different prompts have different request IDs."""
    groups = {
        name: dict(pairs=0, both=0, gained=0, lost=0, neither=0)
        for name in ("available", "withheld")
    }
    for (a, target, meta), (b, target_b, meta_b) in zip(
        views(), views(True), strict=True
    ):
        require((target, meta) == (target_b, meta_b), "view pairing")
        valid_left = read_fields(left[a["id"]]) == target
        valid_right = read_fields(right[b["id"]]) == target
        group = groups["withheld" if meta["step"] == 2 else "available"]
        group["pairs"] += 1
        category = {
            (True, True): "both",
            (True, False): "lost",
            (False, True): "gained",
            (False, False): "neither",
        }
        group[category[valid_left, valid_right]] += 1
    return groups


def replay(source, snapshot, checkpoint):
    results = {}
    ids = set()
    names = source.namelist()
    split = "prefix/attempts.jsonl" in names
    require(
        set(names) == layout(split)
        and len(names) == len(set(names))
        and all(info.file_size <= 2**20 for info in source.infolist()),
        "unexpected archive",
    )
    data = ZipPath(source)
    cases = list(panel())
    tokens = tokens_for(snapshot, checkpoint, cases)
    for width in WIDTHS:
        label = f"c{width}"
        r, current = evaluate_group(
            data / label,
            checkpoint,
            cases,
            tokens,
            ids,
            width,
            data / "prefix" if split and width == 4 else None,
        )
        if width == 1:
            serial = current
        else:
            r["vs_serial"] = compared_to_serial(cases, serial, current)
        results[label] = r
    results["structured"], _ = evaluate_group(
        data / "structured",
        checkpoint,
        cases,
        tokens,
        ids,
        10,
        schema_sha256=COMPARISON_SHA256,
    )
    view_answers = {}
    for name, make, score, shape in [
        ("free", notes, grade_notes, None),
        ("typed", notes, grade_notes, SCHEMA_SHA256),
        ("options", choices, score_options, None),
        ("views", views, grade_views, SCHEMA_SHA256),
        ("clarified", lambda: views(True), grade_views, SCHEMA_SHA256),
    ]:
        rows = list(make())
        results[name], observed = evaluate_group(
            data / name,
            checkpoint,
            rows,
            tokens_for(snapshot, checkpoint, rows),
            ids,
            10,
            grader=score,
            schema_sha256=shape,
        )
        if name in ("views", "clarified"):
            view_answers[name] = observed
    results["clarification_pairs"] = compare_clarification(
        view_answers["views"], view_answers["clarified"]
    )
    docs = capacity_cases()
    dt = tokens_for(snapshot, checkpoint, docs)
    for name, slots in (("capacity", 10), ("two", 2)):
        results[name] = read_capacity(data / name, checkpoint, docs, dt, slots, ids=ids)
    office = parse(source.read("business/result.json"))
    results["business"] = check_office(office, checkpoint)
    last = office["usage"]["response_id_sha256"]
    require(
        re.fullmatch("[0-9a-f]{64}", last) and last not in ids, "finance request ID"
    )
    ids.add(last)
    return dict(
        checkpoint=checkpoint,
        revision=checkpoint_revision(checkpoint),
        unique_server_ids=len(ids),
        panels=results,
    )


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--receipts", type=Path, required=True)
    cli.add_argument("--snapshot", type=Path, required=True)
    cli.add_argument("--checkpoint", required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    require(args.receipts.stat().st_size <= 4 << 20, "unexpected archive size")
    raw = args.receipts.read_bytes()
    with ZipFile(BytesIO(raw)) as src:
        result = replay(src, args.snapshot, args.checkpoint)
    result["receipts_sha256"] = sha256(raw).hexdigest()
    with args.out.open("x", encoding="utf-8") as f:
        print(encode(result), file=f)
