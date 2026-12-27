"""Validate a short, pre-registered synthetic Responses exchange before CLI delivery.

No live employee path imports this module. A whole event stream is buffered
before a tool is eligible. Internal annotations can never authorize reads.
"""

from base64 import b64decode
from hashlib import sha256
import json
import re

from qa_glimmer_pressure import accept
from qa_glimmer_wire import ALIAS, BUDGET, RESPONSES, Stream, parse
from qa_model_candidates import require


def _events(data):
    require(type(data) is str and 1 <= len(data) <= 349528, "wire length")
    raw = b64decode(data, validate=True)
    require(1 <= len(raw) <= 262144, "wire cap")
    raw = raw.replace(b"\r\n", b"\n")
    require(b"\r" not in raw and raw.endswith(b"\n\n"), "partial frame")
    for frame in raw.split(b"\n\n")[:-1]:
        rows = frame.split(b"\n")
        require(all(0 < len(row) <= 65536 for row in rows), "field length")
        require(len(rows) in (1, 2) and rows[-1].startswith(b"data:"), "frame encoding")
        line = rows[-1][5:].strip()
        event = parse(line)
        kind = event["type"]
        if len(rows) == 2:
            require(
                rows[0].startswith(b"event:")
                and rows[0][6:].strip() == kind.encode("ascii"),
                "event name mismatch",
            )
        yield line, event


def _fingerprint(item):
    # Only an in-memory digest of the evaluated item may survive into the
    # next synthetic request. Never retain it in a receipt or re-send text.
    require(item.get("encrypted_content") is None, "unexpected encrypted context")
    obj = {key: item.get(key) for key in ("id", "type", "content", "summary")}
    return sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).digest()


def without_echo(req, known):
    items = req["input"]
    others = [(i, x) for i, x in enumerate(items) if x.get("type") == "reasoning"]
    if not others:
        return req
    require(len(others) == 1 and len(items) >= 3, "unexpected annotation count")
    i, item = others[0]
    require(
        set(item) <= {"id", "type", "summary", "content", "encrypted_content"}
        and i == len(items) - 3
        and items[-2].get("type") == "function_call"
        and items[-1].get("type") == "function_call_output"
        and known.get(item.get("id")) == _fingerprint(item),
        "unbound context annotation",
    )
    return dict(req, input=items[:i] + items[i + 1 :])


def annotations(encoded, decision):
    """Keep transient item IDs and digests for just the next synthetic request."""
    parsed = Stream(RESPONSES, ALIAS, BUDGET)
    ids = {}
    end = []
    active = None
    for n, (line, event) in enumerate(_events(encoded), 1):
        parsed.feed(line, n)
        kind = event["type"]
        if kind == "response.output_item.added":
            item = event["item"]
            require(active is None and len(end) < 2, "extra item")
            require(
                type(item.get("id")) is str
                and item["id"] not in ids
                and re.fullmatch(r"[-a-zA-Z0-9_.]{1,192}", item["id"]),
                "item identifier",
            )
            active = (item["type"], item["id"])
            if item["type"] == "reasoning":
                require(not end and not ids, "unexpected annotation")
                ids[item["id"]] = None
        elif kind == "response.output_item.done":
            item = event["item"]
            require(active == (item["type"], item.get("id")), "changed response item")
            if item["type"] == "reasoning":
                ids[item["id"]] = _fingerprint(item)
            end.append(active)
            active = None
        elif kind == "response.completed":
            if ids:
                require(end and event["response"]["output"], "missing annotated output")
                require(
                    ids[end[0][1]] == _fingerprint(event["response"]["output"][0]),
                    "changed annotation",
                )
            require(
                end
                and not active
                and end
                == [
                    (item["type"], item.get("id"))
                    for item in event["response"]["output"]
                ],
                "response item mismatch",
            )
        else:
            require(
                kind
                in {
                    "response.created",
                    "response.in_progress",
                    "response.reasoning_text.delta",
                    "response.reasoning_text.done",
                    "response.reasoning_part.added",
                    "response.reasoning_part.done",
                    "response.reasoning_summary_part.added",
                    "response.reasoning_summary_part.done",
                    "response.reasoning_summary_text.delta",
                    "response.reasoning_summary_text.done",
                    "response.content_part.added",
                    "response.content_part.done",
                    "response.output_text.delta",
                    "response.output_text.done",
                    "response.function_call_arguments.delta",
                    "response.function_call_arguments.done",
                },
                "unexpected native frame",
            )
    info = parsed.result()
    require(
        sum(info["usage"][k] for k in ("prompt", "completion")) <= 8192, "native window"
    )
    if "tool" in decision:
        require(
            parsed.stop == "tool_calls"
            and parsed.call_done
            and not parsed.text
            and accept(parsed.call)
            and decision
            == dict(id=parsed.call["call_id"], tool="hestia_read", args=dict(refs=[1]))
            and type(decision["args"]["refs"][0]) is int,
            "wrong native tool",
        )
    else:
        require(
            decision == dict(id="ACK")
            and parsed.stop == "stop"
            and parsed.text == "ACK",
            "wrong native response",
        )
    return ids


def consume(ids, item):
    require(
        set(item)
        <= {"type", "id", "summary", "content", "startedAtMs", "completedAtMs"}
        and item.get("type") == "reasoning"
        and item.get("id") in ids
        and all(
            type(item.get(k)) is list and all(type(v) is str for v in item[k])
            for k in ("summary", "content")
        ),
        "unbound annotation",
    )
    ids.remove(item["id"])


