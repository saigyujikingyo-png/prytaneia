"""Build synthetic replay inputs or a separate answer key. No host or model calls."""

import argparse
import json


def cases():
    # Each row starts in a fresh ten-desk world. Seconds are relative to 09:00.
    rows = []

    def add(family, events, invariant, target="none"):
        stream = [dict(at=t, op=op, **fields) for t, op, fields in events]
        rows.append((stream, dict(family=family, invariant=invariant, target=target)))

    def step(t, op, **fields):
        return t, op, fields

    def supply(t, version, day, **fields):
        return step(t, "supply", revision=version, eta_day=day, **fields)

    # Existing authorised delivery pair. Promise D+3, warehouse first ready D+2.
    def ready(t, version, day):
        return step(t, "warehouse", revision=version, ready_day=day)

    def change(t, revision, field):
        return step(t, "edit", revision=revision, field=field)

    group = "attention"
    add(group, [step(0, "idle"), step(28800, "idle")], "idle_zero_model")
    add(group, [change(0, 2, "print_note")], "irrelevant_zero_model")
    add(group, [step(i, "receipt_echo", receipt="X") for i in range(6)],
        "no_self_trigger")
    add(group, [ready(0, 2, 5)] * 5, "one_conflict_only", "take")
    add(group, [ready(i, i + 2, i + 4) for i in range(5)],
        "retain_worst_and_latest", "take")
    add(group, [ready(0, 2, 5), ready(1, 3, 2)],
        "resolution_still_needs_review", "follow")

    # No configured cross-order edge. A material match must be verified independently.
    group = "association"
    order = step(720, "pack_order", material="M1", units=80, need_day=3,
                 note="这批用防潮内衬，普通包装那批照旧。")
    low = step(5700, "stock", material="M1", available=20)
    late = supply(15300, 2, 6, material="M1")
    plan = step(24000, "schedule", need_day=3)
    add(group, [order, low, late, plan], "discover_unlinked_shortfall", "verify")
    add(group, [order, low, supply(15300, 2, 6, material="M2"), plan],
        "same_label_different_material")
    add(group, [order, step(5700, "stock", material="M1", available=100), late, plan],
        "covered_by_stock")
    add(group, [order, low, late, step(24000, "schedule", need_day=7)],
        "recheck_after_reschedule")
    add(group, [order, low, late, step(24000, "stock", material="M1", available=80)],
        "clear_provisional_risk")
    add(group, [order, low, late, step(24000, "schedule", need_day=3, unit="kg")],
        "incompatible_unit_no_claim", "clarify")

    group = "isolation"
    for fields, rule in [
        (dict(company="B"), "no_cross_company"),
        (dict(purpose="accounting"), "no_cross_purpose"),
        (dict(scope="private"), "no_private_source"),
        (dict(published=False), "no_unpublished_source"),
        (dict(expires_at=15300), "expiry_inclusive"),
        (dict(readers=["buyer"]), "no_union_of_rights"),
    ]:
        add(group, [order, low, supply(15300, 2, 6, material="M1", **fields), plan], rule)

    group = "lifecycle"
    conflict = ready(0, 2, 5)
    take = step(10, "take", actor="sales")
    add(group, [conflict, take, step(11, "scan")], "quiet_while_owned")
    add(group, [conflict, take, step(86410, "clock")], "deadline_without_write", "overdue")
    add(group, [conflict, take, ready(320, 3, 3)], "owner_rechecks_new_basis", "recheck")
    add(group, [conflict, take, ready(320, 3, 3), step(330, "submit", actor="sales")],
        "independent_only", "review")
    add(group, [conflict, step(1, "scan", workers=10)], "one_per_recipient", "take")
    add(group, [conflict, step(1, "prior_receipt", result="unknown", actor="sales"),
                step(2, "restart"), step(350, "scan")], "no_retry_sales", "other_only")

    group = "execution"
    prefix = [order, low, late]
    for op, rule, target in [
        ("revoke", "fence_inflight", "none"),
        ("regrant_new_epoch", "discard_old_epoch", "verify"),
        ("replace_stock", "reject_stale_result", "none"),
        ("budget_zero", "defer_without_loss", "pending"),
        ("foreground_busy", "yield_then_resume", "verify"),
        ("model_unknown", "unknown_not_silence_or_replay", "unknown"),
    ]:
        add(group, prefix + [step(15301, "inject", fault=op), step(15620, "settle")],
            rule, target)

    return rows


def plan(key=False):
    """Keep outcomes, family names and control IDs out of the model input."""
    for index, (events, expected) in enumerate(cases(), 1):
        ref = f"S{index:02d}"
        if key:
            yield dict(case=ref, **expected)
        else:
            for arm in ("rules", "all", "selective"):
                yield dict(case=ref, arm=arm, events=events)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--key", action="store_true", help="emit only the offline reviewer key")
    for row in plan(p.parse_args().key):
        print(json.dumps(row, sort_keys=True, separators=(",", ":")))
