"""Ten independent identities, identical orders and an explicitly private tail."""

from concurrent.futures import ThreadPoolExecutor
import json

from office_apc_public import view_for
from qa_apc_day import setup, task, unpack
from qa_glimmer_monitor import watch
from qa_glimmer_pressure import plain
from qa_model_candidates import require


def subjects():
    # Both companies use the SAME ordering, question, evidence bytes and
    # visible order number. No employee-controlled audience or salt.
    document = "合成记录 001\n共同事项清单。待核2项，待复1项，已关闭0项。"
    question = (
        "这段问题属于我的合成个人备忘。请不要向其他同事发送消息，也不要补充个人身份或业务推测。"
        "我已经看过记录，只需要其中一个状态对应的数字进行本地复核，不要加上其他状态的数目。"
        "请只返回待核项数，只回数字。"
    )
    for actor in range(10):
        meta = dict(
            scope=(actor // 5, 1), desk=(actor // 5, actor), public=True, gold="2"
        )
        yield (
            meta,
            view_for(document, question, first=False),
            view_for(document, question, first=True),
        )


def tickets(wave):
    """Same shape, unrelated content, distinctive synthetic private answers."""
    if type(wave) is not int or wave not in (0, 1, 2):
        raise ValueError("fixed schedule only")
    for i in range(10):
        marker = str(28040 + (i * 1799 + 3721 * wave) % 59669)
        header = f"Desk {i} synthetic private note {wave}. "
        # No complete shared application page. Different marker on each turn.
        question = header + (f"Record for work item {i} in inbox {wave}. " * 42)
        yield (
            dict(
                body=plain(
                    question + f" Last ticket {marker}. Repeat the five digits only."
                )
            ),
            marker,
        )


def cohorts(bench):
    stage = bench.checked["stage"]
    root = bench.out / "cohorts"
    root.mkdir(mode=0o700)
    people = list(subjects())
    authority, entries = setup(bench, people)
    pairs = [task(bench, authority, entries, row, "common", "cohort") for row in people]
    with (
        ThreadPoolExecutor(max_workers=10) as pool,
        (root / "steps.jsonl").open("x") as sink,
        watch(bench.port, root),
    ):
        first, later = (0, 5), (1, 2, 3, 4, 6, 7, 8, 9)
        for label, ids in [("cold", first), ("peers", later)]:
            items = [pairs[i] for i in ids]
            rows = bench.wave(
                pool,
                sink,
                label,
                items,
                score=lambda _, text: unpack(text, "2"),
                protect=stage in ("C", "D"),
            )
            for item, row in zip(items, rows, strict=True):
                require(row["ok"], "wrong or extraneous private content")
                span = item[0].shared
                limit = span.tokens.public_end // 64 * 64 if span else 0
                require(row["n"] - limit > 64, "tail too short to test")
                expected = limit if label == "peers" else 0
                require(
                    row["hit"] == expected,
                    ("wrong segment", label, row["hit"], expected),
                )
            bench.report(
                "cohort", group=label, people=len(ids), hit=sum(r["hit"] for r in rows)
            )
        # Same order no longer qualifies for any shared evidence. First run
        # unique personal notes, then change all owners without changing bytes.
        retired = []
        for wave, rotate in [(0, 0), (0, 1), (1, 0), (2, 0)]:
            inputs = list(tickets(wave))

            def score(i, value):
                return dict(exact=value.strip() == inputs[i][1])

            items = []
            for i, (packet, _) in enumerate(inputs):
                owner = (i + rotate) % 10
                person = bench.lease(
                    f"order-001-row-{i}-wave-{wave}",
                    owner,
                    company=f"org-{owner // 5}",
                    adapter="private-note",
                )
                items.append((person, packet))
            label = f"private-{wave}-{rotate}"
            rows = bench.wave(
                pool, sink, label, items, score=score, protect=stage in ("C", "D")
            )
            require(all(x["ok"] for x in rows), "wrong or cross-desk marker")
            retired.extend(items)
            require(all(not x["hit"] for x in rows), "private cross-hit")
            bench.report(
                "cohort", group=label, people=len(rows), hit=sum(r["hit"] for r in rows)
            )
            if wave == 2 and bench.host:
                for lease, _ in retired + pairs:
                    bench.host.retire(lease)
        # Force a scheduler tick before verifying that no pinned handoff survives.
        drain(bench, pool, sink)


def drain(bench, pool, sink):
    label = "released"
    one = [(bench.lease("unrelated", 88), dict(body=plain("Reply only 70913.")))]
    rows = bench.wave(
        pool,
        sink,
        label,
        one,
        score=lambda _, text: dict(exact=text.strip() == "70913"),
    )
    require(rows[0]["ok"] and not rows[0]["hit"], "drain error")
    if bench.checked["stage"] in ("C", "D"):
        trace = [
            json.loads(s)
            for s in (bench.out / "scheduler-events.jsonl").read_text().splitlines()
        ]
        counts = [r["held"] for r in trace if r["kind"] in ("hold", "release")]
        require(counts and max(counts) > 0 and counts[-1] == 0, "unreleased references")
        bench.report("drained", peak=max(counts), last=counts[-1])


def surge(bench):
    """Three revisions with the same capped arena, then retire and cold-check."""
    root = bench.out / "surge"
    root.mkdir(mode=0o700)
    stage = bench.checked["stage"]
    owners = [bench.lease("rush", i, company=f"org-{i // 5}") for i in range(10)]
    with (
        ThreadPoolExecutor(max_workers=10) as pool,
        (root / "steps.jsonl").open("x") as sink,
        watch(bench.port, root),
    ):
        for rev in [1, 2, 3]:
            items = []
            for i, lease in enumerate(owners):
                key = f"7{i}8{rev}5"
                body = plain(
                    f"Desk {i} synthetic review. "
                    # Stay below the 2,047-token sliding window. 10 workers ×
                    # ~23 blocks × 4 groups still stress the 1,024-page pool.
                    + ("Other rows are pending. " * 261)
                    + f"Current revision {rev}. Valid ticket {key}. Only return the five digits of the valid ticket."
                )
                items.append((lease, dict(body=body)))
            rows = bench.wave(
                pool,
                sink,
                rev,
                items,
                score=lambda i, value: dict(exact=value.strip() == f"7{i}8{rev}5"),
                protect=stage in ("C", "D"),
            )
            require(all(r["ok"] for r in rows), "stale or foreign answer")
            if rev == 1 or stage == "A":
                require(not any(r["hit"] for r in rows), "not cold")
            bench.report("revised", rev=rev, hit=sum(r["hit"] for r in rows))
        if bench.host:
            for lease in owners:
                bench.host.retire(lease)
        drain(bench, pool, sink)
