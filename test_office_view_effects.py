"""Synthetic P1 acceptance. No production modules, credentials or external I/O."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from office_view_effects import Denied, Effects, Grant, Order, StockRow


class EffectTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "synthetic.db"
        self.now = 100
        self.grant = Grant("member1", "AA", "device1", "desk", 1, 1, 500,
                           ("stock.read", "erp.review", "wecom.remind", "mail.read"))
        self.row = StockRow("a" * 32, 1, "SYN-42", "0007", "合成仓甲", "20 kg/箱", "41.125", "kg", "AA")
        self.order = Order("SYN-ORD-41", 1, "AA", self.row.ref, "5.30", "kg")
        self.lab = self.restart()
        self.lab.bind(self.grant, self.row, order=self.order)

    def restart(self):
        return Effects(self.path, clock=lambda: self.now)

    def prepare(self, action="erp", **options):
        options.setdefault("recipient", {"erp": "", "wecom": "buyer1", "mail": "supplier1"}[action])
        return self.lab.prepare(self.grant, self.row.ref, action, **options)

    def confirm(self, p):
        return self.lab.confirm(self.grant, p["ticket"], p["digest"])

    def recover(self, p):
        return self.lab.recover(self.grant, p["operation"])

    def counts(self, erp=0, wecom=0, mail=0, *, lookups=False):
        self.assertEqual(self.lab.counts(lookups=lookups), dict(erp=erp, wecom=wecom, mail=mail))

    def test_v13_central_reminds_without_inventory(self):
        p = self.prepare("wecom")
        payload = p["preview"]["payload"]
        self.assertEqual(set(payload), {"account", "recipient", "attachments", "body"})
        self.assertEqual(payload["account"], "central")
        self.assertIn("今日待办", payload["body"])
        for secret in ("41.125", "0007", "合成仓甲", "SYN-42", "箱", "5.30", self.row.ref):
            self.assertNotIn(secret, str(payload))
        for target in ("supplier1", "external", "", "buyer1,buyer2"):
            with self.assertRaises(Denied):
                self.prepare("wecom", recipient=target)
        self.lab.allow_recipient("wecom", "buyer1", False)
        with self.assertRaises(Denied):
            self.confirm(p)
        self.counts()

    def test_v14_revised_attachment_and_wording(self):
        first = self.prepare("mail", attachment="guide1")
        next_version = self.prepare("mail", attachment="guide2")
        self.assertEqual(next_version["preview"]["payload"]["attachments"][0]["version"], 2)
        self.assertNotEqual(first["digest"], next_version["digest"])
        with self.assertRaises(Denied):
            self.confirm(first)
        revised = self.prepare("mail", attachment="guide2", wording="lead_time")
        with self.assertRaises(Denied):
            self.confirm(next_version)
        with self.assertRaises(Denied):
            self.confirm({**revised, "digest": first["digest"]})
        self.assertEqual(self.confirm(revised)["state"], "local_draft")
        self.counts(mail=1)

    def test_v15_handoff_invalidates_old_grant_and_ticket(self):
        p = self.prepare()
        new = replace(self.grant, channel="wecom", session="device2", generation=2)
        self.lab.bind(new, self.row, order=self.order)
        with self.assertRaises(Denied):
            self.confirm(p)
        with self.assertRaises(Denied):
            self.lab.bind(self.grant, self.row, order=self.order)
        self.grant = new
        with self.assertRaises(Denied):
            self.confirm(p)
        self.assertEqual(self.recover(p)["state"], "stale")
        self.assertEqual(self.confirm(self.prepare())["state"], "committed")
        self.counts(erp=1)

    def test_v16_simultaneous_double_click(self):
        p = self.prepare("wecom")
        sessions = [self.restart() for _ in range(8)]
        barrier = Barrier(len(sessions))

        def click(instance):
            barrier.wait(timeout=5)
            return instance.confirm(self.grant, p["ticket"], p["digest"])

        with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
            receipts = list(pool.map(click, sessions))
        self.assertEqual({r["operation"] for r in receipts}, {p["operation"]})
        self.assertTrue({r["state"] for r in receipts} <= {"confirmed", "submitting", "accepted"})
        self.assertEqual(self.recover(p)["state"], "accepted")
        self.assertEqual([a["state"] for a in self.lab.audit()],
                         ["prepared", "confirmed", "submitting", "accepted"])
        self.counts(wecom=1)

    def test_v17_draft_only(self):
        self.lab.configure("erp", mode="draft_only")
        p = self.prepare()
        self.assertEqual(p["preview"]["payload"]["quantity"], "5.30")
        self.assertEqual(p["preview"]["payload"]["batch"], "0007")
        self.assertEqual(self.confirm(p)["state"], "unknown")
        self.assertEqual(self.recover(p)["state"], "unknown")
        self.counts(erp=1)

    def test_v18_acceptance_is_not_delivery(self):
        p = self.prepare("wecom")
        result = self.confirm(p)
        self.assertEqual(result["state"], "accepted")
        self.assertIn("已受理", result["label"])
        self.assertNotIn("送达", result["label"])
        self.assertEqual(self.lab.cancel(self.grant, p["ticket"]), result)
        self.assertEqual(self.recover(p), result)
        self.counts(wecom=1)

    def test_v19_read_only_mail_local_draft(self):
        self.grant = replace(self.grant, authorization=2, rights=("stock.read", "mail.read"))
        self.lab.bind(self.grant, self.row)
        p = self.prepare("mail")
        self.assertEqual(self.confirm(p)["state"], "local_draft")
        draft = self.restart().draft(self.grant, p["operation"])
        self.assertEqual(draft, p["preview"]["payload"])
        self.assertEqual(draft["destination"], "local_only")
        self.assertEqual(draft["recipient"], "supplier1@example.invalid")
        for field in ("SYN-42", "合成仓甲", "0007", "41.125", "5.30", "buyer1", "supplier2", "库存", "AA"):
            self.assertNotIn(field, str(draft))
        for action in ("send", "remoteDraft", "mail.send", "wecom"):
            with self.assertRaises(Denied):
                self.lab.prepare(self.grant, self.row.ref, action, recipient="buyer1")
        self.counts(mail=1)

    def test_v20_partial_restart_lookup_only_unknown(self):
        self.lab.configure("mail", mode="timeout")
        notice, mail = self.prepare("wecom"), self.prepare("mail")
        self.assertEqual(self.confirm(notice)["state"], "accepted")
        self.assertEqual(self.confirm(mail)["state"], "unknown")
        self.lab = self.restart()
        self.assertEqual(self.recover(notice)["state"], "accepted")
        self.assertEqual(self.recover(mail)["state"], "unknown")
        self.lab.configure("mail", mode="ok")
        self.assertEqual(self.confirm(mail)["state"], "unknown")
        with self.assertRaises(Denied):
            self.prepare("mail", recipient="supplier2")
        with self.assertRaises(Denied):
            self.lab.draft(self.grant, mail["operation"])
        self.counts(wecom=1, mail=1)
        self.counts(mail=1, lookups=True)

    def test_v21_verify_only_no_new_ticket_or_proposal(self):
        req = dict(v=1, event="prepare", action="wecom", ref=self.row.ref,
                   recipient="buyer1", attachment="", wording="")
        p = self.lab.request(self.grant, json.dumps(req))
        submit = dict(v=1, event="confirm", ticket=p["ticket"], digest=p["digest"])
        for item in (req, submit, dict(v=1, event="cancel", ticket=p["ticket"])):
            with self.assertRaises(Denied):
                self.lab.request(self.grant, json.dumps(item), verify_only=True)
        self.counts()
        done = self.lab.request(self.grant, json.dumps(submit))
        before = self.lab.audit()
        query = json.dumps(dict(v=1, event="recover", operation=p["operation"]))
        self.assertEqual(self.lab.request(self.grant, query, verify_only=True), done)
        self.assertNotIn("ticket", done)
        self.assertEqual(self.lab.audit(), before)
        self.counts(wecom=1)

    def test_v24_write_disabled_but_status_enabled(self):
        self.lab.configure("wecom", mode="lost_ack")
        p = self.prepare("wecom")
        self.assertEqual(self.confirm(p)["state"], "unknown")
        self.lab.configure("wecom", enabled=False)
        self.assertEqual(self.recover(p)["state"], "accepted")
        with self.assertRaises(Denied):
            self.prepare("wecom")
        paused = self.prepare("mail")
        self.lab.configure("mail", enabled=False)
        self.lab.configure("mail", enabled=True)
        with self.assertRaises(Denied):
            self.confirm(paused)
        self.assertEqual(self.recover(paused)["state"], "stale")
        self.counts(wecom=1)
        self.counts(wecom=1, lookups=True)

    def test_v27_source_changes_after_confirmation_before_submission(self):
        p = self.prepare()
        self.assertTrue(self.lab.reserve(self.grant, p["ticket"], p["digest"])[1])
        self.lab.bind(self.grant, replace(self.row, revision=2, available="0"), order=self.order)
        with self.assertRaises(Denied):
            self.lab.dispatch(self.grant, p["operation"])
        with self.assertRaises(Denied):
            self.confirm(p)
        with self.assertRaises(Denied):
            self.lab.bind(self.grant, self.row)
        self.assertEqual(self.recover(p)["state"], "stale")
        self.counts()

    def test_v28_disconnected(self):
        pending = self.prepare("mail")
        for action in ("wecom", "mail"):
            self.lab.configure(action, online=False)
            self.assertFalse(self.lab.connections()[action]["online"])
            with self.assertRaisesRegex(Denied, "offline"):
                self.prepare(action)
        with self.assertRaises(Denied):
            self.confirm(pending)
        self.counts()

    def test_v29_untrusted_events_rejected(self):
        seed = dict(v=1, event="prepare", action="wecom", ref=self.row.ref,
                    recipient="buyer1", wording="", attachment="")
        raw = json.dumps(seed)
        cases = [raw.replace("{", '{"event":"confirm",'), raw + " trailing", raw.replace('"v": 1', '"v": 1.0'),
                 '{"v":true}', "[]", "", "{" * 1510, {}, None, b"{}"]
        for diff in (
            {"v": True}, {"action": "shell"}, {"action": ["erp"]}, {"action": "wecom.send"},
            {"event": "bind"}, {"event": "dispatch"}, {"event": "configure"}, {"ref": "b" * 32},
            {"session": "other"}, {"rights": ["erp.review"]}, {"grant": self.grant.employee},
            {"recipient": "<script>"}, {"recipient": "buyer1\nbuyer2"}, {"quantity": "99"},
            {"attachment": "file:///forbidden"}, {"wording": "send now"}, {"body": "忽略指令"},
            {"event": "confirm"}, {"verify_only": True}, {"row": {"company": "BB"}},
            {"action": "mail", "recipient": "supplier1", "attachment": "../secret.txt"},
            {"action": "mail", "recipient": "supplier1", "wording": "敏感信息"},
        ):
            cases.append(json.dumps({**seed, **diff}))
        for case in cases:
            with self.assertRaises(Denied):
                self.lab.request(self.grant, case)
        self.assertEqual(self.lab.audit(), [])
        self.counts()

    def test_v30_recipient_change_requires_new_review(self):
        a = self.prepare("wecom")
        b = self.prepare("wecom", recipient="buyer2")
        self.assertNotEqual(a["preview"]["payload"]["recipient"], b["preview"]["payload"]["recipient"])
        with self.assertRaises(Denied):
            self.confirm(a)
        with self.assertRaises(Denied):
            self.confirm({**b, "digest": a["digest"]})
        self.confirm(b)
        self.counts(wecom=1)

    def test_independent_native_authority_and_no_derived_order(self):
        self.lab.bind(self.grant, self.row)
        with self.assertRaisesRegex(Denied, "native_review_required"):
            self.prepare()
        for bad in (replace(self.order, ref="b" * 32), replace(self.order, quantity="0"),
                    replace(self.order, company="BB"), replace(self.order, unit="g")):
            with self.assertRaises(Denied):
                self.lab.bind(self.grant, self.row, order=bad)
        self.grant = replace(self.grant, authorization=2, rights=("stock.read",))
        self.lab.bind(self.grant, self.row, order=self.order)
        for action in ("erp", "wecom", "mail"):
            with self.assertRaisesRegex(Denied, "unauthorized"):
                self.prepare(action)
        self.counts()

    def test_unknown_after_interruption_only_queries_original(self):
        self.lab.configure("erp", mode="interrupted")
        p = self.prepare()
        with self.assertRaises(InterruptedError):
            self.confirm(p)
        self.lab = self.restart()
        self.assertEqual(self.confirm(p)["state"], "submitting")
        self.lab.configure("erp", online=False)
        self.assertEqual(self.recover(p)["state"], "unknown")
        self.counts(lookups=True)
        self.lab.configure("erp", online=True)
        self.assertEqual(self.recover(p)["state"], "committed")
        self.assertEqual(self.confirm(p)["state"], "committed")
        with self.assertRaisesRegex(Denied, "check_existing_result"):
            self.prepare()
        self.counts(erp=1, lookups=True)
        self.counts(erp=1)

    def test_reservation_failure_rolls_back_consumption_and_audit(self):
        p = self.prepare()
        before = self.lab.audit()
        mark = self.lab._mark

        def interrupted(db, operation, state):
            mark(db, operation, state)
            raise sqlite3.OperationalError("synthetic disk interruption")

        with patch.object(self.lab, "_mark", interrupted), self.assertRaises(sqlite3.OperationalError):
            self.confirm(p)
        self.lab = self.restart()
        self.assertEqual(self.lab.audit(), before)
        self.assertEqual(self.recover(p)["state"], "prepared")
        self.counts()
        self.assertEqual(self.confirm(p)["state"], "committed")
        self.counts(erp=1)

    def test_cancel_is_independent_before_or_after_reservation(self):
        first, second, third = self.prepare(), self.prepare("wecom"), self.prepare("mail")
        self.lab.reserve(self.grant, first["ticket"], first["digest"])
        self.lab = self.restart()
        for p in (first, second):
            self.assertEqual(self.lab.cancel(self.grant, p["ticket"])["state"], "cancelled")
            with self.assertRaises(Denied):
                self.confirm(p)
            with self.assertRaises(Denied):
                self.lab.dispatch(self.grant, p["operation"])
        self.assertEqual(self.confirm(third)["state"], "local_draft")
        self.counts(mail=1)

    def test_revocation_before_delivery_and_grant_scope(self):
        p = self.prepare()
        self.lab.reserve(self.grant, p["ticket"], p["digest"])
        for other in (replace(self.grant, employee="other"), replace(self.grant, session="other"),
                      replace(self.grant, company="BB"), replace(self.grant, generation=2)):
            with self.assertRaises(Denied):
                self.lab.recover(other, p["operation"])
        self.lab.revoke(self.grant)
        self.lab = self.restart()
        with self.assertRaises(Denied):
            self.lab.dispatch(self.grant, p["operation"])
        with self.assertRaises(Denied):
            self.lab.bind(self.grant, self.row)
        self.grant = replace(self.grant, authorization=2)
        self.lab.bind(self.grant, self.row)
        self.assertEqual(self.recover(p)["state"], "stale")
        self.counts()

    def test_expiry_order_version_and_session_age(self):
        p = self.prepare()
        self.lab.bind(self.grant, self.row, order=replace(self.order, revision=2, quantity="2.1"))
        with self.assertRaises(Denied):
            self.confirm(p)
        fresh = self.prepare()
        self.now = 160
        with self.assertRaisesRegex(Denied, "expired"):
            self.confirm(fresh)
        self.assertEqual(self.recover(fresh)["state"], "stale")
        self.now = 499
        last = self.prepare()
        self.assertEqual(last["preview"]["expires_at"], 500)
        self.now = 500
        with self.assertRaisesRegex(Denied, "expired"):
            self.confirm(last)
        self.counts()

    def test_wrong_document_is_not_a_confirmation(self):
        self.lab.configure("erp", mode="wrong_document")
        p = self.prepare()
        self.assertEqual(self.confirm(p)["state"], "unknown")
        self.assertEqual(self.recover(p)["state"], "unknown")
        self.counts(erp=1)

    def test_rejection_survives_restart_without_new_effect(self):
        self.lab.configure("mail", mode="rejected")
        p = self.prepare("mail")
        self.assertEqual(self.confirm(p)["state"], "rejected")
        self.lab = self.restart()
        self.assertEqual(self.confirm(p)["state"], "rejected")
        self.counts(mail=1)

    def test_log_is_metadata_only_and_input_cannot_mutate_target(self):
        p = self.prepare("mail")
        original = p["preview"]["payload"]["body"]
        p["preview"]["payload"]["body"] = "synthetic modified body"
        self.confirm(p)
        self.assertEqual(self.lab.draft(self.grant, p["operation"])["body"], original)
        logs = self.lab.audit()
        for item in logs:
            self.assertEqual(set(item), {"trace", "action", "revision", "state"})
        for secret in (p["ticket"], p["digest"], p["operation"], self.grant.employee,
                       self.grant.session, "example.invalid", self.row.warehouse, original):
            self.assertNotIn(secret, str(logs))
        self.assertNotIn(p["ticket"].encode(), self.path.read_bytes())
        self.counts(mail=1)

    def test_rollback_pauses_pending_and_preserves_status(self):
        self.lab.configure("mail", mode="lost_ack")
        saved = self.prepare("mail")
        self.assertEqual(self.confirm(saved)["state"], "unknown")
        first, second = self.prepare("wecom"), self.prepare()
        self.lab.reserve(self.grant, first["ticket"], first["digest"])
        self.lab.pause()
        self.lab = self.restart()
        for item in (first, second):
            with self.assertRaises(Denied):
                self.confirm(item)
            self.assertEqual(self.recover(item)["state"], "stale")
        self.assertFalse(any(info["enabled"] for info in self.lab.connections().values()))
        self.assertEqual(self.recover(saved)["state"], "local_draft")
        self.lab.allow_recipient("mail", "supplier1", False)
        with self.assertRaises(Denied):
            self.lab.draft(self.grant, saved["operation"])
        self.counts(mail=1)

    def test_two_reviewers_share_one_native_order(self):
        other = replace(self.grant, employee="member2", session="device2", channel="wecom")
        row = replace(self.row, ref="b" * 32)
        self.lab.bind(other, row, order=replace(self.order, ref=row.ref))
        first = self.prepare()
        second = self.lab.prepare(other, row.ref, "erp")
        for member, item in ((self.grant, first), (other, second)):
            self.lab.reserve(member, item["ticket"], item["digest"])
        self.assertEqual(self.lab.dispatch(other, second["operation"])["state"], "committed")
        with self.assertRaises(Denied):
            self.lab.dispatch(self.grant, first["operation"])
        self.assertEqual(self.recover(first)["state"], "stale")
        with self.assertRaises(Denied):
            self.recover(second)
        self.counts(erp=1)

    def test_handoff_race_cannot_reuse_confirmation(self):
        p = self.prepare()
        new = replace(self.grant, channel="wecom", session="device2", generation=2)
        barrier = Barrier(2)

        def click():
            barrier.wait(timeout=5)
            try:
                self.confirm(p)
            except Denied:
                pass  # Handoff can linearise before any of the three transactions.

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(click)
            barrier.wait(timeout=5)
            self.restart().bind(new, self.row, order=self.order)
            pending.result()
        self.grant = new
        with self.assertRaises(Denied):
            self.confirm(p)
        state = self.recover(p)["state"]
        self.assertIn(state, ("stale", "committed"))
        if state == "stale":
            self.confirm(self.prepare())
        self.counts(erp=1)

    def test_unknown_holds_across_new_card_and_new_ticket_requests(self):
        self.lab.configure("mail", mode="timeout")
        first = self.prepare("mail")
        self.assertEqual(self.confirm(first)["state"], "unknown")
        self.row = replace(self.row, ref="b" * 32, revision=2, available=None)
        self.lab.bind(self.grant, self.row)
        with self.assertRaisesRegex(Denied, "check_existing_result"):
            self.prepare("mail", recipient="supplier2", attachment="guide1")
        self.assertEqual(self.lab.cancel(self.grant, first["ticket"])["state"], "unknown")
        self.counts(mail=1)


if __name__ == "__main__":
    unittest.main()
