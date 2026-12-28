"""Synthetic document game on the real CodexChat wire. Never loads real offices."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import groupby
import json
import time

from office_apc_public import Bulletin, Editions, answer_body, short_note
from qa_apc_batches import packet
from qa_apc_probe import one
from qa_apc_wire import precompute
from qa_glimmer_prefix_day import pairs
from qa_model_candidates import require


def company(meta):
    return "synthetic-" + str(meta["scope"][0])


def number(meta):
    return "edition-" + str(meta["scope"][1])


def desk(meta):
    return "actor-" + str(meta["desk"][1])


def issue(rows, authority):
    entries = {}
    for key, group in groupby(rows, key=lambda row: row[0]["scope"]):
        bundle = list(group)
        m, v, _ = bundle[0]
        if not m["public"]:
            continue
        record = Bulletin(
            company(m),
            number(m),
            "qa",
            number(m),
            1,
            1,
            frozenset(desk(row[0]) for row in bundle),
            v["evidence"][0]["text"],
            time.monotonic() + 1800,
        )
        authority.publish(record)
        entries[key] = record
    return entries


def unpack(text, target):
    try:
        parsed = json.loads(text)
    except ValueError:
        return dict(valid=False, exact=False)
    return dict(
        valid=isinstance(parsed, dict)
        and set(parsed) == {"answer"}
        and type(parsed["answer"]) is str,
        exact=parsed == {"answer": target},
    )


def front(layout, view):
    if layout == "common":
        return True
    if layout == "old":
        return False
    if layout != "notes":
        raise ValueError("unknown layout")
    return short_note(view["evidence"][0]["text"])


def task(bench, authority, entries, item, layout, run):
    meta, o, c = item
    first = meta["public"] and front(layout, o)
    view = c if first else o
    user = desk(meta)
    lease = bench.lease(
        run + "-" + number(meta),
        user,
        adapter="codex-" + layout,
        company=company(meta),
        audience=number(meta),
    )
    if meta["public"] and bench.checked["stage"] == "D":
        lease = authority.authorize(lease, entries[meta["scope"]], view, first=first)
    return lease, dict(body=answer_body(view, measure=False))


def setup(bench, rows, diagnostics=None):
    plans = precompute(
        bench.weights,
        bench.checked,
        [
            answer_body(view, measure=True)
            for meta, o, c in rows
            if meta["public"] or diagnostics is not None
            for view in (o, c)
        ],
        diagnostics=diagnostics,
    )
    authority = Editions(plans)
    if bench.host:
        bench.host.bind_public(authority)
    return authority, issue(rows, authority)


def isolate(bench):
    rows = list(pairs())
    # Separate adversarial test, never padded into the day/performance fixture.
    # Exact same long private text probes publication of WHOLE tail blocks.
    for i, (m, o, c) in enumerate(rows):
        if m["scope"][1] == 1 and m["position"] == 0:
            question = (
                "这段问题属于我的合成个人备忘。请不要向其他同事发送消息，也不要补充个人身份或业务推测。"
                "我已经看过记录，只需要其中一个状态对应的数字进行本地复核，不要加上其他状态的数目。"
            ) + o["question"]
            rows[i] = (m, dict(o, question=question), dict(c, question=question))
    authority, entries = setup(bench, rows)
    meta, old, common = rows[0]
    other = next(r for r in rows if r[0]["scope"] == (1, 1))
    require(other[2] == common and bench.checked["stage"] == "D", "test shape")
    valid, run = task(bench, authority, entries, rows[0], "common", "one")
    record = entries[meta["scope"]]
    second, _ = task(bench, authority, entries, rows[1], "common", "two")
    # Two employees with the same PRIVATE question, not just the same document.
    identical = authority.authorize(replace(second, shared=None), record, common)
    elsewhere, _ = task(bench, authority, entries, other, "common", "one")
    same_company = replace(identical, shared=None)
    observers = {}
    factory = packet(bench.host, "packet")

    def prove(label, lease, request=run, expected=None, protect=True):
        p, text = one(
            bench.port, bench.host, lease, request, protect=protect, factory=factory
        )
        p.update(
            label=label,
            end_token=lease.shared.tokens.public_end if lease.shared else 0,
            exact=unpack(text, meta["gold"])["exact"],
        )
        if expected is not None:
            require(p["hit"] == expected, ("wrong hit", label, p["hit"], expected))
        require(p["exact"], "probe quality")
        bench.report(
            "span", case=label, hit=p["hit"], n=p["n"], boundary=p["end_token"]
        )
        observers[label] = p
        return p

    limit = valid.shared.tokens.public_end // 64 * 64
    require(limit > 0, "too short")
    p = prove("leader", valid, expected=0)
    prove("identical-tail", identical, expected=limit)
    prove("private-same-company", same_company, expected=0)
    prove("other-company", elsewhere, expected=0)
    require((p["n"] - 1) // 64 * 64 > limit, "at least one complete private block")
    prove("own", valid, expected=(p["n"] - 1) // 64 * 64)
    # Retire both the admission and ownership of the protected snapshot.
    bench.host.retire(valid)
    bench.host.retire(identical)
    authority.revoke(record)
    try:
        bench.host.partition(second)
    except PermissionError:
        pass
    else:
        raise AssertionError("retracted issue still usable")
    refreshed = replace(record, acl_epoch=2)
    authority.publish(refreshed)
    again = replace(valid, scope=replace(valid.scope, acl_epoch=2), shared=None)
    prove("regrant", authority.authorize(again, refreshed, common), expected=0)
    revised = replace(refreshed, revision=2)
    authority.publish(revised)
    prove("new-edition", authority.authorize(again, revised, common), expected=0)
    # Search the anonymous native group probes for proof of origin.
    events = [
        json.loads(line)
        for line in (bench.out / "scheduler-events.jsonl").read_text().splitlines()
    ]

    def pages(label, kind):
        trace = observers[label]["trace"]
        return next(
            r["pages"] for r in events if r["kind"] == kind and r["trace"][1:] == trace
        )

    leader = pages("leader", "returned")
    second = pages("identical-tail", "borrowed")
    require(len(leader) == len(second) == 4, "missing native group")
    for a, b in zip(leader, second):
        require(
            len(b) == limit // 64 and a[: len(b)] == b and all(b),
            "cross-domain pages not attested",
        )
    for a, b in zip(leader, pages("identical-tail", "returned")):
        n = limit // 64
        require(
            a[:n] == b[:n] and not (set(a[n:]) - {None}).intersection(b[n:]),
            "tail crossed",
        )
    require(not any(row["kind"] == "private_fallback" for row in events), "fallback")
    (bench.out / "boundaries.json").write_text(json.dumps(observers))
    bench.report("boundary_ok", pages=limit // 64 * 4)


def ordered(rows):
    # Interleave companies in each time slot. Each single document's readers
    # are adjacent. The metadata never goes into an employee-facing prompt.
    return sorted(
        range(len(rows)),
        key=lambda i: (
            rows[i][0]["at"],
            rows[i][0]["scope"][1],
            rows[i][0]["scope"][0],
            rows[i][0]["position"],
        ),
    )


def divergence(a, b):
    return next(
        (i for i, (v, w) in enumerate(zip(a, b)) if v != w), min(len(a), len(b))
    )


def lengths(diagnostics, rows, layout):
    from office_apc import digest

    previous = {}
    for i, (m, a, b) in enumerate(rows):
        first = m["public"] and front(layout, a)
        key = digest(answer_body(b if first else a, measure=True))
        item = diagnostics[key]
        end = item["public_end"] if m["public"] else 0
        upper, fork = 0, 0
        for old in previous.get(m["scope"], ()):
            shared = divergence(item["ids"], old["ids"])
            upper = max(upper, min(end, old["public_end"], shared) // 64 * 64)
            fork = max(fork, shared)
        previous.setdefault(m["scope"], []).append(item)
        yield dict(
            id=i,
            public=m["public"],
            n=item["length"],
            system=item["system"],
            eligible=end,
            opportunity=upper,
            fork=fork,
            position=m["position"],
            kind=m["kind"],
        )


def batches(rows, mode, width):
    order = ordered(rows)
    for _, slot in groupby(order, key=lambda i: rows[i][0]["at"]):
        wave = list(slot)
        if mode == "simultaneous":
            yield wave
        elif mode == "stagger":
            for _, doc in groupby(wave, key=lambda i: rows[i][0]["scope"]):
                yield list(doc)
        else:
            # Finish each lead round before dispatching other desks.
            for p in range(3):
                turn = [i for i in wave if rows[i][0]["position"] == p]
                for i in range(0, len(turn), width):
                    yield turn[i : i + width]


def visit(bench, rows, authority, entries, layout, mode, width, metrics):
    name = f"{mode}-{width}-{layout}"
    ok = served = hits = 0
    result = []
    require((bench.out / (name + ".jsonl")).exists() is False, "distinct run")
    with (
        ThreadPoolExecutor(max_workers=width) as pool,
        (bench.out / (name + ".jsonl")).open("x") as sink,
    ):
        for ids in batches(rows, mode, width):
            jobs = [task(bench, authority, entries, rows[i], layout, name) for i in ids]

            def check(j, text, ids=ids):
                return unpack(text, rows[ids[j]][0]["gold"])

            got = bench.wave(
                pool,
                sink,
                ids,
                jobs,
                score=check,
                delay=0.12 if mode == "stagger" else 0,
            )
            for i, answer in zip(ids, got, strict=True):
                result.append(i)
                cap = metrics[i]
                require(answer["n"] == cap["n"], ("tokenization drift", i))
                require(answer["hit"] <= cap["eligible"] // 64 * 64, "private suffix")
                if mode not in ("simultaneous", "stagger"):
                    require(
                        answer["hit"] <= cap["opportunity"], ("unexpected reuse", i)
                    )
                ok += int(answer["ok"])
                served += 1
                hits += answer["hit"]
    require(sorted(result) == list(range(len(rows))), "not a full panel")
    bench.report("layout", run=name, total=served, ok=ok, hit=hits)


def day(bench):
    run_day(bench, [("lead", 10), ("simultaneous", 10), ("stagger", 10)])


def scale(bench):
    run_day(bench, [("lead", i) for i in (1, 4, 8)])


def notes(bench):
    run_day(bench, [("lead", 10), ("simultaneous", 10), ("stagger", 10)], ("notes",))


def matrix(bench):
    run_day(bench, [("lead", i) for i in (1, 4, 8, 10)], ("old", "notes"))


def run_day(bench, settings, layouts=("old", "common")):
    rows = list(pairs())
    diagnostics = {}
    authority, entries = setup(bench, rows, diagnostics)
    measurements = {
        layout: list(lengths(diagnostics, rows, layout)) for layout in layouts
    }
    (bench.out / "day-layouts.json").write_text(json.dumps(measurements))
    count = 0
    for i, (mode, width) in enumerate(settings):
        for layout in layouts if i % 2 == 0 else reversed(layouts):
            if count:
                for key in entries:
                    record = replace(
                        entries[key],
                        revision=count + 1,
                        deadline=time.monotonic() + 1800,
                    )
                    authority.publish(record)
                    entries[key] = record
            visit(
                bench,
                rows,
                authority,
                entries,
                layout,
                mode,
                width,
                measurements[layout],
            )
            count += 1
