"""Synthetic ten-desk exercise. Loopback TLS only, no cloud, ERP, model or staff."""

import json
import math
import statistics
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from qa_team_lab import TEAM
from qa_team_vault import vault
from test_office_presence import ask, await_signal, edit, observe, reply
from test_team_office import action, collect, source
from test_team_vault import connected


def check(test, why):
    if not test:
        raise RuntimeError(why)


def ms(samples):
    values = sorted(samples)
    return dict(
        n=len(values),
        median=round(statistics.median(values) * 1000, 2),
        p95=round(values[math.ceil(0.95 * len(values)) - 1] * 1000, 2),
        max=round(values[-1] * 1000, 2),
    )


def run(rounds=12):
    report = {"synthetic": True, "desks": len(TEAM), "rounds": rounds}
    check(len(TEAM) == 10, "Expect ten isolated synthetic profiles")
    with (
        tempfile.TemporaryDirectory() as d,
        ThreadPoolExecutor(max_workers=len(TEAM)) as pool,
    ):
        root = Path(d) / "new"
        with vault(root) as f:
            c = connected(f)
            a, monitor = f.a, f.lab.team.presence
            # A reviewer needs to notice a late reply on an older document,
            # even when the first page of the library has been filled since.
            title = "演练 · 放行说明"
            base = c.publish("包装：10 kg\n交期：周二\n", title)
            first = edit(c, "qa", base, "包装：20 kg\n交期：周三\n")
            for i in range(0, 124, 4):
                intent = collect("演练", "text")
                intent["entries"] = [
                    dict(
                        title="合成内审 " + str(j),
                        source=source("字段：" + str(j)),
                        doc=None,
                        parent=None,
                    )
                    for j in range(i, i + 4)
                ]
                c.apply("qa", intent)
            check(c.home("planner")["library"]["more"], "Not paginated")
            before = {u: observe(c, u) for u in TEAM}
            check(
                before["planner"]["attention"] == 125,
                "Missing older actionable documents",
            )
            report["unattended_approval_queue"] = before["planner"]["attention"]
            start = time.monotonic()
            edit(c, "clerk", base, "包装：10 kg\n交期：周五\n")
            signal = await_signal(f, "planner", lambda s: s.questions == 1)
            report["without_window_ms"] = round((time.monotonic() - start) * 1000, 2)
            check(
                signal.attention == 125,
                "Count the question once, not per simultaneous edit",
            )
            check(
                signal.revision != before["planner"]["revision"],
                "Reviewer missed new edit",
            )
            check(
                before["qa"] == observe(c, "qa"),
                "One editor learned about another draft",
            )
            c.request("planner", ask(c))
            c.request("qa", reply(c, "qa", "待商量"))
            after_first = observe(c, "planner")
            c.request("clerk", reply(c, "clerk", "重新核对"))
            check(observe(c, "planner") != after_first, "Missed second answer")
            c.apply("planner", action("return", first, "请按核对结果再交"))
            watch_times, save_times = [], []
            for step in range(rounds):
                actor = "qa" if step % 2 == 0 else "clerk"
                signals = dict(zip(TEAM, pool.map(lambda who: observe(c, who), TEAM)))
                command = c.prepare(
                    actor,
                    collect("合成加急 " + str(step), "待核对：" + str(step + 500)),
                )
                previous = a.checkpoint()
                pending = {
                    u: pool.submit(observe, c, u, v["revision"], 1300)
                    for u, v in signals.items()
                }
                until = time.monotonic() + 1.0
                while len(monitor.waiters) != len(TEAM) and time.monotonic() < until:
                    time.sleep(0.005)
                check(len(monitor.waiters) == len(TEAM), "Listeners did not connect")
                start = time.monotonic()
                c.request(actor, command)
                save_times.append(time.monotonic() - start)
                for u in (actor, "planner"):
                    check(
                        pending[u].result(timeout=3) != signals[u],
                        "Changed employee did not wake",
                    )
                watch_times.append(time.monotonic() - start)
                for u in signals:
                    if u not in (actor, "planner"):
                        check(
                            pending[u].result(timeout=3) == signals[u],
                            "Unrelated desk learned a change",
                        )
                check(a.checkpoint() > previous, "Expected the submitted draft")
            report["two_active_ms"] = ms(watch_times)
            report["submission_ms"] = ms(save_times)
            report["unaffected_desks_quiet"] = (len(TEAM) - 2) * rounds
            # No new event, no polling run, no mutation or repeated alert.
            await_signal(f, "planner", lambda s: True)
            with a.cv:
                check(
                    a.cv.wait_for(
                        lambda: all(
                            monitor.signals.get(w, (None,))[0]
                            == (a.db.total_changes, a.erp.serial)
                            for w in TEAM
                        ),
                        timeout=4,
                    ),
                    "Not settled",
                )
                count = monitor.completed
                mark = a.checkpoint()
            time.sleep(1.2)
            check(
                monitor.completed == count and a.checkpoint() == mark,
                "Unexpected idle work",
            )
            check(not monitor.waiters and monitor.faults == 0, "Worker health")
            report.update(
                idle_writes=0,
                faults=monitor.faults,
                readers=len([t for t in a.workers if t.name == "office-preparation"]),
            )
        start = time.monotonic()
        with vault(root, resume=True) as f:
            signal = await_signal(f, "planner", lambda s: s.questions == 0)
            report["recovery_ms"] = round((time.monotonic() - start) * 1000, 2)
            check(not f.lab.team.spaces._live, "Recovered session")
            check(
                observe(connected(f), "planner")["revision"] == signal.revision,
                "Different post-login signal",
            )
    return report


