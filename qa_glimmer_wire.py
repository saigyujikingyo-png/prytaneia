"""Bounded native vLLM SSE probes for synthetic data. No retries, redirects, or tools."""

from contextlib import closing
from functools import lru_cache
from hashlib import sha256
import http.client
import json
import re
import time

from office_models import GLIMMER, _unique
from qa_model_candidates import require

ALIAS = "hestia-glimmer15"
CHAT = "/v1/chat/completions"
RESPONSES = "/v1/responses"
BUDGET = 384
MEDIUM_DIAGNOSTIC = 1536
EFFORT_PANELS = ("c10", "structured", "capacity", "clarified", "views")


@lru_cache(maxsize=1)
def _medium_cases():
    # Bind each permitted prompt to its response schema. A short request
    # with a role label is not evidence it is one of the registered cases.
    from qa_glimmer import digest
    from qa_model_regression import workloads

    data = workloads()
    return frozenset(
        (digest(record["messages"]), data[name][3])
        for name in EFFORT_PANELS
        for record, _, _ in data[name][0]
    )


def parse(line):
    return json.loads(line, object_pairs_hook=_unique)


def _count(usage, a, b, cap):
    values = [usage[k] for k in (a, b, "total_tokens")]
    require(
        all(type(n) is int and n >= 0 for n in values)
        and values[0] > 0
        and values[1] <= cap
        and sum(values[:2]) == values[2],
        "usage",
    )
    inner = usage.get(b + "_details") or {}
    reasoning = inner.get("reasoning_tokens")
    require(
        reasoning is None or type(reasoning) is int and 0 <= reasoning <= values[1],
        "reasoning accounting",
    )
    return dict(prompt=values[0], completion=values[1], reasoning_reported=reasoning)


