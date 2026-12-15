"""The employee desk must confirm an exact mapping and can never publish a batch."""

import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
from unittest.mock import patch

from central import Rejected, encode
from office_storage import MAX_INLINE
from test_prytaneia_sessions import HttpFixture


class Drafts(HttpFixture):
    def item(self, name, body, *, actor="p0", task=None, ttl=600):
        return self.app.workspace_put(actor, name, body, ttl, self.nonce(), task)[
            "item"
        ]

    def document(self, name):
        return self.app.create("p0", "one", name, self.nonce())["doc"]

    def pair(self):
        return [
            {"item": self.item(name, data), "doc": doc, "parent": None}
            for name, data, doc in [
                ("预算一", b"123", self.d),
                ("提单", b"456", self.document("Shipping")),
            ]
        ]

    def plan(self, entries, user="p0"):
        code, plan = self.call("space.drafts.plan", {"entries": entries}, user)
        self.assertEqual(code, 200, plan)
        return {"entries": entries, "pin": plan["pin"], "nonce": self.nonce()}, plan

    def reject(self, cmd, user="p0", op="space.drafts.create"):
        self.assertIn(self.call(op, cmd, user)[0], (400, 401, 403, 404, 409))

    def no_output(self):
        self.assertFalse(self.app.one("SELECT 1 FROM versions"))
        self.assertFalse(
            self.app.one("SELECT 1 FROM receipts WHERE op='space.drafts.create'")
        )
        self.assertEqual(self.app.store.used(), 0)
        self.assertFalse(list(self.app.store.staging.iterdir()))

    def test_change_one_exact_duplicate_skip_no_branch_or_publication(self):
        a = self.app
        parent = self.publish(b"private bytes")
        second = self.document("Logistics")
        first = self.item("合同 v2", b"private bytes")
        changed = self.item("发货", b"nonpublic")
        items = [
            {"item": first, "doc": self.d, "parent": parent},
            {"item": changed, "doc": second, "parent": None},
        ]
        anchor = a.checkpoint()
        command, plan = self.plan(items)
        self.assertEqual(
            [r["action"] for r in plan["entries"]], ["skip_identical", "draft"]
        )
        self.assertEqual(a.checkpoint(), anchor)
        self.assertNotIn("private bytes", encode(plan))
        self.assertNotIn("nonpublic", encode(plan))
        self.assertEqual(plan["entries"][0]["document"], "Budget")
        code, out = self.call("space.drafts.create", command)
        self.assertEqual(code, 200, out)
        self.assertIsNone(out["entries"][0]["draft"])
        self.assertEqual(a.checkpoint() - anchor, 1)
        draft = out["entries"][1]["draft"]
        self.assertEqual(a.read("p0", second, draft), b"nonpublic")
        self.assertEqual(
            a.version("p0", second, draft)["source"], "workspace:" + changed
        )
        self.assertEqual(a.version("p0", self.d)["id"], parent)
        self.assertIsNone(a.one("SELECT head FROM docs WHERE id=?", (second,))[0])
        self.assertFalse(a.one("SELECT 1 FROM reviews WHERE draft=?", (draft,)))
        self.assertEqual(self.call("space.drafts.create", command), (code, out))
        self.assertEqual(a.checkpoint() - anchor, 1)
        self.assertEqual(len(a.workspace("p0")), 2)
        other, _ = self.plan(items[1:])
        self.reject({**other, "nonce": command["nonce"]})
        self.assertEqual(a.checkpoint() - anchor, 1)

    def test_noop_and_tamper_true_body_verification(self):
        v = self.publish(b"one")
        p = [{"item": self.item("A", b"one"), "doc": self.d, "parent": v}]
        command, plan = self.plan(p)
        start = self.app.checkpoint()
        self.assertEqual(self.call("space.drafts.create", command)[0], 200)
        self.assertEqual(self.app.checkpoint(), start)
        self.assertEqual(plan["entries"][0]["action"], "skip_identical")
        (path,) = self.app.store.objects.iterdir()
        path.write_bytes(b"two")
        self.assertEqual(self.call("space.drafts.plan", {"entries": p})[0], 503)
        self.assertEqual(
            self.call("space.drafts.create", {**command, "nonce": "other"})[0], 503
        )
        self.assertEqual(self.app.checkpoint(), start)

    def test_malformed_or_ambiguous_operations_are_rejected_before_writing(self):
        items = self.pair()
        one, two = items
        command, _ = self.plan(items)
        for invalid in (
            [],
            [one] * 101,
            None,
            [True],
            [{"item": one["item"], "doc": self.d}],
            [{**one, "actor": "p1"}],
            [{**one, "parent": False}],
            [one, {**two, "item": one["item"]}],
            [one, {**two, "doc": self.d}],
        ):
            with self.subTest(invalid=str(invalid)[:60]):
                self.reject({"entries": invalid}, op="space.drafts.plan")
        self.reject(command, "p1")
        self.reject({**command, "entries": items[::-1]})
        self.reject({**command, "entries": items[:1]})
        self.reject({**command, "pin": "a" * 64})
        self.reject({**command, "pin": False})
        self.reject({**command, "actor": "p1"})
        self.reject({"entries": items, "nonce": "no-plan"})
        self.no_output()

    def test_unrelated_change_accepted_revoke_then_regrant_replans(self):
        selection = self.pair()
        command, _ = self.plan(selection)
        self.document("Unrelated")
        self.assertEqual(self.plan(selection)[0]["pin"], command["pin"])
        self.right("p:p1", "edit")
        self.right("p:p1", "edit", active=False)
        self.reject(command)
        self.no_output()
        fresh, _ = self.plan(selection)
        self.assertNotEqual(command["pin"], fresh["pin"])
        self.assertEqual(self.call("space.drafts.create", fresh)[0], 200)

    def test_comparison_no_right_no_oracle(self):
        v = self.publish(b"x")
        i = self.item("same", b"x", actor="p1")
        entries = [dict(doc=self.d, item=i, parent=v)]
        self.right("p:p1", "read", "discover", "edit")
        self.reject({"entries": entries}, "p1", "space.drafts.plan")
        self.right("p:p1", "download")
        command, plan = self.plan(entries, "p1")
        self.assertEqual(plan["entries"][0]["action"], "skip_identical")
        self.right("p:p1", "download", active=False)
        self.reject(command, "p1")
        self.right("p:p1", "download")
        self.reject(command, "p1")
        self.reject({"entries": entries}, "p0", "space.drafts.plan")

    def test_two_new_branches_never_replace_a_changed_formal_parent(self):
        items = self.pair()
        command, _ = self.plan(items)
        current = self.publish()
        self.reject(command)
        self.assertEqual(self.app.read("p0", self.d, current), b"12")
        self.assertFalse(
            self.app.one("SELECT 1 FROM versions WHERE doc=?", (items[1]["doc"],))
        )
        self.reject({"entries": items}, op="space.drafts.plan")
        again, _ = self.plan([{**items[0], "parent": current}, items[1]])
        self.assertEqual(self.call("space.drafts.create", again)[0], 200)
        self.assertEqual(self.app.read("p0", self.d), b"12")

    def test_rollback_second_publication_candidate_and_idempotent_retry(self):
        items = self.pair()
        cmd, _ = self.plan(items)
        insert = self.app._insert_draft

        def fail_second(*args):
            value = insert(*args)
            if args[1] == items[1]["doc"]:
                raise Rejected(409, "Stop")
            return value

        with patch.object(self.app, "_insert_draft", fail_second):
            self.reject(cmd)
        self.no_output()
        self.assertFalse(self.app.one("SELECT 1 FROM draft_basis"))
        with ThreadPoolExecutor(2) as pool:
            results = list(
                pool.map(lambda _: self.call("space.drafts.create", cmd), range(2))
            )
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0][0], 200)
        self.assertEqual(self.app.one("SELECT count(*) FROM versions")[0], 2)
        self.assertEqual(self.app.one("SELECT count(*) FROM draft_basis")[0], 2)

    def test_source_cleared_after_first_blob_install_rollback(self):
        items = self.pair()
        command, _ = self.plan(items)
        blocked = threading.Event()
        go = threading.Event()

        def hold(point):
            if point == "install" and not blocked.is_set():
                blocked.set()
                if not go.wait(5):
                    raise AssertionError("writer lock held while waiting for I/O")

        self.app.store.fault = hold
        with ThreadPoolExecutor(1) as pool:
            r = pool.submit(self.call, "space.drafts.create", command)
            try:
                self.assertTrue(blocked.wait(2))
                self.app.workspace_clear("p0", items[0]["item"], self.nonce())
            finally:
                go.set()
            self.assertIn(r.result(4)[0], (404, 409))
        self.no_output()

    def test_task_origin_nontransfer_and_old_evidence_stays_fenced(self):
        v = self.publish()
        task = self.app.watch(
            "p0", self.d, "report", "latest", None, [], 120, 12, "watch"
        )["task"]
        self.wait(task)
        derived = self.item("derived", b"new", task=task)
        elsewhere = self.document("Other")
        self.reject(
            {"entries": [dict(item=derived, doc=elsewhere, parent=None)]},
            op="space.drafts.plan",
        )
        entries = [dict(item=derived, doc=self.d, parent=v)]
        cmd, _ = self.plan(entries)
        code, receipt = self.call("space.drafts.create", cmd)
        self.assertEqual(code, 200)
        draft = receipt["entries"][0]["draft"]
        self.assertEqual(
            self.app.one("SELECT task FROM draft_basis WHERE draft=?", (draft,))[0],
            task,
        )
        self.app.workspace_clear("p0", derived, self.nonce())
        self.assertEqual(self.app.read("p0", self.d, draft), b"new")
        self.publish(b"replacement", v)
        self.assertRaises(Rejected, self.app.read, "p0", self.d, draft)
        self.reject(cmd)

    def test_item_expiry_at_commit_rejects_both(self):
        selection = self.pair()
        command, _ = self.plan(selection)

        def lapse(point):
            if point == "before_commit":
                self.now[0] += 600

        self.app.fault = lapse
        self.reject(command)
        self.no_output()

    def test_large_file_reuses_existing_object_and_preserves_branch(self):
        body = b"z" * (MAX_INLINE + 1)
        i = self.item("清单.pdf", body)
        command, _ = self.plan([dict(item=i, doc=self.d, parent=None)])
        (stored,) = self.app.store.objects.iterdir()
        stat = stored.stat()
        with patch.object(
            self.app.store, "stage", side_effect=AssertionError("duplicate staging")
        ):
            status, result = self.call("space.drafts.create", command)
        self.assertEqual(status, 200)
        self.assertEqual(stored.stat().st_ino, stat.st_ino)
        self.assertEqual(self.app.store.used(), len(body))
        self.app.workspace_clear("p0", i, self.nonce())
        self.assertEqual(
            self.app.read("p0", self.d, result["entries"][0]["draft"]), body
        )

    def test_unrelated_writer_between_commit_and_response_keeps_exact_reply(self):
        command, _ = self.plan(self.pair())

        def other(_pos):
            self.server.before_chunk = None
            self.app.workspace_put("p4", "unrelated", b"a", 100, "elsewhere")

        self.server.before_chunk = other
        status, reply = self.call("space.drafts.create", command)
        self.assertEqual(status, 200)
        self.assertEqual(reply["pin"], command["pin"])
        self.assertEqual(len(reply["entries"]), 2)

    def test_receipt_loses_source_after_commit_cut_off_without_undo_or_replay(self):
        command, _ = self.plan(self.pair())

        def remove(_pos):
            self.server.before_chunk = None
            self.app.workspace_clear("p0", command["entries"][1]["item"], "deleted")

        self.server.before_chunk = remove
        with self.assertRaises(IncompleteRead) as error:
            self.call("space.drafts.create", command)
        self.assertFalse(error.exception.partial)
        self.assertEqual(self.app.one("SELECT count(*) FROM versions")[0], 2)
        self.reject(command)
        self.assertEqual(self.app.one("SELECT count(*) FROM versions")[0], 2)

    def test_plan_fenced_only_for_relevant_mutations(self):
        items = self.pair()

        def unrelated(_pos):
            self.server.before_chunk = None
            self.app.workspace_put("p4", "new", b"b", 60, "note")

        self.server.before_chunk = unrelated
        self.plan(items)

        def relevant(_pos):
            self.server.before_chunk = None
            self.right("p:p1", "read")

        self.server.before_chunk = relevant
        with self.assertRaises(IncompleteRead) as error:
            self.plan(items)
        self.assertFalse(error.exception.partial)
        self.no_output()
