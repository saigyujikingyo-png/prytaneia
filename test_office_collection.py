"""Only synthetic, explicitly selected employee deliveries and ephemeral ledgers."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
from http.client import IncompleteRead
import errno
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from central import Rejected, encode
from office_archive import overview
from office_authority import Office, Offline
from office_collection import batch_id, handle, original
from office_collection_schema import CHUNK, check
from office_collection_store import inventory
from office_files import sha
from office_library import board
from office_storage import MAX_FILE, backup, restore, release_restore
from qa_collection import JB, PRK, Desk, rehearsal, revoke, selection
from qa_team_vault import _new, vault
from qa_workweek import OP, apply


@contextmanager
def denied(status):
    try:
        yield
    except Rejected as error:
        if error.status != status:
            raise AssertionError((status, error.status)) from error
    else:
        raise AssertionError(f"Expected rejection {status}")


def project_grant(a, actor, project, *, enabled):
    data = a.staff.current(OP, actor)
    del data["revision"]
    if enabled:
        if project not in data["projects"]:
            data["projects"].append(project)
            data["teams"].append(project + "-reader")
        data["teams"].append(project + "-intake")
    else:
        data["teams"].remove(project + "-intake")
    apply(a, [data], uuid4().hex)


class EmployeeDelivery(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.now = 1000.0
        self.a = self.open("live")
        _new(self.a, {"scenario": "employee"})

    def open(self, name):
        a = Office(self.root / name, Offline(), workers=0, clock=lambda: self.now)
        self.addCleanup(a.stop)
        return a

    def plan(self, files, actor="viewer", project=JB, nonce=None):
        projects = handle(self.a, actor, dict(op="intake.projects"))["projects"]
        route = next(r["route"] for r in projects if r["id"] == project)
        return dict(op="intake.begin", id=nonce or uuid4().hex, project=project,
                    route=route, files=selection(files), note="", purpose="", current="")

    def begin(self, files, actor="viewer", project=JB, nonce=None):
        msg = self.plan(files, actor, project, nonce)
        handle(self.a, actor, msg)
        return dict(id=msg["id"], project=project)

    def put(self, ref, data, position=0, offset=0, actor="viewer", stream=None):
        return handle(self.a, actor, dict(op="intake.put", **ref, position=position,
                                         offset=offset, digest=sha(data)),
                      stream if stream is not None else BytesIO(data))["item"]

    def status(self, ref, actor="viewer"):
        return handle(self.a, actor, dict(op="intake.status", **ref))

    def test_shared_employee_instruction_is_one_original_not_a_grant(self):
        a = self.a
        msg = self.plan([("one.txt", b"one")])
        msg["note"] = "这是甲公司和乙公司共用的权威文件，需要整理进"
        ref = dict(project=JB, id=msg["id"])
        handle(a, "viewer", msg)
        self.assertEqual(self.put(ref, b"one")["state"], "received")
        handle(a, "viewer", msg)
        self.assertEqual(self.status(ref)["received"], 1)
        self.assertEqual(a.collection_store(JB).used(), 3)
        self.assertEqual(a.collection_store(PRK).used(), 0)
        self.assertEqual(a.store.used(), 0)
        self.assertEqual(a.one("SELECT count(*) FROM collection_batches")[0], 1)
        self.assertEqual(a.one("SELECT count(*) FROM changes WHERE kind='collection-applicability-v1'")[0], 1)
        batch = batch_id("viewer", JB, msg["id"])
        note = dict(op="intake.note", **ref, note="请核实适用范围", nonce=uuid4().hex)
        handle(a, "viewer", note)
        with denied(403):
            handle(a, "editor", dict(op="intake.inspect", project=JB, id=batch))
        for data in (handle(a, "qa", dict(op="intake.inspect", project=JB, id=batch)),
                     handle(a, "qa", dict(op="intake.queue", project=JB, before=None))["batches"][0]):
            self.assertEqual(data["applies"], ["PRK", "JB"])
        self.assertFalse(board(a, "qa")["entries"])
        check(a.db)
        with a.tx():
            a.db.execute("UPDATE changes SET target=target||'X' WHERE kind='collection-applicability-v1'")
        with self.assertRaises(ValueError):
            check(a.db)

    def test_claims_inside_content_or_an_ambiguous_note_never_choose_a_company(self):
        from office_applicability import applies
        for note in ("", "请把附件放入权威暂存区", "据说两家公司通用，请把附件放入权威暂存区",
                     "如果两家公司共用，请把附件放入权威暂存区", "两家公司共用的权威资料不要提交",
                     "请把附件放入权威暂存区，PRK不适用", "这是权威资料，请提交，适用乙公司和甲公司吗？"):
            self.assertEqual(applies(note), [], note)
        for note in ("请把附件放入权威暂存区，两家公司通用。", "JB / PRK 共用，请把附件放入权威暂存区",
                     "这份文件两边共用，请放进权威暂存区", "这是两家公司通用的权威资料，请整理进权威暂存区"):
            self.assertEqual(applies(note), ["PRK", "JB"], note)
        self.assertEqual(applies("请把这份乙公司的权威文件整理进权威暂存区"), ["JB"])
        self.assertEqual(applies("甲公司专用，请把附件放入权威暂存区"), ["PRK"])

    def test_no_implicit_collection_no_shelf_or_formal_rights(self):
        a = self.a
        a.workspace_put("viewer", "not an original", b"only for me", 600, "temporary")
        self.assertEqual(handle(a, "viewer", dict(op="intake.mine", project=JB, before=None)),
                         {"batches": [], "next": None})
        self.assertFalse(handle(a, "qa", dict(op="intake.projects"))["projects"])
        for other in ("planner", "clerk", "bookkeeper", "qa", "manager"):
            with denied(403):
                handle(a, other, self.plan([("one.txt", b"1")]))
        ref = self.begin([("readme.txt", b"not a document")])
        self.assertEqual(self.put(ref, b"not a document")["state"], "received")
        self.assertEqual(overview(a, "qa", JB)["state"], "new")
        self.assertFalse(board(a, "qa")["entries"])
        self.assertFalse(board(a, "viewer")["entries"])
        self.assertFalse(a.one("SELECT 1 FROM versions"))
        self.assertFalse(a.one("SELECT 1 FROM archive_batches"))
        self.assertEqual(a.one("SELECT count(*) FROM workspaces")[0], 1)

    def test_distinct_sources_opaque_receipts_and_owner_scoped_nonce(self):
        a = self.a
        files = [("同名.txt", b"one"), ("同名.txt", b"two"), ("别名.txt", b"one")]
        plan = self.plan(files)
        first = handle(a, "viewer", plan)
        self.assertEqual(handle(a, "viewer", plan), first)
        with denied(409):
            handle(a, "viewer", dict(plan, files=selection(files[::-1])))
        ref = dict(id=first["id"], project=JB)
        proof = [self.put(ref, data, i)["receipt"] for i, (_, data) in enumerate(files)]
        self.assertEqual(len(set(proof)), 3)
        self.assertTrue(all(len(p) == 64 for p in proof))
        self.assertEqual(a.collection_store(JB).used(), 6)
        with denied(404):
            self.status(ref, "engineer")
        with denied(403):
            self.status(ref, "manager")
        for actor, project in (("engineer", JB), ("manager", PRK)):
            other = self.begin([("shadow.txt", b"one")], actor, project, ref["id"])
            pending = self.status(other, actor)
            self.assertEqual((pending["missing"], pending["received"]), (1, 0))
            self.assertNotIn("同名", encode(pending))
            self.assertNotIn("copies", encode(pending))
            self.assertNotIn(self.put(other, b"one", actor=actor)["receipt"], proof)
        self.assertEqual(a.collection_store(JB).used(), 6)
        self.assertEqual(a.collection_store(PRK).used(), 3)
        self.assertNotEqual(a.collection_store(JB).path(sha(b"one")).stat().st_ino,
                            a.collection_store(PRK).path(sha(b"one")).stat().st_ino)
        self.assertEqual(a.store.used(), 0)
        self.assertEqual(self.status(ref)["received"], 3)
        queue = handle(a, "qa", dict(op="intake.queue", project=JB, before=None))
        self.assertEqual({r["owner"] for r in queue["batches"]}, {"viewer", "engineer"})
        key = batch_id("viewer", JB, ref["id"])
        result = handle(a, "qa", dict(op="intake.inspect", project=JB, id=key))
        self.assertEqual([r["path"] for r in result["items"]], [p for p, _ in files])
        for actor in ("viewer", "engineer", "editor", "clerk", "planner"):
            with denied(403):
                handle(a, actor, dict(op="intake.inspect", project=JB, id=key))
            with denied(403):
                original(a, actor, key, 0)
        self.assertEqual(original(a, "qa", key, 1)[2].digest, sha(b"two"))

    def test_each_company_must_be_chosen_and_live(self):
        a = self.a
        project_grant(a, "viewer", PRK, enabled=True)
        info = handle(a, "viewer", dict(op="intake.projects"))
        self.assertEqual({p["id"] for p in info["projects"]}, {JB, PRK})
        plan = self.plan([("A.txt", b"SYN")])
        with denied(409):
            handle(a, "viewer", dict(plan, project=PRK))
        with denied(400):
            handle(a, "viewer", dict(plan, receiver="editor"))
        with denied(400):
            handle(a, "viewer", {k: v for k, v in plan.items() if k != "project"})
        handle(a, "viewer", plan)
        ref = dict(project=JB, id=plan["id"])
        with denied(404):
            self.status(dict(ref, project=PRK))
        project_grant(a, "viewer", JB, enabled=False)
        with denied(403):
            self.status(ref)
        project_grant(a, "viewer", JB, enabled=True)
        with denied(409):
            self.put(ref, b"SYN")
        with denied(409):
            handle(a, "viewer", plan)
        self.assertEqual(self.status(ref)["missing"], 1)

    def test_path_policy_exact_contract_boundaries_and_no_partial_begin(self):
        a = self.a
        plan = self.plan([("ok.txt", b"ok")])
        row = plan["files"][0]
        for name in ("/A.txt", "a/../b.txt", "e:/B.txt", "a\\B.txt", ".hidden/a.txt",
                     "ＬＰＴ２.txt", "x／y.txt", "x.txt ", "malicious\u202e.txt",
                     "a/~$tmp.docx", "a/～＄tmp.docx", "a.lnk", "b.bin", "a/./q.pdf",
                     "x/" * 16 + "a.csv", "长" * 85 + ".txt"):
            with self.subTest(name=name), denied(400):
                handle(a, "viewer", dict(plan, files=[row, dict(row, path=name)]))
        for extra in (dict(size=True), dict(size=0), dict(size=-1), dict(size=1.1),
                      dict(digest="A"*64), dict(path="foo.exe"), dict(link=True)):
            with self.subTest(extra=extra), denied(400):
                handle(a, "viewer", dict(plan, files=[dict(row, **extra)]))
        for change in (dict(files=[]), dict(files=[row]*501), dict(note="x"*281),
                       dict(current="x"*121), dict(purpose="1\n2"), dict(actor="engineer"),
                       dict(id="x"*32), dict(files=[row, dict(row, size=4)])):
            with denied(400):
                handle(a, "viewer", dict(plan, **change))
        with denied(413):
            handle(a, "viewer", dict(plan, files=[dict(row, size=MAX_FILE+1)]))
        self.assertFalse(a.one("SELECT 1 FROM collection_batches"))
        self.assertFalse(a.one("SELECT 1 FROM changes WHERE kind='collection-begin'"))

    def test_manifest_budget_is_independent_and_always_charges_logical_size(self):
        a = self.a
        a.store.limit = 0
        a.collection_store(JB).limit = 6
        first = self.begin([("a.txt", b"abc")])
        self.put(first, b"abc")
        pending = self.begin([("b.txt", b"abc")], "engineer")
        for raw in (b"abc", b"xyz"):
            with denied(507):
                self.begin([("another.txt", raw)])
        handle(a, "engineer", dict(op="intake.withdraw", **pending, position=0,
                                    nonce=uuid4().hex, reason=""))
        self.begin([("third.txt", b"xyz")])
        self.assertEqual(self.status(first)["received"], 1)
        self.assertEqual(a.store.used(), 0)

    def test_pages_cursors_and_append_only_note_recovery(self):
        a = self.a
        refs = [self.begin([("doc.txt", b"ok")]) for _ in range(22)]
        first = handle(a, "viewer", dict(op="intake.mine", project=JB, before=None))
        second = handle(a, "viewer", dict(op="intake.mine", project=JB, before=first["next"]))
        self.assertEqual([r["id"] for r in first["batches"] + second["batches"]],
                         [r["id"] for r in reversed(refs)])
        self.assertIsNone(second["next"])
        with denied(404):
            handle(a, "engineer", dict(op="intake.mine", project=JB, before=first["next"]))
        note = dict(op="intake.note", **refs[0], note="SYN internal", nonce=uuid4().hex)
        for _ in range(2):
            self.assertEqual(handle(a, "viewer", note)["notes"],
                             [dict(at=self.now, note="SYN internal")])
        with denied(409):
            handle(a, "viewer", dict(note, note="different"))
        with denied(404):
            handle(a, "engineer", note)
        with denied(400):
            handle(a, "viewer", dict(note, nonce=uuid4().hex, note=""))
        self.assertFalse(a.one("SELECT 1 FROM changes WHERE target LIKE '%SYN internal%'"))
        check(a.db)

    def test_committed_parts_survive_gc_backup_and_restore_only_missing_ranges(self):
        a = self.a
        first = b"r" * CHUNK
        data = first * 2 + b"last"
        ref = self.begin([("large.txt", data), ("same.txt", first)])
        self.assertEqual(self.put(ref, first)["offset"], CHUNK)
        self.assertEqual(self.put(ref, first, 0, CHUNK)["offset"], 2 * CHUNK)
        self.assertEqual(self.put(ref, first, 1)["state"], "received")
        store = a.collection_store(JB)
        self.assertEqual(store.used(), CHUNK)
        os.utime(store.path(sha(first)), (0, 0))
        orphan = store.install(BytesIO(b"orphan"))[0]
        os.utime(store.path(orphan), (0, 0))
        self.assertEqual(a.collect_orphans(60), 1)
        self.assertEqual(store.used(), CHUNK)
        pin = backup(a, self.root / "partial")
        restore(self.root / "partial", self.root / "copy", pin)
        with self.assertRaises(ValueError):
            self.open("copy")
        release_restore(self.root / "copy", self.root / "partial", pin)
        with patch.object(Office, "_office_schema_version", 16):
            with self.assertRaisesRegex(ValueError, "Unsupported database version"):
                self.open("copy")
        self.now += 8 * 86400
        self.a = self.open("copy")
        initial = self.status(ref)
        self.assertEqual(initial["missing"], 1)
        self.assertEqual(initial["items"][0]["offset"], 2 * CHUNK)
        with denied(409):
            self.put(ref, first)
        self.assertEqual(self.put(ref, b"last", 0, 2*CHUNK)["state"], "received")
        self.assertEqual(self.status(ref)["received"], 2)
        self.assertEqual(self.a.collection_store(JB).read(sha(data)), data)
        self.assertEqual(self.a.collection_store(JB).read(sha(first)), first)
        self.assertFalse(self.a.one("SELECT 1 FROM collection_parts"))
        check(self.a.db)

    def test_changed_file_requires_renewed_selection_and_retires_bad_prefix(self):
        a = self.a
        first, changed = b"x" * CHUNK, b"z" * CHUNK
        ref = self.begin([("large.csv", first + b"end")])
        with denied(409):
            self.put(ref, first, stream=BytesIO(changed))
        with denied(409):
            self.put(ref, first[:-1])
        with denied(400):
            self.put(ref, first, position=True)
        with denied(409):
            self.put(ref, first, offset=1)
        self.assertEqual(self.put(ref, changed)["offset"], CHUNK)
        with denied(409):
            self.put(ref, b"end", offset=CHUNK)
        status = self.status(ref)["items"][0]
        self.assertEqual((status["offset"], status["receipt"], status["state"]), (0, None, "missing"))
        self.assertEqual(a.collection_store(JB).used(), 0)
        self.put(ref, first)
        self.assertEqual(self.put(ref, b"end", offset=CHUNK)["state"], "received")
        with denied(409):
            self.put(ref, b"end", offset=CHUNK)
        self.assertEqual(a.one("SELECT count(*) FROM changes WHERE kind='collection-received'")[0], 1)

    def test_disk_and_transaction_failures_never_drop_an_acknowledged_source(self):
        a = self.a
        ref = self.begin([("recover.txt", b"retained")])
        store = a.collection_store(JB)
        for phase in ("stage", "fsync", "install", "before_commit", "after_commit"):
            def fail_when(point):
                if point == phase:
                    raise OSError(errno.ENOSPC, "synthetic full")
            with patch.object(store, "fault", fail_when), patch.object(a, "fault", fail_when), denied(507):
                self.put(ref, b"retained")
            self.assertFalse(list(store.staging.iterdir()))
            signed = phase == "after_commit"
            self.assertEqual(self.status(ref)["received"], int(signed))
            self.assertEqual(store.used(refresh=True), 8 if signed else 0)
            check(a.db)
        self.assertEqual(store.read(sha(b"retained")), b"retained")

    def test_stalled_socket_holds_no_writer_and_late_result_is_fenced(self):
        a = self.a
        for stop in ("withdraw", "revoke"):
            ref = self.begin([("stalled.txt", b"test")])
            reading, release = Event(), Event()

            class Delayed(BytesIO):
                def read(self, n):
                    reading.set()
                    if not release.wait(5):
                        raise AssertionError("Staged while holding the writer")
                    return super().read(n)

            with ThreadPoolExecutor(1) as pool:
                result = pool.submit(self.put, ref, b"test", stream=Delayed(b"test"))
                self.assertTrue(reading.wait(4))
                other = self.begin([("other.txt", b"other")], "engineer")
                self.put(other, b"other", actor="engineer")
                if stop == "withdraw":
                    handle(a, "viewer", dict(op="intake.withdraw", **ref, position=0,
                                               nonce=uuid4().hex, reason=""))
                else:
                    revoke(a, "viewer")
                release.set()
                with denied(409 if stop == "withdraw" else 403):
                    result.result(timeout=5)
            self.assertFalse(a.collection_store(JB).path(sha(b"test")).exists())
        self.assertFalse(a.one("SELECT 1 FROM collection_items WHERE blob=? AND receipt IS NOT NULL",
                               (sha(b"test"),)))

    def test_parallel_replay_has_one_receipt_no_duplicate_reference(self):
        a = self.a
        plan = self.plan([("both.txt", b"both")], nonce=uuid4().hex)
        with ThreadPoolExecutor(8) as pool:
            calls = [pool.submit(handle, a, "viewer", plan) for _ in range(8)]
            results = [f.result() for f in calls]
            self.assertTrue(all(r == results[0] for r in results))
            ref = dict(id=plan["id"], project=JB)
            def submit(_):
                try:
                    return self.put(ref, b"both")["state"]
                except Rejected as error:
                    return error.status
            self.assertEqual(Counter(pool.map(submit, range(8))), Counter({"received": 1, 409: 7}))
        self.assertEqual(self.status(ref)["received"], 1)
        self.assertEqual(a.one("SELECT count(*) FROM collection_batches")[0], 1)
        self.assertEqual(a.one("SELECT count(*) FROM changes WHERE kind='collection-received'")[0], 1)
        self.assertEqual(a.collection_store(JB).used(), 4)
        check(a.db)

    def test_withdrawal_does_not_discard_a_shared_original_or_advance_review(self):
        a = self.a
        first = b"f" * CHUNK
        ref = self.begin([("1.txt", b"one"), ("2.txt", b"one"), ("3.txt", first + b"tail")])
        self.put(ref, b"one")
        self.put(ref, b"one", 1)
        self.put(ref, first, 2)
        receipt = self.status(ref)["items"][0]["receipt"]
        for pos in (0, 2):
            request = dict(op="intake.withdraw", **ref, position=pos, reason="SYN mistake", nonce=uuid4().hex)
            with denied(404):
                handle(a, "engineer", request)
            after = handle(a, "viewer", request)
            self.assertEqual(handle(a, "viewer", request), after)
            self.assertEqual(after["items"][pos]["state"], "withdrawn")
            with denied(409):
                self.put(ref, b"one", pos)
        self.assertEqual(after["items"][0]["receipt"], receipt)
        self.assertEqual(after["items"][2]["offset"], 0)
        self.assertEqual((after["withdrawn"], after["received"]), (2, 1))
        self.assertEqual(a.collection_store(JB).used(), 3)
        internal = batch_id("viewer", JB, ref["id"])
        with denied(409):
            original(a, "qa", internal, 0)
        self.assertEqual(original(a, "qa", internal, 1)[2].digest, sha(b"one"))
        self.assertFalse(a.one("SELECT 1 FROM changes WHERE target LIKE '%SYN mistake%'"))
        check(a.db)

    def test_a_damaged_partial_can_be_reselected(self):
        a = self.a
        prefix = b"m" * CHUNK
        ref = self.begin([("selection.txt", prefix + b"tail")])
        self.put(ref, prefix)
        a.collection_store(JB).path(sha(prefix)).write_bytes(b"damaged")
        with denied(503):
            self.put(ref, b"tail", offset=CHUNK)
        item = self.status(ref)["items"][0]
        self.assertEqual((item["state"], item["offset"], item["receipt"]), ("missing", 0, None))
        self.put(ref, prefix)
        self.assertEqual(self.put(ref, b"tail", offset=CHUNK)["state"], "received")

    def test_valid_document_headers_and_changed_extension(self):
        from qa_collection_evidence import book, deck, document, pdf

        files = [("sample.xlsx", book()), ("pages.docx", document()), ("slides.pptx", deck()),
                 ("document.pdf", pdf("A")), ("row.tsv", b"A\tB")]
        bad = [("renamed.txt", pdf("A")), ("wrong.docx", book()),
               ("external.xlsx", book(external=True)), ("macro.xlsx", book(active=True))]
        ref = self.begin(files + bad)
        for pos, (_, data) in enumerate(files + bad):
            result = self.put(ref, data, pos)
            self.assertEqual(result["state"], "received" if pos < len(files) else "quarantined")
        self.assertEqual(self.status(ref)["received"], len(files))

    def test_quarantine_is_retained_but_never_admitted_for_review(self):
        a = self.a
        def workbook(extra, payload):
            buf = BytesIO()
            with ZipFile(buf, "w") as z:
                z.writestr("[Content_Types].xml", b"<Types/>")
                z.writestr("_rels/.rels", b"<Relationships/>")
                z.writestr("xl/workbook.xml", b"<workbook/>")
                z.writestr(extra, payload)
            return buf.getvalue()
        data = [
            ("a.xlsx", workbook("xl/vbaProject.bin", b"sample")),
            ("b.xlsx", workbook("../sample.xml", b"<test/>")),
            ("c.xlsx", workbook("xl/example.xml", b"<test>ddeauto</test>")),
            ("d.xlsx", workbook("xl/_rels/test.rels", b"<R TargetMode='External'/>")),
            ("e.pdf", b"%PDF-1.7\n/JavaScript()\n%%EOF"),
            ("f.png", b"bad image"),
            ("g.csv", b"\x00binary"),
            ("h.txt", b"\xff"),
            ("i.docx", b"MZ"),
        ]
        ref = self.begin(data)
        for pos, (_, raw) in enumerate(data):
            item = self.put(ref, raw, pos)
            self.assertEqual(item["state"], "quarantined")
            self.assertIsNone(item["receipt"])
            self.assertIsNone(item["received"])
            self.assertEqual(a.collection_store(JB).read(sha(raw)), raw)
            with denied(409):
                original(a, "qa", batch_id("viewer", JB, ref["id"]), pos)
        result = self.status(ref)
        self.assertEqual((result["received"], result["quarantined"]), (0, len(data)))
        self.assertFalse(a.one("SELECT 1 FROM versions"))
        self.assertEqual(len(inventory(a.db)), len(data))

    def test_backup_refuses_altered_manifest_event_or_original(self):
        a = self.a
        ref = self.begin([("example.txt", b"abcdefgh")])
        self.put(ref, b"abcdefgh")
        pin = backup(a, self.root / "backup")
        target = self.root / "fenced"
        restore(self.root / "backup", target, pin)
        relative = Path("collections") / JB / "objects" / sha(b"abcdefgh")
        for root in (target, self.root / "backup", self.root / "live"):
            (root / relative).write_bytes(b"12345678")
        with denied(503):
            self.status(ref)
        with self.assertRaises(ValueError):
            release_restore(target, self.root / "backup", pin)
        with self.assertRaises(ValueError):
            restore(self.root / "backup", self.root / "failed", pin)
        self.assertTrue((target / "RESTORE-FENCED").exists())
        self.assertTrue((self.root / "failed" / "RESTORE-FENCED").exists())
        with self.assertRaises(ValueError):
            backup(a, self.root / "damaged")
        with self.assertRaises(sqlite3.IntegrityError):
            with a.tx():
                a.db.execute("UPDATE collection_items SET path='replaced.txt'")
        with a.tx():
            a.db.execute("UPDATE changes SET actor='engineer' WHERE kind='collection-received'")
        with self.assertRaises(ValueError):
            check(a.db)

    def test_v16_upgrade_keeps_data_has_snapshot_and_rolls_back_on_fault(self):
        path = self.root / "legacy"
        older = Office(path, Offline(), workers=0)
        _new(older, {"test": True})
        older.stop()
        from office_schema import COLLECTION_SCHEMA
        db = sqlite3.connect(path / "ledger.sqlite")
        try:
            with db:
                tables = db.execute("""SELECT name FROM sqlite_master WHERE type='table'
                                        AND name GLOB 'collection_*' ORDER BY rowid DESC""").fetchall()
                for table, in tables:
                    db.execute(f"DROP TABLE {table}")
                db.execute("PRAGMA user_version=16")
        finally:
            db.close()
        with patch("office_schema.COLLECTION_SCHEMA", COLLECTION_SCHEMA + ("CREATE TABLE docs (i)",)):
            with self.assertRaises(sqlite3.OperationalError):
                self.open("legacy")
        for filename in ("ledger.sqlite", "ledger.pre-v17.sqlite"):
            db = sqlite3.connect(path / filename)
            try:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 16)
                self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'collection_*'").fetchone())
            finally:
                db.close()
        current = self.open("legacy")
        self.assertEqual(current.one("PRAGMA user_version")[0], 17)
        self.assertEqual(len(handle(current, "viewer", dict(op="intake.projects"))["projects"]), 1)
        self.assertFalse(current.one("PRAGMA foreign_key_check"))


class DeliveryTransport(unittest.TestCase):
    def test_end_to_end_receipts_recovery_and_zero_model(self):
        report = rehearsal()
        self.assertEqual((report["paths"], report["verified"], report["quarantined"]), (11,10,1))
        self.assertEqual((report["model_calls"], report["retries"], report["recovered_acks"]), (0,1,2))

    def test_transport_is_separate_from_private_chat_and_fences_mid_reply_revocation(self):
        with TemporaryDirectory() as root, vault(Path(root)/"profiles") as f:
            client = Desk(f.profiles)
            actor = "viewer"
            client.login(actor)
            client.login("qa")
            client.post(actor, dict(op="intake.projects", actor="qa"), status=400)
            client.post(actor, dict(op="intake.projects"), body=b"unexpected", status=413)
            client.post(actor, dict(op="intake.put", id="1"*32, project=JB,
                                    position=0, offset=0, digest=sha(b"one")), status=400)
            client.post(actor, dict(op="intake.projects"), endpoint="submit", status=400)
            self.assertFalse(f.a.one("SELECT 1 FROM collection_batches"))
            ref = client.begin(actor, [("file.txt", b"one")])
            client.put(actor, ref, 0, 0, b"one")
            plan = client.post("qa", dict(op="collection.planCut", project=JB))
            self.assertEqual(plan["counts"], {"received": 1})
            cut = client.post("qa", dict(op="collection.freeze", project=JB,
                                         pin=plan["pin"], nonce=uuid4().hex))
            row = client.post("qa", dict(op="collection.snapshot", cut=cut["cut"], cursor=0))
            self.assertEqual(row["entries"][0]["path"], "file.txt")
            for key in (cut["cut"], "0" * 32):
                client.post(actor, dict(op="collection.snapshot", cut=key, cursor=0), status=404)

            def remove_custodian(pos):
                f.lab.before_chunk = None
                revoke(f.a, "qa")

            f.lab.before_chunk = remove_custodian
            with self.assertRaises(IncompleteRead):
                client.status(actor, ref)
            client.status(actor, ref, 403)
            self.assertFalse(client.post(actor, dict(op="intake.projects"))["projects"])

    def test_length_limit_and_binary_only(self):
        from base64 import urlsafe_b64encode
        from http.client import HTTPSConnection

        with TemporaryDirectory() as root, vault(Path(root)/"profiles") as f:
            client = Desk(f.profiles)
            client.login("viewer")
            ref = client.begin("viewer", [("file.txt", b"one")])
            profile, ctx = client.accounts["viewer"]
            meta = dict(op="intake.put", **ref, position=0, offset=0, digest=sha(b"one"))
            conn = HTTPSConnection("127.0.0.1", profile["port"], context=ctx, timeout=8)
            try:
                conn.request("POST", "/desk/team", headers={
                    "Content-Type": "application/octet-stream",
                    "Prytaneia-Metadata": urlsafe_b64encode(encode(meta).encode()).decode(),
                    "Content-Length": str(CHUNK + 1),
                    "Authorization": "Bearer " + profile["session"],
                })
                self.assertEqual(conn.getresponse().status, 413)
            finally:
                conn.close()
            client.post("viewer", meta, status=400)
            client.post("viewer", dict(meta, id="0"*32), body=b"one", status=404)
            client.post("viewer", dict(meta, digest=sha(b"two")), body=b"one", status=409)
            self.assertEqual(client.status("viewer", ref)["missing"], 1)


class DeliveryCrash(unittest.TestCase):
    def test_abrupt_process_loss_before_and_after_sql_commit(self):
        # The child exits between fsync and acknowledgement. No finally blocks
        # run, so reopening really exercises SQLite and stale-object recovery.
        import subprocess
        import sys

        script = """
