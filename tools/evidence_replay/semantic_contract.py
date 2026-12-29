"""Wire contract for a synthetic experiment. No transport, tools, labels or business imports.

The grader freezes the complete request stream. A trusted host validates that
stream against its independently supplied digest before dispatching anything.
Only the bytes returned by payload() may cross the inference boundary.
"""

from hashlib import sha256
from hmac import compare_digest
import json


MODEL = "meta-models/Muse-Glimmer-1.5-30B-NVFP4@10be8b0abc62ea899ac715f7d9ad29517b203604"
SYSTEM_SHA = "b8139001d4def2306b30e9c69cfada526e89c2e20d15b2079d416c62059c00c5"
SEEDS = (37, 3, 43)
COUNT = 122
SCHEMA = {"decision": {"type": "integer", "enum": [0, 1, 2, 3]}}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def digest(raw):
    return sha256(raw).hexdigest()


def _unique(pairs):
    data = dict(pairs)
    require(len(data) == len(pairs), "duplicate key")
    return data


def _finite(number):
    raise ValueError("non-finite constant")


def strict(raw):
    if type(raw) is bytes:
        raw = raw.decode("utf-8", errors="strict")
    require(type(raw) is str and 0 < len(raw) <= 65_536, "invalid JSON size")
    value = json.loads(raw, object_pairs_hook=_unique, parse_constant=_finite)
    encode(value)  # Also rejects float overflow and unmatched Unicode surrogates.
    return value


def exact(data, *fields):
    require(type(data) is dict and set(data) == set(fields), "unexpected fields")


def _text(value):
    return type(value) is str and 0 < len(value) <= 4096


def _check_view(data):
    exact(data, "question", "view")
    require(_text(data["question"]), "missing question")
    view = data["view"]
    require(type(view) is dict and set(view) in ({"untrusted"}, {"untrusted", "index"}), "view")
    entries = view["untrusted"]
    require(type(entries) is list and 0 < len(entries) <= 256, "cells")
    cells = {}
    for entry in entries:
        exact(entry, "at", "text")
        at, text = entry["at"], entry["text"]
        require(_text(at) and at not in cells, "duplicate or missing location")
        require(type(text) is str and len(text) <= 4096, "cell text")
        cells[at] = text
    if "index" not in view:
        return
    index = view["index"]
    exact(index, "target", "rows", "clauses")
    require(_text(index["target"]) and type(index["rows"]) is dict, "index")
    require(type(index["clauses"]) is list, "clauses")
    for key, row in index["rows"].items():
        require(_text(key) and key.isascii() and key.isdecimal() and type(row) is list, "row")
        for item in row:
            exact(item, "header", "label", "cell", "value", "empty")
            for at, text in (("header", "label"), ("cell", "value")):
                require(_text(item[at]) and item[at] in cells and cells[item[at]] == item[text], "row drift")
            require(item["empty"] is (item["value"] == ""), "empty flag")
    for clause in index["clauses"]:
        exact(clause, "at", "parts")
        at, parts = clause["at"], clause["parts"]
        require(_text(at) and at in cells and type(parts) is list, "clause")
        require(all(_text(x) for x in parts) and "".join(parts) == cells[at], "clause drift")


def payload(request):
    """Match the original constrained chat template exactly, bound to semantic."""
    require(type(request) is list and len(request) == 6, "arity")
    name, system, data, schema, limit, effort = request
    require(name == "semantic" and _text(system) and digest(system.encode()) == SYSTEM_SHA, "task")
    require(encode(schema) == encode(SCHEMA), "enum")
    require(type(limit) is int and limit == 24 and effort == "low", "profile")
    _check_view(data)
    return encode({
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": encode(data).decode()},
            {"role": "assistant", "content": ""},
        ],
        "add_generation_prompt": False,
        "continue_final_message": True,
        "chat_template_kwargs": {"reasoning_effort": effort, "current_date": ""},
        "skip_special_tokens": False,
        "max_completion_tokens": limit,
        "temperature": 0.0,
        "stream": False,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": name,
                "strict": True,
                "schema": {
                    "type": "object", "properties": schema,
                    "additionalProperties": False, "required": ["decision"],
                },
            },
        },
    })


def preflight(raw, seed, trusted_digest):
    """Bind experiment, position and payload. The pin cannot come from a response."""
    require(type(seed) is int and seed in SEEDS, "unknown order")
    require(type(raw) is bytes and len(raw) <= 2**21 and raw.endswith(b"\n"), "file")
    require(type(trusted_digest) is str and compare_digest(digest(raw), trusted_digest), "input digest")
    records = raw[:-1].split(b"\n")
    require(len(records) == COUNT, "incomplete round")
    work = []
    for position, line in enumerate(records):
        item = strict(line)
        exact(item, "ticket", "request")
        req = item["request"]
        require(encode(item) == line, "non-canonical envelope")
        require(item["ticket"] == digest(encode([seed, position, req])), "ticket mismatch")
        work.append((item["ticket"], digest(encode(req)), digest(payload(req))))
    require(len({row[0] for row in work}) == len(work), "duplicate ticket")
    return work


def decode(raw):
    """Reject truncation, extra calls, ambiguous JSON and implicit fallback before grading."""
    require(type(raw) is bytes and 0 < len(raw) <= 65_536, "response size")
    body = strict(raw)
    require(type(body) is dict and body.get("model") == MODEL and not body.get("error"), "model")
    choices = body.get("choices")
    require(type(choices) is list and len(choices) == 1, "choice count")
    out = choices[0]
    require(type(out) is dict and out.get("finish_reason") == "stop", "not a complete answer")
    require(type(out.get("index")) is int and out["index"] == 0, "choice index")
    msg = out.get("message")
    require(type(msg) is dict and msg.get("role") == "assistant", "wrong role")
    for source in (body, out, msg):
        for key in ("tool_calls", "function_call", "refusal", "reasoning", "reasoning_content",
                    "audio", "tool_call_id", "tool_result", "reasoning_details", "error"):
            require(source.get(key) in (None, "", []), "unexpected content channel")
    content = msg.get("content")
    require(_text(content) and len(content) <= 256, "invalid content")
    result = strict(content)
    exact(result, "decision")
    value = result["decision"]
    require(type(value) is int and value in range(4), "decision outside enum")
    usage = body.get("usage")
    require(type(usage) is dict, "missing usage")
    counts = [usage.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")]
    require(all(type(n) is int and n > 0 for n in counts), "token count")
    prompt, completion, total = counts
    require(prompt + completion == total <= 8192 and completion <= 24, "invalid budget")
    return value, prompt, completion
