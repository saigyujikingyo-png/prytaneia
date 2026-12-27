"""Only invented amounts. No file or endpoint options."""

import unittest

from qa_supply_scale import exercise


class Scaled(unittest.TestCase):
    def test_alternative_run_capacity_and_missing_evidence(self):
        for qty, cap, expected in (
            ("42", "33", ("forecast", "late")),
            ("1012.501", "1003.500", ("blocked", "blocked")),
            ("9.034", "0.034", ("forecast", "late")),
            ("400", None, ("unknown", "unknown")),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(
                    exercise(qty, cap),
                    dict(zip(("covered", "late"), expected, strict=True)),
                )

    def test_deidentified_bounds(self):
        for args in (
            ("9", "500"),
            ("-15", "1"),
            ("9.0001", "2"),
            ("10", True),
            ("10", "7e2"),
            (None, None),
            ("10000000000", "1"),
            ("20", "20,kg"),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                exercise(*args)
