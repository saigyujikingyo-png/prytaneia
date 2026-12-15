"""Trace only what a current participant can independently verify."""

import http.client
import io
from unittest.mock import patch

from central import Rejected, encode
from test_prytaneia_contacts import ContactFixture
from test_prytaneia_reviews import ReviewFixture
from test_prytaneia_derivation import DerivedFixture
from test_prytaneia_records import RecordFixture


def names(items):
    return [item["person"] for item in items]


def slots(graph):
    return {i["slot"]: i for i in graph["edges"]}


class PersonalFlow(ContactFixture):
    def test_own_desk_and_only_independently_visible_sources(self):
        visible = self.call("flow.get", dict(doc=self.doc), "sales-a")
        self.assertEqual(visible[0], 200)
        view = visible[1]
        self.assertEqual(len(view["nodes"]), 1)
        self.assertEqual(
            view["nodes"][0]["mine"],
            ["prepare", "publish"],
        )
        self.assertEqual(set(slots(view)), {"need", "supply"})
        for row in view["edges"]:
            self.assertEqual(row["state"], "current")
            self.assertEqual(row["contacts"], [])
            self.assertNotIn("source", row)
        for hidden in [
            "stock.request",
            "stock.available",
            "Restricted",
            "maker",
            "warehouse",
            self.left["supply"]["source"],
            self.left["need"]["source"],
            "review_required",
        ]:
            self.assertNotIn(hidden, encode(view))
        other = self.a.flow("warehouse", self.doc)
        self.assertEqual(len(other["nodes"]), 2)
        self.assertEqual(
            slots(other)["supply"]["source"], self.left["supply"]["source"]
        )
        self.assertNotIn("source", slots(other)["need"])
        self.assertNotIn("review_required", encode(other))
        self.assertNotIn(self.right["doc"], encode(other))
        for actor in ["maker", "observer", "finance", "sales-b"]:
            self.assertEqual(
                self.call("flow.get", dict(doc=self.doc), actor),
                self.call("flow.get", dict(doc="unknown"), actor),
            )
            self.assertEqual(self.call("flow.get", dict(doc=self.doc), actor)[0], 404)
        self.assertEqual(
            self.call("flow.get", dict(doc=self.doc, actor="lead"), "sales-b")[0], 400
        )

    def test_contact_follows_exact_direction_and_one_slot(self):
        s = self.offer()
        self.offer("sales-a", "recipient", "need")
        self.offer("lead", "reviewer", None)
        self.offer("warehouse", "source", "supply")
        public = self.a.flow("sales-a", self.doc)
        self.assertEqual(names(slots(public)["need"]["contacts"]), ["maker"])
        self.assertEqual(names(slots(public)["supply"]["contacts"]), ["warehouse"])
        self.assertEqual(names(public["nodes"][0]["reviewers"]), ["lead"])
        self.assertNotIn(s, encode(public))
        self.assertNotIn(self.left["need"]["source"], encode(public))
        self.assertEqual(
            slots(self.a.flow("lead", self.right["doc"]))["supply"]["contacts"], []
        )
        self.assertNotIn(
            "lead", names(self.a.flow("lead", self.doc)["nodes"][0]["reviewers"])
        )
        self.assertEqual(
            self.a.impact("warehouse", self.stock["source"])["routes"][0]["contacts"],
            [],
        )
        result = self.call(
            "impact.preview", dict(doc=self.left["need"]["source"]), "maker"
        )[1]
        self.assertEqual(names(result["routes"][0]["contacts"]), ["sales-a"])
        self.assertNotIn("synthetic order", encode(result))
        self.assertNotIn("lead", encode(result))
        self.assertNotIn("pin", result)
        self.assertNotIn("review_required", encode(result))
        self.assertEqual(
            self.call(
                "impact.preview", dict(doc=self.left["need"]["source"]), "sales-a"
            )[0],
            404,
        )
        before = self.a.briefing("sales-a")
        self.a.withdraw_contact("maker", s, self.nonce())
        self.assertEqual(
            slots(self.a.flow("sales-a", self.doc))["need"]["contacts"], []
        )
        self.assertEqual(before, self.a.briefing("sales-a"))

    def test_contact_does_not_establish_a_release(self):
        self.shop.release(self.left, "need", active=False)
        self.offer()
        view = self.a.flow("sales-a", self.doc)
        self.assertFalse(view["nodes"][0]["inputs_ready"])
        self.assertEqual(slots(view)["need"]["state"], "waiting")
        self.assertEqual(names(slots(view)["need"]["contacts"]), ["maker"])
        self.assertEqual(view["nodes"][0]["actions"][0]["action"], "await_inputs")
        self.assertIsNone(self.a.basis("sales-a", self.doc)["basis"])
        self.assertEqual(
            self.a.impact("maker", self.left["need"]["source"])["summary"][
                "waiting_only"
            ],
            1,
        )

    def test_authority_lost_or_contact_expired_after_selection(self):
        for case in ("expires", "withdraw", "lost_source", "lost_target"):
            if case == "expires":
                self.offer(seconds=1)
            if case == "withdraw":
                claim = self.offer()
            if case == "lost_source":
                self.offer()

            def invalidate(_):
                self.server.before_chunk = None
                if case == "expires":
                    self.now[0] += 1
                elif case == "withdraw":
                    self.a.withdraw_contact("maker", claim, self.nonce())
                elif case == "lost_source":
                    self.a.membership("local-operator", "maker", "issuers", False)
                else:
                    self.shop.allow(self.left, "lead", "discover", active=False)

            self.server.before_chunk = invalidate
            with (
                self.subTest(case=case),
                self.assertRaises(http.client.IncompleteRead) as err,
            ):
                self.call("flow.get", dict(doc=self.doc), "lead")
            self.assertEqual(err.exception.partial, b"")
            if case != "lost_target":
                self.assertFalse(
                    slots(self.a.flow("lead", self.doc))["need"]["contacts"]
                )

    def test_reverse_fence_applies_to_a_contact_change_during_http(self):
        token = self.offer("sales-a", "recipient", "need")

        def revoke(_):
            self.server.before_chunk = None
            self.a.withdraw_contact("sales-a", token, self.nonce())

        self.server.before_chunk = revoke
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.call("impact.preview", {"doc": self.left["need"]["source"]}, "maker")
        self.assertEqual(err.exception.partial, b"")


