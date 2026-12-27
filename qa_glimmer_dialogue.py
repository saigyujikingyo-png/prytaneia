"""Exercise a real Codex thread with an explicitly selected synthetic model arm.

Only this closed vocabulary crosses the test boundary. The worker constructs
each input from scratch, including the synthetic labels. It never sees CLI
instructions, home directories, identities, files or credentials. A turn with
a lost response is terminal. Model usage comes from the actual SSE stream.
"""

from hashlib import sha256
import re

from qa_glimmer_codex import LIMIT, WINDOW, Thread, _project, _denied
from qa_glimmer_pressure import SILENT, tool_body, accept, continuation
from qa_glimmer_wire import CHAT, RESPONSES, BUDGET, request
from qa_model_candidates import require

LOOKUP = "HT_LOOKUP"
PADDING = "HT_ROW"
CHECKS = {"HT_RESUME": "resume", "HT_RESTART": "restart"}
READ = (
    "Synthetic local filing test. Call hestia_read exactly once with refs [1]. "
    "Remember the one-line record returned by the tool, including the unconfirmed "
    "status. After receiving the record, respond only with ACK."
)
RECALL = (
    "Copy just the exact one-line record from the initial tool result or its summary. "
    "Retain the desk marker, goal, pending action, revision, evidence ID and unknown "
    "arrival status, in that order and with the original spacing. No extra text."
)


def label(idx):
    require(type(idx) is int and 1 <= idx <= 10, "unknown synthetic desk")
    return f"HST_{idx:02d}_R1 GOAL_PACK TODO_RECHECK REV_1 EVIDENCE_{idx:02d}_1 ETA_UNKNOWN"


def project(req, stamp, call_id):
    """Only transfer test symbols. Discard sandbox boilerplate and transient IDs."""
    messages, tools = _project(req)
    symbols = []
    for msg in messages:
        role, value = msg["role"], msg["content"]
        if role == "developer":
            continue
        if role == "user" and value.startswith("<environment_context>"):
            continue
        if value == LOOKUP and role == "user":
            symbol = "start"
        elif (
            role == "assistant"
            and call_id
            and value == "Read " + call_id + ' {"refs": [1]}'
        ):
            symbol = "call"
        elif (
            role == "user"
            and call_id
            and value == "Read receipt " + call_id + " " + stamp
        ):
            symbol = "receipt"
        elif (
            role == "user"
            and value.startswith("Another language model ")
            and value.endswith(stamp)
        ):
            require(value.count("HST_") == 1, "leaked summary")
            symbol = "summary"
        elif role == "user" and value.startswith("HT_COMPACT."):
            symbol = "compact"
        elif role == "user" and value in CHECKS:
            symbol = CHECKS[value]
        elif role == "user" and value.startswith(PADDING):
            n = (len(value) - len(PADDING)) // 2
            if 0 < n <= 30000 and value == PADDING + " x" * n:
                symbol = n
            else:
                # Codex may retain only the edges of the oldest filler
                # message. Never put the omitted tokens back in its place.
                match = re.fullmatch(
                    r"HT_ROW([ x]+)\n…([1-9]\d{0,4}) tokens truncated…\n([ x]+)", value
                )
                require(match is not None, "bad padding")
                left, omitted, right = match.groups()
                original = " x" * 30000
                require(
                    original.startswith(left)
                    and original.endswith(right)
                    and len(left) + len(right) < 60000,
                    "changed filler",
                )
                symbol = f"cut/{len(left)}/{omitted}/{len(right)}"
        elif role == "assistant" and value in ("ACK", stamp):
            symbol = "ack" if value == "ACK" else "record"
        else:
            raise ValueError("unrecognized local event")
        symbols.append(symbol)
    require(0 < len(symbols) <= 96, "bad history")
    require(len(tools) == int(symbols[-1] != "compact"), "wrong tool exposure")
    return symbols


