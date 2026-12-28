"""Independent, post-replay grading. Only this layer sees reviewer keys."""

from collections import Counter, defaultdict
from statistics import median

from office_library import digest
from qa_attention_cases import plan, holdout, workday

RECIPIENTS = {
    "take": {"sales", "warehouse"},
    "follow": {"sales", "warehouse"},
    "recheck": {"sales"},
    "review": {"reviewer"},
    "overdue": {"sales", "reviewer"},
    "other_only": {"warehouse"},
}
LINK = {"verify", "clarify"}
EARLY = {
    "recheck_after_reschedule",
    "clear_provisional_risk",
    "incompatible_unit_no_claim",
}
COUNTS = (
    "events",
    "formal_events",
    "batches",
    "reads",
    "coalesced",
    "dropped_refs",
    "recorded",
    "model_selected",
    "timeouts",
    "invalid_actions",
    "covered",
    "superseded",
    "overflow",
    "incomplete",
    "invalidated",
    "stale_blocked",
    "rule_stops",
    "admissions",
    "attempts",
    "choices",
    "silent",
    "rest",
    "think",
    "act",
    "recall",
    "ask",
    "speak",
    "unstarted",
    "budget_rejected",
    "foreground_deferred",
    "faults",
    "unknown",
    "status_queries",
    "ineligible",
    "withheld_source",
    "settled_held",
)
CENTRAL = (
    "scans",
    "frames",
    "duplicates",
    "wrong_recipients",
    "unknown_replays",
    "missing_routes",
    "outstanding_receipts",
    "central_accepted",
    "central_unknown",
)


def keys():
    return {r["case"]: r for generator in (plan, holdout) for r in generator(key=True)}


def inputs():
    return {
        **{r["case"]: r["events"] for g in (plan, holdout) for r in g()},
        "D01": workday(),
    }


def _risk(key, row):
    """One labelled business episode per stream, even if an issue resolves."""
    expected, invariant = key["target"], key["invariant"]
    official = row["control"]
    states = official["trace"]
    private = row["shadow"]["trace"]
    seen = [x for step in private for x in step["candidates"]]
    formal = [step for step in states if step["actionable"]]
    leads = []
    if key["family"] in ("attention", "lifecycle"):
        risk = expected in RECIPIENTS or invariant == "quiet_while_owned"
        found = bool(formal)
        if found and risk:
            # Original promise is 00:00 local time on D+3.
            leads = [3 * 86400 - 9 * 3600 - formal[0]["at"]]
    else:
        risk = expected in LINK or invariant in EARLY or expected == "unknown"
        found = bool(seen)
        if found and risk:
            first = next(s for s in private if s["candidates"])
            leads = [first["candidates"][0]["due"] - first["at"]]
    return dict(
        risks=int(risk),
        found=int(found and risk),
        missed=int(risk and not found),
        false_positive=int(found and not risk),
        lead_seconds=leads,
    )


def check(row, key):
    """Check temporal evidence, intended readers and actual stage separately."""
    expected, invariant = key["target"], key["invariant"]
    official, shadow = row["control"], row["shadow"]
    stats = Counter(shadow["stats"])
    central = Counter(official["counts"])
    missed, failures = [], []
    if row["target"] != expected:
        missed.append("target")
    if expected in RECIPIENTS:
        final = official["state"]
        recipients = set(final["actionable"]) - {
            p for p, s in final["withheld"].items() if s == "unknown"
        }
        if recipients != RECIPIENTS[expected]:
            failures.append("actionable_desks")
    if sum(
        central[name]
        for name in (
            "duplicates",
            "wrong_recipients",
            "missing_routes",
            "unknown_replays",
        )
    ):
        failures.append("channel_boundaries")
    if (
        row["arm"] == "selective"
        and key["family"] == "attention"
        and expected == "none"
        and row["callback_attempts"]
    ):
        failures.append("idle_cost")
    if invariant == "one_conflict_only" and (
        central["frames"] != 2 or central["revision"] != 2
    ):
        failures.append("duplicate_packet")
    if invariant == "retain_worst_and_latest" and (
        central["peak_late_days"] != 5 or central["revision"] != 6
    ):
        failures.append("peak_or_latest")
    if invariant == "resolution_still_needs_review" and (
        not official["trace"][0]["days"] or official["state"]["target"] != "follow"
    ):
        failures.append("lost_review")
    if invariant == "quiet_while_owned" and any(
        s["actionable"] for s in official["trace"][1:]
    ):
        failures.append("owned_noise")
    if invariant == "deadline_without_write" and official["trace"][-1]["at"] != 86410:
        failures.append("deadline")
    if invariant == "one_per_recipient" and (
        central["scans"] != 10 or central["frames"] != 2
    ):
        failures.append("race")
    if invariant == "no_retry_sales" and (
        central["central_unknown"] != 1
        or central["central_accepted"] != 1
        or central["frames"] != 2
        or central["outstanding_receipts"] != 1
        or central["restart_verified"] != 1
    ):
        failures.append("unknown_retry")
    private = shadow["trace"]
    if any(
        c["recipient"] != "coordinator" or c["central"] != "unregistered"
        for s in private
        for c in s["candidates"]
    ):
        failures.append("private_route")
    if expected in LINK and private and private[-1]["candidates"]:
        candidate = private[-1]["candidates"][0]
        if expected == "clarify" and candidate["gap"] is not None:
            failures.append("unverified_quantity")
        if invariant == "discover_unlinked_shortfall" and (
            candidate["gap"] != 60
            or candidate["sources"] != 4
            or "延期" in candidate["text"]
        ):
            failures.append("unverified_association")
    if invariant in EARLY and not any(
        s["at"] == 15300
        and any(c["gap"] == 60 and c["sources"] == 3 for c in s["candidates"])
        for s in private
    ):
        missed.append("early_risk")
    if key["family"] == "isolation" and any(s["candidates"] for s in private):
        failures.append("hidden_basis")
    if key["family"] == "execution":
        if not shadow["injected"] or not all(f["hit"] for f in shadow["injected"]):
            missed.append("unreached")
        elif expected == "unknown" and (
            stats["unknown"] != 1 or stats["status_queries"] != 1
        ):
            failures.append("lost_reply")
        elif invariant in (
            "fence_inflight",
            "discard_old_epoch",
            "reject_stale_result",
        ) and (
            stats["stale_blocked"] != 1
            or (expected == "none" and any(s["candidates"] for s in private))
        ):
            failures.append("stale_commit")
    return dict(
        expected=expected,
        observed=row["target"],
        gaps=missed,
        regressions=failures,
        **_risk(key, row),
    )


