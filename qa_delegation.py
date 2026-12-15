"""Exercise cross-role decisions on loopback with ten synthetic accounts.

All projections are supplied by a local fixture. No employee or company data,
external connections, message delivery, scheduler, model, or production adapter.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import Path
import tempfile
import time

from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from qa_backend import require
from qa_coordination import Client, loopback


RECIPIENTS = ("lead", "editor")
OTHERS = ("finance1", "finance2", "buyer", "quality", "manager", "export")
# slot: employee, human confirmation, claim, ERP rule
INPUTS = {
    "quantity": (
        "store",
        "stock.required",
        "20",
        dict(view="inventory.available", resource="item-42", unit="kg"),
    ),
    "date": (
        "planner",
        "ship.promised",
        "2032-04-10",
        dict(view="shipping.earliest", resource="order-8"),
    ),
}
PEOPLE = (*RECIPIENTS, "store", "planner", *OTHERS)


@dataclass(frozen=True)
class Case:
    name: str
    available: str | None
    earliest: str | None
    # Independent expected results. Do not use the comparison implementation as the oracle.
    inventory: str
    shipping: str
    unit: str = "kg"
    disputed: bool = False
    share_stock: bool = True


CASES = (
    Case("clear", "30", "2032-04-08", "compatible", "compatible"),
    Case("short", "19.999999", "2032-04-08", "conflict", "compatible"),
    Case("at_both_limits", "20.000000", "2032-04-10", "compatible", "compatible"),
    Case("late", "27", "2032-04-11", "compatible", "conflict"),
    Case("two_constraints", "10", "2032-04-12", "conflict", "conflict"),
    Case("verified_zero", "0", "2032-04-09", "conflict", "compatible"),
    Case("disputed_zero", "0", "2032-04-09", "unverified", "compatible", disputed=True),
    Case(
        "units_do_not_match", "9", "2032-04-08", "unverified", "compatible", unit="lb"
    ),
    Case("missing_both", None, None, "unverified", "unverified"),
    Case("short_without_date", "1", None, "conflict", "unverified"),
    Case("late_without_stock", None, "2032-05-01", "unverified", "conflict"),
    Case("local_only", "1", "2032-04-06", "conflict", "compatible", share_stock=False),
)


def setup(app):
    tokens = app.seed(
        PEOPLE,
        dict(commercial=[*RECIPIENTS, *OTHERS], works=["store", "planner"]),
        [
            ("sign", "commercial", ["lead"]),
            ("desk", "commercial", RECIPIENTS),
            ("store", "works", ["store"]),
            ("planner", "works", ["planner"]),
        ],
    )
    target = app.create("lead", "commercial", "Quotation", "start")["doc"]
    for actor, rights in (
        ("editor", ("edit", "read", "discover")),
        ("manager", ("read", "discover")),
    ):
        for right in rights:
            app.rule(
                "lead", target, "p:" + actor, right, True, None, actor + "-" + right
            )
    docs = {
        slot: app.create(actor, "works", "Private source " + slot, "start")["doc"]
        for slot, (actor, *_) in INPUTS.items()
    }
    app.configure_release(
        "local-operator",
        target,
        "quote",
        "sign",
        "desk",
        [
            dict(slot=slot, team=actor, topic=topic, source=docs[slot], erp=spec)
            for slot, (actor, topic, _, spec) in INPUTS.items()
        ],
        dict(commercial="seller", works="maker"),
        "policy",
    )
    return Client(tokens), target, docs


def exercise(app, client, target, docs, sink):
    call = client.call
    until = time.time() + 240
    scopes, desks, events = {}, {}, {}

    def grant(slot, share):
        actor, _, _, spec = INPUTS[slot]
        scopes[slot] = app.erp.delegate(
            desks[slot],
            document=docs[slot],
            purpose="quote",
            target=target,
            slot=slot,
            resource=spec["resource"],
            view=spec["view"],
            expires=until,
            share_conflict=share,
        )

    for slot, (actor, topic, value, _) in INPUTS.items():
        version = client.issue(actor, docs[slot], "Internal record")
        events[slot] = call(
            actor,
            "field.set",
            doc=docs[slot],
            version=version,
            topic=topic,
            value=value,
            expected=0,
        )["event"]
        desks[slot] = app.erp.workspace(
            client.tokens[actor], "maker", policy_revision="role-1", catalog="d" * 64
        )
        grant(slot, True)

    def post(slot, seq, data):
        spec = INPUTS[slot][3]
        app.erp.post(
            "maker",
            spec["resource"],
            spec["view"],
            seq,
            scope=scopes[slot],
            snapshot=True,
            revision=seq if data is not None else None,
            data=data,
            valid_until=until,
            status="ok" if data is not None else "insufficient_evidence",
        )

    def wave(pool):
        return dict(zip(PEOPLE, pool.map(lambda who: call(who, "briefing"), PEOPLE)))

    def compare(case, views):
        expected = set()
        for slot, result in (("quantity", case.inventory), ("date", case.shipping)):
            who = INPUTS[slot][0]
            obs = call(who, "erp.check", scope=scopes[slot])
            require(
                obs["comparison"] == result
                and bool(obs["anchor"]) == (result == "compatible"),
                case.name + " source decision",
            )
            if result == "conflict":
                expected.add((who, slot))
                if slot != "quantity" or case.share_stock:
                    expected.update((actor, slot) for actor in RECIPIENTS)
            # Missing evidence should ask only the steward to check the source.
            action = {
                "compatible": "decide",
                "conflict": "coordinate",
                "unverified": "check_erp",
            }[result]
            require(
                [x["action"] for x in views[who]["items"]] == [action],
                "private next step",
            )
        seen = []
        for actor, view in views.items():
            for item in view["items"]:
                if item["action"] == "coordinate":
                    labels = [item["slot"]] if "slot" in item else item["affected"]
                    seen.extend((actor, label) for label in labels)
                if actor in RECIPIENTS:
                    require(
                        set(item)
                        <= {
                            "action",
                            "affected",
                            "doc",
                            "purpose",
                            "priority",
                            "change",
                            "ref",
                        }
                        and item["doc"] == target,
                        "target metadata",
                    )
        require(len(seen) == len(set(seen)), "duplicate advice")
        require(set(seen) == expected, case.name + " incorrect routing")
        return dict(
            case=case.name,
            stock_expected=case.inventory,
            date_expected=case.shipping,
            share_stock_conflict=case.share_stock,
            expected=sorted(expected),
            seen=sorted(seen),
        )

    rows = []
    with ThreadPoolExecutor(max_workers=len(PEOPLE)) as pool:
        baseline = wave(pool)
        for seq, case in enumerate(CASES, 1):
            if not case.share_stock:
                grant("quantity", False)
            stock = (
                None
                if case.available is None
                else dict(
                    quantity=case.available,
                    unit=case.unit,
                    review_required=case.disputed,
                )
            )
            shipping = None if case.earliest is None else dict(date=case.earliest)
            # Both are local observations. Hold the same writer lock just for this test
            # so all snapshots see the completed pair, not an intermediate update.
            with app.cv:
                post("quantity", seq, stock)
                post("date", seq, shipping)
            views = wave(pool)
            for name in OTHERS:
                require(
                    views[name] == baseline[name] and not views[name]["items"],
                    "uninvolved view changed",
                )
            rows.append(compare(case, views))
        for who in RECIPIENTS:
            for slot in INPUTS:
                call(who, "erp.check", 404, scope=scopes[slot])
                call(who, "read", 404, doc=docs[slot])
        grant("quantity", True)
        seq = len(CASES) + 1
        post("quantity", seq, dict(quantity="25", unit="kg", review_required=False))
        post("date", seq, dict(date="2032-04-07"))
        home = wave(pool)
        watchers = ("store", "lead", "editor")
        waits = {
            who: pool.submit(
                call, who, "briefing", since=home[who]["revision"], wait_ms=3000
            )
            for who in watchers
        }
        limit = time.monotonic() + 2
        while time.monotonic() < limit:
            with app.cv:
                if app._waiting == set(watchers):
                    break
            time.sleep(0.002)
        else:
            raise RuntimeError("watchers did not all register")
        post("quantity", seq + 1, dict(quantity="12", unit="kg", review_required=False))
        for who, job in waits.items():
            item = job.result(timeout=4)["items"]
            require(
                [r["action"] for r in item] == ["coordinate"],
                "waiting reader missed warning",
            )
        post("quantity", seq + 2, dict(quantity="25", unit="kg", review_required=False))

    def release(slot):
        actor, topic, value, _ = INPUTS[slot]
        (row,) = call(actor, "handover")["items"]
        src = call(actor, "field.get", doc=docs[slot], topic=topic)
        require(
            row["action"] == "decide"
            and row["event"] == events[slot]
            and src["value"] == value
            and src["event"] == row["event"],
            "manual field review",
        )
        require(row.get("check") == "erp.check", "required evidence source")
        proof = call(actor, "erp.check", scope=scopes[slot])
        require(
            all(proof[k] == row[k] for k in ("event", "slot"))
            and proof["target"] == row["doc"],
            "comparison not bound to this exact employee release",
        )
        call(
            actor,
            "basis.decide",
            active=True,
            expires=until - 10,
            anchor=proof["anchor"],
            **{
                k: row[k]
                for k in ("doc", "slot", "source", "event", "version", "expected")
            },
        )

    require(
        call("lead", "basis.get", doc=target)["basis"] is None, "no automatic release"
    )
    release("quantity")
    require(
        call("lead", "basis.get", doc=target)["basis"] is None, "one signature missing"
    )
    release("date")
    head, old, selected = client.prepare(target, "quote")
    require(
        selected == dict(quantity=dict(value="20", unit="kg"), date="2032-04-10"),
        "only employee claims with the agreed unit",
    )
    # Even an unchanged quantity under a different revision needs fresh consent.
    post("quantity", seq + 3, dict(quantity="25", unit="kg", review_required=False))
    call("lead", "deliver", 409, **old)
    require(
        client.actions("lead") == ["recheck"] and not list(sink.root.iterdir()),
        "stale approval",
    )
    release("quantity")
    call("lead", "deliver", 409, **old)
    _, new, final = client.prepare(target, "quote", head=head)
    require(final == selected, "renewed claims")
    sent = call("lead", "deliver", **new)
    require(sent["receipt"] == sink.lookup(new["i"]), "local receipt")
    app.erp.revoke(scopes["date"])
    call("lead", "deliver", 409, **new)
    (need,) = call("lead", "briefing")["items"]
    require(
        need["action"] == "correct_delivery" and need["affected"] == ["date"],
        "correction",
    )
    require(len(list(sink.root.iterdir())) == 1, "duplicate local packet")
    expected = {(r["case"], *v) for r in rows for v in r["expected"]}
    observed = {(r["case"], *v) for r in rows for v in r["seen"]}
    return dict(
        synthetic=True,
        network="loopback",
        live_erp=False,
        model=False,
        accounts=len(PEOPLE),
        cases=rows,
        unit="case, account, input slot",
        expected=len(expected),
        observed=len(observed),
        people_cases=len({(name, actor) for name, actor, _ in observed}),
        missed=len(expected - observed),
        unexpected=len(observed - expected),
        unrelated_views_unchanged=len(OTHERS) * len(rows),
        waiting_readers_returned_on_conflict=len(waits),
        stale_submissions_refused=2,
        local_packets=1,
        after_withdrawal=need["action"],
        external_deliveries=0,
        http_statuses=dict(Counter(str(c["status"]) for c in client.calls)),
    )


def run():
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        app = Office(base / "data", engine=Offline(), workers=0)
        try:
            client, target, docs = setup(app)
            sink = LocalFixtureSink(base / "sink")
            with loopback(app, client, sink):
                return exercise(app, client, target, docs, sink)
        finally:
            app.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = run()
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, sort_keys=True, indent=2)
        stream.write("\n")
    print(json.dumps({k: v for k, v in result.items() if k != "cases"}, sort_keys=True))
