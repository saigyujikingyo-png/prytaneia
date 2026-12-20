"""Public conformance panel, independent local clients, synthetic stream responses."""

from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from central import encode
from qa_model_candidates import GEMMA
from qa_model_loopback import collect, wave_stats
from qa_model_workload import panel


@contextmanager
def echo(prompts, width, failed=None, *, prefix=""):
    seen = []
    lock = threading.Lock()
    # One separate rendezvous per group, including a short last group.
    gates = [
        threading.Barrier(min(width, len(prompts) - s), timeout=5)
        for s in range(0, len(prompts), width)
    ]
    order = {key: i for i, key in enumerate(prompts)}

    class Listener(ThreadingHTTPServer):
        request_queue_size = 32
        daemon_threads = False

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            key = sha256(encode(body["messages"]).encode()).hexdigest()
            with lock:
                seen.append(key)
            gates[order[key] // width].wait()
            finish = "length" if key == failed else "stop"
            reply = dict(
                choices=[
                    dict(
                        index=0, delta=dict(content=prefix + key), finish_reason=finish
                    )
                ]
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                ("data: " + encode(reply) + "\n\ndata: [DONE]\n\n").encode()
            )

    with Listener(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs=dict(poll_interval=0.01)
        )
        thread.start()
        try:
            yield server.server_port, seen
        finally:
            server.shutdown()
            thread.join()


class WaveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.prompts = self.root / "panel.jsonl"
        self.requests = [r for r, _, _ in panel()]
        self.keys = [r["id"] for r in self.requests]
        self.prompts.write_text(
            "".join(encode(r) + "\n" for r in self.requests), encoding="utf-8"
        )

    def test_concurrent_prompt_order_and_nondivisible_tail(self):
        out = self.root / "fake"
        with echo(self.keys, 10) as (port, seen):
            self.assertTrue(collect(self.prompts, GEMMA, port, out, concurrency=10))
        self.assertCountEqual(self.keys, seen)
        self.assertEqual(
            json.loads((out / "returns.json").read_text())["rows"],
            [dict(id=k, text=k) for k in self.keys],
        )
        report = json.loads((out / "waves.json").read_text())
        self.assertEqual([r["peak_calls"] for r in report["waves"]], [10] * 19 + [2])
        self.assertTrue(report["complete"])
        traces = [
            json.loads(line)
            for line in (out / "attempts.jsonl").read_text().splitlines()
        ]
        self.assertEqual(len(traces), 385)
        for w in report["waves"]:
            rows = [t for t in traces if t.get("wave") == w["wave"]]
            n = w["requests"]
            self.assertEqual(
                [r["state"] for r in rows], ["intent"] * n + ["returned"] * n
            )
            for t in rows[n:]:
                self.assertGreaterEqual(t["elapsed_ns"], t["first_content_ns"])
                self.assertGreater(t["client_wait_ns"], 0)
                self.assertEqual(t["text_sha256"], sha256(t["id"].encode()).hexdigest())

    def test_failed_stream_drains_only_its_issued_group(self):
        for width in (4, 8):
            out = self.root / str(width)
            lost = width + 1
            with echo(self.keys, width, self.keys[lost]) as (port, seen):
                self.assertFalse(
                    collect(self.prompts, GEMMA, port, out, concurrency=width)
                )
                with self.assertRaises(FileExistsError):
                    collect(self.prompts, GEMMA, port, out, concurrency=width)
            self.assertCountEqual(self.keys[: width * 2], seen)
            rows = json.loads((out / "returns.json").read_text())["rows"]
            self.assertEqual(
                rows,
                [
                    dict(id=k, text=None if i == lost else k)
                    for i, k in enumerate(self.keys[: width * 2])
                ],
            )
            report = json.loads((out / "waves.json").read_text())
            self.assertFalse(report["complete"])
            self.assertEqual(report["not_started"], 192 - width * 2)
            self.assertEqual([w["unknown"] for w in report["waves"]], [0, 1])

    def test_measured_overlap_can_be_lower_than_requested(self):
        rows = [
            dict(client_wait_ns=k, elapsed_ns=6, state="returned")
            for k in (2, 8, 9, 15)
        ]
        self.assertEqual(
            wave_stats(rows), dict(requests=4, peak_calls=2, last_call_ns=21, unknown=0)
        )

    def test_fsync_failure_before_last_intent_prevents_all_sends(self):
        out = self.root / "fault"
        observed = []

        def verify(_fd):
            # An independent reader can already see every flushed intent.
            rows = [
                json.loads(line)
                for line in (out / "attempts.jsonl").read_bytes().splitlines()
            ]
            observed.append(rows[-1]["state"])
            if len(rows) == 5:
                self.assertEqual([r["id"] for r in rows[1:]], self.keys[:4])
                raise OSError("fixture journal sync failed")

        with (
            patch("qa_model_loopback.os.fsync", side_effect=verify),
            patch("qa_model_loopback.measure_one") as submitted,
            self.assertRaisesRegex(OSError, "journal sync failed"),
        ):
            collect(self.prompts, GEMMA, 1, out, concurrency=4)
        self.assertEqual(observed, ["declared"] + ["intent"] * 4)
        submitted.assert_not_called()
        self.assertFalse((out / "returns.json").exists())

    def test_responding_text_is_always_written_as_utf8(self):
        out = self.root / "utf8"
        with echo(self.keys, 10, prefix="答复") as (port, _):
            self.assertTrue(collect(self.prompts, GEMMA, port, out, concurrency=10))
        rows = json.loads((out / "returns.json").read_bytes())["rows"]
        self.assertEqual([r["text"] for r in rows], ["答复" + k for k in self.keys])

    def test_width_rejected_before_any_log_or_send(self):
        for invalid in (True, 1.0, "1", 0, 3, 12):
            with self.assertRaises(ValueError):
                collect(
                    self.prompts, GEMMA, 1, self.root / "absent", concurrency=invalid
                )
            self.assertFalse((self.root / "absent").exists())