def steady():
    """Ten independent TLS listeners through quiet intervals and a restart.

    Use the desktop delay without altering the per-employee request budget.
    Keep this slower check out of the unit suite.
    """
    from test_office_presence import start as submit_pair

    began = time.monotonic()
    checked, changed, dormant, timings = 0, 0, 0, []
    with tempfile.TemporaryDirectory() as d, ThreadPoolExecutor(max_workers=10) as pool:
        root = Path(d) / "running"
        prior = None
        for generation in (0, 1):
            with vault(root, resume=bool(generation)) as f:
                a, worker = f.a, f.lab.team.presence
                if generation:
                    check(not f.lab.team.spaces._live, "Reused desktop after restart")
                    restored = await_signal(f, "planner", lambda s: s.questions == 1)
                    check(
                        restored.revision == prior, "Unstable revision across restart"
                    )
                c = connected(f)
                if not generation:
                    _, left, right, _, _ = submit_pair(c)
                seen = dict(zip(TEAM, pool.map(lambda u: observe(c, u), TEAM)))
                for tick in range(40):
                    now = a.checkpoint()
                    active = set()
                    barrier = {
                        u: pool.submit(observe, c, u, s["revision"], 2600)
                        for u, s in seen.items()
                    }
                    end = time.monotonic() + 1.0
                    while len(worker.waiters) != len(TEAM) and time.monotonic() < end:
                        time.sleep(0.005)
                    check(len(worker.waiters) == 10, "Missing listener")
                    t = time.monotonic()
                    if generation == 0 and tick == 4:
                        c.request("planner", ask(c))
                        active = {"planner", "qa", "clerk"}
                    elif generation == 0 and tick == 17:
                        c.request("qa", reply(c, "qa", "第一份依据已补充"))
                        active = {"planner", "qa"}
                    elif generation == 1 and tick == 7:
                        c.request("clerk", reply(c, "clerk", "第二份依据已补充"))
                        active = {"planner", "clerk"}
                    elif generation == 1 and tick == 16:
                        c.apply("planner", action("return", right, "需要再改"))
                        active = {"planner", "qa", "clerk"}
                    elif generation == 1 and tick == 25:
                        c.apply("planner", action("review", left))
                        active = {"planner", "qa"}
                    elif generation == 1 and tick == 32:
                        c.apply("planner", action("publish", left))
                        active = {
                            u
                            for u in TEAM
                            if any(
                                p["id"] == "lib-jb"
                                for p in c.home(u)["library"]["projects"]
                            )
                        }
                    for u in active:
                        check(
                            barrier[u].result(timeout=4) != seen[u],
                            "Missing authorized change " + u,
                        )
                    if active:
                        timings.append(time.monotonic() - t)
                    after = {u: p.result(timeout=4) for u, p in barrier.items()}
                    check(
                        {u for u in seen if after[u] != seen[u]} == active,
                        "Audience mismatch",
                    )
                    if not active:
                        check(a.checkpoint() == now, "Idle write")
                        dormant += 1
                    seen = after
                    checked += len(seen)
                    changed += len(active)
                prior = seen["planner"]["revision"]
                check(worker.faults == 0 and not worker.waiters, "Stalled listener")
                if generation:
                    check(
                        c.home("qa")["coordination"]["decisions"][0]["status"]
                        == "issued",
                        "Lost outcome",
                    )
                    check(
                        c.home("clerk")["coordination"]["decisions"][0]["status"]
                        == "returned",
                        "Lost return",
                    )
    return dict(
        synthetic=True,
        desks=len(TEAM),
        restart=1,
        quiet_rounds=dormant,
        listen_ms=2600,
        tls_checks=checked,
        affected=changed,
        unchanged=checked - changed,
        active_ms=ms(timings),
        idle_writes=0,
        faults=0,
        elapsed_s=round(time.monotonic() - began, 2),
    )


if __name__ == "__main__":
    print(json.dumps(run(), sort_keys=True, indent=2))