class PublishedBranch(ReviewFixture):
    def test_offering_review_is_different_from_accepting_it(self):
        args = dict(doc=self.doc, role="reviewer", expires=1200)
        pin = self.a.contact_preview("lead", **args)["pin"]
        self.a.offer_contact("lead", **args, pin=pin, nonce="duty")

        def view(who):
            return self.a.flow(who, self.doc)["nodes"][0]

        self.assertEqual(names(view(self.actor)["reviewers"]), ["lead"])
        self.assertFalse(view(self.actor)["requests"])
        invitation = self.invite()
        self.take(invitation)
        self.assertEqual(
            view(self.actor)["requests"],
            [
                dict(
                    assignment=invitation,
                    direction="out",
                    stage="accepted",
                    counterpart="lead",
                )
            ],
        )
        self.assertEqual(view("lead")["requests"][0]["direction"], "in")
        self.assertFalse(view("alternate")["requests"])
        for who in (self.actor, "lead", "alternate"):
            rendered = encode(view(who))
            for token in (self.draft, self.item, "private notes", "submitted"):
                self.assertNotIn(token, rendered)
        self.assertFalse(
            self.a.one("SELECT 1 FROM reviews WHERE draft=?", (self.draft,))
        )


class TwoHop(DerivedFixture):
    def both(self):
        # Reuse the existing, authorized editor in both organizations and
        # bring the final desk into the fixture only before any release.
        a = self.app
        with a.tx():
            a.db.execute("INSERT INTO members VALUES(?,?)", ("editor", "logistics"))
        for g in ("approval", "quality", "dispatch"):
            a.membership("local-operator", "editor", g, True)
        for owner, doc in [("qa", x) for x in self.sources.values()] + [
            ("lead", self.dest),
            ("shipper", self.next_doc),
        ]:
            for action in ("discover", "read", "publish"):
                a.rule(owner, doc, "p:editor", action, True, None, self.nonce())

    def test_single_authority_never_suffices_to_unmask_a_second_hop(self):
        a = self.app
        self.child()
        end = a.flow("shipper", self.next_doc)
        self.assertTrue(end["nodes"][0]["inputs_ready"])
        self.assertEqual(len(end["nodes"]), 1)
        self.assertEqual(len(end["edges"]), 1)
        for hidden in (
            "commitment",
            self.dest,
            *self.sources.values(),
            "lead",
            "Model A",
            "works",
            "approval",
        ):
            self.assertNotIn(hidden, encode(end))
        impact = a.impact("qa", self.sources["product"])
        self.assertEqual([u["doc"] for u in impact["routes"]], [self.dest])
        self.assertNotIn(self.next_doc, encode(impact))
        self.assertRaises(Rejected, a.impact, "shipper", self.dest)

    def test_trace_one_active_forwarding_and_actual_change(self):
        a = self.app
        self.both()
        self.child()
        src = self.sources["product"]
        graph = a.flow("editor", self.next_doc)
        self.assertEqual(
            {r["doc"] for r in graph["nodes"]},
            {src, self.sources["schedule"], self.dest, self.next_doc},
        )
        self.assertEqual(len(graph["edges"]), 3)
        self.assertEqual({e["state"] for e in graph["edges"]}, {"current"})
        self.assertNotIn("Model A", encode(graph))
        self.assertRaises(
            Rejected,
            a.draft,
            "editor",
            src,
            io.BytesIO(b"test"),
            self.heads["product"],
            "manual",
            self.nonce(),
        )
        d = a.draft(
            "qa",
            src,
            io.BytesIO(b"replacement"),
            self.heads["product"],
            "manual",
            self.nonce(),
        )["draft"]
        a.review("editor", src, d, self.nonce())
        preview = a.impact("editor", src, draft=d)
        self.assertEqual(
            [x["effect"] for x in preview["routes"]], ["version_bound", "upstream"]
        )
        self.assertEqual(preview["routes"][1]["via_slots"], ["product"])
        self.assertEqual(preview["summary"]["recheck_jobs"], 2)
        a.publish(
            "editor", src, d, self.heads["product"], self.nonce(), impact=preview["pin"]
        )
        updated = a.flow("editor", self.next_doc)
        self.assertEqual(
            {
                r["doc"]
                for r in updated["nodes"]
                if r["kind"] == "work" and r["actions"][0]["action"] == "recheck"
            },
            {self.dest, self.next_doc},
        )
        self.assertEqual(slots(updated)["window"]["state"], "waiting")
        self.assertEqual(a.impact("editor", src)["summary"]["current_jobs"], 0)

    def test_permission_alone_is_not_downstream_consumption(self):
        self.both()
        self.parent()
        self.assertEqual(
            self.app.impact("editor", self.sources["product"])["summary"][
                "current_jobs"
            ],
            1,
        )
        self.forward()
        self.assertEqual(
            self.app.impact("editor", self.sources["product"])["summary"][
                "current_jobs"
            ],
            2,
        )
        self.correct(slot="schedule")
        result = self.app.impact("editor", self.sources["product"])
        self.assertEqual(result["summary"]["current_jobs"], 1)
        self.assertEqual([r["doc"] for r in result["routes"]], [self.dest])

    def test_approved_review_and_unknown_delivery_have_distinct_actions(self):
        a = self.app
        proposal, digest = self.child()
        self.assertEqual(a.flow("shipper", self.next_doc)["nodes"][0]["actions"], [])
        with a.tx():
            a.db.execute("UPDATE proposals SET state='unknown' WHERE id=?", (proposal,))
        self.correct()
        row = a.flow("shipper", self.next_doc)["nodes"][0]["actions"][0]
        self.assertEqual(row["action"], "check_receipt")
        self.assertEqual(row["proposal"], proposal)
        self.assertNotIn(digest, encode(row))


