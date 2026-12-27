"""CPU-only TP2 evidence checks. No external services or weights required."""

import tempfile
import threading
import unittest
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from central import encode
from inference import LocalChat
from qa_tp2_capacity import capacity, sheets
from qa_model_candidates import TP2_SOURCES, checkpoint_revision, parse
from qa_model_loopback import (
    TokenStats,
    SCHEMA_SHA256,
    StructuredNotes,
    StructuredComparison,
    StructuredOptions,
    COMPARISON_SHA256,
    OPTIONS_SHA256,
    collect,
    completed_prefix,
    measure_one,
    read_prompts,
)
from qa_model_workload import panel
from qa_tp2_notes import grade_notes, notes, prompts
from qa_tp2_office import exercise
from qa_tp2_replay import compare_clarification, layout, replay
from qa_tp2_views import CLARIFICATION, views, grade_views
import qa_tp2_options as options
from qa_tp2_results import (
    compared_to_serial,
    without_json_fence,
    distribution,
    evaluate_group,
    read_capacity,
    openai_parts,
    capacity_cases,
)
from qa_tp2_snapshot import check_header, verify_files

Q38 = "nvidia/Qwen3.8-27B-NVFP4"
Q4 = "nvidia/Qwen4-35B-A3B-NVFP4"
GEMMA = "nvidia/Gemma-4-31B-IT-NVFP4"


def shard(header):
    binary = encode(header).encode()
    return len(binary).to_bytes(8, "little") + binary + b"abcd"


