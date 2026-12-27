"""Prepared first delivery. Test only synthetic records in throwaway stores."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
import os
import sqlite3
import unittest

from central import Rejected
import office_archive as arc
from office_authority import Office, Offline
from office_files import sha
from office_library import commit, preview, receipt, board
from office_public import snapshot
from office_storage import backup, restore, release_restore, referenced_blobs
from qa_team_vault import _new
from test_team_office import action, collect

JB = "lib-jb"
PRK = "lib-prk"
DATA = [("受控/说明.txt", b"new"), ("旧/说明.txt", b"old"), ("原件/备份.txt", b"new")]


def records(files=DATA):
    return [dict(path=p, size=len(raw), digest=sha(raw)) for p, raw in files]


class FirstDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.a = Office(self.path / "live", Offline(), workers=0)
        self.addCleanup(lambda: self.a and self.a.stop())
        _new(self.a, {"test": True})

    def open(self, files=DATA, person="qa", project=JB):
        rows = records(files)
        plan = arc.preview(self.a, person, project, rows)
        r = arc.begin(self.a, person, project, rows, plan["pin"], uuid4().hex)
        return self.a, person, r["id"], r["pin"]

    def accept(self):
        args = self.open()
        for _, body in DATA[:2]:
            arc.receive(*args, sha(body), BytesIO(body))
        res = arc.seal(*args, uuid4().hex)
        self.assertEqual(res["state"], "sealed")
        return args

    def write(self, actor, intent):
        p = preview(self.a, None, actor, "desk", intent)
        nonce = uuid4().hex
        ack = commit(self.a, None, actor, "desk", nonce, p["pin"], intent)
        self.assertEqual(receipt(self.a, actor, nonce, p["pin"]), ack)
        return ack["entries"][0]

    def test_invalid_or_ambiguous_manifest(self):
        for bad in (
            "/a.txt",
            "e:/a.txt",
            "a//b.txt",
            "x\\b.txt",
            "../a.txt",
            "a/./b.txt",
            "a/~$1.docx",
            "abc\u202e.txt",
            "a.ps1",
            "NUL.pdf",
            "ab/ＣＯＭ２.txt",
            "x／y.txt",
            ".a.pdf",
        ):
            with self.subTest(bad=bad), self.assertRaises(Rejected):
                arc.manifest(JB, records([(bad, b"1")]))
        for rows in (
            [],
            records() * 2,
            records([("aa.txt", b"a"), ("ＡＡ.TXT", b"b")]),
            records([("X.txt", b"a"), ("x.txt/y.pdf", b"b")]),
            [dict(records()[0], size=False)],
            [dict(records()[0], size=arc.MAX_FILE + 1)],
            [dict(records()[0], owner="qa")],
            [records()[0], dict(records()[1], digest=records()[0]["digest"], size=4)],
        ):
            with self.assertRaises(Rejected):
                arc.manifest(JB, rows)
        self.assertEqual(
            arc.manifest(JB, records())[0], arc.manifest(JB, records()[::-1])[0]
        )
        self.assertNotEqual(
            arc.manifest(JB, records())[0], arc.manifest(PRK, records())[0]
        )

    def test_singleton_dedup_resume_no_premature_visibility(self):
        args = self.open()
        self.assertEqual(args, self.open(DATA[::-1]))
        r = arc.status(*args)
        self.assertEqual(
            (r["names"], r["unique"], r["conflicts"], r["logical"], r["bytes"]),
            (3, 2, 1, 9, 6),
        )
        with self.assertRaises(Rejected):
            self.open([("other.txt", b"x")])
        for bad in (b"", b"different", b"old"):
            with self.assertRaises(Rejected):
                arc.receive(*args, sha(b"new"), BytesIO(bad))
        got = arc.receive(*args, sha(b"new"), BytesIO(b"new"))
        self.assertEqual(got, arc.receive(*args, sha(b"new"), BytesIO(b"new")))
        self.assertEqual(arc.status(*args)["missing"], [sha(b"old")])
        for fn, params in (
            (arc.seal, [uuid4().hex]),
            (arc.original, [1]),
            (arc.listing, []),
        ):
            with self.assertRaises(Rejected):
                fn(*args, *params)
        self.assertEqual(board(self.a, "viewer")["entries"], [])
        self.assertEqual(self.a.workspace("qa"), [])
        self.assertEqual(self.a.one("SELECT count(*) FROM versions")[0], 0)
        self.assertEqual(snapshot(self.a)["rows"], [])

    def test_forbidden_other_company_and_self_elevation(self):
        args = self.accept()
        for who in ("viewer", "clerk", "manager", "editor", "planner", "bookkeeper"):
            with self.assertRaises(Rejected):
                arc.listing(self.a, who, *args[2:])
            with self.assertRaises(Rejected):
                arc.preview(self.a, who, JB, records())
        with self.assertRaises(Rejected):
            arc.status(*args[:-1], "0" * 64)
        other = self.open(person="editor", project=PRK)
        self.assertEqual(arc.status(*other)["received"], 0)
        self.assertEqual(len(arc.status(*other)["missing"]), 2)
        self.assertEqual(arc.listing(*args, query="备份")["entries"][0]["copies"], 2)

    def test_two_racing_starts_and_transfers_share_single_receipt(self):
        def start(_):
            return self.open()

        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = list(pool.map(start, range(8)))
            self.assertEqual(len({j[2] for j in jobs}), 1)
            results = list(
                pool.map(lambda j: arc.receive(*j, sha(b"new"), BytesIO(b"new")), jobs)
            )
            self.assertEqual(len({r["receipt"] for r in results}), 1)
        self.assertEqual(self.a.one("SELECT count(*) FROM archive_batches")[0], 1)
        self.assertIsNone(self.a.one("PRAGMA foreign_key_check"))

    def test_crash_edges_then_backup_and_fenced_restore(self):
        args = self.open()

        def fail(point):
            def hook(actual):
                if actual == point:
                    raise RuntimeError("synthetic fault")

            return patch.object(self.a, "fault", hook)

        for point, n in (("before_commit", 0), ("after_commit", 1)):
            with fail(point), self.assertRaises(RuntimeError):
                arc.receive(*args, sha(b"new"), BytesIO(b"new"))
            self.assertEqual(arc.status(*args)["received"], n)
        self.a.stop()
        self.a = Office(self.path / "live", Offline(), workers=0)
        args = self.a, *args[1:]
        self.assertEqual(arc.status(*args)["missing"], [sha(b"old")])
        arc.receive(*args, sha(b"old"), BytesIO(b"old"))
        with fail("before_commit"), self.assertRaises(RuntimeError):
            arc.seal(*args, uuid4().hex)
        self.assertEqual(arc.status(*args)["state"], "receiving")
        with fail("after_commit"), self.assertRaises(RuntimeError):
            arc.seal(*args, uuid4().hex)
        result = arc.status(*args)
        self.assertEqual(result["state"], "sealed")
        self.assertEqual(arc.seal(*args, uuid4().hex), result)
        self.assertEqual(len(referenced_blobs(self.a.db)), 2)
        for k in referenced_blobs(self.a.db):
            os.utime(self.a.store.path(k), (1, 1))
        self.assertEqual(self.a.collect_orphans(60), 0)
        src, dest = self.path / "backup", self.path / "restored"
        pin = backup(self.a, src)
        restore(src, dest, pin)
        with self.assertRaises(ValueError):
            Office(dest, Offline(), workers=0)
        release_restore(dest, src, pin)
        check = Office(dest, Offline(), workers=0)
        try:
            self.assertEqual(arc.status(check, *args[1:]), result)
            self.assertEqual(check.store.read(sha(b"old")), b"old")
        finally:
            check.stop()

    def test_corruption_blocks_seal_and_backup(self):
        args = self.open()
        for _, data in DATA[:2]:
            arc.receive(*args, sha(data), BytesIO(data))
        self.a.store.path(sha(b"old")).write_bytes(b"bad")
        with self.assertRaises(Rejected):
            arc.seal(*args, uuid4().hex)
        with self.assertRaises(Rejected):
            backup(self.a, self.path / "bad")
        self.assertEqual(arc.status(*args)["state"], "receiving")

    def test_consented_recovery_never_replaces_accepted_batch(self):
        args = self.open()
        arc.receive(*args, sha(b"old"), BytesIO(b"old"))
        with self.assertRaises(Rejected):
            arc.abandon(*args, "  ", uuid4().hex)
        abandoned = arc.abandon(*args, "合成清单选错", uuid4().hex)
        self.assertEqual(abandoned["state"], "abandoned")
        self.assertEqual(referenced_blobs(self.a.db), set())
        with self.assertRaises(Rejected):
            arc.receive(*args, sha(b"new"), BytesIO(b"new"))
        accepted = self.accept()
        with self.assertRaises(Rejected):
            arc.abandon(*accepted, "不可撤销正式接收", uuid4().hex)

    def test_archive_filed_once_via_gated_review_and_release(self):
        args = self.accept()
        entry = arc.listing(*args, query="备份")["entries"][0]
        intent = collect(
            "签收文件", dict(archive=args[2], pin=args[3], position=entry["position"])
        )
        draft = self.write("qa", intent)
        self.assertEqual(arc.status(*args)["filed"], 1)
        self.assertEqual(len(arc.listing(*args, pending=True)["entries"]), 1)
        self.assertEqual(self.a.workspace("qa"), [])
        with self.assertRaises(Rejected):
            self.write("qa", intent)
        with self.assertRaises(Rejected):
            self.write("qa", action("review", draft))
        self.write("planner", action("review", draft))
        self.write("planner", action("publish", draft))
        self.assertEqual(self.a.read("viewer", draft["doc"]), b"new")
        self.assertEqual(snapshot(self.a)["rows"], [])
        backup(self.a, self.path / "linked")

    def test_formal_library_search_remains_scoped_past_legacy_limit(self):
        from office_library import library_page

        for i in range(126):
            self.write("qa", collect(f"合成文档{i:03}", f"合成内容{i}"))
        page = board(self.a, "planner")
        self.assertEqual(len(page["entries"]), 120)
        self.assertTrue(page["more"])
        self.assertEqual(
            len(library_page(self.a, "planner", page["next"])["entries"]), 6
        )
        self.assertEqual(
            library_page(self.a, "planner", query="文档000")["entries"][0]["title"],
            "合成文档000",
        )
        self.assertFalse(library_page(self.a, "viewer", query="文档000")["entries"])
        self.assertFalse(library_page(self.a, "editor", query="文档000")["entries"])
        with self.assertRaises(Rejected):
            library_page(self.a, "viewer", page["next"])

    def test_can_search_beyond_first_page(self):
        rows = [(f"目录/例子{i:04}.txt", b"demo") for i in range(351)]
        args = self.open(rows)
        arc.receive(*args, sha(b"demo"), BytesIO(b"demo"))
        arc.seal(*args, uuid4().hex)
        pos = []
        cursor = 0
        while cursor is not None:
            result = arc.listing(*args, cursor)
            pos.extend(i["position"] for i in result["entries"])
            cursor = result["next"]
        self.assertEqual(pos, list(range(351)))
        self.assertEqual(
            arc.listing(*args, query="0350")["entries"][0]["position"], 350
        )

    def test_capacity_refusal_does_not_consume_the_project_slot(self):
        store = self.a.store
        store.limit = 6
        plan = arc.preview(self.a, "qa", JB, records())
        store.install(BytesIO(b"x"))
        with self.assertRaises(Rejected) as denied:
            arc.begin(self.a, "qa", JB, records(), plan["pin"], uuid4().hex)
        self.assertEqual(denied.exception.status, 507)
        with self.assertRaises(Rejected):
            arc.preview(self.a, "qa", JB, records())
        self.assertEqual(arc.overview(self.a, "qa", JB)["state"], "new")
        store.limit = 7
        args = self.open()
        arc.receive(*args, sha(b"new"), BytesIO(b"new"))
        self.assertEqual(arc.preview(self.a, "qa", JB, records())["received"], 1)
        arc.receive(*args, sha(b"old"), BytesIO(b"old"))
        arc.seal(*args, uuid4().hex)
        self.assertEqual(store.used(), 7)

    def test_audit_event_without_its_archive_row_blocks_backup(self):
        self.accept()
        with self.a.tx():
            self.a.event("archive-received", "invalid", "qa")
        with self.assertRaisesRegex(ValueError, "Detached"):
            backup(self.a, self.path / "damaged")

    def test_schema_and_ledger_damage_are_not_silently_migrated(self):
        self.accept()
        with self.assertRaises(sqlite3.IntegrityError), self.a.db:
            self.a.db.execute("UPDATE archive_files SET path='other.txt'")
        with self.assertRaises(sqlite3.IntegrityError), self.a.db:
            self.a.db.execute(
                "UPDATE archive_batches SET state='receiving',closed=NULL"
            )
        self.a.stop()
        self.a = None
        with sqlite3.connect(self.path / "live/ledger.sqlite") as conn:
            conn.execute("DROP INDEX one_first_archive")
        with self.assertRaises(ValueError):
            Office(self.path / "live", Offline(), workers=0)
