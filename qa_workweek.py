"""A synthetic workweek, real local TLS and HTTP, one offline Office ledger."""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_authority import Office, Offline
from office_documents import Sandbox
from office_files import sha
from office_wedrive import Folder, Original
from qa_backend import require
from qa_coordination import loopback
from qa_office_pipelines import TEAM, company, order
from qa_pipeline_inputs import ITEM, CSV, entry, listing
from qa_shared_work import observe_cache
from qa_provider import Providers, certificate, Response

OP = "local-operator"
DAY = 86400


def role(person, subject, *, keep=()):
    return dict(
        person=person,
        projects=["works"],
        teams=["quality"],
        active=True,
        retain=list(keep),
        sources=[
            dict(team="quality", provider=k, subject=subject)
            for k in ("wedrive", "inventory")
        ],
    )


def apply(a, rows, nonce):
    plan = a.staff.preview(OP, rows)
    require(not plan["unmanaged_after"], "Unattended owner transfer")
    return a.staff.apply(OP, rows, plan["pin"], nonce)


def initialize(a, *, item=ITEM):
    client = company(a)
    with loopback(a, client, None):
        source, version, target = order(a, client, item=item)
    for action in ("read", "discover", "edit", "publish", "grant"):
        a.rule("qa", source, "g:quality", action, True, None, "team-" + action)
    apply(a, [role("qa", "member1", keep=[source])], "start")
    client.tokens["qa"] = a.rotate_token("qa")
    return client, source, version, target


def directory(a, token, source, subject, generation=1):
    actor = a.identity(token)
    folder = Folder(
        actor, "factory", source, "offer", subject, "room", "folder", generation
    )
    feed = a.drive.authorize(token, folder, a.now() + 900)
    return feed, a.drive.scan(actor, feed, "scan-" + str(generation))["run"]


def select(a, actor, feed, scan, expected):
    entries = a.drive.catalog(actor, feed, scan)["entries"]
    row = next(f for f in entries if f["remote"] == "doc1")
    file = Original(row["remote"], row["edition"], row["bytes"], sha(expected))
    return a.drive.select(actor, feed, scan, file, "select-" + scan)["run"]


def delegate(a, token, source, target, *, desk=None, item=ITEM):
    if desk is None:
        desk = a.erp.workspace(
            token, item.company, policy_revision="plan-1", catalog=item.catalog
        )
    return a.erp.delegate(
        desk,
        document=source,
        purpose="offer",
        view="inventory.available",
        resource=item.resource,
        expires=a.now() + 240,
        target=target,
        slot="product",
        share_conflict=True,
    )


def handoff(client, steward, expected):
    # The absence of a conflict label alone cannot distinguish a lost source
    # from a fresh, compatible preview. Check each desk's actual next step.
    recipients = []
    actions = {}
    for who in TEAM:
        day = client.call(who, "workday.get")
        steps = [i["action"] for i in day["briefing"]["items"]]
        if who in ("editor", "lead", "qa", "planner"):
            actions[who] = steps
        if "coordinate" in steps:
            recipients.append(who)
        require(
            all(
                secret not in encode(day)
                for secret in (
                    "LOT-12",
                    "private-A",
                    "member1",
                    "member2",
                    "Order.csv",
                    "synthetic-only",
                )
            ),
            "Private source leaked into an agenda",
        )
    downstream = "coordinate" if expected == "coordinate" else "await_inputs"
    inactive = "qa" if steward == "planner" else "planner"
    require(
        actions
        == {
            steward: [expected],
            inactive: [],
            "editor": [downstream],
            "lead": [downstream],
        },
        "wrong handoff after a change in authority or evidence",
    )
    return sorted(recipients), actions


def mark(a, c, day):
    due = a.now() + DAY
    for who in TEAM:
        current = c.call(who, "briefing")
        c.call(
            who,
            "briefing.mark",
            revision=current["revision"],
            return_at=due,
            nonce="day-" + str(day),
        )
    a.enable_preparation()
    require(
        observe_cache(a, lambda: all(x in a._prepared for x in TEAM), 4), "night reader"
    )
    with a.cv:
        for who in TEAM:
            rev, agenda = a._prepared[who]
            actual = a.workday(who)
            require(
                rev == actual["revision"] and json.loads(agenda) == actual["agenda"],
                "stale preparation",
            )
    return len(TEAM)


