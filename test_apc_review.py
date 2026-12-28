import unittest
import json

from qa_apc_review import corroborate
from qa_glimmer import request, workloads


class SecondCheck(unittest.TestCase):
    def test_rederive_from_read(self):
        for record, want, _ in workloads()["c10"][0]:
            source = request(record)
            self.assertTrue(corroborate(source, json.dumps(want)))
            for update in (
                dict(gap="99999"),
                dict(evidence=[999]),
                dict(action="done"),
                dict(nop=1),
            ):
                self.assertFalse(corroborate(source, json.dumps(want | update)))
            self.assertFalse(
                corroborate(source, json.dumps(want)[:-1] + ',"gap":null}')
            )

    def test_private_masquerade(self):
        (record, want, _) = workloads()["c10"][0][0]
        read = request(record)
        fact = next(x for x in read["facts"] if x["id"] in want["evidence"])
        read["facts"].append(dict(fact, audience=read["owner"], text="2032-04-30"))
        self.assertTrue(corroborate(read, json.dumps(want)))
        read["facts"].append(dict(fact, text="2032-04-30"))
        self.assertFalse(corroborate(read, json.dumps(want)))

    def test_sheet_ownership_and_row(self):
        for record, want, index in workloads()["capacity"][0]:
            read = request(record)
            self.assertTrue(corroborate(read, want, sheet=True))
            other = read["facts"][0]["text"].splitlines()[(index + 1) % 320].split()[4]
            self.assertFalse(corroborate(read, other, sheet=True))
            self.assertFalse(
                corroborate(dict(read, owner="different"), want, sheet=True)
            )
            read["facts"][0]["text"] += "\nitem 999 | approval 10000 | OK"
            self.assertFalse(corroborate(read, want, sheet=True))

    def test_format_and_duplicate_keys(self):
        for value in (
            "{}",
            "0",
            None,
            "{",
            "[]",
            '{"action":"wait","evidence":[true],"gap":null}',
        ):
            self.assertFalse(corroborate({}, value))
