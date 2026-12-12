"""Expiry and replacement can both happen before the worker's next sweep."""

import threading
from unittest.mock import patch

from central import Rejected
from test_alpha_files import Fixture


class ContinuityTests(Fixture):
    def setUp(self):
        super().setUp()
        self.version = self.publish()
        self.right("p:p1", "read", expires=1002)
        self.task = self.app.follow_field(
            "p1", self.d, "delivery", None, 500, 8, "follow"
        )["task"]
        self.app.set_field("p0", self.d, "delivery", self.version, "first", 0, "set")
        self.item = self.app.workspace_put(
            "p1", "based on delivery", b"first", 200, "i", self.task
        )["item"]
        self.revision = self.app.report("p1", self.task)["revision"]

    def renew(self):
        self.right("p:p1", "read", expires=1100)

    def interrupted(self, grant):
        a = self.app
        with a.cv:
            self.now[0] = 1002
            self.assertFalse(a.allowed("p1", self.d, "read"))
            self.assertRaises(Rejected, a.workspace_get, "p1", self.item)
            grant()
            self.assertTrue(a.allowed("p1", self.d, "read"))
            self.assertRaises(Rejected, a.workspace_get, "p1", self.item)
            self.assertEqual(a.report("p1", self.task)["revision"], self.revision + 2)
            first, notice, fresh = a.messages("p1")
            self.assertIsNone(first["text"])
            self.assertEqual(
                (notice["kind"], notice["replaces"], notice["evidence"]),
                ("withdrawn", first["id"], []),
            )
            self.assertEqual(
                (fresh["kind"], fresh["replaces"], fresh["text"]),
                ("correction", first["id"], "first"),
            )
            self.assertEqual(a.messages("p1", after=first["id"]), [notice, fresh])

    def test_direct_regrant_also_fences_the_promoted_draft(self):
        self.right("p:p1", "edit")
        draft = self.app.workspace_draft(
            "p1", self.item, self.d, self.version, "promote"
        )["draft"]
        self.app.review("p0", self.d, draft, "review")
        self.interrupted(self.renew)
        self.assertRaises(
            Rejected, self.app.publish, "p0", self.d, draft, self.version, "publish"
        )

    def test_team_grant_after_personal_lapse(self):
        self.right("p:p2", "read")
        other = self.app.follow_field("p2", self.d, "delivery", None, 500, 8, "other")[
            "task"
        ]
        before = self.app.report("p2", other)
        self.interrupted(lambda: self.right("g:team", "read"))
        self.assertEqual(self.app.report("p2", other)["revision"], before["revision"])
        self.assertEqual(len(self.app.messages("p2")), 1)

    def test_becoming_a_member_after_lapse(self):
        self.app.membership("local-operator", "p1", "team", False)
        self.right("g:team", "read")
        self.interrupted(
            lambda: self.app.membership("local-operator", "p1", "team", True)
        )

    def test_grant_from_reviewed_request_after_lapse(self):
        self.app.request_access("p1", self.d, "read", "ask")
        request = self.app.requests("p0", self.d)[0]["id"]
        self.interrupted(lambda: self.app.decide("p0", self.d, request, True, "yes"))

    def continuous(self):
        self.assertEqual(self.app.workspace_get("p1", self.item), b"first")
        self.assertEqual(self.app.report("p1", self.task)["revision"], self.revision)
        self.assertEqual(len(self.app.messages("p1")), 1)

    def test_independent_continuous_grant(self):
        self.right("g:team", "read", expires=1050)
        with self.app.cv:
            self.now[0] = 1003
            self.renew()
            self.continuous()

    def test_early_renewal_is_continuous(self):
        self.renew()
        self.now[0] = 1003
        self.continuous()

    def test_renewal_straddling_the_only_grant_is_rejected(self):
        def fault(phase):
            if phase == "before_commit":
                self.now[0] = 1002

        with self.app.cv:
            with (
                patch.object(self.app, "fault", fault),
                self.assertRaises(Rejected) as caught,
            ):
                self.renew()
            self.assertEqual(caught.exception.status, 409)
            self.interrupted(self.renew)

    def test_continuous_group_grant_covers_a_commit_on_the_direct_expiry(self):
        self.right("g:team", "read", expires=1100)

        def advance(phase):
            if phase == "before_commit":
                self.now[0] = 1002

        with patch.object(self.app, "fault", advance):
            self.renew()
        self.continuous()

    def test_exhausted_budget_stays_exhausted_through_renewal(self):
        a = self.app
        with a.cv:
            t = a.follow_field("p1", self.d, "delivery", None, 500, 1, "limited")[
                "task"
            ]
            self.assertEqual(a.report("p1", t)["state"], "answered")
            self.now[0] = 1002
            self.renew()
            self.assertEqual(a.report("p1", t)["state"], "exhausted")
            self.assertTrue(all(m["text"] is None for m in a.messages("p1", task=t)))
            self.assertEqual(
                a.one("SELECT count(*) FROM attempts WHERE task=?", (t,))[0], 1
            )

    def test_transaction_rollback_does_not_publish_a_false_correction(self):
        def fault(phase):
            if phase == "before_commit":
                raise OSError("synthetic interruption")

        with self.app.cv:
            self.now[0] = 1002
            with patch.object(self.app, "fault", fault), self.assertRaises(OSError):
                self.renew()
            self.assertFalse(self.app.allowed("p1", self.d, "read"))
            self.assertEqual(len(self.app.messages("p1")), 1)
            self.interrupted(self.renew)

    def test_exact_history_expiry_only_invalidates_historical_dependencies(self):
        self.renew()
        self.publish(b"new", self.version)
        self.right("p:p1", "history", expires=1002)
        pinned = self.app.watch(
            "p1", self.d, "old", "exact", self.version, [], 100, 4, "earlier"
        )["task"]
        latest = self.app.watch("p1", self.d, "new", "latest", None, [], 100, 4, "now")[
            "task"
        ]
        self.wait(pinned, owner="p1")
        self.wait(latest, owner="p1")
        earlier, current = [
            self.app.workspace_put("p1", "note", b"ok", 50, self.nonce(), task)["item"]
            for task in (pinned, latest)
        ]
        with self.app.cv:
            self.now[0] = 1002
            self.right("g:team", "history")
            self.assertRaises(Rejected, self.app.workspace_get, "p1", earlier)
            self.assertEqual(self.app.workspace_get("p1", current), b"ok")
        self.wait(pinned, owner="p1")

    def test_pre_expiry_inflight_output_cannot_publish_after_regrant(self):
        a = self.app
        start, go = threading.Event(), threading.Event()

        class Worker:
            name = "synthetic"
            count = 0

            def generate(self, run, current):
                self.count += 1
                if self.count == 1:
                    start.set()
                    go.wait(4)
                    return "obsolete"
                return "fresh"

        a.engine = Worker()
        task = a.watch("p1", self.d, "report", "latest", None, [], 100, 4, "inflight")[
            "task"
        ]
        try:
            self.assertTrue(start.wait(2))
            with a.cv:
                self.now[0] = 1002
                self.renew()
        finally:
            go.set()
        self.wait(task, owner="p1")
        self.assertEqual([m["text"] for m in a.messages("p1", task=task)], ["fresh"])
        self.assertEqual(
            [
                r[0]
                for r in a.db.execute(
                    "SELECT state FROM attempts WHERE task=? ORDER BY id", (task,)
                )
            ],
            ["obsolete", "published"],
        )
