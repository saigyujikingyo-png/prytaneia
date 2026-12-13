"""Two entities, three real files, no production data, network service or model."""

import http.client
import io
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
import json
from unittest.mock import patch

from central import Rejected
from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from test_prytaneia_sessions import HttpFixture


class CoordinationFixture(HttpFixture):
    def make(self):
        return Office(self.root, engine=Offline(), workers=0, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        a = self.app
        self.tokens.update(
            a.seed(
                ["qa", "alt", "lead", "editor", "reader", "outsider"],
                {
                    "works": ["qa", "alt", "editor"],
                    "sales": ["lead", "editor", "reader"],
                },
                [
                    ("quality", "works", ["qa"]),
                    ("approval", "sales", ["lead"]),
                    ("desk", "sales", ["lead", "editor"]),
                ],
            )
        )
        self.sink = self.server.sink = LocalFixtureSink(self.root.parent / "sink")
        self.dest = a.create("lead", "sales", "Customer offer", "target")["doc"]
        for person, rights in [("editor", ["read", "edit"]), ("reader", ["read"])]:
            for right in rights:
                a.rule(
                    "lead", self.dest, "p:" + person, right, True, None, self.nonce()
                )
        self.sources = {}
        self.heads = {}
        self.events = {}
        self.inputs = []
        for slot, value in [("product", "Model A only"), ("schedule", "2032-02-18")]:
            doc = a.create("qa", "works", "confidential-" + slot, self.nonce())["doc"]
            self.sources[slot] = doc
            self.heads[slot] = self.issue_source(slot)
            self.events[slot] = a.set_field(
                "qa", doc, slot, self.heads[slot], value, 0, self.nonce()
            )["event"]
            self.inputs.append(dict(slot=slot, source=doc, topic=slot, team="quality"))
        self.plan = dict(
            doc=self.dest,
            purpose="offer",
            reviewers="approval",
            recipients="desk",
            inputs=self.inputs,
            entities={"works": "factory", "sales": "trader"},
            nonce="plan",
        )
        self.configure()

    def configure(self):
        return self.app.configure_release("local-operator", **self.plan)

    def issue_source(self, slot):
        a = self.app
        doc = self.sources[slot]
        head = self.heads.get(slot)
        v = a.draft(
            "qa", doc, io.BytesIO(b"internal-terms"), head, "manual", self.nonce()
        )["draft"]
        a.review("qa", doc, v, self.nonce())
        return a.publish("qa", doc, v, head, self.nonce())["version"]

    def request(self, slot="product", **overrides):
        return dict(
            dict(
                doc=self.dest,
                slot=slot,
                source=self.sources[slot],
                version=self.heads[slot],
                event=self.events[slot],
                expected=0,
                active=True,
                expires=self.now[0] + 300,
                nonce=self.nonce(),
            ),
            **overrides,
        )

    def allow(self, slot="product", **overrides):
        return self.app.attest("qa", **self.request(slot, **overrides))["decision"]

    def ready(self):
        self.grants = {s: self.allow(s) for s in self.sources}
        return self.app.basis("lead", self.dest)["basis"]

    def draft(self, head=None):
        return self.app.draft(
            "editor",
            self.dest,
            io.BytesIO(b"released offer"),
            head,
            "manual",
            self.nonce(),
        )["draft"]

    def publish_offer(self, basis, head=None):
        d = self.draft(head)
        self.app.review("lead", self.dest, d, self.nonce(), basis=basis)
        return self.app.publish("lead", self.dest, d, head, self.nonce())["version"]

    def proposal(self, version):
        r = self.app.propose(
            "lead",
            self.dest,
            version,
            "fixture:inbox",
            "offer",
            "Please check",
            self.now[0] + 600,
            self.nonce(),
        )
        self.app.approve("lead", r["proposal"], r["digest"], self.nonce())
        return r["proposal"], r["digest"]

    def correct(self, value="Scope changed", slot="product"):
        self.events[slot] = self.app.set_field(
            "qa",
            self.sources[slot],
            slot,
            self.heads[slot],
            value,
            self.events[slot],
            self.nonce(),
        )["event"]


class LinkedReleaseTests(CoordinationFixture):
    def test_two_scoped_fields_without_source_document_access(self):
        a = self.app
        self.assertRaises(Rejected, a.listing, "lead", "works")
        self.assertEqual(a.listing("editor", "works"), [])
        for user in ("lead", "editor"):
            self.assertRaises(Rejected, a.read, user, self.sources["product"])
            self.assertIsNone(a.basis(user, self.dest)["basis"])
        self.allow()
        view = a.basis("lead", self.dest)
        self.assertEqual(
            view["inputs"][0],
            dict(
                slot="product",
                entity="factory",
                state="released",
                value="Model A only",
                expires=1300.0,
            ),
        )
        self.assertIsNone(view["basis"])
        for item in (
            "internal-terms",
            "confidential",
            self.sources["product"],
            self.heads["product"],
            "qa",
        ):
            self.assertNotIn(item, json.dumps(view))
        for user in ("qa", "reader", "outsider"):
            self.assertRaises(Rejected, a.basis, user, self.dest)
        self.allow("schedule")
        self.assertEqual(len(a.basis("editor", self.dest)["basis"]), 64)

    def test_approval_cannot_outlive_one_of_its_dependencies(self):
        a = self.app
        with patch.object(a.engine, "generate") as generate:
            basis = self.ready()
            v = self.publish_offer(basis)
            i, d = self.proposal(v)
            self.correct(None)
            self.assertRaises(Rejected, a.deliver, "lead", i, d, self.sink)
            self.assertEqual(list(self.sink.root.iterdir()), [])
            self.assertEqual(a.handover("editor")["items"][0]["action"], "recheck")
            self.assertEqual(a.handover("reader")["items"], [])
            generate.assert_not_called()

    def test_unchanged_basis_and_delivery_are_repeatable(self):
        a = self.app
        basis = self.ready()
        v = self.publish_offer(basis)
        i, d = self.proposal(v)
        result = a.deliver("lead", i, d, self.sink)
        self.assertEqual(result, a.deliver("lead", i, d, self.sink))
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)
        self.assertEqual(a.handover("lead")["items"], [])
        self.correct()
        self.assertEqual(a.handover("lead")["items"][0]["action"], "correct_delivery")
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_public_routes_and_revoke_without_exposing_source(self):
        q = self.request()
        self.assertEqual(self.call("basis.decide", q, "editor")[0], 404)
        self.assertEqual(self.call("basis.decide", q | {"actor": "qa"}, "qa")[0], 400)
        self.assertEqual(self.call("basis.decide", q, "qa")[0], 200)
        code, result = self.call("handover", {"include_released": True}, "qa")
        self.assertEqual(code, 200)
        item = next(row for row in result["items"] if row["slot"] == "product")
        self.assertEqual(item["entity"], "trader")
        self.assertEqual(item["action"], "released")
        self.assertNotIn("value", item)
        args = self.request(
            active=False,
            expected=item["expected"],
            expires=None,
            event=None,
            version=None,
        )
        self.assertEqual(self.call("basis.decide", args, "qa")[0], 200)
        status, view = self.call("basis.get", {"doc": self.dest}, "lead")
        self.assertEqual((status, view["inputs"][0]["state"]), (200, "waiting"))
        self.assertNotIn("Model A", json.dumps(view))
        self.assertEqual(self.call("basis.get", {"doc": self.dest}, "reader")[0], 404)

    def test_historical_receipt_is_reconcilable_after_expiry_and_new_version(self):
        a = self.app
        v = self.publish_offer(self.ready())
        i, d = self.proposal(v)

        def lose(phase):
            if phase == "effect_before_ack":
                raise OSError("lost response")

        with patch.object(a, "fault", lose), self.assertRaises(Rejected):
            a.deliver("lead", i, d, self.sink)
        self.assertEqual(a.handover("lead")["items"][0]["action"], "check_receipt")
        self.now[0] += 700
        for slot in self.sources:
            self.allow(slot, expected=self.grants[slot])
        fresh = self.publish_offer(a.basis("lead", self.dest)["basis"], v)
        next_i, next_d = self.proposal(fresh)
        with self.assertRaises(Rejected):
            a.deliver("lead", next_i, next_d, self.sink)
        with patch.object(self.sink, "submit", side_effect=AssertionError):
            self.assertRaises(Rejected, a.deliver, "lead", i, d, self.sink)
            receipt = a.reconcile_effect("lead", i, self.sink)
            self.assertEqual(receipt["receipt"], self.sink.lookup(i))
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)
        self.assertEqual(a.handover("lead")["items"][0]["action"], "correct_delivery")
        a.deliver("lead", next_i, next_d, self.sink)
        self.assertEqual(a.handover("lead")["items"], [])

    def test_publishing_new_bytes_does_not_silently_correct_an_old_delivery(self):
        a = self.app
        v = self.publish_offer(self.ready())
        i, d = self.proposal(v)
        a.deliver("lead", i, d, self.sink)
        self.correct()
        self.allow(expected=self.grants["product"])
        self.publish_offer(a.basis("lead", self.dest)["basis"], v)
        self.assertEqual(a.handover("lead")["items"][0]["action"], "correct_delivery")
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_no_read_of_unreleased_event_body(self):
        a = self.app
        fields = []

        def observe(code, table, column, db, trigger):
            if code == sqlite3.SQLITE_READ and table == "events":
                fields.append(column)
            return sqlite3.SQLITE_OK

        a.db.set_authorizer(observe)
        try:
            a.basis("editor", self.dest)
            a.handover("lead")
        finally:
            a.db.set_authorizer(None)
        self.assertNotIn("text", fields)
        self.ready()
        a.db.set_authorizer(observe)
        try:
            a.handover("lead")
            a.handover("qa", include_released=True)
            self.assertNotIn("text", fields)
            a.basis("lead", self.dest)
            self.assertIn("text", fields)
        finally:
            a.db.set_authorizer(None)

    def test_second_actor_cannot_reuse_basis_or_make_a_release(self):
        a = self.app
        d = self.draft()
        for right in ("read", "publish"):
            a.rule(
                "qa", self.sources["product"], "p:alt", right, True, None, self.nonce()
            )
        a.rule("lead", self.dest, "p:editor", "publish", True, None, self.nonce())
        self.assertRaises(Rejected, a.attest, "alt", **self.request())
        basis = self.ready()
        self.assertRaises(
            Rejected, a.review, "editor", self.dest, d, self.nonce(), basis=basis
        )
        for digest in (None, "", 42, "0" * 64):
            self.assertRaises(
                Rejected, a.review, "lead", self.dest, d, self.nonce(), basis=digest
            )
        self.assertIsNone(a.one("SELECT 1 FROM reviews WHERE draft=?", (d,)))
        a.review("lead", self.dest, d, self.nonce(), basis=basis)
        self.correct("Model A only")
        self.allow(expected=self.grants["product"])
        self.assertNotEqual(a.basis("lead", self.dest)["basis"], basis)
        self.assertRaises(Rejected, a.publish, "lead", self.dest, d, None, self.nonce())
        self.assertEqual(a.handover("lead")["items"][0]["action"], "recheck")

    def test_restore_wrong_purpose_and_raw_source_do_not_bypass_mandatory_check(self):
        a = self.app
        v = self.publish_offer(self.ready())
        self.assertRaises(
            Rejected, a.publish, "lead", self.dest, v, v, self.nonce(), restore=True
        )
        for who, doc, vid, purpose in [
            ("lead", self.dest, v, "wrong"),
            ("qa", self.sources["product"], self.heads["product"], "offer"),
        ]:
            self.assertRaises(
                Rejected,
                a.propose,
                who,
                doc,
                vid,
                "fixture:inbox",
                purpose,
                "x",
                1400,
                self.nonce(),
            )
        self.assertIsNone(a.one("SELECT 1 FROM proposals"))

    def test_no_side_effect_when_one_of_two_releases_expires_at_commit(self):
        a = self.app
        self.allow(expires=1100)
        self.allow("schedule", expires=1300)
        v = self.publish_offer(a.basis("lead", self.dest)["basis"])
        i, d = self.proposal(v)

        def expire(phase):
            if phase == "before_commit":
                self.now[0] += 100

        with patch.object(a, "fault", expire), self.assertRaises(Rejected):
            a.deliver("lead", i, d, self.sink)
        self.assertEqual(
            a.one("SELECT state FROM proposals WHERE id=?", (i,))[0], "approved"
        )
        self.assertEqual(list(self.sink.root.iterdir()), [])

    def test_issuer_and_reviewer_revoked_then_rejoined_are_new_authorities(self):
        a = self.app
        basis = self.ready()
        d = self.draft()
        a.review("lead", self.dest, d, self.nonce(), basis=basis)
        a.membership("local-operator", "lead", "approval", False)
        a.membership("local-operator", "lead", "approval", True)
        self.assertRaises(Rejected, a.publish, "lead", self.dest, d, None, self.nonce())
        a.membership("local-operator", "qa", "quality", False)
        a.membership("local-operator", "qa", "quality", True)
        self.assertIsNone(a.basis("lead", self.dest)["basis"])

    def test_publication_of_unrelated_topic_is_quiet_then_new_head_breaks_binding(self):
        a = self.app
        basis = self.ready()
        v = self.publish_offer(basis)
        a.set_field(
            "qa",
            self.sources["product"],
            "another",
            self.heads["product"],
            "unchanged",
            0,
            self.nonce(),
        )
        self.assertEqual(a.handover("lead")["items"], [])
        self.assertEqual(a.basis("lead", self.dest)["basis"], basis)
        self.issue_source("product")
        self.assertIsNone(a.basis("lead", self.dest)["basis"])
        self.assertRaises(Rejected, self.proposal, v)

    def test_invalid_policy_and_grant_cannot_be_half_applied(self):
        a = self.app
        self.assertEqual(self.configure(), {"doc": self.dest, "inputs": 2})
        target = a.create("lead", "sales", "Other", self.nonce())["doc"]
        plan = self.plan | {"doc": target, "nonce": "other"}
        for change in (
            {"entities": {"works": "other", "sales": "trader"}},
            {"inputs": [self.inputs[0], self.inputs[0]]},
            {"inputs": [self.inputs[0] | {"source": self.dest, "team": "approval"}]},
            {"inputs": [self.inputs[0] | {"source": target}]},
            {"reviewers": "quality"},
        ):
            self.assertRaises(
                Rejected, a.configure_release, "local-operator", **(plan | change)
            )
        self.assertRaises(Rejected, a.configure_release, "lead", **plan)
        self.assertIsNone(a._plan(target))
        for overrides in (
            dict(expires=1000),
            dict(event=self.events["schedule"]),
            dict(version=self.heads["schedule"]),
            dict(source=self.sources["schedule"]),
            dict(expected=True),
            dict(active=1),
            dict(active=False),
        ):
            self.assertRaises(Rejected, a.attest, "qa", **self.request(**overrides))
        self.assertIsNone(a.one("SELECT * FROM attestations"))

    def test_an_editor_outside_the_receiving_team_cannot_expand_the_fields(self):
        a = self.app
        self.ready()
        a.rule("lead", self.dest, "p:reader", "edit", True, None, self.nonce())
        self.assertRaises(Rejected, a.basis, "reader", self.dest)
        self.assertEqual(a.handover("reader")["items"], [])

    def test_delivery_rights_do_not_implicitly_grant_cross_entity_receipt(self):
        a = self.app
        for right in ("edit", "download", "publish"):
            a.rule("lead", self.dest, "p:reader", right, True, None, self.nonce())
        v = self.publish_offer(self.ready())
        self.assertRaises(
            Rejected,
            a.propose,
            "reader",
            self.dest,
            v,
            "fixture:inbox",
            "offer",
            "x",
            1200,
            self.nonce(),
        )

    def test_dependency_can_require_a_current_synthetic_source(self):
        a = self.app
        a.fixture_source("availability", "works", 1, "private warehouse body")
        target = a.create("lead", "sales", "Linked", self.nonce())["doc"]
        inputs = [self.inputs[0] | dict(connector="availability")]
        a.configure_release(
            "local-operator",
            **(self.plan | dict(doc=target, inputs=inputs, nonce="new")),
        )

        def action():
            return next(x for x in a.handover("qa")["items"] if x["doc"] == target)

        self.assertEqual(action()["action"], "sync_source")
        self.assertRaises(Rejected, a.attest, "qa", **self.request(doc=target))
        a.sync("qa", "availability", 0)
        first = action()["anchor"]
        self.assertRaises(
            Rejected,
            a.attest,
            "qa",
            **self.request(doc=target, anchor=first | dict(revision=True)),
        )
        receipt = a.attest("qa", **self.request(doc=target, anchor=first))
        view = a.basis("lead", target)
        self.assertNotIn("availability", json.dumps(view))
        self.assertNotIn("warehouse", json.dumps(view))
        self.assertIsNotNone(view["basis"])
        a.fixture_source("availability", "works", 1, "private warehouse body", False)
        self.assertIsNone(a.basis("lead", target)["basis"])
        a.fixture_source("availability", "works", 1, "private warehouse body", True)
        self.assertIsNone(a.basis("lead", target)["basis"])
        self.assertRaises(
            Rejected,
            a.attest,
            "qa",
            **self.request(doc=target, expected=receipt["decision"], anchor=first),
        )
        self.assertNotEqual(first, action()["anchor"])
        a.attest(
            "qa",
            **self.request(
                doc=target, expected=receipt["decision"], anchor=action()["anchor"]
            ),
        )
        a.fixture_source("availability", "works", 2, "different")
        self.assertEqual(action()["action"], "sync_source")
        self.assertIsNone(a.basis("lead", target)["basis"])

    def test_stale_inputs_identified_without_sharing_values_and_new_draft_can_progress(
        self,
    ):
        a = self.app
        self.ready()

        def item(actor):
            return a.handover(actor)["items"][0]

        self.assertEqual(item("editor")["action"], "prepare")
        v = self.publish_offer(a.basis("lead", self.dest)["basis"])
        self.correct("new secret", "schedule")
        self.assertEqual(item("lead")["affected"], ["schedule"])
        self.assertNotIn("new secret", json.dumps(item("lead")))
        self.allow("schedule", expected=self.grants["schedule"])
        self.assertEqual(item("lead")["affected"], ["schedule"])
        draft = self.draft(v)
        a.review(
            "lead",
            self.dest,
            draft,
            self.nonce(),
            basis=a.basis("lead", self.dest)["basis"],
        )
        self.assertEqual(item("lead")["action"], "publish")
        self.assertEqual(item("editor")["action"], "await_publication")
        self.correct()
        self.assertEqual(item("lead")["affected"], ["product"])

    def test_departed_reviewer_cannot_leave_live_proposal_and_rejoin_does_not_restore_it(
        self,
    ):
        a = self.app
        v = self.publish_offer(self.ready())
        i, d = self.proposal(v)
        a.membership("local-operator", "lead", "approval", False)
        a.membership("local-operator", "lead", "approval", True)
        self.assertRaises(Rejected, a.deliver, "lead", i, d, self.sink)
        self.assertEqual(list(self.sink.root.iterdir()), [])
        item = a.handover("lead")["items"][0]
        self.assertEqual((item["action"], item["affected"]), ("recheck", []))

    def test_noop_membership_does_not_revoke_a_release(self):
        a = self.app
        basis = self.ready()
        a.membership("local-operator", "qa", "quality", True)
        a.membership("local-operator", "alt", "quality", False)
        self.assertEqual(a.basis("lead", self.dest)["basis"], basis)

    def test_two_stewards_racing_for_one_revision(self):
        a = self.app
        a.membership("local-operator", "alt", "quality", True)
        for right in ("read", "publish"):
            a.rule(
                "qa", self.sources["product"], "p:alt", right, True, None, self.nonce()
            )
        barrier = threading.Barrier(2)

        def decide(who, req):
            barrier.wait(3)
            try:
                return who, a.attest(who, **req)["decision"]
            except Rejected as exc:
                self.assertEqual(exc.status, 409)
                return who, None

        requests = {who: self.request() for who in ("qa", "alt")}
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [
                p.result(timeout=5)
                for p in [pool.submit(decide, k, v) for k, v in requests.items()]
            ]
        [(winner, event)] = [(who, n) for who, n in outcomes if n]
        self.assertEqual(a.one("SELECT count(*) FROM attestations")[0], 1)
        a.attest(
            winner,
            **self.request(
                active=False, expected=event, event=None, version=None, expires=None
            ),
        )
        self.assertEqual(a.attest(winner, **requests[winner]), {"decision": event})
        self.assertEqual(a.one("SELECT count(*) FROM attestations")[0], 2)
        self.assertEqual(a.basis("editor", self.dest)["inputs"][0]["state"], "waiting")

    def test_expired_at_response_never_yields_the_first_value_byte(self):
        self.ready()

        def expire(offset):
            self.now[0] += 300

        self.server.before_chunk = expire
        with self.assertRaises(http.client.IncompleteRead) as exc:
            self.call("basis.get", {"doc": self.dest}, "editor")
        self.assertEqual(exc.exception.partial, b"")

    def test_a_vanished_slot_cannot_disclose_a_subset_from_a_corrupt_plan(self):
        a = self.app
        self.allow()
        with a.tx():
            a.db.execute(
                "DELETE FROM release_slots WHERE doc=? AND slot='schedule'",
                (self.dest,),
            )
        self.assertRaises(Rejected, a.basis, "lead", self.dest)

    def test_different_nonce_cannot_approve_an_unmanaged_copy_in_this_project(self):
        a = self.app
        doc = a.create("lead", "sales", "Unmanaged", self.nonce())["doc"]
        draft = a.draft("lead", doc, io.BytesIO(b"copy"), None, "manual", self.nonce())[
            "draft"
        ]
        a.review("lead", doc, draft, self.nonce())
        v = a.publish("lead", doc, draft, None, self.nonce())["version"]
        self.assertRaises(
            Rejected,
            a.propose,
            "lead",
            doc,
            v,
            "fixture:inbox",
            "offer",
            "x",
            1200,
            self.nonce(),
        )

    def test_handover_pagination_keeps_the_two_sources_of_each_delivery_together(self):
        a = self.app
        docs = {self.dest}
        for n in range(17):
            other = a.create("lead", "sales", f"Offer {n}", self.nonce())["doc"]
            a.configure_release(
                "local-operator", **(self.plan | dict(doc=other, nonce=self.nonce()))
            )
            docs.add(other)
        page = a.handover("qa")
        last = a.handover("qa", after=page["after"])
        self.assertEqual(
            (len(page["items"]), len(last["items"]), last["after"]), (32, 4, None)
        )
        first_docs = {r["doc"] for r in page["items"]}
        final_docs = {r["doc"] for r in last["items"]}
        self.assertFalse(first_docs & final_docs)
        self.assertEqual(first_docs | final_docs, docs)
        self.assertEqual(a.handover("outsider"), dict(items=[], after=None))

    def test_legacy_uncertain_delivery_does_not_gain_new_historical_rights(self):
        a = self.app
        v = self.publish()
        proposal = a.propose(
            "p0", self.d, v, "fixture:inbox", "unrelated", "note", 1010, self.nonce()
        )
        i, d = proposal["proposal"], proposal["digest"]
        a.approve("p0", i, d, self.nonce())

        def lose(phase):
            if phase == "effect_before_ack":
                raise OSError("lost")

        with patch.object(a, "fault", lose), self.assertRaises(Rejected):
            a.deliver("p0", i, d, self.sink)
        self.now[0] += 20
        self.assertRaises(Rejected, a.reconcile_effect, "p0", i, self.sink)

    def test_reusable_plan_starts_empty_with_same_rules_and_no_inherited_releases(self):
        a = self.app
        template = a.create("lead", "sales", "Sample", self.nonce())["doc"]
        a.configure_release(
            "local-operator",
            **(self.plan | dict(doc=template, reusable=True, nonce=self.nonce())),
        )
        for slot in self.sources:
            self.allow(slot, doc=template)
        basis = a.basis("lead", template)["basis"]
        self.assertIsNotNone(basis)
        req = dict(template=template, title="Second offer", nonce=self.nonce())
        for person in ("editor", "reader", "qa", "outsider"):
            self.assertEqual(self.call("release.open", req, person)[0], 404)
        self.assertEqual(
            self.call("release.open", req | dict(inputs=[]), "lead")[0], 400
        )
        self.assertEqual(
            self.call("release.open", req | dict(template=self.dest), "lead")[0], 404
        )
        status, created = self.call("release.open", req, "lead")
        self.assertEqual(status, 200)
        other = created["doc"]
        self.assertNotEqual(other, template)
        self.assertEqual(self.call("release.open", req, "lead"), (200, created))
        self.assertEqual(
            self.call("release.open", req | {"title": "renamed"}, "lead")[0], 409
        )
        self.assertEqual(
            self.call(
                "release.open", req | dict(template=other, nonce=self.nonce()), "lead"
            )[0],
            404,
        )
        self.assertEqual(a.history("lead", other), [])
        self.assertRaises(Rejected, a.basis, "editor", other)
        view = a.basis("lead", other)
        self.assertIsNone(view["basis"])
        self.assertEqual([x["state"] for x in view["inputs"]], ["waiting", "waiting"])
        for slot in self.sources:
            self.allow(slot, doc=other)
        self.assertNotEqual(a.basis("lead", other)["basis"], basis)
        draft = a.draft(
            "lead", other, io.BytesIO(b"new draft"), None, "manual", self.nonce()
        )["draft"]
        self.assertRaises(
            Rejected, a.review, "lead", other, draft, self.nonce(), basis=basis
        )
        a.review(
            "lead", other, draft, self.nonce(), basis=a.basis("lead", other)["basis"]
        )
        a.publish("lead", other, draft, None, self.nonce())
        self.assertEqual(a.basis("lead", template)["basis"], basis)

    def test_template_error_rolls_back_new_document_and_its_grants(self):
        a = self.app
        template = a.create("lead", "sales", "Sample", self.nonce())["doc"]
        a.configure_release(
            "local-operator",
            **(self.plan | dict(doc=template, reusable=True, nonce=self.nonce())),
        )

        def counts():
            return [
                a.one("SELECT count(*) FROM " + t)[0]
                for t in (
                    "docs",
                    "grants",
                    "changes",
                    "receipts",
                    "release_plans",
                    "release_slots",
                )
            ]

        before = counts()

        def crash(phase):
            if phase == "before_commit":
                raise RuntimeError("interrupt all writes")

        with patch.object(a, "fault", crash), self.assertRaises(RuntimeError):
            a.open_release("lead", template, "Transient", self.nonce())
        self.assertEqual(counts(), before)
        self.assertRaises(
            Rejected,
            a.configure_release,
            "local-operator",
            **(self.plan | {"reusable": 1}),
        )

    def test_two_approved_requests_cannot_dispatch_the_same_managed_version_twice(self):
        a = self.app
        v = self.publish_offer(self.ready())
        first, second = self.proposal(v), self.proposal(v)
        a.deliver("lead", *first, self.sink)
        self.assertRaises(Rejected, a.deliver, "lead", *second, self.sink)
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_branch_overview_shows_no_private_work_and_limits_parallel_visibility(self):
        a = self.app
        args = {"doc": self.dest, "head": None}

        def branches(who):
            code, r = self.call("release.branches", args, who)
            self.assertEqual(code, 200)
            return r["items"]

        for who in ("reader", "outsider", "qa"):
            self.assertEqual(self.call("release.branches", args, who)[0], 404)
        a.workspace_put("editor", "private title", b"private note", 100, self.nonce())
        self.assertEqual(branches("lead"), [])
        basis = self.ready()
        mine = self.draft()
        theirs = a.draft(
            "lead", self.dest, io.BytesIO(b"other"), None, "manual", self.nonce()
        )["draft"]
        self.assertEqual(
            branches("editor"), [{"draft": mine, "mine": True, "state": "unreviewed"}]
        )
        self.assertEqual([x["draft"] for x in branches("lead")], [theirs, mine])
        for value in (
            "editor",
            "private",
            "other",
            "released offer",
            self.sources["schedule"],
        ):
            self.assertNotIn(value, json.dumps(branches("lead")))
        self.assertEqual(a.handover("lead")["items"][0]["action"], "review")
        a.review("lead", self.dest, mine, self.nonce(), basis=basis)
        self.assertEqual(branches("editor")[0]["state"], "reviewed")
        self.correct()
        self.assertEqual(branches("editor")[0]["state"], "recheck")
        self.allow(expected=self.grants["product"])
        new_basis = a.basis("lead", self.dest)["basis"]
        a.review("lead", self.dest, theirs, self.nonce(), basis=new_basis)
        head = a.publish("lead", self.dest, theirs, None, self.nonce())["version"]
        self.assertEqual(self.call("release.branches", args, "lead")[0], 409)
        self.assertEqual(
            self.call("release.branches", dict(args, head=head), "lead")[1]["items"], []
        )
        self.assertRaises(
            Rejected, a.publish, "lead", self.dest, mine, None, self.nonce()
        )

    def test_branch_page_cannot_be_addressed_using_a_hidden_branch(self):
        a = self.app
        drafts = [self.draft() for _ in range(35)]
        other = a.draft(
            "lead", self.dest, io.BytesIO(b"other"), None, "manual", self.nonce()
        )["draft"]
        first = a.release_branches("editor", self.dest, None)
        self.assertEqual(len(first["items"]), 32)
        self.assertEqual(first["before"], drafts[-32])
        last = a.release_branches("editor", self.dest, None, before=first["before"])
        self.assertIsNone(last["before"])
        self.assertEqual(
            [x["draft"] for x in first["items"] + last["items"]], drafts[::-1]
        )
        self.assertRaises(
            Rejected, a.release_branches, "editor", self.dest, None, before=other
        )

    def test_inflight_source_change_retains_the_real_receipt_and_correction(self):
        a = self.app
        version = self.publish_offer(self.ready())
        i, digest = self.proposal(version)
        started, resume = threading.Event(), threading.Event()
        submit = self.sink.submit

        def wait_for_update(proposal, packet):
            receipt = submit(proposal, packet)
            started.set()
            if not resume.wait(3):
                raise TimeoutError("no update")
            return receipt

        with (
            patch.object(self.sink, "submit", wait_for_update),
            ThreadPoolExecutor(1) as workers,
        ):
            busy = workers.submit(a.deliver, "lead", i, digest, self.sink)
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(
                    a.handover("lead")["items"][0]["action"], "check_receipt"
                )
                self.correct()
            finally:
                resume.set()
            self.assertRaises(Rejected, busy.result, 3)
        result = a.one("SELECT terminal,state FROM proposals WHERE id=?", (i,))
        self.assertEqual(tuple(result), (self.sink.lookup(i), "delivered"))
        self.assertEqual(a.handover("lead")["items"][0]["action"], "correct_delivery")
        self.assertRaises(Rejected, a.deliver, "lead", i, digest, self.sink)
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_revocation_is_bound_to_one_delivery_only(self):
        a = self.app
        self.ready()
        other = a.create("lead", "sales", "Neighbor", self.nonce())["doc"]
        a.configure_release(
            "local-operator", **(self.plan | dict(doc=other, nonce=self.nonce()))
        )
        for slot in self.sources:
            self.allow(slot, doc=other)
        original = a.basis("lead", other)["basis"]
        a.attest(
            "qa",
            **self.request(
                active=False,
                expected=self.grants["product"],
                version=None,
                event=None,
                expires=None,
            ),
        )
        self.assertIsNone(a.basis("lead", self.dest)["basis"])
        self.assertEqual(a.basis("lead", other)["basis"], original)

    def test_unreviewed_new_work_on_current_head_has_a_next_action(self):
        a = self.app
        basis = self.ready()
        self.assertEqual(a.handover("lead")["items"][0]["action"], "prepare")
        v = self.publish_offer(basis)
        self.assertEqual(a.handover("lead")["items"], [])
        self.draft(v)
        self.assertEqual(a.handover("lead")["items"][0]["action"], "review")
        self.assertEqual(a.handover("editor")["items"][0]["action"], "await_review")
        self.assertEqual(a.handover("reader")["items"], [])

    def test_role_handover_includes_team_grants_without_bypassing_expiry(self):
        a = self.app
        a.membership("local-operator", "reader", "desk", True)
        a.rule("lead", self.dest, "p:reader", "read", False, None, self.nonce())
        for right in ("read", "edit"):
            a.rule("lead", self.dest, "g:desk", right, True, 1001, self.nonce())
        self.assertEqual(
            a.handover("reader")["items"][0]["affected"], ["product", "schedule"]
        )
        self.now[0] += 1
        self.assertEqual(a.handover("reader")["items"], [])
        self.assertRaises(Rejected, a.basis, "reader", self.dest)

    def test_older_control_copy_cannot_restore_a_withdrawn_permission(self):
        from office_storage import backup, restore, release_restore

        a = self.app
        self.ready()
        old, current, recovered = [
            self.root.parent / name for name in ("prior", "current", "restore")
        ]
        oldpin = backup(a, old)
        a.attest(
            "qa",
            **self.request(
                active=False,
                expected=self.grants["product"],
                version=None,
                event=None,
                expires=None,
            ),
        )
        newpin = backup(a, current)
        restore(old, recovered, oldpin)
        self.assertRaises(ValueError, release_restore, recovered, current, newpin)
        self.assertRaises(ValueError, Office, recovered, engine=Offline(), workers=0)
        fresh = self.root.parent / "restored"
        restore(current, fresh, newpin)
        release_restore(fresh, current, newpin)
        restored = Office(fresh, engine=Offline(), workers=0, clock=lambda: self.now[0])
        try:
            self.assertIsNone(restored.basis("lead", self.dest)["basis"])
            self.assertEqual(
                restored.handover("lead")["items"][0]["affected"], ["product"]
            )
        finally:
            restored.stop()

    def _kill_dispatch(self, phase):
        import subprocess
        import sys
        from pathlib import Path

        v = self.publish_offer(self.ready())
        i, digest = self.proposal(v)
        self.app.stop()
        self.app = None
        cmd = """
import sys,os
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from office_authority import Office, Offline
from office_tools import LocalFixtureSink
def stop(p):
    if p==sys.argv[6]:
        os._exit(73)
app=Office(Path(sys.argv[2]),engine=Offline(),workers=0, clock=lambda:1000)
app.fault=stop
app.deliver('lead',sys.argv[4],sys.argv[5],LocalFixtureSink(Path(sys.argv[3])))
"""
        child = subprocess.run(
            [
                sys.executable,
                "-ISB",
                "-c",
                cmd,
                str(Path(__file__).resolve().parent),
                str(self.root),
                str(self.sink.root),
                i,
                digest,
                phase,
            ],
            timeout=10,
            check=False,
        )
        self.assertEqual(child.returncode, 73)
        with sqlite3.connect(self.root / "ledger.sqlite") as db:
            self.assertEqual(
                db.execute("SELECT state FROM proposals WHERE id=?", (i,)).fetchone()[
                    0
                ],
                "inflight",
            )
        db.close()
        self.server.app = self.app = self.make()
        item = self.app.handover("lead")["items"][0]
        self.assertEqual((item["action"], item["proposal"]), ("check_receipt", i))
        self.assertEqual(
            self.app.one("SELECT state FROM proposals WHERE id=?", (i,))[0], "unknown"
        )
        self.assertRaises(Rejected, self.app.deliver, "lead", i, digest, self.sink)
        return i

    def test_crash_after_dispatch_commit_before_local_write_stays_unresolved(self):
        i = self._kill_dispatch("after_commit")
        self.assertIsNone(self.sink.lookup(i))
        self.assertRaises(Rejected, self.app.reconcile_effect, "lead", i, self.sink)
        self.assertEqual(
            self.app.handover("lead")["items"][0]["action"], "check_receipt"
        )

    def test_crash_after_local_write_recovers_by_exact_receipt_only(self):
        i = self._kill_dispatch("effect_before_ack")
        self.correct()
        self.now[0] += 700
        with patch.object(self.sink, "submit", side_effect=AssertionError):
            with patch.object(self.sink, "lookup", return_value="0" * 64):
                self.assertRaises(
                    Rejected, self.app.reconcile_effect, "lead", i, self.sink
                )
            code, receipt = self.call("reconcile", dict(i=i), "lead")
        self.assertEqual((code, receipt), (200, {"receipt": self.sink.lookup(i)}))
        self.assertEqual(
            self.app.handover("lead")["items"][0]["affected"], ["product", "schedule"]
        )
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)

    def test_private_task_invalidation_hides_submitted_branch_and_publication_prompt(
        self,
    ):
        a = self.app
        basis = self.ready()
        v = self.publish_offer(basis)
        task = a.follow_field(
            "editor", self.dest, "estimate", None, 120, 8, self.nonce()
        )["task"]
        event = a.set_field("lead", self.dest, "estimate", v, "old", 0, self.nonce())[
            "event"
        ]
        item = a.workspace_put(
            "editor", "private", b"old", 60, self.nonce(), task=task
        )["item"]
        draft = a.workspace_draft("editor", item, self.dest, v, self.nonce())["draft"]
        a.review("lead", self.dest, draft, self.nonce(), basis=basis)
        self.assertEqual(a.handover("lead")["items"][0]["action"], "publish")
        a.set_field("lead", self.dest, "estimate", v, "new", event, self.nonce())
        self.assertEqual(a.release_branches("lead", self.dest, v)["items"], [])
        self.assertEqual(a.handover("lead")["items"], [])
        self.assertEqual(a.handover("editor")["items"], [])
        self.assertRaises(
            Rejected, a.publish, "lead", self.dest, draft, v, self.nonce()
        )

    def test_missing_review_evidence_and_confirmation_byte_drift_stop_dispatch(self):
        a = self.app
        v = self.publish_offer(self.ready())
        i, digest = self.proposal(v)
        with a.tx():
            a.db.execute(
                "UPDATE events SET text=? WHERE id=?",
                ("substitute", self.events["product"]),
            )
        self.assertRaises(Rejected, a.basis, "lead", self.dest)
        self.assertRaises(Rejected, a.deliver, "lead", i, digest, self.sink)
        with a.tx():
            a.db.execute(
                "UPDATE events SET text=? WHERE id=?",
                ("Model A only", self.events["product"]),
            )
            a.db.execute("DELETE FROM review_evidence")
        self.assertRaises(Rejected, a.deliver, "lead", i, digest, self.sink)
        self.assertEqual(len(list(self.sink.root.iterdir())), 0)
