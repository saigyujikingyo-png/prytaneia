import unittest

from qa_attention_overlap import window, workload


class DayTest(unittest.TestCase):
    def test_replay_is_once_per_request_and_unknowns_are_kept(self):
        def measure(key, query, *args):
            self.assertNotIn("gold", query)
            return dict(id=key, state="unknown"), None

        def fake(*args, **kwargs):
            self.assertEqual(kwargs["suite"], "day")
            yield dict(arm=kwargs["arm"])

        row = window(8111, "rules", "cold", measure=measure, scenario=fake)
        self.assertEqual([len(r["stream"]) for r in row["waves"]], [10] * 3)
        results = [e for r in row["waves"] for e in r["stream"]]
        self.assertEqual(
            {r["id"] for r in results}, {key for jobs in workload() for key, *_ in jobs}
        )
        self.assertFalse(any(r["matched"] for r in results))
        self.assertEqual(row["background"]["day"]["arm"], "rules")
        self.assertLess(row["open_ns"], row["close_ns"])
