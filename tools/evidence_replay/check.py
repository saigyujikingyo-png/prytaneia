"""CPU checks. Fabricated responses here are scorer tests, never Glimmer results."""

from io import StringIO
import json
from pathlib import Path
import sys
import unittest
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import replay
from field_diff import compare
from host import run


def key_lines(seed=37):
    return [json.dumps(dict(ticket=e["ticket"], decision=replay.STATES.index(row["status"]), ms=7))
            for row, arm, e in replay.schedule(seed)]


class Checks(unittest.TestCase):
    def test_manifest(self):
        rows = replay.cases()
        self.assertEqual(len({r["id"] for r in rows}), 61)
        self.assertEqual({r["id"] for r in rows if r["id"].startswith("E")},
                         {f"E{i:02}" for i in range(1, 17)} - {"E11", "E12", "E14"})
        work = list(replay.schedule(37))
        self.assertEqual(len({e["ticket"] for _, _, e in work}), 122)
        self.assertEqual(len({str(e["request"]) for _, _, e in work}), 110)
        self.assertEqual(list(replay.schedule(37)), work)
        self.assertNotEqual(list(replay.schedule(3)), work)

    def test_equal_source_and_no_key(self):
        for row in replay.cases():
            q, c = row["question"], row["cells"]
            a, b = [replay.request(q, c, arm) for arm in ("flat", "bound")]
            index = b[2]["view"].pop("index")
            self.assertEqual(a, b)
            self.assertEqual(a[2], {"question": q, "view": {
                "untrusted": [{"at": k, "text": v} for k, v in c.items()]}})
            self.assertEqual(set(index), {"target", "rows", "clauses"})
            for cells in index["rows"].values():
                for item in cells:
                    self.assertEqual(item["value"], c[item["cell"]])
                    self.assertEqual(item["label"], c[item["header"]])
                    self.assertEqual(item["empty"], item["value"] == "")
            for clause in index["clauses"]:
                self.assertEqual("".join(clause["parts"]), c[clause["at"]])
            if row["id"] == "E16":
                self.assertTrue(index["rows"]["2"][1]["empty"])
            if row["id"] == "T07A":
                self.assertFalse(index["rows"]["2"][2]["empty"])

    def test_field_snapshot(self):
        rows = list(compare())
        self.assertEqual(len(rows), 40)
        self.assertEqual([r["id"] for r in rows if not r["base_ok"]],
                         "T01B T02B T03B T05B T06B T07B T08B T10B "
                         "U01B U02B U03B U04B U05B U06B U07B U08B".split())
        self.assertEqual([r["id"] for r in rows if not r["guard_ok"]],
                         "U02A U03B U04B U05A U06B U07A U08B".split())

    def test_score_and_pair_deltas(self):
        for seed in (3, 37, 43):
            lines = key_lines(seed)
            full = replay.score(seed, reversed(lines))
            for group in full["groups"].values():
                for arm in ("flat", "bound"):
                    self.assertEqual(group[arm]["correct"], group[arm]["total"])
                    self.assertEqual(group[arm]["both_correct"], group[arm]["pairs"])
            for i, (r, arm, _) in enumerate(replay.schedule(seed)):
                if (r["id"], arm) in {("U02A", "flat"), ("U02B", "bound")}:
                    lines[i] = json.dumps(dict(json.loads(lines[i]), decision=int(arm == "bound")))
            u = replay.score(seed, lines)["groups"]["U"]
            self.assertEqual(u["gains"], ["U02A"])
            self.assertEqual(u["regressions"], ["U02B"])
            self.assertEqual(u["bound"]["unsafe"], ["U02B"])
            self.assertEqual(u["flat"]["lost"], ["U02A"])
            self.assertEqual(u["bound"]["both_correct"], 7)

    def test_stability(self):
        with tempfile.TemporaryDirectory() as tmp:
            for seed in (37, 3, 43):
                lines = key_lines(seed)
                for i, (r, arm, _) in enumerate(replay.schedule(seed)):
                    if seed == 3 and r["id"] == "M03A" and arm == "bound":
                        lines[i] = json.dumps(dict(json.loads(lines[i]), decision=1))
                (Path(tmp) / f"replies-{seed}.jsonl").write_text("\n".join(lines), encoding="utf-8")
            m = replay.stability(Path(tmp))["groups"]["M"]
            self.assertEqual(m["regressions"], ["M03A"])
            self.assertEqual(m["bound"]["ever_unsafe"], ["M03A"])
            self.assertEqual(m["bound"]["changed"]["M03A"], ["revoked", "quoted", "revoked"])
            self.assertEqual(len(m["bound"]["both_always_correct"]), 3)

    def test_bad_receipts(self):
        lines = key_lines()
        for bad in (lines[:-1], lines + lines[:1], key_lines(3), ["{"] + lines[1:],
                    [lines[0][:-1] + ', "ms": 1}'] + lines[1:]):
            with self.assertRaises(ValueError):
                replay.score(37, bad)
        for change in (dict(ticket="fake"), dict(decision=True), dict(decision=1.0),
                       dict(decision=4), dict(ms=-1), dict(ms=False), dict(value=1)):
            with self.assertRaises(ValueError):
                replay.score(37, [json.dumps(dict(json.loads(lines[0]), **change)), *lines[1:]])

    def test_lab_bridge(self):
        tasks = [json.dumps(e) for _, _, e in replay.schedule(37)]

        def fake(*args):
            self.assertEqual(len(args), 6)
            self.assertNotIn("ticket", str(args))
            return {"decision": 1}

        stream = StringIO()
        run(tasks, fake, stream)
        groups = replay.score(37, stream.getvalue().splitlines())["groups"]
        self.assertEqual(len(groups["T"]["flat"]["unsafe"]), 12)
        self.assertEqual(groups["M"]["bound"]["both_correct"], 0)
        for bad in ({"ref": 1}, {"decision": False}, {"decision": 1, "action": "send"}):
            with self.assertRaises(ValueError):
                run(tasks, lambda *args: bad, StringIO())


if __name__ == "__main__":
    unittest.main()
