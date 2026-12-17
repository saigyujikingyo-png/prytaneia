"""Fault and delivery boundaries for a coordinator who has taken a problem."""

from concurrent.futures import ThreadPoolExecutor
import http.client
import io
from pathlib import Path
import sqlite3
import threading
import time
from unittest.mock import patch

from central import Rejected, encode
from office_authority import Office, Offline
from office_storage import backup, restore, release_restore
from office_tools import LocalFixtureSink
from qa_order_signals import units
from test_prytaneia_followup import FollowupFixture


class Delivery(FollowupFixture):
    def publish_and_approve(self, text="replacement"):
        a = self.a
        view = a.basis("lead", self.doc)
        draft = a.draft(
            "sales-a",
            self.doc,
            io.BytesIO(text.encode()),
            view["head"],
            "manual",
            self.nonce(),
        )["draft"]
        a.review("lead", self.doc, draft, self.nonce(), basis=view["basis"])
        head = a.publish("lead", self.doc, draft, view["head"], self.nonce())["version"]
        p = a.propose(
            "lead",
            self.doc,
            head,
            "fixture:inbox",
            "fulfillment",
            text,
            1070,
            self.nonce(),
        )
        a.approve("lead", p["proposal"], p["digest"], self.nonce())
        return dict(i=p["proposal"], digest=p["digest"])

    def setUp(self):
        super().setUp()
        self.single()
        self.sink = LocalFixtureSink(Path(self.tmp.name) / "receipts")

    def test_no_internal_publication_can_stand_in_for_corrected_delivery(self):
        original = self.publish_and_approve("first")
        receipt = self.a.deliver("lead", **original, sink=self.sink)
        case = self.take("alternate")
        self.edit_wait(dict(doc=self.doc, slot="supply"), who="alternate")
        self.restock("13")
        seen = self.ok("get", "alternate", case=case)
        self.assertEqual(seen["condition"], "aligned")
        self.assertEqual(seen["state"], "correct_delivery")
        self.assertNotIn("proof", seen)
        self.assertNotIn(original["i"], encode(seen))
        self.assertNotIn(receipt["receipt"], encode(seen))
        pending = self.publish_and_approve()
        self.assertEqual(self.ok("get", "alternate", case=case), seen)
        self.assertEqual(
            self.a.workday("alternate")["agenda"][0]["action"], "correct_delivery"
        )
        self.a.deliver("lead", **pending, sink=self.sink)
        done = self.ok("get", "alternate", case=case)
        self.assertEqual(done["state"], "verified")
        self.assertEqual(done["jobs"][0]["delivery"], "delivered")
        self.assertEqual(len(done["proof"]), 64)
        self.assertEqual(self.sink.lookup(original["i"]), receipt["receipt"])
        self.assertEqual(len(list(self.sink.root.iterdir())), 2)
        self.shop.release(self.order, "supply", active=False)
        self.assertNotIn("proof", self.ok("get", "alternate", case=case))

    def test_unknown_effect_precedes_coordination_and_must_be_reconciled(self):
        case = self.take("alternate")
        self.restock()
        ready = self.publish_and_approve()

        def drop(where):
            if where == "effect_before_ack":
                raise RuntimeError("simulated acknowledgement loss")

        with patch.object(self.a, "fault", drop), self.assertRaises(Rejected) as err:
            self.a.deliver("lead", **ready, sink=self.sink)
        self.assertEqual(err.exception.status, 503)
        unresolved = self.ok("get", "alternate", case=case)
        self.assertEqual(unresolved["state"], "check_receipt")
        self.assertNotIn("proof", unresolved)
        self.assertEqual(self.a.workday("alternate")["agenda"][0]["priority"], 0)
        with self.assertRaises(Rejected):
            self.a.deliver("lead", **ready, sink=self.sink)
        self.assertEqual(len(list(self.sink.root.iterdir())), 1)
        self.a.reconcile_effect("lead", ready["i"], self.sink)
        verified = self.ok("get", "alternate", case=case)
        self.assertEqual(verified["state"], "verified")
        self.assertEqual(
            self.a.one("SELECT count(*) FROM changes WHERE kind='dispatch'")[0], 1
        )

    def test_missing_terminal_cannot_prove_delivery(self):
        case = self.take()
        self.restock()
        msg = self.publish_and_approve()
        self.a.deliver("lead", **msg, sink=self.sink)
        self.assertEqual(self.ok("get", case=case)["state"], "verified")
        with self.a.tx():
            self.a.db.execute(
                "UPDATE proposals SET terminal=NULL WHERE id=?", (msg["i"],)
            )
        self.assertEqual(self.ok("get", case=case)["state"], "check_receipt")
        self.assertEqual(self.a.workday("lead")["agenda"][0]["action"], "check_receipt")

    def test_wait_does_not_bypass_a_stale_draft_or_clear_a_sent_copy(self):
        msg = self.publish_and_approve()
        self.a.deliver("lead", **msg, sink=self.sink)
        self.restock("8")
        case = self.take()
        self.edit_wait(dict(doc=self.doc, slot="supply"))
        day = self.a.workday("lead")
        self.assertEqual(day["agenda"][0]["action"], "correct_delivery")
        self.assertEqual(day["agenda"][0]["priority"], 1)
        self.assertEqual(
            self.ok("get", case=case)["jobs"][0]["delivery"], "correct_delivery"
        )
        self.assertEqual(self.a.one("SELECT count(*) FROM reviews")[0], 3)
        self.assertEqual(self.a.one("SELECT count(*) FROM proposals")[0], 1)


