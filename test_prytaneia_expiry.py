"""Authority can lapse while an otherwise valid local command is being prepared."""

import io
from pathlib import Path
from unittest.mock import patch

from central import Rejected
from office_tools import LocalFixtureSink
from test_alpha_files import Fixture


class LifetimeTests(Fixture):
    def advance(self, deadline):
        def before(where):
            if where == "before_commit":
                self.now[0] = deadline

        return patch.object(self.app, "fault", before)

    def test_expiring_publisher_cannot_commit_after_staging(self):
        app = self.app
        self.right("p:p1", "read", "edit")
        self.right("p:p1", "publish", expires=1002)
        draft = app.draft(
            "p1", self.d, io.BytesIO(b"public"), None, "manual", "upload"
        )["draft"]
        app.review("p1", self.d, draft, "checked")
        with self.advance(1002), self.assertRaises(Rejected):
            app.publish("p1", self.d, draft, None, "submit")
        self.assertIsNone(app.one("SELECT head FROM docs WHERE id=?", (self.d,))[0])
        self.assertIsNone(app.one("SELECT 1 FROM receipts WHERE nonce='submit'"))

    def test_an_independent_longer_grant_sustains_the_same_action(self):
        app = self.app
        self.right("p:p1", "publish", expires=1001)
        self.right("g:team", "read", "publish", expires=1100)
        with self.advance(1001):
            reply = app.fact("p1", self.d, "eta", "Tuesday", 0, "first")
        self.assertGreater(reply["event"], 0)

    def test_read_permission_approval_preserves_existing_longer_direct_grant(self):
        app = self.app
        self.right("p:p1", "read")
        app.request_access("p1", self.d, "read", "ask")
        req = app.requests("p0", self.d)[0]["id"]
        epoch = app.one("SELECT epoch FROM docs")[0]
        app.decide("p0", self.d, req, True, "ok")
        self.now[0] += 86401
        self.assertTrue(app.allowed("p1", self.d, "read"))
        self.assertEqual(app.one("SELECT epoch FROM docs")[0], epoch)

    def test_approval_is_bounded_by_both_required_grants(self):
        app = self.app
        self.right("g:team", "grant", expires=1030)
        self.right("p:p1", "read", expires=1050)
        app.request_access("p3", self.d, "read", "ask")
        req = app.requests("p1", self.d)[0]["id"]
        epoch = app.one("SELECT epoch FROM docs")[0]
        app.decide("p1", self.d, req, True, "yes")
        self.assertEqual(app.one("SELECT epoch FROM docs")[0], epoch + 1)
        self.assertTrue(app.allowed("p3", self.d, "read"))
        self.now[0] = 1030
        self.assertFalse(app.allowed("p3", self.d, "read"))

    def test_expired_approval_window_creates_no_request_decision(self):
        app = self.app
        self.right("p:p1", "read", "grant", expires=1010)
        app.request_access("p2", self.d, "read", "ask")
        req = app.requests("p1", self.d)[0]["id"]
        with self.advance(1010), self.assertRaises(Rejected):
            app.decide("p1", self.d, req, True, "late")
        self.assertEqual(app.requests("p0", self.d)[0]["state"], "pending")
        self.assertIsNone(app.one("SELECT 1 FROM grants WHERE whom='p:p2'"))

    def test_workspace_expires_before_its_draft_commit(self):
        app = self.app
        item = app.workspace_put("p0", "temp", b"tmp", 1, "put")["item"]
        with self.advance(1001), self.assertRaises(Rejected):
            app.workspace_draft("p0", item, self.d, None, "draft")
        self.assertEqual(app.one("SELECT count(*) FROM versions")[0], 0)

    def test_approved_effect_cannot_cross_expiry_before_dispatch(self):
        app = self.app
        v = self.publish()
        sink = LocalFixtureSink(Path(self.tmp.name) / "out")
        p = app.propose(
            "p0", self.d, v, "fixture:inbox", "check", "today", 1001, "proposal"
        )
        app.approve("p0", p["proposal"], p["digest"], "approved")
        with self.advance(1001), self.assertRaises(Rejected):
            app.deliver("p0", p["proposal"], p["digest"], sink)
        self.assertEqual(app.one("SELECT state FROM proposals")[0], "approved")
        self.assertFalse(list(sink.root.iterdir()))

    def test_batch_ttl_expires_at_final_observation(self):
        app = self.app
        self.publish()
        t = app.watch("p0", self.d, "q", "latest", None, [], 120, 3, "task")["task"]
        with self.advance(1002), self.assertRaises(Rejected):
            app.tool_batch(
                "p0", t, "read", 1002, [dict(tool="read", args={"doc": self.d})]
            )
        self.assertEqual(app.one("SELECT count(*) FROM tool_audit")[0], 0)
