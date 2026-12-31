"""Synthetic publication tests with no model, login, job service or transport."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, main

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from clock_runtime import ROOT
from central import Rejected
from event_chain import run
from office_library import digest
from office_observer import Observer
from office_publication import PublicationTurn
from qa_quiet import Clock, lab
from test_office_observer import REF, Snapshot, Script, choice


class Publication(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=ROOT))) / "office"
        self.clock = Clock()
        self.source = Snapshot(self.clock)
        self.peer = Script()

    def office(self, resume=False):
        return lab(self.root, self.clock, self.source, resume=resume)

    def listener(self, f):
        f.host.connection("model", True)
        observer = Observer(f.host, self.peer)
        return PublicationTurn(observer, "qa", REF)

    def test_no_unrelated_or_global_event_can_initiate_the_watch(self):
        with self.office() as f:
            listen = self.listener(f)
            self.assertIsNone(listen.wait_once(0))
            f.host.changed(source="authority", ref=REF, event="role")
            f.host.changed(source="evidence", event="availability")
            f.host.changed(source="evidence", ref=digest("other"), event="other")
            self.assertIsNone(listen.wait_once(0))
            self.assertFalse(f.app.one("SELECT count(*) FROM focus")[0])
            self.assertFalse(self.peer.calls or f.host.frames or self.source.history)

    def test_first_notice_is_durable_before_listener_starts(self):
        with self.office() as f:
            event = dict(source="evidence", ref=REF, event="released")
            first = f.host.changed(**event)
        with self.office(resume=True) as f:
            listen = self.listener(f)
            self.assertEqual(listen.wait_once(0), "open")
            self.assertEqual(len(self.source.history), 5)
            self.assertEqual(f.host.changed(**event), first)
            self.assertIsNone(listen.wait_once(0))
            self.assertEqual(self.peer.calls, 5)
            self.assertFalse(f.spaces._live or f.host.frames)

    def test_transient_source_rechecks_only_on_a_new_signal(self):
        with self.office() as f:
            listen = self.listener(f)
            f.host.connection("erp", False)
            f.host.changed(source="evidence", ref=REF, event="released")
            self.assertEqual(listen.wait_once(0), "offline")
            self.assertIsNone(listen.wait_once(0))
            self.assertFalse(self.peer.calls or self.source.history)
            f.host.connection("erp", True)
            self.assertEqual(listen.wait_once(0), "open")

    def test_disabled_and_expired_grant_cannot_start(self):
        with self.office() as f:
            listen = self.listener(f)
            self.source.change("revoked")
            f.host.changed(source="evidence", ref=REF, event="revoked")
            self.assertEqual(listen.wait_once(0), "denied")
            self.source.change("open")
            f.host.connection("chat", False)
            self.assertIsNone(listen.wait_once(0))
            self.clock.now = self.source.until
            f.host.changed(source="evidence", ref=REF, event="expired")
            with self.assertRaises(Rejected):
                # A new invalid subscriber must not inherit an old watch.
                self.listener(f)
            self.assertFalse(self.peer.calls or self.source.history or f.host.frames)

    def test_background_preemption_invalidates_inflight_answer(self):
        with self.office() as f, ThreadPoolExecutor(1) as executor:
            started, release = Event(), Event()
            def plan(messages, schema, current):
                started.set()
                if not release.wait(2):
                    raise TimeoutError
                self.assertFalse(current())
                return choice("demand")
            self.peer.policy = plan
            listen = self.listener(f)
            ready = Event()
            result = executor.submit(listen.wait_once, 2, ready)
            self.assertTrue(ready.wait(1))
            f.host.changed(source="evidence", ref=REF, event="released")
            self.assertTrue(started.wait(1))
            with f.host.foreground():
                release.set()
                self.assertEqual(result.result(3), "stale")
            self.assertFalse(self.source.history or f.host.frames)
            self.assertFalse(f.app.one("SELECT count(*) FROM focus WHERE case_id IS NOT NULL")[0])

    def test_mandatory_deadline_precedes_initial_discovery(self):
        with self.office() as f:
            # The mandatory source is bound to the same authorized ref.
            job, due = f.schedule(ref=REF)
            f.shut_desks()
            listen = self.listener(f)
            f.host.changed(source="evidence", ref=REF, event="released")
            self.clock.now = due
            listen.wait_once(0)
            self.assertEqual(len(f.host.frames), 1)
            self.assertEqual(self.peer.calls, 0)
            self.assertEqual(listen.wait_once(0), "open")
            self.assertEqual(len(f.host.frames), 1)
            self.assertTrue(f.app.one("SELECT 1 FROM quiet_jobs WHERE id=?", (job,)))

    def test_published_work_runs_after_all_desks_close(self):
        seq = run(self.peer, rollover=True)
        self.assertEqual([r["state"] for r in seq], ["open", "resolved", "reopened", "revoked"])
        self.assertEqual([r["version"] for r in seq], [1,2,3,3])
        self.assertEqual(self.peer.calls, 15)
        self.assertTrue(all(r["changed_while_closed"] and r["duplicate_silent"] and
                            r["foreground_yield"] and r["case"] == 1 and not r["synthetic_frames"]
                            for r in seq))
        self.assertEqual(len({r["trigger"] for r in seq}), 4)

    def test_ref_and_timeout_bounds(self):
        with self.office() as f:
            listen = self.listener(f)
            with self.assertRaises(Rejected):
                PublicationTurn(listen.observer, "qa", "tool-input")
            for val in (-1, float("nan"), float("inf"), True, "30", 31):
                with self.subTest(val=val), self.assertRaises(Rejected):
                    listen.wait_once(val)


if __name__ == "__main__":
    main()