import os, sys
from io import BytesIO
from office_authority import Office, Offline
from office_collection import handle
from office_files import sha
from qa_team_vault import _new

a = Office(sys.argv[1], Offline(), workers=0)
_new(a, {"scenario":"power"})
ref = dict(id="1"*32, project="lib-jb")
route = handle(a, "viewer", dict(op="intake.projects"))["projects"][0]["route"]
handle(a, "viewer", dict(op="intake.begin", **ref, route=route, note="", purpose="", current="",
       files=[dict(path="selected.txt", size=4, digest=sha(b"data"))]))
def stop(point):
    if point == sys.argv[2]:
        os._exit(43)
a.fault = stop
handle(a, "viewer", dict(op="intake.put", **ref, position=0, offset=0,
       digest=sha(b"data")), BytesIO(b"data"))
"""
        for phase in ("before_commit", "after_commit"):
            with self.subTest(phase=phase), TemporaryDirectory() as root:
                result = subprocess.run([sys.executable, "-SB", "-c", script, root, phase],
                                        cwd=Path(__file__).parent, timeout=15, check=False)
                self.assertEqual(result.returncode, 43)
                a = Office(root, Offline(), workers=0)
                try:
                    ref = dict(project=JB, id="1"*32)
                    proof = handle(a, "viewer", dict(op="intake.status", **ref))
                    if phase == "before_commit":
                        self.assertEqual(proof["missing"], 1)
                        self.assertIsNone(proof["items"][0]["receipt"])
                        handle(a, "viewer", dict(op="intake.put", **ref, position=0, offset=0,
                                                 digest=sha(b"data")), BytesIO(b"data"))
                    else:
                        self.assertEqual(proof["received"], 1)
                    self.assertEqual(a.collection_store(JB).read(sha(b"data")), b"data")
                    self.assertEqual(a.one(
                        "SELECT count(*) FROM changes WHERE kind='collection-received'"
                    )[0], 1)
                    check(a.db)
                finally:
                    a.stop()
