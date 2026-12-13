"""Two independently approved deliverables. Synthetic values, no external send."""

import io
import json
from unittest.mock import patch

from central import Rejected
from test_prytaneia_coordination import CoordinationFixture


class DerivedFixture(CoordinationFixture):
    def setUp(self):
        super().setUp()
        a = self.app
        self.tokens.update(
            a.seed(
                ["shipper", "relief"],
                {"logistics": ["shipper", "relief"]},
                [("dispatch", "logistics", ["shipper", "relief"])],
            )
        )
        self.next_doc = self.target()
        self.scope_args = dict(
            doc=self.dest, slot="product", target=self.next_doc, output="window"
        )
        self.scope = a.basis_scope("qa", **self.scope_args)

    def target(self, *, source=None, **rule):
        doc = self.app.create(
            "shipper", "logistics", "confidential dispatch", self.nonce()
        )["doc"]
        self.app.configure_release(
            "local-operator",
            doc,
            "dispatchPlan",
            "dispatch",
            "dispatch",
            [
                dict(
                    slot="window",
                    source=source or self.dest,
                    topic="commitment",
                    team="approval",
                    upstream=True,
                )
                | rule
            ],
            dict(logistics="carrier", sales="trader"),
            self.nonce(),
            reusable=True,
        )
        return doc

    def parent(self, scopes=None, *, value="Confirmed"):
        scopes = scopes if scopes is not None else {s: self.scope for s in self.sources}
        self.grants = {s: self.allow(s, onward=scopes.get(s)) for s in self.sources}
        a = self.app
        self.published = self.publish_offer(a.basis("lead", self.dest)["basis"])
        self.commitment = a.set_field(
            "lead", self.dest, "commitment", self.published, value, 0, self.nonce()
        )["event"]

    def forward(self, **overrides):
        return self.app.attest(
            "lead",
            **(
                dict(
                    doc=self.next_doc,
                    slot="window",
                    source=self.dest,
                    version=self.published,
                    event=self.commitment,
                    expected=0,
                    active=True,
                    expires=1300,
                    nonce=self.nonce(),
                )
                | overrides
            ),
        )["decision"]

    def child(self):
        self.parent()
        self.forward()
        a = self.app
        d = a.draft(
            "shipper",
            self.next_doc,
            io.BytesIO(b"dispatch plan"),
            None,
            "manual",
            self.nonce(),
        )["draft"]
        a.review(
            "shipper",
            self.next_doc,
            d,
            self.nonce(),
            basis=a.basis("shipper", self.next_doc)["basis"],
        )
        self.draft_id = d
        v = a.publish("shipper", self.next_doc, d, None, self.nonce())["version"]
        prop = a.propose(
            "shipper",
            self.next_doc,
            v,
            "fixture:inbox",
            "dispatchPlan",
            "Ready",
            1500,
            self.nonce(),
        )
        a.approve("shipper", prop["proposal"], prop["digest"], self.nonce())
        return prop["proposal"], prop["digest"]


