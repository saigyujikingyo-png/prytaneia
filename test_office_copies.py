"""Employee-private notes, stale copies, independent review and hidden references."""

import concurrent.futures
from hashlib import sha256
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from central import Rejected
from office_copy_schema import check
from office_copies import suggest
from office_storage import filehash
from qa_team_check import rehearse
from qa_team_vault import vault
from test_team_vault import connected
from test_team_office import action, collect, source


def private(title, version, value, previous=None, reason=None, project="lib-jb"):
    intent = collect(
        title, value, doc=version["doc"], parent=version["version"], project=project
    )
    intent.update(kind="personal", previous=previous, reason=reason)
    return intent


def proposal(state):
    return collect(
        state["title"],
        dict(copy=state["item"], digest=state["digest"]),
        doc=state["doc"],
        parent=state["head"],
        project=state["company"],
        category=state["category"],
    )


def save(c, actor, *args):
    req = c.prepare(actor, private(*args))
    result = c.request(actor, req)
    assert result["state"] == "confirmed"
    return result["copy"]


def get(c, actor, item, status=200):
    return c.request(actor, dict(op="personal.view", item=item), status)


def publish(c, entry):
    c.apply("planner", action("review", entry))
    return c.apply("planner", action("publish", entry))


def update(c, v, title, text):
    entry = c.apply("clerk", collect(title, text, doc=v["doc"], parent=v["version"]))
    return publish(c, entry)


