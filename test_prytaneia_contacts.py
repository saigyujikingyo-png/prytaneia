"""Contact is a separate, expiring consent on a real job."""

from concurrent.futures import ThreadPoolExecutor
import http.client
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from central import Rejected, encode
from office_authority import Office, Offline
from office_storage import backup, release_restore, restore
from test_prytaneia_shared import SharedFixture


class ContactFixture(SharedFixture):
    def setUp(self):
        super().setUp()
        self.pair()
        self.doc = self.left["doc"]

    def claim(self, who="maker", role="source", slot="need", *, doc=None, seconds=80):
        args = dict(doc=doc or self.doc, role=role, expires=self.now[0] + seconds)
        if slot is not None:
            args["slot"] = slot
        status, scope = self.call("contact.preview", args, who)
        self.assertEqual(status, 200, scope)
        self.assertEqual(scope["person"], who)
        return dict(args, pin=scope["pin"], nonce=self.nonce())

    def offer(self, *args, **kwargs):
        params = self.claim(*args, **kwargs)
        who = args[0] if args else "maker"
        status, reply = self.call("contact.offer", params, who)
        self.assertEqual(status, 200, reply)
        return reply["offer"]

    def mine(self, actor):
        status, data = self.call("org.mine", {}, actor)
        self.assertEqual(status, 200)
        return data["offers"]


