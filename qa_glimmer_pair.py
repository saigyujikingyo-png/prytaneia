"""Pair a fresh 13-panel Gemma replay with the same synthetic Glimmer samples.

The old 20 December ZIP and grades remain a separate reference. Use the
receipts, not two sets of aggregate percentages or a rerun of unresolved rows.
"""

import argparse
from collections import Counter, defaultdict
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo, Path as ZipPath

from central import encode
from office_models import GEMMA, GLIMMER
from qa_glimmer import score
from qa_model_candidates import parse, require
from qa_model_regression import BASE, panel_rows, paired, pinned, track, workloads
from qa_tp2_replay import layout, replay
from qa_tp2_results import evaluate_group, tokens_for


def pack_panels(roots):
    """Rebuild the Gemma input from allowlisted receipts only. Never include logs."""
    roots = tuple(r.absolute() for r in roots)
    require(
        roots and all(r.resolve(strict=True) == r and r.is_dir() for r in roots),
        "canonical measurement directories required",
    )
    extra = {"choices/" + k for k in ("attempts.jsonl", "returns.json", "waves.json")}
    output = BytesIO()
    with ZipFile(output, "w") as archive:
        for name in sorted(layout(False) | extra):
            matched = [p for r in roots if (p := r / name).is_file()]
            require(len(matched) == 1, f"missing or duplicate panel file {name}")
            item = matched[0]
            require(item.resolve(strict=True) == item, "linked measurement")
            with item.open("rb") as f:
                data = f.read((1 << 20) + 1)
            require(len(data) <= 1 << 20, "oversized panel file")
            archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    raw = output.getvalue()
    require(len(raw) <= 4 << 20, "oversized archive")
    return raw


def reference(raw, snapshot):
    """Verify original 12 groups + additional numbered group under choices/."""
    additional = {
        f"choices/{k}" for k in ("attempts.jsonl", "returns.json", "waves.json")
    }
    with ZipFile(BytesIO(raw)) as z:
        names = z.namelist()
        original = layout("prefix/attempts.jsonl" in names)
        require(
            set(names) == original | additional
            and len(set(names)) == len(names)
            and all(v.file_size <= 1 << 20 for v in z.infolist()),
            "incomplete pair archive",
        )
        content = {k: z.read(k) for k in names}
    regular = BytesIO()
    with ZipFile(regular, "w") as result:
        for name in sorted(original):
            result.writestr(name, content[name])
    with ZipFile(regular) as z:
        gemma = replay(z, snapshot, GEMMA.repository)
    spec = workloads()
    identity = dict(checkpoint=GEMMA.repository, revision=GEMMA.revision)
    require(all(gemma[k] == v for k, v in identity.items()), "wrong baseline identity")
    ids = set()
    track(parse(content["business/result.json"]), ids)
    rows = {}
    for name, arm in spec.items():
        if name == "choices":
            require(len(ids) == gemma["unique_server_ids"], "missing replay receipts")
            cases, grade, width, schema = arm
            with ZipFile(BytesIO(raw)) as z:
                result, _ = evaluate_group(
                    ZipPath(z) / name,
                    GEMMA.repository,
                    cases,
                    tokens_for(snapshot, GEMMA.repository, cases),
                    set(ids),
                    width,
                    grader=grade,
                    schema_sha256=schema,
                )
            gemma["panels"][name] = result
        rows[name] = panel_rows(
            content, name, arm, identity, gemma["panels"][name], ids
        )
    return rows, gemma, ids


def compare(archive, snapshot, receipts, pin):
    live, gemma, ids = reference(archive, snapshot)
    glimmer, body = score(receipts, pin)
    require(glimmer["all_inputs_verified"], "not all prompt IDs were measured")
    for line in receipts.read_bytes().splitlines():
        if "event" in (record := parse(line)):
            track(record["event"], ids)
    grouped = defaultdict(list)
    outputs = []
    old_mismatches = Counter()
    for row in map(parse, body.splitlines()):
        name = row["panel"]
        answer = live[name].pop(row["id"])
        old_mismatches[name] += int(answer != row["answers"][BASE])
        row["answers"][BASE] = answer
        grouped[name].append(row)
        outputs.append(encode(row) + "\n")
    require(not any(live.values()), "unpaired results")
    by_name = {}
    for name, rows in grouped.items():
        result = paired(rows, GLIMMER.key)
        for label in [BASE, GLIMMER.key]:
            result[label] = dict(Counter(r["answers"][label]["status"] for r in rows))
        if name in ("clarified", "views"):
            result.update(
                spot_checks={str(i): rows[i - 1]["answers"] for i in (31, 86)},
                draft_interference={
                    BASE: gemma["panels"][name]["same_team"],
                    GLIMMER.key: glimmer["panels"][name]["draft_interference"],
                },
            )
        by_name[name] = result
    output = "".join(outputs).encode()
    return dict(
        gemma_archive_sha256=sha256(archive).hexdigest(),
        glimmer_sha256=pin,
        rows_sha256=sha256(output).hexdigest(),
        rows=len(outputs),
        synthetic=True,
        gemma_vs_historical_answer_or_status_changes=dict(old_mismatches),
        panels=by_name,
    ), output


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("gemma", "snapshot", "glimmer", "out"):
        cli.add_argument("--" + name, type=Path, required=True)
    for name in ("gemma-sha256", "glimmer-sha256"):
        cli.add_argument("--" + name, required=True)
    a = cli.parse_args()
    report, data = compare(
        pinned(a.gemma, a.gemma_sha256, 4 << 20),
        a.snapshot,
        a.glimmer,
        a.glimmer_sha256,
    )
    a.out.mkdir(mode=0o700)
    (a.out / "summary.json").write_text(encode(report) + "\n")
    (a.out / "rows.jsonl").write_bytes(data)
