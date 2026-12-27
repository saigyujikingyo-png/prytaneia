"""Hestia's local, read-only Codex harness for synthetic document watches.

The local profile proposes a step. Codex runs the tool loop. Authority, input
selection, tool results, answer text and publication stay with Prytaneia.
"""

import json
import os
import re
from secrets import token_hex
import time

from central import Obsolete
from inference import data_json
from office_codex_runtime import Runtime, frames
from office_hestia import instructions, source_review_required
from office_models import CODEX_VERSION, ProfileChat, _unique
from office_tools import Tools


def _require(ok):
    if not ok:
        raise ValueError("Invalid Hestia turn")


def _object(data):
    value = json.loads(data, object_pairs_hook=_unique)
    _require(isinstance(value, dict))
    return value


def _tool(name, description):
    return {
        "type": "function",
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {
                "refs": {"type": "array", "items": {"type": "integer", "minimum": 1}}
            },
            "additionalProperties": False,
            "required": ["refs"],
        },
    }


TOOLS = [
    _tool("hestia_read", "Read approved evidence by turn-local reference."),
    _tool("hestia_sum", "Add selected decimal occurrences from that evidence."),
]
# Do not offer bare IDs, numbered models, dates or currencies as quantities.
NUMBER = re.compile(
    r"(?<![a-zA-Z0-9.,+/-])(-?[0-9]{1,16}(?:\.[0-9]{1,8})?)[ \t]*"
    r"(kg|mg|g|t|千克|公斤|克|吨|件|箱|袋|桶)(?![A-Za-z0-9/／])",
    re.ASCII | re.I,
)


def _format(view):
    """Constrain local generation. Scope and uniqueness are checked again in Python."""

    def shape(key, value):
        return dict(
            type="object",
            properties={key: value},
            required=[key],
            additionalProperties=False,
        )

    def refs(items, minimum):
        return dict(
            type="array",
            minItems=minimum,
            maxItems=len(items),
            items=dict(type="integer", enum=[x["ref"] for x in items]),
        )

    if "available" in view:
        schema = shape("read", refs(view["available"], 1))
    else:
        schema = shape("answer", {"type": "string"})
        if "numbers" in view:
            schema = {"anyOf": [schema, shape("sum", refs(view["numbers"], 2))]}
    return dict(
        type="json_schema",
        json_schema=dict(name="hestia_decision", schema=schema, strict=True),
    )


class Evidence:
    """One attempt. The model cannot name a desk, a path, a version or a grant."""

    def __init__(self, run):
        self.question = run["question"]
        self.topics = run["topics"]
        self.remaining = {
            i: {"ref": i, "topic": f["topic"], "text": f["text"]}
            for i, f in enumerate(run["facts"], 1)
        }
        self.reads = 0
        self.seen = []
        self.numbers = {}
        self.calculation = None
        self.answer = None

    def prompt(self):
        view = {
            "question": self.question,
            "requested_topics": self.topics,
            "evidence": self.seen,
        }
        if self.remaining:
            view["available"] = [
                {"ref": ref, "topic": f["topic"]} for ref, f in self.remaining.items()
            ]
        elif self.calculation:
            view["calculation"] = self.calculation
        elif len(self.numbers) > 1:
            view["numbers"] = list(self.numbers.values())
        return instructions(view), view

    def propose(self, raw):
        choice = _object(raw)
        _require(len(choice) == 1 and self.answer is None)
        action, value = next(iter(choice.items()))
        receipt = token_hex(16)
        if action == "answer":
            _require(not self.remaining and isinstance(value, str))
            _require(value.strip() and len(value) <= 32000 and "\0" not in value)
            value.encode("utf-8")
            self.answer = value
            return {"id": receipt}

        _require(isinstance(value, list) and all(type(i) is int for i in value))
        _require(len(set(value)) == len(value))
        if action == "read":
            _require(value and set(value) <= self.remaining.keys())
            # One partial read at most. The draft must consider all prerequisites.
            _require(not self.reads or len(value) == len(self.remaining))
        else:
            _require(action == "sum" and not self.remaining and not self.calculation)
            _require(2 <= len(value) <= 64 and set(value) <= self.numbers.keys())
            _require(len({self.numbers[i]["unit"] for i in value}) == 1)
        return {"id": receipt, "tool": "hestia_" + action, "args": {"refs": value}}

    def perform(self, decision):
        refs = decision["args"]["refs"]
        if decision["tool"] == "hestia_read":
            self.reads += 1
            for ref in refs:
                fact = self.remaining.pop(ref)
                self.seen.append(fact)
                for match in NUMBER.finditer(fact["text"]):
                    if len(self.numbers) >= 64:
                        break
                    key = len(self.numbers) + 1
                    self.numbers[key] = dict(
                        ref=key, source=ref, value=match[1], unit=match[2].lower()
                    )
        else:
            values = [self.numbers[i]["value"] for i in refs]
            self.calculation = {
                "values": values,
                "result": Tools._sum(values),
                "unit": self.numbers[refs[0]]["unit"],
            }