class Preview(RecordFixture):
    def plan_change(self, raw=None, **fields):
        self.values.update(fields)
        v = self.next_draft(raw)
        return v, self.app.impact("qa", self.order, draft=v)

    def apply(self, draft, impact, nonce=None):
        return self.app.publish(
            "qa", self.order, draft, self.head, nonce or self.nonce(), impact=impact
        )

    def test_projection_before_publication_matches_durable_receipt(self):
        decision = self.release()
        a = self.app
        before = a.briefing("lead")
        for change, expected in [
            (dict(note="printed again"), "unchanged"),
            (dict(port="Q2"), "changed"),
        ]:
            old = self.current()
            v, preview = self.plan_change(**change)
            rev = a.checkpoint()
            self.assertEqual(
                self.call("impact.preview", dict(doc=self.order, draft=v), "qa"),
                (200, preview),
            )
            self.assertEqual(rev, a.checkpoint())
            self.assertEqual(preview["routes"][0]["effect"], expected)
            self.assertNotIn("Q2", encode(preview))
            self.assertNotIn("printed again", encode(preview))
            self.head = self.apply(v, preview["pin"])["version"]
            row = a.one(
                "SELECT outcome FROM record_checks WHERE decision=? AND version=?",
                (decision, self.head),
            )
            self.assertEqual(row[0], expected)
            if expected == "unchanged":
                self.assertEqual(old, self.current())
                self.assertEqual(before, a.briefing("lead"))
            else:
                self.assertIsNone(self.current())
                self.assertNotEqual(before, a.briefing("lead"))

    def test_adding_a_visible_use_fences_publication_but_a_different_job_does_not(self):
        self.release()
        draft, prediction = self.plan_change(note="internal")
        extra = self.second_use()
        self.assertRaises(Rejected, self.apply, draft, prediction["pin"])
        self.assertEqual(
            self.app.one("SELECT head FROM docs WHERE id=?", (self.order,))[0],
            self.head,
        )
        second = self.app.impact("qa", self.order, draft=draft)
        self.assertEqual(second["summary"]["waiting_only"], 1)
        self.assertEqual(
            [r["doc"] for r in second["routes"] if r["state"] == "waiting"], [extra]
        )
        self.app.create("qa", "works", "unrelated", self.nonce())
        self.apply(draft, second["pin"])

    def test_a_hidden_consumer_never_enters_a_publishers_preview_or_escapes_invalidation(
        self,
    ):
        a = self.app
        # alt can publish the source but is not on the release team.
        for right in ("discover", "read", "publish"):
            a.rule("qa", self.order, "p:alt", right, True, None, self.nonce())
        self.release()
        draft = self.next_draft(self.body(fields=dict(self.values, packing="pallet")))
        before = a.impact("alt", self.order, draft=draft)
        self.assertEqual(before["routes"], [])
        self.assertEqual(set(before["summary"].values()), {0})
        other = self.second_use()
        hidden_decision = self.release(other, "pack", "packing")
        self.assertEqual(a.impact("alt", self.order, draft=draft), before)
        self.assertNotIn(other, encode(before))
        self.assertIsNotNone(self.current(other))
        version = a.publish(
            "alt", self.order, draft, self.head, self.nonce(), impact=before["pin"]
        )["version"]
        self.assertIsNone(self.current(other))
        self.assertIsNotNone(self.current())
        self.assertEqual(
            a.one(
                "SELECT outcome FROM record_checks WHERE decision=? AND version=?",
                (hidden_decision, version),
            )[0],
            "changed",
        )

    def test_two_different_slots_count_as_one_job_and_the_changed_one_wins(self):
        a = self.app
        other = a.create("lead", "sales", "shipping date and carton", self.nonce())[
            "doc"
        ]
        a.configure_release(
            "local-operator",
            **dict(
                self.plan,
                doc=other,
                nonce=self.nonce(),
                inputs=self.plan["inputs"]
                + [
                    dict(
                        slot="pack",
                        source=self.order,
                        topic="packing",
                        team="quality",
                        record=dict(
                            id="SO-7",
                            watch=["packing"],
                            ignore=["schedule", "note", "port"],
                        ),
                    )
                ],
            ),
        )
        self.release(doc=other)
        self.release(other, "pack", "packing")
        candidate, preview = self.plan_change(packing="bag")
        live = [r for r in preview["routes"] if r["doc"] == other]
        self.assertEqual(
            [(r["slot"], r["effect"]) for r in live],
            [("eta", "unchanged"), ("pack", "changed")],
        )
        self.assertEqual(
            preview["summary"],
            dict(
                visible_jobs=2,
                current_jobs=1,
                waiting_only=1,
                recheck_jobs=1,
                retained_jobs=0,
            ),
        )
        self.assertIsNotNone(self.current(other))
        self.apply(candidate, preview["pin"])
        self.assertIsNone(self.current(other))
        statuses = {x["slot"]: x["state"] for x in a.flow("lead", other)["edges"]}
        self.assertEqual(statuses, dict(eta="current", pack="waiting"))

    def test_malformed_record_requires_recheck_and_no_false_retention(self):
        self.release()
        v, preview = self.plan_change(raw=b"plain text")
        self.assertEqual(preview["routes"][0]["effect"], "unverified")
        self.assertEqual(preview["summary"]["recheck_jobs"], 1)
        self.apply(v, preview["pin"])
        self.assertIsNone(self.current())

    def test_no_opt_in_means_same_value_new_version_still_rechecks(self):
        self.release(opt=False)
        v, view = self.plan_change(note="only print")
        self.assertEqual(view["routes"][0]["effect"], "version_bound")
        self.apply(v, view["pin"])
        self.assertIsNone(self.current())

    def test_pin_requires_same_person_draft_and_slot_decisions_and_remains_optional(
        self,
    ):
        a = self.app
        for action in ("discover", "read", "publish"):
            a.rule("qa", self.order, "p:alt", action, True, None, self.nonce())
        a.membership("local-operator", "alt", "quality", True)
        self.release()
        v, preview = self.plan_change(note="v2")
        v2 = self.next_draft()
        args = dict(
            doc=self.order,
            v=v,
            expected=self.head,
            nonce="attempt",
            impact=preview["pin"],
        )
        self.assertEqual(self.call("publish", args, "alt")[0], 409)
        self.assertEqual(self.call("publish", dict(args, v=v2), "qa")[0], 409)
        for invalid in (0, False, "invalid", [], {}):
            self.assertEqual(
                self.call("publish", dict(args, impact=invalid), "qa")[0], 400
            )
        self.release()
        self.assertEqual(self.call("publish", args, "qa")[0], 409)
        self.assertEqual(self.app._plan(self.dest)["doc"], self.dest)
        status, body = self.call(
            "publish",
            dict(args, impact=a.impact("qa", self.order, draft=v)["pin"]),
            "qa",
        )
        self.assertEqual(status, 200)
        self.assertIn("version", body)
        self.assertEqual(
            self.call(
                "publish", dict(args, impact=a.impact("qa", self.order)["head"]), "qa"
            )[0],
            400,
        )

    def test_review_and_parent_are_still_required_and_receipt_does_not_double_publish(
        self,
    ):
        self.release()
        a = self.app
        v = a.draft(
            "qa", self.order, io.BytesIO(self.body()), self.head, "manual", self.nonce()
        )["draft"]
        pin = a.impact("qa", self.order, draft=v)["pin"]
        self.assertRaises(Rejected, self.apply, v, pin)
        a.review("qa", self.order, v, self.nonce())
        args = dict(doc=self.order, v=v, expected=self.head, nonce="same", impact=pin)
        first = self.call("publish", args, "qa")
        self.assertEqual(first[0], 200)
        count = a.checkpoint()
        self.assertEqual(self.call("publish", args, "qa"), first)
        self.assertEqual(
            self.call(
                "publish", {k: v for k, v in args.items() if k != "impact"}, "qa"
            )[0],
            409,
        )
        self.assertEqual(a.checkpoint(), count)
        self.assertRaises(Rejected, a.impact, "qa", self.order, draft=v)

    def test_expiry_at_commit_and_rollback(self):
        self.release(ttl=1)
        v, preview = self.plan_change()
        old = self.app.checkpoint()

        def expire(where):
            if where == "before_commit":
                self.now[0] += 1

        with patch.object(self.app, "fault", expire):
            self.assertRaises(Rejected, self.apply, v, preview["pin"])
        self.assertEqual(self.app.checkpoint(), old)
        self.assertEqual(
            self.app.one("SELECT head FROM docs WHERE id=?", (self.order,))[0],
            self.head,
        )
        self.assertEqual(self.app.one("SELECT count(*) FROM record_checks")[0], 1)

    def test_transmission_rejects_repinned_uses_between_check_and_first_byte(self):
        self.release()
        v, _ = self.plan_change()

        def revoke(_):
            self.server.before_chunk = None
            self.release()

        self.server.before_chunk = revoke
        with self.assertRaises(http.client.IncompleteRead) as err:
            self.call("impact.preview", dict(doc=self.order, draft=v), "qa")
        self.assertEqual(err.exception.partial, b"")


