import unittest
from collections import Counter
from itertools import product

from qa_glimmer_tp2_matrix import plan


class GlimmerMatrixTests(unittest.TestCase):
    def test_complete_factorial_and_control_counts(self):
        rows = list(plan())
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        self.assertEqual(Counter(row["group"] for row in rows),
                         {"main": 32, "compile_control": 16, "optional": 4})
        main = {(r["clients"], r["enforce_eager"], r["prefix_caching"],
                 r["allow_custom_all_reduce"]) for r in rows if r["group"] == "main"}
        self.assertEqual(main, set(product((1, 4, 8, 10), *([(False, True)] * 3))))

    def test_matched_controls_and_scope(self):
        cases = {r["id"]: r for r in plan()}
        for name, row in cases.items():
            with self.subTest(name=name):
                stage, suffix = name.split("-", 1)
                self.assertEqual(row["enforce_eager"], stage == "G0")
                self.assertEqual(row["cache_scope"],
                                 "principal_task" if row["prefix_caching"] else "off")
                modes = {"G2": "FULL_DECODE_ONLY", "G3": "FULL_AND_PIECEWISE"}
                self.assertEqual(row["graph_mode"], modes.get(stage, "NONE"))
                if stage == "G0":
                    self.assertIsNone(row["reference"])
                    continue
                if stage == "G3":
                    self.assertFalse(row["prefix_caching"] or row["allow_custom_all_reduce"])
                previous = {"G1": "G0", "G2": "G1", "G3": "G2"}[stage]
                self.assertEqual(row["reference"], f"{previous}-{suffix}")
                ref = cases[row["reference"]]
                for key in ("clients", "prefix_caching", "allow_custom_all_reduce"):
                    self.assertEqual(row[key], ref[key])
