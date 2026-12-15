"""Force real stop signals in the gap between worker start and Thread.start return."""

from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from office_web import Server


def exercise(sig, early):
    # Only invoked in a private subprocess. No test runner signal handlers change.
    from contextlib import redirect_stdout
    import io
    import signal
    import socket
    import threading
    from office_web import serve_api

    case = unittest.TestCase()
    sent = []
    wake = threading.Event()
    closed = []
    listener = Server(0, None)
    original = threading.Thread.start
    close = listener.server_close
    previous = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}

    def deliver(request, _):
        if not wake.wait(3):
            return
        request.sendall(b"ok")
        sent.append("done")

    def start(t):
        original(t)
        if early:
            wake.set()
            t.join(3)
            case.assertFalse(t.is_alive())
        # Simulate the CLI operator or supervisor at the problematic boundary.
        signal.raise_signal(sig)

    def drain():
        closed.append(len(sent))
        wake.set()
        close()

    with socket.create_connection(listener.server_address, timeout=4) as client:
        with (
            patch.object(listener, "finish_request", deliver),
            patch.object(listener, "server_close", drain),
            patch.object(threading.Thread, "start", start),
            redirect_stdout(io.StringIO()),
        ):
            serve_api(listener)
        case.assertEqual(sent, ["done"])
        case.assertEqual(client.recv(2), b"ok")
        case.assertEqual(client.recv(1), b"")
    case.assertEqual(closed, [int(early)])
    for s, handler in previous.items():
        case.assertEqual(signal.getsignal(s), handler)
    for _ in range(listener.connection_limit):
        case.assertTrue(listener.net_slots.acquire(False))
    case.assertFalse(listener.net_slots.acquire(False))


class ShutdownTests(unittest.TestCase):
    def test_signal_after_worker_release_and_during_request(self):
        run = subprocess.run(
            [sys.executable, "-SB", str(Path(__file__).resolve())],
            timeout=15,
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stderr, "")

    def test_cli_can_shutdown_after_failed_worker_start(self):
        result = subprocess.run(
            [
                sys.executable,
                "-SB",
                "-c",
                """
import signal
from unittest.mock import patch
from office_web import Server, serve_api

s = Server(0, None)
def fail_start():
    signal.raise_signal(signal.SIGINT)
    raise RuntimeError("synthetic thread limit")

def accept():
    try:
        s.process_request(None,None)
    except RuntimeError as exc:
        assert str(exc) == "synthetic thread limit"

with patch.object(s, "handle_request", accept), patch("threading.Thread.start",side_effect=fail_start):
    serve_api(s)
""",
            ],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_failed_worker_creation_returns_one_slot(self):
        with (
            Server(0, None) as server,
            patch("threading.Thread.start", side_effect=RuntimeError),
        ):
            with self.assertRaises(RuntimeError):
                server.process_request(None, None)
            for _ in range(server.connection_limit):
                self.assertTrue(server.net_slots.acquire(False))
            self.assertFalse(server.net_slots.acquire(False))


if __name__ == "__main__":
    import signal

    for stop in (signal.SIGINT, signal.SIGTERM):
        for early in (False, True):
            exercise(stop, early)