# SHA-256 after removing per-process metadata and binding the date and
# tool invocation to fixture constants. The CLI cannot add tools, users,
# files, text or model parameters even if its local configuration changes.
_PACKET = (
    "0597981be6916bacfa1138233d03852944085e3ea1f48b55a3ff9a3d2e275240",
    "9c74d25af668989ca2b66c4fc9e0e0e9b852a26e0a5012b91dc2a3327da48024",
)


def _bind_receipt(call, receipt, call_id):
    # Codex 0.171.0 echoes the provider's optional completion status.
    # Remove only this redundant assertion on a verified, paired read.
    require(
        call.get("type") == "function_call"
        and receipt.get("type") == "function_call_output"
        and call.get("status", "completed") == "completed"
        and accept({k: call.get(k) for k in ("arguments", "name", "call_id")})
        and call["call_id"] == receipt.get("call_id") == call_id,
        "fixture call changed",
    )
    call.pop("status", None)
    call["arguments"] = '{"refs":[1]}'
    call["call_id"] = receipt["call_id"] = "call_synthetic_bound"


def fixture_packet(frame, call_id=None):
    from central import encode
    from qa_glimmer_codex import _project

    _project(frame)
    data = json.loads(encode(frame))
    for key in ("client_metadata", "prompt_cache_key"):
        data.pop(key, None)
    rows = data["input"]
    require(len(rows) == (6 if call_id else 4), "fixture size")
    for row in rows:
        row.pop("id", None)
    env = rows[2]["content"][0]
    env["text"] = re.sub(
        r"<current_date>[0-9]{4}-[0-9]{2}-[0-9]{2}</current_date>",
        "<current_date>2026-12-26</current_date>",
        env["text"],
    )
    if call_id is not None:
        call, receipt = rows[4:]
        _bind_receipt(call, receipt, call_id)
    require(
        sha256(encode(data).encode()).hexdigest() == _PACKET[int(call_id is not None)],
        "fixture drift",
    )
    if call_id is not None:
        call["call_id"] = receipt["call_id"] = call_id
    return dict(data, temperature=0, max_output_tokens=BUDGET)


def run(runtime, port, out, *, send=None):
    """Bounded same-host reproduction. Persist timings and digests, never the SSE."""
    from base64 import b64encode
    from tempfile import TemporaryDirectory
    from pathlib import Path
    from central import encode
    from qa_glimmer_codex import Desk, Thread
    from qa_glimmer_dialogue import READ, label
    from qa_glimmer_pressure import SILENT
    from qa_glimmer_wire import request

    if send is None:
        send = request
    call_id = None
    counts = []

    def write(name, row):
        with (out / name).open("x", encoding="utf-8") as f:
            print(encode(row), file=f)

    def exchange(frame):
        nonlocal call_id
        seq = len(counts) + 1
        require(seq <= 2, "additional model request")
        body = fixture_packet(frame, call_id)
        write(
            f"intent-{seq}.json",
            dict(index=seq, sha256=sha256(encode(body).encode()).hexdigest()),
        )
        buf = bytearray()
        app.check()
        row, answer, tool = send(port, RESPONSES, body, timeout=90, _capture=buf)
        write(f"receipt-{seq}.json", dict(row, sse_sha256=sha256(buf).hexdigest()))
        app.check()
        require(row["state"] == "returned", "unverified completion")
        counts.append(row["usage"]["prompt"] + row["usage"]["completion"])
        if seq == 1:
            require(accept(tool) and not answer, "invalid read")
            call_id = tool["call_id"]
            decision = dict(id=call_id, tool="hestia_read", args={"refs": [1]})
        else:
            require(not tool and answer == "ACK", "invalid acknowledgement")
            decision = dict(id="ACK")
        return dict(decision=decision, native=b64encode(buf).decode("ascii"))

    with TemporaryDirectory() as tmp:
        desk = Desk(Path(tmp) / "synthetic", 1)
        try:
            require(desk.stamp == label(1), "not the synthetic office")
            app = Thread(runtime, desk.claim, desk.claim(), profile="native")
            try:
                with app.open() as turn:
                    result = turn(READ + SILENT, exchange)
                    require(
                        result["reads"] == 1
                        and len(counts) == 2
                        and result["counts"] == counts,
                        "unconfirmed receipt",
                    )
            finally:
                app.close()
        finally:
            desk.close()
    write(
        "result.json",
        dict(native_sse=True, sanitized_requests=True, usage=counts, receipt=result),
    )


def main():
    import argparse
    import os
    from pathlib import Path
    from qa_glimmer_codex import Runtime
    from qa_glimmer_monitor import get, watch

    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--codex-bin", type=Path, required=True)
    cli.add_argument("--port", type=int, required=True)
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    os.umask(0o077)
    args.out.mkdir(mode=0o700)
    rt = Runtime(args.codex_bin)
    listing = parse(get(args.port, "/v1/models"))["data"]
    require(
        len(listing) == 1
        and listing[0]["id"] == ALIAS
        and listing[0]["max_model_len"] == 8192,
        "wrong service",
    )
    with watch(args.port, args.out):
        run(rt, args.port, args.out)
    info = parse((args.out / "scheduler.json").read_bytes())
    require(
        not info["monitor_errors"] and info["change"]["num_preemptions_total"] == 0,
        "incomplete monitoring",
    )


if __name__ == "__main__":
    main()
