"""Local operator, actual ledger and synthetic office documents. No external connectors."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from central import Rejected, encode
from office_authority import Office
from office_intake import (
    apply_import,
    capacity,
    import_status,
    preview,
    set_capacity,
)
from office_storage import (
    MAX_FILE,
    MAX_INLINE,
    MAX_STORE,
    backup,
    release_restore,
    restore,
)
from office_web import dispatch
from test_alpha_files import Fixture


def digest(plan):
    return hashlib.sha256(encode(plan).encode()).hexdigest()


class Intake(Fixture):
    def make(self):
        return Office(self.root, workers=0, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.folder = self.root.parent / "交接"
        self.folder.mkdir(mode=0o700)
        self.names = ["报价 单（修订）.xlsx", "装箱单.pdf", "Packing List .pdf"]
        self.large = b"1234" * (MAX_INLINE // 4 + 1)
        for name, data in zip(self.names, (b"cny", self.large, self.large)):
            (self.folder / name).write_bytes(data)

    def plan(self, actor="p0", names=None):
        return preview(
            self.app, actor, self.folder, names if names is not None else self.names
        )

    def send(self, result, actor="p0", nonce="shipment"):
        return apply_import(
            self.app, actor, self.folder, result["plan"], result["pin"], nonce
        )

    def status(self, result, actor="p0", nonce="shipment"):
        return import_status(self.app, actor, result["pin"], nonce)

    def empty(self):
        self.assertFalse(self.app.workspace("p0"))
        self.assertFalse(list(self.app.store.objects.iterdir()))
        self.assertFalse(list(self.app.store.staging.iterdir()))
        self.assertEqual(self.app.store.used(), 0)
        self.assertFalse(
            self.app.one("SELECT 1 FROM receipts WHERE op='workspace.import'")
        )

    def test_preview_only_selected_sources_logical_and_unique_capacity(self):
        checkpoint = self.app.checkpoint()
        (self.folder / "unselected").symlink_to(self.root)
        os.mkfifo(self.folder / "fifo")
        original = Path.iterdir

        def checked(path):
            self.assertNotEqual(path, self.folder)
            return original(path)

        with patch.object(Path, "iterdir", checked):
            p = self.plan()
        self.assertEqual(p["pin"], digest(p["plan"]))
        self.assertNotIn(str(self.folder), encode(p))
        self.assertEqual([r["file"] for r in p["plan"]["files"]], self.names)
        s = p["estimate"]
        self.assertEqual(s["duplicates"], [[1, 2]])
        self.assertEqual(s["logical_bytes"], 2 * len(self.large) + 3)
        self.assertEqual(s["inline_bytes"], 3)
        self.assertEqual(s["additional_object_bytes"], len(self.large))
        self.assertEqual(s["reused_object_bytes"], len(self.large))
        self.assertEqual(s["blockers"], [])
        self.assertEqual(self.status(p), {"state": "no_receipt"})
        self.assertEqual(self.app.checkpoint(), checkpoint)
        self.empty()

    def test_two_owners_private_even_if_same_content_then_clear_one(self):
        one = self.plan()
        a = self.send(one)
        two = self.plan("p1")
        self.assertNotEqual(one["pin"], two["pin"])
        self.assertEqual(two["estimate"]["additional_object_bytes"], 0)
        self.assertEqual(two["estimate"]["reused_object_bytes"], 2 * len(self.large))
        b = self.send(two, "p1")
        self.assertTrue(set(a["items"]).isdisjoint(b["items"]))
        self.assertEqual(capacity(self.app)["object_bytes"], len(self.large))
        self.assertEqual(len(list(self.app.store.objects.iterdir())), 1)
        self.assertEqual(
            self.app._workspace_available("p1"), 2 * MAX_FILE - len(self.large) * 2 - 3
        )
        for i in a["items"]:
            self.assertRaises(Rejected, self.app.workspace_get, "p1", i)
            self.app.workspace_clear("p0", i, self.nonce())
        self.assertEqual(self.app.workspace_get("p1", b["items"][1]), self.large)
        self.assertEqual(self.status(one)["progress"][0]["private"], "absent")
        self.assertEqual(self.send(one), a)
        self.assertFalse(self.app.workspace("p0"))
        self.assertFalse(self.app.workspace("p2"))
        self.assertFalse(self.app.one("SELECT 1 FROM versions"))
        self.assertEqual(
            [x["title"] for x in self.app.workspace("p1")], self.names[::-1]
        )
        self.assertFalse(
            any(
                name
                in self.app.one(
                    "SELECT reply FROM receipts WHERE op='workspace.import' AND actor='p1'"
                )[0]
                for name in self.names
            )
        )

    def test_approval_pins_owner_bytes_order_folder_and_ledger(self):
        p = self.plan()
        self.assertRaises(Rejected, self.send, p, "p1")
        self.assertRaises(Rejected, self.send, {**p, "pin": "a" * 64})
        self.assertRaises(
            Rejected,
            self.send,
            {**p, "plan": {**p["plan"], "files": p["plan"]["files"][::-1]}},
        )
        moved = self.folder.with_name("second")
        shutil.copytree(self.folder, moved)
        self.assertRaises(
            Rejected, apply_import, self.app, "p0", moved, p["plan"], p["pin"], "n"
        )
        other = Office(self.root.parent / "other", workers=0)
        try:
            other.seed(["p0"], {})
            self.assertRaises(
                Rejected,
                apply_import,
                other,
                "p0",
                self.folder,
                p["plan"],
                p["pin"],
                "n",
            )
        finally:
            other.stop()
        self.assertRaises(Rejected, self.plan, "unknown")
        self.empty()

    def test_invalid_plan_even_with_recomputed_pin(self):
        plan = self.plan()["plan"]
        item = plan["files"][0]
        for patcher in (
            {"format": True},
            {"size": True},
            {"sha256": "xx"},
            {"extra": 1},
            {"file": "../source"},
        ):
            changed = {**plan, "files": [{**item, **patcher}]}
            self.assertRaises(
                Rejected,
                apply_import,
                self.app,
                "p0",
                self.folder,
                changed,
                digest(changed),
                "n",
            )
        for patcher in (
            {"files": []},
            {"files": None},
            {"ttl_seconds": -1},
            {"owner": "p2"},
            {"extra": True},
        ):
            changed = {**plan, **patcher}
            self.assertRaises(
                Rejected,
                apply_import,
                self.app,
                "p0",
                self.folder,
                changed,
                digest(changed),
                "n",
            )
        self.empty()

    def test_private_dir_strict_names_links_traversal_and_unsafe_inputs(self):
        for n in (
            "",
            "  ",
            ".",
            "..",
            "../foo",
            "a/b",
            r"a\b",
            "a:pos",
            "a?b",
            "nul.txt",
            "COM1",
            ".env",
            "quote\u202efile",
            "a\0b",
            "a\nb",
            "x.",
            "x ",
            "A" * 161,
            "中" * 86,
            None,
        ):
            with self.subTest(n=n):
                self.assertRaises(Rejected, self.plan, names=[n])
        for names in (
            [],
            [self.names[0]] * 2,
            ["e\u0301.pdf", "é.pdf"],
            ["File", "FILE"],
            ["x"] * 101,
            "one",
        ):
            self.assertRaises(Rejected, self.plan, names=names)
        outside = self.folder.parent / "other"
        outside.write_bytes(b"x")
        (self.folder / "hard").hardlink_to(outside)
        (self.folder / "link").symlink_to(outside)
        os.mkfifo(self.folder / "pipe")
        for name in ("hard", "link", "pipe"):
            self.assertRaises((Rejected, OSError), self.plan, names=[name])
        (self.folder.parent / "alias").symlink_to(self.folder)
        self.assertRaises(
            OSError, preview, self.app, "p0", self.folder.parent / "alias", self.names
        )
        for folder in (self.root, self.root / "objects", self.root.parent):
            self.assertRaises(
                Rejected, preview, self.app, "p0", folder, ["ledger.sqlite"]
            )
        missing = self.root.parent / "missing"
        self.assertRaises(OSError, preview, self.app, "p0", missing, self.names)
        self.assertFalse(missing.exists())
        self.folder.chmod(0o755)
        self.assertRaises(Rejected, self.plan)
        self.empty()

    def test_changed_last_file_same_size_no_partial_or_receipt(self):
        p = self.plan()
        path = self.folder / self.names[-1]
        path.write_bytes(self.large[:-1] + b"?")
        self.assertRaises(Rejected, self.send, p)
        self.empty()
        path.write_bytes(self.large[:-1])
        self.assertRaises(Rejected, self.send, p)
        self.empty()
        path.unlink()
        path.symlink_to(self.folder / self.names[1])
        self.assertRaises(OSError, self.send, p)
        self.empty()

    def test_capacity_rechecked_after_plan_and_rollback_after_install(self):
        (self.folder / self.names[2]).write_bytes(b"?" * len(self.large))
        p = self.plan()
        self.app.store.limit = len(self.large)
        self.assertIn("objects", self.plan()["estimate"]["blockers"])
        with self.assertRaises(Rejected) as exc:
            self.send(p)
        self.assertEqual(exc.exception.status, 507)
        self.empty()
        self.app.store.limit = MAX_STORE
        with patch("office_tools.MAX_WORKSPACE", len(self.large) + 3):
            self.assertIn("workspace", self.plan()["estimate"]["blockers"])
            self.assertRaises(Rejected, self.send, p)
        self.empty()
        done = self.send(p)
        self.assertEqual(len(done["items"]), 3)

    def test_lost_response_replay_after_restart_without_source(self):
        p = self.plan()

        def die(point):
            if point == "after_commit":
                raise RuntimeError("reply lost")

        self.app.fault = die
        self.assertRaises(RuntimeError, self.send, p)
        self.app.stop()
        shutil.rmtree(self.folder)
        self.app = self.make()
        items = self.app.workspace("p0")
        self.assertEqual(len(items), 3)
        self.assertEqual(self.status(p)["state"], "committed")
        self.assertEqual(self.send(p)["items"], [i["id"] for i in items[::-1]])
        self.assertEqual(self.app.store.used(), len(self.large))
        self.assertEqual(self.app.workspace_get("p0", items[0]["id"]), self.large)
        self.assertRaises(Rejected, import_status, self.app, "p0", "f" * 64, "shipment")
        self.now[0] += 86400
        self.assertTrue(
            all(x["private"] == "expired" for x in self.status(p)["progress"])
        )
        self.assertEqual(self.app.clean_workspace(), 3)
        self.send(p)
        self.assertFalse(self.app.workspace("p0"))

    def test_failure_cleans_new_bytes_without_removing_shared_references(self):
        self.send(self.plan("p1"), "p1")
        (self.folder / self.names[1]).write_bytes(b"y" * len(self.large))
        p = self.plan()

        def die(point):
            if point == "before_commit":
                raise RuntimeError("rollback")

        self.app.fault = die
        self.assertRaises(RuntimeError, self.send, p)
        self.assertEqual(self.status(p), {"state": "no_receipt"})
        self.assertFalse(self.app.workspace("p0"))
        self.assertEqual(self.app.store.used(), len(self.large))
        self.assertEqual(
            self.app.workspace_get("p1", self.app.workspace("p1")[0]["id"]), self.large
        )
        self.assertFalse(list(self.app.store.staging.iterdir()))
        self.app.fault = lambda point: None
        self.assertEqual(len(self.send(p)["items"]), 3)

    def test_racing_same_nonce_and_capacity_during_stage(self):
        p = self.plan()
        gate = threading.Barrier(2)

        def send():
            gate.wait(5)
            return self.send(p)

        with ThreadPoolExecutor(2) as workers:
            pending = [workers.submit(send) for _ in range(2)]
            self.assertEqual(pending[0].result(10), pending[1].result(10))
        self.assertEqual(len(self.app.workspace("p0")), 3)
        self.assertEqual(self.app.store.used(), len(self.large))
        self.assertRaises(Rejected, self.send, self.plan(names=self.names[:1]))
        self.assertFalse(list(self.app.store.staging.iterdir()))

    def test_workspace_promoted_via_original_review_and_submission_only(self):
        a = self.app
        p = self.plan("p1")
        self.right("p:p1", "read", "edit")
        ids = self.send(p, "p1")["items"]
        draft = a.workspace_draft("p1", ids[1], self.d, None, "file")["draft"]
        self.assertIsNone(a.one("SELECT head FROM docs WHERE id=?", (self.d,))[0])
        self.assertEqual(
            self.status(p, "p1")["progress"][1]["visible_drafts"],
            [{"doc": self.d, "draft": draft}],
        )
        self.assertRaises(Rejected, a.publish, "p0", self.d, draft, None, "publish")
        a.review("p0", self.d, draft, "review")
        version = a.publish("p0", self.d, draft, None, "publish")["version"]
        link = {"doc": self.d, "version": version, "current": True}
        progress = self.status(p, "p1")["progress"]
        self.assertEqual(progress[1]["visible_publications"], [link])
        self.assertFalse(progress[2]["visible_publications"])
        a.workspace_clear("p1", ids[1], "clear")
        self.assertEqual(
            self.status(p, "p1")["progress"][1]["visible_publications"], [link]
        )
        self.publish(b"revised", version)
        self.assertFalse(self.status(p, "p1")["progress"][1]["visible_publications"])
        self.right("p:p1", "history")
        self.assertEqual(
            self.status(p, "p1")["progress"][1]["visible_publications"],
            [{**link, "current": False}],
        )
        self.right("p:p1", "read", active=False)
        self.assertFalse(self.status(p, "p1")["progress"][1]["visible_publications"])

    def test_workspace_paging_no_foreign_anchor_and_no_path_or_operator_api(self):
        for i in range(102):
            self.app.workspace_put("p0", str(i), b"", 60, str(i))
        current = dispatch(self.app, "p0", "space.list", {}, None)
        self.assertEqual(len(current), 100)
        anchor = current[-1]["id"]
        page = dispatch(self.app, "p0", "space.list", {"before": anchor}, None)
        self.assertEqual([r["title"] for r in page], ["1", "0"])
        self.assertRaises(
            Rejected, dispatch, self.app, "p1", "space.list", {"before": anchor}, None
        )
        self.app.workspace_clear("p0", anchor, "clear")
        self.assertRaises(Rejected, self.app.workspace, "p0", anchor)
        for op in ("capacity", "plan-import", "apply-import", "import-status"):
            self.assertRaises(Rejected, dispatch, self.app, "p0", op, {}, None)

    def test_single_import_retains_original_format_and_unicode_title(self):
        name = self.names[0]
        m = self.app.inventory(self.folder, name)
        self.assertEqual(
            m,
            {
                "format": 1,
                "size": 3,
                "file": name,
                "sha256": hashlib.sha256(b"cny").hexdigest(),
            },
        )
        item = self.app.import_fixture("p0", self.folder, name, "legacy", m)["item"]
        self.assertEqual(self.app.workspace_get("p0", item), b"cny")

    def test_concurrent_upload_during_processing_wins_no_partial_intake(self):
        p = self.plan()
        started = threading.Event()
        release = threading.Event()

        def hold(point):
            if point == "fsync" and not started.is_set():
                started.set()
                if not release.wait(10):
                    raise AssertionError("stage blocked the ledger")

        self.app.store.fault = hold
        with (
            patch("office_tools.MAX_WORKSPACE", p["estimate"]["logical_bytes"]),
            ThreadPoolExecutor(1) as pool,
        ):
            send = pool.submit(self.send, p)
            try:
                self.assertTrue(started.wait(5))
                i = self.app.workspace_put("p0", "new", b"x", 300, "insert")["item"]
            finally:
                release.set()
            with self.assertRaises(Rejected) as exc:
                send.result(10)
            self.assertEqual(exc.exception.status, 429)
        self.assertEqual([r["id"] for r in self.app.workspace("p0")], [i])
        self.assertEqual(self.status(p), {"state": "no_receipt"})
        self.assertEqual(self.app.store.used(), 0)
        self.assertFalse(list(self.app.store.staging.iterdir()))

    def test_changed_staged_bytes_rejected_for_both_storage_types(self):
        for name in self.names[:2]:
            p = self.plan(names=[name])

            def mutate(point):
                if point == "fsync":
                    (staged,) = self.app.store.active_staging
                    with staged.open("r+b") as f:
                        f.write(b"?")

            self.app.store.fault = mutate
            self.assertRaises(Rejected, self.send, p)
            self.empty()

    def test_existing_corrupt_blob_not_counted_as_reusable(self):
        p = self.plan()
        self.send(p)
        q = self.plan("p1")
        (blob,) = self.app.store.objects.iterdir()
        with blob.open("r+b") as f:
            f.write(b"x")
        self.assertRaises(Rejected, self.plan, "p1")
        self.assertRaises(Rejected, self.send, q, "p1")
        self.assertEqual(self.app.workspace("p1"), [])
        self.assertTrue(blob.exists())

    def test_capacity_reopen_gc_and_history_survive_private_expiry(self):
        first = capacity(self.app)
        self.assertEqual(first["object_limit_bytes"], MAX_STORE)
        self.assertEqual(first["object_bytes"], 0)
        higher = MAX_STORE + MAX_FILE
        response = set_capacity(self.app, MAX_STORE, higher, "more")
        self.assertEqual(set_capacity(self.app, MAX_STORE, higher, "more"), response)
        self.assertRaises(Rejected, set_capacity, self.app, MAX_STORE, higher, "other")
        self.assertRaises(Rejected, set_capacity, self.app, higher, MAX_STORE, "more")
        self.assertRaises(
            Rejected, set_capacity, self.app, higher, MAX_STORE - 1, "below"
        )
        self.assertRaises(Rejected, set_capacity, self.app, higher, 2**63, "overflow")
        self.app.stop()
        self.app = self.make()
        self.assertEqual(self.app.store.limit, higher)
        self.publish(b"retained")
        self.send(self.plan())
        self.assertEqual(self.app.store.used(), 8 + len(self.large))
        self.now[0] += 86400
        self.assertEqual(self.app.clean_workspace(), 3)
        past = time.time() - 100
        for f in self.app.store.objects.iterdir():
            os.utime(f, (past, past))
        self.assertEqual(self.app.collect_orphans(60), 1)
        self.assertEqual(self.app.store.used(), 8)
        self.assertEqual(self.app.read("p0", self.d), b"retained")
        self.assertEqual(
            set_capacity(self.app, higher, MAX_STORE, "shrink")["limit_bytes"],
            MAX_STORE,
        )

    def test_capacity_after_commit_failure_uses_committed_setting(self):
        def crash(point):
            if point == "after_commit":
                raise InterruptedError()

        self.app.fault = crash
        self.assertRaises(
            InterruptedError, set_capacity, self.app, MAX_STORE, MAX_STORE + 10, "more"
        )
        self.assertEqual(self.app.store.limit, MAX_STORE + 10)
        self.app.fault = lambda p: None
        self.assertEqual(
            set_capacity(self.app, MAX_STORE, MAX_STORE + 10, "more")["limit_bytes"],
            MAX_STORE + 10,
        )

    def test_larger_than_legacy_capacity_restores_and_shrink_checks_orphans(self):
        # Small laboratory ceiling exercises the original restore failure without
        # manufacturing a 16 GB fixture. The same database is reopened unpatched.
        with patch("office_storage.MAX_STORE", 1), patch("office_intake.MAX_STORE", 1):
            a = Office(self.root.parent / "small", workers=0)
            try:
                a.seed(["p0"], {})
                set_capacity(a, 1, MAX_STORE + 1, "expand")
                p = preview(a, "p0", self.folder, self.names)
                result = apply_import(a, "p0", self.folder, p["plan"], p["pin"], "i")
                a.store.install(io.BytesIO(b"orphan"))
                self.assertRaises(
                    Rejected, set_capacity, a, MAX_STORE + 1, len(self.large), "shrink"
                )
                snap = self.root.parent / "snapshot"
                trusted = backup(a, snap)
            finally:
                a.stop()
            dest = self.root.parent / "restored"
            restore(snap, dest, trusted)
            self.assertRaises(ValueError, Office, dest, workers=0)
            release_restore(dest, snap, trusted)
        a = Office(dest, workers=0)
        try:
            self.assertEqual(a.store.limit, MAX_STORE + 1)
            self.assertEqual(a.store.used(), len(self.large))
            self.assertEqual(a.workspace_get("p0", result["items"][1]), self.large)
            self.assertEqual(
                import_status(a, "p0", p["pin"], "i")["state"], "committed"
            )
            self.assertRaises(
                Rejected,
                apply_import,
                a,
                "p0",
                self.folder,
                p["plan"],
                p["pin"],
                "fresh",
            )
        finally:
            a.stop()

    def test_store_enumerates_once_and_recounts_unreferenced_bytes_after_restart(self):
        store = self.app.store
        scans = []
        original = Path.iterdir

        def watch(folder):
            if folder == store.objects:
                scans.append(folder)
            return original(folder)

        with patch.object(Path, "iterdir", watch):
            for i in range(20):
                store.install(io.BytesIO(bytes([i])))
            store.install(io.BytesIO(b"\0"))
        self.assertEqual(len(scans), 1)
        self.assertEqual(store.used(), 20)
        self.app.stop()
        self.app = self.make()
        self.assertEqual(self.app.store.used(), 20)
        self.app.store.limit = 20
        self.assertRaises(Rejected, self.app.store.install, io.BytesIO(b"x"))
        self.assertEqual(self.app.store.install(io.BytesIO(b"\0"))[1], 1)
        self.assertEqual(self.app.store.used(), 20)

    def test_cli_workflow_pins_review_and_read_only_receipt(self):
        self.app.stop()
        self.app = None
        base = self.root.parent
        selection = base / "selected.json"
        plan = base / "plan.json"
        selection.write_text(encode({"files": self.names}))

        def cli(*args, ok=True):
            proc = subprocess.run(
                [
                    sys.executable,
                    "-SB",
                    str(Path(__file__).with_name("office_web.py")),
                    args[0],
                    "--data",
                    str(self.root),
                    *args[1:],
                ],
                capture_output=True,
                timeout=15,
            )
            if not ok:
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn(b"Traceback", proc.stderr)
                return
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        target = ["--actor", "p0"]
        folder = ["--approved-root", self.folder]
        command = [
            "plan-import",
            *folder,
            *target,
            "--selection",
            selection,
            "--out",
            plan,
        ]
        result = cli(*command)
        self.assertEqual(plan.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.names[0], encode(result))
        self.assertEqual(result["pin"], digest(json.loads(plan.read_bytes())))
        cli(*command, ok=False)
        cli(*command[:-1], self.root / "RESTORE-FENCED", ok=False)
        self.assertFalse((self.root / "RESTORE-FENCED").exists())
        selection.write_text('{"files":[],"files":["not-used"]}')
        cli(*command[:-1], base / "other-plan", ok=False)
        q = [*target, "--nonce", "first", "--pin", result["pin"]]
        self.assertEqual(cli("import-status", *q)["state"], "no_receipt")
        reply = cli("apply-import", *folder, *q, "--plan", plan)
        self.assertEqual(len(reply["items"]), 3)
        self.assertEqual(cli("import-status", *q)["state"], "committed")
        self.assertEqual(cli("capacity")["object_bytes"], len(self.large))
        cli("capacity", "--limit-bytes", str(MAX_STORE + 123), ok=False)
        cli(
            "capacity",
            "--limit-bytes",
            str(MAX_STORE + 123),
            "--expect-bytes",
            str(MAX_STORE),
            "--nonce",
            "cap",
        )
        self.assertEqual(cli("capacity")["object_limit_bytes"], MAX_STORE + 123)
        shutil.rmtree(self.folder)
        self.assertEqual(cli("apply-import", *folder, *q, "--plan", plan), reply)

    def test_actual_process_exit_on_either_side_of_commit(self):
        self.app.stop()
        self.app = None
        code = """