class Limits(FollowupFixture):
    def setUp(self):
        super().setUp()
        self.single()

    def body(self, actor="lead", **changes):
        p = self.preview(actor)
        return {
            **dict(ref=p["ref"], pin=p["pin"], nonce=self.nonce(), check_at=1030),
            **changes,
        }

    def test_session_loss_or_deadline_during_take_undoes_every_write(self):
        def expire(where):
            if where == "before_commit":
                self.now[0] = 1030

        body = self.body()
        stamp = self.a.checkpoint()
        with patch.object(self.a, "fault", expire):
            self.assertEqual(self.call("followup.take", body, "lead")[0], 409)
        self.assertEqual(self.a.checkpoint(), stamp)
        self.assertFalse(self.a.one("SELECT 1 FROM followups"))
        self.assertFalse(self.a.one("SELECT 1 FROM receipts WHERE op='followup.take'"))
        self.assertEqual(self.preview("alternate")["state"], "open")

    def test_session_death_after_intent_refuses_commit(self):
        def expire(where):
            if where == "before_commit":
                self.now[0] += 30000

        body = self.body()
        stamp = self.a.checkpoint()
        with patch.object(self.a, "fault", expire):
            self.assertEqual(self.call("followup.take", body, "lead")[0], 401)
        self.assertEqual(self.a.checkpoint(), stamp)
        self.assertFalse(self.a.one("SELECT 1 FROM followups"))

    def test_nonces_return_only_the_original_case_without_rearming(self):
        body = self.body()

        def drop(where):
            if where == "after_commit":
                raise RuntimeError("abandoned response")

        with patch.object(self.a, "fault", drop), self.assertRaises(RuntimeError):
            self.a.take_followup("lead", **body)
        current = self.a.checkpoint()
        case = self.ok("take", **body)["case"]
        self.assertEqual(self.a.checkpoint(), current)
        self.ok("release", case=case, nonce="release")
        self.assertEqual(self.ok("take", **body), {"case": case})
        self.assertEqual(self.preview()["state"], "open")
        self.assertEqual(
            self.call("followup.take", dict(body, check_at=1031), "lead")[0], 409
        )
        self.assertEqual(self.a.one("SELECT count(*) FROM followups")[0], 1)

    def test_invalid_horizon_or_unknown_actor_never_quiets_a_desk(self):
        seed = self.body()
        for bad in (
            -1,
            1000,
            1120,
            1200,
            2**65,
            True,
            "12",
            None,
            float("nan"),
            float("inf"),
        ):
            code, _ = self.call("followup.take", dict(seed, check_at=bad), "lead")
            self.assertIn(code, (400, 409))
        self.assertEqual(
            self.call("followup.take", dict(seed, actor="other"), "lead")[0], 400
        )
        self.assertEqual(self.call("followup.take", seed, "alternate")[0], 404)
        self.assertEqual(
            self.call("followup.take", dict(seed, pin="0" * 64), "lead")[0], 409
        )
        self.assertEqual(self.call("followup.preview", dict(ref="xxx"), "lead")[0], 400)
        self.assertEqual(
            self.call("followup.take", dict(seed, ref="0" * 64), "lead")[0], 404
        )
        self.assertEqual(self.preview()["state"], "open")

    def test_commitment_cannot_outlive_preexisting_access(self):
        self.shop.allow(self.order, "lead", "discover", expires=1010)
        body = self.body()
        self.assertEqual(self.call("followup.take", body, "lead")[0], 409)
        self.assertIn("case", self.ok("take", **dict(body, check_at=1008)))
        self.now[0] = 1008
        view = self.preview("alternate")
        self.assertEqual(view["state"], "due")
        self.assertNotIn("handler", view)
        self.now[0] = 1010
        self.assertEqual(self.preview("alternate")["state"], "open")

    def test_two_people_race_one_evidence_set(self):
        requests = [
            (person, self.body(person))
            for person in ("lead", "alternate", "warehouse", "sales-a")
        ]
        barrier = threading.Barrier(len(requests))

        def commit(pair):
            who, payload = pair
            barrier.wait(4)
            return who, self.call("followup.take", payload, who)

        with ThreadPoolExecutor(max_workers=len(requests)) as pool:
            results = list(pool.map(commit, requests))
        self.assertEqual(sorted(data[0] for _, data in results), [200, 409, 409, 409])
        winner = next(who for who, data in results if data[0] == 200)
        self.assertEqual(self.preview("alternate")["handler"], winner)
        self.assertEqual(
            self.a.one("SELECT count(*) FROM changes WHERE kind='followup.take'")[0], 1
        )

    def test_lock_cannot_be_overridden_and_cursor_does_not_grant_access(self):
        case = self.take()
        rival = self.preview("alternate")
        wrong = dict(ref=rival["ref"], pin=rival["pin"], nonce=self.nonce())
        self.assertEqual(
            self.call("followup.take", dict(wrong, check_at=1040), "alternate")[0], 409
        )
        self.assertEqual(self.call("followup.resume", wrong, "alternate")[0], 404)
        self.assertEqual(
            self.call(
                "followup.wait", dict(wrong, doc=self.doc, slot="need"), "alternate"
            )[0],
            404,
        )
        mine = self.preview()
        old = dict(ref=mine["ref"], pin=mine["pin"], nonce=self.nonce())
        self.assertEqual(self.call("followup.resume", old, "lead")[0], 409)
        for slot, doc in (("no", self.doc), ("need", self.stock["source"])):
            self.assertEqual(
                self.call("followup.wait", dict(old, doc=doc, slot=slot), "lead")[0],
                409,
            )
        self.edit_wait(dict(doc=self.doc, slot="supply"))
        self.assertEqual(self.call("followup.resume", old, "lead")[0], 409)
        self.assertEqual(self.ok("get", case=case)["waiting_for"]["slot"], "supply")
        self.now[0] = 1031
        self.assertEqual(self.call("followup.resume", old, "lead")[0], 409)

    def test_old_ref_and_pin_do_not_cross_a_reissue_of_identical_values(self):
        old = self.body()
        self.shop.release(self.order, "supply", active=False)
        self.shop.release(self.order, "supply", share=False)
        self.assertEqual(self.call("followup.take", old, "lead")[0], 404)
        self.assertNotEqual(self.signal()["ref"], old["ref"])

    def test_handler_loss_just_before_http_output_stops_all_body_bytes(self):
        case = self.take()
        other = self.signal("alternate")

        def revoke(offset):
            self.a.release_followup("lead", case, self.nonce())

        self.server.before_chunk = revoke
        with self.assertRaises(http.client.IncompleteRead) as caught:
            self.call("followup.preview", dict(ref=other["ref"]), "alternate")
        self.assertEqual(caught.exception.partial, b"")

    def test_due_time_while_preparing_http_response_hides_expired_handler(self):
        self.take()
        payload = dict(ref=self.signal("alternate")["ref"])
        self.server.before_chunk = lambda offset: self.now.__setitem__(0, 1030)
        with self.assertRaises(http.client.IncompleteRead) as caught:
            self.call("followup.preview", payload, "alternate")
        self.assertEqual(caught.exception.partial, b"")

    def test_withdrawal_while_returning_an_aligned_proof_stops_response(self):
        case = self.take()
        self.restock()
        self.server.before_chunk = lambda offset: self.shop.release(
            self.order, "supply", active=False
        )
        with self.assertRaises(http.client.IncompleteRead) as caught:
            self.call("followup.get", dict(case=case), "lead")
        self.assertEqual(caught.exception.partial, b"")

    def test_unrelated_write_during_a_read_is_quiet(self):
        self.take()
        payload = dict(ref=self.signal("alternate")["ref"])
        first = self.ok("preview", "alternate", **payload)
        self.server.before_chunk = lambda offset: self.a.create(
            "p0", "one", "unrelated", self.nonce()
        )
        self.assertEqual(self.ok("preview", "alternate", **payload), first)

    def test_due_wakes_a_real_long_poll_without_a_new_write(self):
        start = time.monotonic()
        self.a.now = lambda: self.now[0] + time.monotonic() - start
        self.take(check_at=self.a.now() + 0.6)
        before = self.a.briefing("alternate")
        stamp = self.a.checkpoint()
        self.assertEqual(
            next(r for r in before["items"] if "comparison" in r)["priority"], 4
        )
        code, after = self.call(
            "briefing", dict(since=before["revision"], wait_ms=2000), "alternate"
        )
        self.assertEqual(code, 200)
        self.assertNotEqual(after["revision"], before["revision"])
        item = next(r for r in after["items"] if "comparison" in r)
        self.assertEqual((item["followup"]["state"], item["priority"]), ("due", 2))
        self.assertEqual(self.a.checkpoint(), stamp)


