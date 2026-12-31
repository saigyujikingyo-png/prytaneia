"""Disconnected desktop events against a disposable, synthetic Effects ledger."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from demo_view_flow import Flow
from office_view_effects import Denied, Effects


class DraftReview(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.now = 1000
        self.lab = Effects(root / "demo.db", clock=lambda: self.now)
        self.flow = Flow(self.lab, clock=lambda: self.now)
        self.select()

    def send(self, event, **fields):
        return self.flow.event(json.dumps(dict(event=event, **fields)))

    def select(self):
        picked = self.send("detail", order=[0, 1, 2], ordinal=2)
        self.selection = picked["selection"]
        self.assertEqual(picked["batch"], "0007")
        return picked["receipts"]

    def prepare(self, action="mail", recipient="supplier1", wording=""):
        return self.send("prepare", action=action, selection=self.selection,
                         recipient=recipient, wording=wording)

    def confirm(self, card, selection=None):
        return self.send("confirm", action=card["action"], selection=selection or self.selection,
                         preview=card["preview"])

    def status(self, action="mail"):
        return self.send("status", action=action, selection=self.selection)

    def rejected(self):
        self.lab.configure("mail", mode="rejected")
        card = self.prepare()
        receipt = self.confirm(card)
        self.assertEqual(receipt["state"], "rejected")
        self.lab.configure("mail", mode="ok")
        return card, receipt

    def test_partial_rejection_allows_one_new_local_draft_and_no_repeat_reminder(self):
        review = self.prepare("wecom", "buyer1")
        accepted = self.confirm(review)
        self.assertEqual(accepted["state"], "accepted")
        old, refused = self.rejected()
        self.assertEqual(self.select(), dict(wecom="accepted", mail="rejected"))
        with self.assertRaises(Denied):
            self.prepare("wecom", "buyer2")
        revised = self.prepare(wording="lead_time")
        self.assertNotEqual(revised["preview"], old["preview"])
        self.assertNotEqual(revised["payload"]["body"], old["payload"]["body"])
        for card in (old, review):
            with self.assertRaises(Denied):
                self.confirm(card)
        self.assertEqual(self.status("wecom"), accepted)
        self.assertEqual(self.lab.counts(), dict(erp=0, wecom=1, mail=1))
        saved = self.confirm(revised)
        self.assertEqual(saved["state"], "local_draft")
        self.assertNotEqual(saved["operation"], refused["operation"])
        self.assertEqual(self.lab.draft(self.flow._grant, saved["operation"]), revised["payload"])
        self.assertEqual(revised["payload"]["destination"], "local_only")
        self.assertEqual(self.status(), saved)
        self.assertEqual(self.status("wecom"), accepted)
        with self.assertRaises(Denied):
            self.confirm(revised)
        with self.assertRaises(Denied):
            self.prepare()
        self.assertEqual(self.lab.counts(), dict(erp=0, wecom=1, mail=2))

    def test_reselect_edit_recipient_and_cancel_require_fresh_confirmation(self):
        old, rejected = self.rejected()
        selection = self.selection
        self.select()
        first = self.prepare(wording="lead_time")
        second = self.prepare(recipient="supplier2", wording="lead_time")
        for card, selected in ((old, selection), (old, self.selection), (first, self.selection),
                               (second, selection)):
            with self.assertRaises(Denied):
                self.confirm(card, selected)
        self.assertEqual(self.status(), rejected)
        result = self.send("cancel", action="mail", selection=self.selection, preview=second["preview"])
        self.assertEqual(result["state"], "cancelled")
        with self.assertRaises(Denied):
            self.confirm(second)
        self.assertEqual(self.lab.counts(), dict(erp=0, wecom=0, mail=1))
        latest = self.prepare(recipient="supplier2")
        self.assertEqual(self.confirm(latest)["state"], "local_draft")
        self.assertEqual(self.lab.counts(), dict(erp=0, wecom=0, mail=2))

    def test_unresolved_draft_is_lookup_only_even_after_reselection(self):
        self.lab.configure("mail", mode="timeout")
        card = self.prepare()
        receipt = self.confirm(card)
        self.assertEqual(receipt["state"], "unknown")
        self.assertEqual(self.select(), {"mail": "unknown"})
        self.lab.configure("mail", mode="ok")
        with self.assertRaises(Denied):
            self.prepare(recipient="supplier2", wording="lead_time")
        with self.assertRaises(Denied):
            self.confirm(card)
        self.assertEqual(self.status(), receipt)
        self.assertEqual(self.lab.counts(lookups=True)["mail"], 1)
        self.assertEqual(self.lab.counts(), dict(erp=0, wecom=0, mail=1))

    def test_interrupted_revised_draft_uses_original_receipt_only(self):
        self.rejected()
        self.lab.configure("mail", mode="interrupted")
        revised = self.prepare(wording="lead_time")
        receipt = self.confirm(revised)
        self.assertEqual(receipt["state"], "unknown")
        with self.assertRaises(Denied):
            self.confirm(revised)
        with self.assertRaises(Denied):
            self.prepare()
        original = self.status()
        self.assertEqual(original["operation"], receipt["operation"])
        self.assertEqual(original["state"], "local_draft")
        self.assertEqual(self.status(), original)
        self.assertEqual(self.lab.counts(lookups=True)["mail"], 1)
        self.assertEqual(self.lab.counts(), dict(erp=0, wecom=0, mail=2))

    def test_returned_state_cannot_reopen_a_saved_draft(self):
        saved = self.confirm(self.prepare())
        self.assertEqual(saved["state"], "local_draft")
        saved["state"] = "rejected"
        with self.assertRaises(Denied):
            self.prepare(wording="lead_time")
        self.status()["state"] = "rejected"
        with self.assertRaises(Denied):
            self.prepare(wording="lead_time")
        self.assertEqual(self.lab.counts(), dict(erp=0, wecom=0, mail=1))

    def test_recipient_revocation_and_disabled_actions_stay_blocked(self):
        _, refused = self.rejected()
        self.lab.allow_recipient("mail", "supplier2", False)
        with self.assertRaises(Denied):
            self.prepare(recipient="supplier2")
        self.lab.configure("mail", enabled=False)
        with self.assertRaises(Denied):
            self.prepare()
        self.assertEqual(self.status(), refused)
        self.assertEqual(self.lab.counts(), dict(erp=0, wecom=0, mail=1))