def _request(method, request_id, **params):
    return {"method": method, "id": request_id, "params": params}


def _start():
    return _request(
        "thread/start",
        2,
        model="hestia-local",
        modelProvider="prytaneia",
        allowProviderModelFallback=False,
        approvalPolicy="never",
        sandbox="read-only",
        ephemeral=True,
        cwd="/work",
        dynamicTools=TOOLS,
        baseInstructions="Hestia. Use the approved turn handles only.",
    )


START_TEXT = "Process the approved task."


class Turn:
    """Only the correlated, successful final receipt can release a local draft."""

    def __init__(self, run):
        self.evidence = Evidence(run)
        self.thread = self.turn = None
        self.announced_turn = self.input_id = None
        self.input_complete = False
        self.started = self.ready = self.complete = False
        self.marker = {"start": True}
        self.decision = self.receipt = None
        self.stage = 1
        self.steps = []
        self.request_ids = set()

    def initialize(self):
        return _request(
            "initialize",
            1,
            clientInfo={"name": "prytaneia", "version": "1.0.0"},
            capabilities={"experimentalApi": True},
        )

    def provider(self, marker, infer):
        _require(self.ready and self.marker is not None and marker == self.marker)
        if "start" in marker:
            _require(marker["start"] is True)
        self.ready = False
        self.marker = None
        self.decision = self.evidence.propose(infer(*self.evidence.prompt()))
        return self.decision

    def _response(self, frame):
        _require(type(frame.get("id")) is int and frame["id"] == self.stage <= 3)
        result = frame["result"]
        self.stage += 1
        if frame["id"] == 1:
            _require(result["userAgent"].startswith(f"prytaneia/{CODEX_VERSION} "))
            return [{"method": "initialized"}, _start()]
        if frame["id"] == 2:
            _require(
                result["thread"]["ephemeral"] is True
                and result["modelProvider"] == "prytaneia"
                and result["model"] == "hestia-local"
                and result["approvalPolicy"] == "never"
                and result["cwd"] == "/work"
                and not result.get("instructionSources")
                and result["sandbox"] == {"type": "readOnly", "networkAccess": False}
            )
            self.thread = result["thread"]["id"]
            _require(isinstance(self.thread, str) and self.thread)
            return [
                _request(
                    "turn/start",
                    3,
                    threadId=self.thread,
                    input=[{"type": "text", "text": START_TEXT}],
                )
            ]
        turn_id = result["turn"]["id"]
        _require(isinstance(turn_id, str) and turn_id)
        _require(
            result["turn"]["status"] == "inProgress" and not result["turn"].get("error")
        )
        _require(self.announced_turn is None or turn_id == self.announced_turn)
        self.turn = turn_id
        self._check_start()
        return []

    def _check_start(self):
        # 0.171 can announce both the turn and its fixed input before the
        # turn/start reply. Only the reply can bind the ID to our request.
        if self.turn is not None and self.announced_turn is not None:
            _require(self.turn == self.announced_turn)
            self.started = True
            self.ready = self.input_complete

    def _start_notice(self, frame):
        params = frame["params"]
        _require(
            self.stage in (3, 4)
            and self.thread
            and params.get("threadId") == self.thread
            and "id" not in frame
            and not self.input_complete
        )
        if frame["method"] == "turn/started":
            turn = params.get("turn")
            _require(
                self.announced_turn is None
                and isinstance(turn, dict)
                and isinstance(turn.get("id"), str)
                and turn["id"]
                and turn.get("status") == "inProgress"
                and not turn.get("error")
            )
            self.announced_turn = turn["id"]
        else:
            item = params["item"]
            _require(
                self.announced_turn
                and params.get("turnId") == self.announced_turn
                and isinstance(item.get("id"), str)
                and item["id"]
                and item.get("content")
                == [{"type": "text", "text": START_TEXT, "text_elements": []}]
            )
            if frame["method"] == "item/started":
                _require(self.input_id is None)
                self.input_id = item["id"]
            else:
                _require(self.input_id == item["id"])
                self.input_complete = True
        self._check_start()

    def _matches(self, item):
        d = self.decision
        return (
            d
            and "tool" in d
            and item.get("namespace") is None
            and item["tool"] == d["tool"]
            and item["arguments"] == d["args"]
            and all(type(n) is int for n in item["arguments"]["refs"])
        )

    def _tool_call(self, request_id, params):
        _require(self.started and self._matches(params) and self.receipt is None)
        _require(type(request_id) is int and params["callId"] == self.decision["id"])
        # Dispatch only the exact local decision. Never execute RPC-supplied code.
        _require(request_id not in self.request_ids)
        self.request_ids.add(request_id)
        self.evidence.perform(self.decision)
        self.steps.append(self.decision["tool"])
        self.receipt = token_hex(16)
        return [
            {
                "id": request_id,
                "result": {
                    "contentItems": [{"type": "inputText", "text": self.receipt}],
                    "success": True,
                },
            }
        ]

    def _item(self, item):
        if item["type"] == "dynamicToolCall":
            _require(self._matches(item) and self.receipt)
            _require(
                item["id"] == self.decision["id"]
                and item["success"] is True
                and item["status"] == "completed"
                and item["contentItems"]
                == [{"type": "inputText", "text": self.receipt}]
            )
            self.marker = {"call": item["id"], "receipt": self.receipt}
            self.decision = self.receipt = None
            self.ready = True
        else:
            _require(
                item["type"] == "agentMessage" and self.evidence.answer is not None
            )
            _require(self.receipt is None and item["text"] == self.decision["id"])
            _require(item["id"] == "msg_" + self.decision["id"])
            self.receipt = item["text"]

    def receive(self, frame):
        _require("error" not in frame and not self.complete)
        if "method" not in frame:
            return self._response(frame)
        name = frame["method"]
        params = frame.get("params", {})
        _require(name != "error")
        if "threadId" in params:
            _require(self.thread and params["threadId"] == self.thread)
        if name == "turn/started" or (
            name in ("item/started", "item/completed")
            and params.get("item", {}).get("type") == "userMessage"
        ):
            self._start_notice(frame)
            return []
        if name.startswith(("turn/", "item/")):
            _require(self.turn and params.get("threadId") == self.thread)
            if name.startswith("item/"):
                _require(
                    self.started
                    and self.input_complete
                    and params.get("turnId") == self.turn
                )
        if "id" in frame:
            _require(name == "item/tool/call")  # No approval or other server requests.
            return self._tool_call(frame["id"], params)
        if name == "item/started":
            _require(params["item"]["type"] in ("dynamicToolCall", "agentMessage"))
        elif name == "item/completed":
            self._item(params["item"])
        elif name == "turn/completed":
            t = params["turn"]
            _require(
                t["id"] == self.turn and t["status"] == "completed" and not t["error"]
            )
            _require(
                self.evidence.answer is not None and self.receipt == self.decision["id"]
            )
            _require(t["items"] and t["items"][-1]["type"] == "agentMessage")
            _require(t["items"][-1]["text"] == self.receipt)
            self.complete = True
        return []