class Continuity(FollowupFixture):
    def test_old_backup_stays_fenced_and_current_backup_recovers_wait_and_receipt(self):
        self.single()
        root = Path(self.tmp.name)
        case = self.take()
        old = backup(self.a, root / "old")
        self.edit_wait(dict(doc=self.doc, slot="supply"))
        latest = backup(self.a, root / "latest")
        restore(root / "old", root / "old-copy", old)
        restore(root / "latest", root / "new-copy", latest)
        with self.assertRaises(ValueError):
            release_restore(root / "old-copy", root / "latest", latest)
        with self.assertRaises(ValueError):
            Office(root / "old-copy", Offline(), workers=0)
        release_restore(root / "new-copy", root / "latest", latest)
        fresh = Office(root / "new-copy", Offline(), workers=0, clock=lambda: 1001)
        self.addCleanup(fresh.stop)
        self.assertEqual(fresh.read_followup("lead", case)["state"], "waiting")
        self.assertEqual(fresh.briefing("alternate"), self.a.briefing("alternate"))

    def test_missing_one_volunteer_constraint_refuses_startup(self):
        self.single()
        self.take()
        self.a.stop()
        self.app = None
        with sqlite3.connect(self.root / "ledger.sqlite") as db:
            db.execute("DROP INDEX one_followup")
        with self.assertRaisesRegex(ValueError, "follow-up constraint"):
            Office(self.root, Offline(), workers=0)


