"""Legacy two-identity JSON service and command-line fixture for backend tests."""
import argparse
import http.client
import json
import sys
import threading
import uuid
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from central import Central, Rejected
from inference import Extractive, LocalChat
from office_security import JsonHandler, local_origin


class Handler(JsonHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def _send(self, status, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _dispatch(self):
        local_origin(self)
        desk, central = self.server.desk, self.server.central
        url = urlsplit(self.path)
        if self.command == "POST" and url.path == "/v1/command":
            if self.headers.get_content_type() != "application/json":
                raise Rejected(415, "Expected application/json")
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 32768:
                raise Rejected(413, "Command size out of range")
            return central.command(desk, json.loads(self.rfile.read(size)))
        if self.command != "GET":
            raise Rejected(404, "Unknown route")
        query = parse_qs(url.query)
        if url.path == "/v1/health":
            return {"desk": desk, "engine": central.engine.name}
        if url.path == "/v1/inbox":
            return central.inbox(desk, int(query.get("after", ["0"])[0]))
        if url.path == "/v1/facts":
            return central.facts(desk, query.get("case", [""])[0])
        if url.path.startswith("/v1/tasks/"):
            return central.task(desk, int(url.path.rsplit("/", 1)[1]))
        raise Rejected(404, "Unknown route")

    def handle_one(self):
        try:
            result = self._dispatch()
            self._send(200, result)
        except Rejected as exc:
            self._send(exc.status, {"error": str(exc)})
        except (ValueError, TypeError, UnicodeError):
            self._send(400, {"error": "Invalid request encoding or value"})

    do_GET = handle_one
    do_POST = handle_one


class DeskServer(ThreadingHTTPServer):
    daemon_threads = False


@contextmanager
def desks(central, sales_port, procurement_port):
    servers = []
    threads = []
    try:
        for name, port in (("sales", sales_port), ("procurement", procurement_port)):
            server = DeskServer(("127.0.0.1", port), Handler)
            server.desk, server.central = name, central
            servers.append(server)
        for server in servers:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            threads.append(thread)
        yield {server.desk: server.server_port for server in servers}
    finally:
        for server in servers[:len(threads)]:
            server.shutdown()
        for thread in threads:
            thread.join()
        for server in servers:
            server.server_close()


def request(port, route, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        if body is None:
            conn.request("GET", route)
        else:
            conn.request("POST", route, json.dumps(body).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def main():
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--port", type=int, default=8761, help="client desk port")
    cmd = root.add_subparsers(dest="op", required=True)
    serve = cmd.add_parser("serve")
    serve.add_argument("--data", type=Path, required=True, help="dedicated local data directory")
    serve.add_argument("--sales-port", type=int, default=8761)
    serve.add_argument("--procurement-port", type=int, default=8762)
    serve.add_argument("--workers", type=int, default=2)
    models = serve.add_mutually_exclusive_group()
    from office_models import model_argument

    models.add_argument("--model", type=model_argument,
                        help="model ID served by a local OpenAI-compatible server")
    models.add_argument("--resident-model", type=Path, help="local pinned Qwen3-8B-NVFP4 weights for native KV branches")
    serve.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    serve.add_argument("--qwen-no-thinking", action="store_true", help="use the Qwen3 non-thinking chat template")
    for op in ("say", "ask"):
        item = cmd.add_parser(op)
        item.add_argument("case")
        item.add_argument("text")
        item.add_argument("--id", help="reuse the original ID when retrying")
        if op == "say":
            item.add_argument("--topic", required=True)
            item.add_argument("--scope", choices=["team", "me"], default="team")
            item.add_argument("--expected", type=int, required=True, help="0 for a new fact, else its current event ID")
            item.add_argument("--confirm", action="store_true", help="explicitly confirm this report")
        else:
            item.add_argument("--topics", required=True, help="comma-separated watched topics")
            item.add_argument("--wait", action="store_true", help="wait for a fact on every topic")
            item.add_argument("--require-confirmation", metavar="TOPIC=DESK",
                              help="wait for the named desk to explicitly confirm the shared topic")
    item = cmd.add_parser("close")
    item.add_argument("task", type=int)
    item.add_argument("--id")
    item = cmd.add_parser("inbox")
    item.add_argument("--after", type=int, default=0)
    cmd.add_parser("facts").add_argument("case")
    cmd.add_parser("task").add_argument("task", type=int)
    cmd.add_parser("health")
    args = root.parse_args()
    if args.op == "serve":
        if args.qwen_no_thinking and not args.model:
            root.error("--qwen-no-thinking requires a served Qwen model")
        if args.resident_model:
            from office_resident import ResidentOffice
            from office_compute import ProcessEngine
            engine = ResidentOffice(lambda: ProcessEngine("native", str(args.resident_model), startup=150), wait_ready=False)
        elif args.model:
            engine = LocalChat(args.base_url, args.model, qwen_no_thinking=args.qwen_no_thinking)
        else:
            engine = Extractive()
        try:
            central = Central(args.data / "office-v1.sqlite", engine, workers=args.workers)
            try:
                with desks(central, args.sales_port, args.procurement_port) as ports:
                    print(json.dumps({"ready": ports, "engine": engine.name}), flush=True)
                    try:
                        while True:
                            threading.Event().wait(1)
                    except KeyboardInterrupt:
                        pass
            finally:
                central.stop()
        finally:
            if args.resident_model:
                engine.close()
        return 0

    body = None
    if args.op in {"say", "ask", "close"}:
        body = {"id": args.id or uuid.uuid4().hex, "op": args.op}
        if args.op == "close":
            body["task"] = args.task
        else:
            body.update({"case": args.case, "text": args.text})
            if args.op == "say":
                body.update(topic=args.topic, scope=args.scope, expected=args.expected, confirmed=args.confirm)
            else:
                body.update(topics=args.topics.split(","), wait=args.wait)
                if args.require_confirmation:
                    topic, sep, author = args.require_confirmation.partition("=")
                    if not sep:
                        root.error("use --require-confirmation TOPIC=DESK")
                    body["confirmation"] = {"topic": topic, "author": author}
        route = "/v1/command"
    elif args.op == "inbox":
        route = "/v1/inbox?" + urlencode({"after": args.after})
    elif args.op == "facts":
        route = "/v1/facts?" + urlencode({"case": args.case})
    elif args.op == "task":
        route = f"/v1/tasks/{args.task}"
    else:
        route = "/v1/health"
    status, data = request(args.port, route, body)
    if body is not None:
        data = {"command": body["id"], "result": data}
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if status == 200 else 1


if __name__ == "__main__":
    sys.exit(main())