class WorkdayTrace(ContactFixture):
    def open_item(self, actor, predicate, **args):
        day = self.a.workday(actor, **args)
        row = next(
            x for x in day["briefing"]["items"] + day["reminders"] if predicate(x)
        )
        return dict(revision=day["revision"], ref=row["ref"], **args)

    def test_joint_cue_resolves_only_to_its_current_jobs(self):
        args = self.open_item("lead", lambda x: "shared" in x)
        self.offer("maker", "source", "need")
        result = self.call("workday.trace", args, "lead")
        self.assertEqual(result[0], 200)
        value = result[1]
        self.assertEqual(value["kind"], "shared")
        self.assertEqual(
            {j["doc"] for j in value["jobs"]}, {self.doc, self.right["doc"]}
        )
        self.assertEqual(set(value["jobs"][0]), {"doc", "comparison"})
        self.assertNotIn("maker", encode(value))
        self.assertEqual(self.call("workday.trace", args, "alternate")[0], 409)
        self.assertEqual(
            self.call("workday.trace", dict(args, ref="0" * 64), "lead")[0], 404
        )
        self.shop.release(self.right, "supply", active=False)
        self.assertEqual(self.call("workday.trace", args, "lead")[0], 409)

    def test_first_click_rechecks_contacts_even_when_the_plan_itself_stays_current(
        self,
    ):
        ref = self.open_item("sales-a", lambda x: x["doc"] == self.doc)
        self.assertEqual(self.call("workday.trace", ref, "sales-a")[1]["kind"], "work")
        token = self.offer()
        result = self.call("workday.trace", ref, "sales-a")[1]
        self.assertEqual(names(slots(result["flow"])["need"]["contacts"]), ["maker"])
        self.a.withdraw_contact("maker", token, self.nonce())
        after = self.call("workday.trace", ref, "sales-a")[1]
        self.assertFalse(slots(after["flow"])["need"]["contacts"])
        self.a.mark_briefing(
            "sales-a", self.a.briefing("sales-a")["revision"], self.nonce()
        )
        self.assertEqual(self.call("workday.trace", ref, "sales-a")[0], 409)

    def test_steward_opening_only_the_selected_usage_and_expiry_routes(self):
        self.shop.release(self.left, "supply", ttl=12)
        self.offer("sales-a", "recipient", "supply")
        horizon = self.now[0] + 15
        selected = self.open_item(
            "warehouse", lambda x: x["action"] == "review_release", return_at=horizon
        )
        status, route = self.call("workday.trace", selected, "warehouse")
        self.assertEqual(status, 200)
        self.assertEqual(route["kind"], "source")
        self.assertEqual(route["route"]["slot"], "supply")
        self.assertNotIn(self.right["doc"], encode(route))
        self.assertEqual(names(route["route"]["contacts"]), ["sales-a"])
        direct = self.open_item(
            "lead", lambda x: x["action"] == "check_expiry", return_at=horizon
        )
        self.assertEqual(self.call("workday.trace", direct, "lead")[1]["kind"], "work")
        self.now[0] += 12
        self.assertEqual(self.call("workday.trace", selected, "warehouse")[0], 409)
        self.assertEqual(self.call("workday.trace", direct, "lead")[0], 409)

    def test_personal_intake_routes_do_not_carry_titles_or_item_keys(self):
        from office_intake import apply_import, preview

        root = self.root.parent / "intake"
        root.mkdir(mode=0o700)
        name = "confidential.pdf"
        (root / name).write_bytes(b"personal")
        p = preview(self.a, "sales-b", root, [name])
        receipt = apply_import(self.a, "sales-b", root, p["plan"], p["pin"], "private")
        ref = self.open_item("sales-b", lambda x: x["action"] == "check_intake")
        result = self.call("workday.trace", ref, "sales-b")[1]
        self.assertEqual(result["operation"], "space.list")
        self.assertNotIn(name, encode(result))
        self.assertNotIn(receipt["items"][0], encode(result))
        self.assertEqual(self.call("workday.trace", ref, "sales-a")[0], 409)

    def test_unrelated_personal_change_does_not_interrupt_any_of_the_five_reads(self):
        self.offer()
        args = self.open_item("sales-a", lambda x: x["doc"] == self.doc)

        def elsewhere(_):
            self.server.before_chunk = None
            self.a.create("p0", "one", "unrelated work", self.nonce())

        for user, op, query in (
            ("sales-a", "flow.get", dict(doc=self.doc)),
            ("sales-a", "workday.trace", args),
            ("maker", "org.mine", {}),
            ("maker", "impact.preview", dict(doc=self.left["need"]["source"])),
            (
                "maker",
                "contact.preview",
                dict(doc=self.doc, slot="need", role="source", expires=1050),
            ),
        ):
            expected = self.call(op, query, user)
            self.assertEqual(expected[0], 200)
            self.server.before_chunk = elsewhere
            with self.subTest(op=op):
                self.assertEqual(self.call(op, query, user), expected)

    def test_trace_aborts_if_the_contact_is_lost_after_render(self):
        ref = self.open_item("sales-a", lambda x: x["doc"] == self.doc)
        token = self.offer()

        def withdraw(_):
            self.server.before_chunk = None
            self.a.withdraw_contact("maker", token, self.nonce())

        self.server.before_chunk = withdraw
        with self.assertRaises(http.client.IncompleteRead) as error:
            self.call("workday.trace", ref, "sales-a")
        self.assertEqual(error.exception.partial, b"")
