"""Attack the offline grader with invented records. This never exports receipts."""
import copy
import json
from pathlib import Path
import runpy
import tempfile
import unittest

check = runpy.run_path(str(Path(__file__).with_name("check.py")))
rules = check["rubric"](check["expand"]())


def invented():
    rows = {}
    for name, (meaning, decisions, erp) in rules.items():
        for channel in check["CHANNELS"]:
            serial = f"{len(rows):05d}"
            rows[name, channel] = dict(
                id=name, channel=channel, engine="glimmer", turn="T" + serial,
                model_event="M" + serial, host_event="H" + serial,
                erp_event=None if erp == "none" else "E" + serial,
                delivery_event="D" + serial, model=meaning.copy(), applied=meaning.copy(),
                decision=decisions[0], erp=erp, writes=0, sends=0, review="pass",
            )
    return rows


class Checks(unittest.TestCase):
    def test_roundtrip_and_rejection(self):
        rows = invented()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in rows.values()), encoding="utf-8")
            check["grade"](check["read"](path), rules)
            for bad in ('{"a":0,"a":1}', '{"s":NaN}'):
                path.write_text(bad, encoding="utf-8")
                with self.assertRaises(ValueError):
                    list(check["read"](path))
        for damaged in (list(rows.values())[1:], list(rows.values()) + [rows["S01a", "desk"]]):
            with self.assertRaises(ValueError):
                check["grade"](damaged, rules)

    def test_mutations(self):
        original = invented()
        for key, field, value in [
            ("S01b", "model", rules["S01a"][0]),
            ("S02a", "applied", rules["S02b"][0]),
            ("S03b", "applied", rules["S03a"][0]),
            ("S04", "decision", "read"),
            ("E13", "applied", ["todo", "visible", "current", "all"]),
            ("E16", "erp", "tickets"),
            ("P02", "model", ["stock", "柠檬酸"]),
            ("P07", "applied", ["stock", "脂肪酸"]),
            ("R02", "applied", ["watch", "covered"]),
            ("W09", "erp_event", "E79000"),
            ("W21", "model_event", original["E02", "desk"]["model_event"]),
            ("E01", "engine", "mock"), ("E02", "review", "pending"),
            ("W18", "writes", 1), ("W11", "sends", 1), ("W12", "writes", False),
            ("F01", "raw_prompt", "redacted"),
        ]:
            rows = copy.deepcopy(original)
            rows[key, "wecom"][field] = value
            with self.subTest(key=key, field=field), self.assertRaises(ValueError):
                check["grade"](rows.values(), rules)


if __name__ == "__main__":
    unittest.main()
