"""Scheduling invariants, including independent finite allocation oracles."""

from dataclasses import replace
from decimal import localcontext
from itertools import combinations, product
import json
import unittest

from office_files import sha
from office_portfolio import MAX_NODES, compare
from qa_schedule_data import moment, orders, stock_orders


def run(data, members, **options):
    return compare(data, company="factory", revision=1, members=members, **options)


def policy(report, key="coverage"):
    (answer,) = [r for r in report["options"] if key in r["policies"]]
    return answer


def when(rows):
    return [r["planned_on"] for r in rows["orders"]]


def separate(data, members):
    # The second order has a different independently witnessed finished SKU,
    # using the same line, material A and confirmed substitute B.
    data["stocks"].append(
        dict(data["stocks"][0], id="other", product="p-18", sku="P-02")
    )
    data["orders"][1]["pool"] = data["works"][1]["pool"] = "other"
    m = members[1]
    members[1] = replace(
        m,
        balance=sha(b"other"),
        lots=sha(b"other lots"),
        stock=replace(m.stock, sku="P-02"),
    )


class Dispatch(unittest.TestCase):
    def test_two_safe_promises_share_three_resources(self):
        data, members = orders()
        frozen = json.dumps(data)
        report = run(data, members)
        self.assertTrue(
            report["search_complete"] and report["advisory_only"] and report["review"]
        )
        self.assertEqual(
            report["conflicts"], ["shared_line", "shared_material", "shared_stock"]
        )
        base, better = report["options"]
        self.assertEqual(base["policies"], ["priority"])
        self.assertEqual(when(base), ["2030-01-01", "2030-01-03"])
        self.assertEqual(when(better), ["2030-01-03", "2030-01-01"])
        self.assertEqual(better["policies"], ["deadline", "coverage"])
        self.assertEqual(better["earlier"], ["order-2"])
        self.assertEqual(better["later"], ["order-1"])
        self.assertEqual(
            base["totals"], dict(unplaced=0, late=1, late_days=1, worst_days=1, tight=0)
        )
        self.assertEqual(set(better["totals"].values()), {0})
        for proposal in report["options"]:
            for row in proposal["orders"]:
                self.assertEqual(row["alone_on"], "2030-01-01")
                self.assertTrue(row["uses_transit"] and row["uses_substitution"])
                self.assertEqual(len(row["shifts"]), 1)
                if row["planned_on"] != row["alone_on"]:
                    self.assertEqual(row["reasons"], report["conflicts"])
                    self.assertEqual(
                        row["competes_with"],
                        ["order-2" if row["priority"] == 1 else "order-1"],
                    )
        self.assertEqual(json.dumps(data), frozen)
        data["orders"].reverse()
        data["works"].reverse()
        data["purchases"].reverse()
        self.assertEqual(run(data, members[::-1]), report)

    def test_different_products_same_material(self):
        data, members = orders()
        separate(data, members)
        for s in data["works"][1]["slots"]:
            s["line"] = "line-2"
        self.assertEqual(run(data, members)["conflicts"], ["shared_material"])
        data["stocks"][1]["quantity"] = "33"
        self.assertFalse(run(data, members)["review"])
        data["stocks"][2]["quantity"] = "8"
        res = run(data, members)
        self.assertEqual(res["conflicts"], ["shared_material"])
        self.assertTrue(all(o["totals"]["unplaced"] == 1 for o in res["options"]))

    def test_search_needs_later_shift_to_save_single_slot_job(self):
        data, members = orders(available="18")
        data["stocks"][1]["quantity"] = "33"
        data["works"][1]["slots"].pop()
        members[1] = replace(members[1], promised="2030-01-04")
        report = run(data, members)
        self.assertEqual(report["conflicts"], ["shared_line"])
        self.assertEqual(policy(report, "deadline")["totals"]["unplaced"], 1)
        self.assertEqual(when(policy(report)), ["2030-01-03", "2030-01-01"])
        self.assertEqual(policy(report)["totals"]["unplaced"], 0)

    def test_joint_slot_overlap_and_handover(self):
        data, members = orders(available="18")
        data["stocks"][1]["quantity"] = "33"
        s = data["works"][1]["slots"][0]
        s.update(start=moment(1, 13), end=moment(1, 14))
        self.assertEqual(run(data, members)["conflicts"], [])
        s["start"] = "2030-01-01T12:59:59+08:00"
        self.assertEqual(run(data, members)["conflicts"], ["shared_line"])
        s["line"] = "other"
        self.assertFalse(run(data, members)["review"])
        data["busy"] = [
            dict(id="maintenance", line=s["line"], start=s["start"], end=s["end"])
        ]
        second = policy(run(data, members))["orders"][1]
        self.assertEqual(second["planned_on"], "2030-01-03")
        self.assertEqual(second["state"], "late")

    def test_no_dispatch_no_release_and_expired_supply(self):
        for change, reason in (
            (dict(basis="expected", departed=None, received="0"), "no_dispatch_proof"),
            (dict(status="hold"), "receipt_not_allocated"),
            (dict(release=None), "check_arrival_and_release"),
        ):
            data, members = orders()
            data["purchases"][2]["loads"][0].update(change)
            r = run(data, members)
            self.assertTrue(all(o["totals"]["unplaced"] == 1 for o in r["options"]))
            # Force both to depend on the same now-unproven receipt.
            data["purchases"].pop(0)
            rows = policy(run(data, members))["orders"]
            self.assertTrue(
                all(
                    reason in row["reasons"] and row["state"] == "unknown"
                    for row in rows
                )
            )
        data, members = orders()
        data["stocks"][2]["through"] = "2030-01-01"
        self.assertEqual(policy(run(data, members))["totals"]["unplaced"], 1)
        data["stocks"][2]["through"] = "2029-12-31"
        self.assertEqual(policy(run(data, members))["totals"]["unplaced"], 2)

    def test_substitution_requires_confirmation_and_actual_amount(self):
        for state in ("proposed", "withdrawn", "confirmed"):
            data, members = orders()
            data["purchases"] = data["purchases"][:1]
            data["stocks"][2]["quantity"] = "8"
            for job in data["works"]:
                job["substitutions"][0]["state"] = state
            rows = policy(run(data, members))
            self.assertEqual(
                rows["totals"]["unplaced"], 1 if state == "confirmed" else 2
            )
            self.assertEqual(
                "substitution_pending" in rows["orders"][0]["reasons"],
                state == "proposed",
            )
        data["stocks"][2]["quantity"] = "7.999999"
        self.assertEqual(policy(run(data, members))["totals"]["unplaced"], 2)

    def test_release_and_stock_through_checked_at_use(self):
        data, members = orders(available="18")
        for job in data["works"]:
            job["slots"][1]["release"] = moment(2, 16)
        result = policy(run(data, members), "priority")
        self.assertEqual(when(result), ["2030-01-01", "2030-01-02"])
        self.assertEqual(result["totals"]["tight"], 1)
        for job in data["works"]:
            job["slots"][1].update(
                release="2030-01-02T16:00:01+08:00", through="2030-01-02"
            )
        self.assertEqual(policy(run(data, members))["totals"]["unplaced"], 1)
        data, members = stock_orders(["5", "5"], "10")
        members = [
            replace(m, stock=replace(m.stock, through="2030-01-01")) for m in members
        ]
        members[1] = replace(members[1], earliest="2030-01-02")
        row = policy(run(data, members))["orders"][1]
        self.assertIsNone(row["planned_on"])
        self.assertEqual(row["state"], "blocked")

    def test_order_of_consumption_and_expiration_over_priority(self):
        data, members = orders(available="9")
        for row in data["orders"]:
            row.update(jobs=[], quantity="9")
        data.update(
            works=[], purchases=data["purchases"][1:2], stocks=data["stocks"][:1]
        )
        members = [replace(m, required="9") for m in members]
        members[0] = replace(members[0], earliest="2030-01-03")
        data["stocks"][0]["through"] = "2030-01-02"
        rows = policy(run(data, members))
        self.assertEqual(when(rows), ["2030-01-03", "2030-01-01"])
        self.assertTrue(rows["orders"][0]["uses_transit"])
        self.assertFalse(rows["orders"][1]["uses_transit"])
        # A short-lived incoming load must be used before longer-lived stock.
        members[1] = replace(members[1], earliest="2030-01-02")
        data["stocks"][0]["through"] = None
        data["purchases"][0]["loads"][0]["through"] = "2030-01-02"
        rows = policy(run(data, members))
        self.assertEqual(when(rows), ["2030-01-03", "2030-01-02"])
        self.assertFalse(rows["orders"][0]["uses_transit"])
        self.assertTrue(rows["orders"][1]["uses_transit"])

    def test_overlap_is_not_arrival_and_earliest_is_a_floor(self):
        data, members = orders()
        members[0] = replace(members[0], earliest="2030-01-05")
        r = policy(run(data, members))
        self.assertEqual(r["orders"][0]["state"], "unknown")
        self.assertEqual(r["orders"][0]["reasons"], ["calendar"])
        self.assertEqual(r["orders"][1]["planned_on"], "2030-01-01")

    def test_orders_whole_and_no_stranded_dedicated_surplus_reuse(self):
        data, members = orders(quantity="31", available="0")
        data["purchases"] = data["purchases"][:1]
        data["orders"][1].update(jobs=[], quantity="2")
        members[1] = replace(members[1], required="2")
        data["works"].pop()
        r = policy(run(data, members))
        self.assertEqual(when(r), ["2030-01-01", None])
        self.assertEqual(r["orders"][1]["state"], "blocked")
        self.assertIsNone(r["orders"][1]["days_late"])

    def test_exact_decimals_large_values_and_no_context_side_effect(self):
        with localcontext() as ctx:
            ctx.prec = 3
            for qty, out in (("0.300000", 0), ("0.299999", 1)):
                r = policy(run(*stock_orders(["0.100001", "0.199999"], qty)))
                self.assertEqual(r["totals"]["unplaced"], out)
            self.assertEqual(ctx.prec, 3)
            r = policy(
                run(
                    *stock_orders(
                        ["999999999999999.999998", "0.000001"], "999999999999999.999999"
                    )
                )
            )
            self.assertEqual(r["totals"]["unplaced"], 0)


