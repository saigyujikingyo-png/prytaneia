"""Paired synthetic orders, ten actual HTTP identities, no inference or external ERP."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading

from central import encode
from office_authority import Office, Offline
from qa_backend import require
from qa_coordination import Client, loopback

STAFF = [
    "sales",
    "production",
    "buyer",
    "warehouse",
    "export",
    "quality",
    "finance1",
    "finance2",
    "manager",
    "admin",
]
INPUTS = {
    "promise": ("sales", "ship.promised"),
    "ready": ("production", "ship.earliest"),
    "start": ("production", "production.need_by"),
    "arrival": ("buyer", "purchase.expected_on"),
    "demand": ("production", "stock.request"),
    "available": ("warehouse", "stock.available"),
    "inspection": ("quality", "quality.status"),
}
RULES = [
    dict(
        id="shipment", kind="dispatch", team="shipping", need="promise", supply="ready"
    ),
    dict(id="parts", kind="materials", team="sourcing", need="start", supply="arrival"),
    dict(
        id="balance",
        kind="stock",
        team="picking",
        need="demand",
        supply="available",
        sku="M7",
        unit="pcs",
    ),
]
ROUTES = {
    "shipment": {"sales", "production"},
    "parts": {"production", "buyer"},
    "balance": {"production", "warehouse"},
}


def units(qty, **extra):
    return encode(dict({"sku": "M7", "unit": "pcs", "quantity": qty}, **extra))


def setup(a, enabled):
    people = list(dict.fromkeys(who for who, _ in INPUTS.values()))
    tokens = a.seed(
        STAFF,
        dict(order=STAFF, source=people),
        [
            ("approvers", "order", ["sales"]),
            ("desk", "order", STAFF[:5] + ["finance1"]),
            ("shipping", "order", ["sales", "production", "manager", "finance1"]),
            ("sourcing", "order", ["production", "buyer"]),
            ("picking", "order", ["production", "warehouse"]),
            ("issuers", "source", people),
        ],
    )
    target = a.create("sales", "order", "Order 71", "target")["doc"]
    for who in STAFF[1:5] + ["manager", "finance1"]:
        for right in ("read",) if who == "finance1" else ("read", "edit"):
            a.rule(
                "sales",
                target,
                "p:" + who,
                right,
                True,
                None,
                "right-" + who + "-" + right,
            )
    rows = {
        name: dict(
            slot=name,
            topic=topic,
            team="issuers",
            source=a.create(who, "source", name, "in-" + name)["doc"],
        )
        for name, (who, topic) in INPUTS.items()
    }
    a.configure_release(
        "local-operator",
        target,
        "order",
        "approvers",
        "desk",
        list(rows.values()),
        {"source": "ops", "order": "sales"},
        "configure",
        checks=RULES if enabled else None,
    )
    return Client(tokens), target, rows


def exercise(a, client, target, rows, now, enabled):
    heads, events, decisions = {}, {}, {}
    for k, r in rows.items():
        heads[k] = client.issue(INPUTS[k][0], r["source"], "synthetic " + k)

    def confirm(key, text):
        r = rows[key]
        events[key] = client.call(
            INPUTS[key][0],
            "field.set",
            doc=r["source"],
            version=heads[key],
            topic=r["topic"],
            value=text,
            expected=events.get(key, 0),
        )["event"]

    def release(key, ttl=600):
        decisions[key] = client.call(
            INPUTS[key][0],
            "basis.decide",
            doc=target,
            slot=key,
            source=rows[key]["source"],
            version=heads[key] if ttl else None,
            event=events[key] if ttl else None,
            active=bool(ttl),
            expires=now[0] + ttl if ttl else None,
            expected=decisions.get(key, 0),
        )["decision"]

    def update(key, text, ttl=600):
        confirm(key, text)
        release(key, ttl)

    views = []
    readers = {person: Client({person: client.tokens[person]}) for person in STAFF}
    for reader in readers.values():
        reader.port = client.port

    def observe(person):
        gate.wait(8)
        brief = readers[person].call(person, "briefing")
        results = []
        for task in brief["items"]:
            if "comparison" in task:
                require(
                    set(task)
                    == {
                        "doc",
                        "purpose",
                        "action",
                        "comparison",
                        "priority",
                        "change",
                        "ref",
                    },
                    "summary disclosure",
                )
                require(task["doc"] == target, "wrong order")
                detail = readers[person].call(
                    person,
                    "comparison.get",
                    doc=target,
                    comparison=task["comparison"],
                    ref=task["ref"],
                )
                require(detail["id"] == task["comparison"], "mixed alert")
                if task["action"] == "coordinate":
                    require(
                        detail["state"] == "conflict"
                        and set(detail["values"]) == {detail["need"], detail["supply"]},
                        "bad pair",
                    )
                else:
                    require(
                        detail["state"] == "unverified" and "values" not in detail,
                        "bad input disclosure",
                    )
                results.append([task["comparison"], task["action"]])
        return sorted(results)

    with ThreadPoolExecutor(len(STAFF)) as pool:

        def sample(name, expected, *, ready=False):
            nonlocal gate
            gate = threading.Barrier(len(STAFF))
            before = a.checkpoint()
            actual = dict(zip(STAFF, pool.map(observe, STAFF), strict=True))
            required = {
                user: sorted(
                    [k, action]
                    for k, action in expected.items()
                    if user in ROUTES[k] and enabled
                )
                for user in STAFF
            }
            require(actual == required, "recipient or state: " + name)
            basis = client.call("production", "basis.get", doc=target)
            require(
                bool(basis["basis"]) == ready, "incorrect approval boundary: " + name
            )
            expanded = basis.get("checks", [])
            details = {v["id"]: v["state"] for v in expanded}
            if enabled:
                require(set(details) == set(ROUTES), "partial comparison inventory")
                require(
                    {k for k, v in details.items() if v in ("conflict", "unverified")}
                    == set(expected),
                    "expansion differs",
                )
            else:
                require(not details, "unconfigured comparison")
            require(before == a.checkpoint(), "observation changed ledger")
            views.append(
                dict(
                    phase=name, all_released=ready, per_person=actual, expanded=expanded
                )
            )

        gate = None
        update("ready", "2032-04-12")
        update("start", "2032-04-08")
        update("demand", units("20"))
        sample("one_side", {})
        update("promise", "2032-04-10")
        late = {"shipment": "coordinate"}
        sample("sales_promised", late)
        update("arrival", "2032-04-09")
        pair = {**late, "parts": "coordinate"}
        sample("purchase_late", pair)
        update("available", units("0", review_required=True))
        sample("stock_disputed", {**pair, "balance": "check_inputs"})
        update("available", units("0", review_required=False))
        all_three = {**pair, "balance": "coordinate"}
        sample("stock_checked_zero", all_three)
        update("inspection", "accepted")
        sample("all_signed", all_three, ready=True)
        release("promise", 0)
        sample("promise_withdrawn", dict(parts="coordinate", balance="coordinate"))
        update("promise", "2032-04-12")
        sample(
            "dispatch_equal", dict(parts="coordinate", balance="coordinate"), ready=True
        )
        update("arrival", "2032-04-07")
        sample("parts_early", dict(balance="coordinate"), ready=True)
        update("available", units("20", unit="kg", review_required=False))
        sample("wrong_unit", dict(balance="check_inputs"), ready=True)
        update("available", units("20", review_required=False))
        sample("equal_stock", {}, ready=True)
        update("ready", "2032-02-31")
        sample("bad_date", dict(shipment="check_inputs"), ready=True)
        confirm("ready", "2032-04-15")
        sample("new_not_released", {})
        release("ready", 4)
        sample("fresh_late", late, ready=True)
        now[0] += 4
        sample("expiry", {})
        update("ready", "2032-04-10")
        sample("settled", {}, ready=True)

    require(not a.one("SELECT 1 FROM proposals"), "unexpected proposal")
    require(
        not a.one("SELECT 1 FROM versions WHERE doc=?", (target,)),
        "unexpected business write",
    )
    require(not a.one("SELECT 1 FROM attempts"), "unexpected model call")
    reads = sum(c["operation"] == "briefing" for r in readers.values() for c in r.calls)
    details = sum(
        c["operation"] == "comparison.get" for r in readers.values() for c in r.calls
    )
    require(reads == len(STAFF) * len(views), "missing observation")
    require(details == (40 if enabled else 0), "unexpected detail count")
    return views, dict(briefings=reads, single_pair_reads=details)


def run():
    result = {"synthetic": True, "model": "off", "employee_count": len(STAFF)}
    result["requests"] = {}
    for enabled in (False, True):
        with tempfile.TemporaryDirectory() as d:
            now = [2_000_000_000.0]
            a = Office(d, Offline(), workers=0, clock=lambda: now[0])
            try:
                client, target, rows = setup(a, enabled)
                with loopback(a, client, None):
                    views, requests = exercise(a, client, target, rows, now, enabled)
            finally:
                a.stop()
        arm = "routed" if enabled else "original"
        result[arm] = views
        result["requests"][arm] = requests
    for old, new in zip(result["original"], result["routed"], strict=True):
        require(
            (old["phase"], old["all_released"]) == (new["phase"], new["all_released"]),
            "unpaired observation",
        )
    counts = {"coordinate": 0, "check_inputs": 0, "early_conflicts": 0}
    episodes = {"coordinate": 0, "check_inputs": 0, "early_conflicts": 0}
    previous = set()
    for step in result["routed"]:
        # Count observed transitions per rule and action, once across all
        # routed people. A persistent alert is not a new incident each read.
        current = {
            (rule, state)
            for messages in step["per_person"].values()
            for rule, state in messages
        }
        started = sorted(current - previous)
        step["began"] = started
        step["ended"] = sorted(previous - current)
        for _, state in started:
            episodes[state] += 1
            if state == "coordinate" and not step["all_released"]:
                episodes["early_conflicts"] += 1
        previous = current
        for messages in step["per_person"].values():
            for check, state in messages:
                counts[state] += 1
                if state == "coordinate" and not step["all_released"]:
                    counts["early_conflicts"] += 1
    require(not previous, "stale alerts after settlement")
    require(
        episodes == {"coordinate": 4, "check_inputs": 3, "early_conflicts": 3},
        "incident count",
    )
    result["observed_episodes"] = episodes
    result["person_check_snapshots"] = counts
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    result = run()
    with parser.parse_args().out.open("x") as f:
        json.dump(result, f, sort_keys=True, indent=2)
        f.write("\n")
    print(
        json.dumps(
            {k: result[k] for k in ("person_check_snapshots", "observed_episodes")}
        )
    )
