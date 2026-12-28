"""Fixture integrity only. These tests make no claim about Hestia behaviour."""

import unittest
from collections import Counter

from qa_hestia_attention_plan import plan


class AttentionPlanTest(unittest.TestCase):
    def test_every_trace_has_three_identical_inputs(self):
        rows = list(plan())
        self.assertEqual(len(rows), 90)
        self.assertEqual(rows, list(plan()))
        for i in range(0, len(rows), 3):
            a, b, c = rows[i:i + 3]
            self.assertEqual([x["arm"] for x in (a, b, c)], ["rules", "all", "selective"])
            self.assertEqual(a["case"], b["case"])
            self.assertEqual(a["case"], c["case"])
            self.assertEqual(a["events"], b["events"])
            self.assertEqual(a["events"], c["events"])
            times = [e["at"] for e in a["events"]]
            self.assertTrue(times)
            self.assertEqual(times, sorted(times))

    def test_key_has_one_unique_check_per_case(self):
        key = list(plan(key=True))
        self.assertEqual(len(key), 30)
        self.assertEqual(len({r["invariant"] for r in key}), 30)
        self.assertEqual(len({r["case"] for r in key}), 30)
        self.assertEqual({r["case"] for r in key}, {r["case"] for r in plan()})
        self.assertEqual(Counter(r["family"] for r in key), {
            "attention": 6, "association": 6, "isolation": 6, "lifecycle": 6, "execution": 6,
        })

    def test_no_answer_fields_in_replay(self):
        for row in plan():
            self.assertEqual(set(row), {"case", "arm", "events"})
            for event in row["events"]:
                self.assertFalse({"target", "invariant", "family"} & event.keys())

    def test_near_misses_have_matching_controls(self):
        rows = {row["case"]: row["events"] for row in plan()}
        for i in (8, 13, 14, 15, 16, 17, 18):
            other = rows[f"S{i:02d}"]
            self.assertEqual(rows["S07"][:2], other[:2])
            self.assertEqual(rows["S07"][3:], other[3:])
            self.assertNotEqual(rows["S07"][2], other[2])
        for i in range(25, 31):
            self.assertEqual(rows["S07"][:3], rows[f"S{i:02d}"][:3])


if __name__ == "__main__":
    unittest.main()
