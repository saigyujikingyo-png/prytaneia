"""A real conflict can have a handler. A handler cannot pronounce it resolved."""

from central import encode
from office_briefing import ranking_input
from qa_order_signals import units
from test_prytaneia_shared import SharedFixture


class FollowupFixture(SharedFixture):
    def signal(self, who="lead", *, shared=False, doc=None):
        return next(
            x
            for x in self.a.briefing(who)["items"]
            if ("shared" if shared else "comparison") in x
            and (doc is None or x["doc"] == doc)
        )

    def ok(self, op, user="lead", **body):
        code, reply = self.call("followup." + op, body, user)
        self.assertEqual(code, 200, reply)
        return reply

    def preview(self, who="lead", **query):
        ref = self.signal(who, **query)["ref"]
        return self.ok("preview", who, ref=ref)

    def take(self, who="lead", *, check_at=1030, **query):
        view = self.preview(who, **query)
        return self.ok(
            "take",
            who,
            ref=view["ref"],
            pin=view["pin"],
            check_at=check_at,
            nonce=self.nonce(),
        )["case"]

    def edit_wait(self, waiting=None, *, who="lead", **query):
        view = self.preview(who, **query)
        return self.ok(
            "wait" if waiting else "resume",
            who,
            ref=view["ref"],
            pin=view["pin"],
            nonce=self.nonce(),
            **(waiting or {}),
        )

    def single(self, *, quantity="11", ttl=120):
        self.stock = self.shop.supply()
        self.order = self.shop.order(self.stock, quantity, pool=None)
        self.doc = self.order["doc"]
        self.shop.release(self.order, ttl=ttl, share=False)

    def restock(self, n="12", *, orders=None, review=False, **grant):
        self.shop.update(self.stock, units(n, review_required=review))
        for order in orders if orders is not None else [self.order]:
            self.shop.release(order, "supply", share=orders is not None, **grant)


class Responsibilities(FollowupFixture):
    def test_take_wait_resume_due_and_replace(self):
        self.single()
        original = self.signal("warehouse")
        excluded = self.a.briefing("finance")
        before = self.preview()
        self.assertEqual(before["state"], "open")
        self.assertEqual(before["audience"], "current_matching_coordinators")
        self.assertEqual(before["handler_on_take"], "lead")
        case = self.take()
        self.assertEqual(self.preview("warehouse")["handler"], "lead")
        self.assertEqual(self.signal()["priority"], 2)
        self.assertEqual(self.signal("warehouse")["priority"], 4)
        self.assertEqual(self.signal("warehouse")["ref"], original["ref"])
        self.assertEqual(
            self.a.comparison("warehouse", self.doc, "feasible", original["ref"])[
                "shortfall"
            ],
            "1",
        )
        self.assertNotIn("lead", encode(self.signal("warehouse")))
        self.assertNotIn(
            "followup", encode(ranking_input(self.a.briefing("warehouse")))
        )
        self.assertEqual(self.ok("get", case=case)["state"], "handling")
        self.edit_wait(dict(doc=self.doc, slot="supply"))
        self.assertEqual(
            self.preview("warehouse")["waiting_for"], dict(doc=self.doc, slot="supply")
        )
        self.assertEqual(self.signal()["priority"], 4)
        self.assertEqual(self.signal("warehouse")["priority"], 2)
        self.assertTrue(self.signal("warehouse")["followup"]["can_help"])
        self.assertEqual(self.signal("alternate")["priority"], 4)
        self.edit_wait()
        self.assertEqual(self.signal("warehouse")["priority"], 4)
        self.now[0] = 1030
        self.assertEqual(self.preview("alternate")["state"], "due")
        self.assertEqual(self.signal("alternate")["priority"], 2)
        next_case = self.take("alternate", check_at=1060)
        self.assertNotEqual(case, next_case)
        self.assertEqual(self.ok("get", case=case)["state"], "superseded")
        self.assertEqual(self.a.briefing("finance"), excluded)
        self.assertEqual(self.preview()["handler"], "alternate")

    def test_evidence_changes_cannot_silence_or_solve_a_conflict(self):
        self.single()
        case = self.take()
        self.restock("9")
        self.assertEqual(self.preview("alternate")["state"], "open")
        self.assertEqual(self.signal("alternate")["priority"], 2)
        self.assertEqual(self.ok("get", case=case)["state"], "changed")
        self.restock("18", review=True)
        self.assertEqual(self.ok("get", case=case)["state"], "unverified")
        self.assertEqual(self.signal("alternate")["action"], "check_inputs")
        self.restock()
        proven = self.ok("get", case=case)
        self.assertEqual(proven["state"], "verified")
        self.assertEqual(len(proven["proof"]), 64)
        self.shop.release(self.order, "supply", active=False)
        lost = self.ok("get", case=case)
        self.assertEqual(lost["state"], "unverified")
        self.assertNotIn("proof", lost)
        self.assertFalse(self.a.one("SELECT 1 FROM proposals"))
        self.assertFalse(self.a.one("SELECT 1 FROM attempts"))


