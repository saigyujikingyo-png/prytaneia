"""Synthetic Office Git concurrency through the authenticated backend."""

import io
import json
from pathlib import Path
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
from unittest.mock import patch

from central import Rejected, encode
from test_prytaneia_coordination import CoordinationFixture
from test_prytaneia_sessions import HttpFixture


def body(*, record="ORD-7", **fields):
    return encode(dict(format="prytaneia.record.v1", id=record, fields=fields)).encode()


PLAN = "record.merge.plan"
CREATE = "record.merge.create"
ACTIONS = ("discover", "read", "history", "edit")


class RecordMerge(HttpFixture):
    def setUp(self):
        super().setUp()
        self.right("p:p1", *ACTIONS)

    def submit(self, parent, raw):
        return self.app.draft(
            "p1", self.d, io.BytesIO(raw), parent, "manual", self.nonce()
        )["draft"]

    def split(self, mine=None, other=None):
        self.base = self.publish(body(date="Fri", note="red"))
        self.draft = self.submit(self.base, mine or body(date="Mon", note="red"))
        self.app.review("p0", self.d, self.draft, self.nonce())
        self.head = self.publish(other or body(date="Fri", note="blue"), self.base)
        self.query = dict(doc=self.d, draft=self.draft)

    def command(self):
        status, plan = self.call(PLAN, self.query, "p1")
        self.assertEqual(status, 200, plan)
        return plan, dict(self.query, pin=plan["pin"], nonce=self.nonce())

    def test_siblings_get_a_fresh_candidate_without_review_or_automatic_publication(
        self,
    ):
        self.split()
        a = self.app
        with self.assertRaisesRegex(Rejected, "Formal head changed"):
            a.publish("p0", self.d, self.draft, self.base, self.nonce())
        start = a.checkpoint()
        plan, cmd = self.command()
        self.assertEqual(a.checkpoint(), start)
        self.assertEqual(plan["state"], "ready")
        self.assertEqual(plan["changes"], {"date": "draft", "note": "current"})
        self.assertEqual((plan["base"], plan["head"]), (self.base, self.head))
        for secret in ("Fri", "Mon", "blue", "red"):
            self.assertNotIn(secret, encode(plan))
        status, result = self.call(CREATE, cmd, "p1")
        self.assertEqual(status, 200, result)
        new = result["draft"]
        self.assertEqual(a.checkpoint(), start + 1)
        self.assertEqual(a.version("p0", self.d)["id"], self.head)
        row = a.version("p1", self.d, new)
        self.assertEqual((row["author"], row["parent"]), ("p1", self.head))
        self.assertEqual(row["source"], "merge:" + self.draft)
        again, _ = self.command()
        self.assertEqual(again["state"], "already_submitted")
        self.assertEqual(again["candidate"], new)
        self.assertEqual(a.read("p1", self.d, new), body(date="Mon", note="blue"))
        self.assertEqual(a.read("p1", self.d, self.draft), body(date="Mon", note="red"))
        with self.assertRaisesRegex(Rejected, "Review required"):
            a.publish("p0", self.d, new, self.head, self.nonce())
        self.assertEqual((status, result), self.call(CREATE, cmd, "p1"))
        a.review("p0", self.d, new, self.nonce())
        final = a.publish("p0", self.d, new, self.head, self.nonce())["version"]
        self.assertEqual(a.read("p1", self.d, final), body(date="Mon", note="blue"))
        self.assertEqual((status, result), self.call(CREATE, cmd, "p1"))

    def test_same_field_never_partially_submits_and_equal_edits_are_quiet(self):
        self.split(
            mine=body(date="Mon", note="mine"), other=body(date="Tue", note="red")
        )
        plan, cmd = self.command()
        self.assertEqual(plan["state"], "conflict")
        self.assertEqual(plan["changes"], {"date": "conflict", "note": "draft"})
        checkpoint = self.app.checkpoint()
        self.assertEqual(self.call(CREATE, cmd, "p1")[0], 409)
        self.assertEqual(self.app.checkpoint(), checkpoint)
        self.publish(body(date="Mon", note="mine"), self.head)
        plan, cmd = self.command()
        self.assertEqual(plan["state"], "already_current")
        self.assertEqual(plan["changes"], {"date": "both", "note": "both"})
        self.assertEqual(self.call(CREATE, cmd, "p1")[0], 409)
        self.assertEqual(self.app.checkpoint(), checkpoint + 3)

    def test_formal_field_changed_then_returned_to_base_requires_attention(self):
        self.split(other=body(date="Sun", note="red"))
        restored = self.publish(body(date="Fri", note="red"), self.head)
        plan, cmd = self.command()
        self.assertEqual(plan["state"], "conflict")
        self.assertEqual(plan["changes"]["date"], "changed_back")
        self.assertEqual(self.call(CREATE, cmd, "p1")[0], 409)
        self.app.publish("p0", self.d, self.base, restored, self.nonce(), restore=True)
        self.assertEqual(self.call(PLAN, self.query, "p1")[0], 409)
        self.publish(body(date="Fri", note="new"), self.app.version("p0", self.d)["id"])
        self.assertEqual(self.call(PLAN, self.query, "p1")[0], 409)

    def test_compatible_history_and_changed_head_even_when_bytes_recur(self):
        self.split()
        plan, cmd = self.command()
        v = self.publish(body(date="Fri", note="green"), self.head)
        self.publish(body(date="Fri", note="blue"), v)
        self.assertEqual(self.call(CREATE, cmd, "p1")[0], 409)
        newer, fresh = self.command()
        self.assertNotEqual(plan["pin"], newer["pin"])
        self.assertEqual(newer["state"], "ready")
        self.assertEqual(self.call(CREATE, fresh, "p1")[0], 200)

    def test_no_lookthrough_other_drafts_or_reauthorizing_old_plan(self):
        self.split()
        _, cmd = self.command()
        self.assertEqual(self.call(PLAN, self.query, "p0")[0], 404)
        self.assertEqual(self.call(CREATE, cmd, "p0")[0], 404)
        self.assertEqual(self.call(PLAN, self.query, "p2")[0], 404)
        self.assertEqual(
            self.call(PLAN, dict(self.query, base=self.base), "p1")[0], 400
        )
        self.assertEqual(self.call(CREATE, dict(cmd, fields={}), "p1")[0], 400)
        self.assertEqual(self.call(CREATE, dict(cmd, pin="x"), "p1")[0], 400)
        self.assertEqual(self.call(CREATE, dict(cmd, pin="0" * 64), "p1")[0], 409)
        for scope in ACTIONS:
            with self.subTest(scope=scope):
                self.right("p:p1", scope, active=False)
                self.assertEqual(self.call(PLAN, self.query, "p1")[0], 404)
                self.assertEqual(self.call(CREATE, cmd, "p1")[0], 404)
                self.right("p:p1", scope)
                self.assertEqual(self.call(CREATE, cmd, "p1")[0], 409)
                _, cmd = self.command()
        self.assertEqual(self.call(CREATE, cmd, "p1")[0], 200)
        self.right("p:p1", "history", active=False)
        self.assertEqual(self.call(CREATE, cmd, "p1")[0], 404)

    def test_only_real_old_siblings_in_one_document(self):
        initial = self.submit(None, body(date="Thu"))
        self.split()
        fresh = self.submit(self.head, body(date="Sat", note="x"))
        other = self.app.create("p1", "one", "unrelated", self.nonce())["doc"]
        for doc, draft in (
            (self.d, initial),
            (self.d, fresh),
            (self.d, self.head),
            (other, self.draft),
        ):
            with self.subTest(doc=doc, draft=draft):
                self.assertIn(
                    self.call(PLAN, dict(doc=doc, draft=draft), "p1")[0], (404, 409)
                )
        for origin in ("merge:", "workspace:merge:"):
            with self.assertRaises(Rejected):
                self.app.draft(
                    "p1",
                    self.d,
                    io.BytesIO(b"x"),
                    self.head,
                    origin + self.draft,
                    self.nonce(),
                )

    def test_no_inference_about_fields_or_formats_even_in_the_middle(self):
        self.split()
        for malformed in (
            body(record="OTHER", date="Fri", note="green"),
            body(date="Fri"),
            b'{"format":"prytaneia.record.v1","id":"ORD-7","fields":{"date":"A","date":"B","note":"x"}}',
            body(date=1, note="new"),
            body(date="x", note=["a"]),
            b"\xff",
            b"%PDF",
        ):
            fresh = self.submit(self.head, malformed)
            self.head = self.publish(body(date="Fri", note="ok"), self.head)
            self.assertEqual(
                self.call(PLAN, dict(doc=self.d, draft=fresh), "p1")[0], 409
            )
        middle = self.publish(body(other="different"), self.head)
        self.publish(body(date="Fri", note="ok"), middle)
        self.assertEqual(self.call(PLAN, self.query, "p1")[0], 409)

    def test_merged_byte_bound_and_overlarge_input(self):
        fields = {"f" + str(n): "a" for n in range(12)}
        base = self.publish(body(**fields))
        left = {k: "字" * 2000 if int(k[1:]) < 6 else v for k, v in fields.items()}
        right = {k: "字" * 2000 if int(k[1:]) >= 6 else v for k, v in fields.items()}
        drafts = [self.submit(base, raw) for raw in (body(**left), b"x" * 65537)]
        self.publish(body(**right), base)
        for draft in drafts:
            self.assertEqual(
                self.call(PLAN, dict(doc=self.d, draft=draft), "p1")[0], 413
            )

    def test_corrupt_inputs_fail_without_drafting(self):
        self.split()
        _, cmd = self.command()
        checkpoint = self.app.checkpoint()
        for v in (self.base, self.draft, self.head):
            path = self.app.store.path(self.app.version("p0", self.d, v)["blob"])
            original = path.read_bytes()
            try:
                path.write_bytes(b"x" * len(original))
                self.assertEqual(self.call(PLAN, self.query, "p1")[0], 503)
                self.assertEqual(self.call(CREATE, cmd, "p1")[0], 503)
            finally:
                path.write_bytes(original)
        self.assertEqual(self.app.checkpoint(), checkpoint)

    def test_manual_workspace_preserves_origin_and_bound_draft_cannot_escape(self):
        a = self.app
        base = self.publish(body(date="Fri", note="base"))
        task = a.watch("p0", self.d, "report", "latest", None, [], 120, 12, "w")["task"]
        self.wait(task)
        branches = []
        for source in (None, task):
            item = a.workspace_put(
                "p0", "private", body(date="Tue", note="base"), 60, self.nonce(), source
            )["item"]
            branches.append(
                a.workspace_draft("p0", item, self.d, base, self.nonce())["draft"]
            )
            a.workspace_clear("p0", item, self.nonce())
        self.publish(body(date="Fri", note="next"), base)
        manual, derived = branches
        self.assertIn(self.call(PLAN, dict(doc=self.d, draft=derived))[0], (404, 409))
        query = dict(doc=self.d, draft=manual)
        status, plan = self.call(PLAN, query)
        self.assertEqual(status, 200)
        code, result = self.call(
            CREATE, dict(query, pin=plan["pin"], nonce=self.nonce())
        )
        self.assertEqual(code, 200)
        row = a.version("p0", self.d, result["draft"])
        self.assertEqual(row["source"], "workspace:merge:" + manual)
        self.assertEqual(
            tuple(
                a.one(
                    "SELECT task,source_signature FROM draft_basis WHERE draft=?",
                    (row["id"],),
                )
            ),
            (None, None),
        )
        self.assertEqual(a.read("p0", self.d, row["id"]), body(date="Tue", note="next"))

    def test_concurrent_identical_confirmations_create_one_candidate(self):
        self.split()
        _, cmd = self.command()
        start = self.app.checkpoint()
        barrier = threading.Barrier(5)

        def worker(_):
            barrier.wait(4)
            return self.call(CREATE, cmd, "p1")

        with ThreadPoolExecutor(5) as pool:
            result = list(pool.map(worker, range(5)))
        self.assertEqual([result[0]] * 5, result)
        self.assertEqual(result[0][0], 200)
        self.assertEqual(self.call(CREATE, dict(cmd, nonce=self.nonce()), "p1")[0], 409)
        self.assertEqual(self.call(CREATE, dict(cmd, pin="f" * 64), "p1")[0], 409)
        self.assertEqual(self.app.checkpoint(), start + 1)

    def test_grant_removed_during_staging_no_orphan_or_candidate(self):
        self.split()
        _, cmd = self.command()
        files = set(self.app.store.objects.iterdir())
        installed, go = threading.Event(), threading.Event()

        def hold(point):
            if point == "install":
                installed.set()
                if not go.wait(4):
                    raise AssertionError("staging blocked concurrent permission check")

        with patch.object(self.app.store, "fault", hold), ThreadPoolExecutor(1) as pool:
            out = pool.submit(self.call, CREATE, cmd, "p1")
            try:
                self.assertTrue(installed.wait(3))
                self.right("p:p1", "read", active=False)
            finally:
                go.set()
            self.assertEqual(out.result(4)[0], 404)
        self.assertEqual(files, set(self.app.store.objects.iterdir()))
        self.assertFalse(self.app.one("SELECT 1 FROM receipts WHERE op=?", (CREATE,)))

    def test_commit_cutoff_and_recovery_after_lost_confirmation(self):
        self.split()
        a = self.app
        self.right("p:p1", "edit", expires=self.now[0] + 2)
        _, cmd = self.command()
        before = a.checkpoint()

        def expire(point):
            if point == "before_commit":
                self.now[0] += 2

        with patch.object(a, "fault", expire):
            self.assertIn(self.call(CREATE, cmd, "p1")[0], (404, 409))
        self.assertEqual(a.checkpoint(), before)
        self.right("p:p1", "edit")
        _, cmd = self.command()

        def lost(_pos):
            self.server.before_chunk = None
            self.right("p:p1", "edit", active=False)

        self.server.before_chunk = lost
        with self.assertRaises(IncompleteRead) as error:
            self.call(CREATE, cmd, "p1")
        self.assertFalse(error.exception.partial)
        self.assertEqual(self.call(CREATE, cmd, "p1")[0], 404)
        self.right("p:p1", "edit")
        code, result = self.call(CREATE, cmd, "p1")
        self.assertEqual(code, 200)
        self.assertEqual(
            result,
            json.loads(a.one("SELECT reply FROM receipts WHERE op=?", (CREATE,))[0]),
        )
        self.assertEqual(
            a.one("SELECT count(*) FROM versions WHERE source LIKE 'merge:%'")[0], 1
        )

    def test_response_guard_accepts_only_unrelated_changes(self):
        self.split()

        def unrelated(_pos):
            self.server.before_chunk = None
            self.app.workspace_put("p4", "not visible", b"test", 300, self.nonce())

        self.server.before_chunk = unrelated
        self.command()

        def relevant(_pos):
            self.server.before_chunk = None
            self.publish(body(date="Mon", note="blue"), self.head)

        self.server.before_chunk = relevant
        with self.assertRaises(IncompleteRead) as error:
            self.call(PLAN, self.query, "p1")
        self.assertFalse(error.exception.partial)

    def test_a_second_session_cannot_receive_an_outdated_ready_plan(self):
        self.split()
        _, cmd = self.command()

        def concurrent_confirmation(_pos):
            self.server.before_chunk = None
            self.assertEqual(self.call(CREATE, cmd, "p1")[0], 200)

        self.server.before_chunk = concurrent_confirmation
        with self.assertRaises(IncompleteRead) as error:
            self.call(PLAN, self.query, "p1")
        self.assertFalse(error.exception.partial)
        current, _ = self.command()
        self.assertEqual(current["state"], "already_submitted")

    def test_only_32_recent_publications_are_eligible(self):
        self.split()
        head = self.head
        for i in range(31):
            head = self.publish(body(date="Fri", note=f"edition {i}"), head)
        self.assertEqual(self.command()[0]["state"], "ready")
        self.publish(body(date="Fri", note="one too many"), head)
        self.assertEqual(self.call(PLAN, self.query, "p1")[0], 409)

    def test_new_publication_during_comparison_invalidates_confirmation(self):
        import office_merge

        self.split()
        _, cmd = self.command()
        read = office_merge._read

        def interleave(*args):
            out = read(*args)
            self.publish(body(date="Sat", note="white"), self.head)
            return out

        with patch.object(office_merge, "_read", interleave):
            self.assertEqual(self.call(CREATE, cmd, "p1")[0], 409)
        self.assertEqual(self.app.read("p1", self.d), body(date="Sat", note="white"))
        self.assertEqual(self.command()[0]["state"], "conflict")
        self.assertIsNone(self.app.one("SELECT 1 FROM receipts WHERE op=?", (CREATE,)))

    def test_exact_multilingual_values_are_never_normalized(self):
        base = self.publish(body(name="Café", note="中文\nはじめ"))
        mine = self.submit(base, body(name="Cafe\u0301", note="中文\nはじめ"))
        self.publish(body(name="Café ", note="中文\nはじめ"), base)
        status, plan = self.call(PLAN, dict(doc=self.d, draft=mine), "p1")
        self.assertEqual(status, 200)
        self.assertEqual(plan["changes"], {"name": "conflict"})

    def test_crash_before_and_after_real_sqlite_commit_recovers_once(self):
        self.split()
        _, cmd = self.command()
        self.app.stop()
        self.app = None
        child = """
import json, os, sys
import office_merge
from office_authority import Office
root, stage, command = sys.argv[1:]
a = Office(root, clock=lambda: 1000, workers=0)
def stop(point):
    if point == stage:
        os._exit(83)
a.fault = stop
office_merge.create(a, "p1", **json.loads(command))
"""
        for stage, committed in [("before_commit", 0), ("after_commit", 1)]:
            result = subprocess.run(
                [
                    sys.executable,
                    "-SB",
                    "-c",
                    child,
                    str(self.root),
                    stage,
                    encode(cmd),
                ],
                cwd=Path(__file__).resolve().parent,
                timeout=15,
                check=False,
            )
            self.assertEqual(result.returncode, 83)
            self.app = a = self.make()
            self.assertEqual(a.one("PRAGMA integrity_check")[0], "ok")
            self.assertEqual(
                a.one("SELECT count(*) FROM receipts WHERE op=?", (CREATE,))[0],
                committed,
            )
            self.assertEqual(
                a.one("SELECT count(*) FROM versions WHERE source LIKE 'merge:%'")[0],
                committed,
            )
            self.assertEqual(a.version("p0", self.d)["id"], self.head)
            if not committed:
                with patch("office_files.time.time", return_value=10**11):
                    self.assertEqual(a.collect_orphans(60), 1)
                self.app.stop()
                self.app = None
        self.server.app = self.app
        code, data = self.call(CREATE, cmd, "p1")
        self.assertEqual(code, 200)
        self.assertEqual(
            self.app.read("p1", self.d, data["draft"]), body(date="Mon", note="blue")
        )
        self.assertEqual(
            self.app.one("SELECT count(*) FROM versions WHERE source LIKE 'merge:%'")[
                0
            ],
            1,
        )


