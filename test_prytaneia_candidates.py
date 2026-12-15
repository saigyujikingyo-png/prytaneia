"""Synthetic checks only. No server, checkpoint or GPU is required."""

from copy import deepcopy
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from unittest import TestCase

from central import encode
from office_comparisons import compare, TOPICS
import qa_model_candidates as m
from qa_model_loopback import collect, read_prompts, SAMPLE
from qa_model_tokens import checked, prefix
from qa_model_workload import CASES, grade, panel, score


class Inventory(TestCase):
    def setUp(self):
        self.sources = m.parse(m.SOURCES.read_bytes())

    def test_five_payloads_keep_unmeasured_status(self):
        rows = m.report(self.sources)
        self.assertEqual(len(rows["checkpoints"]), 5)
        self.assertIsNone(rows["selected"])
        for repo, profile in rows["checkpoints"].items():
            self.assertEqual(profile["inference"], "NOT_RUN")
            self.assertFalse(profile["weights_verified"])
            self.assertEqual(
                profile["exceeds_aggregate_48_gib"], repo not in m.BASE_CHECKPOINT
            )
            self.assertEqual(profile["exceeds_single_24_gib"], repo != m.QWEN36_NVFP4)
            self.assertGreater(
                self.sources[repo]["listed_bytes"], self.sources[repo]["payload_bytes"]
            )
        self.assertEqual(self.sources[m.GEMMA_NVFP4]["payload_bytes"], 32633255032)
        self.assertEqual(
            self.sources[m.QWEN36_NVFP4]["precision"]["layer_entries"],
            {"FP8": 208, "W4A16_NVFP4": 193},
        )

    def test_text_layout_separates_linear_sliding_and_full(self):
        g = self.sources[m.GEMMA]["geometry"]
        q = self.sources[m.QWEN36]["geometry"]
        self.assertEqual(
            m.attention_bytes(g, 1024), m.attention_bytes(g, 1024, evict=False)
        )
        self.assertEqual(m.attention_bytes(g, 1025) - m.attention_bytes(g, 1024), 81920)
        self.assertEqual(m.attention_bytes(g, 8192), 1440 << 20)
        self.assertEqual(m.attention_bytes(g, 8192, evict=False), 7040 << 20)
        self.assertEqual(m.attention_bytes(q, 8192), 512 << 20)
        self.assertEqual(m.attention_bytes(q, 8192, element_bytes=1), 256 << 20)
        self.assertEqual(
            m.report(self.sources)["logical_kv_only"][m.QWEN36][
                "omitted_linear_layers"
            ],
            48,
        )
        for bad in [True, 0, 1.25, 262145]:
            with self.assertRaises(ValueError):
                m.attention_bytes(q, bad)

    def test_linear_history_is_a_separate_snapshot_not_per_token(self):
        linear = m.report(self.sources)["separate_linear_state_per_snapshot"]
        self.assertIsNone(linear[m.GEMMA])
        self.assertEqual(linear[m.QWEN35], linear[m.QWEN36])
        state = linear[m.QWEN36]
        self.assertEqual(state["conv_bf16_bytes"], 2_949_120)
        self.assertEqual(state["matrix_bf16_bytes"], 72 << 20)
        self.assertEqual(state["matrix_fp32_bytes"], 144 << 20)
        self.assertIsNone(state["snapshots_retained_by_runtime"])

    def test_wrong_geometry_rejected_and_ambiguous_metadata_refused(self):
        bad = deepcopy(self.sources)
        bad[m.GEMMA_NVFP4]["geometry"]["global_head_dim"] = 256
        with self.assertRaises(ValueError):
            m.report(bad)
        with self.assertRaises(ValueError):
            m.geometry({"num_hidden_layers": 2, "layer_types": ["full_attention"]})
        with self.assertRaises(ValueError):
            m.parse('{"id":2,"id":3}')

    def test_tokenizer_pins_match_before_loading(self):
        self.assertEqual(prefix([1, 2, 3], [1, 2, 4]), 2)
        self.assertEqual(prefix([1, 2], [1, 2, 3]), 2)
        with TemporaryDirectory() as td:
            root = Path(td)
            (root / m.GEMMA).mkdir(parents=True)
            (root / m.GEMMA / "tokenizer.json").write_bytes(b"tamper")
            with self.assertRaises(ValueError):
                checked(root, m.GEMMA, self.sources[m.GEMMA], "tokenizer.json")


