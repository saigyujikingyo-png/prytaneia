"""Synthetic authenticated collaboration. No model, outbound delivery or business data."""

import io
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from central import Rejected
from office_authority import Office, Offline
from test_prytaneia_sessions import HttpFixture


class ConfirmedFieldTests(HttpFixture):
    def make(self):
        return Office(self.root, engine=Offline(), workers=1, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.right("p:p1", "read")
        self.right("p:p2", "read", "publish")
        self.where = dict(doc=self.d, topic="delivery")
        self.follow = dict(
            **self.where, confirmer="p2", ttl=500, budget=3, nonce="sales"
        )

    def write(self, version, value, expected=0, who="p2", **kwargs):
        body = dict(
            **self.where,
            version=version,
            value=value,
            expected=expected,
            nonce=self.nonce(),
        )
        body.update(kwargs)
        return self.call("field.set", body, who)

    def get(self, user="p1"):
        status, item = self.call("field.get", self.where, user)
        self.assertEqual(status, 200, item)
        return item

    def follow_task(self, **changes):
        status, ticket = self.call("field.follow", self.follow | changes, "p1")
        self.assertEqual(status, 200, ticket)
        return ticket["task"]

    def state(self, task):
        return self.app.report("p1", task)["state"]

    def test_offline_sales_waits_for_explicit_current_confirmation(self):
        t = self.follow_task()
        self.assertEqual(self.follow_task(), t)
        self.assertEqual(self.get()["state"], "unpublished")
        first = self.publish()
        self.assertEqual(self.get()["state"], "waiting")
        self.app.fact("p2", self.d, "delivery", "informal", 0, self.nonce())
        self.assertEqual(self.state(t), "waiting")
        status, other = self.write(first, "estimate", who="p0")
        self.assertEqual(status, 200)
        self.assertEqual(self.state(t), "waiting")
        self.assertEqual(self.app.messages("p1"), [])
        with (
            patch.object(self.app.engine, "generate") as backend,
            patch.object(self.app, "read") as read,
        ):
            status, receipt = self.write(first, "June 15", other["event"], nonce="ack")
            self.assertEqual(status, 200)
            self.assertEqual(
                self.write(first, "June 15", other["event"], nonce="ack"),
                (status, receipt),
            )
            self.assertEqual(
                self.write(first, "June 17", other["event"], nonce="ack")[0], 409
            )
            self.assertEqual(self.state(t), "answered")
            (message,) = self.app.messages("p1")
            self.assertEqual(message["evidence"], [first, receipt["event"]])
            self.assertEqual(message["text"], "June 15")
            self.assertEqual(
                message["field"],
                dict(**self.where, author="p2", version=first, event=receipt["event"]),
            )
            self.assertEqual(self.get()["value"], "June 15")
            self.assertEqual(self.app.messages("p2"), [])
            backend.assert_not_called()
            read.assert_not_called()
        self.assertEqual(self.app.one("SELECT count(*) FROM attempts")[0], 1)

    def test_latest_confirmation_is_not_inherited_by_drafts_or_restores(self):
        v = self.publish()
        self.assertEqual(self.write(v, "first")[0], 200)
        task = self.follow_task()
        (old,) = self.app.messages("p1")
        draft = self.app.draft(
            "p0", self.d, io.BytesIO(b"next"), v, "fixture", self.nonce()
        )["draft"]
        self.assertEqual(self.write(draft, "not formal")[0], 409)
        self.assertEqual(self.get()["version"], v)
        self.assertEqual(self.app.messages("p1"), [old])
        self.app.review("p0", self.d, draft, self.nonce())
        v2 = self.app.publish("p0", self.d, draft, v, self.nonce())["version"]
        self.assertEqual(self.state(task), "waiting")
        self.assertEqual(self.get()["event"], 0)
        self.assertEqual(self.write(v, "stale")[0], 409)
        self.assertEqual(self.write(v2, "second")[0], 200)
        before, notice, after = self.app.messages("p1")
        self.assertEqual((notice["kind"], notice["replaces"]), ("withdrawn", old["id"]))
        self.assertEqual(
            (before["text"], before["evidence"], before.get("field")), (None, [], None)
        )
        self.assertEqual((after["text"], after["replaces"]), ("second", old["id"]))
        new = self.app.publish("p0", self.d, v, v2, self.nonce(), restore=True)[
            "version"
        ]
        self.assertEqual(self.get()["version"], new)
        self.assertEqual(self.state(task), "waiting")
        self.assertTrue(all(m["text"] is None for m in self.app.messages("p1")))

    def test_withdrawal_is_a_new_revision_no_fallback_and_no_forced_wakeup(self):
        v = self.publish()
        task = self.follow_task()
        self.assertEqual(self.write(v, None)[0], 409)
        first = self.write(v, "old")[1]["event"]
        stale = self.app.report("p1", task)
        self.app.workspace_put("p1", "mine", b"derived", 60, "draft", task=task)
        self.assertEqual(
            self.call(
                "field.set",
                dict(
                    doc=self.d,
                    topic="different",
                    version=v,
                    value="x",
                    expected=0,
                    nonce="other",
                ),
            )[0],
            200,
        )
        self.assertEqual(self.app.report("p1", task)["revision"], stale["revision"])
        self.assertEqual(len(self.app.workspace("p1")), 1)
        withdrawn = self.write(v, None, first)[1]["event"]
        self.assertEqual(
            self.get(),
            dict(
                **self.where,
                version=v,
                state="withdrawn",
                event=withdrawn,
                can_publish=False,
                title=None,
            ),
        )
        self.assertEqual(self.app.workspace("p1"), [])
        self.assertEqual(self.state(task), "waiting")
        self.assertIsNone(self.app.messages("p1")[0]["text"])
        self.assertEqual(self.write(v, "bad", first)[0], 409)
        self.assertEqual(self.write(v, "fresh", withdrawn)[0], 200)
        self.assertEqual(self.app.messages("p1")[-1]["text"], "fresh")
        self.assertEqual(self.app.workspace("p1"), [])

    def test_permissions_are_current_for_reads_writes_and_command_receipts(self):
        v = self.publish()
        task = self.follow_task()
        self.assertEqual(self.write(v, "fake", who="p1")[0], 404)
        self.assertEqual(self.write(v, "fake", author="p2")[0], 400)
        self.assertEqual(self.write(v, "real", nonce="write")[0], 200)
        self.right("p:p2", "publish", active=False)
        self.assertEqual(self.write(v, "real", nonce="write")[0], 404)
        self.assertEqual(self.get()["value"], "real")
        self.right("p:p1", "read", active=False)
        self.assertEqual(self.state(task), "blocked")
        self.assertEqual(self.call("field.follow", self.follow, "p1")[0], 404)
        self.assertEqual(
            self.call("field.get", self.where, "p1"),
            self.call("field.get", dict(doc="missing", topic="delivery"), "p1"),
        )
        self.assertEqual(self.call("field.get", self.where, "p9")[0], 404)
        self.assertEqual(self.app.report("p1", task)["objective"], None)
        message, notice = self.app.messages("p1")
        self.assertIsNone(notice["text"])
        self.assertEqual(
            (message["text"], message.get("field"), message["evidence"]),
            (None, None, []),
        )
        self.right("g:team", "read", expires=1020)
        self.assertEqual(self.app.messages("p1")[-1]["text"], "real")
        self.now[0] = 1020
        self.assertTrue(all(m["text"] is None for m in self.app.messages("p1")))
        self.assertEqual(self.state(task), "blocked")

    def test_atomic_failure_and_lost_response(self):
        v = self.publish()
        task = self.follow_task()

        def fail_before(point):
            if point == "before_commit":
                raise OSError("synthetic fault")

        def fail_after(point):
            if point == "after_commit":
                raise OSError("synthetic ack loss")

        def apply():
            return self.app.set_field("p2", self.d, "delivery", v, "signed", 0, "same")

        with patch.object(self.app, "fault", fail_before):
            self.assertRaises(OSError, apply)
        self.assertEqual(self.state(task), "waiting")
        self.assertEqual(self.get()["event"], 0)
        self.assertEqual(self.app.messages("p1"), [])
        with patch.object(self.app, "fault", fail_after):
            self.assertRaises(OSError, apply)
        self.assertEqual(self.state(task), "answered")
        self.assertEqual(apply()["event"], self.get()["event"])
        self.assertEqual(self.app.one("SELECT count(*) FROM attempts")[0], 1)
        self.assertEqual(len(self.app.messages("p1")), 1)

    def test_conflicting_publications_serialize_and_identity_is_checked(self):
        v = self.publish()

        def publish(actor):
            go.wait(3)
            try:
                return self.app.set_field(actor, self.d, "delivery", v, actor, 0, "go")[
                    "event"
                ]
            except Rejected as error:
                self.assertEqual(error.status, 409)

        task = self.follow_task(confirmer=None)
        go = threading.Barrier(2)
        with ThreadPoolExecutor(2) as clients:
            outcomes = list(clients.map(publish, ["p0", "p2"]))
        self.assertEqual(outcomes.count(None), 1)
        self.assertIn(self.get()["event"], outcomes)
        self.assertEqual(self.state(task), "answered")
        self.assertEqual(len(self.app.messages("p1")), 1)

    def test_follow_is_bounded_and_never_impersonated_by_watch(self):
        v = self.publish()
        self.assertEqual(
            self.call(
                "watch",
                dict(
                    doc=self.d,
                    question="q",
                    selector="confirmed",
                    pinned=None,
                    topics=["delivery"],
                    ttl=300,
                    budget=1,
                    nonce="invalid",
                ),
            )[0],
            400,
        )
        for kw in [
            dict(budget=0),
            dict(ttl=0),
            dict(confirmer=" "),
            dict(topic=None),
            dict(actor="p2"),
        ]:
            self.assertEqual(
                self.call("field.follow", self.follow | kw, "p1")[0], 400, kw
            )
        for bad in ["", " ", False, {}, "x" * 2001, " " * 2000 + "x"]:
            self.assertEqual(self.write(v, bad)[0], 400)
        limited = self.follow_task(budget=1)
        closed = self.follow_task(nonce="second")
        self.app.cancel("p1", closed, "stop")
        self.assertEqual(self.write(v, "one")[0], 200)
        self.assertEqual(self.state(limited), "answered")
        self.assertEqual(self.write(v, "two", self.get()["event"])[0], 200)
        self.assertEqual(self.state(limited), "exhausted")
        self.assertEqual(self.state(closed), "closed")
        self.assertIsNone(self.app.messages("p1")[0]["text"])
        self.assertEqual(len(self.app.messages("p1")), 2)
        self.assertEqual(self.app.messages("p1")[-1]["kind"], "withdrawn")

    def test_wait_persists_across_restart_and_still_requires_the_named_publisher(self):
        task = self.follow_task()
        v = self.publish()
        self.app.stop()
        self.app = self.make()
        self.app.set_field("p0", self.d, "delivery", v, "not procurement", 0, "one")
        self.assertEqual(self.state(task), "waiting")
        first = self.app.get_field("p1", **self.where)
        self.app.set_field("p2", self.d, "delivery", v, "done", first["event"], "two")
        self.assertEqual(self.app.messages("p1")[0]["text"], "done")
        self.now[0] += 501
        self.assertIsNone(self.app.messages("p1")[0]["text"])
        self.assertEqual(self.state(task), "expired")

    def test_after_cursor_gets_one_redacted_notice_and_replacement_of_original(self):
        v = self.publish()
        task = self.follow_task()
        first = self.write(v, "valid")[1]["event"]
        (original,) = self.app.messages("p1")
        self.assertEqual(self.app.messages("p1", original["id"]), [])
        self.assertEqual(self.write(v, "other publisher", first, "p0")[0], 200)
        self.assertEqual(self.state(task), "waiting")
        after = self.app.messages("p1", original["id"])
        self.assertEqual(len(after), 1)
        notice = after[0]
        self.assertEqual(
            notice,
            dict(
                id=notice["id"],
                task=task,
                kind="withdrawn",
                replaces=original["id"],
                text=None,
                evidence=[],
            ),
        )
        self.write(v, "still not the requested person", self.get()["event"], "p0")
        self.assertEqual(self.app.messages("p1", notice["id"]), [])
        self.write(v, "replacement", self.get()["event"])
        (latest,) = self.app.messages("p1", notice["id"])
        self.assertEqual(latest["replaces"], original["id"])
        self.assertEqual(latest["text"], "replacement")
        self.app.cancel("p1", task, "finished")
        (end,) = self.app.messages("p1", latest["id"])
        self.assertEqual((end["kind"], end["replaces"]), ("withdrawn", latest["id"]))

    def test_follow_up_does_not_queue_behind_occupied_model_slot(self):
        v = self.publish()
        start, done = threading.Event(), threading.Event()

        class Occupied:
            name = "busy"

            def generate(self, run, current):
                start.set()
                if not done.wait(5):
                    raise AssertionError("field publication blocked the only worker")
                return "unrelated"

        self.app.engine = Occupied()
        try:
            q = self.app.watch("p0", self.d, "q", "latest", None, [], 120, 3, "q")[
                "task"
            ]
            self.assertTrue(start.wait(2))
            task = self.follow_task()
            self.assertEqual(self.write(v, "now")[0], 200)
            self.assertEqual(self.state(task), "answered")
            self.assertEqual(self.app.report("p0", q)["state"], "running")
            self.assertEqual(self.app.messages("p1")[0]["text"], "now")
        finally:
            done.set()
        self.wait(q)

    def test_field_card_separates_discovery_and_publication_and_scopes_inbox(self):
        v = self.publish()
        one = self.follow_task()
        self.follow_task(nonce="second")
        self.assertEqual(self.write(v, "<b>untrusted</b>")[0], 200)
        reader = self.get()
        self.assertFalse(reader["can_publish"])
        self.assertIsNone(reader["title"])
        self.assertTrue(self.get("p2")["can_publish"])
        self.right("p:p1", "discover")
        self.assertEqual(self.get()["title"], "Budget")
        self.assertEqual(self.get()["value"], "<b>untrusted</b>")
        self.assertEqual(len(self.call("inbox", {}, "p1")[1]), 2)
        status, messages = self.call("inbox", dict(task=one), "p1")
        self.assertEqual((status, len(messages)), (200, 1))
        self.assertEqual(messages[0]["task"], one)
        self.assertEqual(self.call("inbox", dict(task=one), "p0"), (200, []))
        self.assertEqual(self.call("inbox", dict(task=True), "p1")[0], 400)
        request = dict(**self.where, include_follows=True)
        self.assertEqual(len(self.call("field.get", request, "p1")[1]["active"]), 2)
        self.assertEqual(self.call("field.get", request, "p0")[1]["active"], [])
        self.assertEqual(
            self.call("field.get", request | {"include_follows": 1}, "p1")[0], 400
        )
        self.app.cancel("p1", one, "done")
        self.assertEqual(len(self.call("field.get", request, "p1")[1]["active"]), 1)
        self.now[0] += 501
        self.assertEqual(self.call("field.get", request, "p1")[1]["active"], [])
