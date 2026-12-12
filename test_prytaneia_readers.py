"""Synthetic compatibility checks across the original demo and authenticated office."""

import tempfile
import unittest
from pathlib import Path

from central import Central, Rejected
from inference import Extractive
from office_authority import Office
from test_alpha_files import Fixture


class ReaderTests(Fixture):
    def test_both_public_read_spellings_follow_current_rights(self):
        self.right("p:p1", "read")
        self.publish(b"fixture")
        task = self.app.follow_field("p1", self.d, "delivery", None, 90, 2, "read")[
            "task"
        ]
        version = self.app.get_field("p0", self.d, "delivery")["version"]
        self.app.set_field(
            "p0", self.d, "delivery", version, "synthetic value", 0, "post"
        )
        self.assertEqual(self.app.inbox("p1", 0)[0]["text"], "synthetic value")
        self.right("p:p1", "read", active=False)
        self.assertIsNone(self.app.inbox("p1", 0)[0]["text"])
        self.assertEqual(self.app.inbox("p1", 0), self.app.messages("p1"))
        self.assertEqual(self.app.task("p1", task), self.app.report("p1", task))
        self.assertIsNone(self.app.task("p1", task)["objective"])

    def test_legacy_methods_are_not_a_second_writer_or_directory(self):
        self.publish()
        self.app.fact("p0", self.d, "delivery", "private", 0, "post")
        before = self.app.checkpoint()
        self.assertRaises(Rejected, self.app.facts, "office", self.d)
        command = dict(
            op="say",
            id="old",
            case="old",
            topic="delivery",
            scope="team",
            expected=0,
            text="fixture",
        )
        self.assertRaises(Rejected, self.app.command, "sales", command)
        self.assertEqual(self.app.checkpoint(), before)
        self.assertEqual(self.app.one("SELECT count(*) FROM commands")[0], 0)


class MigrationTests(unittest.TestCase):
    def test_identical_names_do_not_transfer_ownership_of_legacy_desk_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "service"
            root.mkdir(mode=0o700)
            legacy = Central(root / "ledger.sqlite", Extractive(), 1)
            try:
                legacy.command(
                    "sales",
                    dict(
                        op="say",
                        case="old",
                        scope="team",
                        topic="date",
                        expected=0,
                        text="test",
                        id="demo",
                    ),
                )
                job = legacy.command(
                    "sales",
                    dict(
                        op="ask",
                        case="old",
                        topics=["date"],
                        text="legacy",
                        id="old",
                        wait=True,
                    ),
                )["task"]
                with legacy.cv:
                    self.assertTrue(
                        legacy.cv.wait_for(
                            lambda: bool(legacy.inbox("sales", 0)), timeout=3
                        )
                    )
                self.assertTrue(legacy.facts("sales", "old"))
            finally:
                legacy.stop()
            app = Office(root)
            try:
                app.seed(["sales"], {"internal": ["sales"]})
                self.assertEqual(app.inbox("sales", 0), [])
                for read in (app.task, app.report):
                    self.assertRaises(Rejected, read, "sales", job)
                self.assertRaises(Rejected, app.cancel, "sales", job, "close")
                self.assertEqual(
                    app.one("SELECT state FROM tasks WHERE id=?", (job,))[0], "answered"
                )
                self.assertEqual(app.one("SELECT count(*) FROM mail")[0], 1)
                self.assertTrue((root / "ledger.pre-alpha.sqlite").is_file())
            finally:
                app.stop()
