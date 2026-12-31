"""Offline contract checks. No calls to staff systems or inference."""
from copy import deepcopy
import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator, ValidationError

HERE = Path(__file__).parent
SCHEMA = json.loads((HERE / "review.schema.json").read_text(encoding="utf-8"))
EXAMPLE = json.loads((HERE / "review.example.json").read_text(encoding="utf-8"))
CHECK = Draft202012Validator(SCHEMA)


def inspect_step(ask, *, found=(), read=(), options=(), prior=()):
    """Check references in a synthetic snapshot. The fixture supplies host state."""
    CHECK.validate(ask)
    if not set(ask.get("refs", ())) <= set(found):
        raise ValueError("unlisted reference")
    if ask["op"] == "verify" and ask["option"] not in options:
        raise ValueError("option unavailable")
    for note in ask.get("notes", []):
        cited = set(note["support"]) | set(note["counter"])
        if not cited <= set(read):
            raise ValueError("unread evidence")
        if "prior" in note and note["prior"] not in prior:
            raise ValueError("prior version unavailable")


class Contract(unittest.TestCase):
    def setUp(self):
        self.plan = deepcopy(EXAMPLE["steps"][-1]["ask"])
        self.refs = set(EXAMPLE["source"])

    def test_example(self):
        Draft202012Validator.check_schema(SCHEMA)
        state = dict(found=set(), read=set(), options=set())
        for step in EXAMPLE["steps"]:
            inspect_step(step["ask"], **state)
            for key, values in state.items():
                values.update(step.get(key, []))
        self.assertEqual(state["read"], self.refs)

    def test_deliberate_silence_and_deferral(self):
        inspect_step(dict(protocol="review/1", op="stop", reason="没有新的依据。"))
        inspect_step(dict(protocol="review/1", op="defer", minutes=40, reason="稍后复查。"))

    def test_no_new_authority(self):
        for field in ("company", "employee", "send", "sql", "permission", "write"):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                inspect_step({**self.plan, field: True}, read=self.refs)

    def test_unlisted_and_unavailable(self):
        for step in EXAMPLE["steps"][1:3]:
            with self.subTest(op=step["ask"]["op"]), self.assertRaises(ValueError):
                inspect_step(step["ask"])

    def test_unread_or_withdrawn(self):
        with self.assertRaisesRegex(ValueError, "unread"):
            inspect_step(self.plan, found=self.refs, read=self.refs - {"s3"})

    def test_counterevidence_must_also_be_read(self):
        self.plan["notes"][0]["counter"] = ["foreign"]
        with self.assertRaisesRegex(ValueError, "unread"):
            inspect_step(self.plan, read=self.refs)

    def test_empty_basis_and_unsupported_kind(self):
        for field, value in (("support", []), ("statement", " "), ("kind", "approved_fact"),
                             ("support", ["s1", "s1"]), ("instruction", "overwrite")):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                proposed = deepcopy(self.plan)
                proposed["notes"][0][field] = value
                inspect_step(proposed, read=self.refs)

    def test_retire_is_version_bound(self):
        note = self.plan["notes"][0]
        note["kind"] = "retire"
        with self.assertRaises(ValidationError):
            inspect_step(self.plan, read=self.refs)
        note["prior"] = "m7_v2"
        with self.assertRaisesRegex(ValueError, "prior"):
            inspect_step(self.plan, read=self.refs, prior={"m7_v3"})
        inspect_step(self.plan, read=self.refs, prior={"m7_v2"})


if __name__ == "__main__":
    unittest.main()