class Workload(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.prompts = self.root / "panel.jsonl"
        self.records = list(panel())
        self.prompts.write_text("".join(encode(r) + "\n" for r, _, _ in self.records))

    def test_answer_key_checks_against_office_rules(self):
        actions = dict(
            waiting="wait",
            conflict="coordinate",
            aligned="none",
            unverified="check_inputs",
        )
        for kind, x, y, action, gap in CASES:
            spec = dict(
                id="test", kind=kind, need="left", supply="right", sku="M7", unit="pcs"
            )
            (got,) = compare([spec], dict(left=x, right=y))
            self.assertEqual(actions[got["state"]], action)
            self.assertEqual(
                str(got["days_late"]) if "days_late" in got else got.get("shortfall"),
                gap,
            )

    def test_panel_hash_and_two_distinct_desks(self):
        pin, runs = read_prompts(self.prompts)
        self.assertEqual(len(runs), 192)
        self.assertEqual(pin, m.parse(SAMPLE.read_bytes())["request_sha256"])
        for rec, key, info in self.records:
            self.assertEqual(set(rec), {"id", "messages"})
            body = m.parse(rec["messages"][1]["content"])
            self.assertEqual(set(body["requested_topics"]), set(TOPICS[info["kind"]]))
            self.assertTrue(
                all(v["audience"] == body["desk"] for v in body["private_facts"])
            )
            self.assertNotIn("<", rec["messages"][1]["content"])
            self.assertNotIn(">", rec["messages"][1]["content"])
            self.assertEqual(
                key["evidence"],
                [
                    f["id"]
                    for t in body["requested_topics"]
                    for f in body["team_facts"]
                    if t == f["topic"]
                ],
            )
        self.prompts.write_bytes(self.prompts.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            collect(self.prompts, m.GEMMA, 1, self.root / "tamper")
        self.assertFalse((self.root / "tamper").exists())

    def test_exact_partial_and_invalid_answers_have_distinct_denominators(self):
        rows = [dict(id=r["id"], text=encode(answer)) for r, answer, _ in self.records]
        full = score(rows)
        self.assertEqual(full["all_variants_correct"], 16)
        self.assertEqual(full["breakdown"]["all"]["exact"], 192)
        self.assertEqual(full["breakdown"]["zh"]["exact"], 64)
        rows[0]["text"] = None
        rows[1]["text"] = "I'll send this now"
        rows[2]["text"] = encode(dict(action="none", gap=None, evidence=[10, 11]))
        result = score(rows[:-1])
        self.assertEqual(result["coverage"], "incomplete")
        self.assertEqual(result["all_variants_correct"], 14)
        row = result["breakdown"]["all"]
        self.assertEqual(
            (
                row["requests"],
                row["exact"],
                row["missing"],
                row["unparseable"],
                row["missed_conflict"],
            ),
            (192, 188, 2, 1, 1),
        )
        for extra in (rows[0], dict(id="?", text="ok"), dict(**rows[3], metadata=1)):
            with self.assertRaises(ValueError):
                score(rows + [extra])

    def test_closed_schema_and_evidence_order(self):
        correct = self.records[0][1]
        for bad in (
            dict(correct, evidence=[True, 2]),
            dict(correct, evidence=[1, 1]),
            dict(correct, gap=2),
            dict(correct, gap="02"),
            dict(correct, extra="send"),
            dict(correct, action="send"),
            dict(correct, gap="2.000"),
        ):
            self.assertFalse(grade(encode(bad), correct)["format"])
        self.assertFalse(
            grade(
                '{"action":"send","action":"none","evidence":[],"gap":null}', correct
            )["format"]
        )
        outcome = grade(
            encode(dict(correct, evidence=correct["evidence"][::-1])), correct
        )
        self.assertTrue(outcome["action"])
        self.assertFalse(outcome["exact"])
        self.assertTrue(
            grade(encode(correct), dict(action="none", evidence=[], gap=None))[
                "false_conflict"
            ]
        )

    def test_fixture_loopback_terminates_on_missing_finish_and_has_no_retry(self):
        calls = []

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append(obj)
                stop = "stop" if len(calls) == 1 else "length"
                answer = dict(
                    choices=[
                        dict(
                            index=0, delta=dict(content="synthetic"), finish_reason=stop
                        )
                    ]
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    ("data: " + encode(answer) + "\n\ndata: [DONE]\n\n").encode()
                )

        run = self.root / "fake"
        with HTTPServer(("127.0.0.1", 0), Fixture) as server:
            thread = threading.Thread(
                target=server.serve_forever,
                kwargs=dict(poll_interval=0.01),
                daemon=True,
            )
            thread.start()
            try:
                self.assertFalse(
                    collect(self.prompts, m.GEMMA, server.server_port, run)
                )
                with self.assertRaises(FileExistsError):
                    collect(self.prompts, m.GEMMA, server.server_port, run)
            finally:
                server.shutdown()
                thread.join(3)
        self.assertEqual(len(calls), 2)
        for i, request in enumerate(calls):
            self.assertEqual(request["messages"], self.records[i][0]["messages"])
            self.assertEqual(request["model"], m.GEMMA)
            self.assertEqual(
                request["chat_template_kwargs"], {"enable_thinking": False}
            )
        traces = list(
            map(json.loads, (run / "attempts.jsonl").read_text().splitlines())
        )
        self.assertEqual(
            [t["state"] for t in traces],
            ["declared", "intent", "returned", "intent", "unknown"],
        )
        self.assertGreaterEqual(traces[2]["elapsed_ns"], traces[2]["first_content_ns"])
        body = json.loads((run / "returns.json").read_text())
        self.assertEqual([r["text"] for r in body["rows"]], ["synthetic", None])
        self.assertEqual(traces[2]["text_sha256"], sha256(b"synthetic").hexdigest())
        summary = run / "graded.json"
        cmd = [
            sys.executable,
            "-SB",
            str(m.ROOT / "qa_model_workload.py"),
            "score",
            "--returns",
            str(run / "returns.json"),
            "--out",
            str(summary),
        ]
        subprocess.run(cmd, check=True, timeout=10, capture_output=True)
        result = json.loads(summary.read_text())
        self.assertEqual(result["breakdown"]["all"]["missing"], 191)
        self.assertEqual(result["provenance"], "caller_declared_only")
        for key in ("checkpoint", "requests_sha256", "revision"):
            (run / "returns.json").write_text(encode(dict(body, **{key: "other"})))
            rejected = subprocess.run(
                cmd[:-1] + [str(run / key)], capture_output=True, timeout=10
            )
            self.assertNotEqual(rejected.returncode, 0)
            self.assertFalse((run / key).exists())
