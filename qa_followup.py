"""Ten synthetic desks, an overnight shortage and an already delivered notice."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import tempfile
import time

from office_authority import Office, Offline
from qa_backend import require, server
from qa_coordination import Client
from qa_dependency_map import receipt
from qa_order_signals import units
from qa_shared_work import REVIEWERS, SELLERS, STAFF, Shop, ten_desks

COORDINATORS = sorted(REVIEWERS + ["warehouse"])


def provision(root):
    """Only the setup authority grants access. Exercise all later work over HTTP."""
    office = Office(root, Offline(), workers=0)
    try:
        shop = Shop(office)
        stock = shop.supply("10")
        orders = [shop.order(stock, "6", seller=s) for s in SELLERS]
        for order in orders:
            shop.release(order, ttl=3600)
        supply = shop.source("maker", "ship.earliest", "2032-04-12")
        promised = shop.source("buyer", "ship.promised", "2032-04-10")
        dispatch = shop.order(supply, need=promised, kind="dispatch", pool=None)
        shop.release(dispatch, ttl=3600, share=False)
        return Client(shop.tokens), orders, dispatch
    finally:
        office.stop()


def row(day, key="shared"):
    (item,) = [x for x in day["briefing"]["items"] if key in x]
    return item


def preview(client, who, *, key="shared"):
    desk = client.call(who, "workday.get")
    return client.call(who, "followup.preview", ref=row(desk, key)["ref"])


def pointer(view):
    return {k: view[k] for k in ("ref", "pin")}


def take(client, who, name, *, key="shared"):
    view = preview(client, who, key=key)
    require(view["state"] == "open" and view["handler_on_take"] == who, "wrong owner")
    return client.call(
        who, "followup.take", **pointer(view), check_at=time.time() + 600, nonce=name
    )["case"]


def inspect_desks(desks, urgent):
    priorities = {}
    for who, day in desks.items():
        signals = [x for x in day["briefing"]["items"] if "shared" in x]
        if who in COORDINATORS:
            (cue,) = signals
            require(
                cue["action"] == "coordinate" and cue["orders"] == 2, "lost shared work"
            )
            require(cue["priority"] == (2 if who in urgent else 4), "priority")
            priorities[who] = cue["priority"]
        else:
            require(not signals, "hidden job reached an unrelated desk")
    require(sorted(priorities) == COORDINATORS, "lost readers")
    return priorities


def update(client, item, value):
    item["event"] = client.call(
        item["actor"],
        "field.set",
        doc=item["source"],
        topic=item["topic"],
        version=item["version"],
        value=value,
        expected=item["event"],
    )["event"]


def clear_for(client, order, *, shared=True):
    who = order["supply"]["actor"]
    key = dict(doc=order["doc"], slot="supply")
    current = client.call(who, "basis.inspect", **key)
    client.call(
        who,
        "basis.decide",
        **key,
        active=True,
        expected=current["expected"],
        expires=time.time() + 3600,
        source=current["source"],
        event=current["event"],
        version=current["version"],
        **({"shared": current["shared_offer"]} if shared else {}),
    )


def notice(client, doc, text):
    record = client.call("lead", "basis.get", doc=doc)
    version = client.issue(
        "sales-a", doc, text, basis=record["basis"], parent=record["head"]
    )
    p = client.call(
        "lead",
        "propose",
        doc=doc,
        v=version,
        dest="fixture:inbox",
        purpose="fulfillment",
        body=text,
        expiry=time.time() + 300,
    )
    command = dict(i=p["proposal"], digest=p["digest"])
    client.call("lead", "approve", **command)
    return command


def exercise(data):
    exits = []
    c, orders, dispatch = provision(data)
    stock = orders[0]["supply"]
    doc = dispatch["doc"]
    priorities = {}
    transitions = []
    delivery = []
    waves = 0

    def snapshot(label, urgent):
        nonlocal waves
        desks = ten_desks(c)
        waves += 1
        priorities[label] = inspect_desks(desks, urgent)
        return desks

    def check(who, case, expected, history):
        mine = c.call(who, "followup.mine")
        summary = next(i for i in mine["items"] if i["case"] == case)
        result = c.call(who, "followup.get", case=case)
        require(
            summary["state"] == expected == result["state"], "inconsistent follow-up"
        )
        require(("proof" in result) == (expected == "verified"), "unearned proof")
        history.append(result["state"])
        return result.get("proof")

    with server(data, exits, fixture_sink=True) as c.port:
        original = notice(c, doc, "Notice of possible delay to April 12")
        old_receipt = receipt(c, "lead", original, data)
        date_case = take(c, "alternate", "follow-date", key="comparison")
        initial = snapshot("open", COORDINATORS)
        shared = c.call("lead", "shared.get", ref=row(initial["lead"])["ref"])
        require(shared["shortfall"] == "2", "expected two missing pieces")
        for order in orders:
            (test,) = c.call("lead", "basis.get", doc=order["doc"])["checks"]
            require(test["state"] == "aligned", "wrong individual demand")
        case = take(c, "lead", "follow-stock")
        snapshot("taken", ["lead"])
        view = preview(c, "lead")
        c.call(
            "lead",
            "followup.wait",
            **pointer(view),
            doc=orders[0]["doc"],
            slot="supply",
            nonce="await-stock",
        )
        waiting = snapshot("waiting", ["warehouse"])
        for who in set(STAFF) - set(COORDINATORS):
            require(initial[who] == waiting[who], "unrelated desk changed")
        require(row(waiting["warehouse"])["followup"]["can_help"], "no supplier")
        require(preview(c, "warehouse")["handler"] == "lead", "no volunteer")
        previous = row(waiting["lead"])["ref"]
        c.call(
            "lead",
            "briefing.mark",
            revision=waiting["lead"]["briefing"]["revision"],
            return_at=time.time() + 900,
            nonce="leave",
        )
    with server(data, exits, fixture_sink=True) as c.port:
        day = snapshot("after_restart", ["warehouse"])["lead"]
        cue = row(day)
        require(
            cue["change"] == "ongoing" and cue["ref"] in day["before_return"],
            "lost commitment or unnecessary repeat",
        )
        c.call("lead", "followup.preview", 404, ref=previous)
        check("lead", case, "waiting", transitions)
        # Updating one card cannot count as receiving two new clearances.
        update(c, stock, units("12", review_required=False))
        clear_for(c, orders[0])
        check("lead", case, "unverified", transitions)
        clear_for(c, orders[1])
        proof = check("lead", case, "verified", transitions)
        check("alternate", date_case, "handling", delivery)
        update(c, dispatch["supply"], "2032-04-10")
        clear_for(c, dispatch, shared=False)
        check("alternate", date_case, "correct_delivery", delivery)
        correction = notice(c, doc, "Correction to dispatch on April 10")
        check("alternate", date_case, "correct_delivery", delivery)
        require(
            c.call("lead", "workday.get")["agenda"][0]["action"] == "correct_delivery",
            "missing correction",
        )
        require(len(list((data / "fixture-sink").iterdir())) == 1, "silent delivery")
    with server(data, exits, fixture_sink=True) as c.port:
        require(
            check("lead", case, "verified", transitions) == proof,
            "unexpected proof change",
        )
        check("alternate", date_case, "correct_delivery", delivery)
        receipt(c, "lead", correction, data)
        check("alternate", date_case, "verified", delivery)
        messages = data / "fixture-sink"
        require(
            {p.name for p in messages.iterdir()} == {original["i"], correction["i"]},
            "wrong receipt set",
        )
        require(
            hashlib.sha256((messages / original["i"]).read_bytes()).hexdigest()
            == old_receipt,
            "original evidence changed",
        )
        update(c, stock, units("9", review_required=False))
        for order in orders:
            clear_for(c, order)
        check("lead", case, "changed", transitions)
        snapshot("new_shortage", COORDINATORS)
        require(
            preview(c, "alternate")["state"] == "open", "stale claim suppressed warning"
        )
    require(exits == [0, 0, 0], "unclean shutdown")
    return dict(
        synthetic=True,
        model="off",
        service_exits=exits,
        staff=len(STAFF),
        shared_stock=dict(
            priorities=priorities,
            individual_orders_aligned=len(orders),
            original_shortfall=shared["shortfall"],
            receipt_states=transitions,
            unrelated_desks_unchanged=len(STAFF) - len(COORDINATORS),
        ),
        shipping=dict(
            receipt_states=delivery, local_fixture_receipts=2, original_preserved=True
        ),
        http=dict(
            ten_desk_reads=waves * len(STAFF),
            other_calls=dict(Counter(x["status"] for x in c.calls)),
        ),
    )


def run():
    with tempfile.TemporaryDirectory() as d:
        return exercise(Path(d))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    result = run()
    with args.out.open("x") as f:
        json.dump(result, f, sort_keys=True, indent=2)
        f.write("\n")
    print(json.dumps(result, sort_keys=True))
