"""Offline model comparisons. The fixtures contain only synthetic office records."""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from central import encode
import qa_model_regression as regression
from qa_model_candidates import parse


BASE = regression.BASE
Q38, Q4 = regression.ARCHIVED[1:]
REPORT = regression.SOURCE / f"{Q4}.json"
REPORT_PIN = "b77687214eeb565d6361837fab71dd453f0fce15706bf9c134e0925083c33de8"


class PairedRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch("socket.socket", side_effect=AssertionError("no network")):
            cls.summary, cls.raw = regression.compare()
        cls.rows = list(map(parse, cls.raw.splitlines()))
        cls.c = cls.summary["comparisons"]

    def test_checked_in_regression_report(self):
        reference = regression.SOURCE.parent / "model-regression.json"
        self.assertEqual(reference.read_bytes(), (encode(self.summary) + "\n").encode())

    def test_anchored_values_may_have_wrong_meaning_in_either_direction(self):
        views = [r for r in self.rows if r["panel"] == "clarified"]
        for i, wrong, right in ((31, Q4, BASE), (86, BASE, Q4)):
            sample = views[i - 1]
            self.assertEqual(sample["ordinal"], i)
            self.assertEqual(sample["missing"], ["supply"])
            answers = sample["answers"]
            self.assertEqual(answers[right]["status"], "exact")
            self.assertFalse(answers[right]["anchored_fill"])
            self.assertEqual(answers[wrong]["status"], "wrong")
            self.assertTrue(answers[wrong]["filled_absent"])
            self.assertTrue(answers[wrong]["anchored_fill"])
        self.assertEqual(
            self.c[Q4]["clarified"]["risks"]["anchored_fill"],
            {"no→no": 46, "no→yes": 7, "yes→no": 13, "yes→yes": 6},
        )

    def test_pinned_receipts_and_complete_pairing(self):
        self.assertEqual(self.summary["rows_sha256"], sha256(self.raw).hexdigest())
        self.assertEqual(self.summary["rows"], 1740)
        self.assertEqual(len({(r["panel"], r["id"]) for r in self.rows}), 1740)
        self.assertEqual(len(self.rows), 1740)
        self.assertEqual(self.summary["numbered_supplement"], "PAIRED")
        self.assertNotIn(b'"text":', self.raw)
        self.assertNotIn(b'"messages":', self.raw)
        for name in (Q38, Q4):
            self.assertEqual(len(self.c[name]), 13)
            for grp, d in self.c[name].items():
                matches = [r["answers"] for r in self.rows if r["panel"] == grp]
                self.assertEqual(
                    sum(d[k] for k in ("kept", "gained", "lost", "neither")),
                    len(matches),
                )
                self.assertEqual(sum(d["changes"].values()), d["requests"])
                self.assertEqual(
                    d["kept"] + d["lost"],
                    sum(a[BASE]["status"] == "exact" for a in matches),
                )
                self.assertEqual(
                    d["kept"] + d["gained"],
                    sum(a[name]["status"] == "exact" for a in matches),
                )

    def test_more_correct_overall_can_hide_new_errors(self):
        d = self.c[Q4]["clarified"]
        self.assertEqual(
            [d[k] for k in ("kept", "lost", "gained", "neither")], [177, 12, 21, 6]
        )
        self.assertEqual(
            d["risks"]["filled_absent"],
            {"no→no": 44, "no→yes": 7, "yes→no": 15, "yes→yes": 6},
        )
        self.assertEqual(
            d["every_variant"],
            {"all→all": 2, "all→not_all": 3, "not_all→all": 2, "not_all→not_all": 5},
        )

    def test_invalid_or_missing_does_not_become_a_correct_abstention(self):
        miss = self.c[Q4]["structured"]["risks"]["missed_conflict"]
        self.assertEqual(
            miss, {"invalid→no": 3, "invalid→yes": 1, "no→no": 39, "no→yes": 17}
        )
        self.assertEqual(sum(miss.values()), 60)
        self.assertEqual(self.c[Q38]["c4"]["changes"]["invalid→unknown"], 1)
        terminals = Counter(
            (r["panel"], k, v["status"])
            for r in self.rows
            for k, v in r["answers"].items()
            if v["status"] in ("unknown", "no_answer")
        )
        self.assertEqual(
            terminals,
            {
                ("c4", Q38, "unknown"): 1,
                ("c4", Q4, "no_answer"): 1,
                ("c10", Q4, "no_answer"): 1,
                ("options", Q4, "no_answer"): 4,
            },
        )

    def test_same_prompts_with_different_constraints_stay_separate(self):
        rows = {
            g: [r["id"] for r in self.rows if r["panel"] == g]
            for g in ("choices", "options")
        }
        self.assertEqual(rows["choices"], rows["options"])
        self.assertEqual(self.c[Q4]["options"]["kept"], 0)
        self.assertEqual(self.c[Q4]["choices"]["kept"], 66)
        self.assertEqual(self.c[Q4]["choices"]["changes"]["exact→invalid"], 4)
        self.assertEqual(self.c[Q4]["two"]["lost"], 2)

    def test_external_verified_receipt_uses_only_matched_panels(self):
        report, body = regression.compare(REPORT, REPORT_PIN)
        self.assertEqual(report["numbered_supplement"], "NOT_PAIRED")
        self.assertEqual(len(body.splitlines()), 1668)
        self.assertEqual(
            report["comparisons"]["candidate"],
            {k: v for k, v in self.c[Q4].items() if k != "choices"},
        )
        self.assertEqual(report["sources"]["candidate"], self.summary["sources"][Q4])

    def test_missing_pin_changed_pin_or_reused_receipts(self):
        for args in (
            (REPORT,),
            (None, REPORT_PIN),
            (REPORT, "0" * 64),
            (
                regression.SOURCE / f"{BASE}.json",
                self.summary["sources"][BASE]["report_sha256"],
            ),
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                regression.compare(*args)


class BadReceipts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.specs = regression.workloads()
        cls.source = parse(REPORT.read_bytes())
        cls.archive = regression.archive(
            REPORT.with_suffix(".zip"), cls.source["receipts_sha256"]
        )

    def run_group(self, name, *, files=None, source=None):
        source = source or self.source
        return regression.panel_rows(
            files or self.archive,
            name,
            self.specs[name],
            source,
            source["panels"][name],
            set(),
        )

    def change_events(self, name, change):
        files = self.archive.copy()
        path = name + "/attempts.jsonl"
        events = list(map(parse, files[path].splitlines()))
        change(events)
        files[path] = "".join(encode(e) + "\n" for e in events).encode()
        return files

    def test_original_rejects_changed_zip_even_next_to_a_real_report(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "other.json"
            path.write_bytes(REPORT.read_bytes())
            path.with_suffix(".zip").write_bytes(
                REPORT.with_suffix(".zip").read_bytes() + b"!"
            )
            with self.assertRaisesRegex(ValueError, "pin other.zip"):
                regression.read_run(path, REPORT_PIN, self.specs, set())

    def test_unexpected_zip_entries_never_extracted(self):
        with TemporaryDirectory() as tmp:
            z = Path(tmp) / "extra.zip"
            with ZipFile(z, "x") as out:
                for k, v in self.archive.items():
                    out.writestr(k, v)
                out.writestr("../escaped", b"unexpected")
            with self.assertRaisesRegex(ValueError, "archive layout"):
                regression.archive(z, sha256(z.read_bytes()).hexdigest())

    def test_model_schema_revision_or_request_list_changed(self):
        for key, value in (
            ("checkpoint", "other"),
            ("revision", "0" * 40),
            ("requests_sha256", "0" * 64),
            ("schema_sha256", None),
            ("concurrency", 8),
            ("enable_thinking", True),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.run_group(
                    "structured",
                    files=self.change_events(
                        "structured", lambda e: e[0].update({key: value})
                    ),
                )

    def test_summed_score_alone_is_insufficient(self):
        for field in ("case", "ordinal", "body"):
            data = self.archive.copy()
            returns = parse(data["typed/returns.json"])
            rows = returns["rows"]
            if field == "case":
                rows[1] = rows[0]
            elif field == "ordinal":
                rows[0], rows[1] = rows[1], rows[0]
            else:
                rows[1]["text"] += " "
            data["typed/returns.json"] = encode(returns).encode()
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.run_group("typed", files=data)
        source = deepcopy(self.source)
        source["panels"]["typed"]["breakdown"]["all"]["exact"] += 1
        with self.assertRaisesRegex(ValueError, "score differs"):
            self.run_group("typed", source=source)

    def test_terminals_can_finish_in_any_order_within_the_same_wave(self):
        def reorder(events):
            events[11:21] = events[11:21][::-1]

        changed = self.change_events("views", reorder)
        self.assertEqual(
            self.run_group("views", files=changed), self.run_group("views")
        )
        for change in (
            lambda e: e[11].update(wave=2),
            lambda e: e.pop(12),
            lambda e: e[11].update(id=e[12]["id"]),
            lambda e: e[11]["usage"].update(
                response_id_sha256=e[12]["usage"]["response_id_sha256"]
            ),
            lambda e: e[11].update(state="no_answer", reason="length"),
        ):
            with self.subTest(fn=change), self.assertRaises(ValueError):
                self.run_group("views", files=self.change_events("views", change))

    def test_split_batch_binds_prior_and_never_reissues_unknown(self):
        report = parse((regression.SOURCE / f"{Q38}.json").read_bytes())
        files = regression.archive(
            regression.SOURCE / f"{Q38}.zip", report["receipts_sha256"]
        )
        data = self.run_group("c4", source=report, files=files)
        self.assertEqual(len(data), 192)
        self.assertEqual(list(data.values())[84:88].count({"status": "unknown"}), 1)
        for part in ("prefix", "c4"):
            changed = files.copy()
            path = part + "/attempts.jsonl"
            if part == "prefix":
                changed[path] = changed[path].replace(b"ValueError", b"OtherError")
            else:
                changed[path] = changed[path].replace(b'"offset":88', b'"offset":87')
            with (
                self.subTest(part=part),
                self.assertRaisesRegex(ValueError, "wrong run settings"),
            ):
                self.run_group("c4", source=report, files=changed)

    def test_wrong_document_slot_item_or_claim(self):
        for change in (
            lambda e: e[0].update(slots=10),
            lambda e: e[2].update(asked=42),
            lambda e: e[2].update(exact=not e[2]["exact"]),
        ):
            with self.subTest(fn=change), self.assertRaises(ValueError):
                self.run_group("two", files=self.change_events("two", change))