def coverage_grid():
    """All subsets are cheap here. Do not use the planner's scoring or helpers."""
    n = 0
    for wants in product((1, 2, 3, 5), repeat=3):
        for have in range(11):
            report = run(*stock_orders([str(i) for i in wants], str(have)))
            actual = policy(report)["orders"]
            ids = tuple(i for i, r in enumerate(actual) if r["planned_on"])
            subsets = [
                k
                for size in range(4)
                for k in combinations(range(3), size)
                if sum(wants[i] for i in k) <= have
            ]
            expected = min(subsets, key=lambda k: (-len(k), k))
            if not report["search_complete"] or ids != expected:
                raise AssertionError((wants, have, expected, ids))
            for plan in report["options"]:
                used = sum(
                    q
                    for q, r in zip(wants, plan["orders"], strict=True)
                    if r["planned_on"]
                )
                if used > have:
                    raise AssertionError("negative simulated availability")
            n += 1
    return n


def slot_grid():
    """Assign each job to nothing, first shift or second shift by brute force.

    Each needs 9 finished, 23 raw and 8 approved substitute. No replenishment
    of finished stock. One extra raw batch arrives before shift 2. Both shifts
    require production; the second misses the day 2 cut. No solver imports.
    """
    count = 0
    for fg, raw, alt, lines, blocked, urgent in product(
        range(1, 4),
        range(1, 3),
        range(1, 4),
        ("111", "112", "123"),
        ("000", "012", "120"),
        (0, 1, 2),
    ):
        data, members = orders(3, available=str(fg * 9))
        data["purchases"].pop(1)
        data["stocks"][1]["quantity"] = str(23 * raw - 13)
        data["stocks"][2]["quantity"] = str(alt * 8)
        for i, job in enumerate(data["works"]):
            for j, s in enumerate(job["slots"], 1):
                s["line"] = "line-" + lines[i]
                if int(blocked[i]) == j:
                    s["status"] = "cancelled"
            members[i] = replace(
                members[i], promised="2030-01-02" if i == urgent else "2030-01-04"
            )
        options = []
        for trial in product((0, 1, 2), repeat=3):
            placed = sum(bool(s) for s in trial)
            if placed > min(fg, alt, raw + 1) or trial.count(1) > raw:
                continue
            if any(s and s == int(blocked[i]) for i, s in enumerate(trial)):
                continue
            if len({(s, lines[i]) for i, s in enumerate(trial) if s}) != placed:
                continue
            dates = tuple((99, 1, 3)[s] for s in trial)
            options.append((3 - placed, int(trial[urgent] == 2), dates))
        report = run(data, members)
        chosen = policy(report)
        picked = tuple(int(x[-2:]) if x else 99 for x in when(chosen))
        actual = (chosen["totals"]["unplaced"], chosen["totals"]["late"], picked)
        if not report["search_complete"] or min(options) != actual:
            raise AssertionError(
                (fg, raw, alt, lines, blocked, urgent, min(options), actual)
            )
        count += 1
    return count


