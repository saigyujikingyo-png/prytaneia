"""Synthetic shared stock, delivery commitments and workspace review on one authority."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import io
from itertools import count
import json
from pathlib import Path
import tempfile
import threading
import time

from central import encode
from office_authority import Office, Offline
from office_comparisons import TOPICS
from qa_backend import require, server
from qa_coordination import Client, loopback
from qa_order_signals import units

STAFF = [
    "lead",
    "alternate",
    "sales-a",
    "sales-b",
    "warehouse",
    "buyer",
    "maker",
    "finance",
    "export",
    "observer",
]
REVIEWERS = ["lead", "alternate"]
SELLERS = ["sales-a", "sales-b"]
ROUTED = REVIEWERS + SELLERS + ["warehouse", "finance", "observer"]
SOURCES = ["maker", "buyer", "warehouse"]


class Shop:
    """Trusted setup of ten fictional identities. No credentials in the test outputs."""

    def __init__(self, office):
        self.a = office
        self.n = count(1)
        self.tokens = office.seed(
            STAFF,
            {"orders": STAFF, "inputs": SOURCES},
            [
                ("reviewers", "orders", REVIEWERS),
                (
                    "coordinators",
                    "orders",
                    REVIEWERS + SELLERS + ["warehouse", "finance", "export"],
                ),
                ("routing", "orders", ROUTED),
                ("issuers", "inputs", SOURCES),
            ],
        )

    def nonce(self):
        return f"new-{next(self.n)}"

    def source(self, actor, topic, value):
        a = self.a
        doc = a.create(actor, "inputs", "Restricted " + topic, self.nonce())["doc"]
        v = a.draft(
            actor, doc, io.BytesIO(b"synthetic raw input"), None, "manual", self.nonce()
        )["draft"]
        a.review(actor, doc, v, self.nonce())
        head = a.publish(actor, doc, v, None, self.nonce())["version"]
        item = dict(actor=actor, source=doc, version=head, event=0, topic=topic)
        self.update(item, value)
        return item

    def update(self, item, value):
        item["event"] = self.a.set_field(
            item["actor"],
            item["source"],
            item["topic"],
            item["version"],
            value,
            item["event"],
            self.nonce(),
        )["event"]

    def supply(self, quantity="10", **more):
        return self.source(
            "warehouse",
            "stock.available",
            units(quantity, review_required=False, **more),
        )

    def allow(self, order, person, actions, *, active=True, expires=None):
        for name in actions.split():
            self.a.rule(
                order["seller"],
                order["doc"],
                "p:" + person,
                name,
                active,
                expires,
                self.nonce(),
            )

    def order(
        self,
        supply,
        quantity="6",
        *,
        kind="stock",
        need=None,
        seller="sales-a",
        pool="batch-7",
        purpose="fulfillment",
        full_staff=True,
    ):
        if need is None:
            need = self.source(
                "maker",
                TOPICS[kind][0],
                units(quantity) if kind == "stock" else quantity,
            )
        doc = self.a.create(seller, "orders", "synthetic order", self.nonce())["doc"]
        target = dict(doc=doc, seller=seller, need=need, supply=supply)
        for person in REVIEWERS:
            self.allow(target, person, "discover read edit publish history download")
        if full_staff:
            for person in ("warehouse", "export", "observer"):
                self.allow(target, person, "discover read edit")
            self.allow(target, "finance", "discover read")
        spec = dict(
            id="feasible", kind=kind, team="routing", need="need", supply="supply"
        )
        if kind == "stock":
            spec.update(sku="M7", unit="pcs")
        if pool is not None:
            spec["pool"] = pool
        self.a.configure_release(
            "local-operator",
            doc,
            purpose,
            "reviewers",
            "coordinators",
            [
                dict(
                    slot=key,
                    source=target[key]["source"],
                    topic=target[key]["topic"],
                    team="issuers",
                    **(
                        {"record": target[key]["record"]}
                        if "record" in target[key]
                        else {}
                    ),
                )
                for key in ("need", "supply")
            ],
            {"orders": "operations", "inputs": "factory"},
            self.nonce(),
            checks=[spec],
            reusable=True,
        )
        return target

    def grant(self, order, slot, *, share=True, ttl=600, active=True):
        who = order[slot]["actor"]
        view = self.a.inspect_basis(who, order["doc"], slot)
        return dict(
            doc=order["doc"],
            slot=slot,
            source=view["source"],
            version=view["version"] if active else None,
            event=view["event"] if active else None,
            expected=view["expected"],
            active=active,
            expires=self.a.now() + ttl if active else None,
            nonce=self.nonce(),
            **({"shared": view["shared_offer"]} if active and share else {}),
            **({"anchor": view["anchor"]} if active and view["anchor"] else {}),
        )

    def release(self, order, *slots, **kwargs):
        for slot in slots or ("need", "supply"):
            self.a.attest(order[slot]["actor"], **self.grant(order, slot, **kwargs))

    def basis(self, order, person="lead"):
        return self.a.basis(person, order["doc"])["basis"]


HOUR = 3600


def observe_cache(a, predicate, timeout):
    """QA-only observation. Preparing a cache never wakes production long polls."""
    end = time.monotonic() + timeout
    with a.cv:
        while not predicate():
            left = end - time.monotonic()
            if left <= 0:
                return False
            a.cv.wait(min(0.01, left))
        return True


def ten_desks(client, *, elapsed=None):
    """Each request passes through the actual session and response fences."""
    barrier = threading.Barrier(len(STAFF))

    def read(person):
        reader = Client({person: client.tokens[person]})
        reader.port = client.port
        barrier.wait(8)
        plan = reader.call(person, "workday.get")
        return person, plan, reader.calls[0]["ns"]

    with ThreadPoolExecutor(max_workers=len(STAFF)) as pool:
        rows = list(pool.map(read, STAFF))
    if elapsed is not None:
        elapsed.update({p: ns for p, _, ns in rows})
    return {p: day for p, day, _ in rows}


def _items(day, key):
    return [i for i in day["briefing"]["items"] if key in i]


def _eligible(views, kind):
    return sorted(
        who
        for who, day in views.items()
        if any(i["shared"] == kind for i in _items(day, "shared"))
    )


def interested_desks(a, client, partial, update):
    """Observe real open reads. Only currently routed desks may receive the join."""

    def wait(who):
        reader = Client({who: client.tokens[who]})
        reader.port = client.port
        return reader.call(
            who, "briefing", since=partial[who]["briefing"]["revision"], wait_ms=1800
        )

    with ThreadPoolExecutor(max_workers=len(STAFF)) as pool:
        responses = {who: pool.submit(wait, who) for who in STAFF}
        require(
            observe_cache(a, lambda: a._waiting == set(STAFF), 3),
            "missing pending read",
        )
        update()
        after = {who: future.result() for who, future in responses.items()}
    unchanged = sorted(
        who for who, item in after.items() if item == partial[who]["briefing"]
    )
    require(
        "sales-a" in unchanged and "finance" in unchanged, "unrelated observer changed"
    )
    observed = sorted(
        who
        for who, item in after.items()
        if any(i.get("shared") == "stock" for i in item["items"])
    )
    return dict(pending=len(responses), shared=observed, unchanged=unchanged)


def evening(shop, client, now):
    a = shop.a
    # One supply confirmation is used by two different sellers.
    stock = shop.supply("10")
    left, right = (shop.order(stock, "6", seller=who) for who in SELLERS)
    expected = sorted(REVIEWERS + ["warehouse"])

    def release(order, slot, share, ttl=14 * HOUR):
        who = order[slot]["actor"]
        view = client.call(who, "basis.inspect", doc=order["doc"], slot=slot)
        grant = shop.grant(order, slot, share=share, ttl=ttl)
        if share:
            require(grant["shared"] == view["shared_offer"], "different approval")
        client.call(who, "basis.decide", **grant)

    for order in (left, right):
        for slot in ("supply", "need"):
            release(order, slot, False)
        (row,) = client.call("lead", "basis.get", doc=order["doc"])["checks"]
        require(row["state"] == "aligned", "individual feasibility")
    plain = ten_desks(client)
    require(not _eligible(plain, "stock"), "old releases inferred consent")
    for order, slot in ((left, "supply"), (left, "need"), (right, "need")):
        release(order, slot, True)
    partial = ten_desks(client)
    require(not _eligible(partial, "stock"), "one unapproved contribution")
    notified = interested_desks(
        a, client, partial, lambda: release(right, "supply", True)
    )
    require(notified["shared"] == expected, "wrong live observers")
    shared = ten_desks(client)
    require(_eligible(shared, "stock") == expected, "shared stock desks")
    for person in expected:
        (alert,) = _items(shared[person], "shared")
        result = client.call(person, "shared.get", ref=alert["ref"])
        require(
            (result["requested"], result["available"], result["shortfall"])
            == ("12", "10", "2"),
            "aggregate shortfall",
        )
        require(
            {o["doc"] for d in result["demands"] for o in d["orders"]}
            == {left["doc"], right["doc"]},
            "contributing orders",
        )
    old = _items(shared["lead"], "shared")[0]["ref"]
    client.call("sales-a", "shared.get", 404, ref=old)

    # Two late orders share one expected arrival, one can still ship.
    incoming = shop.source("buyer", "purchase.expected_on", "2032-04-10")
    affected = []
    for day in ("04", "09", "11"):
        order = shop.order(incoming, "2032-04-" + day, kind="materials", pool="arrival")
        release(order, "need", True)
        release(order, "supply", True, 9 * HOUR if day == "04" else 14 * HOUR)
        affected.append(order)
    doc = left["doc"]
    seller = left["seller"]
    private = client.call(
        seller,
        "space.put",
        title="private working name",
        body=base64.b64encode(b"submitted draft").decode(),
        ttl=HOUR,
        nonce=shop.nonce(),
    )["item"]
    draft = client.call(
        seller, "space.draft", item=private, doc=doc, parent=None, nonce=shop.nonce()
    )["draft"]
    basis = client.call(seller, "basis.get", doc=doc)["basis"]
    request = dict(
        doc=doc,
        draft=draft,
        basis=basis,
        reviewer="lead",
        expires=now[0] + 12 * HOUR,
        nonce=shop.nonce(),
    )
    invitation = client.call(seller, "review.invite", **request)
    require(
        invitation == client.call(seller, "review.invite", **request),
        "unstable receipt",
    )
    client.call("lead", "space.get", 404, item=private)
    client.call("finance", "space.reviews", 404, **invitation)
    schedule = dict(lead=10, warehouse=10)
    for who, hours in schedule.items():
        view = client.call(who, "briefing")
        client.call(
            who,
            "briefing.mark",
            revision=view["revision"],
            nonce=shop.nonce(),
            return_at=now[0] + hours * HOUR,
        )
    cutoff = a.checkpoint()
    a.enable_preparation()
    with a.cv:
        require(
            observe_cache(a, lambda: set(a._prepared) == set(schedule), 4),
            "offline preparation",
        )
        initial = dict(a._prepared)
    marked = ten_desks(client)
    # One seller owns both late orders, unlike the two separate stock desks.
    require(
        _eligible(marked, "materials") == sorted(expected + ["sales-a"]), "late desks"
    )
    require(a.checkpoint() == cutoff, "unexpected side effect of preparation")
    for who in schedule:
        day = marked[who]
        require(day["revision"] == initial[who][0], "missed prepared view")
        require(len(day["before_return"]) == 1, "missing expiry")
        (warning,) = day["reminders"]
        require(
            warning["doc"] == affected[0]["doc"] and warning["slot"] == "supply",
            "wrong expiring input",
        )
        for secret in (
            "private working name",
            private,
            doc,
            stock["source"],
            draft,
            invitation["assignment"],
        ):
            require(secret not in initial[who][1], "sensitive cache entry")
    day = marked["lead"]
    (bundle,) = [row for row in day["agenda"] if len(row["refs"]) == 3]
    require(bundle["action"] == "coordinate", "late coalescing")
    require(
        client.call("lead", "shared.get", ref=bundle["refs"][0])["orders"] == 2,
        "wrong late orders",
    )
    (handoff,) = [r for r in day["agenda"] if r["action"] == "consider_review"]
    require(len(handoff["refs"]) == 2, "duplicate review reminder")
    require(
        sum(bool(_items(x, "assignment")) for x in marked.values()) == 2,
        "wrong review audience",
    )
    require("private working name" not in encode(marked), "workspace title in agenda")

    # Test the live state behind the order. At nine hours no login is valid.
    with a.cv:
        now[0] += 9 * HOUR
        a.cv.notify_all()
        require(
            observe_cache(
                a,
                lambda: all(
                    a._prepared.get(k, [None])[0] != initial[k][0] and k in a._prepared
                    for k in schedule
                ),
                4,
            ),
            "expiry without session",
        )
        offline_actions = a.checkpoint() - cutoff
        require(offline_actions == 0, "writes while offline")
    for who in STAFF:
        client.call(who, "workday.get", 401)
    with a.cv:
        now[0] += HOUR
    for person in STAFF:
        client.tokens[person] = a.rotate_token(person)
    morning = ten_desks(client)
    require(
        _eligible(morning, "stock") == expected and not _eligible(morning, "materials"),
        "overnight changes",
    )
    require(not morning["lead"]["before_return"], "expired advance warning")
    require(
        any(
            t["doc"] == affected[0]["doc"] and t["action"] == "await_inputs"
            for t in morning["lead"]["briefing"]["items"]
        ),
        "expired input did not surface",
    )
    require(len(_items(morning["lead"], "assignment")) == 1, "lost submitted branch")
    require(
        client.call("lead", "read", doc=doc, v=draft)["text"] == "submitted draft",
        "handoff content",
    )
    client.call("lead", "shared.get", 404, ref=bundle["refs"][0])
    client.call("lead", "space.get", 404, item=private)
    desk = client.call("lead", "space.reviews", **invitation)
    accept = dict(
        invitation, response="accept", revision=desk["revision"], nonce=shop.nonce()
    )
    client.call("lead", "review.respond", **accept)
    require(
        not a.one("SELECT 1 FROM reviews WHERE draft=?", (draft,)),
        "acceptance caused approval",
    )
    stats = dict(
        staff=len(STAFF),
        synthetic=True,
        model="off",
        external_effects=0,
        stock=dict(
            aligned_individually=2,
            authorized_contributions=[0, 3, 4],
            observers=[_eligible(view, "stock") for view in (plain, partial, shared)],
            requested=result["requested"],
            available=result["available"],
            shortfall=result["shortfall"],
        ),
        late=dict(
            orders=len(affected),
            affected=2,
            consolidated_refs=len(bundle["refs"]),
            before=_eligible(marked, "materials"),
            after=_eligible(morning, "materials"),
        ),
        shift=dict(
            hours=10,
            planned=sorted(schedule),
            expired_sessions_rejected=len(STAFF),
            offline_actions=offline_actions,
            expiring_per_opted_in_user=1,
        ),
        request=dict(
            recipients_including_author=2,
            consolidated_refs=len(handoff["refs"]),
            private_workspace_denied=True,
            accepted_without_approval=True,
        ),
        ten_person_http_rounds=5,
        live_reads=notified,
    )
    return stats, desk


def after_restart(root, client, desk):
    """Use the shipping CLI to recover a pending handoff and recheck every right."""
    waits = []
    with server(root, waits) as port:
        client.port = port
        key = dict(assignment=desk["assignment"])
        current = client.call("lead", "space.reviews", **key)
        require(
            current["stage"] == "accepted" and current["draft"] == desk["draft"],
            "missing after restart",
        )
        doc = desk["doc"]
        before = client.call("lead", "basis.get", doc=doc)
        require(
            before["head"] is None and before["basis"] == desk["basis"],
            "automatic publication",
        )
        receipt = client.call(
            "lead", "review", doc=doc, draft=desk["draft"], basis=desk["basis"], **key
        )
        require(receipt["reviewed"] == desk["draft"], "missing proof")
        require(
            client.call("lead", "basis.get", doc=doc)["head"] is None,
            "review published",
        )
        require(not client.call("lead", "space.reviews")["items"], "stale invitation")
        version = client.call(
            "lead", "publish", doc=doc, v=desk["draft"], expected=None
        )["version"]
        require(
            client.call("sales-a", "basis.get", doc=doc)["head"] == version,
            "publication missing",
        )
        require(
            not client.call("sales-a", "space.reviews")["items"], "author cue stale"
        )
    return dict(
        cli_wait=waits,
        accepted_restored=True,
        explicit_reviews=1,
        explicit_internal_publications=1,
    )


def run():
    with tempfile.TemporaryDirectory() as d:
        # Finish the synthetic shift near wall time for the separate CLI.
        now = [time.time() - 10 * HOUR]
        a = Office(d, Offline(), workers=0, clock=lambda: now[0])
        try:
            shop = Shop(a)
            client = Client(shop.tokens)
            with loopback(a, client, None):
                result, desk = evening(shop, client, now)
        finally:
            a.stop()
        result["after_restart"] = after_restart(Path(d), client, desk)
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    result = run()
    with args.out.open("x") as f:
        json.dump(result, f, sort_keys=True, indent=2)
        f.write("\n")
    print(json.dumps(result, sort_keys=True))