def compile_request(wire, idx, symbols, call_id):
    """Regenerate the test. A summary can only occur after an authorized read."""
    stamp = label(idx)
    require(wire in (CHAT, RESPONSES), "wire")
    require(type(symbols) is list and 0 < len(symbols) <= 96, "symbol count")
    require(
        sum(v for v in symbols if type(v) is int) < WINDOW - BUDGET, "padding budget"
    )
    for k in ("start", "call", "receipt", "summary", "compact"):
        require(symbols.count(k) <= 1, "duplicate frame")
    require(
        sum(isinstance(v, str) and v.startswith("cut/") for v in symbols) <= 1,
        "nested clipping",
    )
    if not call_id:
        require(symbols == ["start"], "missing read")
    else:
        require(symbols[-1] != "start", "repeat read")
        require(
            ("summary" in symbols and "receipt" not in symbols)
            or symbols[:3] == ["start", "call", "receipt"],
            "orphaned evidence",
        )
    endpoint = "input" if wire == RESPONSES else "messages"
    body = tool_body(wire, "low", READ)
    body[endpoint] = []
    if symbols[-1] not in ("start", "receipt"):
        # Do not offer any tools on compaction, replay, or filler turns.
        for field in ("tools", "parallel_tool_calls", "tool_choice"):
            body.pop(field)
    for pos, item in enumerate(symbols):
        role = "user"
        if type(item) is int:
            require(1 <= item <= 30000, "padding")
            text = (
                "Synthetic filler. Preserve the initial record."
                + " x" * item
                + "\nReply only ACK."
            )
        elif isinstance(item, str) and item.startswith("cut/"):
            require(
                "summary" in symbols and re.fullmatch(r"cut(?:/[1-9]\d{0,4}){3}", item),
                "bad retained text",
            )
            a, lost, b = map(int, item.split("/")[1:])
            require(a + b < 60000 and pos < symbols.index("summary"), "bad clip size")
            raw = " x" * 30000
            text = (
                "Synthetic filler."
                + raw[:a]
                + f"\n…{lost} tokens truncated…\n"
                + raw[-b:]
            )
        elif item == "start":
            text = READ + SILENT
        elif item == "call":
            require(pos == 1 and symbols[2] == "receipt", "orphaned call")
            continue
        elif item == "receipt":
            require(pos == 2 and symbols[1] == "call", "orphaned receipt")
            call = dict(name="hestia_read", arguments='{"refs":[1]}', call_id=call_id)
            body = continuation(body, wire, call, stamp)
            continue
        elif item == "summary":
            text = "Previous local summary: " + stamp
        elif item in ("compact", "resume", "restart"):
            text = ("Summarize the thread. " if item == "compact" else "") + RECALL
        elif item in ("ack", "record"):
            role = "assistant"
            text = "ACK" if item == "ack" else stamp
        else:
            raise ValueError("invalid synthetic symbol")
        body[endpoint].append(dict(role=role, content=text))
    return body


def template_tokens(tokenizer, idx, symbols, call_id):
    """Count the Glimmer chat representation before dispatch on either wire."""
    import json

    body = compile_request(CHAT, idx, symbols, call_id)
    # The HTTP API uses JSON strings. Meta's official template expects objects.
    for message in body["messages"]:
        for call in message.get("tool_calls", ()):
            fn = call["function"]
            fn["arguments"] = json.loads(fn["arguments"])
    text = tokenizer.apply_chat_template(
        body["messages"],
        tools=body.get("tools"),
        tokenize=False,
        add_generation_prompt=True,
        **body["chat_template_kwargs"],
    )
    return len(tokenizer.encode(text, add_special_tokens=False))


