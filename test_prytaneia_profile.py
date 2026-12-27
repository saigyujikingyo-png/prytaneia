"""The selected model is an explicit synthetic profile, not the default transport."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from central import encode
from inference import LocalChat
import office_models as models
from office_models import GLIMMER
import office_web
from qa_profile import exercise
from qa_model_candidates import TP2_SOURCES
from test_alpha_files import Fixture


@contextmanager
def provider(mode, *, served=GLIMMER.served):
    seen = []
    arrived = threading.Event()
    closed = threading.Event()
    both = threading.Barrier(2, timeout=5)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            seen.append((self.path, self.client_address))
            if mode == "stall":
                arrived.set()
                self.connection.settimeout(4)
                if not self.connection.recv(1):
                    closed.set()
                self.close_connection = True
                return
            model = GLIMMER.repository if mode == "old" else served
            data = [dict(id=model)] * (2 if mode == "extra" else 1)
            body = encode(dict(data=data)).encode()
            if mode == "oversize":
                body += b" " * 65536
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            if mode == "close":
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.client_address, request))
            who = json.loads(request["messages"][1]["content"])["desk"]
            number = "23967" if who == "finance" else "81452"
            first = dict(
                model=served,
                id=who,
                choices=[dict(index=0, delta=dict(content=number))],
            )
            last = dict(
                model=served,
                id=who,
                choices=[dict(index=0, delta={}, finish_reason="stop")],
            )
            if mode == "ambiguous":
                first["choices"].append(dict(index=0, delta=dict(content="87")))
            if mode == "boolean":
                first["choices"][0]["index"] = False
            if mode == "blank":
                first["choices"][0]["delta"]["content"] = "   "
            if mode == "nul":
                first["choices"][0]["delta"]["content"] = "A\0B"
            if mode == "swap":
                last["id"] = "unrelated"
            if mode == "revision":
                last["model"] = GLIMMER.repository
            start = ("data: " + encode(first) + "\n\n").encode()
            end = ("data: " + encode(last) + "\n\ndata: [DONE]\n\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(start) + len(end)))
            self.end_headers()
            self.wfile.write(start)
            if mode == "overlap":
                both.wait()
            self.wfile.write(end)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as service:
        thread = threading.Thread(target=service.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield service.server_port, seen, arrived, closed
        finally:
            service.shutdown()
            thread.join(2)


def chat(port):
    return models.ProfileChat(f"http://127.0.0.1:{port}/v1", GLIMMER.key)


class Selection(unittest.TestCase):
    def test_snapshot_and_only_the_selected_launch_arguments(self):
        self.assertEqual(models.DEFAULT_PROFILE, GLIMMER)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("qa_tp2_snapshot.verify_files") as verify,
        ):
            data = Path(tmp)
            _, argv = models.prepare(data, 17770, GLIMMER.key)
            verify.assert_called_once_with(
                data,
                json.loads(TP2_SOURCES.with_name(GLIMMER.manifest).read_bytes())[
                    GLIMMER.repository
                ],
            )
        for option, value in {
            "--served-model-name": GLIMMER.served,
            "--host": "127.0.0.1",
            "--tensor-parallel-size": "2",
            "--max-model-len": "8192",
            "--gpu-memory-utilization": "0.88",
            "--kv-cache-dtype": "bfloat16",
            "--max-num-seqs": "10",
            "--port": "17770",
        }.items():
            self.assertEqual(argv.count(option), 1)
            self.assertEqual(argv[argv.index(option) + 1], value)
        self.assertIn("--disable-prefix-caching", argv)
        self.assertNotIn("--trust-remote-code", argv)

    def test_changed_manifest_or_incomplete_snapshot_cannot_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "inventory"):
                models.prepare(Path(tmp), 8000, GLIMMER.key)
            spec = json.loads(TP2_SOURCES.with_name(GLIMMER.manifest).read_bytes())
            spec[GLIMMER.repository]["files"]["config.json"]["sha256"] = "0" * 64
            metadata = Path(tmp) / GLIMMER.manifest
            metadata.write_text(encode(spec))
            with patch("qa_model_candidates.TP2_SOURCES", metadata):
                with self.assertRaisesRegex(ValueError, "manifest"):
                    models.prepare(Path(tmp), 8000, GLIMMER.key)

    def test_no_implicit_gpu_start(self):
        with (
            patch.object(sys, "argv", ["office_models.py", "--weights", "unused"]),
            patch.object(models, "prepare", return_value=({}, ["dummy"])),
            patch.object(os, "execve") as launch,
            redirect_stdout(StringIO()),
        ):
            models.main()
            launch.assert_not_called()
            with (
                patch.dict(os.environ, CUDA_VISIBLE_DEVICES="0"),
                redirect_stderr(StringIO()),
            ):
                sys.argv.append("--serve-synthetic")
                with self.assertRaises(SystemExit):
                    models.main()
            launch.assert_not_called()

    def test_ambiguous_or_unacknowledged_profiles_rejected_before_open(self):
        base = ["office_web.py", "serve", "--data", "unused", "--model", "glimmer"]
        flag = "--http-synthetic-only"
        for extra in (
            [],
            [flag, "--weights", "somewhere"],
            [flag, "--served-model", "other"],
            [flag, "--context", "2048"],
            [flag, "--output-budget", "256"],
            [flag, "--base-url", "http://192.0.2.1:8000/v1"],
        ):
            with (
                self.subTest(extra=extra),
                patch.object(sys, "argv", base + extra),
                patch.object(office_web, "Office") as store,
                redirect_stderr(StringIO()),
            ):
                with self.assertRaises(SystemExit) as err:
                    office_web.main()
                self.assertEqual(err.exception.code, 2)
                store.assert_not_called()

    def test_unusable_stream_ids_and_ambiguous_fields_are_rejected(self):
        model = chat(8088)
        self.assertNotEqual(
            model.name, LocalChat("http://127.0.0.1:8088/v1", GLIMMER.served).name
        )
        for value in [None, [], 1, "", " ", "\x00", "a" * 257]:
            with self.assertRaises(ValueError):
                model._decode_event(encode(dict(id=value, model=GLIMMER.served)), None)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            model._decode_event(
                '{"id":"a","id":"b","model":"' + GLIMMER.served + '"}', None
            )

    def test_mismatched_or_closed_connection_gets_no_prompt(self):
        run = dict(owner="p0", subject="test", topics=[], question="local", facts=[])
        for mode in ("old", "extra", "oversize", "close"):
            with self.subTest(mode=mode), provider(mode) as (port, seen, _, _):
                with self.assertRaises(ValueError):
                    chat(port).generate(run, lambda: True)
                self.assertEqual([row[0] for row in seen], ["/v1/models"])

    def test_real_cli_two_overlapping_streams_then_revoke_one(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            provider("overlap") as (port, seen, _, _),
        ):
            result = exercise(Path(tmp) / "office", port)
            self.assertEqual(result["api_exit"], [0])
            self.assertTrue(all(r["exact"] for r in result["answers"].values()))
            self.assertEqual(len(seen), 4)
            before = [addr for name, addr, *_ in seen if name == "/v1/models"]
            posts = [
                (row[1], row[2]) for row in seen if row[0] == "/v1/chat/completions"
            ]
            self.assertEqual(len(posts), 2)
            self.assertCountEqual(before, [addr for addr, _ in posts])
            for _, body in posts:
                self.assertEqual(body["model"], GLIMMER.served)
                self.assertEqual(
                    body["chat_template_kwargs"],
                    {"reasoning_effort": "low", "current_date": ""},
                )
                self.assertNotIn("return_token_ids", body)


class Dispatch(Fixture):
    def test_existing_generic_task_cannot_move_to_selected_model(self):
        self.publish()
        with provider("normal") as (port, seen, _, _):
            with self.app.cv:
                self.app.engine = LocalChat(
                    f"http://127.0.0.1:{port}/v1", GLIMMER.served
                )
                task = self.app.watch(
                    "p0", self.d, "old", "latest", None, [], 60, 1, self.nonce()
                )["task"]
                self.app.engine = chat(port)
            self.wait(task, "blocked")
            self.assertEqual(self.app.report("p0", task)["reason"], "adapter changed")
            self.assertEqual(seen, [])

    def test_withdrawal_during_model_listing_prevents_any_prompt(self):
        self.publish()
        self.right("p:p1", "read")
        with provider("stall") as (port, seen, arrived, closed):
            self.app.engine = chat(port)
            task = self.app.watch(
                "p1", self.d, "note", "latest", None, [], 60, 1, self.nonce()
            )["task"]
            self.assertTrue(arrived.wait(2))
            self.right("p:p1", "read", active=False)
            self.assertTrue(closed.wait(2))
            self.wait(task, "blocked", "p1")
            self.assertEqual([row[0] for row in seen], ["/v1/models"])
            self.assertEqual(self.app.messages("p1"), [])

    def test_changed_identity_or_invalid_draft_is_review_without_mail_or_retry(self):
        self.publish()
        for mode in ("swap", "revision", "ambiguous", "boolean", "blank", "nul"):
            with self.subTest(mode=mode), provider(mode) as (port, seen, _, _):
                self.app.engine = chat(port)
                task = self.app.watch(
                    "p0", self.d, mode, "latest", None, [], 60, 1, self.nonce()
                )["task"]
                self.wait(task, "review")
                self.assertEqual(
                    [row[0] for row in seen], ["/v1/models", "/v1/chat/completions"]
                )
                self.assertEqual(self.app.messages("p0"), [])
