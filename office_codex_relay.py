"""One private Responses endpoint inside the Codex namespace. No host networking.

Launched with the distro Python and -ISB. This is the only project file mounted
in the sandbox. Codex inherits the two RPC pipes but not the provider socket.
Only fixed instructions, turn-local integers and opaque receipts reach this side.
"""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading


CONFIG = """\
model = "hestia-local"
model_provider = "prytaneia"
sandbox_mode = "read-only"
approval_policy = "never"
web_search = "disabled"
check_for_update_on_startup = false
project_doc_max_bytes = 0
[history]
persistence = "none"
[analytics]
enabled = false
[feedback]
enabled = false
[agents]
enabled = false
[features]
goals = false
apps = false
plugins = false
hooks = false
memories = false
shell_tool = false
shell_snapshot = false
unified_exec = false
image_generation = false
view_image = false
browser_use = false
skill_search = false
[model_providers.prytaneia]
name = "Prytaneia"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
stream_idle_timeout_ms = 100000
supports_websockets = false
requires_openai_auth = false
"""


def events(decision):
    """Convert exactly one host-approved choice to a Responses SSE stream."""
    identity = "resp_" + decision["id"]
    yield "created", {"response": {"id": identity, "status": "in_progress"}}
    if "tool" in decision:
        item = dict(
            type="function_call",
            id="fc_" + decision["id"],
            call_id=decision["id"],
            name=decision["tool"],
            arguments=json.dumps(decision["args"]),
        )
        yield "output_item.added", {"item": dict(item, arguments="")}
    else:
        # A receipt only. Answer text stays in the parent until commit.
        item = dict(
            type="message",
            id="msg_" + decision["id"],
            role="assistant",
            content=[{"type": "output_text", "text": decision["id"]}],
        )
        yield "output_item.added", {"item": dict(item, content=[])}
        yield (
            "output_text.delta",
            {"delta": decision["id"], "item_id": item["id"], "content_index": 0},
        )
    yield "output_item.done", {"item": item}
    yield (
        "completed",
        {"response": {"id": identity, "status": "completed", "output": [item]}},
    )


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        if (
            self.path != "/v1/responses"
            or self.headers.get("Transfer-Encoding")
            or not 0 < size <= 524288
        ):
            raise ValueError
        request = json.loads(self.rfile.read(size))
        if (
            request.get("model") != "hestia-local"
            or request.get("stream") is not True
            or request.get("store") is not False
        ):
            raise ValueError
        last = request["input"][-1]
        if last.get("type") == "message" and last.get("role") == "user":
            marker = {"start": True}
        elif last.get("type") == "function_call_output":
            marker = {"call": last["call_id"], "receipt": last["output"]}
        else:
            raise ValueError
        # No pass-through of instructions, URLs, ambient tools or history.
        stream = self.server.channel
        stream.write(json.dumps(marker).encode() + b"\n")
        stream.flush()
        decision = json.loads(stream.readline(4096))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for kind, event in events(decision):
            event.update(type="response." + kind, output_index=0)
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")


class Relay(HTTPServer):
    def handle_error(self, *_):
        # No diagnostic containing the incoming frame and no second request.
        os._exit(1)


def main():
    if sys.argv[1] == "--check":
        # Verify namespace loopback, interpreter and CLI before opening a ledger.
        with Relay(("127.0.0.1", 0), Responses):
            return subprocess.call(["/bin/codex", "--version"])
    with (
        socket.socket(fileno=int(sys.argv[1])) as private,
        Relay(("127.0.0.1", 0), Responses) as server,
    ):
        private.set_inheritable(False)
        server.channel = private.makefile("rwb")
        Path("/home/local/.codex/config.toml").write_text(
            CONFIG.format(port=server.server_port), encoding="ascii"
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return subprocess.call(
            ["/bin/codex", "app-server", "--strict-config", "--listen", "stdio://"]
        )


if __name__ == "__main__":
    sys.exit(main())
