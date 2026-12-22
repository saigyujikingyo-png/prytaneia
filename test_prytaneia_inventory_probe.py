"""Test the response-only probe separately from rights and confirmation."""

from base64 import b64decode, b64encode
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
import unittest

from central import encode
from qa_inventory_probe import CASES, LIMIT, Names, audit, main, plan, sample


def rewrite(pair, edit):
    for row in pair:
        data = json.loads(b64decode(row["body"]))
        edit(data)
        row["body"] = b64encode(encode(data).encode()).decode("ascii")


class ProviderResponses(unittest.TestCase):
    def run_check(self, data, status):
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["check"], BytesIO(data)), status)
        report = json.loads(out.getvalue())
        self.assertFalse(report["production"])
        self.assertNotIn("private", out.getvalue())
        return report

    def test_untrusted_input_never_sets_its_own_expectations(self):
        for raw in (
            b"[]",
            b"{}",
            b'{"x":1,"x":1}',
            b"{}{}",
            b"\xff",
            b" " * LIMIT + b"{}",
        ):
            self.assertEqual(self.run_check(raw, 2)["wire"], "INVALID")
        data = sample()
        del data["line"]
        self.assertRaises(ValueError, audit, data)
        self.assertRaises(ValueError, plan, Names(warehouse="line"))
        self.assertRaises(ValueError, plan, Names(sku="absent"))

    def test_format_does_not_attest_authority(self):
        a = self.run_check(encode(sample()).encode(), 0)
        self.assertEqual(a["wire"], "PASS")
        self.assertEqual(a["paired"], 13)
        self.assertIs(a["restored_same_bytes"], True)
        self.assertEqual(
            [a[n] for n in ("delegation", "independent_proof", "withdrawal")],
            ["NOT_RUN"] * 3,
        )
        self.assertEqual(
            sorted(k for k, v in a["results"].items() if v == "review"),
            [
                "all_reserved",
                "line",
                "no_sku",
                "only_line",
                "only_line_side",
                "other_unit",
            ],
        )

    def test_missing_revisions_are_never_synthesized(self):
        data = sample()
        for pair in data.values():
            for row in pair:
                row["revisions"] = []
        a = self.run_check(encode(data).encode(), 3)
        self.assertEqual(a["revision_gaps"], list(CASES))
        self.assertEqual(a["wire"], "INCOMPLETE")
        self.assertFalse(a["invalid_or_unstable"])

    def test_malformed_pair_or_unstable_response(self):
        for patch in (
            {"status": 403},
            {"status": 200.0},
            {"extra": 1},
            {"question": plan()["exact"]},
            {"body": "!"},
            {"body": None},
            {"revisions": []},
            {"revisions": ["1", "1"]},
            {"revisions": ["+2"]},
            {"revisions": ["0002"]},
            {"revisions": ["99"]},
            {"revisions": [str(2**63)]},
        ):
            data = sample()
            data["line"][0].update(patch)
            self.assertIn("line", audit(data)["invalid_or_unstable"])
        data = sample()
        data["exact"].pop()
        self.assertIn("exact", audit(data)["invalid_or_unstable"])
        data = sample()
        row = data["debt"][0]
        row["body"] = b64encode(b64decode(row["body"]) + b" ").decode()
        self.assertEqual(audit(data)["invalid_or_unstable"], {"debt": "repeat"})

    def test_changed_answer_at_previous_revision(self):
        for tag in ("reserved", "restored", "all_reserved", "debt"):
            data = sample()
            for row in data[tag]:
                row["revisions"] = ["1"]
            self.assertEqual(audit(data)["invalid_or_unstable"][tag], "revision_order")

    def test_unexpected_semantics_even_with_a_fresh_header(self):
        for tag, patch in (
            ("other_unit", dict(unit_mismatch_count=0)),
            ("only_line", dict(can_fulfill=True)),
            ("line", dict(matched_lot_count=0)),
            ("fraction", dict(shortage_quantity="0")),
            ("reserved", dict(unknown_movement_count=1)),
            ("all_reserved", dict(status="ready")),
        ):
            data = sample()
            rewrite(data[tag], lambda d: d.update(patch))
            self.assertIn(tag, audit(data)["invalid_or_unstable"])

    def test_lot_order_and_cap_across_the_actual_pair(self):
        data = sample()

        def newer_first(d):
            a, b = d["buckets"]
            b["expiry_date"] = "2029-01-01"
            d["buckets"] = [b, a]

        rewrite(data["two_lots"], newer_first)
        rewrite(data["debt"], newer_first)
        self.assertIn("debt", audit(data)["invalid_or_unstable"])

        def allocate(d):
            b, a = d["buckets"]
            b["quantity"], a["quantity"] = "12", "4"

        rewrite(data["debt"], allocate)
        self.assertEqual(audit(data)["wire"], "PASS")
        rewrite(data["debt"], lambda d: d["buckets"][1].update(lot_id=87))
        self.assertIn("debt", audit(data)["invalid_or_unstable"])

    def test_wrong_lot_or_identical_total_with_wrong_distribution(self):
        data = sample()
        rewrite(data["reserved"], lambda d: d["buckets"][0].update(location="other"))
        self.assertEqual(audit(data)["invalid_or_unstable"], {"reserved": "allocation"})
        rewrite(data["debt"], lambda d: [b.update(quantity="8") for b in d["buckets"]])
        self.assertIn("debt", audit(data)["invalid_or_unstable"])
        data = sample()
        rewrite(data["two_lots"], lambda d: d["buckets"].reverse())
        self.assertIn("two_lots", audit(data)["invalid_or_unstable"])

    def test_synthetic_selection_is_fixed_before_receiving_data(self):
        data = sample()
        self.assertEqual(audit(data, names=Names(company="other"))["paired"], 0)
        data["line"], data["no_sku"] = data["no_sku"], data["line"]
        self.assertEqual(
            audit(data)["invalid_or_unstable"], {"line": "request", "no_sku": "request"}
        )