@contextmanager
def shift(root, day, c):
    """Reopen the service each morning and issue new employee logins."""
    a = Office(root / "service", Offline(), workers=0, clock=lambda: 1000.0 + day * DAY)
    try:
        with loopback(a, c, None):
            if day:
                for who in TEAM:
                    c.call(who, "org.mine", 401)
                    c.tokens[who] = a.rotate_token(who)
            yield a
    finally:
        a.stop()


def _receive(a, c, p, actor, feed, scan):
    token = c.tokens[actor]
    p.drive.resume(a, token, scan)
    job = select(a, actor, feed, scan, CSV)
    done = p.drive.resume(a, token, job, reviewer=Sandbox())
    report = c.call(actor, "drive.report", run=job)
    require(
        done["state"] == "complete"
        and report["original_sha256"] == sha(CSV)
        and report["order"]["quantity"] == "42",
        "no verified order",
    )
    return job, done["item"], report["order"]["quantity"]


def _compare(a, c, p, actor, source, target, job, item):
    token = c.tokens[actor]
    scope = delegate(a, token, source, target)
    fact = p.inventory.check(a, token, scope, job, ITEM)
    require(
        c.call(actor, "erp.check", scope=scope) == fact and fact["anchor"] is None,
        "Preview became approval",
    )
    for who in TEAM:
        if who != actor:
            c.call(who, "drive.report", 404, run=job)
            c.call(who, "space.get", 404, item=item)
            c.call(who, "erp.check", 404, scope=scope)
    return scope, fact["comparison"]


def _change(a, c, scope, job, item, source):
    before, _ = handoff(c, "qa", "coordinate")
    rows = [
        dict(
            person="qa",
            active=True,
            projects=["works"],
            teams=[],
            retain=[],
            sources=[],
        ),
        role("planner", "member2"),
    ]
    applied = apply(a, rows, "handover")
    require(applied["changed"] == ["planner", "qa"], "incomplete transfer")
    for actor in ("qa", "planner"):
        c.call(actor, "org.mine", 401)
        c.tokens[actor] = a.rotate_token(actor)
        c.call(actor, "drive.report", 404, run=job)
        c.call(actor, "space.get", 404, item=item)
        c.call(actor, "erp.check", 404, scope=scope)
    c.call("qa", "read", 404, doc=source)
    c.call("planner", "read", doc=source)
    after, pending = handoff(c, "planner", "check_erp")
    require(before == ["editor", "lead", "qa"] and not after, "stale personal proof")
    return dict(
        before=before,
        after=after,
        pending=pending,
        old_sessions_rejected=2,
        private_rechecks=6,
    )