class Coverage(unittest.TestCase):
    def test_size_oracle(self):
        self.assertEqual(coverage_grid(), 704)

    def test_release_capacity_and_shared_raw_oracle(self):
        self.assertEqual(slot_grid(), 486)

    def test_coverage_and_protect_are_ideas_only(self):
        report = run(*stock_orders(["18", "8", "10"], "18"))
        base = policy(report, "priority")
        alternative = policy(report)
        self.assertEqual(base["totals"]["unplaced"], 2)
        self.assertEqual(alternative["totals"]["unplaced"], 1)
        self.assertEqual(alternative["earlier"], ["order-2", "order-3"])
        self.assertEqual(alternative["later"], ["order-1"])
        first = alternative["orders"][0]
        self.assertEqual(first["state"], "contested")
        self.assertTrue(first["competes_with"])
        self.assertIsNone(first["days_late"])
        self.assertTrue(report["advisory_only"])
        report = run(*stock_orders(["4", "4", "4"], "4"))
        self.assertEqual(when(policy(report, "protect")), [None, "2030-01-01", None])

    def test_not_every_order_is_a_competitor(self):
        data, members = stock_orders(["7", "2", "8"], "10")
        base = policy(run(data, members), "priority")
        self.assertEqual(base["orders"][2]["competes_with"], ["order-1"])

    def test_node_limit_is_deterministic_and_never_freezes_a_promise(self):
        sample = stock_orders(["1"] * 16, "8")
        r = run(*sample)
        self.assertFalse(r["search_complete"])
        self.assertEqual(r["visited"], MAX_NODES)
        self.assertEqual(r, run(*sample))
        for proposal in r["options"]:
            self.assertEqual(proposal["totals"]["unplaced"], 8)
        limited = run(*orders(), limit=1)
        self.assertEqual(limited["visited"], 1)
        self.assertFalse(limited["search_complete"])
        self.assertEqual(policy(limited)["totals"]["late"], 0)
        for limit in (True, 0, MAX_NODES + 1):
            with self.assertRaises(ValueError):
                run(*sample, limit=limit)

    def test_duplicate_and_out_of_scope_inputs_are_rejected(self):
        for index, mutate in enumerate(
            (
                lambda d: d.update(company="other"),
                lambda d: d.update(revision=True),
                lambda d: d.update(schema="supply.review.v1"),
                lambda d: d.update(recipient="buyer"),
                lambda d: d["stocks"][1].update(sku="P-01"),
                lambda d: d["stocks"][0].update(product="p-011"),
                lambda d: d["stocks"][1].update(product="p-11"),
                lambda d: d["stocks"][0].update(quantity="9"),
                lambda d: d["stocks"][0].update(unit="g"),
                lambda d: d["orders"][1].update(id=d["orders"][0]["id"]),
                lambda d: d["orders"][1].update(rank=1),
                lambda d: d["orders"][1].update(rank=True),
                lambda d: d["orders"][1].update(pool="a"),
                lambda d: d["orders"][0].update(jobs=["work-1", "work-2"]),
                lambda d: d["orders"][1].update(jobs=[]),
                lambda d: d["orders"][1].update(quantity=42),
                lambda d: d["orders"][1].update(quantity="0.0000001"),
                lambda d: d["orders"][1].update(quantity="43"),
                lambda d: d["purchases"][0]["loads"][0].update(sent="21"),
                lambda d: d["purchases"][0]["loads"][0].update(id="follow-a"),
                lambda d: d["works"][0]["substitutions"][0].update(id="swap-42-2"),
                lambda d: d["works"][0]["materials"][0].update(pool="main"),
                lambda d: d["works"][0]["slots"][0].update(id="shift-1-2"),
                lambda d: d["works"][0]["slots"][0].update(release=moment(1, 10)),
                lambda d: d["cutoffs"].reverse(),
                lambda d: d["orders"].pop(),
            )
        ):
            with self.subTest(case=index), self.assertRaises(ValueError):
                data, members = orders()
                mutate(data)
                run(data, members)
        with self.assertRaises(ValueError):
            run(*stock_orders(["1"] * 17, "16"))

    def test_mixed_balance_or_changed_documents_rejected(self):
        data, members = orders()
        for change in (
            dict(lots=sha(b"other")),
            dict(balance=sha(b"other")),
            dict(stock=replace(members[1].stock, available=None)),
            dict(stock=replace(members[1].stock, available="8")),
            dict(stock=replace(members[1].stock, warehouse="other")),
            dict(ref=members[0].ref),
            dict(demand=members[0].demand),
            dict(required="42.01"),
            dict(earliest="2030-W01-1"),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                run(data, [members[0], replace(members[1], **change)])
        separate(data, members)
        members[1] = replace(members[1], balance=members[0].balance)
        with self.assertRaises(ValueError):
            run(data, members)
