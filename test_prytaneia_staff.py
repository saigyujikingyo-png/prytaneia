"""Role changes through the same Office owner, using only synthetic identities."""

import base64
import hashlib
import hmac
import io
from pathlib import Path
import tempfile
import unittest

from central import Rejected, encode
from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from office_security import Gateway
from qa_coordination import Client, loopback

OP = "local-operator"


def person(
    name, teams=(), *, projects=("factory",), retain=(), sources=(), active=True
):
    return dict(
        person=name,
        active=active,
        projects=list(projects),
        teams=list(teams),
        retain=list(retain),
        sources=list(sources),
    )


def suspend(name):
    return person(name, projects=(), active=False)


def gateway_token(key, who, **extra):
    raw = encode(
        dict(
            iss="office-gateway",
            aud="galatea-office-alpha",
            sub=who,
            sid="desk",
            nbf=1000,
            exp=1100,
            **extra,
        )
    )
    header = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return header + "." + hmac.new(key, header.encode(), hashlib.sha256).hexdigest()


class StaffTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 1000.0
        self.start()
        a = self.a
        self.people = ["owner", "prev", "next", "other"]
        self.tokens = a.seed(
            self.people,
            {"factory": self.people, "sales": ["owner"]},
            [
                ("check", "factory", ["prev"]),
                ("buy", "factory", []),
                ("sell", "sales", []),
            ],
        )
        self.doc = a.create("owner", "factory", "Quote", "first")["doc"]
        draft = a.draft(
            "owner", self.doc, io.BytesIO(b"test"), None, "manual", "draft"
        )["draft"]
        a.review("owner", self.doc, draft, "review")
        self.head = a.publish("owner", self.doc, draft, None, "issue")["version"]
        a.rule("owner", self.doc, "g:check", "read", True, None, "allow")
        a.rule("owner", self.doc, "g:buy", "discover", True, None, "discover")
        self.changes = [person("prev", ["buy"]), person("next", ["check"])]

    def start(self):
        self.a = Office(self.root, Offline(), workers=0, clock=lambda: self.now)
        self.addCleanup(self.a.stop)

    def switch(self, changes, nonce="handover"):
        s = self.a.staff
        return s.apply(OP, changes, s.preview(OP, changes)["pin"], nonce)

    def test_adapter_revision_read_uses_the_owner_even_outside_a_request(self):
        from unittest.mock import patch

        a = self.a
        self.switch(self.changes)
        read = a.one

        def checked(*args):
            # Condition.notify checks ownership even with zero waiters.
            a.cv.notify(0)
            return read(*args)

        with patch.object(a, "one", checked):
            current = a.staff.state("prev")
            self.assertTrue(current["active"])
            with a.cv:
                self.assertEqual(a.staff.state("prev")["revision"], current["revision"])
            self.assertIsNone(a.staff.state("unassigned"))

    def test_transfer_admission_and_atomicity(self):
        a = self.a
        view = a.staff.preview(OP, self.changes)
        self.assertEqual(a.read("prev", self.doc), b"test")
        self.assertFalse(a.allowed("next", self.doc, "read"))
        self.assertEqual(view["people"][0]["person"], "next")
        by_name = {x["person"]: x for x in view["people"]}
        self.assertEqual(by_name["prev"]["lost"], [[self.doc, "read"]])
        self.assertEqual(by_name["next"]["gained"], [[self.doc, "read"]])
        before = a.checkpoint()

        def fail_first(cut):
            if cut == "staff-after-employee":
                raise RuntimeError("simulated interruption")

        a.fault = fail_first
        with self.assertRaises(RuntimeError):
            a.staff.apply(OP, self.changes, view["pin"], "handover")
        self.assertEqual(before, a.checkpoint())
        self.assertEqual(a.identity(self.tokens["next"]), "next")
        self.assertEqual(a.identity(self.tokens["prev"]), "prev")
        self.assertTrue(a._in_team("prev", "check"))
        self.assertFalse(a._in_team("next", "check"))
        a.fault = lambda _: None
        receipt = self.switch(self.changes)
        self.assertEqual(receipt["changed"], ["next", "prev"])
        self.assertEqual(
            receipt, a.staff.apply(OP, self.changes, view["pin"], "handover")
        )
        self.assertFalse(a.allowed("prev", self.doc, "read"))
        self.assertTrue(a.allowed("prev", self.doc, "discover"))
        self.assertEqual(a.read("next", self.doc), b"test")
        for name in ("prev", "next"):
            with self.assertRaises(Rejected):
                a.identity(self.tokens[name])
        self.assertEqual(a.identity(self.tokens["other"]), "other")
        with self.assertRaises(Rejected):
            a.staff.apply(OP, self.changes, view["pin"], "other")

    def test_suspension_after_restart_and_gateway_revision(self):
        a = self.a
        key = b"synthetic-only" * 3
        gateway = Gateway(key)
        old = gateway_token(key, "prev")
        self.assertEqual(gateway.verify(old, a), "prev")
        self.switch([suspend("prev")])
        a.stop()
        self.start()
        a = self.a
        with self.assertRaises(Rejected):
            a.rotate_token("prev")
        with self.assertRaises(Rejected):
            gateway.verify(old, a)
        with self.assertRaises(Rejected):
            a.read("prev", self.doc)
        self.switch([person("prev", ["check"])], "return")
        with self.assertRaises(Rejected):
            gateway.verify(old, a)
        with self.assertRaises(Rejected):
            a.identity(self.tokens["prev"])
        revision = a.staff.current(OP, "prev")["revision"]
        self.assertEqual(
            gateway.verify(gateway_token(key, "prev", staff_revision=revision), a),
            "prev",
        )
        with self.assertRaises(Rejected):
            gateway.verify(gateway_token(key, "prev", staff_revision=revision - 1), a)

    def test_no_employee_side_admin_or_membership_bypass(self):
        a = self.a
        with self.assertRaises(Rejected):
            a.staff.preview("owner", self.changes)
        with self.assertRaises(Rejected):
            a.staff.current("prev", "other")
        receipt = self.switch(self.changes)
        with self.assertRaises(Rejected):
            a.membership(OP, "prev", "check", True)
        client = Client(self.tokens.copy())
        with loopback(a, client, None):
            client.call("prev", "org.mine", 401)
            client.tokens["prev"] = a.rotate_token("prev")
            own = client.call("prev", "org.mine")
            self.assertEqual(own["projects"], [dict(project="factory", teams=["buy"])])
            self.assertNotIn("next", encode(own))
            self.assertEqual(own["staff_revision"], receipt["revision"])
            client.call("prev", "org.apply", 404)
            client.call("prev", "org.mine", 400, actor="next")

    def test_least_privilege_and_independent_surviving_route(self):
        a = self.a
        a.rule("owner", self.doc, "p:prev", "read", True, None, "direct-read")
        a.rule("owner", self.doc, "p:prev", "edit", True, 1050, "direct-edit")
        rows = [person("prev", ["check", "buy"])]
        view = a.staff.preview(OP, rows)
        self.assertEqual(view["people"][0]["lost"], [[self.doc, "edit"]])
        self.assertEqual(
            view["people"][0]["direct"],
            [
                dict(doc=self.doc, action="edit", expires=1050, retain=False),
                dict(doc=self.doc, action="read", expires=None, retain=False),
            ],
        )
        a.rule("owner", self.doc, "p:prev", "edit", True, 1150, "replace-right")
        with self.assertRaises(Rejected):
            a.staff.apply(OP, rows, view["pin"], "change")
        keep = [person("prev", ["check", "buy"], retain=[self.doc])]
        self.switch(keep, "keep")
        self.assertTrue(a.allowed("prev", self.doc, "edit"))
        self.switch(rows, "remove")
        self.assertFalse(a.allowed("prev", self.doc, "edit"))
        self.assertTrue(a.allowed("prev", self.doc, "read"))
        with self.assertRaises(Rejected):
            a.staff.preview(OP, keep)

    def test_expiry_at_commit_rolls_back(self):
        a = self.a
        a.rule("owner", self.doc, "p:prev", "edit", True, 1010, "temporary")
        pin = a.staff.preview(OP, self.changes)["pin"]

        def later(cut):
            if cut == "before_commit":
                self.now = 1011

        a.fault = later
        with self.assertRaises(Rejected):
            self.switch(self.changes)
        self.assertEqual(a.identity(self.tokens["prev"]), "prev")
        with self.assertRaises(Rejected):
            a.staff.apply(OP, self.changes, pin, "old")
        self.switch(self.changes)
        self.assertTrue(a.allowed("next", self.doc, "read"))

    def test_seed_cannot_reassign_managed_people(self):
        a = self.a
        self.switch([person("prev", ["check"]), suspend("next")])
        for name in ("prev", "next"):
            with self.subTest(employee=name):
                with self.assertRaises(Rejected):
                    a.seed(["late"], {"new": ["late", name]})
                self.assertIsNone(a.one("SELECT 1 FROM persons WHERE id='late'"))
                self.assertIsNone(a.one("SELECT 1 FROM projects WHERE id='new'"))
        with self.assertRaises(Rejected):
            a.seed([], {}, [("extra", "factory", ["prev"])])
        self.assertIsNone(a.one("SELECT 1 FROM teams WHERE id='extra'"))
        a.seed([], {"unrelated": ["other"]}, [("normal", "unrelated", ["other"])])
        self.assertTrue(a._in_team("other", "normal"))

    def test_last_other_grant_must_survive_commit(self):
        a = self.a
        a.rule("owner", self.doc, "p:next", "grant", True, 1010, "temporary")
        changes = [suspend("owner")]
        preview = a.staff.preview(OP, changes)
        self.assertEqual(preview["unmanaged_after"], [])

        def expire(point):
            if point == "before_commit":
                self.now = 1011

        a.fault = expire
        with self.assertRaises(Rejected):
            a.staff.apply(OP, changes, preview["pin"], "suspend")
        self.assertTrue(a.allowed("owner", self.doc, "grant"))
        actual = a.staff.preview(OP, changes)
        self.assertEqual(actual["unmanaged_after"], [self.doc])
        self.assertNotEqual(preview["pin"], actual["pin"])

    def test_last_grant_warning_and_new_joiner_without_login(self):
        a = self.a
        rows = [suspend("owner")]
        self.assertEqual(a.staff.preview(OP, rows)["unmanaged_after"], [self.doc])
        a.rule("owner", self.doc, "g:check", "grant", True, None, "delegate")
        self.assertEqual(a.staff.preview(OP, rows)["unmanaged_after"], [])
        receipt = self.switch([*rows, person("new", ["check"])])
        self.assertEqual(receipt["unmanaged_after"], [])
        self.assertFalse(a.one("SELECT 1 FROM auth WHERE person='new'"))
        self.assertEqual(a.identity(a.rotate_token("new")), "new")
        self.assertTrue(a.allowed("new", self.doc, "grant"))
        self.assertFalse(a.allowed("owner", self.doc, "grant"))
        with self.assertRaises(Rejected):
            a.rule("new", self.doc, "p:owner", "read", True, None, "blocked")

    def test_pending_does_not_revive_and_unknown_is_not_replayed(self):
        a = self.a

        def new(number):
            p = a.propose(
                "owner",
                self.doc,
                self.head,
                "fixture:inbox",
                "offer",
                number,
                1200,
                number,
            )
            a.approve("owner", p["proposal"], p["digest"], "yes" + number)
            return p["proposal"], p["digest"]

        sent = new("uncertain")
        waiting = new("unused")
        a.request_access("owner", self.doc, "read", "self")
        sink = LocalFixtureSink(self.root / "sink")

        def stop(cut):
            if cut == "effect_before_ack":
                raise OSError("unavailable")

        a.fault = stop
        with self.assertRaises(Rejected):
            a.deliver("owner", *sent, sink)
        a.fault = lambda _: None
        state = person("owner", [], retain=[self.doc])
        info = a.staff.preview(OP, [state])["people"][0]
        self.assertEqual(info["outgoing"], dict(approved=1, unknown=1))
        self.switch([state])
        self.assertEqual(
            a.one("SELECT state FROM proposals WHERE id=?", (waiting[0],))[0],
            "not_submitted",
        )
        self.assertEqual(
            a.one("SELECT state FROM proposals WHERE id=?", (sent[0],))[0], "unknown"
        )
        self.assertEqual(
            a.one("SELECT state FROM requests WHERE actor='owner'")[0], "declined"
        )
        for p in (sent, waiting):
            with self.assertRaises(Rejected):
                a.deliver("owner", *p, sink)
        self.assertEqual(len(list(sink.root.iterdir())), 1)
        self.assertIn("receipt", a.reconcile_effect("owner", sent[0], sink))

    def test_bindings_are_explicit_scoped_and_unique(self):
        a = self.a
        with a.tx():
            a.db.execute("INSERT INTO project_entities VALUES('factory','firm')")
        link = dict(team="check", provider="wedrive", subject="Customer1")
        prev = person("prev", ["check"], sources=[link])
        self.switch([prev])
        session = a.rotate_token("prev")
        self.assertEqual(
            a.staff.source(session, "wedrive", "firm", self.doc)["subject"], "Customer1"
        )
        self.assertNotIn("Customer1", encode(a.organization("prev")))
        for org, kind in (("firm", "inventory"), ("other", "wedrive")):
            with self.assertRaises(Rejected):
                a.staff.source(session, kind, org, self.doc)
        other = person("next", ["check"], sources=[dict(link, subject="customer1")])
        for change in (
            [other],
            [dict(prev, teams=[])],
            [dict(prev, sources=[link, link])],
            [dict(prev, sources=[dict(link, provider="mail")])],
            [dict(prev, active=False)],
            [dict(prev, sources=[dict(link, subject="bad user")])],
        ):
            with self.subTest(change=change), self.assertRaises(Rejected):
                a.staff.preview(OP, change)
        self.switch([suspend("prev"), other], "rebind")
        self.assertEqual(
            a.staff.source(a.rotate_token("next"), "wedrive", "firm", self.doc)[
                "subject"
            ],
            "customer1",
        )
        with self.assertRaises(Rejected):
            a.staff.source(session, "wedrive", "firm", self.doc)

    def test_reject_incomplete_batches_and_unreviewed_replays(self):
        a = self.a
        base = person("new", ["buy"])
        for rows in (
            [],
            [{}],
            [dict(base, projects=["wrong"])],
            [dict(base, teams=["sell"])],
            [dict(base, teams=["buy", "buy"])],
            [dict(base, junk=True)],
            [dict(base, active=1)],
            [person("local-operator")],
            [suspend("absent")],
            [base, base],
        ):
            with self.subTest(rows=rows), self.assertRaises(Rejected):
                a.staff.preview(OP, rows)
        plan = a.staff.preview(OP, self.changes)
        saved = a.staff.apply(OP, self.changes[::-1], plan["pin"], "one")
        self.assertEqual(saved, a.staff.apply(OP, self.changes, plan["pin"], "one"))
        with self.assertRaises(Rejected):
            a.staff.apply(OP, [base], plan["pin"], "one")
        with self.assertRaises(Rejected):
            a.staff.preview(OP, self.changes)
        a.rotate_token("prev")
        self.switch([*self.changes, base])
        self.assertTrue(a.one("SELECT 1 FROM auth WHERE person='prev'"))

    def test_preview_binds_actual_login_and_open_requests_without_showing_them(self):
        a = self.a
        plan = a.staff.preview(OP, self.changes)
        token = a.rotate_token("prev")
        self.assertNotIn(token, encode(plan))
        self.assertNotIn(hashlib.sha256(token.encode()).hexdigest(), encode(plan))
        with self.assertRaises(Rejected):
            a.staff.apply(OP, self.changes, plan["pin"], "stale")
        fresh = a.staff.preview(OP, self.changes)
        self.assertEqual(fresh["people"], plan["people"])
        self.assertNotEqual(fresh["pin"], plan["pin"])
        a.request_access("prev", self.doc, "edit", "new-request")
        with self.assertRaises(Rejected):
            a.staff.apply(OP, self.changes, fresh["pin"], "stale")
        self.assertEqual(a.identity(token), "prev")
        self.assertEqual(
            a.one("SELECT state FROM requests WHERE actor='prev'")[0], "pending"
        )
        self.assertEqual(a.staff.preview(OP, self.changes)["people"][1]["requests"], 1)

    def test_inconsistent_source_rejected_on_open(self):
        a = self.a
        with a.tx():
            a.db.execute("INSERT INTO project_entities VALUES('factory','firm')")
        self.switch(
            [
                person(
                    "prev",
                    ["check"],
                    sources=[dict(team="check", provider="inventory", subject="sub")],
                )
            ]
        )
        with a.tx():
            a.db.execute("UPDATE staff_sources SET company='wrong'")
        a.stop()
        with self.assertRaisesRegex(ValueError, "source assignment"):
            Office(self.root, Offline(), workers=0)
