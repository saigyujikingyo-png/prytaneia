"""Isolated synthetic Glimmer probes: long sequence capacity, tools and drafter."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import threading
import time

from office_models import GLIMMER
from qa_glimmer_engine import WINDOWS
from qa_glimmer_monitor import get, sample, watch
from qa_glimmer_wire import ALIAS, BUDGET, CHAT, RESPONSES, request
from qa_model_candidates import require


def _write(target, obj):
    with target.open("x") as out:
        print(json.dumps(obj, ensure_ascii=False, sort_keys=True), file=out)
        out.flush()
        os.fsync(out.fileno())


def plain(question):
    return dict(
        model=GLIMMER.served,
        stream=True,
        temperature=0,
        max_completion_tokens=BUDGET,
        stream_options=dict(include_usage=True),
        chat_template_kwargs=dict(current_date="", reasoning_effort="low"),
        skip_special_tokens=False,
        add_generation_prompt=False,
        continue_final_message=True,
        messages=[
            dict(
                role="system",
                content="Synthetic desk only. Follow the required answer format. Unconfirmed dates stay UNKNOWN.",
            ),
            dict(role="user", content=question),
            dict(role="assistant", content=""),
        ],
    )


def count(tok, body):
    text = tok.apply_chat_template(
        body["messages"],
        tokenize=False,
        add_generation_prompt=False,
        continue_final_message=True,
        **body["chat_template_kwargs"],
    )
    require(
        text.endswith("<|start|>assistant to=user<|message|>"), "final answer prefix"
    )
    return len(tok.encode(text, add_special_tokens=False))


def context(tok, window, serial):
    """Budget includes the actual template and 384 output tokens, not just padding."""
    require(
        window in (*WINDOWS, 2048) and type(serial) is int and 0 < serial < 10000,
        "bad synthetic case",
    )
    identifier = f"D{serial:04d}"
    a, b, c = [
        str(100000 + (serial * prime + i * 23551) % 890000)
        for i, prime in enumerate((8167, 9871, 9157))
    ]
    want = "|".join((identifier, a, b, c, "UNKNOWN"))
    fields = [
        f"Synthetic evidence for {identifier}. Read the first, middle and latest labels for this order only.\n"
        f"First label for {identifier} = {a}. Other order: OMIT-6399. Do not use audit placeholders.\n",
        f"\nCanceled record for {identifier} = 381450. Middle label for {identifier} = {b}.\n",
        f"\nA different order was shipped. This does not prove arrival. Latest label for {identifier} = {c}. Arrival unconfirmed.\n"
        "Reply with just five fields separated by | in this order: order ID, first label, middle label, latest label, arrival date or UNKNOWN. No spaces.",
    ]
    size = window - BUDGET
    body = plain("".join(fields))
    filler = size - count(tok, body)
    require(filler > 0, "cannot fit")
    left = filler // 2
    phrase = " audit pending row recorded next reference unchanged"
    width = len(tok.encode(phrase, add_special_tokens=False))

    def pad(n):
        return phrase * (n // width) + " x" * (n % width)

    for _ in range(4):
        candidate = plain(
            fields[0] + pad(left) + fields[1] + pad(filler - left) + fields[2]
        )
        actual = count(tok, candidate)
        if actual == size:
            return candidate, want, actual
        filler += size - actual
    raise ValueError("rendered length drift")


def copy_case(tok, serial):
    pairs = [
        f"S{serial:03d} {i:03d} {100000 + (serial * 937 + i * 14033) % 800000}"
        for i in range(12)
    ]
    text = "\n".join(pairs)
    body = plain(
        "Copy the following 12 synthetic labels exactly, including spaces and line breaks. Do not include a header or code fence.\n"
        + text
    )
    return body, text, count(tok, body)


def percentile(values):
    from math import ceil

    seq = sorted(v for v in values if v is not None)
    return {
        f"p{p}": seq[ceil(len(seq) * p / 100) - 1] if seq else None for p in (50, 95)
    }


def describe(rows):
    completed = [r for r in rows if r["state"] == "returned"]
    seconds = (
        max(r["start_ns"] + r["elapsed_ns"] for r in rows)
        - min(r["start_ns"] for r in rows)
    ) / 1e9
    return dict(
        requests=len(rows),
        returned=len(completed),
        exact=sum(r.get("exact", False) for r in rows),
        truncated=sum(r["state"] == "truncated" for r in rows),
        unknown=sum(r["state"] == "unknown" for r in rows),
        wrong_order=sum(r.get("wrong_order", False) for r in rows),
        seconds=seconds,
        first_frame_ns=percentile(r.get("first_ns") for r in completed),
        first_visible_ns=percentile(r.get("visible_ns") for r in completed),
        elapsed_ns=percentile(r["elapsed_ns"] for r in completed),
        retries=0,
        prompt_tokens=sum(r.get("usage", {}).get("prompt", 0) for r in rows),
        completion_tokens=sum(r.get("usage", {}).get("completion", 0) for r in rows),
        visible_reencoded_tokens=sum(
            r["retokenized"]["visible"] for r in rows if "retokenized" in r
        )
        if all("retokenized" in r for r in rows)
        else None,
        reasoning_tokens_reported=sum(r["usage"]["reasoning_reported"] for r in rows)
        if all(r.get("usage", {}).get("reasoning_reported") is not None for r in rows)
        else None,
        requests_s=len(completed) / seconds,
        completion_tokens_s=sum(r["usage"]["completion"] for r in completed) / seconds,
    )


def _anchor(samples, first):
    """Require a live long request before admitting a burst of short ones."""
    deadline = time.monotonic() + 30
    require(
        not samples[0]["num_requests_running"]
        and not samples[0]["num_requests_waiting"],
        "engine not idle",
    )
    while time.monotonic() < deadline:
        if first.done():
            raise ValueError("long request ended before the burst")
        latest = samples[-1]
        require(
            latest["num_requests_waiting"] + latest["num_requests_running"] <= 1,
            "unexpected concurrent request",
        )
        if latest["num_requests_running"] == 1 and latest["kv_cache_usage_perc"] > 0:
            return latest["t_ns"]
        time.sleep(0.02)
    raise TimeoutError("long request not observed")


def wave(port, out, cases, *, draft=False, tokenizer=None, long_first=False):
    out.mkdir(mode=0o700)
    _write(
        out / "intent.json",
        [
            dict(input=n, expected_sha256=sha256(w.encode()).hexdigest())
            for _, w, n in cases
        ],
    )
    if long_first:
        require(
            not draft
            and len(cases) == 10
            and cases[0][2] >= 32768 - BUDGET
            and all(case[2] == 2048 - BUDGET for case in cases[1:]),
            "expected one long request and nine shorts",
        )
    gate = threading.Barrier(len(cases) - int(long_first), timeout=15)

    def run(i, case):
        body, want, n = case
        if not long_first or i:
            gate.wait()
        row, answer, call = request(
            port, CHAT, body, timeout=7200 if n >= 128000 else 1800, tokenizer=tokenizer
        )
        row.update(
            i=i,
            tokens_planned=n,
            exact=call is None and answer is not None and answer.strip() == want,
        )
        if answer is not None and not draft:
            fields = answer.strip().split("|")
            expected = want.split("|")
            row.update(
                wrong_order=fields[0] != expected[0],
                facts=[
                    len(fields) > j and fields[j] == expected[j] for j in range(1, 5)
                ],
            )
        if "usage" in row:
            row["length_error"] = row["usage"]["prompt"] - n
        _write(out / f"row-{i}.json", row)
        return row

    with (
        watch(port, out) as samples,
        ThreadPoolExecutor(max_workers=len(cases)) as clients,
    ):
        futures = []
        for i, case in enumerate(cases):
            if long_first and i == 1:
                anchor = _anchor(samples, futures[0])
                _write(out / "burst.json", dict(running_ns=anchor))
            futures.append(clients.submit(run, i, case))
        rows = [f.result() for f in futures]
    metrics = json.loads((out / "scheduler.json").read_bytes())
    ids = [r["id"] for r in rows if "id" in r]
    require(len(set(ids)) == len(ids), "repeated response")
    result = describe(rows)
    result.update(
        metrics=metrics,
        stable=all(
            r["state"] == "returned" and r.get("length_error") == 0 for r in rows
        )
        and not metrics["monitor_errors"]
        and metrics["change"].get("num_preemptions_total") == 0,
    )
    if long_first:
        start = rows[0]["start_ns"]
        overlap = start < anchor and all(
            anchor < r["start_ns"] < start + rows[0]["elapsed_ns"] for r in rows[1:]
        )
        result.update(
            stable=result["stable"] and overlap,
            overlap=overlap,
            short=describe(rows[1:]),
        )
    _write(out / "summary.json", result)
    print(
        json.dumps(
            dict(
                wave=out.name,
                returned=result["returned"],
                exact=result["exact"],
                stable=result["stable"],
                observed=metrics["sampled_peak"],
            )
        ),
        flush=True,
    )
    return result


def capacity(port, out, tok, window):
    results = {}
    groups = [
        ("one", [window]),
        ("nine-short", [2048] * 9),
        ("nine-short-one-long", [window] + [2048] * 9),
        ("ten", [window] * 10),
    ]
    for i, (group, lengths) in enumerate(groups, 1):
        cases = [context(tok, size, 100 * i + idx) for idx, size in enumerate(lengths)]
        result = results[group] = wave(port, out / group, cases, tokenizer=tok)
        if group == "nine-short-one-long":
            short = [
                json.loads((out / group / f"row-{n}.json").read_text())
                for n in range(1, 10)
            ]
            result["short"] = describe(short)
        if not result["stable"]:
            break
    return dict(
        window=window,
        groups=results,
        complete=len(results) == 4 and all(r["stable"] for r in results.values()),
    )


def interleave(port, out, tok, window):
    """Matched controls and three independent bursts with one long request in flight."""
    require(window in WINDOWS and window >= 32768, "not a long window")
    groups = {}
    for n, (key, lengths) in enumerate(
        [
            ("one", [window]),
            ("nine-short", [2048] * 9),
            *((f"burst-{i}", [window] + [2048] * 9) for i in (1, 2, 3)),
        ]
    ):
        cases = [
            context(tok, size, 7000 + n * 10 + j) for j, size in enumerate(lengths)
        ]
        groups[key] = wave(port, out / key, cases, tokenizer=tok, long_first=n >= 2)
        if not groups[key]["stable"]:
            return dict(window=window, groups=groups, complete=False)
    return dict(window=window, groups=groups, complete=True)


def speculation(port, out, tok):
    groups = {}
    for n in [1, 10, 10, 10]:
        start = 1 + sum(x["requests"] for x in groups.values())
        key = f"copy-{start}"
        result = wave(
            port,
            out / key,
            [copy_case(tok, j) for j in range(start, start + n)],
            draft=True,
            tokenizer=tok,
        )
        groups[key] = result
        if not result["stable"]:
            break
    return dict(
        groups=groups,
        complete=len(groups) == 4 and all(r["stable"] for r in groups.values()),
    )


READ = dict(
    name="hestia_read",
    description="Read the approved synthetic document in this turn, by local index.",
    parameters=dict(
        type="object",
        properties={
            "refs": dict(
                type="array",
                items=dict(type="integer", enum=[1]),
                minItems=1,
                maxItems=1,
            )
        },
        additionalProperties=False,
        required=["refs"],
    ),
)


def tool_body(wire, effort, question):
    require(wire in (CHAT, RESPONSES) and effort in ("low", "medium"), "bad wire")
    fields = dict(
        model=ALIAS,
        stream=True,
        tool_choice="auto",
        temperature=0,
        parallel_tool_calls=False,
        chat_template_kwargs=dict(current_date="", reasoning_effort=effort),
    )
    if wire == RESPONSES:
        return dict(
            **fields,
            input=[dict(role="user", content=question)],
            store=False,
            max_output_tokens=BUDGET,
            reasoning=dict(effort=effort),
            tools=[dict(type="function", **READ)],
        )
    return dict(
        **fields,
        messages=[dict(role="user", content=question)],
        stream_options=dict(include_usage=True),
        max_completion_tokens=BUDGET,
        tools=[dict(type="function", function=READ)],
    )


def accept(call):
    import re
    from qa_glimmer_wire import parse

    if not isinstance(call, dict) or set(call) != {"name", "arguments", "call_id"}:
        return False
    if not isinstance(call["call_id"], str) or not re.fullmatch(
        r"[-a-zA-Z0-9_.]{1,160}", call["call_id"]
    ):
        return False
    if (
        call["name"] != "hestia_read"
        or type(call["arguments"]) is not str
        or len(call["arguments"]) > 1024
    ):
        return False
    try:
        value = parse(call["arguments"])
    except ValueError:
        return False
    return value == {"refs": [1]} and type(value["refs"][0]) is int


def continuation(body, wire, call, receipt):
    require(
        accept(call) and isinstance(receipt, str) and 0 < len(receipt.encode()) <= 4096,
        "unapproved receipt",
    )
    updated = dict(body)
    key = call["call_id"]
    if wire == RESPONSES:
        updated["input"] = [
            *body["input"],
            dict(type="function_call", **call),
            dict(type="function_call_output", call_id=key, output=receipt),
        ]
    elif wire == CHAT:
        fn = dict(name=call["name"], arguments=call["arguments"])
        updated["messages"] = [
            *body["messages"],
            dict(
                role="assistant",
                content="",
                tool_calls=[dict(type="function", id=key, function=fn)],
            ),
            dict(role="tool", tool_call_id=key, name=call["name"], content=receipt),
        ]
    else:
        raise ValueError("bad wire")
    return updated


# With Muse's default tool template even a perfectly valid call can be
# accompanied by a visible preamble. Ask for a single decision per response.
# Never drop extra output or relax Stream.result() to make a call pass.
SILENT = " No commentary. Call the tool directly. Only emit text after receiving the tool result."


def session(port, wire, effort, desk, send=request):
    question = (
        "Synthetic Hestia. First call hestia_read exactly once with refs [1]. "
        "Then output only the evidence code and the arrival status, separated by a literal |. "
        "If only dispatch or a quote expiry is confirmed, the arrival status must stay ETA_UNKNOWN."
    )
    intent = desk.claim()
    body = tool_body(wire, effort, question + SILENT)
    first, text, call = send(port, wire, body)
    record = dict(
        wire=wire, effort=effort, first=first, authorized_calls=0, exact=False
    )
    if first["state"] != "returned" or text or not accept(call):
        record.update(blocked="no valid read")
        return record
    require(desk.claim() == intent, "stale before read")
    value = desk.claim()[-1]
    post = continuation(body, wire, call, value)
    require(desk.claim() == intent, "stale before continuing")
    record.update(
        call_sha256=sha256(call["call_id"].encode()).hexdigest(), authorized_calls=1
    )
    second, answer, action = send(port, wire, post)
    require(desk.claim() == intent, "stale at completion")
    want = "|".join(value.split()[-2:])
    record.update(
        second=second,
        exact=second["state"] == "returned"
        and action is None
        and answer is not None
        and answer.strip() == want,
    )
    if action:
        record.update(blocked="second proposal")
    return record


def idle(port):
    limit = time.monotonic() + 12
    while time.monotonic() < limit:
        metrics = sample(port)
        if metrics["num_requests_running"] == metrics["num_requests_waiting"] == 0:
            return True
        time.sleep(0.1)
    return False


def tools(port, out, tokenizer=None):
    from functools import partial
    from tempfile import TemporaryDirectory
    from qa_glimmer_codex import Desk

    results = []
    for index, wire in enumerate((CHAT, RESPONSES)):
        name = "chat" if wire == CHAT else "responses"
        for n, effort in enumerate(("low", "medium")):
            with TemporaryDirectory() as root:
                desk = Desk(Path(root) / "store", index * 2 + n + 1)
                try:
                    case = out / f"{name}-{effort}"
                    case.mkdir(mode=0o700)
                    _write(case / "intent.json", dict(wire=wire, effort=effort))
                    with watch(port, case):
                        row = session(
                            port,
                            wire,
                            effort,
                            desk,
                            send=partial(request, tokenizer=tokenizer),
                        )
                    _write(case / "result.json", row)
                    results.append(row)
                finally:
                    desk.close()
    guards = []
    for wire in (CHAT, RESPONSES):
        for kind in ("invalid", "cancel", "timeout"):
            body = tool_body(
                wire,
                "low",
                "Test cancellation only. Repeat the word synthetic 300 times.",
            )
            if kind == "invalid":
                body["tool_choice"] = "nonexistent-choice"
            result, _, _ = request(
                port,
                wire,
                body,
                timeout=0.00001 if kind == "timeout" else 20,
                cancel=kind == "cancel",
            )
            zero = idle(port)
            ok = dict(
                invalid=result.get("http") in (400, 422),
                cancel=result["state"] == "aborted",
                timeout=result["state"] == "unknown"
                and result.get("error") == "TimeoutError",
            )[kind]
            guards.append(
                dict(
                    wire=wire,
                    test=kind,
                    drained=zero,
                    result=result,
                    passed=zero and ok,
                )
            )
    return dict(
        cases=results,
        guards=guards,
        complete=all(r["exact"] for r in results) and all(g["passed"] for g in guards),
    )


def main():
    from qa_glimmer_codex import Meter

    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("stage", choices=("context", "draft", "tools", "interleave"))
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--window", type=int, choices=WINDOWS, required=True)
    p.add_argument("--metadata", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    a.out.mkdir(mode=0o700)
    os.environ.update(
        HF_HUB_OFFLINE="1",
        HF_HUB_DISABLE_TELEMETRY="1",
        CUDA_VISIBLE_DEVICES="",
        TOKENIZERS_PARALLELISM="false",
    )
    model = json.loads(get(a.port, "/v1/models"))["data"]
    expected = ALIAS if a.stage == "tools" else GLIMMER.served
    require(
        len(model) == 1
        and model[0]["id"] == expected
        and model[0]["max_model_len"] == a.window,
        "wrong engine",
    )
    if a.stage == "tools":
        data = tools(a.port, a.out, Meter(a.metadata).tokenizer)
    else:
        tok = Meter(a.metadata).tokenizer
        if a.stage == "context":
            data = capacity(a.port, a.out, tok, a.window)
        elif a.stage == "interleave":
            data = interleave(a.port, a.out, tok, a.window)
        else:
            data = speculation(a.port, a.out, tok)
    _write(a.out / "result.json", data)
    if not data["complete"]:
        raise SystemExit("incomplete stage, inspect partial results")


if __name__ == "__main__":
    main()