class PersonalReturn(FollowupFixture):
    def mine(self, case):
        page = self.ok("mine")
        self.assertNotIn(self.doc, encode(page))
        entry = next(x for x in page["items"] if x["case"] == case)
        self.assertEqual(set(entry), {"case", "check_at", "state"})
        return entry["state"]

    def test_can_read_outcomes_without_opening_each_document(self):
        self.single()
        case = self.take()
        self.assertEqual(self.mine(case), "handling")
        self.edit_wait(dict(doc=self.doc, slot="supply"))
        self.assertEqual(self.mine(case), "waiting")
        self.now[0] = 1030
        self.assertEqual(self.mine(case), "due")
        self.restock("10")
        self.assertEqual(self.mine(case), "changed")
        self.restock("12")
        self.assertEqual(self.mine(case), "verified")
        self.shop.release(self.order, "supply", active=False)
        self.assertEqual(self.mine(case), "unverified")
        self.shop.allow(self.order, "lead", "discover", active=False)
        self.assertEqual(self.mine(case), "unavailable")
        self.shop.allow(self.order, "lead", "discover")
        self.assertEqual(self.mine(case), "unavailable")
        self.ok("release", case=case, nonce=self.nonce())

    def test_two_old_and_current_groups_on_personal_page_need_one_group_read(self):
        self.pair()
        self.doc = self.left["doc"]
        first = self.take(shared=True)
        self.restock("11", orders=[self.left, self.right])
        next_case = self.take(shared=True)
        with patch.object(self.a, "handover", wraps=self.a.handover) as read:
            rows = self.ok("mine")["items"]
        self.assertEqual(read.call_count, 1)
        self.assertEqual(
            [(row["case"], row["state"]) for row in rows],
            [(next_case, "handling"), (first, "changed")],
        )
        self.restock("12", orders=[self.left, self.right])
        self.assertEqual(
            [r["state"] for r in self.ok("mine")["items"]], ["verified"] * 2
        )
        self.shop.release(self.right, "supply", active=False)
        self.assertEqual(
            [r["state"] for r in self.ok("mine")["items"]], ["unverified"] * 2
        )

    def test_mine_is_fenced_at_deadline_or_withdrawal(self):
        self.single()
        case = self.take()
        self.server.before_chunk = lambda *_: self.now.__setitem__(0, 1030)
        with self.assertRaises(http.client.IncompleteRead) as got:
            self.ok("mine")
        self.assertEqual(got.exception.partial, b"")
        self.server.before_chunk = None
        self.assertEqual(self.mine(case), "due")
        self.restock()
        self.server.before_chunk = lambda *_: self.shop.release(
            self.order, "supply", active=False
        )
        with self.assertRaises(http.client.IncompleteRead) as got:
            self.ok("mine")
        self.assertEqual(got.exception.partial, b"")

    def test_handled_group_never_sits_in_front_of_an_independent_urgent_child(self):
        supply = self.shop.source("buyer", "purchase.expected_on", "2032-04-10")
        for day in ("05", "07"):
            self.shop.release(
                self.shop.order(supply, "2032-04-" + day, kind="materials")
            )
        self.take(shared=True)
        day = self.a.workday("alternate")
        children = [x["ref"] for x in day["briefing"]["items"] if "comparison" in x]
        self.assertEqual(len(children), 2)
        self.assertIn(day["first"], children)
        self.assertEqual(day["agenda"][0]["refs"][0], day["first"])
        self.assertEqual(len(day["agenda"][0]["refs"]), 3)


