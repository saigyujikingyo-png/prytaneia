"""Backend contract, including requests rejected by the HTTP parser."""

import base64
import http.client
import json
from pathlib import Path
from unittest.mock import patch

from office import desks
from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from test_prytaneia_sessions import HttpFixture


class BackendTransport(HttpFixture):
    def raw(self, method, path, *, payload=None, headers=None, port=None):
        conn = http.client.HTTPConnection(
            "127.0.0.1", port or self.server.server_port, timeout=3
        )
        try:
            conn.request(method, path, payload, headers or {})
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def check_json(self, response, status):
        code, headers, raw = response
        self.assertEqual(code, status)
        self.assertEqual(headers.get_content_type(), "application/json")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIsNone(headers.get("Set-Cookie"))
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
        self.assertIsNone(headers.get("Location"))
        self.assertEqual(int(headers["Content-Length"]), len(raw))
        self.assertTrue(json.loads(raw)["error"])

    def test_no_pages_assets_or_login_redirects(self):
        for path in (
            "/",
            "/app.js",
            "/fields.js",
            "/app.css",
            "/index.html",
            "/workbench/index.html",
            "/docs/replay.html",
            "/docs/sample.js",
            "/api/",
            "/api/me",
            "/favicon.ico",
        ):
            with self.subTest(path=path):
                self.check_json(
                    self.raw("GET", path, headers={"Accept": "text/html"}), 404
                )
        self.check_json(self.raw("POST", "/", payload=b"{}"), 404)
        self.check_json(
            self.raw(
                "GET", "/", headers={"Authorization": "Bearer " + self.tokens["p1"]}
            ),
            404,
        )

    def test_parser_errors_are_json_without_reflecting_input(self):
        for verb in ("OPTIONS", "TRACE", "PATCH", "UNRECOGNIZED"):
            with self.subTest(verb=verb):
                response = self.raw(verb, "/api/me")
                self.check_json(response, 501)
                self.assertNotIn(verb.encode(), response[2])
        code, headers, body = self.raw("HEAD", "/")
        self.assertEqual(code, 501)
        self.assertEqual(headers.get_content_type(), "application/json")
        self.assertEqual(body, b"")

    def test_oversize_header_rejected_before_dispatch_in_json(self):
        response = self.raw(
            "GET", "/api/health", headers={"X-Fixture": "synthetic-" + "x" * 65536}
        )
        self.check_json(response, 431)
        self.assertNotIn(b"synthetic-", response[2])

    def test_untrusted_origin_and_authentication_still_checked(self):
        self.check_json(
            self.raw("GET", "/", headers={"Origin": "https://untrusted.invalid"}), 403
        )
        self.check_json(
            self.raw(
                "POST",
                "/api/me",
                payload=b"{}",
                headers={"Content-Type": "application/json"},
            ),
            401,
        )
        self.check_json(
            self.raw(
                "POST", "/api/me", payload=b"{}", headers={"Content-Type": "text/plain"}
            ),
            415,
        )
        self.assertEqual(self.call("me", {}, "p1")[1]["principal"], "p1")

    def test_html_like_documents_are_only_json_or_authorized_attachments(self):
        blob = b"<html><h1>fixture</h1></html>"
        self.publish(blob)
        params = json.dumps({"doc": self.d}).encode()
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/html",
            "Authorization": "Bearer " + self.tokens["p1"],
        }
        self.right("p:p1", "read")
        code, h, raw = self.raw("POST", "/api/read", payload=params, headers=headers)
        self.assertEqual((code, h.get_content_type()), (200, "application/json"))
        self.assertIn("fixture", json.dumps(json.loads(raw)))
        self.check_json(
            self.raw("POST", "/api/download", payload=params, headers=headers), 404
        )
        self.right("p:p1", "download")
        code, h, raw = self.raw(
            "POST", "/api/download", payload=params, headers=headers
        )
        self.assertEqual((code, raw), (200, blob))
        self.assertEqual(h.get_content_type(), "application/octet-stream")
        self.assertEqual(h.get_content_disposition(), "attachment")
        self.assertEqual(h["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'none'", h["Content-Security-Policy"])
        self.right("p:p1", "download", active=False)
        self.check_json(
            self.raw("POST", "/api/download", payload=params, headers=headers), 404
        )

    def test_legacy_local_fixture_also_has_json_only_errors(self):
        with desks(self.app, 0, 0) as ports:
            for port in ports.values():
                self.check_json(self.raw("GET", "/", port=port), 404)
                self.check_json(self.raw("OPTIONS", "/", port=port), 501)


class BackendWorkflows(HttpFixture):
    """Exercise operations without an interactive client or a model."""

    def make(self):
        return Office(self.root, engine=Offline(), workers=0, clock=lambda: self.now[0])

    def post(self, op, user="p0", status=200, **args):
        code, reply = self.call(op, args, user)
        self.assertEqual(code, status, (op, reply))
        return reply

    def write(self, op, **args):
        return self.post(op, nonce=self.nonce(), **args)

    def test_access_requires_a_decision_and_does_not_imply_discovery(self):
        self.publish(b"approved")
        read = dict(doc=self.d, action="read")
        receipt = self.write("access", user="p1", **read)
        # An outsider gets the same opaque reply but creates no pending request.
        self.assertEqual(self.write("access", user="p9", **read), receipt)
        self.post("read", user="p1", doc=self.d, status=404)
        self.post("requests", user="p1", doc=self.d, status=404)
        (row,) = self.post("requests", doc=self.d)
        self.assertEqual(
            (row["actor"], row["action"], row["state"]), ("p1", "read", "pending")
        )
        decision = dict(doc=self.d, request=row["id"], approve=True)
        self.write("decide", user="p1", status=404, **decision)
        self.assertTrue(self.write("decide", **decision)["approved"])
        self.write("decide", status=409, **decision)
        self.assertEqual(self.post("read", user="p1", doc=self.d), {"text": "approved"})
        self.assertEqual(self.post("list", user="p1", project="one"), [])
        self.post("download", user="p1", doc=self.d, status=404)

    def test_workspace_is_private_and_requires_a_separate_formal_commit(self):
        head = self.publish(b"first")
        body = base64.b64encode(b"second").decode()
        item = self.write("space.put", title="Personal", body=body, ttl=120)["item"]
        self.assertEqual(self.post("space.list")[0]["id"], item)
        self.assertEqual(self.post("space.list", user="p1"), [])
        self.post("space.get", user="p1", item=item, status=404)
        self.assertEqual(self.post("space.get", item=item)["base64"], body)
        draft = self.write("space.draft", item=item, doc=self.d, parent=head)["draft"]
        self.assertEqual(self.post("list", project="one")[0]["head"], head)
        self.write("review", doc=self.d, draft=draft)
        new = self.write("publish", doc=self.d, v=draft, expected=head)["version"]
        self.write("space.clear", item=item)
        self.post("space.get", item=item, status=404)
        self.assertEqual(self.post("read", doc=self.d)["text"], "second")
        self.assertEqual(self.post("history", doc=self.d)[0]["id"], new)
        diff = self.post("diff", doc=self.d, left=head, right=new)
        self.assertEqual(diff["lines"][-2:], ["-first", "+second"])

    def test_tool_scope_ends_when_the_owning_task_closes(self):
        head = self.publish(b"17")
        task = self.write(
            "watch",
            doc=self.d,
            question="Amount?",
            selector="latest",
            pinned=None,
            topics=["cost"],
            ttl=120,
            budget=2,
        )["task"]
        self.assertEqual(self.post("tasks")[0]["state"], "waiting")
        self.assertEqual(self.post("tasks", user="p1"), [])
        self.write("fact", doc=self.d, topic="cost", text="approved", expected=0)
        self.assertIn("read", self.post("tools", doc=self.d))
        batch = dict(
            task=task,
            intent="read",
            expires=self.now[0] + 60,
            calls=[dict(tool="read", args={"doc": self.d})],
        )
        (selected,) = self.post("batch", **batch)
        self.assertEqual((selected["version"], selected["value"]), (head, "17"))
        self.write("cancel", task=task)
        self.assertEqual(self.post("task", task=task)["state"], "closed")
        self.post("batch", status=409, **batch)

    def approved_fixture(self):
        version = self.publish(b"quote")
        sink = LocalFixtureSink(Path(self.tmp.name) / "fixture")
        self.server.sink = sink
        proposal = self.write(
            "propose",
            doc=self.d,
            v=version,
            dest="fixture:inbox",
            purpose="synthetic",
            body="17",
            expiry=self.now[0] + 60,
        )
        i, digest = proposal["proposal"], proposal["digest"]
        self.assertEqual(self.post("preview", i=i)["body"], "17")
        self.write("approve", i=i, digest=digest)
        return sink, i, digest

    def test_local_fixture_accepts_only_the_approved_digest(self):
        sink, i, digest = self.approved_fixture()
        self.post("deliver", i=i, digest="different", status=409)
        self.assertIsNone(sink.lookup(i))
        reply = self.post("deliver", i=i, digest=digest)
        self.assertTrue(reply["receipt"])
        self.assertEqual(reply["receipt"], sink.lookup(i))
        self.assertEqual(self.post("preview", i=i)["state"], "delivered")

    def test_unknown_fixture_delivery_uses_its_own_receipt(self):
        sink, i, digest = self.approved_fixture()

        def lose_ack(point):
            if point == "effect_before_ack":
                raise RuntimeError("synthetic acknowledgement loss")

        with patch.object(self.app, "fault", lose_ack):
            self.post("deliver", i=i, digest=digest, status=503)
        self.assertEqual(self.post("preview", i=i)["state"], "unknown")
        observed = sink.lookup(i)
        self.assertTrue(observed)
        self.assertEqual(self.post("reconcile", i=i), {"receipt": observed})
        self.assertEqual(self.post("preview", i=i)["state"], "delivered")
        self.assertEqual(len(list(sink.root.iterdir())), 1)
