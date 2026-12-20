"""Blocked streams must not monopolize office workers after loss of authority."""

from concurrent.futures import ThreadPoolExecutor
import errno
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import socket
import time
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from central import Obsolete, RevisionSignal
from inference import LocalChat, _LoopbackConnection
from qa_host_load import exercise, synthetic_chat
from test_alpha_files import Fixture


class StreamTests(Fixture):
    def prepare(self, port):
        self.publish(b"synthetic notes")
        self.app.engine = LocalChat(f"http://127.0.0.1:{port}/v1", "fixture", timeout=5)

    def follow(self, kind, actor="p0"):
        return self.app.watch(
            actor, self.d, kind, "latest", None, [], 60, 1, self.nonce()
        )["task"]

    def test_both_workers_busy_cancel_only_one_accept_third(self):
        with synthetic_chat() as (port, arrived, closed, seen, times):
            self.prepare(port)
            first = self.follow("headers")
            second = self.follow("partial")
            self.assertTrue(arrived["headers"].wait(2))
            self.assertTrue(arrived["partial"].wait(2))
            third = self.follow("normal")
            self.assertEqual(self.app.report("p0", third)["state"], "queued")
            self.app.cancel("p0", first, self.nonce())
            self.assertTrue(
                closed["headers"].wait(1.5), "cancel did not interrupt header wait"
            )
            self.assertTrue(arrived["normal"].wait(2))
            self.wait(third)
            self.assertFalse(closed["partial"].is_set())
            self.app.cancel("p0", second, self.nonce())
            self.assertTrue(
                closed["partial"].wait(1.5), "cancel did not interrupt partial stream"
            )
            self.assertEqual([m["task"] for m in self.app.messages("p0")], [third])
            self.assertEqual(seen, {"headers": 1, "partial": 1, "normal": 1})
            self.assertLess(times["normal"], times["partial_eof"])

    def test_lost_access_before_model_returns_publishes_nothing(self):
        with synthetic_chat() as (port, arrived, closed, seen, _):
            self.prepare(port)
            self.right("p:p1", "read")
            t = self.follow("partial", "p1")
            self.assertTrue(arrived["partial"].wait(2))
            self.right("p:p1", "read", active=False)
            self.assertTrue(closed["partial"].wait(1.5))
            with self.app.cv:
                self.assertTrue(
                    self.app.cv.wait_for(lambda: not self.app.native_claims, 2)
                )
            self.assertEqual(self.app.report("p1", t)["state"], "blocked")
            self.assertEqual(self.app.messages("p1"), [])
            self.assertEqual(seen, {"partial": 1})

    def test_both_expire_without_external_write(self):
        with synthetic_chat() as (port, arrived, closed, _, _):
            self.prepare(port)
            tasks = [self.follow(k) for k in ("partial", "headers")]
            for event in (arrived["partial"], arrived["headers"]):
                self.assertTrue(event.wait(2))
            self.now[0] += 61
            self.assertTrue(closed["partial"].wait(1.5))
            self.assertTrue(closed["headers"].wait(1.5))
            for task in tasks:
                self.wait(task, "expired")
            self.assertEqual(self.app.messages("p0"), [])

    def test_stop_drains_service_without_releasing_stream_fixture(self):
        with synthetic_chat() as (port, arrived, closed, _, _):
            self.prepare(port)
            self.follow("headers")
            self.assertTrue(arrived["headers"].wait(2))
            app, self.app = self.app, None
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(app.stop)
                self.assertTrue(closed["headers"].wait(1.5))
                future.result(timeout=2)

    def test_sink_sees_no_payload_when_claim_already_lost(self):
        with synthetic_chat() as (port, _, _, seen, _):
            self.prepare(port)
            lost = RevisionSignal()
            lost.revoke("cancel")
            run = dict(
                subject="doc",
                owner="p0",
                topics=[],
                facts=[],
                question="headers",
                _revoked=lost,
            )
            with self.assertRaises(Obsolete):
                self.app.engine.generate(run, lambda: False)
            self.assertEqual(seen, {})

    def test_loss_during_connection_establishment_sends_no_body(self):
        with synthetic_chat() as (port, _, _, seen, _):
            self.prepare(port)
            signal = RevisionSignal()
            run = dict(
                subject="doc",
                owner="p0",
                topics=[],
                facts=[],
                question="headers",
                _revoked=signal,
            )
            connect = _LoopbackConnection.connect

            def revoke_after_connect(connection):
                connect(connection)
                signal.revoke("close")

            with patch.object(_LoopbackConnection, "connect", revoke_after_connect):
                with self.assertRaises(Obsolete):
                    self.app.engine.generate(run, lambda: True)
            self.assertEqual(seen, {})

    def test_committed_revocation_before_request_reaches_no_provider(self):
        dispatch, proceed = threading.Event(), threading.Event()
        send = HTTPConnection.request

        def cut(conn, *args, **kwargs):
            dispatch.set()
            if not proceed.wait(3):
                raise TimeoutError("missing test release")
            return send(conn, *args, **kwargs)

        with synthetic_chat() as (port, _, _, seen, _):
            self.prepare(port)
            self.right("p:p1", "read")
            with patch.object(HTTPConnection, "request", cut):
                task = self.follow("headers", "p1")
                try:
                    self.assertTrue(dispatch.wait(2))
                    self.right("p:p1", "read", active=False)
                    self.assertEqual(self.app.report("p1", task)["state"], "blocked")
                finally:
                    proceed.set()
                with self.app.cv:
                    self.assertTrue(
                        self.app.cv.wait_for(
                            lambda: task not in self.app.native_claims, 2
                        )
                    )
        self.assertEqual(seen, {})
        self.assertEqual(self.app.messages("p1"), [])

    def test_short_write_holds_commit_order_while_backpressure_does_not(self):
        # A real TCP receiver records the prefix that was already handed to
        # the OS. Force a short write and a full buffer on the next iteration.
        sending, released = threading.Event(), threading.Event()
        waiting, resume = threading.Event(), threading.Event()
        prefix = []
        original_send = socket.socket.send
        writable = _LoopbackConnection._writable

        def send(sock, payload):
            if prefix:
                raise BlockingIOError
            if not bytes(payload).startswith(b'{"model"'):
                return original_send(sock, payload)
            sending.set()
            if not released.wait(3):
                raise TimeoutError("write test did not release")
            size = original_send(sock, payload[:17])
            prefix.append(bytes(payload[:size]))
            return size

        def wait(conn, sock, until):
            if prefix:
                waiting.set()
                if not resume.wait(3):
                    raise TimeoutError("backpressure test did not release")
            return writable(conn, sock, until)

        with socket.socket() as receiver:
            receiver.settimeout(2)
            receiver.bind(("127.0.0.1", 0))
            receiver.listen(1)
            self.prepare(receiver.getsockname()[1])
            self.right("p:p1", "read")
            with (
                patch.object(socket.socket, "send", send),
                patch.object(_LoopbackConnection, "_writable", wait),
            ):
                task = self.follow("headers", "p1")
                try:
                    self.assertTrue(sending.wait(2))
                    acquired = self.app.cv.acquire(blocking=False)
                    if acquired:
                        self.app.cv.release()
                    self.assertFalse(
                        acquired, "write was not serialized against commits"
                    )
                    released.set()
                    self.assertTrue(waiting.wait(2))
                    self.assertTrue(self.app.cv.acquire(timeout=1))
                    try:
                        self.right("p:p1", "read", active=False)
                    finally:
                        self.app.cv.release()
                finally:
                    released.set()
                    resume.set()
                with self.app.cv:
                    self.assertTrue(
                        self.app.cv.wait_for(
                            lambda: task not in self.app.native_claims, 2
                        )
                    )
            conn, _ = receiver.accept()
            with conn:
                conn.settimeout(2)
                request = b"".join(iter(lambda: conn.recv(4096), b""))
        self.assertEqual(len(prefix), 1)
        self.assertTrue(prefix[0])
        header, body = request.split(b"\r\n\r\n", 1)
        self.assertEqual(body, prefix[0])
        self.assertIn(b"Content-Length:", header)
        self.assertEqual(self.app.report("p1", task)["state"], "blocked")
        self.assertEqual(self.app.messages("p1"), [])

    def test_callback_loss_alone_interrupts_silence(self):
        eligible = threading.Event()
        run = dict(subject="doc", owner="p0", question="headers", topics=[], facts=[])
        with synthetic_chat() as (port, arrived, closed, _, _):
            self.prepare(port)
            with ThreadPoolExecutor(max_workers=1) as pool:
                for extra in ({}, {"_revoked": RevisionSignal()}):
                    with self.subTest(signal=bool(extra)):
                        arrived["headers"].clear()
                        closed["headers"].clear()
                        eligible.set()
                        pending = pool.submit(
                            self.app.engine.generate,
                            dict(run, **extra),
                            eligible.is_set,
                        )
                        self.assertTrue(arrived["headers"].wait(2))
                        eligible.clear()
                        with self.assertRaises(Obsolete):
                            pending.result(2)
                        self.assertTrue(closed["headers"].wait(2))

    def test_localhost_never_calls_the_hostname_resolver(self):
        with synthetic_chat() as (port, _, _, seen, _):
            adapter = LocalChat(f"http://localhost:{port}/v1", "fixture", timeout=2)
            run = dict(
                subject="doc", owner="p0", question="normal", topics=[], facts=[]
            )
            with patch.object(socket, "getaddrinfo", side_effect=AssertionError("DNS")):
                self.assertTrue(adapter.generate(run, lambda: True))
            self.assertEqual(seen, {"normal": 1})

    def test_localhost_tries_only_numeric_loopbacks_before_any_send(self):
        run = dict(subject="d", owner="u", question="normal", topics=[], facts=[])
        adapter = LocalChat("http://localhost:12345/v1", "fixture", timeout=2)
        with (
            patch("inference.socket.socket") as socket_factory,
            patch.object(HTTPConnection, "request") as request,
            self.assertRaises(ConnectionRefusedError),
        ):
            connect = socket_factory.return_value.connect_ex
            connect.return_value = errno.ECONNREFUSED
            adapter.generate(run, lambda: True)
        attempts = [c.args[0] for c in connect.call_args_list]
        self.assertEqual(attempts, [("127.0.0.1", 12345), ("::1", 12345)])
        request.assert_not_called()

    def test_revoked_connect_wait_closes_socket_without_request(self):
        sig = RevisionSignal()
        run = dict(
            subject="d", owner="u", question="normal", topics=[], facts=[], _revoked=sig
        )
        adapter = LocalChat("http://localhost:12345/v1", "fixture", timeout=2)

        def revoke(_timeout):
            sig.revoke("stop")
            return []

        with (
            patch.object(socket.socket, "connect_ex", return_value=errno.EINPROGRESS),
            patch("inference.selectors.DefaultSelector") as selector,
            patch.object(HTTPConnection, "request") as request,
        ):
            poll = selector.return_value.__enter__.return_value
            poll.select.side_effect = revoke
            with self.assertRaises(Obsolete):
                adapter.generate(run, lambda: True)
            self.assertEqual(poll.register.call_args.args[0].fileno(), -1)
            request.assert_not_called()

    def test_rollback_does_not_close_a_live_stream(self):
        with synthetic_chat() as (port, arrived, closed, _, _):
            self.prepare(port)
            self.right("p:p1", "read")
            task = self.follow("partial", "p1")
            self.assertTrue(arrived["partial"].wait(2))

            def power_loss(point):
                if point == "before_commit":
                    raise RuntimeError("injected before commit")

            with patch.object(self.app, "fault", power_loss):
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    self.right("p:p1", "read", active=False)
            self.assertFalse(closed["partial"].wait(0.3))
            self.assertEqual(self.app.report("p1", task)["state"], "running")
            self.right("p:p1", "read", active=False)
            self.assertTrue(closed["partial"].wait(1.5))

    def test_stream_watch_ends_with_the_response(self):
        with synthetic_chat() as (port, _, _, seen, _):
            self.prepare(port)
            self.wait(self.follow("normal"))
            self.assertEqual(seen, {"normal": 1})
            self.assertFalse(
                any(t.name == "prytaneia-stream" for t in threading.enumerate())
            )

    def test_clock_or_authority_check_fails_during_silence(self):
        with synthetic_chat() as (port, arrived, closed, _, _):
            self.prepare(port)
            run = dict(
                subject="doc",
                owner="p0",
                topics=[],
                facts=[],
                question="headers",
                _revoked=RevisionSignal(),
                _doc=True,
            )

            def check():
                if arrived["headers"].is_set():
                    raise RuntimeError("lost authority")
                return True

            with self.assertRaisesRegex(Obsolete, "cannot recheck"):
                self.app.engine.generate(run, check)
            self.assertTrue(closed["headers"].wait(1.5))

    def test_trickled_header_cannot_hold_a_standalone_probe_forever(self):
        run = dict(subject="doc", owner="p0", question="synthetic", topics=[], facts=[])

        interrupted = threading.Event()

        class Drip(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Synthetic: ")
                # Each byte arrives inside the per-read timeout. Never send a
                # complete header or text, even after the client's hard limit.
                for _ in range(75):
                    try:
                        self.wfile.write(b"a")
                    except OSError:
                        interrupted.set()
                        return
                    time.sleep(0.02)

        with HTTPServer(("127.0.0.1", 0), Drip) as server:
            server.timeout = 2
            with ThreadPoolExecutor(max_workers=1) as executor:
                request = executor.submit(server.handle_request)
                adapter = LocalChat(
                    f"http://127.0.0.1:{server.server_port}/v1", "fixture", timeout=0.2
                )
                with self.assertRaisesRegex(TimeoutError, "stream time"):
                    adapter.generate(run, lambda: True)
                request.result(timeout=1.5)
                self.assertTrue(
                    interrupted.is_set(), "peer wrote the entire overlong header"
                )

    def test_invalid_unicode_cannot_lose_a_worker_or_reach_first_text(self):
        with synthetic_chat(normal_text="\ud800") as (port, _, _, seen, _):
            self.prepare(port)
            first = []
            self.app.engine.on_first_text = lambda _, part: first.append(part)
            task = self.follow("normal")
            self.wait(task, "review")
            self.assertEqual(first, [])
            self.assertEqual(seen, {"normal": 1})
            self.assertEqual(self.app.messages("p0"), [])
            self.assertTrue(all(t.is_alive() for t in self.app.workers))

    def test_worker_handles_invalid_text_and_error_from_another_adapter(self):
        self.publish()
        with patch.object(
            self.app.engine,
            "generate",
            side_effect=["\udc00", ValueError("error \ud800"), "ok"],
        ):
            for label in ("answer", "exception"):
                self.wait(self.follow(label), "review")
            task = self.follow("normal")
            self.wait(task)
            self.assertEqual([m["task"] for m in self.app.messages("p0")], [task])
            self.assertTrue(all(t.is_alive() for t in self.app.workers))


class HostLoadTests(unittest.TestCase):
    def test_ten_desks_two_stalled_streams_and_one_upload(self):
        with tempfile.TemporaryDirectory() as work:
            result = exercise(Path(work), 4)
            self.assertEqual(result["private_file"]["bytes"], 4 * 1024**2)
            self.assertEqual(result["service_exits"], [0, 0])
            self.assertEqual(
                result["attempts"],
                dict(
                    revoked="obsolete",
                    cancelled="closed",
                    queued="published",
                    confirmation="published",
                ),
            )
            self.assertEqual(sum(map(len, result["workday_reads_ns"].values())), 30)
            self.assertEqual(result["after_restart"]["unrelated_desks_unchanged"], 7)
