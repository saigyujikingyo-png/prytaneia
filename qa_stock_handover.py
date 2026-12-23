"""Cross a synthetic night with fresh Office sessions and two real inventory proofs.

The shift clock advances explicitly. TLS, service stops and requests are real,
on loopback. No customer, device, external message or inventory write involved.
"""

from contextlib import contextmanager, ExitStack
from dataclasses import replace
import json
from pathlib import Path
import secrets
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_files import sha
from qa_backend import require
from qa_coordination import Client
from qa_stock_groups import (
    Partner,
    TEAM,
    Trial,
    VISIBLE,
    intake,
    notified,
    opened,
    register,
    reply,
    setup_source,
    signals,
    store,
)


SCOPE = sha(b"synthetic owner / same allocation pool / delivery week 12")


def review(f, actor, case):
    return f.client.call(actor, "followup.get", case=case)


def preview(f, actor):
    (cue,) = signals(f.client.call(actor, "workday.get"))
    return f.client.call(actor, "followup.preview", ref=cue["ref"])


def take(f, actor, until, nonce, *, view=None, status=200):
    v = view or preview(f, actor)
    return f.client.call(
        actor,
        "followup.take",
        status,
        ref=v["ref"],
        pin=v["pin"],
        check_at=until,
        nonce=nonce,
    )


def private(day):
    return [i for i in day["briefing"]["items"] if i["action"] == "review_inventory"]


def active(panel):
    return sorted(
        p
        for p, d in panel.items()
        if any(i["priority"] < 4 for i in signals(d) + private(d))
    )


def provision(f, *, scope=SCOPE, available=None, replace_grants=True):
    if available:
        for n, o in enumerate(f.orders, 1):
            f.provider.book.change(reply(o.quantity, available), source=n)
    if replace_grants:
        f.grant()
    g = f.plan(review_scope=scope)
    f.approve(g)
    f.offer(g)
    return g


