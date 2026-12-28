"""Authority and time invariants against a real synthetic Office owner."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import unittest

from central import Obsolete, Rejected
from office_attention import Attention, Resident
from office_attention_receipts import Receipts
from office_attention_sources import Incomplete, Scope, projections, read
from office_authority import Office, Offline
from qa_attention_cases import plan
from qa_attention_host import A, SCOPES, world

EVENTS = next(r["events"] for r in plan() if r["case"] == "S07")
COORD, BACKUP = SCOPES


class ObserverTest(unittest.TestCase):
    def setUp(self):
        self.h = self.enterContext(world())
        self.a = self.h.a

    def watch(self, **kw):
        if "judge" in kw:
            kw.setdefault("receipts", Receipts(self.h.path.parent / "requests.sqlite"))
        o = Attention(self.a, SCOPES, enabled=True, **kw)
        self.addCleanup(o.close)
        return o

    def feed(self, events=EVENTS):
        for e in events:
            self.h.advance(e["at"])
            self.h.business(e)

    def test_off_unmarked_host_and_session_boundary(self):
        o = Attention(self.a, SCOPES)
        before = self.a.db.total_changes
        o.drain()
        self.assertEqual((o.claim(), o.inspect(COORD), o.backlog), (None, (), 0))
        self.assertEqual(self.a.db.total_changes, before)
        raw = Office(self.h.path.parent / "another", Offline(), workers=0)
        try:
            with self.assertRaises(ValueError):
                Attention(raw, SCOPES, enabled=True)
        finally:
            raw.stop()
        self.feed()
        o = self.watch()
        with self.h.authenticated("manager"):
            self.assertIsNone(o.claim())
            self.assertFalse(o.inspect(COORD))
            with self.assertRaises(ValueError):
                Attention(self.a, SCOPES, enabled=True)
        o.drain()
        self.assertEqual(o.inspect(COORD)[0]["gap"], 60)

    def test_closed_window_condition_expiry_and_no_workflow_writes(self):
        self.feed([dict(e, expires_at=24100) for e in EVENTS])
        self.h.close_desks()
        before = self.a.db.total_changes
        with Resident(self.watch()) as o:
            with self.a.cv:
                self.assertTrue(
                    self.a.cv.wait_for(lambda: bool(o.results.get(COORD)), 3)
                )
            (row,) = o.inspect(COORD)
            self.assertEqual(
                (row["sources"], row["gap"], row["central"]), (4, 60, "unregistered")
            )
            self.assertNotIn("延期", row["text"])
            self.h.advance(24100)
            with self.a.cv:
                self.assertTrue(self.a.cv.wait_for(lambda: not o.results.get(COORD), 3))
                self.assertFalse(
                    self.a.one(
                        "SELECT 1 FROM sqlite_master WHERE name='central_notices'"
                    )
                )
        self.assertEqual(self.a.db.total_changes, before)
        self.assertFalse(o.inspect(COORD))
        self.assertFalse(o.active or o.pending or o.results)

    def test_known_publication_happened_and_exclusive_expiry(self):
        self.feed(
            [
                *EVENTS[:2],
                dict(EVENTS[2], known_at=16000, happened_at=15000, expires_at=16001),
            ]
        )
        o = self.watch()
        o.drain()
        self.assertEqual(o.stats["events"], 2)
        self.assertFalse(o.inspect(COORD))
        self.h.advance(16000)
        o.drain()
        self.assertEqual(o.inspect(COORD)[0]["gap"], 60)
        self.h.advance(16001)
        self.assertFalse(o.inspect(COORD))
        self.assertFalse(o.pending[COORD])
        self.assertNotIn("supply", [e.kind for e in o.finished[COORD]])

    def test_forged_authority_version_and_reader_union_are_denied(self):
        self.h.grant("engineer", True)
        self.feed(
            [
                dict(EVENTS[0], readers=["coordinator"]),
                EVENTS[1],
                dict(EVENTS[2], readers=["planning"]),
            ]
        )
        with self.a.cv:
            a = projections(self.a, COORD)
            b = projections(self.a, BACKUP)
            self.assertEqual([e.kind for e in a], ["pack_order", "stock"])
            self.assertEqual([e.kind for e in b], ["stock", "supply"])
            self.assertFalse(self.a.allowed(COORD.actor, b[-1].doc, "read"))
            self.assertFalse(projections(self.a, Scope("buyer", A)))
            self.assertFalse(projections(self.a, Scope("manager", A, "accounting")))
        for fake in (
            replace(a[0], scope=BACKUP),
            replace(a[0], version=b[0].version),
            replace(a[0], generation=b[0].generation),
        ):
            with self.assertRaises(Obsolete):
                read(self.a, fake)
        o = self.watch()
        o.drain()
        self.assertFalse(o.inspect(COORD) or o.inspect(BACKUP))

    def test_regrant_and_newer_edition_fence_old_preparation(self):
        self.feed()
        o = self.watch()
        for mutation in ("restore", "edition"):
            item = o.claim()
            captured = o.prepare(item)
            if mutation == "restore":
                self.h.grant("manager", False)
                self.assertFalse(o.inspect(COORD))
                self.h.grant("manager", True)
            else:
                self.h.source(dict(EVENTS[1], available=80, revision=20))
            self.assertFalse(o.current(item))
            self.assertEqual(o.finish(item, captured), "stale")
            self.assertFalse(o.inspect(COORD))
        self.assertFalse(self.h.source(dict(EVENTS[1], available=2, revision=19)))
        o.drain()
        self.assertFalse(o.inspect(COORD))
        self.assertEqual(o.stats["stale_blocked"], 2)

    def test_new_data_while_claimed_is_not_acknowledged(self):
        self.feed(EVENTS[:3])
        o = self.watch()
        item = o.claim()
        prepared = o.prepare(item)
        self.h.source(dict(EVENTS[1], material="OTHER", available=50))
        o.capture()
        self.assertEqual(o.backlog, 4)
        self.assertEqual(o.finish(item, prepared), "covered")
        self.assertEqual(o.backlog, 1)
        self.assertEqual(o.inspect(COORD)[0]["gap"], 60)
        o.drain()
        self.assertEqual(o.backlog, 0)
        self.assertEqual(o.stats["covered"], 4)

    def test_bounded_fair_and_explicitly_incomplete_during_overflow(self):
        self.h.grant("engineer", True)
        self.feed()
        o = self.watch(capacity=1)
        o.capture()
        self.assertEqual(o.backlog, 2)
        self.assertTrue(o.incomplete)
        self.assertFalse(o.inspect(COORD))
        left, right = o.claim(), o.claim()
        self.assertIsNone(o.claim())
        self.assertNotEqual(left.scope, right.scope)
        self.assertEqual(o.finish(left), "covered")
        self.assertEqual(o.finish(right), "covered")
        o.drain()
        self.assertEqual(o.backlog, 0)
        self.assertFalse(o.incomplete)
        self.assertGreater(o.stats["overflow"], 0)
        self.assertEqual(o.stats["covered"], 8)
        for scope in SCOPES:
            self.assertEqual(o.inspect(scope)[0]["gap"], 60)

    def test_parallel_readers_and_capture_coalesce_without_duplicate_consumption(self):
        self.feed()
        o = self.watch()
        gate = Barrier(10)

        def run(_):
            gate.wait(5)
            o.drain()

        with ThreadPoolExecutor(10) as pool:
            list(pool.map(run, range(10)))
        self.assertEqual(o.stats["covered"], 4)
        self.assertEqual(o.stats["batches"], 1)
        self.assertEqual(o.stats["recorded"], 1)

    def test_transaction_rollback_never_becomes_an_event(self):
        self.feed()
        o = self.watch()
        with self.assertRaises(RuntimeError):
            with self.a.tx():
                self.a.event("lab-approval", "uncommitted", "local-operator")
                o.capture()
                self.assertEqual(o.backlog, 0)
                raise RuntimeError
        o.drain()
        self.assertEqual(o.stats["events"], 4)

    def test_current_candidate_revalidates_blob_and_rights(self):
        self.feed()
        o = self.watch()
        o.drain()
        (result,) = o.results[COORD].values()
        stock = result.basis[1]
        self.a.rule("clerk", stock.doc, "p:manager", "read", False, None, "withdraw")
        self.assertFalse(o.inspect(COORD))
        self.assertFalse(o.results[COORD])
        self.a.rule("clerk", stock.doc, "p:manager", "read", True, None, "restore")
        self.assertFalse(o.inspect(COORD))
        o.drain()
        self.assertEqual(o.inspect(COORD)[0]["gap"], 60)
        with self.a.cv:
            blob = self.a.version("manager", stock.doc)["blob"]
        self.a.store.path(blob).write_bytes(b"not the licensed version")
        self.assertFalse(o.inspect(COORD))

    def test_busy_burst_keeps_opaque_coverage_peak_and_latest_only(self):
        self.feed([EVENTS[0]])
        o = self.watch()
        o.foreground(True)
        for quantity in (48, 0, 80):
            self.h.source(dict(EVENTS[1], available=quantity))
            o.capture()
        self.h.source(EVENTS[2])
        o.foreground(False)
        item = o.claim()
        self.assertEqual(item.peak, 1.0)
        self.assertEqual(len(set(mark.token for mark in item.covered)), 5)
        (stock,) = [e for e in item.changes if e.kind == "stock"]
        self.assertEqual(stock.revision, 3)
        self.assertEqual(o.finish(item), "covered")
        self.assertEqual(o.stats["coalesced"], 2)
        self.assertFalse(o.inspect(COORD))

    def test_daytime_resident_wakes_on_delayed_knowledge_without_writes(self):
        self.feed([*EVENTS[:2], dict(EVENTS[2], known_at=16000)])
        before = self.a.checkpoint()
        with Resident(self.watch()) as o:
            with self.a.cv:
                self.assertTrue(self.a.cv.wait_for(lambda: o.stats["covered"] == 2, 4))
            self.assertFalse(o.inspect(COORD))
            self.h.advance(16000)
            with self.a.cv:
                self.assertTrue(
                    self.a.cv.wait_for(lambda: bool(o.results.get(COORD)), 4)
                )
            self.assertEqual(o.inspect(COORD)[0]["gap"], 60)
        self.assertEqual(self.a.checkpoint(), before)

    def test_same_value_revision_discount_does_not_hide_an_escalation(self):
        self.feed()
        o = self.watch()
        o.drain()
        self.h.source(dict(EVENTS[1], available=20, revision=2))
        o.drain()
        self.assertEqual(o.stats["repeated_value"], 1)
        self.assertEqual(o.inspect(COORD)[0]["gap"], 60)
        self.h.source(dict(EVENTS[1], available=0, revision=3))
        o.drain()
        self.assertEqual(o.stats["repeated_value"], 1)
        self.assertEqual(o.stats["max_priority_milli"], 1000)
        self.assertEqual(o.inspect(COORD)[0]["gap"], 80)

    def test_day_changes_do_not_revive_an_expired_or_unpermitted_source(self):
        self.feed([*EVENTS[:2], dict(EVENTS[2], expires_at=54000)])
        o = self.watch()
        o.drain()
        self.assertTrue(o.inspect(COORD))
        self.h.advance(54000)
        o.drain()
        self.assertFalse(o.inspect(COORD))
        self.assertEqual(o.stats["day_changes"], 1)
        self.assertFalse(o.repeats[COORD])
        self.assertFalse(self.h.source(dict(EVENTS[2], revision=1)))

    def test_typed_changes_and_fresh_material_values_not_fixed_answers(self):
        self.feed(
            [
                dict(EVENTS[0], units=473, material="NEW-2", unit="桶"),
                dict(EVENTS[1], available=128, material="NEW-2", unit="桶"),
                dict(EVENTS[2], material="NEW-2", unit="桶"),
            ]
        )
        o = self.watch()
        o.drain()
        (row,) = o.inspect(COORD)
        self.assertEqual(row["gap"], 345)
        self.assertIn("345 桶", row["text"])
        for quantity in (True, 1.5, -1, "0e2"):
            with self.assertRaises((Incomplete, Rejected)):
                self.h.source(dict(EVENTS[1], available=quantity))


if __name__ == "__main__":
    unittest.main()