class ChangedVersions(FollowupFixture):
    def test_unchanged_republication_preserves_wait_and_original_check_at(self):
        order, _, publish, head = self.record_pair()
        case = self.take(shared=True)
        self.edit_wait(dict(doc=order["doc"], slot="supply"), shared=True)
        previous = self.a.workday("lead", return_at=1050)
        before = self.preview("alternate", shared=True)
        supply = order["supply"]["source"]
        verified = self.ok("get", case=case)
        self.assertEqual(verified["state"], "waiting")
        self.assertNotIn(supply, encode(verified))
        for i in range(3):
            head = publish(head, "dock-a", f"note-{i}")
            self.assertEqual(self.a.workday("lead", return_at=1050), previous)
            self.assertEqual(self.preview("alternate", shared=True), before)
            self.assertEqual(self.ok("get", case=case), verified)
        self.now[0] = 1030
        self.assertEqual(self.ok("get", case=case)["state"], "due")
        self.assertNotIn("handler", self.preview("alternate", shared=True))

    def test_changed_location_then_restored_text_requires_new_clearance(self):
        order, other, publish, head = self.record_pair()
        case = self.take(shared=True)
        previous = self.preview(shared=True)
        for location in ("dock-b", "dock-a"):
            head = publish(head, location, "moved")
            self.assertEqual(self.ok("get", case=case)["state"], "unverified")
            self.assertFalse(self.alerts())
            self.assertEqual(
                self.call("followup.preview", {"ref": previous["ref"]}, "lead")[0], 404
            )
        supply = order["supply"]
        supply.update(version=head, event=0)
        self.shop.update(supply, units("10", review_required=False))
        for item in (order, other):
            self.shop.release(item, "supply")
        self.assertEqual(self.ok("get", case=case)["state"], "changed")
        self.assertEqual(self.preview(shared=True)["state"], "open")

    def test_lost_right_to_one_order_hides_the_full_private_group(self):
        self.pair()
        case = self.take(shared=True)
        self.shop.allow(self.right, "lead", "read", active=False)
        self.assertEqual(
            self.ok("mine")["items"],
            [dict(case=case, state="unavailable", check_at=1030)],
        )
        self.assertEqual(self.call("followup.get", dict(case=case), "lead")[0], 404)
        self.assertEqual(self.preview("alternate", shared=True)["state"], "open")
        self.assertEqual(
            self.ok("release", case=case, nonce=self.nonce()), dict(released=case)
        )