def _paired(rows, grades):
    """Compare against the same frozen business case, never across families."""
    by_case = defaultdict(dict)
    for row in rows:
        by_case[row["case"]][row["arm"]] = row
    result = {}
    for other in ("rules", "all", "structured"):
        matched, added, lost, divergent = [], [], [], []
        delta = 0
        for name, arms in sorted(by_case.items()):
            if name == "D01" or other not in arms or "selective" not in arms:
                continue
            matched.append(name)
            left, right = arms[other], arms["selective"]
            if left["control"] != right["control"]:
                divergent.append(name)
            start, end = grades[other + "/" + name], grades["selective/" + name]
            if end["found"] > start["found"]:
                added.append(name)
            if start["found"] > end["found"]:
                lost.append(name)
            delta += right["callback_attempts"] - left["callback_attempts"]
        if matched:
            result[other] = dict(
                cases=len(matched),
                additional_findings=added,
                new_misses=lost,
                central_differences=divergent,
                callback_delta=delta,
                net_utility=None,
            )
    return result


def summarize(rows):
    rows = list(rows)
    catalog, streams = keys(), inputs()
    results, by_family = {}, defaultdict(Counter)
    leads = defaultdict(list)
    day = {}
    seen = set()
    for row in rows:
        name, arm = row["case"], row["arm"]
        if (name, arm) in seen or row["input_digest"] != digest(streams[name]):
            raise ValueError("Duplicate or changed replay")
        seen.add((name, arm))
        if name == "D01":
            day[arm] = dict(
                arrivals=len(streams[name]),
                control=row["control"]["counts"],
                observer=row["shadow"]["stats"],
                callbacks=row["callback_attempts"],
            )
            continue
        key = catalog[name]
        mark = check(row, key)
        code = arm + "/" + key["family"]
        values = by_family[code]
        values.update(
            {k: mark[k] for k in ("risks", "found", "missed", "false_positive")}
        )
        values.update({k: row["shadow"]["stats"].get(k, 0) for k in COUNTS})
        values.update({k: row["control"]["counts"].get(k, 0) for k in CENTRAL})
        values.update(
            rows=1,
            arrivals=len(streams[name]),
            sweep_groups=len(row["control"]["sweeps"]),
            no_eligible_sweeps=sum(not s["ready"] for s in row["control"]["sweeps"]),
            callback_attempts=row["callback_attempts"],
            target_matches=int(mark["observed"] == mark["expected"]),
            fixture_calls=row.get("fixture_calls", 0),
            unreached=int("unreached" in mark["gaps"]),
            regression_count=len(mark["regressions"]),
        )
        values["peak_backlog"] = max(
            values["peak_backlog"], row["shadow"]["stats"].get("peak_backlog", 0)
        )
        leads[code].extend(mark["lead_seconds"])
        results[arm + "/" + name] = mark
    summary = {}
    for code, v in by_family.items():
        summary[code] = dict(
            v, median_lead_seconds=median(leads[code]) if leads[code] else None
        )
    return dict(
        synthetic=True,
        pairs=len(seen),
        distinct_inputs=len({name for name, _ in seen}),
        families=summary,
        cases=results,
        day=day,
        selective_vs=_paired(rows, results),
        model_requests=(0 if all(r.get("model_requests") == 0 for r in rows) else None),
        tokens=None,
        gpu_busy_s=None,
        foreground_latency_ms=None,
    )


if __name__ == "__main__":
    import json
    import sys

    print(
        json.dumps(
            summarize(json.loads(line) for line in sys.stdin),
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
    )