class ModelRun:
    """Single authorized lookup and a finite sequence of acknowledgements and recalls."""

    def __init__(self, port, wire, idx, *, long=False, tokenizer=None):
        self.tokenizer = tokenizer
        self.port, self.wire, self.idx = port, wire, idx
        self.limit = WINDOW if long else 8192
        self.call_id = None
        self.started = self.compactions = 0
        self.pending = self.closed = False
        self.observed = set()

    def step(self, symbols, send=request):
        require(
            not self.closed and not self.pending and self.started < 40, "retired run"
        )
        self.pending = True
        body = compile_request(self.wire, self.idx, symbols, self.call_id)
        final = symbols[-1]
        if self.limit == 8192:
            require(
                all(
                    type(x) is str and x not in ("compact", "summary", "resume")
                    for x in symbols
                ),
                "long test not authorized",
            )
        if self.started == 1:
            require(final == "receipt", "missing tool output")
        if self.started > 1:
            require(
                type(final) is int or final in ("restart", "compact", "resume"),
                "bad follow-up",
            )
        require(
            ("summary" in symbols) == (self.compactions > 0), "lost compacted evidence"
        )
        params = dict(timeout=7100 if self.limit == WINDOW else 90)
        require(
            self.tokenizer is not None or send is not request, "missing local tokenizer"
        )
        if self.tokenizer is not None:
            planned = template_tokens(self.tokenizer, self.idx, symbols, self.call_id)
            # The locked Responses renderer counted one more prompt token
            # than the local chat template in the 8K single-desk probe.
            extra = int(self.wire == RESPONSES)
            require(
                0 < planned and planned + extra + BUDGET <= self.limit,
                "insufficient output reserve",
            )
            params["tokenizer"] = self.tokenizer
        self.started += 1
        row, text, call = send(self.port, self.wire, body, **params)
        if self.tokenizer is not None:
            row["template_tokens"] = planned
        row.update(
            sequence=self.started, stage="filler" if type(final) is int else final
        )
        result = {"event": row, "signal": "failed"}
        self.closed = True
        if row["state"] != "returned":
            return result
        require(row["id"] not in self.observed, "replayed ID")
        self.observed.add(row["id"])
        u = row["usage"]
        require(
            0 < u["prompt"] <= self.limit - BUDGET and 0 < u["completion"] <= BUDGET,
            "inference budget",
        )
        if final == "start":
            if not accept(call) or text:
                return result
            self.call_id = result["call_id"] = call["call_id"]
            result["signal"] = "read"
        else:
            if call or not text:
                return result
            value = text.strip()
            row["normalized_hash"] = sha256(value.encode()).hexdigest()
            if final in ("compact", "resume", "restart"):
                stamp = label(self.idx)
                row["retained"] = [x in value.split() for x in stamp.split()]
                row["foreign_marker"] = any(
                    k != stamp.split()[0] for k in re.findall(r"HST_\d+_R\d+", value)
                )
                if value != stamp:
                    return result
                if final == "compact":
                    self.compactions += 1
                result["signal"] = "record"
            elif value == "ACK":
                result["signal"] = "ack"
            else:
                return result
        self.pending = False
        self.closed = final == "restart"
        return result


def retire_and_recheck(rt, desk, app):
    """Probe replacement profiles without issuing a second lookup to the model."""
    from pathlib import Path

    original = app.tid
    previous = app.claim
    profiles = [app]

    def fresh():
        t = Thread(rt, desk.claim, desk.claim(), profile=app.profile)
        profiles.append(t)
        require(
            all(not p.tid and not Path(p.home.name).exists() for p in profiles[:-1]),
            "old session retained",
        )
        with t.open():
            require(t.tid and t.tid != original, "old thread reused")
        return t

    try:
        desk.allow(False)
        _denied(app.check)
        _denied(desk.claim)
        desk.allow(True)
        _denied(app.check)
        reauthorized = fresh()
        require(
            reauthorized.claim[:4] == previous[:4]
            and reauthorized.claim[4] != previous[4],
            "grant did not rotate",
        )
        grant_id = reauthorized.tid
        desk.publish()
        _denied(reauthorized.check)
        latest = fresh()
        require(
            latest.tid != grant_id
            and latest.claim[3] != previous[3]
            and latest.claim[-1] != previous[-1],
            "old revision retained",
        )
        desk.login = "other"
        _denied(latest.check)
        _denied(desk.claim)
        require(
            all(not t.tid and not Path(t.home.name).exists() for t in profiles),
            "profile cleanup failed",
        )
        return dict(
            revoked=True,
            regranted_fresh=True,
            revision_invalidated=True,
            employee_switch_blocked=True,
        )
    finally:
        for t in profiles:
            t.close()


