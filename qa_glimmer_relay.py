"""Private synthetic Responses fixture. Mounted only by qa_glimmer_codex.py.

The sandbox has one provider on its own loopback. Only the test controller can
supply the deterministic synthetic decisions and the usage reports. Never bind
this inside the employee harness or supply an existing CODEX_HOME.
"""

import base64
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers["Content-Length"])
        if (
            self.path != "/v1/responses"
            or "Transfer-Encoding" in self.headers
            or "Authorization" in self.headers
            or self.headers.get("Host") != "127.0.0.1:18511"
            or not 0 < size <= 4194304
        ):
            raise ValueError("Bad local request")
        request = json.loads(self.rfile.read(size))
        if (
            request["model"] != "hestia-glimmer15"
            or request["stream"] is not True
            or request["store"] is not False
        ):
            raise ValueError("Bad synthesis profile")
        stream = self.server.channel
        stream.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        stream.flush()
        instruction = json.loads(
            stream.readline(524288 if self.server.native else 16384)
        )
        if "error" in instruction:
            self.send_error(int(instruction["error"]))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if self.server.native:
            raw = base64.b64decode(instruction["native"], validate=True)
            if not 1 <= len(raw) <= 262144:
                raise ValueError("Native response cap")
            self.wfile.write(raw)
            return
        for kind, event in self.server.events(instruction["decision"]):
            if kind == "completed":
                event["response"]["usage"] = instruction["usage"]
            event.update(type="response." + kind, output_index=0)
            self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")


def main():
    library = runpy.run_path("/relay.py")
    base = library["CONFIG"].replace("hestia-local", "hestia-glimmer15")
    catalog = dict(
        slug="hestia-glimmer15",
        display_name="Hestia synthetic local",
        model_messages=dict(instructions_template="Hestia synthetic only."),
        default_reasoning_level="low",
        supported_reasoning_levels=[
            dict(effort=x, description=x) for x in ("low", "medium")
        ],
        shell_type="disabled",
        visibility="list",
        supported_in_api=True,
        priority=1,
        include_apps_usage_instructions=False,
        supports_reasoning_summary_parameter=False,
        support_verbosity=False,
        truncation_policy=dict(mode="tokens", limit=2048),
        context_window=294912,
        max_context_window=294912,
        auto_compact_token_limit=258000,
        effective_context_window_percent=100,
        experimental_supported_tools=[],
        input_modalities=["text"],
        node_repl_disabled=True,
    )
    prompt = (
        "tools.experimental_request_user_input.enabled = false\n"
        'model_catalog_json = "/home/local/.codex/catalog.json"\n'
        "model_context_window = 294912\n"
        "model_auto_compact_token_limit = 258000\n"
        'model_reasoning_effort = "low"\n'
        'compact_prompt = "HT_COMPACT. Preserve objective, todo, version, evidence and unknown. No actions."\n'
    )
    if len(sys.argv) > 2:
        if sys.argv[2] in ("short", "native"):
            catalog.update(
                context_window=8192,
                max_context_window=8192,
                auto_compact_token_limit=7000,
            )
            prompt = prompt.replace("294912", "8192").replace("258000", "7000")
        elif sys.argv[2] == "long":
            # One bounded prefill may take minutes on a pair of desktop GPUs.
            base = base.replace(
                "stream_idle_timeout_ms = 100000", "stream_idle_timeout_ms = 7200000"
            )
        else:
            raise ValueError("Unknown synthetic profile")
    with (
        socket.socket(fileno=int(sys.argv[1])) as private,
        library["Relay"](("127.0.0.1", 18511), Fixture) as server,
    ):
        private.set_inheritable(False)
        server.native = len(sys.argv) > 2 and sys.argv[2] == "native"
        server.events = library["events"]
        server.channel = private.makefile("rwb")
        config = Path("/home/local/.codex/config.toml")
        if os.environ["CODEX_HOME"] != str(config.parent):
            raise ValueError("unexpected profile")
        config.with_name("catalog.json").write_text(
            json.dumps(dict(models=[catalog])), encoding="ascii"
        )
        config.write_text(prompt + base.format(port=18511), encoding="ascii")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return subprocess.call(
            ["/bin/codex", "app-server", "--strict-config", "--listen", "stdio://"]
        )


if __name__ == "__main__":
    sys.exit(main())