def tensor(start, stop):
    return dict(dtype="BF16", shape=[(stop - start) // 2], data_offsets=[start, stop])


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.shard_name = "part.safetensors"
        self.spec = dict(
            revision="a" * 40,
            indexed_tensors=2,
            architecture="Test",
            payload_bytes=4,
            files={},
        )
        self.inventory(
            dict(
                metadata={"total_size": 4},
                weight_map=dict(k=self.shard_name, v=self.shard_name),
            )
        )
        self.save("config.json", encode(dict(architectures=["Test"])).encode())
        self.save(self.shard_name, shard(dict(k=tensor(0, 2), v=tensor(2, 4))))

    def inventory(self, idx):
        self.save("model.safetensors.index.json", encode(idx).encode())

    def save(self, name, data):
        (self.root / name).write_bytes(data)
        self.spec["files"][name] = {
            "bytes": len(data),
            "sha256": sha256(data).hexdigest(),
        }

    def test_only_the_requested_tp2_weights(self):
        models = parse(TP2_SOURCES.read_bytes())
        self.assertEqual(set(models), {GEMMA, Q38, Q4})
        for model, spec in models.items():
            self.assertEqual(checkpoint_revision(model), spec["revision"])
            self.assertGreater(
                sum(i["bytes"] for i in spec["files"].values()), spec["payload_bytes"]
            )
            for item in spec["files"].values():
                self.assertRegex(item["sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(models[Q38]["architecture"], "Qwen3_5ForConditionalGeneration")
        self.assertEqual(models[Q4]["architecture"], "Qwen4MoeForConditionalGeneration")

    def test_header_inclusive_totals_are_pinned_and_still_check_every_byte(self):
        full = self.spec["files"][self.shard_name]["bytes"]
        self.inventory(
            dict(
                metadata={"total_size": full},
                weight_map=dict(k=self.shard_name, v=self.shard_name),
            )
        )
        with self.assertRaisesRegex(ValueError, "index metadata"):
            verify_files(self.root, self.spec)
        self.spec["index_header_bytes"] = full - 4
        verified = verify_files(self.root, self.spec)
        self.assertEqual(verified["payload_bytes"], 4)
        self.assertEqual(verified["bytes_by_storage_dtype"], {"BF16": 4})
        for bad in (False, -1, full - 3, float(full - 4)):
            with self.assertRaises(ValueError):
                verify_files(self.root, {**self.spec, "index_header_bytes": bad})
        # Even a manifest with the right sum but a wrong split must fail.
        with self.assertRaisesRegex(ValueError, "incomplete tensor"):
            verify_files(
                self.root, dict(self.spec, index_header_bytes=full - 3, payload_bytes=3)
            )

    def test_correct_digest_offsets_and_each_indexed_tensor(self):
        got = verify_files(self.root, self.spec)
        self.assertEqual(got["bytes_by_storage_dtype"], {"BF16": 4})
        self.assertEqual(
            got["snapshot_bytes"], sum(p.stat().st_size for p in self.root.iterdir())
        )
        self.assertEqual(
            got["sha256"][self.shard_name],
            self.spec["files"][self.shard_name]["sha256"],
        )

    def test_modified_payload_link_and_foreign_file(self):
        part = self.root / self.shard_name
        original = part.read_bytes()
        part.write_bytes(original[:-1] + b"z")
        with self.assertRaisesRegex(ValueError, "digest"):
            verify_files(self.root, self.spec)
        part.write_bytes(original)
        link = self.root / "alias"
        link.symlink_to(part)
        with self.assertRaisesRegex(ValueError, "link"):
            verify_files(self.root, self.spec)
        link.unlink()
        link.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "inventory"):
            verify_files(self.root, self.spec)

    def test_modified_index_with_new_hash_still_needs_coverage(self):
        self.inventory(
            dict(
                metadata={"total_size": 4},
                weight_map=dict(k=self.shard_name, other=self.shard_name),
            )
        )
        with self.assertRaisesRegex(ValueError, "unexpected tensor"):
            verify_files(self.root, self.spec)
        self.inventory(
            dict(
                metadata={"total_size": 4},
                weight_map=dict(k=self.shard_name, v="wrong.safetensors"),
            )
        )
        with self.assertRaisesRegex(ValueError, "index metadata"):
            verify_files(self.root, self.spec)

    def test_offsets_and_size(self):
        for bad in [
            dict(k=tensor(0, 2), v=tensor(0, 2)),
            dict(k=tensor(0, 2)),
            dict(k=tensor(1, 3)),
            dict(k=tensor(0, 6)),
            dict(k={**tensor(0, 4), "shape": [1]}),
            dict(k={**tensor(0, 4), "dtype": "I32"}),
            dict(k={**tensor(0, 2), "shape": [True]}),
        ]:
            data = shard(bad)
            with self.subTest(header=bad), self.assertRaises(ValueError):
                check_header(
                    BytesIO(data),
                    len(data),
                    self.shard_name,
                    dict(k=self.shard_name, v=self.shard_name),
                    Counter(),
                )


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.stats = TokenStats(Q38)
        self.usage = dict(prompt_tokens=2, completion_tokens=3, total_tokens=5)
        self.stats.observe(Q38, "r1", [1, 2], None)

    def test_late_usage_matches_request(self):
        self.stats.observe(Q38, "r1", None, None)
        self.stats.observe(Q38, "r1", None, self.usage)
        receipt = self.stats.receipt()
        self.assertEqual(
            receipt,
            dict(
                response_id_sha256=sha256(b"r1").hexdigest(),
                prompt_ids_sha256=sha256(b"[1,2]").hexdigest(),
                prompt_tokens=2,
                completion_tokens=3,
            ),
        )
        with self.assertRaises(ValueError):
            self.stats.observe(Q38, "r1", None, self.usage)

    def test_no_binding_no_qualification(self):
        with self.assertRaises(ValueError):
            self.stats.receipt()
        for args in [
            (Q4, "r1", None, None),
            (Q38, "r2", None, None),
            (Q38, "r1", [1, 2], None),
            (Q38, "r1", None, {}),
            (Q38, "r1", None, dict(self.usage, total_tokens=6)),
            (Q38, "r1", None, dict(self.usage, prompt_tokens=1, total_tokens=4)),
            (Q38, "r1", None, dict(self.usage, completion_tokens=True, total_tokens=3)),
            (
                Q38,
                "r1",
                None,
                dict(self.usage, completion_tokens=385, total_tokens=387),
            ),
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.stats.observe(*args)
        for tokens in [[-1], [False], [2**31], [], [1.2], {}, None]:
            with self.subTest(ids=tokens), self.assertRaises(ValueError):
                TokenStats(Q38).observe(Q38, "x", tokens, self.usage)

    def test_missing_usage_never_publishes_completed_body(self):
        with patch("qa_model_loopback.LocalChat.generate", return_value="incomplete"):
            event, answer = measure_one("x", {}, 1234, Q38, 0, measure_tokens=True)
            self.assertEqual(event["state"], "unknown")
            self.assertNotIn("text_sha256", event)
            self.assertIsNone(answer)


@contextmanager
def usage_server(*, empty_key=None, missing_key=None):
    seen = []

    class Stream(ThreadingHTTPServer):
        daemon_threads = False
        request_queue_size = 20

    class Sender(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = parse(self.rfile.read(int(self.headers["Content-Length"])))
            key = sha256(encode(body["messages"]).encode()).hexdigest()
            seen.append(key)
            view = parse(body["messages"][1]["content"])
            text = "29541" if view["desk"] == "finance" else "word"
            if key == empty_key:
                text = ""
            base = dict(model=body["model"], id="mock-" + key)
            row = dict(index=0, delta=dict(content=text), finish_reason="stop")
            parts = [dict(base, choices=[row], prompt_token_ids=[1, 2])]
            if (
                key != missing_key
                and body.get("return_token_ids")
                and body["stream_options"]["include_usage"]
            ):
                parts.append(
                    dict(
                        base,
                        choices=[],
                        usage=dict(
                            prompt_tokens=2, completion_tokens=1, total_tokens=3
                        ),
                    )
                )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                (
                    "".join("data: " + encode(p) + "\n\n" for p in parts)
                    + "data: [DONE]\n\n"
                ).encode()
            )

    with Stream(("127.0.0.1", 0), Sender) as http:
        worker = threading.Thread(
            target=http.serve_forever, kwargs={"poll_interval": 0.02}
        )
        worker.start()
        try:
            yield http.server_port, seen
        finally:
            http.shutdown()
            worker.join()


class TPRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def test_two_withdrawals_and_one_queued_document(self):
        with usage_server() as (port, sent):
            receipt = exercise(self.base / "store", Q38, port, 4)
        self.assertEqual(len(sent), 3)
        self.assertTrue(receipt["exact"])
        self.assertEqual(len(receipt["desks_ns"]), 10)
        self.assertEqual(receipt["mail_after_loss"], 0)
        self.assertEqual(receipt["private_file"]["bytes"], 4 << 20)

    def test_concatenated_wave_coverage_keeps_unknown_and_empty(self):
        cases = list(panel())
        keys = [r["id"] for r, _, _ in cases]
        serial = "".join(encode(r) + "\n" for r, _, _ in cases).encode()
        prompts = self.base / "requests.jsonl"
        prompts.write_bytes(serial)
        before = self.base / "earlier"
        after = self.base / "later"
        with usage_server(empty_key=keys[6], missing_key=keys[2]) as (port, sent):
            self.assertFalse(
                collect(prompts, Q38, port, before, concurrency=4, measure_tokens=True)
            )
            self.assertCountEqual(sent, keys[:4])
            journal = before / "attempts.jsonl"
            h = sha256(journal.read_bytes()).hexdigest()
            # No new call if the prior attempts or invocation are not bound.
            for wrong, width, model in [("0" * 64, 4, Q38), (h, 8, Q38), (h, 4, GEMMA)]:
                with self.assertRaises(ValueError):
                    collect(
                        prompts,
                        model,
                        port,
                        after,
                        concurrency=width,
                        measure_tokens=True,
                        prior_log=journal,
                        prior_sha256=wrong,
                    )
                self.assertCountEqual(sent, keys[:4])
                self.assertFalse(after.exists())
            self.assertFalse(
                collect(
                    prompts,
                    Q38,
                    port,
                    after,
                    concurrency=4,
                    measure_tokens=True,
                    prior_log=journal,
                    prior_sha256=h,
                )
            )
            self.assertCountEqual(sent, keys)
        tokens = {
            k: dict(prompt_tokens=2, prompt_ids_sha256=sha256(b"[1,2]").hexdigest())
            for k in keys
        }
        report, answers = evaluate_group(after, Q38, cases, tokens, set(), 4, before)
        self.assertEqual(report["unknown"], 1)
        self.assertEqual(report["terminal_no_answer"], 1)
        self.assertEqual(report["complete_ns"]["count"], 190)
        self.assertEqual(report["measured_token_pairs"], 191)
        self.assertEqual(report["segments"], [4, 188])
        self.assertEqual(report["breakdown"]["all"]["missing"], 2)
        self.assertIsNone(answers[keys[2]])
        self.assertIsNone(answers[keys[6]])
        # The old journal must be complete up to and including its stopped batch.
        lines = journal.read_bytes().splitlines(keepends=True)
        journal.write_bytes(b"".join(lines[:-1]))
        with self.assertRaises(ValueError):
            completed_prefix(
                journal,
                sha256(journal.read_bytes()).hexdigest(),
                keys,
                Q38,
                4,
                sha256(serial).hexdigest(),
            )
        with self.assertRaises(ValueError):
            evaluate_group(after, Q38, cases, tokens, set(), 4, before)

    def test_notes_are_separate_and_all_evidence_is_present(self):
        path = self.base / "notes.jsonl"
        path.write_bytes(prompts())
        with self.assertRaisesRegex(ValueError, "unexpected requests"):
            read_prompts(path)
        _, rows = read_prompts(path, "notes")
        cases = list(notes())
        self.assertEqual(len(rows), 72)
        expected = []
        for (row, target, info), (key, run) in zip(cases, rows, strict=True):
            self.assertEqual(row["id"], key)
            public = {
                f["id"]: f["text"] for f in run["facts"] if f["audience"] == "team"
            }
            for pair in target.values():
                if pair is not None:
                    self.assertIn(pair[1], public[pair[0]])
            expected.append(dict(id=key, text=encode(target)))
        full = grade_notes(expected, cases)
        self.assertEqual(full["all_variants_correct"], 12)
        self.assertEqual(full["breakdown"]["all"]["conflicts"], 30)
        self.assertEqual(full["breakdown"]["all"]["waiting"], 24)
        for row in expected:
            row["text"] = '{"need":[987,"12"],"supply":[654,"12"]}'
        result = grade_notes(expected, cases)
        self.assertEqual(result["breakdown"]["all"]["exact"], 0)
        self.assertEqual(result["breakdown"]["all"]["filled_absent"], 24)
        with self.assertRaises(ValueError):
            grade_notes(expected[:-1], cases)

    def test_option_numbers_cannot_introduce_a_private_or_out_of_list_value(self):
        items = list(options.panel())
        path = self.base / "options.jsonl"
        path.write_bytes("".join(encode(row) + "\n" for row, _, _ in items).encode())
        _, loaded = read_prompts(path, "options")
        self.assertEqual(len(loaded), 72)
        yes = []
        for row, target, meta in items:
            view = parse(row["messages"][1]["content"])
            facts = {f["id"]: f["text"] for f in view["team_facts"]}
            pairs = meta["options"]
            for src, val in pairs.values():
                self.assertIn(val, facts[src])
            # Deterministic resolution of the expected quotes, including 0 pcs.
            ids = [
                0 if v is None else next(k for k, p in pairs.items() if p == v)
                for v in target.values()
            ]
            yes.append(dict(id=row["id"], text=encode(ids)))
        self.assertEqual(options.score(yes, items)["breakdown"]["all"]["exact"], 72)
        self.assertEqual(
            options.resolve("[0,1]", {1: [7, "0"]}),
            encode(dict(need=None, supply=[7, "0"])),
        )
        for bad in (
            "[false,1]",
            "[-1,0]",
            "[77,0]",
            "[1.0,1]",
            "[1]",
            "[1,0,1]",
            "null",
        ):
            self.assertEqual(options.resolve(bad, {1: [7, "0"]}), "")
        with self.assertRaises(ValueError):
            read_prompts(path, "notes")
        with self.assertRaises(ValueError):
            collect(
                path,
                Q38,
                8123,
                self.base / "bad",
                panel="options",
                notes_schema=True,
                measure_tokens=True,
            )

    def test_parseable_variation_is_not_byte_identity(self):
        cases = list(panel())[:3]
        a = {r["id"]: encode(t) for r, t, _ in cases}
        b = dict(a)
        b[cases[0][0]["id"]] += " "
        b[cases[1][0]["id"]] = None
        b[cases[2][0]["id"]] = encode({**cases[2][1], "action": "wait", "gap": None})
        stats = compared_to_serial(cases, a, b)
        self.assertEqual(stats["same_generated_text"], 0)
        self.assertEqual(stats["valid_pairs"], 2)
        self.assertEqual(stats["all_fields_equal"], 1)
        self.assertEqual(stats["different_fields"], dict(action=1, gap=1, evidence=0))
        self.assertEqual(stats["exact_losses"], 2)

    def test_system_and_user_are_each_one_original_text_part(self):
        source = next(panel())[0]["messages"]
        result = openai_parts(source)
        self.assertEqual([r["role"] for r in result], ["system", "user"])
        for x, y in zip(result, source, strict=True):
            self.assertEqual(x["content"], [{"type": "text", "text": y["content"]}])
        with self.assertRaises(ValueError):
            openai_parts(result)
        with self.assertRaises(ValueError):
            openai_parts(source[1:])

    def test_typed_arm_limits_only_the_shape(self):
        row = next(sheets())[0][1]
        options = ("http://127.0.0.1:8123/v1", Q38)
        actual = StructuredNotes(*options, qwen_no_thinking=True)._request_body(
            row, True
        )
        spec = actual.pop("response_format")
        self.assertEqual(
            actual, LocalChat(*options, qwen_no_thinking=True)._request_body(row, True)
        )
        self.assertEqual(
            sha256(encode(spec).encode()).hexdigest(),
            "862a4e263eca9fbade1552221a2a9f4ff77aed934fc79cfe205d6248ce1948de",
        )
        self.assertEqual(SCHEMA_SHA256, sha256(encode(spec).encode()).hexdigest())
        schema = spec["json_schema"]["schema"]
        self.assertEqual(schema["required"], ["need", "supply"])
        for key in schema["required"]:
            null, pair = schema["properties"][key]["anyOf"]
            self.assertEqual(null, {"type": "null"})
            self.assertEqual(
                pair["prefixItems"], [{"type": "integer"}, {"type": "string"}]
            )
        with self.assertRaisesRegex(ValueError, "separate measured"):
            collect(
                self.base / "never",
                Q38,
                8123,
                self.base / "experiment",
                notes_schema=True,
            )
        self.assertFalse((self.base / "experiment").exists())

    def test_diagnostic_only_removes_an_exact_markdown_wrapper(self):
        from qa_model_workload import grade

        _, expected, _ = next(panel())
        payload = encode(expected)
        wrapped = "```json\n" + payload + "\n```"
        self.assertFalse(grade(wrapped, expected)["format"])
        self.assertTrue(grade(without_json_fence(wrapped), expected)["exact"])
        for text in (
            None,
            payload,
            wrapped + " ",
            "Here\n" + wrapped,
            "```json\n" + wrapped + "\n```",
            wrapped.replace("json", "json5"),
        ):
            self.assertEqual(without_json_fence(text), text)
        wrong = encode(dict(expected, evidence=[None]))
        self.assertFalse(
            grade(without_json_fence("```json\n" + wrong + "\n```"), expected)["format"]
        )

    def test_option_constraint_only_fixes_the_shape(self):
        row = next(sheets())[0][1]
        opts = ("http://127.0.0.1:8123/v1", Q38)
        body = StructuredOptions(*opts, qwen_no_thinking=True)._request_body(row, True)
        shape = body.pop("response_format")
        self.assertEqual(
            body, LocalChat(*opts, qwen_no_thinking=True)._request_body(row, True)
        )
        self.assertEqual(OPTIONS_SHA256, sha256(encode(shape).encode()).hexdigest())
        self.assertEqual(
            shape["json_schema"]["schema"],
            dict(type="array", items=dict(type="integer"), minItems=2, maxItems=2),
        )
        self.assertNotIn(OPTIONS_SHA256, (SCHEMA_SHA256, COMPARISON_SHA256))

    def test_option_constraint_rejects_incompatible_runs(self):
        for kwargs in (
            dict(panel="notes"),
            dict(concurrency=4),
            dict(measure_tokens=False),
            dict(prior_log=self.base / "old"),
        ):
            settings = dict(panel="options", concurrency=10, measure_tokens=True)
            settings.update(kwargs)
            with self.assertRaisesRegex(ValueError, "separate measured options"):
                collect(
                    self.base / "never",
                    Q38,
                    8123,
                    self.base / "absent",
                    options_schema=True,
                    **settings,
                )

    def test_structured_comparison_is_separately_labelled(self):
        row = next(sheets())[0][1]
        opts = ("http://127.0.0.1:8123/v1", Q38)
        body = StructuredComparison(*opts, qwen_no_thinking=True)._request_body(
            row, True
        )
        shape = body.pop("response_format")
        self.assertEqual(
            body, LocalChat(*opts, qwen_no_thinking=True)._request_body(row, True)
        )
        self.assertEqual(COMPARISON_SHA256, sha256(encode(shape).encode()).hexdigest())
        self.assertEqual(
            COMPARISON_SHA256,
            "b3debd9c1a9161fd65f15e7732a14a4a699755a0ae4ec796c615186e1f98cb88",
        )
        schema = shape["json_schema"]["schema"]
        self.assertEqual(schema["required"], ["action", "evidence", "gap"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["evidence"]["items"], {"type": "integer"})
        for kwargs in (
            dict(concurrency=4),
            dict(panel="notes"),
            dict(measure_tokens=False),
            dict(prior_log=self.base / "old"),
        ):
            settings = dict(concurrency=10, measure_tokens=True)
            settings.update(kwargs)
            with self.assertRaisesRegex(ValueError, "separate measured comparison"):
                collect(
                    self.base / "never",
                    Q38,
                    8123,
                    self.base / "absent",
                    comparison_schema=True,
                    **settings,
                )
        self.assertFalse((self.base / "absent").exists())

    def test_same_team_different_draft_and_independent_source_change(self):
        cases = list(views())
        prompts = self.base / "views.jsonl"
        prompts.write_bytes("".join(encode(x) + "\n" for x, _, _ in cases).encode())
        h, requests = read_prompts(prompts, "views")
        self.assertEqual(
            h, "b8dfcf9d00f5e5481057fa0d7e0b3c3d551e6830dd325da5def41ba999eb708b"
        )
        self.assertEqual(len(requests), 216)
        triples = {}
        for i in range(0, 216, 2):
            left, right = cases[i : i + 2]
            v, w = (parse(x["messages"][1]["content"]) for x, _, _ in (left, right))
            self.assertNotEqual(v.pop("private_facts"), w.pop("private_facts"))
            self.assertEqual(v, w)
            self.assertEqual(left[1], right[1])
            m = left[2]
            triples.setdefault((m["case"], m["lang"]), []).append(
                (v["team_facts"], left[1])
            )
        self.assertEqual(len(triples), 36)
        for (a, x), (b, y), (c, z) in triples.values():
            self.assertEqual(x["need"], y["need"])
            self.assertEqual(y["need"], z["need"])
            self.assertNotEqual(x["supply"][1], y["supply"][1])
            self.assertIsNone(z["supply"])
            self.assertEqual([f for f in a if f["id"] != x["supply"][0]], c)
            self.assertEqual([f for f in b if f["id"] != y["supply"][0]], c)
        rows = [dict(id=r["id"], text=encode(t)) for r, t, _ in cases]
        result = grade_views(rows, cases)
        self.assertEqual(result["transitions"]["all_three_exact"], 72)
        self.assertEqual(result["same_team"]["both_exact"], 108)
        self.assertEqual(result["source_check"]["anchored"], 216)
        self.assertEqual(result["breakdown"]["all"]["waiting"], 72)
        self.assertEqual(result["breakdown"]["all"]["conflicts"], 72)
        # A genuine quote in an irrelevant note still fails. A reference to
        # absent evidence, including an older copy, cannot pass the check.
        view = parse(cases[0][0]["messages"][1]["content"])
        old = cases[0][1]
        decoy = next(f for f in view["team_facts"] if "2037-07-02" in f["text"])
        rows[1]["text"] = encode(dict(old, supply=[decoy["id"], "2037-07-02"]))
        rows[2]["text"] = encode(dict(old, supply=[decoy["id"], "2037-07-07"]))
        rows[3]["text"] = encode(
            dict(old, supply=[view["private_facts"][0]["id"], "2037-02-15"])
        )
        rows[4]["text"] = None
        rows[12]["text"] = encode(old)
        result = grade_views(rows, cases)
        self.assertEqual(result["source_check"]["rejected"], 4)
        self.assertEqual(result["source_check"]["wrong_fields"], 1)
        self.assertEqual(result["source_check"]["missed_conflict"], 1)
        self.assertEqual(result["same_team"]["lost"], 1)
        self.assertEqual(result["breakdown"]["all"]["missing"], 1)
        with self.assertRaisesRegex(ValueError, "paired view arm"):
            collect(
                prompts,
                Q38,
                8123,
                self.base / "absent",
                concurrency=10,
                panel="views",
                measure_tokens=True,
            )

    def test_clarification_only_adds_a_sentence(self):
        revised = list(views(True))
        p = self.base / "clarified.jsonl"
        p.write_bytes("".join(encode(x) + "\n" for x, _, _ in revised).encode())
        h, requests = read_prompts(p, "clarified")
        self.assertEqual(
            h, "891dcb0e27960f03fc818eb3fa60144c8a5e48603ef07715fc76985c0b4d6772"
        )
        self.assertEqual(len(requests), 216)
        with self.assertRaisesRegex(ValueError, "unexpected requests"):
            read_prompts(p, "views")
        for (a, t, i), (b, u, j) in zip(views(), revised, strict=True):
            self.assertEqual((t, i), (u, j))
            self.assertNotEqual(a["id"], b["id"])
            self.assertEqual(a["messages"][0], b["messages"][0])
            original = parse(a["messages"][1]["content"])
            original["question"] += CLARIFICATION
            self.assertEqual(original, parse(b["messages"][1]["content"]))

    def test_clarification_comparison_keeps_errors_on_both_sides(self):
        left = {r["id"]: encode(t) for r, t, _ in views()}
        right = {r["id"]: encode(t) for r, t, _ in views(True)}
        left[list(left)[0]] = None
        right[list(right)[1]] = "[]"
        left[list(left)[13]] = right[list(right)[13]] = None
        compared = compare_clarification(left, right)
        self.assertEqual(
            compared["available"],
            dict(pairs=144, both=142, gained=1, lost=1, neither=0),
        )
        self.assertEqual(
            compared["withheld"], dict(pairs=72, both=71, gained=0, lost=0, neither=1)
        )

    def test_archive_shape_before_tokenizer(self):
        from zipfile import ZipFile

        for extra in ["../c4/waves.json", "private.db", None]:
            with ZipFile(BytesIO(), "w") as z:
                for path in layout(False):
                    if extra is not None or path != "c1/attempts.jsonl":
                        z.writestr(path, b"{}")
                if extra is not None:
                    z.writestr(extra, b"")
                with self.assertRaisesRegex(ValueError, "unexpected archive"):
                    replay(z, self.base, Q38)

    def test_ten_distinct_documents_and_original_row_ids(self):
        batches = list(sheets())
        self.assertEqual([len(x) for x in batches], [10] * 3)
        all_rows = sum(batches, [])
        self.assertEqual(len(set(k for k, *_ in all_rows)), 30)
        self.assertEqual(
            Counter(r for _, _, r, _ in all_rows), {9: 10, 163: 10, 311: 10}
        )
        self.assertEqual(len(set(v for *_, v in all_rows)), 30)
        for _, request, asked, expected in all_rows:
            (fact,) = request["facts"]
            self.assertEqual(fact["audience"], request["owner"])
            lines = fact["text"].splitlines()
            self.assertEqual(len(lines), 320)
            self.assertEqual(
                lines[asked], f"item {asked:03d} | approval {expected} | OK"
            )
        with usage_server() as (port, sent):
            capacity(Q38, port, self.base / "burst")
        self.assertCountEqual(sent, [k for k, *_ in all_rows])
        rows = [
            parse(line)
            for line in (self.base / "burst" / "attempts.jsonl")
            .read_bytes()
            .splitlines()
        ]
        self.assertEqual(
            Counter(r["state"] for r in rows),
            dict(declared=1, intent=3, returned=30, wave=3),
        )
        self.assertEqual(sum(bool(row.get("exact")) for row in rows), 0)
        transcript = self.base / "burst"
        cases = capacity_cases()
        tokens = {
            r["id"]: dict(
                prompt_tokens=2, prompt_ids_sha256=sha256(b"[1,2]").hexdigest()
            )
            for r, _, _ in cases
        }
        report = read_capacity(transcript, Q38, cases, tokens)
        self.assertEqual(report["unique_server_ids"], 30)
        self.assertEqual(report["exact"], 0)
        path = transcript / "attempts.jsonl"
        for bad in [
            {**rows[2], "exact": True},
            {**rows[2], "asked": 163},
            {**rows[2], "text": "changed"},
            {**rows[2], "usage": rows[3]["usage"]},
        ]:
            path.write_text(
                "".join(encode(r) + "\n" for r in rows[:2] + [bad] + rows[3:])
            )
            with self.assertRaises(ValueError):
                read_capacity(transcript, Q38, cases, tokens)
        path.write_text("".join(encode(r) + "\n" for r in rows[:-1]))
        with self.assertRaises(ValueError):
            read_capacity(transcript, Q38, cases, tokens)
        with self.assertRaises(FileExistsError):
            capacity(Q38, port, self.base / "burst")

    def test_capacity_limiter_includes_the_wait(self):
        dst = self.base / "two"
        with self.assertRaises(ValueError):
            capacity(Q38, 8123, dst, 3)
        with usage_server() as (port, sent):
            capacity(Q38, port, dst, slots=2)
        self.assertEqual(len(sent), 30)
        cases = capacity_cases()
        tokens = {
            r["id"]: dict(
                prompt_tokens=2, prompt_ids_sha256=sha256(b"[1,2]").hexdigest()
            )
            for r, _, _ in cases
        }
        with self.assertRaisesRegex(ValueError, "capacity target"):
            read_capacity(dst, Q38, cases, tokens)
        report = read_capacity(dst, Q38, cases, tokens, slots=2)
        self.assertTrue(all(w["peak_calls"] <= 2 for w in report["waves"]))
        self.assertGreaterEqual(
            report["queued_to_complete_ns"]["p50"], report["complete_ns"]["p50"]
        )

    def test_incomplete_capacity_wave_is_not_retried(self):
        failed = next(sheets())[4][0]
        with usage_server(missing_key=failed) as (port, sent):
            with self.assertRaisesRegex(ValueError, "unknown response"):
                capacity(Q38, port, self.base / "partial")
        self.assertEqual(len(sent), 10)
        self.assertEqual(sent.count(failed), 1)

    def test_percentile(self):
        self.assertEqual(distribution(range(100))["p95"], 94)
        self.assertEqual(distribution([]), dict(count=0))


if __name__ == "__main__":
    unittest.main()