class ContactTests(ContactFixture):
    def test_membership_is_personal_and_never_implies_contact(self):
        a = self.a
        stamp = a.checkpoint()
        status, data = self.call("org.mine", {}, "sales-a")
        self.assertEqual(status, 200)
        self.assertEqual(
            data,
            dict(
                projects=[dict(project="orders", teams=["coordinators", "routing"])],
                offers=[],
            ),
        )
        for role, actor, slot in (
            ("source", "maker", "need"),
            ("reviewer", "lead", None),
            ("recipient", "sales-a", "need"),
        ):
            self.claim(actor, role, slot)
        self.assertEqual(a.checkpoint(), stamp)
        self.assertFalse(a.one("SELECT 1 FROM contact_offers"))
        self.assertFalse(a.one("SELECT 1 FROM proposals"))
        self.assertEqual(self.call("org.mine", {"actor": "lead"}, "maker")[0], 400)
        self.assertNotIn("sales-b", encode(data))

    def test_cross_entity_audience_is_explicit_before_consent(self):
        for who, role, slot, scope, entity in (
            ("sales-a", "recipient", "need", "input_stewards", "factory"),
            ("maker", "source", "need", "receiving_coordinators", "operations"),
            ("lead", "reviewer", None, "receiving_editors", "operations"),
        ):
            params = dict(doc=self.doc, role=role, slot=slot, expires=1070)
            preview = self.call("contact.preview", params, who)[1]
            self.assertEqual(preview["entity"], "operations")
            self.assertEqual(
                (preview["audience"], preview["audience_entity"]), (scope, entity)
            )
            self.assertNotIn(self.left["need"]["source"], encode(preview))
            self.assertNotIn("issuers", encode(preview))
            claim = dict(params, pin=preview.pop("pin"), nonce=self.nonce())
            self.assertEqual(
                self.call(
                    "contact.offer", dict(claim, audience_entity="operations"), who
                )[0],
                400,
            )
            self.assertEqual(self.call("contact.offer", claim, who)[0], 200)
            offer = self.mine(who)[0]
            offer.pop("offer")
            self.assertEqual(offer, preview)

    def test_one_sided_and_wrong_person_cannot_offer_or_disclose(self):
        p = dict(doc=self.doc, slot="need", role="source", expires=1100)
        for who, role, slot in (
            ("maker", "source", "supply"),
            ("warehouse", "source", "need"),
            ("lead", "source", "need"),
            ("maker", "recipient", "need"),
            ("sales-a", "reviewer", None),
            ("finance", "recipient", "need"),
            ("observer", "recipient", "supply"),
            ("sales-b", "recipient", "need"),
        ):
            with self.subTest(who=who, role=role):
                self.assertEqual(
                    self.call("contact.preview", dict(p, role=role, slot=slot), who)[0],
                    404,
                )
        for update in [
            dict(role="boss"),
            dict(slot=None),
            dict(expires=True),
            dict(expires="1100"),
            dict(role="reviewer", slot="supply"),
            dict(actor="alternate"),
            dict(person="maker"),
        ]:
            self.assertEqual(
                self.call("contact.preview", dict(p, **update), "maker")[0], 400
            )
        self.assertEqual(
            self.call("contact.preview", dict(p, expires=1000), "maker")[0], 409
        )
        self.assertEqual(
            self.call("contact.preview", p, "sales-b"),
            self.call("contact.preview", dict(p, doc="unknown"), "sales-b"),
        )
        claim = self.claim("lead", "reviewer", None)
        self.assertEqual(self.call("contact.offer", claim, "alternate")[0], 409)
        for alteration in (
            dict(expires=1001),
            dict(doc=self.right["doc"]),
            dict(role="recipient", slot="need"),
        ):
            self.assertEqual(
                self.call("contact.offer", dict(claim, **alteration), "lead")[0], 409
            )
        self.assertFalse(self.mine("lead"))

    def test_replacement_withdrawal_and_lost_responses(self):
        p = self.claim()
        first = self.call("contact.offer", p, "maker")[1]
        self.assertEqual(first, self.call("contact.offer", p, "maker")[1])
        self.assertEqual(
            self.call("contact.offer", dict(p, nonce=self.nonce()), "maker")[0], 409
        )
        self.assertEqual(
            self.call("contact.offer", dict(p, expires=1200), "maker")[0], 409
        )
        next_id = self.offer()
        self.assertEqual([x["offer"] for x in self.mine("maker")], [next_id])
        self.assertEqual(
            self.call("contact.withdraw", dict(first, nonce=self.nonce()), "maker")[0],
            409,
        )
        stop = dict(offer=next_id, nonce="withdraw")
        self.assertEqual(self.call("contact.withdraw", stop, "lead")[0], 404)
        stale = self.claim()
        reply = self.call("contact.withdraw", stop, "maker")
        self.assertEqual(reply, (200, dict(withdrawn=next_id)))
        self.assertEqual(self.call("contact.offer", stale, "maker")[0], 409)
        fresh = self.offer()
        self.assertEqual(self.call("contact.withdraw", stop, "maker"), reply)
        self.assertEqual(self.call("contact.offer", p, "maker")[1], first)
        self.assertEqual([x["offer"] for x in self.mine("maker")], [fresh])

    def test_two_people_cannot_claim_each_other_and_concurrent_self_edits_serialize(
        self,
    ):
        requests = [self.claim(seconds=50), self.claim(seconds=90)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(
                pool.map(lambda x: self.call("contact.offer", x, "maker"), requests)
            )
        self.assertEqual(sorted(s for s, _ in replies), [200, 409])
        self.assertEqual(len(self.mine("maker")), 1)
        self.assertFalse(self.mine("buyer"))
        self.assertEqual(
            self.a.one("SELECT count(*) FROM changes WHERE kind='contact.offer'")[0], 1
        )

    def test_both_contact_directions_lapse_on_slot_withdrawal_and_do_not_revive(self):
        self.offer()
        self.offer("sales-a", "recipient", "need")
        other = self.offer("lead", "reviewer", None)
        self.shop.release(self.left, "need", active=False)
        self.shop.release(self.left, "need")
        self.assertEqual(self.mine("sales-a"), [])
        self.assertEqual(self.mine("maker"), [])
        self.assertEqual(self.mine("lead")[0]["offer"], other)

    def test_both_policy_epochs_and_issuer_reentry(self):
        first = self.offer()
        self.offer("lead", "recipient", "need")
        self.shop.allow(self.left, "lead", "discover", active=False)
        self.assertFalse(self.mine("maker"))
        self.assertFalse(self.mine("lead"))
        self.shop.allow(self.left, "lead", "discover")
        self.assertFalse(self.mine("maker"))
        self.assertFalse(self.mine("lead"))
        self.assertEqual(
            self.a.withdraw_contact("maker", first, self.nonce()), {"withdrawn": first}
        )
        p = self.claim()
        other = self.offer("lead", "recipient", "need")
        self.a.membership("local-operator", "maker", "issuers", False)
        self.a.membership("local-operator", "maker", "issuers", True)
        self.assertEqual(self.call("contact.offer", p, "maker")[0], 409)
        self.assertFalse(self.mine("lead"))
        self.a.withdraw_contact("lead", other, self.nonce())

    def test_time_bound_and_removal_of_own_rights_do_not_prevent_retraction(self):
        self.shop.allow(self.left, "lead", "history", expires=1020.0)
        self.assertRaises(
            Rejected, self.a.contact_preview, "lead", self.doc, "reviewer", 1021
        )
        self.offer("lead", "reviewer", None, seconds=20)
        self.now[0] += 20
        self.assertFalse(self.mine("lead"))
        self.offer()
        own = self.mine("maker")[0]["offer"]
        self.a.membership("local-operator", "maker", "issuers", False)
        self.assertFalse(self.mine("maker"))
        self.assertEqual(
            self.call("contact.withdraw", dict(offer=own, nonce="close"), "maker")[0],
            200,
        )

    def test_at_capacity_a_person_can_still_find_renew_and_retract_their_live_links(
        self,
    ):
        with patch("office_contacts.CONTACT_LIMIT", 1):
            self.offer()
            claim = self.claim(doc=self.right["doc"])
            self.assertEqual(self.call("contact.offer", claim, "maker")[0], 409)
            renewed = self.offer(seconds=20)
            self.assertEqual([r["offer"] for r in self.mine("maker")], [renewed])
            self.a.withdraw_contact("maker", renewed, self.nonce())
            self.offer(doc=self.right["doc"], seconds=10)
            self.now[0] += 10
            self.offer()
            self.shop.release(self.left, "need", active=False)
            self.assertFalse(self.mine("maker"))
            self.offer(doc=self.right["doc"])

    def test_a_bounded_role_cannot_make_the_entire_job_unreadable(self):
        with patch("office_contacts.CONTACT_LIMIT", 1):
            first = self.offer("lead", "reviewer", None)
            claim = self.claim("alternate", "reviewer", None)
            self.assertEqual(self.call("contact.offer", claim, "alternate")[0], 409)
            self.assertFalse(self.mine("alternate"))
            view = self.a.flow("sales-a", self.doc)
            self.assertEqual(
                [r["person"] for r in view["nodes"][0]["reviewers"]], ["lead"]
            )
            self.a.withdraw_contact("lead", first, self.nonce())
            self.assertEqual(self.call("contact.offer", claim, "alternate")[0], 200)

    def test_only_the_new_offers_own_deadline_is_a_commit_condition(self):
        spare = self.shop.order(self.stock, need=self.left["need"])
        self.shop.release(spare)
        self.offer(doc=spare["doc"])
        self.shop.release(spare, "need", active=False)
        # Two unexpired records force the slow count. One has lost scope
        # and the other's time limit should not apply to the new offer.
        self.offer(seconds=1)
        to_other = self.claim(doc=self.right["doc"])
        capacity = self.a._check_contact_capacity

        def tick(*args):
            capacity(*args)
            self.now[0] += 1

        with (
            patch.object(self.a, "_check_contact_capacity", side_effect=tick),
            patch("office_contacts.CONTACT_LIMIT", 2),
        ):
            self.assertEqual(self.call("contact.offer", to_other, "maker")[0], 200)
            stale = self.claim(seconds=1)
            self.assertEqual(self.call("contact.offer", stale, "maker")[0], 409)
        self.assertEqual([x["doc"] for x in self.mine("maker")], [self.right["doc"]])

    def test_offer_and_implicit_replacement_rollback_together(self):
        old = self.offer()
        args = self.claim(seconds=1)

        def late(point):
            if point == "before_commit":
                self.now[0] += 1

        checkpoint = self.a.checkpoint()
        with patch.object(self.a, "fault", late):
            self.assertEqual(self.call("contact.offer", args, "maker")[0], 409)
        self.assertEqual(self.a.checkpoint(), checkpoint)
        self.assertEqual(old, self.mine("maker")[0]["offer"])

    def test_offer_visibility_does_not_change_any_existing_right_or_approval(self):
        a = self.a
        old_rights = [
            tuple(r) for r in a.db.execute("SELECT * FROM grants ORDER BY rowid")
        ]
        view = a.basis("lead", self.doc)
        marks = {who: a.workday(who) for who in ("lead", "sales-a", "maker")}
        self.offer()
        self.offer("lead", "reviewer", None)
        self.offer("sales-a", "recipient", "need")
        self.assertEqual(
            old_rights,
            [tuple(r) for r in a.db.execute("SELECT * FROM grants ORDER BY rowid")],
        )
        self.assertEqual(view, a.basis("lead", self.doc))
        self.assertEqual(marks, {who: a.workday(who) for who in marks})
        self.assertFalse(a.one("SELECT 1 FROM review_assignments"))
        self.assertFalse(a.one("SELECT 1 FROM proposals"))

    def test_old_directory_copy_cannot_bring_a_withdrawn_name_back_into_service(self):
        root = self.root.parent
        token = self.offer()
        self.offer("warehouse", "source", "supply")
        original = backup(self.a, root / "before")
        self.a.withdraw_contact("maker", token, self.nonce())
        after = backup(self.a, root / "after")
        restore(root / "before", root / "old", original)
        self.assertRaises(
            ValueError, release_restore, root / "old", root / "after", after
        )
        self.assertRaises(ValueError, Office, root / "old", Offline(), workers=0)
        restore(root / "after", root / "current", after)
        release_restore(root / "current", root / "after", after)
        app = Office(root / "current", Offline(), clock=lambda: self.now[0], workers=0)
        try:
            self.assertEqual(app.organization("maker")["offers"], [])
            visible = app.flow("sales-a", self.doc)
            self.assertEqual(visible, self.a.flow("sales-a", self.doc))
            self.assertEqual(
                [c["person"] for edge in visible["edges"] for c in edge["contacts"]],
                ["warehouse"],
            )
        finally:
            app.stop()

    def test_commit_then_restart_and_expire_on_chunk_boundary(self):
        self.offer(seconds=5)
        expected = self.mine("maker")
        self.app.stop()
        self.shop.a = self.server.app = self.app = self.a = self.make()
        self.assertEqual(expected, self.mine("maker"))

        def expire(_):
            self.server.before_chunk = None
            self.now[0] += 5

        self.server.before_chunk = expire
        with self.assertRaises(http.client.IncompleteRead) as exc:
            self.call("org.mine", {}, "maker")
        self.assertEqual(exc.exception.partial, b"")
        self.assertFalse(self.mine("maker"))


class ContactsRecovery(unittest.TestCase):
    def test_recovery_without_an_exclusion_index_fails_closed(self):
        with TemporaryDirectory() as d:
            Office(d, Offline(), workers=0).stop()
            db = sqlite3.connect(Path(d) / "ledger.sqlite")
            try:
                with db:
                    db.execute("DROP INDEX current_contact")
            finally:
                db.close()
            with self.assertRaisesRegex(ValueError, "contact constraint"):
                Office(d, Offline(), workers=0)