class EmployeeFiles(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "vault"

    def test_concurrent_work_is_private_until_accepted(self):
        title = "合成包装说明"
        with vault(self.root, backup_to=self.root.parent / "backup") as f:
            c = connected(f)
            start = c.publish("交货日：周一\n包装：纸箱\n", title)
            first = private(title, start, "交货日：周一\n包装：托盘\n")
            cmd = c.prepare("qa", first)
            second = c.prepare("qa", first)
            with concurrent.futures.ThreadPoolExecutor(4) as pool:
                results = list(pool.map(lambda _: c.request("qa", cmd), range(4)))
            self.assertTrue(all(i == results[0] for i in results))
            item = results[0]["copy"]
            c.request("qa", second, 409)
            self.assertEqual(len(c.home("qa")["library"]["mine"]), 1)
            for user in ("viewer", "clerk", "planner", "lead", "editor", "engineer"):
                get(c, user, item, 404)
                self.assertEqual(c.home(user)["library"]["mine"], [])
            with self.assertRaises(Rejected):
                f.a.workspace_get("qa", item)
            self.assertFalse(any(t["id"] == item for t in f.a.workspace("qa")))
            self.assertFalse(c.home("qa")["library"]["inbox"])
            my = get(c, "qa", item)
            self.assertFalse(my["behind"])
            request = c.prepare("qa", proposal(my))
            current = update(c, start, title, "交货日：周二\n包装：纸箱\n")
            c.request("qa", request, 409)
            c.plan("qa", proposal(my), 409)
            check(f.a.db)
        pin = filehash(self.root.parent / "backup" / "manifest.json")
        restored = rehearse(self.root.parent / "backup", pin)
        self.assertTrue(restored["fenced"])
        with vault(self.root, resume=True) as f:
            c = connected(f)
            self.assertEqual(
                c.request("qa", dict(op="receipt", pin=cmd["pin"], id=cmd["id"])),
                results[0],
            )
            compared = get(c, "qa", item)
            self.assertTrue(compared["behind"])
            self.assertEqual(compared["starting"]["version"], start["version"])
            self.assertEqual(compared["current"]["version"], current["version"])
            merged = "交货日：周二\n包装：托盘\n"
            self.assertEqual(
                compared["comparison"],
                dict(fields={"交货日": "current", "包装": "draft"}, suggestion=merged),
            )
            c.plan("qa", private(title, current, merged, item), 400)
            note = "按新交货日，沿用托盘"
            latest = save(c, "qa", title, current, merged, item, note)
            get(c, "qa", item, 404)
            get(c, "planner", latest, 404)
            ready = get(c, "qa", latest)
            self.assertFalse(ready["behind"])
            c.plan("clerk", proposal(ready), 404)
            c.plan("qa", proposal(dict(ready, digest="0" * 64)), 409)
            command = c.prepare("qa", proposal(ready))
            draft = c.request("qa", command)["entries"][0]
            self.assertEqual(c.request("qa", command)["entries"][0], draft)
            self.assertFalse(c.home("qa")["library"]["mine"])
            get(c, "qa", latest, 404)
            c.request(
                "viewer",
                dict(op="view", **{k: draft[k] for k in ("doc", "version")}),
                404,
            )
            self.assertEqual(
                c.home("viewer")["library"]["entries"][0]["version"], current["version"]
            )
            details = c.request(
                "planner", dict(op="view", doc=draft["doc"], version=draft["version"])
            )
            self.assertEqual(details["entry"]["resolution"], note)
            self.assertEqual(details["text"], merged)
            self.assertNotIn(item, str(details))
            c.plan("qa", action("review", draft), 409)
            final = publish(c, draft)
            self.assertEqual(
                c.request("viewer", dict(op="view", **final))["text"], merged
            )
            self.assertNotIn(
                "resolution", c.request("viewer", dict(op="view", **final))["entry"]
            )
            self.assertEqual(f.a.one("SELECT count(*) FROM copy_submissions")[0], 1)
            check(f.a.db)
            with self.assertRaises(sqlite3.IntegrityError):
                with f.a.tx():
                    f.a.db.execute("UPDATE copy_edits SET reason='rewritten'")
        with vault(self.root, resume=True) as f:
            self.assertEqual(
                connected(f).home("viewer")["library"]["entries"][0]["version"],
                final["version"],
            )

    def test_matching_field_conflict_and_change_back(self):
        title = "需人工确认"
        with vault(self.root) as f:
            c = connected(f)
            v = c.publish("日期：周一", title)
            key = save(c, "qa", title, v, "日期：周五")
            new = update(c, v, title, "日期：周二")
            conflict = get(c, "qa", key)
            self.assertEqual(
                conflict["comparison"],
                {"fields": {"日期": "conflict"}, "suggestion": None},
            )
            c.plan("qa", proposal(conflict), 409)
            accepted = c.prepare(
                "qa", private(title, new, "日期：周三", key, "沟通后确定周三")
            )
            again = update(c, new, title, "日期：周一")
            c.request("qa", accepted, 409)
            c.plan("qa", private(title, new, "日期：周三", key, "沟通后确定周三"), 409)
            reminder = get(c, "qa", key)
            self.assertEqual(
                reminder["comparison"],
                {"fields": {"日期": "changed_back"}, "suggestion": None},
            )
            self.assertEqual(reminder["text"], "日期：周五")
            saved = save(c, "qa", title, again, "日期：周三", key, "业务已重新核实")
            self.assertEqual(get(c, "qa", saved)["note"], "业务已重新核实")

    def test_existing_submitted_draft_after_publication(self):
        with vault(self.root) as f:
            c = connected(f)
            start = c.publish("合成原稿", "文档")
            old = c.apply(
                "qa",
                collect(
                    "文档", "之前送审的改动", doc=start["doc"], parent=start["version"]
                ),
            )
            body = dict(draft=old["version"])
            c.plan("qa", private("文档", start, body), 409)
            update(c, start, "文档", "另一个人已经改过")
            c.plan("clerk", private("文档", start, body), 404)
            copied = save(c, "qa", "文档", start, body)
            row = get(c, "qa", copied)
            self.assertEqual(row["text"], "之前送审的改动")
            self.assertIsNone(row["comparison"])
            self.assertTrue(row["behind"])
            c.plan("planner", action("publish", old), 409)

    def test_binary_no_inference_and_role_guards(self):
        with vault(self.root) as f:
            c = connected(f)
            initial = c.publish(source(b"A", "review.pdf"), "合同")
            data = source(b"B", "review.pdf")
            for actor in ("viewer", "planner", "editor", "bookkeeper"):
                c.plan(actor, private("合同", initial, data), 404)
            c.plan("qa", private("合同", initial, "different format"), 400)
            key = save(c, "qa", "合同", initial, data)
            update(c, initial, "合同", source(b"C", "review.pdf"))
            entry = get(c, "qa", key)
            for k in ("text", "comparison"):
                self.assertIsNone(entry[k])
            self.assertEqual(entry["digest"], sha256(b"B").hexdigest())
            self.assertNotEqual(entry["starting"]["digest"], entry["current"]["digest"])
            with f.a.tx():
                f.a.db.execute(
                    "UPDATE docs SET epoch=epoch+1 WHERE id=?", (initial["doc"],)
                )
            get(c, "qa", key, 404)
            self.assertEqual(c.home("qa")["library"]["mine"], [])

    def test_end_only_own_copy_releases_quota_once(self):
        from unittest.mock import patch
        from office_tools import MAX_WORKSPACE

        with vault(self.root) as f:
            c = connected(f)
            title = "合成资料"
            published = c.publish("初始内容", title)
            starting = f.a._workspace_available("qa")
            first = save(c, "qa", title, published, "私人材料")
            original = get(c, "qa", first)

            def finish(r):
                return dict(
                    kind="end_edit",
                    **{k: r[k] for k in ("doc", "head", "item", "digest")},
                )

            intent = finish(original)
            for actor in ("planner", "clerk", "viewer", "editor"):
                c.plan(actor, intent, 404)
            with self.assertRaises(Rejected):
                f.a.workspace_clear("qa", first, "no-implicit-loss")
            c.plan("qa", dict(intent, digest="0" * 64), 409)
            pending = c.prepare("qa", intent)
            other = save(c, "clerk", title, published, "另一人的工作")
            # Quota permits one private payload, but not two simultaneously.
            with patch(
                "office_tools.MAX_WORKSPACE",
                MAX_WORKSPACE - f.a._workspace_available("qa"),
            ):
                self.assertEqual(f.a._workspace_available("qa"), 0)
                next_item = save(c, "qa", title, published, "私人新版", first)
                self.assertEqual(f.a._workspace_available("qa"), 0)
            get(c, "qa", first, 404)
            c.request("qa", pending, 404)
            latest = get(c, "qa", next_item)
            to_submit = c.prepare("qa", proposal(latest))
            command = c.prepare("qa", finish(latest))
            with concurrent.futures.ThreadPoolExecutor(3) as workers:
                results = list(
                    workers.map(lambda _: c.request("qa", command), range(3))
                )
            self.assertEqual(results, [results[0]] * 3)
            self.assertEqual(results[0]["kind"], "end_edit")
            c.request("qa", to_submit, 404)
            self.assertEqual(f.a._workspace_available("qa"), starting)
            self.assertEqual(c.home("qa")["library"]["mine"], [])
            self.assertEqual(get(c, "clerk", other)["text"], "另一人的工作")
            self.assertEqual(
                c.request("viewer", dict(op="view", **published))["text"], "初始内容"
            )
            self.assertEqual(f.a.one("SELECT count(*) FROM copy_ends")[0], 1)
            check(f.a.db)
            with self.assertRaises(ValueError):
                with f.a.tx():
                    f.a.db.execute("DELETE FROM workspaces WHERE id=?", (other,))
                    check(f.a.db)
            self.assertEqual(get(c, "clerk", other)["text"], "另一人的工作")
        with vault(self.root, resume=True) as f:
            c = connected(f)
            self.assertEqual(
                c.request(
                    "qa", dict(op="receipt", pin=command["pin"], id=command["id"])
                ),
                results[0],
            )
            self.assertEqual(f.a.one("SELECT count(*) FROM copy_submissions")[0], 0)
            save(c, "qa", title, published, "重新开始")

    def test_private_expiry_preserves_audit_and_removes_old_entry(self):
        from unittest.mock import patch
        from office_copies import mine

        with vault(self.root) as f:
            c = connected(f)
            start = c.publish("初稿", "说明")
            key = save(c, "qa", "说明", start, "新稿")
            view = get(c, "qa", key)
            with patch.object(f.a, "now", return_value=view["expires"] + 1):
                self.assertEqual(mine(f.a, "qa"), [])
                self.assertGreater(f.a.clean_workspace(), 0)
                check(f.a.db)
            self.assertEqual(f.a.one("SELECT count(*) FROM copy_edits")[0], 1)
            self.assertEqual(
                c.request("viewer", dict(op="view", **start))["text"], "初稿"
            )

    def test_public_card_from_private_reference_needs_fresh_authorization(self):
        from central import encode
        from office_public import sample, snapshot

        with vault(self.root) as f:
            c = connected(f)
            first = c.publish(encode(sample()), "品类卡", category="public")
            c.apply("planner", action("release", first))
            self.assertEqual(len(snapshot(f.a)["rows"]), 1)

            def prep(value, previous=None):
                return dict(
                    private("品类卡", first, value, previous), category="public"
                )

            bad = c.request("qa", c.prepare("qa", prep("不是公开模板")))["copy"]
            c.plan("qa", proposal(get(c, "qa", bad)), 400)
            second = c.request(
                "qa", c.prepare("qa", prep(encode(sample("SYN-Z88")), bad))
            )["copy"]
            draft = c.apply("qa", proposal(get(c, "qa", second)))
            self.assertEqual(snapshot(f.a)["rows"][0]["grade"], "SYN-M01")
            new = publish(c, draft)
            self.assertEqual(snapshot(f.a)["rows"], [])
            c.apply("planner", action("release", new))
            self.assertEqual(snapshot(f.a)["rows"][0]["grade"], "SYN-Z88")
            check(f.a.db)

    def test_flat_comparison_is_conservative(self):
        for samples in (
            ["abc\n", "def\n", "hello"],
            ["a:x", "a:y", "b:x"],
            ["a:x\na:y", "a:b\na:a", "a:x\na:y"],
            ["", "x", "y"],
            ["A:x\na:y", "A:x\na:a", "A:z\na:y"],
        ):
            self.assertIsNone(suggest(samples))
        self.assertEqual(
            suggest(["a:x\nb:y", "a:0\nb:y", "a:x\nb:3"])["suggestion"], "a:0\nb:3"
        )
        self.assertEqual(suggest(["a:x", "a:y", "a:y"])["fields"], {"a": "both"})

    def test_assignments_across_pages(self):
        from office_library import commit, preview
        from uuid import uuid4

        with vault(self.root) as f:
            c = connected(f)
            title = "靠后的变更"
            first = c.publish("起点", title)
            old = c.apply(
                "qa", collect(title, "甲稿", doc=first["doc"], parent=first["version"])
            )
            update(c, first, title, "乙稿")
            for i in range(121):
                value = collect(f"资料 {i}", f"原件 {i}")
                p = preview(f.a, None, "qa", "private", value)
                commit(f.a, None, "qa", "private", uuid4().hex, p["pin"], value)
            self.assertTrue(c.home("qa")["library"]["more"])
            cmd = dict(
                op="library", before=None, query="", category="", state="attention"
            )
            work = c.request("qa", cmd)
            self.assertEqual([r["version"] for r in work["entries"]], [old["version"]])
            review = c.request("planner", cmd)
            self.assertEqual(len(review["entries"]), 120)
            older = c.request("planner", dict(cmd, before=review["next"]))
            self.assertEqual(len(older["entries"]), 1)
            self.assertFalse(c.request("viewer", cmd)["entries"])
            self.assertFalse(c.request("lead", cmd)["entries"])

    def test_scalar_and_binary_drafts_cannot_bypass_review(self):
        with vault(self.root) as f:
            c = connected(f)
            main = c.publish("甲", "规格说明")
            item = save(c, "qa", "规格说明", main, "乙")
            proposed = proposal(get(c, "qa", item))
            c.plan("qa", dict(proposed, project="lib-prk"), 404)
            c.plan("qa", dict(proposed, category="process"), 409)
            c.plan("viewer", dict(proposed, kind="deposit"), 403)
            before = c.prepare("qa", proposed)
            again = save(c, "qa", "规格说明", main, "丙", item)
            c.request("qa", before, 404)
            self.assertEqual(get(c, "qa", again)["text"], "丙")
            c.plan(
                "planner",
                dict(proposed, kind="personal", previous=None, reason=None),
                404,
            )
            self.assertEqual(len(c.home("viewer")["library"]["entries"]), 1)
            self.assertFalse(c.home("planner")["library"]["mine"])
            check(f.a.db)