class Handover(FollowupFixture):
    def test_mark_does_not_modify_the_recorded_progress_or_allow_a_stale_take(self):
        self.single()
        old = self.preview()
        case = self.take()
        brief = self.a.briefing("lead")
        self.a.mark_briefing("lead", brief["revision"], self.nonce(), return_at=1050)
        new = self.signal()
        self.assertEqual(new["change"], "ongoing")
        self.assertNotEqual(old["ref"], new["ref"])
        self.assertEqual(self.preview()["case"], case)
        self.assertEqual(
            self.call("followup.preview", dict(ref=old["ref"]), "lead")[0], 404
        )
        self.assertEqual(self.a.workday("lead")["before_return"], [new["ref"]])
        self.assertFalse(self.a.workday("alternate", return_at=1050)["before_return"])
        self.edit_wait(dict(doc=self.doc, slot="supply"))
        self.assertEqual(self.signal()["change"], "changed")
        self.assertEqual(self.a.workday("lead")["first"], self.signal()["ref"])
        self.assertNotEqual(
            self.a.workday("alternate")["first"], self.signal("alternate")["ref"]
        )

    def test_contact_names_stay_voluntary_and_do_not_drive_the_wait(self):
        self.single()
        case = self.take()
        self.edit_wait(dict(doc=self.doc, slot="supply"))
        self.assertEqual(self.preview()["contacts"], [])
        view = self.a.briefing("alternate")
        body = dict(doc=self.doc, role="source", slot="supply", expires=1020)
        pin = self.a.contact_preview("warehouse", **body)["pin"]
        posted = self.a.offer_contact("warehouse", pin=pin, nonce=self.nonce(), **body)
        self.assertEqual(
            self.preview("alternate")["contacts"],
            [dict(person="warehouse", expires=1020)],
        )
        self.assertEqual(self.preview("warehouse")["contacts"], [])
        self.assertEqual(self.a.briefing("alternate"), view)
        self.a.withdraw_contact("warehouse", posted["offer"], self.nonce())
        self.assertEqual(self.preview()["contacts"], [])
        self.assertEqual(self.ok("get", case=case)["state"], "waiting")

    def test_take_does_not_transfer_names_or_access_across_non_routed_desks(self):
        self.single()
        out = ("export", "finance", "observer", "buyer", "maker", "sales-b", "p0")
        before = {who: self.a.workday(who) for who in out}
        case = self.take()
        self.edit_wait(dict(doc=self.doc, slot="supply"))
        for who in out:
            self.assertEqual(self.a.workday(who), before[who])
            self.assertEqual(
                self.call("followup.preview", dict(ref=self.signal()["ref"]), who)[0],
                404,
            )
            self.assertEqual(self.call("followup.get", dict(case=case), who)[0], 404)
            self.assertEqual(self.ok("mine", who)["items"], [])
            self.assertEqual(self.call("followup.mine", dict(before=case), who)[0], 404)
        self.assertEqual(
            self.call("followup.get", dict(case=case), "alternate")[0], 404
        )
        self.assertEqual(
            self.call("followup.release", dict(case=case, nonce="other"), "alternate")[
                0
            ],
            404,
        )
        self.assertEqual(self.preview("alternate")["handler"], "lead")
        self.assertNotIn("case", self.preview("alternate"))
        self.assertNotIn(case, encode(self.a.workday("lead")))

    def test_owner_routing_reentry_does_not_revive_an_old_commitment(self):
        self.single()
        case = self.take()
        self.a.membership("local-operator", "lead", "routing", False)
        self.assertEqual(self.preview("warehouse")["state"], "open")
        self.assertEqual(self.call("followup.get", dict(case=case), "lead")[0], 404)
        self.a.membership("local-operator", "lead", "routing", True)
        self.assertEqual(self.preview()["state"], "open")
        self.assertEqual(self.call("followup.get", dict(case=case), "lead")[0], 404)
        self.assertNotEqual(case, self.take("warehouse"))

    def test_other_route_changes_do_not_reopen_or_publicize_an_issue(self):
        self.single()
        self.take()
        before = self.a.briefing("alternate")
        self.a.membership("local-operator", "observer", "routing", False)
        self.assertEqual(self.a.briefing("alternate"), before)
        self.a.membership("local-operator", "observer", "routing", True)
        self.assertEqual(self.a.briefing("alternate"), before)

    def test_document_regrant_does_not_reveal_old_handler_or_restore_ownership(self):
        self.single()
        case = self.take()
        self.shop.allow(self.order, "lead", "discover", active=False)
        self.assertEqual(self.call("followup.get", dict(case=case), "lead")[0], 404)
        self.assertEqual(self.signal()["priority"], 2)
        self.assertNotIn("followup", self.signal("warehouse"))
        self.shop.allow(self.order, "lead", "discover")
        self.assertNotIn("followup", self.signal())
        self.assertEqual(self.call("followup.get", dict(case=case), "lead")[0], 404)
        self.assertEqual(
            self.ok("release", case=case, nonce="return"), {"released": case}
        )

    def test_incomplete_input_cannot_be_taken_or_marked_off(self):
        self.single()
        case = self.take()
        self.restock(review=True)
        current = self.signal()
        self.assertEqual(current["action"], "check_inputs")
        self.assertEqual(
            self.call("followup.preview", dict(ref=current["ref"]), "lead")[0], 404
        )
        for op in ("close", "resolve", "assign", "ignore"):
            self.assertEqual(
                self.call("followup." + op, dict(case=case, nonce="n"), "lead")[0], 404
            )
        self.assertEqual(self.ok("get", case=case)["state"], "unverified")

    def test_explicit_release_never_clears_an_issue(self):
        self.single()
        old = self.preview("alternate")
        case = self.take()
        self.ok("release", case=case, nonce="drop")
        self.assertEqual(self.ok("get", case=case)["state"], "released")
        self.assertEqual(self.preview()["state"], "open")
        self.assertEqual(self.signal("alternate")["priority"], 2)
        args = dict(ref=old["ref"], pin=old["pin"], nonce="aba", check_at=1050)
        self.assertEqual(self.call("followup.take", args, "alternate")[0], 409)
        new = self.take()
        self.assertEqual(
            self.ok("release", case=case, nonce="drop"), {"released": case}
        )
        self.assertEqual(self.preview()["case"], new)

    def test_owner_can_recover_last_receipts_after_disconnect(self):
        self.single()
        historic = []
        for i in range(34):
            case = self.take()
            historic.append(case)
            if i < 33:
                self.ok("release", case=case, nonce=self.nonce())
        first = self.ok("mine")
        self.assertEqual(len(first["items"]), 32)
        second = self.ok("mine", before=first["before"])
        self.assertIsNone(second["before"])
        self.assertEqual(
            [x["case"] for x in first["items"] + second["items"]], historic[::-1]
        )
        self.assertNotIn(self.doc, encode(first))


