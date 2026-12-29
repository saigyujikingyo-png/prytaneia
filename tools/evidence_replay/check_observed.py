"""No inference or network. Verify the wrapper and grader with artificial responses."""

import copy
from io import StringIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import observed
import readout
import replay
from semantic_contract import COUNT, MODEL, SEEDS, decode, digest, encode, payload, preflight, strict


def response(decision=1):
    return {
        "model": MODEL,
        "choices": [{
            "index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": encode({"decision": decision}).decode()},
        }],
        "usage": {"prompt_tokens": 320, "completion_tokens": 6, "total_tokens": 326},
    }


def stream(rows):
    return b"".join(encode(row) + b"\n" for row in rows)


def run_round(seed, exchange):
    data = readout.freeze(seed)
    replies, trace = StringIO(), StringIO()
    observed.measure(data, seed, digest(data), exchange, replies, trace)
    return replies.getvalue().encode(), trace.getvalue().encode()


class Request(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = readout.freeze(37)
        cls.records = [strict(line) for line in cls.data.splitlines()]
        cls.flat = next(r["request"] for r in cls.records if "index" not in r["request"][2]["view"])
        cls.bound = next(r["request"] for r in cls.records if r["request"][2]["view"].get("index", {}).get("rows"))

    def test_original_order_exactly_once(self):
        seen = []

        def exchange(raw):
            obj = strict(raw)
            self.assertEqual(obj["model"], MODEL)
            self.assertFalse({"ticket", "seed", "answer", "expected", "tools", "stream_options"} & obj.keys())
            self.assertEqual([m["role"] for m in obj["messages"]], ["system", "user", "assistant"])
            self.assertEqual(obj["messages"][0]["content"], replay.RULES)
            self.assertEqual(obj["messages"][1]["content"], encode(self.records[len(seen)]["request"][2]).decode())
            self.assertEqual(obj["messages"][2]["content"], "")
            self.assertEqual(obj["response_format"]["json_schema"]["name"], "semantic")
            self.assertEqual(obj["chat_template_kwargs"]["reasoning_effort"], "low")
            self.assertEqual(obj["max_completion_tokens"], 24)
            seen.append(raw)
            return encode(response(len(seen) % 4))

        replies, trace = run_round(37, exchange)
        checked = observed.check(self.data, 37, digest(self.data), replies, trace)
        self.assertEqual(len(checked), COUNT)
        self.assertEqual(seen, [payload(r["request"]) for r in self.records])
        self.assertEqual(len(set(seen)), 110)
        self.assertEqual([r["decision"] for r in checked], [(i + 1) % 4 for i in range(COUNT)])

    def test_whole_round_validated_before_dispatch(self):
        bad = copy.deepcopy(self.records)
        bad[-1]["ticket"] = "0" * 64
        dirty = self.data.replace(b'{"ticket":', b'{"ticket":"other","ticket":', 1)
        for data in (stream(bad), stream(self.records[::-1]), self.data[:-1], dirty,
                     readout.freeze(3), stream(self.records[:-1]), stream(self.records * 2)):
            with self.assertRaises(ValueError):
                observed.measure(data, 37, digest(data), self.fail, StringIO(), StringIO())
        for seed, pin in ((True, digest(self.data)), (37.0, digest(self.data)),
                          (0, digest(self.data)), (37, "0" * 64)):
            with self.assertRaises(ValueError):
                preflight(self.data, seed, pin)

    def test_incompatible_profile_and_schema(self):
        for idx, value in ((0, "citation"), (1, replay.RULES + "。"), (4, 24.0),
                           (5, "high"), (3, {"decision": {"type": "integer", "enum": [False, 1, 2, 3]}})):
            req = copy.deepcopy(self.flat)
            req[idx] = value
            with self.assertRaises(ValueError):
                payload(req)
        with self.assertRaises(ValueError):
            payload(self.flat + ["extra"])

    def test_untrusted_view_integrity(self):
        req = copy.deepcopy(self.flat)
        req[2]["status"] = "quoted"
        with self.assertRaises(ValueError):
            payload(req)
        req = copy.deepcopy(self.flat)
        cells = req[2]["view"]["untrusted"]
        cells.append(cells[0])
        with self.assertRaises(ValueError):
            payload(req)
        req = copy.deepcopy(self.bound)
        idx = req[2]["view"]["index"]
        next(iter(idx["rows"].values()))[0]["value"] += "!"
        with self.assertRaises(ValueError):
            payload(req)
        req = copy.deepcopy(self.bound)
        req[2]["view"]["index"]["clauses"] = [{"at": "outside", "parts": ["a"]}]
        with self.assertRaises(ValueError):
            payload(req)

    def test_stop_partial_and_no_retry(self):
        for failure in (TimeoutError, ConnectionError, ValueError):
            replies, trace = StringIO(), StringIO()
            attempted = []

            def exchange(raw):
                attempted.append(raw)
                if len(attempted) == 4:
                    if failure is ValueError:
                        return encode(response(True))
                    raise failure()
                return encode(response(2))

            with self.assertRaises(failure):
                observed.measure(self.data, 37, digest(self.data), exchange, replies, trace)
            self.assertEqual(len(attempted), 4)
            self.assertEqual(len(trace.getvalue().splitlines()), 3)
            self.assertEqual(len(replies.getvalue().splitlines()), 3)
            with self.assertRaises(ValueError):
                observed.check(self.data, 37, digest(self.data), replies.getvalue().encode(), trace.getvalue().encode())

    def test_nonempty_sinks(self):
        replies = StringIO()
        replies.write("kept")
        with self.assertRaises(ValueError):
            observed.measure(self.data, 37, digest(self.data), self.fail, replies, StringIO())


class Answer(unittest.TestCase):
    def test_integer_only(self):
        for value in range(4):
            self.assertEqual(decode(encode(response(value))), (value, 320, 6))
        for value in (False, True, "2", None, 0.0, 4, -1, [], {}):
            with self.assertRaises(ValueError):
                decode(encode(response(value)))

    def test_duplicate_keys_and_hidden_trailers(self):
        for body in ('{"decision":1,"decision":1}', '{"decision":2,"other":0}',
                     '{"decision":0}[]', '{"decision":NaN}', '{"decision":1e500}',
                     '1', '{"decision":1} more', '{}', '"\\ud800"'):
            obj = response()
            obj["choices"][0]["message"]["content"] = body
            with self.assertRaises(ValueError):
                decode(encode(obj))
        for data in (b"\xff", b"", b"x" * 70_000, b'{"model":"a",' + encode(response())[1:]):
            with self.assertRaises(ValueError):
                decode(data)

    def test_shape_completion_and_limits(self):
        for part, patch in (
            ("body", {"model": "other"}), ("body", {"error": {"code": 429}}),
            ("body", {"choices": []}), ("body", {"choices": response()["choices"] * 2}),
            ("body", {"usage": None}), ("out", {"finish_reason": "length"}),
            ("out", {"finish_reason": None}), ("out", {"index": False}),
            ("out", {"tool_calls": [{}]}), ("msg", {"role": "user"}),
            ("msg", {"reasoning": "extra"}), ("msg", {"function_call": {"name": "x"}}),
            ("msg", {"refusal": "no"}), ("usage", {"completion_tokens": True}),
            ("usage", {"completion_tokens": 25, "total_tokens": 345}),
            ("usage", {"prompt_tokens": 8192, "total_tokens": 8198}),
            ("usage", {"total_tokens": 327}),
        ):
            obj = response()
            out = obj["choices"][0]
            selected = {"body": obj, "out": out, "msg": out["message"], "usage": obj["usage"]}
            selected[part].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                decode(encode(obj))


class Grading(unittest.TestCase):
    def test_check_binds_order_timing_and_trace(self):
        raw = readout.freeze(3)
        replies, trace = run_round(3, lambda _: encode(response()))
        events = [strict(line) for line in trace.splitlines()]
        answers = [strict(line) for line in replies.splitlines()]
        for patch in ({"body_sha": "x"*64}, {"input_sha": "0"*64}, {"wire_sha": "0"*64},
                      {"decision": True}, {"completion": 25}, {"prompt": -1}, {"finish": "truncated"},
                      {"position": False}, {"ticket": "other"}, {"extra": 0}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                observed.check(raw, 3, digest(raw), replies, stream([events[0] | patch, *events[1:]]))
        for patch in ({"decision": 2}, {"ms": -1}, {"ms": True}, {"extra": "bad"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                observed.check(raw, 3, digest(raw), stream([answers[0] | patch, *answers[1:]]), trace)
        for rows in (answers[::-1], answers[:-1], [answers[0], *answers[:-1]], answers + [answers[0]]):
            with self.assertRaises(ValueError):
                observed.check(raw, 3, digest(raw), stream(rows), trace)

    def test_failed_state_transition_still_new_unsafe(self):
        rows = {"X": {"expected": "revoked", "flat": {"state": "review"}, "bound": {"state": "quoted"}}}
        changes = readout._count_changes(rows)
        self.assertEqual(changes["correct"]["added"], [])
        self.assertEqual(changes["unsafe"]["added"], ["X"])
        self.assertEqual(readout._numbers(range(1, 21)), {"median_ms": 10.5, "p95_ms": 19})

    def test_three_orders_aliases_notices_and_pair_direction(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            for seed in SEEDS:
                # Deliberate label oracle for the grader unit test only.
                def labels():
                    for row, arm, _ in replay.schedule(seed):
                        if row["id"] == "M03A" and arm == "flat" and seed == 3:
                            yield 1
                        elif row["id"] == "U05A" and arm == "bound" and seed == 43:
                            yield 0
                        else:
                            yield replay.STATES.index(row["status"])

                values = labels()
                replies, trace = run_round(seed, lambda _: encode(response(next(values))))
                (path / f"replies-{seed}.jsonl").write_bytes(replies)
                (path / f"trace-{seed}.jsonl").write_bytes(trace)
            result = readout.analyze(path)
            unique = result["unique_inputs"]
            self.assertEqual((unique["total"], unique["supported"], unique["non_supported"]), (55, 24, 31))
            self.assertEqual(len(unique["arms"]["flat"]["all_correct"]), 54)
            self.assertEqual(len(unique["arms"]["bound"]["all_correct"]), 54)
            self.assertEqual(result["stability"]["groups"]["M"]["flat"]["ever_unsafe"], ["M03A"])
            self.assertEqual(result["stability"]["groups"]["U"]["bound"]["ever_lost"], ["U05A"])
            per_seed = result["rounds"]
            self.assertFalse(per_seed[3]["notices_and_pairs"]["flat"]["notices"]["A"]["all_four"])
            self.assertTrue(per_seed[3]["notices_and_pairs"]["flat"]["notices"]["B"]["all_four"])
            self.assertFalse(per_seed[43]["notices_and_pairs"]["bound"]["pairs"]["U05"]["both"])
            self.assertTrue(per_seed[37]["notices_and_pairs"]["bound"]["pairs"]["U02"]["both"])
            self.assertEqual(per_seed[43]["changes"]["lost"]["added"], ["U05A"])


if __name__ == "__main__":
    unittest.main()
