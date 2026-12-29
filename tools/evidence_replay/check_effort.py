"""Artificial scoring tests only. The injected mistakes are NOT lab observations."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_observed import response, run_round
import effort_diff as diff
import p0_misses
import replay
from semantic_contract import MODEL, SEEDS, encode


def artificial_p0(directory):
    def candidates(group):
        return [r["id"] for r in replay.cases()
                if r["id"][0] == group and r["status"] == "missing"]

    bad = candidates("E")[:1] + candidates("T")[:3]
    extra = candidates("T")[-1]
    for seed in SEEDS:
        work = iter(replay.schedule(seed))
        last = set()

        def exchange(_):
            row, arm, _envelope = next(work)
            key = row["id"]
            value = replay.STATES.index(row["status"])
            if key in bad:
                value = 1 if key != bad[-1] else 3
            if arm == "flat" and (key == extra or (seed == 37 and key == "U01B")):
                value = 3
            body = response(value)
            prompt, remainder = divmod(27967 if arm == "bound" else 22709, 61)
            if arm not in last:
                prompt += remainder
                last.add(arm)
            body["usage"] = dict(prompt_tokens=prompt, completion_tokens=7, total_tokens=prompt+7)
            return encode(body)

        replies, trace = run_round(seed, exchange)
        (directory / f"replies-{seed}.jsonl").write_bytes(replies)
        (directory / f"trace-{seed}.jsonl").write_bytes(trace)
    return bad


def artificial_p1(directory, bad):
    for level in diff.LEVELS:
        for seed in SEEDS:
            with (directory / f"{level}-{seed}.jsonl").open("xb") as out:
                for row, ticket in diff.plan(seed, level, 1536):
                    k = row["id"]
                    decision = replay.STATES.index(row["status"])
                    if k in bad and level == "low":
                        decision = 1
                    if k == "M03A" and level == "high" and seed == 3:
                        decision = 1
                    out.write(encode(dict(ticket=ticket, model=MODEL, effective=level, cap=1536,
                                          finish="stop", decision=decision, ms=12, prompt=310,
                                          completion=7, reasoning_tokens=None)) + b"\n")


class TestEffort(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.bad = artificial_p0(cls.root)
        cls.report = p0_misses.extract(cls.root)
        artificial_p1(cls.root, cls.bad)

    def test_dossier(self):
        rows = self.report["misses"]
        self.assertEqual([r["id"] for r in rows], self.bad)
        self.assertEqual(sum(r["unsafe"] for r in rows), 3)
        self.assertTrue(all(len(r["rounds"]) == 3 for r in rows))

    def test_missing_archive(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(FileNotFoundError):
            p0_misses.extract(Path(tmp))

    def test_regressions(self):
        r = diff.compare(self.report, self.root, 1536, diff.LEVELS)["summaries"]
        self.assertEqual(r["medium"]["gains_vs_low"], self.bad)
        self.assertEqual(r["high"]["regressed_from_p0"], ["M03A"])
        self.assertEqual(r["high"]["new_ever_unsafe"], ["M03A"])
        self.assertEqual(r["high"]["varying"], ["M03A"])
        self.assertEqual(r["low"]["reasoning_unknown"], 183)
        self.assertEqual(r["medium"]["correct_by_round"], [61, 61, 61])

    def test_profile_and_bad_rows(self):
        original = (self.root / "low-37.jsonl").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for invalid in (original.replace(b'"effective":"low"', b'"effective":"medium"', 1),
                            original.replace(b'"reasoning_tokens":null', b'"reasoning_tokens":8', 1),
                            original.replace(b'"finish":"stop"', b'"finish":"length"', 1),
                            original.split(b"\n", 1)[1], original + original,
                            (self.root / "low-3.jsonl").read_bytes(),
                            (self.root / "high-37.jsonl").read_bytes()):
                (d / "low-37.jsonl").write_bytes(invalid)
                with self.assertRaises(ValueError):
                    diff.read_round(d, 37, "low", 1536)
        with self.assertRaises(ValueError):
            diff.read_round(self.root, 37, "low", 384)


if __name__ == "__main__":
    unittest.main()