class ManagedMerge(CoordinationFixture):
    def test_merged_offer_requires_its_own_release_and_current_external_evidence(self):
        a, doc = self.app, self.dest
        for right in ("history", "discover"):
            a.rule("lead", doc, "p:editor", right, True, None, self.nonce())
        basis = self.ready()

        def submit(parent, date, note):
            raw = body(date=date, note=note)
            item = a.workspace_put("editor", "private", raw, 120, self.nonce())["item"]
            return a.workspace_draft("editor", item, doc, parent, self.nonce())["draft"]

        def approve(draft):
            a.review("lead", doc, draft, self.nonce(), basis=basis)

        first = submit(None, "Fri", "inner")
        approve(first)
        base = a.publish("lead", doc, first, None, self.nonce())["version"]
        draft = submit(base, "Mon", "inner")
        approve(draft)
        sibling = submit(base, "Fri", "outer")
        approve(sibling)
        head = a.publish("lead", doc, sibling, base, self.nonce())["version"]
        query = dict(doc=doc, draft=draft)
        code, plan = self.call(PLAN, query, "editor")
        self.assertEqual(code, 200, plan)
        code, reply = self.call(
            CREATE, dict(query, nonce=self.nonce(), pin=plan["pin"]), "editor"
        )
        self.assertEqual(code, 200, reply)
        new = reply["draft"]
        self.assertEqual(
            a.release_branches("lead", doc, head)["items"],
            [dict(draft=new, mine=False, state="unreviewed")],
        )
        self.assertFalse(a.one("SELECT 1 FROM review_evidence WHERE draft=?", (new,)))
        invitation = a.invite_review(
            "editor", doc, new, "lead", basis, self.now[0] + 20, self.nonce()
        )
        self.assertIn("assignment", invitation)
        with self.assertRaises(Rejected):
            a.review("lead", doc, new, self.nonce())
        approve(new)
        self.correct()
        with self.assertRaises(Rejected):
            a.publish("lead", doc, new, head, self.nonce())
        self.assertEqual(a.version("lead", doc)["id"], head)