class Shifts:
    """The issuer and its own ledger remain separate across Office restarts."""

    def __init__(self, root, stack):
        self.root = root
        self.now = 1800000000.0
        self.turn = 0
        self.calls = []
        self.provider = p = Partner(root)
        p.book.clock = self.clock
        with store(root, clock=self.clock) as app:
            self.orders = register(app, ("30", "20"), False)
            o = self.orders[0]
            self.client, self.routes = p.configure(
                stack,
                app,
                root,
                o.source,
                o.item,
                reply(o.quantity, "42"),
                b"",
                quantity=o.quantity,
            )
            setup_source(p, self.client.tokens, self.orders, "42")

    def clock(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds

    def relogin(self):
        p = self.provider
        prior = self.client.tokens
        for token in prior.values():
            p.tokens[token]["active"] = False
        with store(self.root, clock=self.clock) as app:
            new = {name: p.credential(app, name) for name in TEAM}
        for i, o in enumerate(self.orders, 1):
            token = new[o.actor]
            auth = p.tokens[token]
            p.sources[token] = {o.source: i}
            with p.book.transaction() as db:
                previous = p.book._current(db, i)
            fresh = replace(
                previous,
                session=sha(encode(["office.session", p.owner, auth["jti"]]).encode()),
                generation=sha(secrets.token_bytes(32)),
                expires=auth["exp"],
            )
            p.book.authorize(fresh, source=i)
        self.client = Client(new)

    @contextmanager
    def shift(self):
        if self.turn:
            self.relogin()
        self.turn += 1
        c = self.client
        with opened(self.root, c, self.routes, clock=self.clock) as (
            app,
            port,
            session,
            desk,
            _,
        ):
            for name in TEAM:
                if name != "qa":
                    ref = c.call(name, "workspace.open")["session"]
                    for o in self.orders[1:]:
                        if o.actor == name:
                            person = port.workspaces.for_host(ref)
                            o.session = person.ref
                            o.desk = app.erp.workspace(
                                person.token,
                                o.item.company,
                                policy_revision="plan-1",
                                catalog=o.item.catalog,
                            )
            # Opening a workstation is not approval to reload any order.
            self.orders[0].desk = desk
            self.orders[0].session = session.ref
            yield Trial(app, c, port, self.provider, self.orders)
            self.calls.extend(c.calls)

    def load(self, f):
        for o in f.orders:
            session = f.port.workspaces.for_host(o.session)
            intake(f.app, f.client, session, o, generation=self.turn)
        f.grant()


def night():
    with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
        shifts = Shifts(Path(d), stack)
        book = shifts.provider.book
        claimed = []

        def record(f):
            claimed.extend(
                (order.scope, source) for source, order in enumerate(f.orders, 1)
            )

        due = shifts.now + 12 * 3600
        with shifts.shift() as f:
            shifts.load(f)
            g = f.pair(review_scope=SCOPE)
            record(f)
            c = f.client
            before = f.panel()
            lead = take(f, "lead", due, "night")["case"]
            after = f.panel()
            require(
                notified(before) == list(VISIBLE) and active(after) == ["lead"],
                "duplicate requests",
            )
            unchanged = sum(before[p] == after[p] for p in TEAM)
            require(unchanged == 7, "unrelated change")
            plan = c.call("lead", "workday.get", return_at=due + 1)
            (first,) = signals(plan)
            require(first["ref"] in plan["before_return"], "review before return")
            c.call(
                "lead",
                "briefing.mark",
                revision=plan["briefing"]["revision"],
                return_at=due + 1,
                nonce="leave",
            )
            old = [(o.session, o.scope, o.run, o.handle) for o in f.orders]
        shifts.advance(13 * 3600)
        with shifts.shift() as f:
            c = f.client
            day = f.panel()
            require(
                active(day) == ["lead"] and not notified(day),
                "a saved figure resurfaced",
            )
            mine = day["lead"]
            (cue,) = private(mine)
            link = c.call(
                "lead", "workday.trace", revision=mine["revision"], ref=cue["ref"]
            )
            require(
                link == dict(kind="stock_review", case=lead, operation="followup.get"),
                "unsafe trace",
            )
            pending = review(f, "lead", lead)
            require(
                pending["state"] == "unverified" and pending["due"], "expired evidence"
            )
            require(book.counts()["spent"] == 2, "wake-up read stock")
            shifts.load(f)
            renewed = f.pair(review_scope=SCOPE)
            record(f)
            require(
                g.pin != renewed.pin
                and all(
                    all(
                        a != b
                        for a, b in zip(
                            item, (o.session, o.scope, o.run, o.handle), strict=True
                        )
                    )
                    for item, o in zip(old, f.orders, strict=True)
                ),
                "prior authority reused",
            )
            again = f.panel()
            require(
                active(again) == list(VISIBLE) and not private(again["lead"]),
                "lost or doubled follow-up",
            )
            require(
                preview(f, "editor")["state"] == "due", "late volunteer not eligible"
            )
            case = take(f, "editor", shifts.now + 600, "day")["case"]
            previous = review(f, "lead", lead)["state"]
            require(
                previous == "superseded" and active(f.panel()) == ["editor"],
                "two handlers",
            )
            provision(f, available="52")
            record(f)
            f.process(0)
            partial = review(f, "editor", case)
            require(
                partial["state"] == "unverified" and "proof" not in partial,
                "partial group",
            )
            f.process(1)
            checked = review(f, "editor", case)
            require(checked["state"] == "verified", "complete recheck not recognized")
            c.call(
                "editor",
                "followup.finish",
                case=case,
                proof=checked["proof"],
                nonce="reviewed",
            )
            require(not active(f.panel()), "stale work")
        shifts.advance(24 * 3600)
        with shifts.shift() as f:
            closed = review(f, "editor", case)["state"]
            require(
                closed == "reviewed" and not active(f.panel()),
                "review reopened on restart",
            )
            require(book.counts()["spent"] == 6, "unexpected business read")
            shifts.load(f)
            provision(f, available="39", replace_grants=False)
            record(f)
            for i in (0, 1):
                f.process(i)
            returned = active(f.panel())
            require(
                returned == list(VISIBLE) and preview(f, "clerk")["state"] == "open",
                "old review hid new conflict",
            )
            requested = sum(
                r["operation"] == "workspace.read"
                for r in shifts.calls + f.client.calls
            )
            approvals = book.counts()
            with book.transaction() as db:
                receipts = list(
                    db.execute(
                        """SELECT handle,source FROM leases JOIN observations USING(attempt)
                       WHERE spent=1 AND confirmed=1 ORDER BY leases.rowid"""
                    )
                )
            require(
                claimed == receipts and len({r[0] for r in claimed}) == requested,
                "unexpected handle or provider order",
            )
            require(
                requested == approvals["spent"] == approvals["verified"] == 8,
                "unexpected read",
            )
            return dict(
                synthetic=True,
                desks=len(TEAM),
                restarts=2,
                clock_steps_hours=[13, 24],
                initial_priority=active(before),
                after_take=active(after),
                unaffected=unchanged,
                after_restart=active(day),
                first_state=pending["state"],
                renewed_priority=active(again),
                original_owner=previous,
                partial=partial["state"],
                complete=checked["state"],
                after_next_restart=closed,
                recurring_priority=returned,
                approvals=approvals,
                requested_reads=requested,
                paired_receipts=len(receipts),
                automatic_reads=approvals["spent"] - requested,
            )


if __name__ == "__main__":
    print(json.dumps(night(), indent=2, sort_keys=True))