class DerivationTests(DerivedFixture):
    def test_each_issuer_decides_a_single_known_destination(self):
        a = self.app
        self.assertEqual(
            self.scope,
            dict(
                slot="window",
                topic="commitment",
                entity="carrier",
                recipients="dispatch",
                purpose="dispatchPlan",
                doc=self.next_doc,
            ),
        )
        self.assertEqual(
            self.call("basis.scope", self.scope_args, "qa"), (200, self.scope)
        )
        for who in ["outsider", "shipper", "lead", "editor"]:
            self.assertEqual(self.call("basis.scope", self.scope_args, who)[0], 404)
        for args in [dict(target=self.dest), dict(output="variant"), dict(slot="no")]:
            self.assertEqual(
                self.call("basis.scope", self.scope_args | args, "qa")[0], 404
            )
        req = self.request(onward=self.scope)
        for key in self.scope:
            self.assertRaises(
                Rejected,
                a.attest,
                "qa",
                **(req | dict(onward=self.scope | {key: "fake"})),
            )
        self.assertRaises(Rejected, a.attest, "qa", **(req | dict(onward=True)))
        self.assertRaises(
            Rejected, a.attest, "qa", **(req | dict(onward=self.scope | {"extra": 1}))
        )
        status, accepted = self.call("basis.decide", req, "qa")
        self.assertEqual(status, 200)
        self.assertEqual(a.attest("qa", **req), accepted)
        self.assertRaises(Rejected, a.attest, "qa", **(req | dict(onward=None)))
        active = a.handover("qa", include_released=True)["items"]
        self.assertEqual(
            next(x["onward"] for x in active if x["slot"] == "product"), self.scope
        )

    def test_child_can_only_see_its_own_separate_summary(self):
        a = self.app
        self.parent()
        self.assertIsNone(a.basis("shipper", self.next_doc)["basis"])
        self.assertRaises(Rejected, self.forward, expires=1300.1)
        self.forward()
        view = a.basis("shipper", self.next_doc)
        self.assertTrue(view["basis"])
        self.assertEqual(
            view["inputs"],
            [
                dict(
                    slot="window",
                    entity="trader",
                    state="released",
                    value="Confirmed",
                    expires=1300,
                )
            ],
        )
        text = json.dumps([view, a.handover("shipper")])
        for private in [
            self.dest,
            self.published,
            self.sources["product"],
            "confidential",
            "Model A only",
            "2032-02-18",
            "qa",
            "factory",
            "lead",
            "commitment",
            "approval",
        ]:
            self.assertNotIn(private, text)
        for doc in [self.dest, *self.sources.values()]:
            self.assertRaises(Rejected, a.read, "shipper", doc)
        self.assertRaises(Rejected, a.basis, "relief", self.next_doc)

    def test_old_single_hop_grants_do_not_expand(self):
        self.parent({})
        self.assertRaises(Rejected, self.forward)
        self.assertIsNone(self.app.basis("shipper", self.next_doc)["basis"])
        item = next(
            x for x in self.app.handover("lead")["items"] if x["doc"] == self.next_doc
        )
        self.assertEqual(item["action"], "await_upstream")
        self.assertIsNone(item["valid_until"])

    def test_one_missing_consent_blocks_the_entire_derived_field(self):
        self.parent({"schedule": self.scope})
        self.assertRaises(Rejected, self.forward)

    def test_different_identity_even_with_same_policy_and_values(self):
        clone = self.app.open_release(
            "shipper", self.next_doc, "Another", self.nonce()
        )["doc"]
        self.parent()
        self.assertRaises(Rejected, self.forward, doc=clone)
        self.forward()
        self.assertIsNone(self.app.basis("shipper", clone)["basis"])

    def test_role_changes_and_non_author_cannot_reissue(self):
        a = self.app
        a.membership("local-operator", "editor", "approval", True)
        a.rule("lead", self.dest, "p:editor", "publish", True, None, self.nonce())
        self.parent()
        req = dict(
            doc=self.next_doc,
            slot="window",
            source=self.dest,
            version=self.published,
            event=self.commitment,
            expected=0,
            active=True,
            expires=1299,
            nonce=self.nonce(),
        )
        self.assertRaises(Rejected, a.attest, "editor", **req)
        self.forward()
        a.membership("local-operator", "lead", "approval", False)
        self.assertIsNone(a.basis("shipper", self.next_doc)["basis"])
        a.membership("local-operator", "lead", "approval", True)
        self.assertIsNone(a.basis("shipper", self.next_doc)["basis"])

    def test_stale_source_blocks_delivery_and_same_value_regrant_does_not_revive_review(
        self,
    ):
        a = self.app
        p, d = self.child()
        self.correct("Model A only")
        self.assertIsNone(a.basis("shipper", self.next_doc)["basis"])
        self.assertRaises(Rejected, a.preview, "shipper", p)
        self.allow("product", expected=self.grants["product"], onward=self.scope)
        self.assertIsNone(a.basis("shipper", self.next_doc)["basis"])
        with patch.object(self.sink, "submit") as write:
            self.assertRaises(Rejected, a.deliver, "shipper", p, d, self.sink)
            write.assert_not_called()
        self.assertEqual(a.handover("shipper")["items"][0]["affected"], ["window"])
        self.assertEqual(a.handover("shipper")["items"][0]["action"], "recheck")
        self.assertTrue(a.basis("lead", self.dest)["basis"])

    def test_receipt_survives_but_a_correction_is_required(self):
        a = self.app
        p, d = self.child()
        receipt = a.deliver("shipper", p, d, self.sink)
        self.assertTrue(receipt["receipt"])
        a.attest(
            "qa",
            **self.request(
                active=False,
                version=None,
                event=None,
                expires=None,
                expected=self.grants["product"],
            ),
        )
        self.assertEqual(
            a.handover("shipper")["items"],
            [
                dict(
                    doc=self.next_doc,
                    entity="carrier",
                    purpose="dispatchPlan",
                    action="correct_delivery",
                    affected=["window"],
                )
            ],
        )
        self.assertEqual(
            a.one("SELECT terminal FROM proposals WHERE id=?", (p,))[0],
            receipt["receipt"],
        )

    def test_withdrawal_remains_possible_when_parent_expired(self):
        self.parent()
        previous = self.forward()
        self.now[0] = 1300
        self.assertIsNone(self.app.basis("shipper", self.next_doc)["basis"])
        self.assertGreater(
            self.forward(
                active=False, version=None, event=None, expires=None, expected=previous
            ),
            previous,
        )

    def test_grant_deadline_checked_again_at_commit(self):
        self.parent()

        def tick(phase):
            if phase == "before_commit":
                self.now[0] = 1300

        with patch.object(self.app, "fault", tick), self.assertRaises(Rejected):
            self.forward()
        self.assertIsNone(self.app._latest_decision(self.next_doc, "window"))

    def test_no_implicit_management_or_forward_chain(self):
        self.assertRaises(Rejected, self.target, upstream=False)
        self.assertRaises(Rejected, self.target, upstream=1)
        d = self.app.create("shipper", "logistics", "Third", self.nonce())["doc"]
        self.assertRaisesRegex(
            Rejected,
            "forwarded",
            self.app.configure_release,
            "local-operator",
            d,
            "third",
            "dispatch",
            "dispatch",
            [
                dict(
                    slot="final",
                    topic="f",
                    source=self.next_doc,
                    team="dispatch",
                    upstream=True,
                )
            ],
            dict(logistics="carrier"),
            self.nonce(),
        )
        self.assertIsNone(self.app._plan(d))

    def test_damaged_parent_record_or_slot_cannot_be_a_plain_source(self):
        self.parent()
        self.forward()
        a = self.app
        with a.tx():
            a.db.execute(
                "UPDATE events SET text='drift' WHERE id=?", (self.events["schedule"],)
            )
        self.assertRaises(Rejected, a.basis, "shipper", self.next_doc)
        with a.tx():
            a.db.execute(
                "UPDATE release_slots SET upstream=0 WHERE doc=?", (self.next_doc,)
            )
        self.assertRaises(Rejected, a.basis, "shipper", self.next_doc)

    def test_scope_corruption_fails_closed_on_recheck(self):
        self.parent()
        self.forward()
        a = self.app
        with a.tx():
            a.db.execute(
                "UPDATE attestations SET onward=NULL WHERE id=?",
                (self.grants["product"],),
            )
        self.assertIsNone(a.basis("shipper", self.next_doc)["basis"])
