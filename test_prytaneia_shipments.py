"""Delivery coordination in one private authority using synthetic office roles."""

from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
import http.client
import threading

from office_authority import Office, Offline
from test_prytaneia_sessions import HttpFixture


class ShipmentTests(HttpFixture):
    def make(self):
        return Office(self.root, engine=Offline(), workers=0, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        for who in ("p1", "p2"):
            self.right("p:" + who, "read", "publish")
        self.right("p:p3", "read")
        self.version = self.publish(b"synthetic order")
        self.args = dict(doc=self.d, ttl=600, budget=4, nonce="follow")

    def follow(self, person, **changes):
        status, receipt = self.call("shipment.follow", self.args | changes, person)
        self.assertEqual(status, 200, receipt)
        return receipt["task"]

    def record(self, topic, value, expected=0, **changes):
        fields = dict(
            doc=self.d,
            version=self.version,
            topic="ship." + topic,
            value=value,
            expected=expected,
            nonce=self.nonce(),
        )
        person = "p1" if topic == "promised" else "p2"
        status, receipt = self.call("field.set", fields | changes, person)
        self.assertEqual(status, 200, receipt)
        return receipt["event"]

    def test_two_parties_get_evidence_without_rewriting_or_exposing_the_order(self):
        a = self.app
        sales = self.follow("p1")
        production = self.follow("p2")
        self.assertEqual(self.follow("p1"), sales)
        self.assertEqual(
            self.call("shipment.follow", self.args | {"budget": 2}, "p1")[0], 409
        )
        for who in ("p0", "p3", "p4"):
            self.assertEqual(self.call("task", {"task": sales}, who)[0], 404)
        self.assertEqual(self.call("shipment.follow", self.args, "p4")[0], 404)
        for forbidden in ("actor", "recipient", "destination", "topics"):
            self.assertEqual(
                self.call("shipment.follow", self.args | {forbidden: "p4"}, "p1")[0],
                400,
            )
        with (
            patch.object(a.engine, "generate") as model,
            patch.object(a.store, "read") as read,
        ):
            promised = self.record("promised", "2032-02-29")
            self.assertEqual(a.report("p1", sales)["shipment"]["status"], "incomplete")
            self.assertEqual(a.messages("p1"), [])
            earliest = self.record("earliest", "2032-03-02", nonce="ship")
            self.assertEqual(
                self.record("earliest", "2032-03-02", nonce="ship"), earliest
            )
            for who, task in (("p1", sales), ("p2", production)):
                result = self.call("task", {"task": task}, who)[1]
                self.assertEqual(result["state"], "answered")
                self.assertEqual(result["shipment"]["status"], "conflict")
                (notice,) = self.call("inbox", {}, who)[1]
                self.assertEqual(notice["evidence"], [self.version, earliest, promised])
                self.assertEqual(
                    notice["shipment"],
                    {
                        "doc": self.d,
                        "version": self.version,
                        "days": 2,
                        "earliest": {
                            "date": "2032-03-02",
                            "author": "p2",
                            "event": earliest,
                        },
                        "promised": {
                            "date": "2032-02-29",
                            "author": "p1",
                            "event": promised,
                        },
                    },
                )
                self.assertIn("2032-03-02", notice["text"])
                self.assertIn("2032-02-29", notice["text"])
                self.assertEqual(a.inbox_page(who)["entries"], [notice])
            model.assert_not_called()
            read.assert_not_called()
        for who in ("p0", "p3", "p4"):
            self.assertEqual(a.messages(who), [])
        self.assertEqual(
            a.one("SELECT head FROM docs WHERE id=?", (self.d,))[0], self.version
        )
        self.assertIsNone(a.one("SELECT 1 FROM proposals"))
        self.assertEqual(a.one("SELECT count(*) FROM attempts")[0], 2)

    def test_no_alert_from_incomplete_ambiguous_aligned_or_unconfirmed_facts(self):
        a = self.app
        watch = self.follow("p1")
        self.record("promised", "2031-03-01")
        a.fact("p2", self.d, "ship.earliest", "2031-04-01", 0, "casual")
        prior = 0
        for value, state in (
            ("2031-02-29", "invalid"),
            ("20310302", "invalid"),
            ("2031-03-02T01:02:03", "invalid"),
            ("March 4", "invalid"),
            ("2031-03-01", "aligned"),
            ("2031-02-28", "aligned"),
            (None, "incomplete"),
        ):
            prior = self.record("earliest", value, prior)
            report = a.report("p1", watch)
            self.assertEqual(report["state"], "waiting")
            self.assertEqual(report["shipment"]["status"], state)
        self.assertIsNone(a.one("SELECT 1 FROM attempts"))
        self.assertEqual(a.messages("p1"), [])
        self.assertEqual(
            a.get_field("p1", self.d, "ship.earliest", include_follows=True)["active"],
            [],
        )

    def test_corrected_conflict_resolves_without_guessing_a_settlement(self):
        a = self.app
        t = self.follow("p1")
        date = self.record("earliest", "2031-06-06")
        self.record("promised", "2031-06-01")
        (initial,) = a.messages("p1")
        date = self.record("earliest", "2031-06-05", date)
        old, corrected = a.messages("p1")
        self.assertEqual(old["kind"], "withdrawn")
        self.assertNotIn("shipment", old)
        self.assertEqual(corrected["kind"], "correction")
        self.assertEqual(corrected["replaces"], initial["id"])
        self.assertEqual(corrected["shipment"]["days"], 4)
        self.record("earliest", "2031-06-01", date)
        (withdrawn,) = a.messages("p1", after=corrected["id"])
        self.assertEqual(withdrawn["replaces"], corrected["id"])
        self.assertEqual(a.report("p1", t)["shipment"]["status"], "aligned")
        for event in a.messages("p1"):
            self.assertIsNone(event["text"])
            self.assertEqual(event["evidence"], [])
            self.assertNotIn("shipment", event)

    def test_late_subscriber_correction_revoke_and_replacement_head(self):
        a = self.app
        self.record("earliest", "2031-04-01")
        self.record("promised", "2031-03-01")
        t = self.follow("p3")
        (notice,) = a.messages("p3")
        self.assertEqual(notice["kind"], "answer")
        self.right("p:p3", "read", active=False)
        self.assertNotIn("shipment", a.report("p3", t))
        self.assertIsNone(a.report("p3", t)["source"])
        self.assertEqual(a.messages("p3", after=notice["id"])[0]["kind"], "withdrawn")
        self.right("p:p3", "read")
        self.assertEqual(a.messages("p3")[-1]["kind"], "correction")
        self.version = self.publish(b"replacement", self.version)
        self.record("promised", "2031-03-01")
        self.assertEqual(a.report("p3", t)["shipment"]["status"], "incomplete")
        self.assertTrue(all(m["kind"] == "withdrawn" for m in a.messages("p3")))

    def test_no_partial_fanout_on_commit_failure(self):
        a = self.app
        self.follow("p1")
        self.follow("p2")
        self.record("earliest", "2031-04-01")

        def fault(point):
            if point == "before_commit":
                raise OSError("fixture commit failure")

        body = dict(
            doc=self.d,
            version=self.version,
            topic="ship.promised",
            expected=0,
            value="2031-03-01",
            nonce="promise",
        )
        with patch.object(a, "fault", fault):
            self.assertEqual(self.call("field.set", body, "p1")[0], 503)
        self.assertIsNone(a.one("SELECT 1 FROM attempts"))
        self.assertIsNone(a.one("SELECT 1 FROM mail"))
        self.assertEqual(a.get_field("p1", self.d, "ship.promised")["event"], 0)
        self.assertEqual(self.call("field.set", body, "p1")[0], 200)
        self.assertEqual(a.one("SELECT count(*) FROM mail")[0], 2)

    def test_dual_publication_receipt_survives_other_field_but_not_policy_change(self):
        def second_confirmation(pos):
            self.server.before_chunk = None
            self.app.set_field(
                "p2", self.d, "ship.earliest", self.version, "2031-04-01", 0, "other"
            )

        self.follow("p1")
        self.server.before_chunk = second_confirmation
        first = self.record("promised", "2031-03-01")
        self.assertEqual(self.app.messages("p1")[0]["shipment"]["days"], 31)

        def revoke(pos):
            self.server.before_chunk = None
            self.right("p:p1", "publish", active=False)

        self.server.before_chunk = revoke
        with self.assertRaises(http.client.IncompleteRead) as error:
            self.record("promised", "2031-03-02", first)
        self.assertEqual(error.exception.partial, b"")
        self.assertEqual(self.app.messages("p1")[-1]["shipment"]["days"], 30)

    def test_two_concurrent_confirmations_create_one_warning_and_survive_restart(self):
        watch = self.follow("p1")
        go = threading.Barrier(2, timeout=4)

        def record(pair):
            go.wait()
            topic, value, nonce = pair
            return self.record(topic, value, nonce=nonce)

        with ThreadPoolExecutor(2) as pool:
            earliest, promised = pool.map(
                record,
                [
                    ("earliest", "2031-04-01", "early"),
                    ("promised", "2031-03-01", "sale"),
                ],
            )
        (first,) = self.app.messages("p1")
        self.assertEqual(first["evidence"], [self.version, earliest, promised])
        self.app.stop()
        self.app = self.make()
        self.server.app = self.app
        self.assertEqual(self.follow("p1"), watch)
        self.assertEqual(self.app.messages("p1"), [first])
        self.record("promised", None, promised)
        self.assertEqual(self.app.messages("p1")[-1]["kind"], "withdrawn")

    def test_stop_deadline_and_budget_never_leak_old_dates(self):
        a = self.app
        limited = self.follow("p1", budget=1)
        closing = self.follow("p2")
        elapsed = self.follow("p3", ttl=1)
        self.record("earliest", "2031-04-01")
        prior = self.record("promised", "2031-03-01")
        self.assertEqual(a.messages("p1")[0]["shipment"]["days"], 31)
        a.cancel("p2", closing, "close")
        self.now[0] += 1
        self.record("promised", "2031-03-02", prior)
        for who, task, status in (
            ("p1", limited, "exhausted"),
            ("p2", closing, "closed"),
            ("p3", elapsed, "expired"),
        ):
            self.assertEqual(a.report(who, task)["state"], status)
            self.assertNotIn("shipment", a.report(who, task))
            for msg in a.messages(who):
                self.assertNotIn("shipment", msg)
                self.assertIsNone(msg["text"])
