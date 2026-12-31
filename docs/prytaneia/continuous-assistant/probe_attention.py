"""Reproduce the old #39 observer's boundaries, never a production adapter.

Run with Python 3.11+ and --source pointing at a trusted checkout of 80d2ee5.
All writes are made by the existing fixture in a temporary synthetic Office.
The judge is a counted SILENT protocol stub. No model, ERP or messaging calls.
"""

import argparse
import json
from pathlib import Path
import sys


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def examples():
    order = dict(op="pack_order", task="job-A", units=80, need_day=3, material="LINER")
    stock = dict(op="stock", material="LINER", available=20)
    late = dict(op="supply", eta_day=6, material="LINER")
    schedule = dict(op="schedule", task="job-A", need_day=3)
    single = [order, stock, late, schedule]
    shared = [
        dict(order, units=60), dict(order, task="job-B", units=60),
        dict(stock, available=80), late, schedule, dict(schedule, task="job-B"),
    ]
    yield "single", single
    yield "missing_supply", [order, stock, schedule]
    yield "two_same_pool", shared
    yield "two_covered", [dict(e, available=120) if e["op"] == "stock" else e for e in shared]
    yield "conditional", [dict(order, condition="仅海运需要内衬。"), stock, late,
                          dict(schedule, note="本批由海轮运送。")]


def run(name, events):
    from central import encode
    from office_attention import Attention, Resident
    from office_attention_receipts import Receipts
    from qa_attention_host import SCOPES, world

    callbacks = []

    def silent(view, current):
        require(current(), "expired before stub")
        callbacks.append(1)
        return encode(next(x for x in view["options"] if x["action"] == "SILENT"))

    with world() as h:
        for i, event in enumerate(events):
            h.advance(1 + i)
            require(h.business(event), "fixture did not publish")
        h.close_desks()
        a = h.a
        before = a.db.total_changes
        scope = SCOPES[0]
        observer = Attention(a, [scope], enabled=True, mode="selective", judge=silent,
                             receipts=Receipts(h.path.parent / "probe.sqlite"))
        with Resident(observer):
            # Only the background thread runs drain. No employee question,
            # manual scan or direct call to claim, finish or the model.
            with a.cv:
                require(a.cv.wait_for(lambda: observer.stats["covered"] >= len(events), 5),
                        name + ": observer did not cover the input")
                require(not observer.incomplete and not observer.backlog, "partial capture")
            rows = observer.inspect(scope)
            out = dict(case=name, covered=observer.stats["covered"],
                       stub_calls=len(callbacks), candidates=len(rows),
                       gaps=[r["gap"] for r in rows], central=[r["central"] for r in rows])
        require(a.db.total_changes == before, name + ": unexpected Office write")
        return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    args = parser.parse_args()
    root = args.source.resolve(strict=True)
    require((root / "qa_attention_host.py").is_file(), "expected the #39 experiment checkout")
    sys.path.insert(0, str(root))
    for name, events in examples():
        print(json.dumps(run(name, events), sort_keys=True))


if __name__ == "__main__":
    main()
