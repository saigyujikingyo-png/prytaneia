"""Synthetic checks for binding deterministic work to the registered evidence."""

import decimal
import json
from unittest.mock import patch

from central import Rejected
from office_web import dispatch
from test_alpha_files import Fixture


class ToolScopeTests(Fixture):
    def setUp(self):
        super().setUp()
        self.june = self.publish(b"June")
        self.right("p:p1", "read", "discover")
        self.exact = self.follow("p1", self.june)
        self.latest = self.follow("p0")
        self.read = dict(tool="read", args={"doc": self.d})
        self.head = dict(tool="head", args={"doc": self.d})
        self.search = dict(tool="search", args={"project": "one", "query": "Bud"})

    def follow(self, owner, pin=None, topics=None):
        return self.app.watch(
            owner,
            self.d,
            "Find the due date",
            "exact" if pin else "latest",
            pin,
            topics or [],
            120,
            8,
            self.nonce(),
        )["task"]

    def batch(self, actor, task, *calls):
        return dispatch(
            self.app,
            actor,
            "batch",
            dict(task=task, intent="read", expires=1050, calls=list(calls)),
            None,
        )

    def audit(self, task):
        return [
            (r[0], json.loads(r[1]))
            for r in self.app.db.execute(
                "SELECT op,sources FROM tool_audit WHERE task=? ORDER BY id", (task,)
            )
        ]

    def test_exact_does_not_silently_follow_new_head(self):
        july = self.publish(b"July", self.june)
        self.wait(self.exact, "blocked", "p1")
        with self.assertRaises(Rejected):
            self.batch("p1", self.exact, self.read)
        self.assertEqual(self.audit(self.exact), [])
        self.right("p:p1", "history")
        rows = self.batch("p1", self.exact, self.read, self.head, self.search)
        self.assertEqual([r["version"] for r in rows], [self.june] * 3)
        self.assertEqual(rows[0]["value"], "June")
        self.assertEqual(rows[1]["value"], self.june)
        self.assertEqual(rows[2]["value"][0]["head"], self.june)
        self.assertEqual(
            self.audit(self.exact),
            [(n, [self.june]) for n in ("read", "head", "search")],
        )
        latest = self.batch("p0", self.latest, self.read)
        self.assertEqual((latest[0]["version"], latest[0]["value"]), (july, "July"))

    def test_waiting_for_fact_does_not_replace_pin_or_authorize_generation(self):
        self.right("p:p1", "history")
        july = self.publish(b"July", self.june)
        t = self.follow("p1", self.june, ["eta"])
        self.wait(t, "waiting", "p1")
        self.assertEqual(self.batch("p1", t, self.read)[0]["value"], "June")
        self.assertEqual(
            self.app.one("SELECT count(*) FROM attempts WHERE task=?", (t,))[0], 0
        )
        self.right("p:p1", "history", active=False)
        with self.assertRaises(Rejected):
            self.batch("p1", t, self.read)
        self.assertNotEqual(july, self.june)

    def test_one_batch_cannot_span_two_fact_revisions(self):
        app = self.app
        app.fact("p0", self.d, "eta", "confirmed", 0, "f1")
        event = app.one("SELECT max(id) FROM events")[0]
        task = self.follow("p0", topics=["eta"])
        self.wait(task)
        original = app.read

        def reread(*args, **kwargs):
            data = original(*args, **kwargs)
            if not getattr(reread, "changed", False):
                reread.changed = True
                app.fact("p0", self.d, "eta", "delayed", event, "f2")
            return data

        with patch.object(app, "read", reread):
            with self.assertRaises(Rejected):
                self.batch("p0", task, self.head, self.read)
        self.assertEqual(self.audit(task), [])

    def test_lost_then_restored_authority_during_batch_changes_revision(self):
        app = self.app
        self.wait(self.exact, "answered", "p1")
        original = app.read

        def overlap(*args, **kwargs):
            value = original(*args, **kwargs)
            self.right("p:p1", "read", active=False)
            self.right("p:p1", "read")
            return value

        # Keep the generation worker outside this deterministic read boundary.
        with app.cv, patch.object(app, "read", overlap):
            with self.assertRaises(Rejected):
                self.batch("p1", self.exact, self.read)
        self.assertEqual(self.audit(self.exact), [])

    def test_diff_records_actual_formal_sources_and_rejects_drafts(self):
        import io

        july = self.publish(b"July", self.june)
        draft = self.app.draft(
            "p0", self.d, io.BytesIO(b"tentative"), july, "test", "dr"
        )["draft"]

        def diff(first, second):
            return dict(tool="diff", args=dict(doc=self.d, left=first, right=second))

        self.batch("p0", self.latest, diff(self.june, july))
        self.assertEqual(self.audit(self.latest), [("diff", [self.june, july])])
        self.right("p:p1", "history")
        for actor, task, call in (
            ("p0", self.latest, diff(july, draft)),
            ("p0", self.latest, diff(self.june, self.june)),
            ("p1", self.exact, diff(self.june, july)),
        ):
            with self.assertRaises(Rejected):
                self.batch(actor, task, call)
        self.assertEqual(len(self.audit(self.latest)), 1)

    def test_batch_failure_and_expiry_leave_no_partial_success(self):
        for call in (
            dict(tool="invalid", args={}),
            dict(tool=["read"], args={}),
            dict(tool="read", args={"doc": "other"}),
        ):
            with self.assertRaises(Rejected):
                self.batch("p0", self.latest, self.read, call)
        self.assertEqual(self.audit(self.latest), [])
        self.wait(self.latest)
        original = self.app.read

        def cross_expiry(*args, **kwargs):
            value = original(*args, **kwargs)
            self.now[0] = 1050
            return value

        with patch.object(self.app, "read", cross_expiry):
            with self.assertRaises(Rejected):
                self.batch("p0", self.latest, self.head, self.read)
        self.assertEqual(self.audit(self.latest), [])

    def test_sum_not_rounded_by_callers_decimal_context(self):
        with decimal.localcontext() as ctx:
            ctx.prec = 3
            r = self.batch(
                "p0",
                self.latest,
                dict(tool="sum", args={"values": ["9999999999999999.99999999"] * 64}),
            )
        self.assertEqual(r[0]["value"], "639999999999999999.99999936")