class ExactMembers(FollowupFixture):
    def test_shared_stock_cannot_be_resolved_from_two_green_single_orders(self):
        self.pair()
        case = self.take(shared=True)
        self.assertEqual(self.signal("alternate", shared=True)["priority"], 4)
        self.assertEqual(self.ok("get", case=case)["condition"], "conflict")
        for order in (self.left, self.right):
            self.assertEqual(
                self.a.basis("lead", order["doc"])["checks"][0]["state"], "aligned"
            )
        self.restock("11", orders=[self.left, self.right])
        self.assertEqual(self.ok("get", case=case)["state"], "changed")
        self.assertEqual(self.signal("alternate", shared=True)["priority"], 2)
        self.restock("12", orders=[self.left, self.right])
        result = self.ok("get", case=case)
        self.assertEqual(result["state"], "verified")
        self.assertEqual(len(result["proof"]), 64)
        self.assertNotIn(self.stock["source"], encode(result))

    def test_missing_sharing_consent_is_not_evidence_even_when_single_orders_align(
        self,
    ):
        self.pair()
        case = self.take(shared=True)
        self.restock("14", orders=[self.left, self.right])
        self.assertEqual(self.ok("get", case=case)["state"], "verified")
        self.shop.release(self.left, "need", share=False)
        status = self.ok("get", case=case)
        self.assertEqual(status["state"], "unverified")
        self.assertNotIn("proof", status)

    def test_new_order_requires_its_own_decision_and_cannot_inherit_old_promise(self):
        self.pair()
        case = self.take(shared=True)
        extra = self.shop.order(self.stock, "2")
        self.shop.release(extra)
        self.assertEqual(self.preview(shared=True)["state"], "open")
        self.assertEqual(self.ok("get", case=case)["state"], "scope_changed")
        self.restock("14", orders=[self.left, self.right, extra])
        self.assertEqual(self.ok("get", case=case)["state"], "scope_changed")

    def test_different_visible_subsets_never_share_a_handler_or_record(self):
        self.pair()
        extra = self.shop.order(self.stock, "6", full_staff=False)
        self.shop.release(extra)
        original = self.a.briefing("warehouse")
        a = self.take(shared=True)
        self.assertEqual(self.a.briefing("warehouse"), original)
        self.assertEqual(self.signal("warehouse", shared=True)["orders"], 2)
        self.assertEqual(self.signal("lead", shared=True)["orders"], 3)
        self.assertEqual(self.preview("warehouse", shared=True)["state"], "open")
        b = self.take("warehouse", shared=True)
        self.assertNotEqual(a, b)
        self.assertEqual(self.preview("alternate", shared=True)["handler"], "lead")
        self.assertEqual(self.preview("warehouse", shared=True)["handler"], "warehouse")
        self.assertEqual(self.call("followup.get", dict(case=a), "warehouse")[0], 404)
        self.shop.allow(extra, "warehouse", "read edit discover")
        self.assertEqual(self.preview("warehouse", shared=True)["state"], "open")
        self.assertEqual(self.call("followup.get", dict(case=a), "lead")[0], 404)

    def test_group_claim_does_not_swallow_individual_deadlines(self):
        s = self.shop
        supply = s.source("buyer", "purchase.expected_on", "2032-04-10")
        orders = [
            s.order(supply, "2032-04-" + day, kind="materials")
            for day in ("05", "07", "11")
        ]
        for order in orders:
            s.release(order)
        case = self.take(shared=True)
        self.assertEqual(self.signal("alternate", shared=True)["priority"], 4)
        self.assertEqual(self.signal("alternate")["priority"], 2)
        agenda = self.a.workday("alternate")["agenda"]
        self.assertEqual(agenda[0]["priority"], 2)
        self.assertEqual(len(agenda[0]["refs"]), 3)
        s.update(supply, "2032-04-06")
        for order in orders:
            s.release(order, "supply")
        self.assertEqual(self.ok("get", case=case)["state"], "changed")
        s.update(supply, "2032-04-05")
        for order in orders:
            s.release(order, "supply")
        self.assertEqual(self.ok("get", case=case)["state"], "verified")
