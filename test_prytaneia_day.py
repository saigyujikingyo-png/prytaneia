"""The night reader prepares an order of work. Live checks always win."""

import http.client
import json
import time
from unittest.mock import patch

import office_day
from qa_shared_work import observe_cache
from central import Rejected, encode
from office_intake import apply_import, preview
from test_prytaneia_reviews import ReviewFixture
from test_prytaneia_shared import SharedFixture


class Preparation(ReviewFixture):
    def mark(self, who="lead", seconds=180):
        rev = self.a.briefing(who)["revision"]
        payload = dict(revision=rev, nonce=self.nonce())
        if seconds is not None:
            payload["return_at"] = self.now[0] + seconds
        status, answer = self.call("briefing.mark", payload, who)
        self.assertEqual(200, status)
        self.assertEqual(rev, answer["marked"])
        return payload

    def wait_for(self, predicate):
        with self.a.cv:
            self.assertTrue(
                observe_cache(self.a, lambda: predicate(self.a._prepared), 3)
            )

    def test_prepare_offline_and_read_current_accepted_branch(self):
        invitation = self.invite()
        self.a.enable_preparation()
        self.a.enable_preparation()
        self.assertEqual(1, len(self.a.workers))
        args = self.mark()
        last = self.a.checkpoint()
        self.wait_for(lambda d: "lead" in d)
        self.assertEqual(["lead"], list(self.a._prepared))
        digest, ordered = self.a._prepared["lead"]
        self.assertEqual(self.a.checkpoint(), last)
        for private in (
            self.item,
            self.doc,
            self.draft,
            invitation,
            self.basis,
            self.actor,
            "submitted",
        ):
            self.assertNotIn(private, ordered)
        self.assertEqual(
            set(json.loads(ordered)[0]), {"action", "priority", "refs", "before_return"}
        )
        with patch.object(
            office_day, "_order", side_effect=AssertionError("unexpected rerank")
        ):
            day = self.a.workday("lead")
        self.assertEqual(day["revision"], digest)
        self.assertEqual(day["agenda"], json.loads(ordered))
        self.assertEqual(day["return_at"], args["return_at"])
        (entry,) = day["agenda"]
        self.assertEqual(
            (entry["action"], entry["priority"], len(entry["refs"])),
            ("consider_review", 2, 2),
        )
        self.assertEqual(entry["refs"][0], day["first"])
        self.assertEqual(day["before_return"], [day["first"]])
        self.assertEqual(
            set(entry["refs"]), {i["ref"] for i in day["briefing"]["items"]}
        )
        self.assertEqual(self.call("workday.get", {}, "lead"), (200, day))
        self.assertNotIn(self.draft, encode(self.call("space.reviews", {}, "lead")[1]))
        self.take(invitation)
        self.wait_for(lambda d: d.get("lead", [digest])[0] != digest)
        after = self.a.workday("lead")
        self.assertEqual(after["agenda"][0]["action"], "review_assigned")
        self.assertEqual(after["revision"], self.a._prepared["lead"][0])
        self.assertIsNone(self.a.workday(self.actor)["first"])
        self.assertNotIn(invitation, encode(self.a.workday("alternate")))

    def test_epoch_changed_before_warm_view_can_be_served(self):
        old = self.invite()
        self.a.enable_preparation()
        self.mark()
        self.wait_for(lambda d: "lead" in d)
        # Hold the lock to exclude any worker refresh while changing policy.
        with self.a.cv:
            warm = self.a._prepared["lead"]
            self.shop.allow(self.order, "lead", "publish", active=False)
            fresh = self.a.workday("lead")
            self.assertNotEqual(fresh["revision"], warm[0])
            self.assertNotIn(old, encode(fresh))
            self.assertEqual(self.a._prepared["lead"], warm)
        self.wait_for(lambda d: d.get("lead") != warm)
        self.shop.allow(self.order, "lead", "publish")
        self.assertNotIn(old, encode(self.a.workday("lead")))

    def test_expiry_with_no_new_commit_wakes_reader(self):
        # A short real timer exercises the condition timeout, not a synthetic write.
        now = time.monotonic()
        self.a.now = lambda: self.now[0] + time.monotonic() - now
        self.invite(expires=self.a.now() + 0.8)
        self.mark(seconds=10)
        self.a.enable_preparation()
        self.wait_for(lambda d: "lead" in d)
        old = self.a._prepared["lead"]
        self.assertIn("consider_review", old[1])
        size = self.a.db.total_changes
        self.wait_for(lambda d: d.get("lead") != old)
        self.assertEqual(size, self.a.db.total_changes)
        self.assertNotIn("consider_review", self.a._prepared["lead"][1])
        self.assertFalse(self.a.workday("lead")["before_return"])

    def test_worker_error_evicts_prepared_order_and_does_not_stop_other_users(self):
        self.mark()
        self.a.enable_preparation()
        self.wait_for(lambda d: "lead" in d)
        original = self.a._day

        def broken(who, *args, **kwargs):
            if who == "lead" and kwargs.get("ahead"):
                raise OSError("fixture")
            return original(who, *args, **kwargs)

        with patch.object(self.a, "_day", broken):
            self.mark("alternate")
            self.wait_for(lambda d: set(d) == {"alternate"})
            self.assertEqual(self.call("workday.get", {}, "lead")[0], 200)
        self.mark("lead")
        self.wait_for(lambda d: set(d) == {"alternate", "lead"})

    def test_preparation_alone_does_not_rebroadcast_to_idle_waiters(self):
        self.mark()
        with patch.object(
            self.a.cv, "notify_all", wraps=self.a.cv.notify_all
        ) as broadcast:
            self.a.enable_preparation()
            self.wait_for(lambda d: "lead" in d)
            self.assertEqual(broadcast.call_count, 0)

    def test_restart_restores_opt_in_and_ordinary_mark_cancels(self):
        self.invite()
        self.mark()
        self.mark("alternate")
        self.a.enable_preparation()
        self.wait_for(lambda d: len(d) == 2)
        old = self.a._preparer
        original = self.a.workday("lead")
        self.a.stop()
        self.app = self.a = self.server.app = self.make()
        self.shop.a = self.a
        self.assertFalse(old.is_alive())
        self.assertFalse(self.a._prepared)
        self.a.enable_preparation()
        self.wait_for(lambda d: len(d) == 2)
        self.assertEqual(original, self.a.workday("lead"))
        self.mark(seconds=None)
        self.wait_for(lambda d: set(d) == {"alternate"})
        self.assertIsNone(self.a.workday("lead")["return_at"])

    def test_previews_do_not_change_marks_and_nonce_binds_exact_horizon(self):
        self.invite()
        size = self.a.db.total_changes
        for bad in (False, 0, "2000", self.now[0], [], {}):
            self.assertEqual(
                self.call("workday.get", {"return_at": bad}, "lead")[0], 400
            )
            self.assertEqual(
                self.call(
                    "briefing.mark",
                    dict(
                        return_at=bad,
                        revision=self.a.briefing("lead")["revision"],
                        nonce="early",
                    ),
                    "lead",
                )[0],
                400,
            )
        self.assertEqual(self.a.db.total_changes, size)
        before = self.a.workday("lead", return_at=self.now[0] + 119)
        exact = self.a.workday("lead", return_at=self.now[0] + 120)
        self.assertFalse(before["before_return"])
        self.assertTrue(exact["before_return"])
        self.assertIsNone(self.a._mark("lead"))
        payload = self.mark(seconds=60)
        count = self.a.checkpoint()
        self.now[0] += 61
        self.assertEqual(self.call("briefing.mark", payload, "lead")[0], 200)
        self.assertEqual(
            self.call(
                "briefing.mark", dict(payload, return_at=self.now[0] + 10), "lead"
            )[0],
            409,
        )
        self.assertEqual(self.a.checkpoint(), count)
        self.assertFalse(self.a.workday("lead")["before_return"])
        self.assertRaises(Rejected, self.a.workday, "lead", return_at=self.now[0])

    def test_no_bytes_released_if_preview_expires_or_authority_changes(self):
        self.invite()
        for mutate in ("deadline", "discover"):

            def change(_):
                self.server.before_chunk = None
                if mutate == "discover":
                    self.shop.allow(self.order, "lead", "discover", active=False)
                else:
                    self.now[0] += 1

            self.server.before_chunk = change
            with self.assertRaises(http.client.IncompleteRead) as err:
                self.call("workday.get", dict(return_at=self.now[0] + 1), "lead")
            self.assertEqual(err.exception.partial, b"")

    def test_unrelated_branches_are_not_merged(self):
        draft = self.submit()[1]
        self.invite(draft=draft)
        self.invite()
        day = self.a.workday("lead")
        self.assertEqual(len(day["agenda"]), 2)
        self.assertEqual(sorted(len(i["refs"]) for i in day["agenda"]), [1, 2])
        self.assertEqual(len({x for i in day["agenda"] for x in i["refs"]}), 3)
        self.assertTrue(all(r["action"] == "consider_review" for r in day["agenda"]))


