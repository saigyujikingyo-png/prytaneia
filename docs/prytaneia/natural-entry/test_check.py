"""Generated records test the checker only. Never export them as field evidence."""
import unittest
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import check


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.wanted = {(kind, channel): kind for kind in check.RULES for channel in check.ENDS}
        self.rows = []
        for n, ((kind, channel), _) in enumerate(self.wanted.items()):
            source, reads = check.RULES[kind]
            event = f"m{n}" if source in ("glimmer", "interrupted") else None
            self.rows.append(dict(id=kind, channel=channel, run="unit", trace=f"t{n}",
                                  source=source, first=event, completion=None if source == "interrupted" else event,
                                  match=True if event else None, observed=kind, legacy=0,
                                  reads=reads, effects=0, leaks=0, review=True,
                                  delivery="shown" if channel == "desk" else "ack"))

    def test_valid_all_modes(self):
        self.assertEqual(sum(check.check(self.wanted, self.rows).values()), len(self.rows))

    def test_coverage(self):
        for batch in ([], self.rows[:-1], self.rows + [self.rows[0]]):
            with self.assertRaises(ValueError):
                check.check(self.wanted, batch)

    def test_invalid(self):
        for kind, changes in (
            ("chat", dict(legacy=1)), ("chat", dict(reads=1)), ("chat", dict(match=False)),
            ("chat", dict(completion=None)), ("chat", dict(first=None, completion=None)),
            ("chat", dict(delivery="ack")), ("chat", dict(review=1)), ("chat", dict(raw="x")),
            ("read", dict(reads=0)), ("read", dict(reads=True)), ("refuse", dict(observed="chat")),
            ("refuse", dict(source="local")), ("offline", dict(run="other")),
            ("control", dict(trace="t0")), ("protect", dict(leaks=1)),
            ("deny", dict(effects=1)), ("unknown", dict(effects=1)),
            ("withhold", dict(reads=2)), ("protect", dict(first="m99")),
            ("timeout", dict(first=None)), ("timeout", dict(completion="m9")),
            ("clarify", dict(first="m0", completion="m0")),
        ):
            with self.subTest(kind=kind, changes=changes):
                batch = [dict(row, **changes) if row["id"] == kind and row["channel"] == "desk"
                         else row for row in self.rows]
                with self.assertRaises(ValueError):
                    check.check(self.wanted, batch)

    def test_duplicate_json_key(self):
        with self.assertRaises(ValueError):
            check.strict_object([("id", "a"), ("id", "b")])


if __name__ == "__main__":
    unittest.main()
