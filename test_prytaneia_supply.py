"""Deterministic advisory checks. No app, database, time service or network."""

from copy import deepcopy
from decimal import localcontext
import unittest

from office_supply import assess
from qa_supply_delivery import ITEM, moment, packet

QUERY = dict(
    company_code=ITEM.company,
    sku_code=ITEM.sku,
    warehouse_code=ITEM.warehouse,
    unit=ITEM.unit,
    required_quantity="42",
)
FIRST = "2030-01-01"
DUE = "2030-01-02"


def review(data, available="9", **options):
    return assess(
        data, query=QUERY, document="sample", revision=1, available=available, **options
    )


class Joint(unittest.TestCase):
    def setUp(self):
        self.data = packet()
        self.job = self.data["works"][0]
        self.swap = self.job["substitutions"][0]
        self.po = self.data["purchases"][0]
        self.load = self.po["loads"][0]
        self.main, self.a, self.b = self.data["stocks"]

    def result(self, expected=None, available="9", **options):
        value = review(self.data, available, **options)
        if expected:
            self.assertEqual(value.state, expected, value)
        return value

    def test_four_sources_are_required(self):
        before = deepcopy(self.data)
        estimate = self.result("forecast")
        self.assertEqual(self.data, before)
        self.assertEqual(estimate.dates[0], FIRST)
        self.assertEqual(
            set(estimate.reasons), {"stock", "transit", "production", "substitution"}
        )
        self.assertTrue(estimate.desk()["advisory_only"])
        for key in ("works", "purchases"):
            candidate = deepcopy(self.data)
            candidate[key] = []
            self.assertFalse(review(candidate).dates)
        self.assertFalse(review(self.data, "8.999999").dates)

    def test_only_comparable_current_stock_can_be_ready(self):
        item = self.result("ready", available="42")
        self.assertEqual(item.reasons, ("stock",))
        self.assertFalse(item.compare(FIRST, FIRST).review)
        self.result("unknown", available=None)
        self.a["quantity"] = None
        self.assertIn("check_stock", self.result("unknown").reasons)
        self.result("ready", available="42")

    def test_multiple_items_use_a_single_order_cutoff(self):
        self.data["lines"].extend(
            [
                dict(id="line-2", pool="packed", quantity="3", unit="box"),
                dict(id="line-3", pool="packed", quantity="2", unit="box"),
            ]
        )
        self.data["stocks"].append(
            dict(
                self.main, id="packed", product="p2", sku="s2", quantity="4", unit="box"
            )
        )
        self.result("blocked")
        self.data["stocks"][-1]["quantity"] = "5"
        self.result("forecast")
        self.data["stocks"][-1]["through"] = "2029-12-31"
        self.result("blocked")

    def test_cannot_sum_different_sku_projections_of_one_product(self):
        for patch in (dict(product=self.a["product"]), dict(sku=self.a["sku"])):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                data = packet()
                data["stocks"][2].update(patch, warehouse="elsewhere")
                review(data)

    def test_no_calendar_no_guess_even_with_stock(self):
        self.data["cutoffs"] = []
        result = self.result("unknown", "42").compare(FIRST, DUE)
        self.assertTrue(result.review)
        self.assertIsNone(result.planned_on)
        self.assertIsNone(result.days_late)

    def test_shipping_floor_is_rechecked_against_remaining_shelf_life(self):
        self.main["through"] = FIRST
        estimate = self.result("forecast")
        self.assertEqual(estimate.dates, (FIRST,))
        self.assertEqual(estimate.compare(DUE, DUE).state, "unknown")
        with self.assertRaises(ValueError):
            estimate.compare(DUE, FIRST)

    def test_primary_bucket_expiry_caps_a_more_optimistic_schedule(self):
        self.main["through"] = "2030-02-01"
        result = self.result("forecast", available_through=FIRST)
        self.assertEqual(result.dates, (FIRST,))
        self.assertTrue(result.compare(DUE, DUE).review)

    def test_future_stock_not_labeled_ready(self):
        self.data["works"] = []
        self.po.update(pool="main", ordered="40")
        self.load.update(sent="40", release=moment(2, 15))
        estimate = self.result("forecast")
        self.assertEqual(estimate.dates[0], DUE)
        self.assertEqual(estimate.compare(FIRST, DUE).state, "tight")

    def test_release_must_precede_start_and_not_just_the_due_date(self):
        self.load["release"] = moment(1, 8)
        self.assertEqual(self.result().dates[0], FIRST)
        self.load["release"] = moment(1, 8).replace("08:00:00", "08:00:01")
        self.assertIn("receipt_after_start", self.result("forecast").reasons)
        delayed = self.result("forecast").compare(FIRST, DUE)
        self.assertEqual(
            (delayed.state, delayed.days_late, delayed.review), ("late", 1, True)
        )
        self.job["slots"][1]["release"] = moment(2, 16)
        tight = self.result("forecast").compare(FIRST, DUE)
        self.assertEqual(
            (tight.state, tight.days_late, tight.review), ("tight", 0, True)
        )

    def test_unproved_hold_overdue_and_missing_release_do_not_supply(self):
        for patch in (
            dict(status="hold"),
            dict(status="unallocated"),
            dict(eta=None, release=None),
            dict(eta="2029-12-28T08:00:00+08:00"),
            dict(release=None),
        ):
            with self.subTest(patch=patch):
                data = packet()
                data["purchases"][0]["loads"][0].update(patch)
                self.assertEqual(review(data).state, "unknown")
        self.assertIn("no_dispatch_proof", review(packet(case="expected")).reasons)

    def test_partial_receipt_never_counts_twice(self):
        self.po["received"] = self.load["received"] = "6"
        self.result("blocked")
        self.a["quantity"] = "11"
        self.result("forecast")
        self.po["received"] = self.load["received"] = "18"
        self.result("blocked")
        self.a["quantity"] = "23"
        self.assertNotIn("transit", self.result("forecast").reasons)

    def test_multiple_loads_require_unique_attributed_quantities(self):
        self.load["sent"] = "10"
        other = dict(self.load, id="carrier-43", received="0", cancelled="0")
        self.po["loads"].append(other)
        self.result("forecast")
        other.update(sent="9", received="0")
        self.result("unknown")
        other.update(sent="10", received="1")
        with self.assertRaises(ValueError):
            self.result()
        other.update(sent="10", received="0", id=self.load["id"])
        with self.assertRaises(ValueError):
            self.result()

    def test_unmatched_receipts_and_cancellations_are_not_usable(self):
        self.load.update(received="4", sent="19")
        self.assertIn("match_receipts", self.result("unknown").reasons)
        self.load.update(cancelled="1", received="5")
        self.result("unknown")

    def test_reject_excess_and_invalid_chronology(self):
        for patch in (
            dict(sent="21"),
            dict(sent="3"),
            dict(received="19"),
            dict(departed=moment(1, 9)),
            dict(eta=moment(2, 10)),
            dict(basis="expected"),
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                data = packet()
                data["purchases"][0]["loads"][0].update(patch)
                review(data)

    def test_proposed_withdrawn_and_unavailable_alternatives(self):
        self.swap["state"] = "proposed"
        self.assertIn("substitution_pending", self.result("unknown").reasons)
        self.swap["state"] = "withdrawn"
        self.result("blocked")
        self.swap["state"] = "confirmed"
        self.b["quantity"] = "7.999999"
        self.result("blocked")
        self.swap["actual"] = "7.999999"
        self.result("forecast")

    def test_actual_and_original_have_independent_units_and_zero_is_not_a_swap(self):
        self.b.update(unit="box", quantity="8")
        with self.assertRaises(ValueError):
            self.result()
        self.swap["unit"] = "box"
        self.result("forecast")
        for patch in (
            dict(actual="0"),
            dict(original="33.01"),
            dict(replaces="missing"),
            dict(pool="a", unit="kg"),
            dict(pool="main", unit="kg"),
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                data = packet()
                data["works"][0]["substitutions"][0].update(patch)
                review(data)

    def test_two_substitutions_are_counted_once_each(self):
        self.swap.update(original="5", actual="4")
        self.job["substitutions"].append(dict(self.swap, id="second"))
        self.result("forecast")
        self.job["substitutions"][1]["id"] = self.swap["id"]
        with self.assertRaises(ValueError):
            self.result()

    def test_expiry_applies_at_consumption_and_dispatch(self):
        self.b["through"] = "2029-12-31"
        self.result("blocked")
        self.b["through"] = FIRST
        self.result("forecast")
        self.load["through"] = "2029-12-31"
        self.result("blocked")
        self.load["through"] = FIRST
        self.job["slots"][0]["through"] = "2029-12-31"
        self.result("blocked")

    def test_tentative_slots_and_unreleased_output(self):
        for slot in self.job["slots"]:
            slot["status"] = "tentative"
        self.assertIn("verify_slot", self.result("unknown").reasons)
        for slot in self.job["slots"]:
            slot.update(status="booked", release=None)
        self.assertIn("check_final_release", self.result("unknown").reasons)
        self.job["slots"] = []
        self.assertIn("missing_schedule", self.result("unknown").reasons)

    def test_capacity_and_allocation(self):
        for slot in self.job["slots"]:
            slot["capacity"] = "32.999999"
        self.assertEqual(self.result("blocked").reasons, ("capacity",))
        for status in ("hold", "planned"):
            self.job["status"] = status
            self.assertEqual(self.result("unknown").reasons, ("verify_allocation",))
        self.job["status"] = "cancelled"
        self.result("blocked")

    def test_half_open_conflict_and_other_line(self):
        busy = dict(
            id="maintenance", line="line-1", start=moment(1, 7), end=moment(1, 8)
        )
        self.data["busy"] = [busy]
        self.assertEqual(self.result().dates[0], FIRST)
        busy["end"] = moment(1, 9)
        self.assertEqual(self.result().dates[0], "2030-01-03")
        busy["line"] = "line-2"
        self.assertEqual(self.result().dates[0], FIRST)

    def two_jobs(self):
        other = deepcopy(self.job)
        self.job["output"] = "17"
        other.update(id="order-2", priority=2, output="16")
        other["substitutions"][0]["id"] = "other-swap"
        for slot in other["slots"]:
            slot["id"] += "-other"
        self.data["works"].insert(0, other)
        return other

    def test_competing_jobs_cannot_share_material_or_line_twice(self):
        other = self.two_jobs()
        self.result("blocked")
        self.a["quantity"] = "33"
        self.result("blocked")
        self.b["quantity"] = "16"
        self.assertEqual(self.result("forecast").dates[0], "2030-01-03")
        for slot in other["slots"]:
            slot["line"] = "line-2"
        self.assertEqual(self.result("forecast").dates[0], FIRST)

    def test_infeasible_job_holds_neither_inventory_nor_machine(self):
        other = self.two_jobs()
        other["output"] = "33"
        self.job["substitutions"][0]["actual"] = "9"
        self.assertEqual(self.result("forecast").dates[0], FIRST)

    def test_high_precision_input_is_not_rounded_by_the_caller(self):
        with localcontext() as c:
            c.prec = 2
            self.assertEqual(self.result("forecast").dates[0], FIRST)
            self.result("blocked", "8.999999")

    def test_only_closed_bounded_deidentified_contract(self):
        for patch in (
            dict(company="other"),
            dict(document="other"),
            dict(revision=True),
            dict(revision=2),
            dict(schema="v0"),
            dict(contact="unexpected"),
            dict(as_of="2029-12-29T00:00:00+00:00"),
            dict(cutoffs=[moment(2, 1), moment(1, 1)]),
            dict(cutoffs=["2030-08-02T08:00:00+08:00"]),
            dict(busy=[{}] * 65),
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                review(dict(self.data, **patch))
        for patch in (
            dict(sku="else"),
            dict(warehouse="x"),
            dict(unit="g"),
            dict(quantity="1"),
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                data = packet()
                data["stocks"][0].update(patch)
                review(data)
        for quantity in (
            "",
            "1e2",
            "3.0000001",
            "42 ",
            "NaN",
            "00",
            "1" * 16,
            True,
            1.0,
            "-4",
        ):
            with self.subTest(quantity=quantity), self.assertRaises(ValueError):
                data = packet()
                data["stocks"][1]["quantity"] = quantity
                review(data)
        self.data["lines"][0]["quantity"] = "41"
        with self.assertRaises(ValueError):
            self.result()

    def test_decision_grid_over_all_four_sources(self):
        # Independent two-shift truth table including the exact release boundaries.
        from itertools import product

        cases = 0
        for proof, arrival, use_alt, alternate, conflict, finish, capacity in product(
            (False, True),
            (7, 8, 9),
            (False, True),
            (7, 8),
            (False, True),
            (15, 16, 17),
            (32, 33),
        ):
            plan = packet(case="covered" if proof else "expected")
            plan["purchases"][0]["loads"][0]["release"] = moment(1, arrival)
            job = plan["works"][0]
            if not use_alt:
                job["substitutions"] = []
            plan["stocks"][2]["quantity"] = str(alternate)
            if conflict:
                plan["busy"] = [
                    dict(
                        id="reserved",
                        line="line-1",
                        start=moment(1, 7),
                        end=moment(1, 9),
                    )
                ]
            job["slots"][1]["release"] = moment(2, finish)
            for slot in job["slots"]:
                slot["capacity"] = str(capacity)
            possible = proof and use_alt and alternate >= 8 and capacity >= 33
            expected = None
            if possible:
                expected = (
                    FIRST
                    if arrival <= 8 and not conflict
                    else (DUE if finish <= 16 else "2030-01-03")
                )
            decision = review(plan).compare(FIRST, DUE)
            self.assertEqual(decision.planned_on, expected)
            self.assertEqual(decision.review, expected != FIRST)
            self.assertEqual(
                decision.days_late,
                None if not expected else int(expected > "2030-01-02"),
            )
            cases += 1
        self.assertEqual(cases, 288)
