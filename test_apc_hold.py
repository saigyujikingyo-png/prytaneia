"""Fault-inject scheduler ownership without importing a GPU stack."""

import unittest
from copy import deepcopy
from types import SimpleNamespace

from qa_apc_hold import Holds, MAX_AGE_NS, PAGE_BYTES, ShardError, attest, signature


class Pool:
    def __init__(self):
        self.available = 1000

    def free_blocks(self, items):
        for b in items:
            assert b.ref_cnt > 0
            b.ref_cnt -= 1
            if not b.ref_cnt:
                self.available += 1

    def touch(self, items):
        for b in items:
            assert b.ref_cnt >= 1
            b.ref_cnt += 1

    def get_num_free_blocks(self):
        return self.available


def page(i):
    return SimpleNamespace(block_id=i, is_null=False, ref_cnt=1, block_hash=b"owned")


class TestHolds(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.log = []
        self.pool = Pool()
        self.h = Holds(
            self.pool,
            1024,
            lambda event, **data: self.log.append((event, data)),
            clock=lambda: self.now,
        )
        self.pages = [page(i) for i in range(8)]
        self.stem = tuple(range(128))
        self.groups = [self.pages[i : i + 2] for i in range(0, 8, 2)]

    def hold(self, k="one", blocks=None):
        return self.h.capture(
            k, self.stem, self.pages if blocks is None else blocks, "proof", "tag"
        )

    def tearDown(self):
        self.h.flush("end")
        self.assertEqual(self.h.owners, {})
        self.assertEqual(len(self.h.held), 0)
        self.assertTrue(all(b.ref_cnt == 1 for b in self.pages))

    def test_preallocation_dedup(self):
        self.assertTrue(self.hold())
        self.assertTrue(self.hold("two", self.pages[:4]))
        self.assertTrue(all(b.ref_cnt == 2 for b in self.pages))
        self.assertEqual(self.h.peak, 8)
        self.assertEqual(self.log[-1][-1]["rank_bytes"], 8 * PAGE_BYTES)
        self.h.reclaim(lambda key: key == "one")
        self.assertEqual([b.ref_cnt for b in self.pages], [2] * 4 + [1] * 4)
        for k in ["one", "two", "two"]:
            self.h.drop(k, "cancelled")
        self.assertFalse(self.h.owners)

    def test_expiry(self):
        self.assertTrue(self.hold())
        self.now = MAX_AGE_NS - 1
        self.h.reserve(1000)
        self.assertTrue(self.h.held)
        self.now += 1
        self.h.reserve(1)
        self.assertFalse(self.h.held)
        self.assertEqual(self.log[-1][-1]["reason"], "expiry")

    def test_exact_budget_and_priority(self):
        self.assertEqual(self.h.limit, 255)
        self.assertEqual(Holds(self.pool, 24896, print).limit, 256)
        self.assertFalse(self.hold(blocks=[page(j) for j in range(256)]))
        self.assertTrue(self.hold())
        self.assertTrue(self.hold("new", [page(j + 100) for j in range(252)]))
        self.assertEqual(list(self.h.held), ["new"])
        self.h.reserve(1001)
        self.assertFalse(self.h.held)
        self.assertEqual(self.log[-1][-1]["reason"], "pressure")

    def test_only_valid_distinct_pages(self):
        for bad in [dict(ref_cnt=0), dict(is_null=True), dict(block_hash=None)]:
            b = page(0)
            vars(b).update(bad)
            with self.assertRaises(ShardError):
                self.hold(blocks=[b])
        with self.assertRaises(ShardError):
            self.hold(blocks=[self.pages[0]] * 2)

    def test_native_owner_required(self):
        self.assertTrue(self.hold())
        self.pool.free_blocks(self.pages)
        with self.assertRaises(ShardError):
            self.h.handoff("one", self.stem, self.groups, 64, "tag")
        for b in self.pages:
            b.ref_cnt += 1

    def test_native_receipt_bound_by_every_group_and_compare(self):
        cases = [
            (self.stem, 128, self.groups, 64),
            (self.stem + (128,), 128, self.groups[:-1], 0),
            (self.stem + (128,), 128, self.groups[::-1], 0),
            (self.stem + (128,), 128, [self.groups[0][::-1]] + self.groups[1:], 0),
            (self.stem + (128,), 128, self.groups, 128),
            (self.stem + (128,), 128, self.groups[:3] + [self.groups[3][:1]], 64),
            (self.stem[:63] + (-1,) + self.stem[64:], 128, self.groups, 0),
            (self.stem + (128,), 64, self.groups, 64),
        ]
        for stem, hit, groups, bound in cases:
            with self.subTest(hit=hit, bound=bound):
                self.hold()
                self.h.handoff("other", stem, groups, hit, "tag")
                self.assertTrue(self.h.held)
                self.h.handoff("one", stem, groups, hit, "tag")
                self.assertFalse(self.h.held)
                self.assertEqual(self.log[-2][-1]["bound"], bound)

    def test_shard_desync_is_terminal(self):
        binding = ["a", "b", "c", "d"]
        records = [
            dict(
                rank=i,
                device=i,
                pid=i + 100,
                tensors="layout",
                pages=1024,
                bytes=1024 * PAGE_BYTES,
                complete=True,
                binding=binding,
            )
            for i in range(2)
        ]
        self.assertEqual(attest(records[::-1], binding, 1024), signature(records))
        for key, bad in [
            ("rank", 0),
            ("device", 0),
            ("pid", 100),
            ("tensors", "old"),
            ("pages", 1023),
            ("bytes", 1),
            ("complete", 1),
            ("binding", list("abce")),
        ]:
            changed = deepcopy(records)
            changed[1][key] = bad
            with self.subTest(key=key), self.assertRaises(ShardError):
                attest(changed, binding, 1024)
        for changed in ([], records[:1], records + records[:1]):
            with self.assertRaises(ShardError):
                attest(changed, binding, 1024)