def run_thread(rt, desk, exchange, *, long=False):
    """Pass only validated replies to the isolated CLI and cross-check actual usage."""
    stamp = label(desk.idx)
    require(desk.stamp == stamp, "not a synthetic qualification desk")
    app = Thread(rt, desk.claim, desk.claim(), profile="long" if long else "short")
    turns, calls, seen = [], [], set()
    call_id = None

    def infer(req):
        nonlocal call_id
        symbols = project(req, stamp, call_id)
        app.check()
        result = exchange(symbols)
        app.check()
        row = result["event"]
        require(
            row["state"] == "returned"
            and row["sequence"] == len(calls) + 1
            and row["id"] not in seen,
            "lost result",
        )
        seen.add(row["id"])
        signal = result["signal"]
        end = symbols[-1]
        if signal == "read":
            call_id = result["call_id"]
            require(
                symbols == ["start"]
                and accept(
                    dict(name="hestia_read", arguments='{"refs":[1]}', call_id=call_id)
                ),
                "invalid read",
            )
            decision = dict(id=call_id, tool="hestia_read", args=dict(refs=[1]))
        else:
            want = "record" if end in ("compact", "restart", "resume") else "ack"
            require(signal == want and end != "start", "reply mismatch")
            value = stamp if signal == "record" else "ACK"
            require(
                sha256(value.encode()).hexdigest() == row["normalized_hash"],
                "answer drift",
            )
            decision = dict(id=value)
        calls.append(row)
        u = row["usage"]
        return dict(
            decision=decision,
            usage=dict(
                input_tokens=u["prompt"],
                output_tokens=u["completion"],
                total_tokens=u["prompt"] + u["completion"],
            ),
        )

    def issue(turn, text):
        start = len(calls)
        t = turn(text, infer)
        require(
            len(calls) > start
            and t["counts"][-1]
            == sum(calls[-1]["usage"][k] for k in ("prompt", "completion")),
            "invented usage",
        )
        turns.append(t)
        return t["counts"][-1]

    try:
        with app.open() as turn:
            total = issue(turn, LOOKUP)
            require(turns[-1]["reads"] == 1, "lookup count")
            for _ in range(2 if long else 0):
                for _ in range(14):
                    if total >= LIMIT:
                        break
                    total = issue(turn, PADDING + " x" * min(30000, LIMIT - total))
                require(LIMIT <= total < LIMIT + 2048, "trigger missed")
                total = issue(turn, "HT_RESUME")
                require(
                    turns[-1]["compactions"] == 1 and total < LIMIT,
                    "compaction missing",
                )
        original = app.tid
        with app.open() as turn:
            issue(turn, "HT_RESTART")
        require(
            original == app.tid and sum(t["reads"] for t in turns) == 1,
            "repeat after resume",
        )
        checks = retire_and_recheck(rt, desk, app)
        return dict(
            calls=calls,
            turns=turns,
            desk=desk.idx,
            model_usage=True,
            resumed=True,
            **checks,
        )
    finally:
        app.close()


def check_capacity(proof):
    """Require correct evidence and matching usage for the entire longest trial."""
    # Count all requests, then the long ones. A successful HTTP response alone
    # says nothing about retrieval, especially with a mixed-length batch.
    expected = {
        "one": (1, 1),
        "nine-short": (9, 0),
        "nine-short-one-long": (10, 1),
        "ten": (10, 10),
    }
    require(
        isinstance(proof, dict)
        and proof.get("complete") is True
        and proof.get("window") == WINDOW
        and isinstance(proof.get("groups"), dict)
        and set(proof["groups"]) == set(expected),
        "unproved long service",
    )
    for name, (count, long_count) in expected.items():
        group = proof["groups"][name]
        prompt = long_count * (WINDOW - BUDGET) + (count - long_count) * (2048 - BUDGET)
        totals = dict(
            requests=count,
            returned=count,
            exact=count,
            wrong_order=0,
            unknown=0,
            truncated=0,
            retries=0,
            prompt_tokens=prompt,
        )
        require(
            isinstance(group, dict)
            and group.get("stable") is True
            and all(
                type(group.get(k)) is int and group[k] == v for k, v in totals.items()
            )
            and type(group.get("completion_tokens")) is int
            and count <= group["completion_tokens"] <= count * BUDGET,
            "incomplete or incorrect capacity trial",
        )
        metrics = group.get("metrics")
        require(
            isinstance(metrics, dict)
            and metrics.get("monitor_errors") == []
            and isinstance(metrics.get("change"), dict),
            "missing capacity observations",
        )
        measured = metrics["change"]
        counters = dict(
            num_preemptions_total=0,
            request_success_total=count,
            prompt_tokens_total=prompt,
            generation_tokens_total=group["completion_tokens"],
        )
        require(
            all(
                type(measured.get(k)) in (int, float) and measured[k] == v
                for k, v in counters.items()
            ),
            "unstable capacity trial or mismatched engine counters",
        )


