"""Opt-in, one-generation Glimmer trial on the built-in synthetic attention streams.

Run only in an isolated lab against the already verified #36 A server. This
program cannot start a server, accept prompt text or write to an Office desk.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from http.client import HTTPException
import json
from math import ceil
import subprocess
import sys
from time import monotonic_ns

from central import Obsolete, encode
from inference import _LoopbackConnection, _response, data_json
from office_attention_cycle import FOLLOW, decode, instructions, response_format, turn
from office_attention_policy import VERSION
from office_attention_scope import prepare
from office_attention_sources import KINDS, NUMBERS, OPTIONAL
from office_codex import Turn, drive
from office_codex_runtime import Runtime
from office_library import digest
from office_models import CODEX_VERSION, GLIMMER, GLIMMER_ENGINE, ProfileChat, _unique
from qa_attention_cases import ARMS, SEED
from qa_attention_lab import replay, streams
from qa_glimmer_wire import CHAT, Stream
from qa_model_candidates import require

# Space the two arms with model access opposite each other in the rotation.
GROUPS = ("rules", "all", "structured", "selective")
SUITES = ("dev", "holdout", "day", "all", "challenge")
THERMAL = ("cold", "warm", "unknown")
PROTOCOL = "attention.glimmer.1"
PROTOCOLS = {"action": PROTOCOL, "scope": "attention.glimmer.scope.1"}
CAP = 96
FORMAL = ("sku", "date", "quantity", "unit")


def project(view):
    """Rebuild the original closed menu, then remove every continuation."""
    records = [(r["kind"], r["fields"]) for r in view["evidence"]]
    options = view["options"]
    require(len(options) >= 2, "missing menu")
    expected = turn(records, options[1]["reason"])
    require(encode(expected) == encode(view), "unexpected host fields or options")
    evidence = []
    codes = {}
    for idx, (kind, fields) in enumerate(records, 1):
        if kind in ("销售", "仓库"):
            required = set(FORMAL)
        else:
            required = set(KINDS[kind])
        require(
            required <= fields.keys() <= required | OPTIONAL.get(kind, set()),
            "unapproved source fields",
        )
        public = {}
        for key, value in sorted(fields.items()):
            if key in NUMBERS:
                require(type(value) is int and 0 <= value < 10**9, "invalid quantity")
            else:
                require(
                    type(value) is str
                    and 0 < len(value) <= 160
                    and value.isprintable(),
                    "invalid field",
                )
            if key in ("name", "task") or (key == "note" and kind != "schedule"):
                continue
            if key in ("sku", "material"):
                value = codes.setdefault(value, f"m{len(codes) + 1}")
            public[key] = value
        evidence.append(dict(ref=idx, kind=kind, fields=public))
    return dict(
        evidence=evidence,
        options=[o for o in expected["options"] if o["action"] not in FOLLOW],
    )


def packet(profile, view, question=None):
    return profile._template(
        dict(
            model=GLIMMER.served,
            messages=question.messages()
            if question
            else [
                dict(role="system", content=instructions(view)),
                dict(role="user", content=data_json(view)),
            ],
            response_format=question.response_format()
            if question
            else response_format(view),
            stream=True,
            stream_options=dict(include_usage=True),
            temperature=0,
            max_tokens=CAP,
        )
    )


class _Wire(_LoopbackConnection):
    """Count completed POST writes independently of callbacks and server replies."""

    def __init__(self, port, current, deadline, log):
        super().__init__("127.0.0.1", port, 30, None, current, deadline)
        self.log = log

    def request(self, method, url, *args, **kwargs):
        if method == "GET" and url == "/v1/models":
            return super().request(method, url, *args, **kwargs)
        require(
            method == "POST" and url == CHAT and "post_ns" not in self.log,
            "unexpected request",
        )
        self.log.update(stage="dispatch", post_ns=monotonic_ns())
        super().request(method, url, *args, **kwargs)
        self.log["sent_ns"] = monotonic_ns()


def _generate(port, view, current, log, question=None):
    """Use the original same-socket preflight, cancellation watchdog and stream checks."""
    profile = ProfileChat(f"http://127.0.0.1:{port}/v1", GLIMMER.key)
    body = packet(profile, view, question)
    require("request_digest" not in log, "second generation")
    log.update(request_digest=digest(body), stage="preflight")
    deadline = (
        min(monotonic_ns() + 90_000_000_000, log["start_ns"] + 120_000_000_000) / 1e9
    )
    conn = _Wire(port, current, deadline, log)
    stream = Stream(CHAT, GLIMMER.served, CAP)
    with (
        closing(conn),
        _response(conn, body, {}, current, deadline, profile._preflight) as response,
    ):
        log.update(http=response.status, stage="stream")
        if response.status != 200:
            raise RuntimeError("model HTTP failure")
        require(
            response.getheader("Content-Type", "").startswith("text/event-stream"),
            "not SSE",
        )
        remaining = 1 << 20
        while not stream.done:
            if not current():
                raise Obsolete("expired attention view")
            line = response.readline(131073)
            remaining -= len(line)
            if not line:
                raise ConnectionError("incomplete SSE")
            require(len(line) <= 131072 and remaining >= 0, "SSE size")
            line = line.strip()
            if not line or line.startswith(b":"):
                continue
            require(line.startswith(b"data:"), "SSE framing")
            payload = line[5:].strip()
            now = monotonic_ns()
            if payload != b"[DONE]":
                profile._decode_event(payload, stream.sid)
            stream.feed(payload, now)
            if stream.sid and "stream_digest" not in log:
                log.update(stream_digest=digest(stream.sid), first_event_ns=now)
            if stream.text.strip() and "first_text_ns" not in log:
                log["first_text_ns"] = now
            if stream.usage is not None:
                log["usage"] = stream.usage
                log["cached"] = stream.cached
                require(
                    stream.cached is None
                    or type(stream.cached) is int
                    and stream.cached == 0,
                    "cache hit outside baseline",
                )
    log.update(done_ns=monotonic_ns(), stage="choice")
    final = stream.result()
    require(final["stop"] == "stop" and not stream.call, "incomplete answer")
    if question:
        log["scope"], choice = question.accept(stream.text, view["options"])
        return choice
    return encode(decode(view, stream.text))


def _codex(runtime, view, generate, check):
    """One compiler-selected read + one decision, as in office_fixed_codex."""
    facts = [dict(topic="attention", text=encode(r)) for r in view["evidence"]]
    task = Turn(
        dict(question="Review current evidence", topics=["attention"], facts=facts)
    )
    expected = [dict(ref=i, **fact) for i, fact in enumerate(facts, 1)]
    refs = list(range(1, len(facts) + 1))
    answer = None

    def infer(_, step):
        nonlocal answer
        check()
        if "available" in step:
            require(
                not task.steps and [r["ref"] for r in step["available"]] == refs,
                "unexpected read",
            )
            return encode(dict(read=refs))
        require(
            answer is None
            and task.steps == ["hestia_read"]
            and step["evidence"] == expected,
            "unexpected tool turn",
        )
        answer = generate()
        check()
        return encode(dict(answer=answer))

    check()
    with runtime.session() as (proc, channel):
        raw = drive(task, proc, channel, infer, check)
    check()
    require(
        task.complete and task.steps == ["hestia_read"] and raw == answer and raw,
        "missing correlated completion",
    )
    return raw


class Judge:
    """One private callback per host receipt. Never retries or changes provider."""

    def __init__(self, port, runtime=None, *, decision="action"):
        require(decision in PROTOCOLS, "invalid decision")
        self.decision = decision
        require(type(port) is int and 0 < port < 65536, "invalid port")
        self.port, self.runtime = port, runtime
        self.calls = []

    def __call__(self, view, current):
        log = dict(start_ns=monotonic_ns(), view_digest=digest(view), stage="host")
        self.calls.append(log)

        def check():
            if not current():
                raise Obsolete("withdrawn request")
            if monotonic_ns() - log["start_ns"] >= 120_000_000_000:
                raise TimeoutError("turn deadline")

        def generate():
            check()
            raw = _generate(self.port, projected, current, log, question)
            log["stage"] = "receipt"
            return raw

        try:
            check()
            projected = project(view)
            question = prepare(view) if self.decision == "scope" else None
            if self.runtime is not None:
                log["stage"] = "codex"
                raw = _codex(self.runtime, projected, generate, check)
            else:
                raw = generate()
            check()
            choice = decode(projected, raw)
            log.update(state="returned", action=choice["action"])
            return raw
        except Obsolete:
            log["state"] = "cancelled"
            raise
        except (OSError, HTTPException, subprocess.SubprocessError) as exc:
            timeout = isinstance(exc, (TimeoutError, subprocess.TimeoutExpired))
            if "post_ns" not in log:
                log["state"] = "not_sent_timeout" if timeout else "not_sent"
                raise RuntimeError("unstarted request") from None
            log["state"] = "timeout" if timeout else "unknown"
            raise (TimeoutError if timeout else ConnectionError) from None
        except (
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            RecursionError,
            RuntimeError,
        ) as exc:
            if "post_ns" not in log:
                log["state"] = "blocked"
                raise RuntimeError("rejected before POST") from None
            if log.get("http", 200) != 200:
                log["state"] = "http_error"
                raise RuntimeError("rejected by model") from None
            log["state"] = "invalid"
            raise ValueError("invalid turn") from exc
        finally:
            log["end_ns"] = monotonic_ns()


def schedule(suite, arm=None, cases=(), rotate=0):
    require(suite in SUITES and (arm is None or arm in GROUPS), "invalid trial")
    require(type(rotate) is int and 0 <= rotate < len(GROUPS), "invalid rotation")
    if suite == "challenge":
        from qa_attention_challenge import cases as challenge

        rows = list(challenge())
    else:
        rows = [r for r in streams(suite) if r["arm"] == "rules"]
    require(
        len(set(cases)) == len(cases) and set(cases) <= {r["case"] for r in rows},
        "invalid cases",
    )
    for n, row in enumerate(rows):
        if cases and row["case"] not in cases:
            continue
        first = (n + rotate) % len(GROUPS)
        order = (arm,) if arm else GROUPS[first:] + GROUPS[:first]
        for group in order:
            yield row["case"], group, row["events"]


def totals(calls):
    posted = [c for c in calls if "sent_ns" in c]
    metered = [c["usage"] for c in posted if "usage" in c]
    uncertain = sum("post_ns" in c and "sent_ns" not in c for c in calls)
    tokens = sum(u["prompt"] + u["completion"] for u in metered)
    return dict(
        model_requests=len(posted),
        partial_writes=uncertain,
        tokens=tokens if len(metered) == len(posted) and not uncertain else None,
    )


def run(
    port,
    *,
    suite="all",
    arm=None,
    cases=(),
    thermal="unknown",
    rotate=0,
    runtime=None,
    decision="action",
):
    require(decision in PROTOCOLS, "invalid decision")
    require(thermal in THERMAL, "invalid thermal annotation")
    plan = list(schedule(suite, arm, cases, rotate))
    if arm not in ("structured", "rules"):
        require(type(port) is int and 0 < port < 65536, "invalid port")
    config = dict(
        protocol=PROTOCOLS[decision],
        model=GLIMMER.served,
        required_engine=GLIMMER_ENGINE,
        codex=CODEX_VERSION if runtime is not None else None,
        thermal=thermal,
        suite=suite,
        arm=arm,
        cases=list(cases),
        rotate=rotate,
        day_seed=SEED,
    )
    for index, (name, group, events) in enumerate(plan):
        judge = Judge(port, runtime, decision=decision) if group in ARMS[1:] else None
        start = monotonic_ns()
        row = replay(events, group, judge)
        calls = judge.calls if judge else []
        row.update(
            **totals(calls),
            calls=calls,
            config=config,
            index=index,
            case=name,
            input_digest=digest(events),
            replay_ns=monotonic_ns() - start,
        )
        yield row


def distribution(ns):
    values = sorted(ns)
    return dict(
        n=len(values),
        **{
            f"p{p}": round(values[ceil(len(values) * p / 100) - 1] / 1e6, 3)
            if values
            else None
            for p in (50, 95, 99)
        },
    )


def metrics(calls):
    """Successful latency, all-attempt latency and failure denominators are separate."""
    ok = [c for c in calls if c["state"] == "returned"]
    metered = [c["usage"] for c in calls if "usage" in c]
    verdicts = Counter(c["scope"] for c in ok if "scope" in c)
    return dict(
        **totals(calls),
        callbacks=len(calls),
        states=dict(Counter(c["state"] for c in calls)),
        **({"scope": dict(verdicts)} if verdicts else {}),
        http=dict(Counter(str(c["http"]) for c in calls if "http" in c)),
        confirmed_streams=sum("stream_digest" in c for c in calls),
        missing_usage=sum("sent_ns" in c and "usage" not in c for c in calls),
        measured_prompt=sum(u["prompt"] for u in metered),
        measured_completion=sum(u["completion"] for u in metered),
        measured_cache=sum(c.get("cached") is not None for c in calls),
        first_text_ms=distribution(c["first_text_ns"] - c["post_ns"] for c in ok),
        post_to_done_ms=distribution(c["done_ns"] - c["post_ns"] for c in ok),
        turn_ms=distribution(c["end_ns"] - c["start_ns"] for c in ok),
        all_attempts_ms=distribution(c["end_ns"] - c["start_ns"] for c in calls),
    )


def _validate(row, config, index, scheduled):
    name, arm, events = scheduled
    calls = row["calls"]
    require(
        row["config"] == config
        and row["index"] == index
        and row["policy"] == VERSION
        and row["synthetic"] is True
        and row["fixture_calls"] == 0
        and row["case"] == name
        and row["arm"] == arm
        and row["input_digest"] == digest(events)
        and row["offline"] is (arm in ("rules", "structured"))
        and (not row["offline"] or not calls)
        and len(calls)
        == row["callback_attempts"]
        == row["shadow"]["stats"].get("attempts", 0)
        and [c["view_digest"] for c in calls] == row["shadow"]["prompts"]
        and all(row[k] == v for k, v in totals(calls).items()),
        "inconsistent measurement",
    )
    for call in calls:
        if "scope" in call:
            require(
                config["protocol"] == PROTOCOLS["scope"]
                and call["scope"] in ("excluded", "required", "undecided")
                and (
                    call["state"] != "returned"
                    or call["action"]
                    == ("SILENT" if call["scope"] == "excluded" else "ASK")
                ),
                "invalid semantic receipt",
            )
        times = [
            call[key]
            for key in (
                "start_ns",
                "post_ns",
                "sent_ns",
                "first_event_ns",
                "first_text_ns",
                "done_ns",
                "end_ns",
            )
            if key in call
        ]
        require(
            all(type(t) is int and t >= 0 for t in times)
            and times == sorted(times)
            and ("sent_ns" not in call or "post_ns" in call)
            and ("stream_digest" not in call or "sent_ns" in call)
            and ("usage" not in call or "stream_digest" in call)
            and (
                call["state"] != "returned"
                or (
                    len(times) == 7
                    and "usage" in call
                    and call["http"] == 200
                    and call["action"] in ("SILENT", "REST", "ASK", "SPEAK")
                )
            ),
            "invalid wire receipt",
        )
        if "usage" in call:
            usage = call["usage"]
            require(
                type(usage["prompt"]) is int
                and 0 < usage["prompt"] <= 8192 - CAP
                and type(usage["completion"]) is int
                and 0 <= usage["completion"] <= CAP,
                "invalid token counts",
            )


def summarize(rows):
    """Offline only. Validate the entire schedule before reading the original keys."""
    rows = list(rows)
    require(rows, "missing run")
    cfg = rows[0]["config"]
    require(
        cfg["protocol"] in PROTOCOLS.values()
        and cfg["model"] == GLIMMER.served
        and cfg["required_engine"] == GLIMMER_ENGINE
        and cfg["day_seed"] == SEED
        and cfg["codex"] in (None, CODEX_VERSION)
        and cfg["thermal"] in THERMAL,
        "invalid measurement profile",
    )
    plan = list(schedule(cfg["suite"], cfg["arm"], cfg["cases"], cfg["rotate"]))
    require(len(rows) == len(plan), "partial or mixed run")
    seen = set()
    for index, (row, scheduled) in enumerate(zip(rows, plan, strict=True)):
        _validate(row, cfg, index, scheduled)
        for c in row["calls"]:
            if "stream_digest" in c:
                require(c["stream_digest"] not in seen, "duplicate model stream")
                seen.add(c["stream_digest"])
    if cfg["suite"] == "challenge":
        from qa_attention_challenge import keys, summarize as review
    else:
        from qa_attention_review import keys, summarize as review
    report = review(rows)
    catalog = keys()
    by_group, by_family, by_band = (
        defaultdict(list),
        defaultdict(list),
        defaultdict(list),
    )
    all_calls, cases = [], defaultdict(dict)
    first = True
    for row in rows:
        name, arm, calls = row["case"], row["arm"], row["calls"]
        family = "day" if name == "D01" else catalog[name]["family"]
        by_group[arm].extend(calls)
        by_family[arm + "/" + family].extend(calls)
        all_calls.extend(calls)
        cases[name][arm] = row
        for c in calls:
            band = cfg["thermal"]
            if "post_ns" not in c:
                band = "not_sent"
            elif band == "cold" and not first:
                band = "after_first"
            by_band[band].append(c)
            if "post_ns" in c:
                first = False
    report.update(
        **totals(all_calls),
        config=cfg,
        measurements={k: metrics(v) for k, v in by_group.items()},
        family_measurements={k: metrics(v) for k, v in by_family.items()},
        thermal_measurements={k: metrics(v) for k, v in by_band.items()},
        transport_failures=[
            dict(
                case=r["case"],
                arm=r["arm"],
                callback=i,
                state=c["state"],
                stage=c["stage"],
            )
            for r in rows
            for i, c in enumerate(r["calls"], 1)
            if c["state"] != "returned"
        ],
        central_differences=[
            name
            for name, groups in cases.items()
            if len({digest(row["control"]) for row in groups.values()}) != 1
        ],
        missing_injections=[
            dict(case=r["case"], arm=r["arm"], fault=item["fault"])
            for r in rows
            for item in r["shadow"]["injected"]
            if not item["hit"]
        ],
        gpu_release_ns=None,
    )
    for other, paired in report["selective_vs"].items():
        matched = [
            groups
            for name, groups in cases.items()
            if name != "D01" and {"selective", other} <= groups.keys()
        ]
        for measure in ("model_requests", "tokens"):
            delta = [
                groups["selective"][measure] - groups[other][measure]
                for groups in matched
                if None not in (groups["selective"][measure], groups[other][measure])
            ]
            paired[measure + "_delta"] = (
                sum(delta) if len(delta) == len(matched) else None
            )
    return report


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument(
        "--summarize",
        metavar="JSONL",
        help="grade one complete run offline, or - for stdin",
    )
    cli.add_argument("--port", type=int, help="verified #36 A server on 127.0.0.1")
    cli.add_argument(
        "--codex", metavar="BINARY", help="pinned isolated Linux CLI, absolute path"
    )
    cli.add_argument("--suite", choices=SUITES)
    cli.add_argument(
        "--decision",
        choices=tuple(PROTOCOLS),
        help="scope classifies conditions separately from the action",
    )
    cli.add_argument("--arm", choices=GROUPS)
    cli.add_argument(
        "--case", action="append", help="only selected built-in cases, repeatable"
    )
    cli.add_argument(
        "--thermal",
        choices=THERMAL,
        help="operator annotation for the first dispatched request",
    )
    cli.add_argument("--rotate", type=int, choices=range(len(GROUPS)))
    args = cli.parse_args(argv)
    if args.summarize is not None:
        if any(v is not None for k, v in vars(args).items() if k != "summarize"):
            cli.error("--summarize is offline and exclusive")

        def read(file):
            return summarize(json.loads(s, object_pairs_hook=_unique) for s in file)

        if args.summarize == "-":
            result = read(sys.stdin)
        else:
            with open(args.summarize, encoding="utf-8") as source:
                result = read(source)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
        return
    if args.port is None and args.arm not in ("rules", "structured"):
        cli.error("choose --port explicitly for a Glimmer trial")
    if args.port is not None and not 0 < args.port < 65536:
        cli.error("invalid port")
    if args.codex is not None and args.arm in ("rules", "structured"):
        cli.error("this arm has no model or Codex calls")
    runtime = Runtime(args.codex) if args.codex is not None else None
    for row in run(
        args.port,
        suite=args.suite or "all",
        arm=args.arm,
        cases=args.case or (),
        thermal=args.thermal or "unknown",
        rotate=args.rotate or 0,
        runtime=runtime,
        decision=args.decision or "action",
    ):
        print(encode(row), flush=True)


if __name__ == "__main__":
    main()