def exercise(root):
    rows = []
    prepared = []
    p = Providers()
    with p.serve(certificate(root / "tls")):
        first = Office(root / "service", Offline(), workers=0, clock=lambda: 1000.0)
        try:
            c, source, version, target = initialize(first)
            topic = "stock.required"
            with loopback(first, c, None):
                c.call(
                    "qa",
                    "grant",
                    doc=source,
                    whom="p:clerk",
                    action="read",
                    active=True,
                    expires=None,
                )
                task = c.call(
                    "clerk",
                    "field.follow",
                    doc=source,
                    topic=topic,
                    confirmer=None,
                    ttl=6 * DAY,
                    budget=8,
                    nonce="watch",
                )["task"]
                require(
                    c.call("clerk", "task", task=task)["state"] == "waiting",
                    "missing field",
                )
                token = c.tokens["qa"]
                feed, scan = directory(first, token, source, p.user)
                p.overrides["catalog"] = lambda: Response(
                    listing(entry(file_type=1, fileid="dir"), next_start=1)
                )
                require(
                    p.drive.resume(first, token, scan, limit=1)["progress"] == 1,
                    "page checkpoint",
                )
                p.overrides.clear()
        finally:
            first.stop()
        event = rev = 0
        for day in range(5):
            who = "qa" if day < 2 else "planner"
            p.user = "member1" if who == "qa" else "member2"
            p.available = "9" if day < 3 else "42"
            p.revision = day + 1
            with shift(root, day, c) as a:
                token = c.tokens[who]
                if not day:
                    c.call(who, "drive.status", 404, run=scan)
                else:
                    require(
                        not handoff(c, who, "check_erp")[0],
                        "prior comparison returned without fresh evidence",
                    )
                    prior = c.call("clerk", "task", task=task)
                    require(
                        prior["state"] == "answered" and prior["revision"] == rev,
                        "lost overnight work",
                    )
                    require(
                        all(
                            c.call(u, "workday.get")["briefing"]["marked_at"]
                            == 1000.0 + (day - 1) * DAY
                            for u in TEAM
                        ),
                        "lost mark",
                    )
                f, r = directory(a, token, source, p.user, day + 1)
                if not day:
                    require((f, r) == (feed, scan), "replayed first page")
                job, item, qty = _receive(a, c, p, who, f, r)
                if day == 4:
                    event = c.call(
                        who,
                        "field.set",
                        doc=source,
                        topic=topic,
                        version=version,
                        expected=event,
                        value=None,
                    )["event"]
                    require(
                        c.call("clerk", "task", task=task)["state"] == "waiting",
                        "withdrawn value continued to answer",
                    )
                if day in (0, 4):
                    event = c.call(
                        who,
                        "field.set",
                        doc=source,
                        topic=topic,
                        version=version,
                        expected=0 if not day else event,
                        value=qty,
                    )["event"]
                if day == 2:
                    # Unrelated record housekeeping cannot wake the waiting clerk again.
                    c.call(
                        who,
                        "field.set",
                        doc=source,
                        topic="packing.note",
                        version=version,
                        expected=0,
                        value="checked",
                    )
                current = c.call("clerk", "task", task=task)
                require(current["state"] == "answered", "no current answer")
                if day:
                    require(
                        (current["revision"] != rev) == (day == 4), "wrong wake-up set"
                    )
                rev = current["revision"]
                scope, outcome = _compare(a, c, p, who, source, target, job, item)
                visible, actions = handoff(
                    c, who, "coordinate" if day < 3 else "decide"
                )
                expected = sorted((who, "lead", "editor")) if day < 3 else []
                require(
                    outcome == ("conflict" if day < 3 else "compatible")
                    and visible == expected,
                    "wrong status or recipients",
                )
                rows.append(
                    dict(
                        day=day + 1,
                        steward=who,
                        required=qty,
                        available=p.available,
                        inventory=outcome,
                        coordination=visible,
                        actions=actions,
                        task_revision=rev,
                    )
                )
                if day == 1:
                    transfer = _change(a, c, scope, job, item, source)
                if day < 4:
                    prepared.append(mark(a, c, day))
                require(
                    not a.one("SELECT 1 FROM attestations"), "preview caused a release"
                )
                require(
                    not a.one("SELECT 1 FROM proposals"), "unexpected outgoing proposal"
                )
                require(
                    a.one("SELECT head FROM docs WHERE id=?", (source,))[0] == version
                    and a.one("SELECT head FROM docs WHERE id=?", (target,))[0] is None,
                    "changed an official version",
                )
        starts = [
            json.loads(r.arguments)["start"]
            for r in p.issues
            if r.operation == "wedrive/file_list"
        ]
        require(starts == [0, 1, 0, 0, 0, 0], "wrong restart cursor")
        counts = {
            kind: p.calls.count(kind)
            for kind in ("catalog", "download", "bytes", "inventory")
        }
        require(
            counts == dict(catalog=6, download=5, bytes=5, inventory=5),
            "unexpected provider traffic",
        )
        return dict(
            synthetic=True,
            clock="five logical days",
            employees=len(TEAM),
            rows=rows,
            http_checks=len(c.calls),
            tls_requests=counts,
            page_starts=starts,
            overnight_preparations=prepared,
            expired_logins_rejected=40,
            private_denials=5 * 27,
            transfer=transfer,
            withdrawal_observed=True,
            official_versions_unchanged=True,
            external_requests=0,
            approvals=0,
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        result = exercise(Path(folder))
    with args.out.open("x") as stream:
        json.dump(result, stream, sort_keys=True, indent=2)
        stream.write("\n")
    print(encode(result))
