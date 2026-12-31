"""Finite fault tests. All rows, clocks, desks and receipts are synthetic."""

from dataclasses import replace
from datetime import datetime, timedelta
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import Rejected, encode
from office_files import key
from office_library import commit, preview
from office_quiet import QuietHost
from office_reminders import REMINDER, current
from office_resume import ZONE, DAY, start
from qa_quiet import QA_PROJECT, Clock, Readings, Lab, lab, concurrent_desks
from test_team_office import action, collect
from test_office_workflow import note


class Quiet(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "office"
        self.clock = Clock()
        self.readings = Readings(self.clock)

    def live(self, **kw):
        return lab(self.root, self.clock, self.readings, **kw)

    def test_native_clarification_receipt_replay_cancel_and_scope(self):
        with self.live() as f:
            host = f.host
            ref = self.readings.change()
            when = datetime.fromtimestamp(self.clock()+120, ZONE)
            who, other = f.employee(), f.employee("planner")
            spec = dict(source="evidence")
            for name, answer in (("ref", ref), ("day", when.strftime("%Y-%m-%d")),
                                 ("clock", "15:00"), ("zone", "UTC+08:00")):
                self.assertIn("ask", host.preview(who, **spec))
                self.assertEqual(host.view(who), [])
                spec[name] = answer
            spec["clock"] = when.strftime("%H:%M")
            for invalid in (dict(clock="下午"), dict(clock="24:15"), dict(day="今天"),
                            dict(zone="UTC"), dict(ref="owner")):
                with self.assertRaises(Rejected):
                    host.preview(who, **dict(spec, **invalid))
            plan = host.preview(who, **spec)
            with self.assertRaises(Rejected):
                host.register(other, "same", plan)
            self.readings.change()
            with self.assertRaises(Rejected):
                host.register(who, "same", plan)
            plan = host.preview(who, **spec)
            job = host.register(who, "same", plan)
            self.assertEqual(job, host.register(who, "same", plan))
            for changed in (replace(plan, pin="f"*64), replace(plan, due=plan.due+1)):
                with self.assertRaises(Rejected):
                    host.register(who, "same", changed)
            with self.assertRaises(Rejected):
                host.register(who, "second", plan)
            self.assertEqual(host.view(other), [])
            with self.assertRaises(Rejected):
                host.cancel(other, job)
            host.cancel(who, job)
            self.clock.now = plan.due
            self.assertEqual(host.step(), ())
            self.assertEqual(host.view(who)[0]["state"], "cancelled")
            self.assertNotIn(ref, encode(host.view(who)))
            self.assertFalse(host.frames)

    def test_real_office_sources_require_two_publications_and_current_rights(self):
        with self.live() as f:
            def apply(who, intent):
                session = f.employee(who)
                fields = preview(f.app, None, who, session.login, intent)
                result = commit(f.app, None, who, session.login, key(), fields["pin"], intent)
                return result["entries"][0]

            def day(n):
                return (datetime.fromtimestamp(self.clock(), ZONE) + timedelta(days=n)).date().isoformat()

            for who, side, n in (("qa", "销售", 2), ("clerk", "仓库", 4)):
                row = apply(who, collect(side, note(side, date=day(n), through=day(9)),
                                         category="delivery"))
                self.assertFalse(current(f.app, "qa", QA_PROJECT))
                for op in ("review", "publish"):
                    apply("planner", action(op, row))
            (eligible,) = current(f.app, "qa", QA_PROJECT)
            _, at = f.schedule(ref=eligible.matter, source="office")
            f.shut_desks()
            f.host.connection("erp", False)
            self.clock.now = at
            self.assertEqual(f.host.step()[0].result, "accepted")
            self.assertEqual(f.host.frames[0][1], REMINDER)
            self.assertEqual(self.readings.calls, 0)
            self.assertFalse(f.spaces._live)

    def test_R01_overnight_repeat_cursor_refresh_and_one_coalesced_notice(self):
        self.clock.now = start(self.clock()) + DAY - 90
        with self.live() as f:
            _, at = f.schedule(label="one", delay=240)
            f.schedule(label="two", delay=240)
            f.shut_desks()
            n = self.readings.calls
            for _ in range(15):
                self.assertFalse(f.host.step())
            self.assertEqual(n, self.readings.calls)
            ref = self.readings.change(label="one")
            event = dict(event="evt-01", source="evidence", ref=ref)
            cursor = f.host.changed(**event)
            self.assertEqual(cursor, f.host.changed(**event))
            with self.assertRaises(Rejected):
                f.host.changed(**dict(event, ref="a"*64))
            self.assertFalse(f.host.step())
            self.clock.now += 90
            self.assertFalse(f.host.step())
            self.assertGreater(self.readings.calls, n)
        with self.live(resume=True, active=False) as f:
            self.assertEqual(cursor, f.host.health()["cursor"])
            self.assertEqual(cursor, f.host.changed(**event))
            f.host.connection("chat", True)
            f.host.connection("erp", True)
            self.clock.now = at
            (receipt,) = f.host.step()
            self.assertEqual(receipt, f.host.lookup(receipt.ticket))
            self.assertFalse(f.host.step())
            self.assertEqual(f.host.frames, [(receipt.ticket, REMINDER)])
            self.assertEqual([i["state"] for i in f.host.view(f.employee())], ["accepted"]*2)

    def test_R02_hard_exit_at_three_transaction_boundaries(self):
        for phase in ("intent", "admitted", "recorded"):
            with self.subTest(phase=phase):
                root = self.root.parent / phase
                child = subprocess.run([sys.executable, "-ISB", str(Path(__file__).resolve()),
                                        "--crash", str(root), phase], timeout=10, check=False)
                self.assertEqual(child.returncode, 71)
                clock = Clock()
                readings = Readings(clock)
                readings.change()
                clock.now += 100
                with lab(root, clock, readings, resume=True) as f:
                    status = "accepted" if phase == "recorded" else "unknown"
                    ticket = f.app.one("SELECT ticket FROM central_notices")[0]
                    for _ in range(2):
                        self.assertFalse(f.host.step())
                        self.assertEqual(f.host.lookup(ticket).result, status)
                    self.assertEqual(f.host.health()["unsettled"], int(status == "unknown"))
                    self.assertEqual(f.host.unsettled(), (ticket,) if status == "unknown" else ())
                    self.assertEqual(f.host.view(f.employee())[0]["state"], status)
                    if status == "unknown":
                        with self.assertRaises(Rejected):
                            f.schedule(ref=readings.change(), label="arbitrary-second")
                    self.assertFalse(f.host.frames)

    def test_lost_ack_no_repeat_on_missing_or_revised_evidence(self):
        with self.live() as f:
            _, self.clock.now = f.schedule()
            def lost(point):
                if point == "quiet.admitted":
                    raise OSError
            f.app.fault = lost
            (receipt,) = f.host.step()
            self.assertEqual(receipt.result, "unknown")
            self.assertEqual(f.host.lookup("absent").result, "unknown")
            self.assertEqual(len(f.host.frames), 1)
            self.clock.now += 301
            f.host.changed(source="evidence", event="subsequent", ref=self.readings.change())
            self.assertFalse(f.host.step())
            self.assertEqual(f.host.lookup(receipt.ticket), receipt)
            self.assertEqual(len(f.host.frames), 1)

    def test_R03_offline_capabilities_have_independent_boundaries(self):
        with self.live() as f:
            h = f.host
            _, self.clock.now = f.schedule()
            h.connection("erp", False)
            self.assertFalse(h.step())
            self.assertEqual(h.view(f.employee())[0]["state"], "offline")
            h.connection("chat", False)
            h.connection("erp", True)
            self.assertFalse(h.step())
            self.assertEqual(h.health()["offline"], ["chat", "model"])
            self.readings.rows.clear()
            h.connection("chat", True)
            self.assertFalse(h.step())
            self.assertEqual(h.view(f.employee())[0]["state"], "revoked")
            self.assertEqual(h.health()["offline"], ["model"])
            self.assertFalse(h.frames)

    def test_reject_rebinding_and_recheck_at_last_local_handoff(self):
        with self.live() as f:
            _, self.clock.now = f.schedule()
            def withdraw(point):
                if point == "quiet.intent":
                    chat = f.directory.chats["qa"]
                    f.directory.chats["qa"] = replace(chat, generation=chat.generation+1)
            f.app.fault = withdraw
            self.assertEqual(f.host.step()[0].result, "withheld")
            self.assertFalse(f.host.frames)
            with self.assertRaises(Rejected):
                f.host.view(f.employee())

    def test_R04_finished_expired_and_unregistered_remain_quiet(self):
        with self.live() as f:
            _, at = f.schedule()
            f.schedule(label="offline")
            f.shut_desks()
            ref = self.readings.change(state="done")
            f.host.changed(source="evidence", ref=ref, event="done")
            self.assertFalse(f.host.step())
            f.host.connection("chat", False)
            self.clock.now = at
            self.assertFalse(f.host.step())
            self.clock.now += 301
            f.host.connection("chat", True)
            self.assertFalse(f.host.step())
            self.assertEqual(sorted(x["state"] for x in f.host.view(f.employee())),
                             ["done", "expired"])
            self.assertFalse(f.host.frames)

    def test_late_claim_cannot_overwrite_changed_or_cancelled_work(self):
        with self.live() as f:
            _, at = f.schedule()
            self.clock.now = at
            old = f.host._take()
            ref = f.readings.change(state="done")
            f.host.changed(source="evidence", ref=ref, event="authoritative")
            self.assertFalse(f.host.step())
            f.host._check(old)
            self.assertEqual(f.host.view(f.employee())[0]["state"], "done")

    def test_bounded_retries_and_no_expired_catch_up(self):
        with self.live() as f:
            _, self.clock.now = f.schedule()
            self.readings.online = False
            for delay in (0, 10, 20):
                self.clock.now += delay
                self.assertFalse(f.host.step())
            n = self.readings.calls
            for _ in range(10):
                self.assertFalse(f.host.step())
            self.assertEqual(self.readings.calls, n)
            self.clock.now += 300
            self.readings.online = True
            self.assertFalse(f.host.step())
            self.assertEqual(f.host.view(f.employee())[0]["state"], "expired")

    def test_disabled_session_and_missing_checkpoint_fail_closed(self):
        with self.live() as f:
            with self.assertRaises(Rejected):
                QuietHost(f.spaces, f.directory, bot="sample").open()
            token = f.app._session_check.set(lambda *_: None)
            try:
                with self.assertRaises(Rejected):
                    f.host.step()
            finally:
                f.app._session_check.reset(token)
            with f.app.tx():
                f.app.db.execute("DELETE FROM quiet_checkpoint")
        broken = Lab(self.root, self.clock, self.readings, resume=True)
        try:
            with self.assertRaises(Rejected):
                broken.host.open()
            self.assertEqual(broken.host.health(), dict(degraded="recovery", maintenance=True))
        finally:
            broken.close()

    def test_boot_with_offline_directory_rechecks_exact_route(self):
        with self.live() as f:
            _, self.clock.now = f.schedule()
        recovered = Lab(self.root, self.clock, self.readings, resume=True)
        try:
            recovered.directory.online = False
            h = recovered.host
            h.open()
            h.connection("erp", True)
            h.connection("chat", True)
            self.assertFalse(h.step())
            recovered.directory.online = True
            h.changed(source="authority", event="back")
            self.assertEqual(h.step()[0].result, "accepted")
        finally:
            recovered.close()

    def test_clock_rewind_expiry_and_no_registration_with_lost_authority(self):
        with self.live() as f:
            ref = self.readings.change()
            def withdraw(step):
                if step == "before_commit":
                    self.readings.rows.clear()
            session = f.employee()
            f.app.fault = withdraw
            with self.assertRaises(Rejected):
                f.schedule(ref=ref)
            self.assertEqual(f.host.view(session), [])
            self.clock.now -= 1
            with self.assertRaises(Rejected):
                f.host.step()
            self.assertEqual(f.host.health()["degraded"], "clock")

    def test_late_optional_suggestion_cannot_postpone_due_time(self):
        def review(_version, _stop):
            self.clock.now = due
            self.readings.change()
            return "silence"

        with self.live(review=review) as f:
            _, due = f.schedule()
            self.readings.change(state="review")
            f.host.connection("model", True)
            self.assertEqual(f.host.step()[0].result, "accepted")
            self.assertEqual(len(f.host.frames), 1)

    def test_cooldown_ignores_later_completion(self):
        with self.live() as f:
            _, first = f.schedule()
            _, second = f.schedule(label="next", delay=180)
            self.clock.now = first
            self.assertEqual(f.host.step()[0].result, "accepted")
            self.clock.now = second
            self.assertFalse(f.host.step())
            self.assertEqual(f.host.health()["next_at"], first + 300)
            self.readings.change(label="next", state="done")
            self.clock.now = first + 300
            self.assertFalse(f.host.step())
            self.assertEqual(len(f.host.frames), 1)

    def test_R05_ten_office_readers_and_durable_backlog(self):
        results = concurrent_desks(self.root)
        self.assertEqual(results["desks"], 10)
        self.assertEqual(results["missed"], 0)
        self.assertEqual(results["outstanding"], 0)
        self.assertEqual(results["admissions"], 6)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "--crash":
        unittest.main()
    root = Path(sys.argv[2])
    if root.exists() or sys.argv[3] not in ("intent", "admitted", "recorded"):
        raise ValueError("A fresh rehearsal directory and known boundary are required")
    with lab(root) as f:
        _, f.clock.now = f.schedule()
        f.shut_desks()

        def crash(phase):
            if phase == "quiet." + sys.argv[3]:
                os._exit(71)

        f.app.fault = crash
        f.host.step()
    raise SystemExit("Fault injection missed")