import os,sys
from office_authority import Office
from office_intake import preview,apply_import
office=Office(sys.argv[1],workers=0,clock=lambda:1000.)
p=preview(office,'p0',sys.argv[2],sys.argv[4:])
def stop(point):
    if point==sys.argv[3]:
        os._exit(72)
office.fault=stop
apply_import(office,'p0',sys.argv[2],p['plan'],p['pin'],'shipment')
"""
        for point, count in (("before_commit", 0), ("after_commit", 3)):
            process = subprocess.run(
                [
                    sys.executable,
                    "-SB",
                    "-c",
                    code,
                    self.root,
                    self.folder,
                    point,
                    *self.names,
                ],
                cwd=Path(__file__).parent,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(process.returncode, 72, process.stderr)
            self.app = self.make()
            p = self.plan()
            self.assertEqual(len(self.app.workspace("p0")), count)
            self.assertEqual(
                self.status(p)["state"], "committed" if count else "no_receipt"
            )
            self.assertEqual(self.app.store.used(), len(self.large))
            past = time.time() - 120
            for d in [self.app.store.objects, self.app.store.staging]:
                for entry in d.iterdir():
                    os.utime(entry, (past, past))
            self.app.collect_orphans(60)
            self.assertFalse(list(self.app.store.staging.iterdir()))
            if count:
                self.assertEqual(self.app.store.used(), len(self.large))
                self.assertEqual(len(self.send(p)["items"]), count)
            else:
                self.empty()
                self.app.stop()
                self.app = None

    def test_only_confirmed_exact_match_is_visible_even_after_source_is_cleaned(self):
        p = self.plan("p1", names=self.names[:1])
        v = self.publish(b"cny")
        self.right("p:p1", "read", "discover", "edit", "download")
        i = self.send(p, "p1")["items"][0]
        entries = [dict(item=i, doc=self.d, parent=v)]

        def matches():
            return self.status(p, "p1")["progress"][0]["visible_matches"]

        plan = dispatch(
            self.app, "p1", "space.drafts.plan", dict(entries=entries), None
        )
        self.assertEqual(matches(), [])
        for nonce in ("first", "second"):
            dispatch(
                self.app,
                "p1",
                "space.drafts.create",
                dict(entries=entries, pin=plan["pin"], nonce=nonce),
                None,
            )
        link = {"doc": self.d, "version": v, "current": True}
        self.assertEqual(matches(), [link])
        self.app.workspace_clear("p1", i, "clear")
        self.assertEqual(matches(), [link])
        self.publish(b"replacement", v)
        self.assertEqual(matches(), [])
        self.right("p:p1", "history")
        self.assertEqual(matches(), [{**link, "current": False}])
        self.right("p:p1", "download", active=False)
        self.assertEqual(matches(), [])

    def test_single_file_stat_change_checked_before_ledger_commit(self):
        name = self.names[0]
        m = self.app.inventory(self.folder, name)

        def mutate(point):
            if point == "fsync":
                (self.folder / name).write_bytes(b"usd!")

        self.app.store.fault = mutate
        self.assertRaises(
            Rejected, self.app.import_fixture, "p0", self.folder, name, "single", m
        )
        self.empty()
        self.assertIsNone(
            self.app.one("SELECT 1 FROM receipts WHERE op='workspace.put'")
        )

    def test_operator_intake_is_not_attributed_to_employee(self):
        a = self.app
        receipt = self.send(self.plan())
        self.assertEqual(
            (receipt["owner"], receipt["origin"]), ("p0", "local-operator")
        )
        self.assertEqual(
            [
                row[0]
                for row in a.db.execute(
                    "SELECT target FROM changes WHERE kind='workspace-import' AND actor='local-operator' ORDER BY id"
                )
            ],
            receipt["items"],
        )
        self.assertFalse(a.one("SELECT 1 FROM changes WHERE kind='workspace-put'"))
        personal = a.workspace_put("p0", "personal", b"only me", 10, "private")["item"]
        self.assertEqual(
            tuple(a.one("SELECT kind,actor FROM changes WHERE target=?", (personal,))),
            ("workspace-put", "p0"),
        )

    def test_malformed_single_manifest_not_coerced(self):
        file = self.folder / "single"
        file.write_bytes(b"x")
        m = self.app.inventory(self.folder, file.name)
        for patcher in (
            {"format": True},
            {"size": 1.0},
            {"size": True},
            {"extra": False},
        ):
            self.assertRaises(
                Rejected,
                self.app.import_fixture,
                "p0",
                self.folder,
                file.name,
                "old",
                {**m, **patcher},
            )
        self.empty()
        self.app.stop()
        self.app = None
        manifest = self.root.parent / "nil-manifest.json"
        manifest.write_text("null")
        proc = subprocess.run(
            [
                sys.executable,
                "-SB",
                str(Path(__file__).with_name("office_web.py")),
                "import",
                "--data",
                self.root,
                "--approved-root",
                self.folder,
                "--actor",
                "p0",
                "--name",
                file.name,
                "--nonce",
                "old",
                "--manifest",
                manifest,
            ],
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 2)
        self.app = self.make()
        self.empty()

    def test_private_arrival_marking_is_separate_from_review_or_task_activity(self):
        from office_briefing import ranking_input

        a = self.app
        before = a.briefing("p0")
        other = a.briefing("p1")
        a.workspace_put("p0", "private user draft", b"only mine", 60, "manual")
        self.assertEqual(before, a.briefing("p0"))
        result = self.send(self.plan())
        receipt = a.briefing("p0")
        self.assertEqual(
            receipt["intake"],
            {"available": 3, "new": 3, "first_expiry": result["expires"]},
        )
        self.assertNotEqual(receipt["revision"], before["revision"])
        self.assertEqual(before["current"], receipt["current"])
        self.assertEqual(other, a.briefing("p1"))
        self.assertEqual(
            len([r for r in a.workspace("p0") if r.get("origin") == "local-operator"]),
            3,
        )
        self.assertNotIn("intake", ranking_input(receipt))
        for key in [*self.names, *result["items"]]:
            self.assertNotIn(key, encode(receipt))
        self.assertRaises(Rejected, a.mark_briefing, "p0", before["revision"], "old")
        a.mark_briefing("p0", receipt["revision"], "seen")
        now = a.briefing("p0")
        self.assertEqual(now["intake"], {**receipt["intake"], "new": 0})
        self.assertFalse(a.one("SELECT 1 FROM versions"))
        self.assertEqual(len(a.workspace("p0")), 4)
        self.now[0] += 1
        a.workspace_clear("p0", result["items"][0], "one")
        self.send(self.plan(names=[self.names[0]]), nonce="again")
        self.assertEqual(
            a.briefing("p0")["intake"],
            {"available": 3, "new": 1, "first_expiry": result["expires"]},
        )
        self.now[0] = result["expires"]
        self.assertEqual(
            a.briefing("p0")["intake"],
            {"available": 1, "new": 1, "first_expiry": result["expires"] + 1},
        )
        self.now[0] += 1
        self.assertNotIn("intake", a.briefing("p0"))
        self.assertEqual(other, a.briefing("p1"))

    def test_brief_revision_separates_equal_counts_same_expiry_and_expires_at_mark(
        self,
    ):
        p = self.plan(names=self.names[:1])
        received = self.send(p)
        before = self.app.briefing("p0")
        self.app.workspace_clear("p0", received["items"][0], "clear")
        self.send(p, nonce="again")
        after = self.app.briefing("p0")
        self.assertEqual(before["intake"], after["intake"])
        self.assertNotEqual(before["revision"], after["revision"])
        self.assertRaises(
            Rejected, self.app.mark_briefing, "p0", before["revision"], "old"
        )

        def lapse(point):
            if point == "before_commit":
                self.now[0] = received["expires"]

        self.app.fault = lapse
        self.assertRaises(
            Rejected, self.app.mark_briefing, "p0", after["revision"], "late"
        )
        self.assertFalse(self.app.one("SELECT 1 FROM shift_marks"))
        self.assertNotIn("intake", self.app.briefing("p0"))

    def test_wait_wakes_at_private_intake_expiry_even_without_a_write(self):
        p = self.plan(names=self.names[:1])
        row = self.send(p)
        self.now[0] = row["expires"] - 0.05
        prior = self.app.briefing("p0")["revision"]
        waits = []

        def advance(seconds):
            waits.append(seconds)
            self.now[0] += seconds

        with patch.object(self.app.cv, "wait", advance):
            result = self.app.briefing("p0", since=prior, wait_ms=3000)
        self.assertTrue(waits)
        self.assertAlmostEqual(waits[0], 0.05, places=4)
        self.assertNotIn("intake", result)