class PersonalAgenda(SharedFixture):
    def test_only_affected_date_orders_coalesce_and_no_details_in_agenda(self):
        s = self.shop
        supply = s.source("buyer", "purchase.expected_on", "2032-04-10")
        orders = []
        for day in ("05", "07", "11"):
            order = s.order(supply, "2032-04-" + day, kind="materials")
            s.release(order)
            orders.append(order)
        plan = self.a.workday("lead")
        bits = plan["briefing"]["items"]
        groups = [t for t in plan["agenda"] if t["action"] == "coordinate"]
        self.assertEqual([len(t["refs"]) for t in groups], [3])
        self.assertEqual(len(plan["agenda"]), 4)
        ref = plan["first"]
        self.assertEqual([x["ref"] for x in bits if x.get("shared")], [ref])
        self.assertNotIn("2032-", encode(plan))
        self.assertEqual(self.a.shared_alert("lead", ref)["orders"], 2)
        s.release(orders[0], "need", active=False)
        self.assertRaises(Rejected, self.a.shared_alert, "lead", ref)
        self.assertFalse(
            any(len(i["refs"]) > 1 for i in self.a.workday("lead")["agenda"])
        )

    def test_deadlines_are_visible_only_for_released_recipient_slots(self):
        self.pair()
        self.shop.release(self.left, "need", ttl=20)

        def expiries(who):
            return self.a.workday(who, return_at=self.now[0] + 20)["reminders"]

        self.assertEqual(
            [(t["doc"], t["slot"]) for t in expiries("lead")],
            [(self.left["doc"], "need")],
        )
        for person in ("sales-b", "observer", "finance"):
            self.assertFalse(expiries(person))
        self.assertEqual(len(expiries("sales-a")), 1)
        original = self.a.workday("lead", return_at=self.now[0] + 20)
        self.assertEqual(original["before_return"], [original["reminders"][0]["ref"]])
        self.assertNotIn(self.left["need"]["source"], encode(original))
        self.shop.release(self.left, "need", active=False)
        self.assertFalse(expiries("lead"))
        self.assertFalse(self.alerts())

    def test_authority_can_see_own_deadline_without_reading_target(self):
        self.pair()
        self.shop.release(self.left, "need", ttl=25)
        self.shop.release(self.left, "supply", ttl=30)

        def view(who):
            return self.a.workday(who, return_at=self.now[0] + 35)["reminders"]

        self.assertFalse(self.a.allowed("maker", self.left["doc"], "read"))
        (mine,) = view("maker")
        self.assertEqual((mine["slot"], mine["action"]), ("need", "review_release"))
        self.assertNotIn(self.left["supply"]["source"], encode(mine))
        self.assertFalse(view("buyer"))
        both = view("warehouse")
        self.assertEqual(
            [r["action"] for r in both], ["check_expiry", "review_release"]
        )
        self.a.rule(
            "maker",
            self.left["need"]["source"],
            "p:maker",
            "publish",
            False,
            None,
            self.nonce(),
        )
        self.assertFalse(view("maker"))
        self.assertEqual([r["slot"] for r in view("lead")], ["supply"])
        # A source-team change fences every approval issued under that policy.
        self.a.membership("local-operator", "maker", "issuers", False)
        self.assertFalse(view("lead"))
        self.assertFalse(view("warehouse"))

    def test_private_intake_is_aggregated_and_manual_workspace_items_stay_private(self):
        a = self.a
        folder = self.root.parent / "foreign"
        folder.mkdir(mode=0o700)
        files = ["customer details.txt", "other.pdf"]
        for name in files:
            (folder / name).write_bytes(b"personal")
        a.workspace_put("lead", "private notes", b"private text", 1000, self.nonce())
        self.assertIsNone(a.workday("lead")["first"])
        plan = preview(a, "lead", folder, files)
        incoming = apply_import(
            a, "lead", folder, plan["plan"], plan["pin"], "transport"
        )
        self.assertFalse(a.workday("alternate")["agenda"])
        day = a.workday("lead", return_at=incoming["expires"] + 1)
        self.assertEqual(day["briefing"]["intake"]["available"], 2)
        self.assertEqual(day["before_return"], [day["first"]])
        self.assertEqual([r["action"] for r in day["agenda"]], ["check_intake"])
        for secret in [*files, *incoming["items"], "personal", "private notes"]:
            self.assertNotIn(secret, encode(day))
        self.now[0] = incoming["expires"]
        self.assertFalse(a.workday("lead")["reminders"])

    def test_safety_actions_always_precede_deadlines_and_waiting(self):
        rows = [
            dict(ref=ref, action=action, priority=p)
            for ref, action, p in (
                ("a", "await_reviewer", 4),
                ("b", "prepare", 3),
                ("c", "correct_delivery", 1),
                ("d", "check_receipt", 0),
            )
        ]
        actual = office_day._order(rows, {}, {}, {"a"})
        self.assertEqual([r["refs"][0] for r in actual], list("dcab"))
        self.assertEqual(actual[2]["priority"], 2)
        self.assertRaises(Rejected, office_day._order, rows * 2, {}, {}, set())