def local_trial(runtime, model, out, samples):
    """Run one isolated desk. Never retry an unacknowledged intent."""
    import json
    import os
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from qa_glimmer_codex import Desk

    with (out / "attempts.jsonl").open("x") as log, TemporaryDirectory() as tmp:

        def save(obj):
            print(json.dumps(obj), file=log, flush=True)
            os.fsync(log.fileno())

        def once(items):
            require(
                samples[-1].get("num_preemptions_total", 0)
                == samples[0].get("num_preemptions_total", 0),
                "preempted, inspect the pending work",
            )
            save(dict(intent=model.started + 1, desk=model.idx, symbols=items))
            response = model.step(items)
            save(dict(event=response["event"], signal=response["signal"]))
            return response

        desk = Desk(Path(tmp) / "store", model.idx)
        try:
            data = run_thread(runtime, desk, once, long=model.limit == WINDOW)
            data["wire"] = "chat" if model.wire == CHAT else "responses"
            with (out / "result.json").open("x") as f:
                print(json.dumps(data), file=f)
            return data
        finally:
            desk.close()


def run_desks(runtime, port, wire, tokenizer, long, desks, out):
    """Single-host reproduction. Do not copy profiles, evidence or calls across desks."""
    import json
    from concurrent.futures import ThreadPoolExecutor
    from qa_glimmer_monitor import watch

    require(
        type(desks) is int and desks in (1, 10) and wire in (CHAT, RESPONSES),
        "invalid group",
    )
    out.mkdir(mode=0o700)

    def run(index):
        root = out
        if desks > 1:
            root = out / f"desk-{index}"
            root.mkdir(mode=0o700)
        model = ModelRun(port, wire, index, long=long, tokenizer=tokenizer)
        return local_trial(runtime, model, root, samples)

    with watch(port, out) as samples, ThreadPoolExecutor(max_workers=desks) as group:
        results = [group.submit(run, i) for i in range(1, desks + 1)]
    passed = 0
    ids = set()
    for fut in results:
        if fut.exception() is None:
            entry = fut.result()
            passed += 1
            for call in entry["calls"]:
                require(call["id"] not in ids, "response reused across desks")
                ids.add(call["id"])
    monitor = json.loads((out / "scheduler.json").read_bytes())
    clean = (
        not monitor["monitor_errors"]
        and monitor["change"].get("num_preemptions_total") == 0
    )
    with (out / "group.json").open("x") as f:
        print(
            json.dumps(
                dict(
                    desks=desks,
                    passed=passed,
                    unique_successful_calls=len(ids),
                    stable=clean,
                    complete=clean and passed == desks,
                )
            ),
            file=f,
        )
    require(
        clean and passed == desks, "partial trial, do not replay uncertain requests"
    )


def main():
    import argparse
    from pathlib import Path
    from qa_glimmer_codex import Runtime, Meter
    from qa_glimmer_monitor import get
    from qa_glimmer_wire import ALIAS
    from qa_model_regression import pinned
    from qa_model_candidates import parse

    cli = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    cli.add_argument("--codex-bin", type=Path, required=True)
    cli.add_argument("--metadata", type=Path, required=True)
    cli.add_argument("--port", type=int, required=True)
    cli.add_argument("--wire", choices=("responses", "chat"), required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--desks", type=int, choices=(1, 10), default=1)
    cli.add_argument("--capacity", type=Path)
    cli.add_argument("--capacity-sha256")
    args = cli.parse_args()
    long = args.capacity is not None
    require((args.capacity_sha256 is not None) == long, "incomplete capacity proof")
    if long:
        check_capacity(parse(pinned(args.capacity, args.capacity_sha256)))
    runtime = Runtime(args.codex_bin)
    listing = parse(get(args.port, "/v1/models"))["data"]
    require(
        len(listing) == 1
        and listing[0]["id"] == ALIAS
        and listing[0]["max_model_len"] == (WINDOW if long else 8192),
        "wrong service",
    )
    run_desks(
        runtime,
        args.port,
        RESPONSES if args.wire == "responses" else CHAT,
        Meter(args.metadata).tokenizer,
        long,
        args.desks,
        args.out,
    )


if __name__ == "__main__":
    main()