class Stream:
    def __init__(self, path, model, cap):
        self.path = path
        self.model = model
        self.cap = cap
        self.sid = None
        self.reason = ""
        self.text = ""
        self.call = None
        self.call_item = None
        self.call_index = None
        self.args_done = self.call_done = False
        self.done = False
        self.stop = None
        self.usage = None
        self.frames = 0
        self.first = None
        self.first_text = None
        self.seq = -1

    def feed(self, line, ts):
        require(not self.done, "extra event")
        if self.first is None:
            self.first = ts
        self.frames += 1
        require(self.frames <= 5000, "event cap")
        if line == b"[DONE]":
            require(
                self.path == CHAT and self.stop and self.usage, "truncated chat stream"
            )
            self.done = True
            return
        event = parse(line)
        require(isinstance(event, dict) and not event.get("error"), "server error")
        if self.path == CHAT:
            self.chat(event)
        else:
            self.responses(event)
        if self.first_text is None and (self.text or self.call):
            self.first_text = ts
        require(
            len(self.reason) + len(self.text) <= 65536
            and (not self.call or len(self.call["arguments"]) <= 4096),
            "oversized generation",
        )

    def bind(self, obj):
        sid = obj["id"]
        require(
            isinstance(sid, str)
            and sid.strip()
            and len(sid) <= 256
            and self.sid in (None, sid)
            and obj["model"] == self.model,
            "changed response",
        )
        self.sid = sid

    def chat(self, event):
        self.bind(event)
        items = event["choices"]
        require(
            isinstance(items, list) and len(items) <= 1 and self.usage is None,
            "extra chat choice",
        )
        for item in items:
            require(
                self.stop is None and type(item["index"]) is int and item["index"] == 0,
                "late or invalid chat delta",
            )
            delta = item["delta"]
            require(
                delta.get("role") in (None, "assistant")
                and not delta.get("refusal")
                and not delta.get("function_call"),
                "response channel",
            )
            self.text += delta.get("content") or ""
            self.reason += (
                delta.get("reasoning") or delta.get("reasoning_content") or ""
            )
            for tool in delta.get("tool_calls") or []:
                require(
                    type(tool.get("index")) is int
                    and tool["index"] == 0
                    and tool.get("type") in (None, "function"),
                    "tool slot",
                )
                if self.call is None:
                    self.call = dict(call_id=tool.get("id"), name="", arguments="")
                require(
                    not tool.get("id") or self.call["call_id"] == tool["id"],
                    "tool id changed",
                )
                fn = tool.get("function") or {}
                self.call["name"] += fn.get("name") or ""
                self.call["arguments"] += fn.get("arguments") or ""
            self.stop = item.get("finish_reason")
        if event.get("usage") is not None:
            require(self.stop, "premature usage")
            details = event["usage"].get("prompt_tokens_details") or {}
            self.cached = details.get("cached_tokens")
            self.usage = _count(
                event["usage"], "prompt_tokens", "completion_tokens", self.cap
            )

    def _call_frame(self, event):
        require(
            self.call is not None and not self.call_done, "missing or late function"
        )
        if self.call_index is not None:
            require(
                type(event.get("output_index")) is int
                and event["output_index"] == self.call_index,
                "changed output index",
            )
        if self.call_item is not None:
            item = event["item"].get("id") if "item" in event else event.get("item_id")
            require(item == self.call_item, "changed function item")

    def _same_call(self, item):
        require(
            self.call is not None
            and item.get("type") == "function_call"
            and item.get("status", "completed") == "completed"
            and not item.get("namespace")
            and all(item.get(k) == v for k, v in self.call.items()),
            "call mismatch",
        )

    def responses(self, event):
        kind = event["type"]
        if (seq := event.get("sequence_number")) is not None:
            require(type(seq) is int and seq > self.seq, "bad event order")
            self.seq = seq
        if kind == "response.created":
            require(self.sid is None, "created twice")
            self.bind(event["response"])
            return
        require(
            self.sid and kind not in ("response.failed", "response.cancelled", "error"),
            "failed response",
        )
        if event.get("response"):
            self.bind(event["response"])
        if kind == "response.output_text.delta":
            self.text += event["delta"]
        elif kind in (
            "response.reasoning_text.delta",
            "response.reasoning_summary_text.delta",
        ):
            self.reason += event["delta"]
        elif kind == "response.output_item.added":
            item = event["item"]
            require(
                item["type"] in ("function_call", "reasoning", "message"),
                "unsupported output",
            )
            if item["type"] == "function_call":
                require(self.call is None and not item.get("namespace"), "invalid call")
                self.call = {k: item[k] for k in ("name", "arguments", "call_id")}
                self.call_item = item.get("id")
                self.call_index = event.get("output_index")
        elif kind == "response.function_call_arguments.delta":
            self._call_frame(event)
            require(not self.args_done, "arguments already complete")
            self.call["arguments"] += event["delta"]
        elif kind == "response.function_call_arguments.done":
            self._call_frame(event)
            require(
                not self.args_done
                and event["arguments"] == self.call["arguments"]
                and event.get("name", self.call["name"]) == self.call["name"],
                "changed arguments",
            )
            self.args_done = True
        elif kind == "response.output_item.done":
            # app-server can consume this item before response.completed.
            # Never forward two different decisions from one buffered stream.
            item = event["item"]
            if item["type"] == "function_call":
                self._call_frame(event)
                self._same_call(item)
                self.call_done = True
            elif item["type"] == "message":
                require(
                    item.get("role") == "assistant"
                    and item.get("status", "completed") == "completed"
                    and not self.call
                    and all(t["type"] == "output_text" for t in item["content"])
                    and "".join(t["text"] for t in item["content"]) == self.text,
                    "changed message",
                )
            else:
                require(item["type"] == "reasoning", "unsupported final item")
        elif kind in ("response.completed", "response.incomplete"):
            r = event["response"]
            require(not r.get("error"), "upstream error")
            if kind == "response.incomplete":
                self.stop = "length"
            else:
                require(r["status"] == "completed", "bad finish")
                self.stop = "tool_calls" if self.call else "stop"
                outputs = [t for t in r["output"] if t["type"] != "reasoning"]
                require(len(outputs) == 1, "ambiguous output")
                final = outputs[0]
                if self.call:
                    self._same_call(final)
                else:
                    require(
                        final["type"] == "message"
                        and final["role"] == "assistant"
                        and final.get("status", "completed") == "completed"
                        and all(t["type"] == "output_text" for t in final["content"])
                        and self.text == "".join(t["text"] for t in final["content"]),
                        "final message mismatch",
                    )
            self.usage = _count(r["usage"], "input_tokens", "output_tokens", self.cap)
            self.done = True

    def result(self):
        require(
            self.done and self.stop in ("stop", "tool_calls", "length") and self.usage,
            "no terminal receipt",
        )
        require("<|" not in self.text, "control leakage")
        require(
            not self.call or not self.text.strip(), "tool mixed with visible output"
        )
        if self.stop != "length":
            require(
                bool(self.text.strip()) == (self.stop == "stop")
                and bool(self.call) == (self.stop == "tool_calls"),
                "missing output",
            )
        return dict(
            usage=self.usage,
            stop=self.stop,
            frames=self.frames,
            id=sha256(self.sid.encode()).hexdigest(),
            first_ns=self.first,
            visible_ns=self.first_text,
            reasoning_chars=len(self.reason),
            visible_chars=len(self.text),
            answer_hash=sha256(self.text.encode()).hexdigest(),
        )


