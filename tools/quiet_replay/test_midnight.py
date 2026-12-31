"""Short, simulated checks. No wall-clock midnight launcher is invoked."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import observe_midnight as m


DAY = int(datetime(2026, 12, 31, 16, tzinfo=timezone.utc).timestamp())
LEAP = int(datetime(2028, 2, 28, 16, tzinfo=timezone.utc).timestamp())


class Midnight(unittest.TestCase):
    def test_starts_only_before_midnight(self):
        for n in (781, 119, 10, 0, -2):
            with self.assertRaises(ValueError):
                m.midnight(DAY - n)
        for n in (780, 600, 120):
            self.assertEqual(m.midnight(DAY - n), DAY)

    def test_year_boundary_leap_and_two_limits(self):
        for day, delta in ((DAY, 780), (DAY, 600), (LEAP, 120)):
            with self.subTest(day=day, delta=delta):
                rows = []
                marks = m.run(m.Simulated(day-delta), rows.append)
                self.assertEqual(marks, [
                    "start", "desks_closed", "private_open", "resolved_before_due",
                    "unknown", "recovered", "midnight", "reopened", "withdrawn", "complete"
                ])
                self.assertTrue(all(row["simulated"] for row in rows))
                self.assertTrue(rows[2]["yielded"])
                self.assertTrue(rows[2]["duplicate_silent"])
                self.assertEqual(rows[5]["next_in"], 40)
                self.assertEqual(rows[6]["at"], "2027-01-01T00:00:00+08:00" if day == DAY
                                 else "2028-02-29T00:00:00+08:00")
                self.assertEqual(rows[6]["coalesced"], 2)
                self.assertFalse(rows[6]["unknown_replayed"])
                self.assertEqual(rows[8]["queued"], 0)
                self.assertEqual(rows[9]["case_versions"], [1, 2, 3])
                self.assertEqual(rows[9]["clock_seconds"], delta+15)
                self.assertEqual(rows[9]["external_sends"] + rows[9]["live_model_calls"], 0)
                self.assertTrue(rows[9]["synthetic_ledger_removed"])

    def test_simulate_fractional_wall_and_cancel(self):
        class FakeWall:
            now = DAY - 599.25
            intervals = []
            def wait_once(self, timeout):
                self.intervals.append(timeout)
                self.now += timeout
        fake = FakeWall()
        with patch.object(time, "time", lambda: fake.now), \
                patch.object(time, "monotonic", lambda: fake.now-DAY+600):
            clock = m.Wall()
            clock.move(fake, DAY, DAY+45)
            self.assertEqual(fake.now, DAY)
            self.assertEqual(max(fake.intervals), 5)
            clock.stop()
            with self.assertRaises(m.Interrupted):
                clock.move(fake, DAY+1, DAY+45)

    def test_drift_or_timeout_interrupts(self):
        with patch.object(time, "time", return_value=0) as now, \
                patch.object(time, "monotonic", return_value=0) as mono:
            clock = m.Wall()
            for jump, elapsed in ((3, 0), (-3, 0), (841, 841), (4, -1)):
                now.return_value = jump
                mono.return_value = elapsed
                with self.assertRaises(ValueError):
                    clock.guard(2000)

    def test_interrupt_leaves_no_office_ledger(self):
        before = set(m.ROOT.glob(".clock-*"))
        clock = m.Simulated(DAY-600)
        def stop(row):
            if row["stage"] == "private_open":
                clock.stopped = True
        with self.assertRaises(m.Interrupted):
            m.run(clock, stop)
        self.assertEqual(set(m.ROOT.glob(".clock-*")), before)

    def test_offline_guard(self):
        for name in ("socket.__new__", "os.fork", "subprocess.Popen", "os.system"):
            with self.assertRaises(PermissionError):
                sys.audit(name)


if __name__ == "__main__":
    unittest.main()
