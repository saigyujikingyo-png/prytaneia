"""Synthetic split-worker lifecycle and eligibility exercise. No live identity."""

import http.client
import json
import time
from contextlib import closing

from qa_apc_batches import packet
from qa_apc_handoff import _packet
from qa_apc_probe import one
from qa_glimmer_pressure import plain
from qa_model_candidates import require


def life(bench):
    rows = []

    def events():
        return [
            json.loads(line)
            for line in (bench.out / "scheduler-events.jsonl").read_text().splitlines()
        ]

    def wait_for(match, limit=5):
        until = time.monotonic() + limit
        while True:
            for row in reversed(events()):
                if match(row):
                    return row
            require(time.monotonic() < until, "missing scheduler observation")
            time.sleep(0.05)

    def turn(label, lease, *, hold=False, pad=65, rev=12):
        row, answer = one(
            bench.port,
            bench.host,
            lease,
            _packet(rev, pad),
            protect=hold,
            factory=packet(bench.host, "packet"),
        )
        require(
            answer.strip() == ("71245" if rev == 12 else "71246"), "release mismatch"
        )
        rows.append(dict(row, case=label))
        bench.report("lifecycle", case=label, n=row["n"], hit=row["hit"])
        return row

    def receipt(row):
        return wait_for(
            lambda e: e.get("trace") == "h" + row["trace"]
            and e["kind"] in ("hold", "skip")
        )

    def interrupt(label, *, cancel):
        lease = bench.lease(label, 1)
        base = plain(
            "Print the integers from 001 to 600, one per line. "
            + "Count carefully. " * 120
        )
        base.update(max_completion_tokens=1024 if cancel else 1)
        obj, trace = bench.host.issue(lease, base, protect=True)
        with closing(
            http.client.HTTPConnection("127.0.0.1", bench.port, timeout=12)
        ) as c:
            c.request(
                "POST",
                "/v1/chat/completions",
                json.dumps(obj),
                {"Content-Type": "application/json"},
            )
            with closing(c.getresponse()) as resp:
                require(resp.status == 200, "synthetic interrupt admission")
                require(resp.readline().startswith(b"data:"), "no initial chunk")
                if not cancel:
                    resp.read()
        ev = receipt({"trace": trace})
        expected = "FINISHED_ABORTED" if cancel else "FINISHED_LENGTH_CAPPED"
        require(
            ev["kind"] == "skip" and ev["status"] == expected,
            "unexpected terminal status " + str(ev),
        )
        bench.report("interrupted", case=label, status=expected)

    require(bench.host is not None, "missing host")
    leased = bench.lease("withdraw", 1)
    old = turn("before", leased, hold=True)
    require(old["hit"] == 0 and receipt(old)["kind"] == "hold", "failed capture")
    bench.host.retire(leased)
    bench.host.retire(leased)
    try:
        bench.host.issue(leased, _packet(12, 65)["body"])
    except PermissionError:
        pass
    else:
        raise AssertionError("retired host assignment still admitted")
    fresh = turn("new_grant", bench.lease("withdraw", 1, acl=2))
    require(fresh["hit"] == 0, "cold grant expected")
    wait_for(lambda e: e.get("reason") == "revoked" and e["held"] == 0)
    interrupt("cap", cancel=False)
    interrupt("cancel", cancel=True)

    # The sliding layers have already retired the beginning of this prompt.
    # Any native hit must still be valid. No guarantee is made for retention.
    long = bench.lease("sliding", 2)
    dropped = turn("long", long, hold=True, pad=483)
    ev = receipt(dropped)
    require(ev["kind"] == "skip", "overclaim on long input")
    nxt = turn("long_revision", long, pad=483, rev=13)
    require(nxt["hit"] % 64 == 0 and nxt["hit"] < nxt["n"], "partial page reused")
    bench.report("slide", reason=ev["reason"], n=nxt["n"], hit=nxt["hit"])
    pending = turn("protected", bench.lease("clock", 3), hold=True)
    begin = receipt(pending)
    require(begin["kind"] == "hold", "no temporary pin")
    # Run the clock on the idle engine. No scheduler step can acquire an
    # expired reference without rechecking on the next call.
    deadline = begin["t"] / 1e9 + 30.05
    while time.monotonic() < deadline:
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    turn("expiry_check", bench.lease("clock", 4))
    expired = wait_for(lambda e: e.get("reason") == "expiry" and e["held"] == 0)
    require(expired["t"] - begin["t"] >= 30_000_000_000, "early expiry")
    last = turn("closing", bench.lease("end", 0), hold=True)
    require(receipt(last)["kind"] == "hold", "no shutdown trial")
    (bench.out / "lifetime.json").write_text(json.dumps(rows))
    bench.report(
        "verified",
        passed=["revocation", "new_grant", "cancel", "budget", "long", "expiry"],
    )