def _send(pipe, obj):
    # All frames are small, opaque and single-write. A full pipe fails closed.
    line = json.dumps(obj, separators=(",", ":")).encode() + b"\n"
    _require(len(line) <= 4096 and os.write(pipe.fileno(), line) == len(line))


def drive(turn, proc, channel, infer, check):
    os.set_blocking(proc.stdin.fileno(), False)
    channel.setblocking(False)
    _send(proc.stdin, turn.initialize())
    waiting = None
    for provider, raw in frames(proc, channel, check):
        frame = _object(raw)
        if provider:
            # Provider socket and RPC stdout can become readable in either order.
            _require(waiting is None and turn.evidence.answer is None)
            waiting = frame
        else:
            for response in turn.receive(frame):
                check()
                _send(proc.stdin, response)
        if waiting is not None and turn.ready:
            check()
            decision = turn.provider(waiting, infer)
            check()
            _send(channel, decision)
            waiting = None
        if turn.complete:
            _require(waiting is None)
            return turn.evidence.answer
    raise ValueError("Incomplete Codex turn")


class CodexChat(ProfileChat):
    """One authorization-bound attempt, at most four local model requests."""

    def __init__(self, base, key, binary):
        super().__init__(base, key)
        self.endpoint = (self.host, self.port)
        self.runtime = Runtime(binary)

    def configured(self):
        return super().configured() and (self.host, self.port) == self.endpoint

    def _adapter(self):
        return self.profile.codex_adapter

    def _request_body(self, run, measure):
        system = instructions(run["view"])
        _require(run["system"] == system)
        return self._template(
            {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": data_json(run["view"])},
                ],
                "response_format": _format(run["view"]),
                "stream": True,
                "temperature": 0,
                "max_tokens": 384,
            }
        )

    def generate(self, run, current):
        deadline = time.monotonic() + 3 * self.timeout

        def valid():
            return time.monotonic() < deadline and self.configured() and current()

        def check():
            if not valid():
                raise Obsolete("Codex turn no longer current")

        def infer(system, view):
            step = {"_revoked": run.get("_revoked"), "system": system, "view": view}
            return ProfileChat.generate(self, step, valid)

        check()
        # The original materials remain available to their owner for review.
        # Withhold the entire attempt before opening Codex or a model socket.
        if any(source_review_required(f["text"]) for f in run["facts"]):
            raise ValueError("Source contains a control marker, manual review needed")
        check()
        turn = Turn(run)
        with self.runtime.session() as (proc, channel):
            draft = drive(turn, proc, channel, infer, check)
        check()
        run["_codex_steps"] = tuple(turn.steps)
        return draft
