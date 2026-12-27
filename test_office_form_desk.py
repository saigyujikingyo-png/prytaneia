"""End-to-end on disposable TLS sessions. No real ERP or tenant."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPSConnection
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from central import encode
from office_files import sha
from office_links import Links
from office_storage import restore, filehash, referenced_blobs
from qa_form_examples import book, ONE, TWO
from qa_team_vault import vault
from test_team_vault import connected, Example
from test_team_office import source


def register(raw, choice, nonce="register", prior=None):
    return dict(
        op="form.register",
        nonce=nonce,
        **source(raw, "客户来表.xlsx"),
        digest=sha(raw),
        choice=choice,
        prior=prior,
    )


def item(template, quantity="800", price="38.50", pin=None):
    return dict(
        template=template,
        quantity=quantity,
        input=dict(kind="erp", pin=pin)
        if pin
        else dict(kind="manual", customer="示例甲", price=price),
    )


class FormFlow(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(TemporaryDirectory())
        self.db = Path(self.root) / "vault"
        self.load(self.enterContext(vault(self.db)))

    def load(self, host):
        self.host = host
        self.c = connected(host)
        self.who = "clerk"
        self.team = host.lab.team
        self.provider = self.team.forms.provider
        self.owner = Example(host.a)
        self.owner.member = replace(
            self.owner.member, person=self.who, user="synthetic-clerk"
        )
        self.owner.employee = replace(
            self.owner.employee, person=self.who, user="synthetic-clerk"
        )
        self.team.links = Links(self.team.spaces, self.owner)
        self.template = self.request(register(book(), ONE))["id"]

    def request(self, msg, status=200):
        return self.c.request(self.who, msg, status)

    def action(self, verb, **kwargs):
        return self.request(dict(op="form." + verb, **kwargs))

    def link(self):
        self.request(self.c.prepare(self.who, dict(kind="link")))
        return self.action("source")["pin"]

    def linked(self):
        return self.action(
            "fill", nonce="issue", item=item(self.template, pin=self.link())
        )["id"]

    def pull(self, shown, status=200):
        p = self.c.profiles[self.who]
        conn = HTTPSConnection("127.0.0.1", p["port"], context=self.c.ctx, timeout=5)
        try:
            conn.request(
                "POST",
                "/desk/team",
                body=encode(
                    dict(
                        op="form.file",
                        item=shown["id"],
                        digest=shown["digest"],
                        name=shown["name"],
                    )
                ).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + p["session"],
                },
            )
            reply = conn.getresponse()
            raw = reply.read()
            self.assertEqual(reply.status, status)
            if status == 200:
                self.assertEqual(sha(raw), shown["digest"])
            else:
                self.assertFalse(raw.startswith(b"PK"))
        finally:
            conn.close()

    def test_F11_deny_and_hide(self):
        ref = self.linked()
        shown = self.action("inspect", item=ref)
        self.pull(shown)
        self.provider.advance("JB", allowed=False)
        self.pull(shown, 409)
        self.assertEqual(self.action("inspect", item=ref), {"status": "deny_and_hide"})
        self.provider.advance("JB", allowed=True)
        self.assertEqual(self.action("inspect", item=ref), {"status": "deny_and_hide"})
        self.pull(shown, 409)
        self.assertNotIn("amount", self.action("list")["drafts"][0])
        self.assertEqual(self.action("receipt", nonce="issue")["id"], ref)

    def test_F12_deny_and_hide(self):
        ref = self.linked()
        shown = self.action("inspect", item=ref)
        self.c.request("editor", dict(op="form.inspect", item=ref), 404)
        self.c.request("qa", dict(op="form.inspect", item=ref), 404)
        self.c.request("clerk", dict(op="form.inspect", item=ref, company="PRK"), 400)
        self.owner.employee = replace(self.owner.employee, company="PRK", generation=2)
        self.pull(shown, 409)
        self.assertEqual(self.action("inspect", item=ref), {"status": "deny_and_hide"})
        self.owner.employee = replace(self.owner.employee, company="JB", generation=3)
        self.pull(shown, 409)

    def test_F13_revalidate(self):
        ref = self.linked()
        old = self.action("inspect", item=ref)
        self.provider.advance("JB", price="38.51")
        self.provider.advance("JB", price="38.50")
        self.assertEqual(self.action("inspect", item=ref), {"status": "revalidate"})
        self.pull(old, 409)
        new = self.action("source")
        self.assertEqual(new["revision"], "r3")
        changed = self.action(
            "fill", nonce="renew", item=item(self.template, pin=new["pin"])
        )
        self.assertNotEqual(changed["id"], ref)

    def test_F14_no_new_review(self):
        ref = self.linked()
        shown = self.action("inspect", item=ref)
        self.provider.advance("PRK", price="65")
        self.provider.advance("JB", note="only unrelated note")
        self.pull(shown)
        self.assertEqual(shown, self.action("inspect", item=ref))
        self.provider.advance("JB", complete=False)
        self.assertEqual(
            self.action("inspect", item=ref)["status"], "unknown_not_clear"
        )
        self.provider.advance("JB", complete=True)
        self.pull(shown, 409)

    def test_F15_two_drafts_one_question_no_duplicate(self):
        request = dict(
            op="form.batch",
            nonce="one",
            items=[
                item(self.template),
                item(self.template, "200", price=None),
                item(self.template, "440"),
            ],
        )
        first = self.request(request)
        self.assertEqual(
            [i["status"] for i in first["items"]],
            ["verified_private_draft", "ask_price", "verified_private_draft"],
        )
        self.assertEqual(self.request(request), first)
        self.assertEqual(self.action("receipt", nonce="one"), first)
        listing = self.action("list")
        self.assertEqual(len(listing["drafts"]), 2)
        self.assertEqual(
            {r["amount"] for r in listing["drafts"]}, {"16940.00", "30800.00"}
        )
        self.request(dict(request, items=request["items"][:1]), 409)

    def test_F17_no_replay(self):
        host = self.host

        def drop(point):
            if point == "after_commit":
                host.a.fault = lambda _: None
                raise OSError("simulated reply lost")

        host.a.fault = drop
        self.request(
            dict(op="form.fill", nonce="no-retry", item=item(self.template)), 503
        )
        reply = self.action("receipt", nonce="no-retry")
        self.assertEqual(reply["status"], "verified_private_draft")
        self.assertEqual(
            self.action("receipt", nonce="missing"), dict(status="unknown")
        )
        self.assertEqual(
            self.c.request("viewer", dict(op="form.receipt", nonce="no-retry")),
            dict(status="unknown"),
        )
        self.assertEqual(len(self.action("list")["drafts"]), 1)

    def test_F18_history_and_clean_rule(self):
        raw = book(v2=True)
        plan = self.action("scan", **source(raw, "客户来表.xlsx"), prior=self.template)
        self.assertEqual(len(plan["migration"]["locationChanges"]), 3)
        latest = self.request(register(raw, TWO, "new", self.template))
        self.assertEqual(latest["number"], 2)
        view = self.action("list")
        self.assertEqual(len(view["templates"]), 2)
        self.assertEqual(view["templates"][0]["prior"], self.template)
        neutral = encode(self.action("neutral", template=latest["id"]))
        for private in ("示例", "客户来表", self.template, plan["digest"]):
            self.assertNotIn(private, neutral)

    def test_F20_unknown_not_clear(self):
        self.assertEqual(self.action("source")["reason"], "ready")
        ref = self.linked()
        self.owner.online = False
        self.assertEqual(
            self.action("source"), dict(status="unknown_not_clear", reason="offline")
        )
        self.assertEqual(self.action("sales")["status"], "unknown_not_clear")
        self.assertEqual(
            self.action("inspect", item=ref), dict(status="unknown_not_clear")
        )
        self.owner.online = True
        self.request(self.c.prepare(self.who, dict(kind="unlink")))
        self.assertEqual(self.action("list")["drafts"][0]["status"], "deny_and_hide")
        self.link()
        self.assertEqual(self.action("list")["drafts"][0]["status"], "deny_and_hide")

    def test_sales_follows_exact_part_no_messages(self):
        self.link()
        pending = self.action("sales")
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["quantity"], "200")
        self.assertEqual(self.action("sales"), pending)
        self.assertNotIn("customer", pending)
        for field, value in (
            ("shipment", "partial"),
            ("invoiceConflict", True),
            ("reversal", "not_found"),
        ):
            self.provider.advance("JB", **{field: value})
            self.assertEqual(self.action("sales")["status"], "unknown_not_clear")
            self.provider.advance(
                "JB",
                shipment="not_dispatched",
                invoiceConflict=False,
                reversal="pending_sales",
            )
        for decision in ("cancelled_part", "rearranged"):
            self.provider.advance("JB", reversal=decision)
            closed = self.action("sales")
            self.assertEqual(closed["status"], "settled")
            self.assertEqual(closed["key"], pending["key"])
            self.assertNotEqual(closed["revision"], pending["revision"])
        self.c.request("clerk", dict(op="form.sales", decision="cancelled_part"), 400)

    def test_concurrent_repeats_one_result(self):
        request = dict(op="form.fill", nonce="same", item=item(self.template))
        with ThreadPoolExecutor(max_workers=3) as executor:
            values = list(executor.map(self.request, [request] * 3))
        self.assertEqual(values, [values[0]] * 3)
        self.assertEqual(len(self.action("list")["drafts"]), 1)
        self.assertEqual(2, len(referenced_blobs(self.host.a.db)))

    def test_failed_commit_keeps_only_a_rejection_receipt(self):
        import office_forms

        pin = self.link()
        a = self.host.a
        original = {p.name for p in a.store.objects.iterdir()}

        def revoke(point):
            if point == "before_commit":
                self.provider.online = False
                a.fault = lambda _: None

        a.fault = revoke
        action = dict(
            op="form.fill", nonce="lost-denial", item=item(self.template, pin=pin)
        )
        envelope = dict(op="form.execute", action=action)
        rejected = self.request(envelope)
        self.assertEqual(
            rejected,
            dict(
                status="recorded",
                id="lost-denial",
                pin=office_forms.checksum(action),
                result=dict(status="unknown_not_clear"),
            ),
        )
        self.provider.online = True
        self.assertEqual(
            self.action("resolve", nonce="lost-denial", pin=rejected["pin"]), rejected
        )
        self.assertEqual(self.request(envelope), rejected)
        self.assertFalse(self.action("list")["drafts"])
        self.assertEqual({p.name for p in a.store.objects.iterdir()}, original)

    def test_source_rechecked_at_commit(self):
        pin = self.link()

        def lose(point):
            if point == "before_commit":
                self.provider.online = False

        self.host.a.fault = lose
        self.assertEqual(
            self.action("fill", nonce="during", item=item(self.template, pin=pin))[
                "status"
            ],
            "unknown_not_clear",
        )
        self.host.a.fault = lambda _: None
        self.assertEqual(self.action("receipt", nonce="during"), dict(status="unknown"))
        self.assertFalse(self.action("list")["drafts"])


class MonthEnd(unittest.TestCase):
    def test_F16_one_draft_no_external_message(self):
        with TemporaryDirectory() as temp:
            root = Path(temp) / "vault"

            def call(op, **args):
                return client.request("clerk", dict(op="form." + op, **args))

            with vault(root) as host:
                client = connected(host)
                t = client.request("clerk", register(book(), ONE))["id"]
                job = call("schedule", nonce="job", item=item(t))["id"]
                self.assertEqual(
                    job, call("schedule", nonce="again", item=item(t))["id"]
                )
                with patch("office_forms.at_day", return_value="2030-01-30"):
                    self.assertEqual(
                        call("wake", schedule=job, nonce="early"), {"status": "not_due"}
                    )
                with patch("office_forms.at_day", return_value="2030-01-31"):
                    first = call("wake", schedule=job, nonce="first")
                    self.assertEqual(first["status"], "verified_private_draft")
            backup = Path(temp) / "separate"
            with vault(root, resume=True, backup_to=backup) as host:
                client = connected(host)
                with patch("office_forms.at_day", return_value="2030-01-31"):
                    self.assertEqual(
                        first, call("wake", schedule=job, nonce="new_process")
                    )
                    self.assertEqual(1, len(call("list")["drafts"]))
                with patch("office_forms.at_day", return_value="2030-02-28"):
                    later = call("wake", schedule=job, nonce="next")
                    self.assertNotEqual(later["id"], first["id"])
                    self.assertEqual(2, len(call("list")["drafts"]))
                    self.assertEqual(
                        "stopped", call("stop", nonce="stop", schedule=job)["status"]
                    )
                    self.assertEqual(
                        "stopped",
                        call("wake", nonce="after_stop", schedule=job)["status"],
                    )
                    self.assertFalse(call("list")["schedules"])
                self.assertEqual(3, len(referenced_blobs(host.a.db)))
                self.assertFalse(host.a.one("SELECT 1 FROM proposals"))
            from qa_team_check import audit, rehearse

            self.assertEqual(audit(root)["objects"], 3)
            pin = filehash(backup / "manifest.json")
            self.assertEqual(rehearse(backup, pin)["objects"], 3)
            dest = Path(temp) / "restore"
            restore(backup, dest, pin)
            self.assertTrue((dest / "RESTORE-FENCED").exists())
            self.assertEqual(3, len(list((backup / "objects").iterdir())))
