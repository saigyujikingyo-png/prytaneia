"""Device checks. Host scopes come from the synthetic schedule, never a prompt."""

import http.client
import json
import time
from contextlib import closing
from dataclasses import replace

from office_apc import Assignment, Bound, Lease, Profile, digest
from office_hestia import VERSION
from office_models import GLIMMER, GLIMMER_ENGINE, ProfileChat
from qa_glimmer import request, workloads
from qa_model_candidates import require
from qa_model_loopback import TokenStats


def profile(checked, adapter="profile", layout="tp2-bf16-8192"):
    files = checked["verified"]["sha256"]
    return Profile(
        GLIMMER.revision,
        digest([files["tokenizer.json"], files["tokenizer_config.json"]]),
        files["chat_template.jinja"],
        VERSION,
        adapter,
        digest(
            [
                GLIMMER_ENGINE,
                layout,
                checked.get("arm", "G0-p0r0"),
                checked.get("window_trial", "short"),
            ]
        ),
    )


class Meter:
    def _decode_event(self, payload, prior_id):
        event, current = super()._decode_event(payload, prior_id)
        if event.get("usage"):
            self.seen = event["usage"].get("prompt_tokens_details") or {}
        if any(c["delta"].get("content") for c in event["choices"]):
            self.last = time.monotonic_ns()
        if self.first is None and any(
            (c["delta"].get("content") or "").strip() for c in event["choices"]
        ):
            self.first = time.monotonic_ns()
        return event, current


class Driver(Bound, Meter, ProfileChat):
    pass


class Direct(Meter, ProfileChat):
    pass


def one(port, host, lease, run, *, protect=False, factory=None):
    trace = []
    engine = (factory or (Driver if host else Direct))(
        f"http://127.0.0.1:{port}/v1", "glimmer"
    )
    engine.first = engine.seen = None
    engine.timeout = 120
    if host:
        engine.bind_host(host, lambda _: (lease, protect, trace.append))
    stats = TokenStats(GLIMMER.served)
    start = time.monotonic_ns()
    response = engine.generate(run, lambda: True, observe_tokens=stats.observe)
    end = time.monotonic_ns()
    usage = stats.receipt()
    hit = engine.seen.get("cached_tokens") if host else 0
    require(
        type(hit) is int and 0 <= hit < usage["prompt_tokens"],
        "unobserved or impossible cache hit",
    )
    require(engine.first is not None, "no visible output")
    return (
        dict(
            trace=trace[0] if trace else None,
            hit=hit,
            n=usage["prompt_tokens"],
            output=usage["completion_tokens"],
            prefill=usage["prompt_tokens"] - hit,
            start=start,
            end=end,
            first=engine.first,
            last=engine.last,
            token_ids=usage["prompt_ids_sha256"],
            answer=digest(response),
        ),
        response,
    )


def _native_probe(port, host, lease):
    # A parser-enabled server starts an assistant tool / reasoning turn. It
    # cannot consume the production adapter's forced final continuation.
    from qa_glimmer_dialogue import compile_request, label
    from qa_glimmer_wire import CHAT, request as ask

    payload = compile_request(CHAT, 10, ["summary", 192, "ack", "compact"], "probe")
    payload["model"] = GLIMMER.served
    source = digest(payload)
    token = None
    if host:
        payload, token = host.issue(lease, payload)
    event, text, call = ask(port, CHAT, payload, timeout=90)
    require(event["state"] == "returned" and not call, "incomplete native probe")
    require(text.strip() == label(10), "changed synthetic evidence")
    n = event["usage"]["prompt"]
    cached = event["cached"] if host else 0
    return dict(
        hit=cached, n=n, prefill=n-cached, request_hash=source,
        trace=token, answer=digest(text), output=event["usage"]["completion"],
    )


def smoke(port, host, config, report, out, *, native=False):
    base = Assignment("org1", "order", "desk1", "task1", 1, "audit")
    probe = profile(config, "native-recall", "tp2-mixed-294912") if native else profile(config)
    control = Lease(base, probe, lambda: True)
    cases = workloads()["c10"][0]
    run = request(cases[0][0])
    client = ProfileChat(f"http://127.0.0.1:{port}/v1", "glimmer")
    body = client._request_body(run, True)
    if host:
        for path, injected in [
            ("/v1/chat/completions", {}),
            ("/v1/chat/completions", {"cache_salt": "a" * 48}),
            ("/v1/completions", {}),
            ("/v1/responses", {}),
            ("/v1/chat/completions", {"cache_salt": host.partition(control)}),
        ]:
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as c:
                c.request(
                    "POST",
                    path,
                    json.dumps(body | injected),
                    {"Content-Type": "application/json"},
                )
                r = c.getresponse()
                require(r.status == 403 and not r.read(), "unbound call accepted")
        report("blocked", n=5)
    scenarios = [
        ("cold", {}),
        ("warm", {}),
        ("employee", {"actor": "desk2"}),
        ("company", {"company": "org2"}),
        ("task", {"task": "task2"}),
        ("audience", {"audience": "other"}),
        ("reauthorized", {"acl_epoch": 2}),
        ("purpose", {"purpose": "other"}),
        ("again", {}),
    ]
    rows = []
    for name, changes in scenarios:
        lease = replace(control, scope=replace(base, **changes))
        if native:
            row = _native_probe(port, host, lease)
        else:
            row, _ = one(port, host, lease, run)
        report(
            "smoke",
            case=name,
            hit=row["hit"],
            n=row["n"],
            match=not rows or row["answer"] == rows[0]["answer"],
        )
        rows.append(row | dict(case=name))
        key = "request_hash" if native else "token_ids"
        require(row[key] == rows[0][key] and row["n"] == rows[0]["n"], "different prompt")
        if name in ("warm", "again") and host:
            require(row["hit"] > 0, "no isolated native hit")
        else:
            require(row["hit"] == 0, "out of scope hit")
        require(
            row["answer"] == rows[0]["answer"], "changed output on identical prompt"
        )
    (out / "smoke.json").write_text(json.dumps(rows))
    return rows