def request(
    port,
    path,
    body,
    *,
    timeout=600,
    cancel=False,
    tokenizer=None,
    _capture=None,
    medium_diagnostic=False,
):
    if _capture is not None:
        require(
            path == RESPONSES
            and body["model"] == ALIAS
            and not cancel
            and type(_capture) is bytearray
            and not _capture,
            "invalid synthetic capture",
        )
    require(
        type(port) is int and 0 < port < 65536 and path in (CHAT, RESPONSES),
        "invalid loopback request",
    )
    cap = body["max_completion_tokens" if path == CHAT else "max_output_tokens"]
    require(type(medium_diagnostic) is bool, "invalid diagnostic flag")
    if medium_diagnostic:
        from qa_glimmer import digest

        # Only the separately scored, tool-free, short synthetic data set may
        # use this limit. Never extend a Codex or long-context request.
        require(
            path == CHAT
            and _capture is None
            and not cancel
            and body["model"] == ALIAS
            and cap == MEDIUM_DIAGNOSTIC
            and body.get("chat_template_kwargs")
            == {"current_date": "", "reasoning_effort": "medium"}
            and set(body)
            <= {
                "model",
                "messages",
                "temperature",
                "stream",
                "stream_options",
                "max_completion_tokens",
                "chat_template_kwargs",
                "response_format",
            }
            and body.get("stream_options") == {"include_usage": True}
            and (
                digest(body.get("messages")),
                digest(body["response_format"]) if "response_format" in body else None,
            )
            in _medium_cases(),
            "invalid medium diagnostic",
        )
    require(
        type(cap) is int
        and 0 < cap <= (MEDIUM_DIAGNOSTIC if medium_diagnostic else BUDGET)
        and body["model"] in (GLIMMER.served, ALIAS)
        and body["stream"] is True
        and body["temperature"] == 0
        and not body.get("store"),
        "unsafe generation",
    )
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    require(len(raw) <= 4194304, "oversized request")
    stream = Stream(path, body["model"], cap)
    base = time.monotonic_ns()
    outcome = dict(state="unknown", intent=sha256(raw).hexdigest(), start_ns=base)
    try:
        with closing(
            http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        ) as conn:
            conn.request(
                "POST",
                path,
                body=raw,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
            )
            with conn.getresponse() as res:
                outcome["http"] = res.status
                if res.status != 200:
                    detail = res.read(16384)
                    outcome.update(
                        state="http_error", body_sha256=sha256(detail).hexdigest()
                    )
                    return outcome, None, None
                require(
                    res.getheader("Content-Type", "").startswith("text/event-stream"),
                    "non-SSE",
                )
                size = 0
                while True:
                    line = res.readline(131073)
                    size += len(line)
                    dt = time.monotonic_ns() - base
                    require(
                        dt <= timeout * 1e9 and size <= 4194304 and len(line) <= 131072,
                        "read limit",
                    )
                    if not line:
                        break
                    if _capture is not None:
                        require(size <= 262144, "native response too large")
                        _capture.extend(line)
                    line = line.strip()
                    if not line or line.startswith((b":", b"event:")):
                        continue
                    require(line.startswith(b"data:"), "framing")
                    stream.feed(line[5:].strip(), dt)
                    if cancel and not stream.done:
                        outcome.update(state="aborted", first_ns=stream.first)
                        return outcome, None, None
                outcome.update(stream.result())
                if path == CHAT and "cache_salt" in body:
                    n = stream.cached
                    require(
                        type(n) is int and 0 <= n < stream.usage["prompt"],
                        "cache meter",
                    )
                    outcome["cached"] = n
                outcome.setdefault("elapsed_ns", time.monotonic_ns() - base)
                if tokenizer is not None:
                    # Separately labelled, re-encoded text excludes channel markers
                    # and stop tokens. Never infer reasoning by subtraction.
                    outcome["retokenized"] = {
                        name: len(tokenizer.encode(text, add_special_tokens=False))
                        for name, text in (
                            ("visible", stream.text),
                            ("reasoning", stream.reason),
                            (
                                "arguments",
                                stream.call["arguments"] if stream.call else "",
                            ),
                        )
                    }
                outcome.update(
                    state="truncated" if stream.stop == "length" else "returned"
                )
                if outcome["state"] != "returned":
                    return outcome, None, None
                return outcome, stream.text, stream.call
    except (
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        http.client.HTTPException,
    ) as exc:
        outcome.update(error=type(exc).__name__, frames=stream.frames)
        if (
            isinstance(exc, ValueError)
            and type(exc) is ValueError
            and re.fullmatch(r"[a-zA-Z -]{1,48}", str(exc))
        ):
            outcome["check"] = str(exc)
        return outcome, None, None
    finally:
        outcome.setdefault("elapsed_ns", time.monotonic_ns() - base)
