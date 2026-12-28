"""Replay attention under an isolated Office host. No model or network by default."""

import argparse
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path

from central import encode
from office_attention import Attention
from office_attention_policy import VERSION
from office_attention_receipts import Receipts
from office_library import digest
from qa_attention_cases import ARMS, SEED, holdout, plan, workday
from qa_attention_control import control
from qa_attention_host import FORMAL, PEOPLE, SCOPES, SOURCE, START, world


class SilentFixture:
    """Deliberately uninformative protocol control. Never scored as a model."""

    def __call__(self, view, current):
        return encode(next(r for r in view["options"] if r["action"] == "SILENT"))


class Recorder:
    def __init__(self, judge):
        self.judge, self.lost = judge, False
        self.digests = []

    def __call__(self, view, current):
        self.digests.append(digest(view))
        response = self.judge(view, current)
        if self.lost:
            self.lost = False
            raise TimeoutError
        return response


def _snapshot(a):
    with a.cv:
        return (a.checkpoint(), a.db.total_changes)


def _state(observer):
    rows = []
    for s in SCOPES:
        for row in observer.inspect(s):
            item = dict(row, recipient="coordinator" if s == SCOPES[0] else "planning")
            if item["due"] is not None:
                item["due"] -= START
            rows.append(item)
    return rows


def _inject(observer, recorder, fault):
    if fault in ("revoke", "regrant_new_epoch", "replace_stock"):
        return  # The authorized Office writer changed the original already.
    if fault == "budget_zero":
        observer.turns.remaining = 0
    elif fault == "foreground_busy":
        observer.foreground(True)
    elif fault == "model_unknown":
        recorder.lost = True
    else:
        raise ValueError("Unknown injection")


def _shadow(events, arm, judge):
    """Hold each captured batch until the end of its input slot.

    The next business event cannot be observed until the prior slot commits.
    A test barrier may interleave a controlled change in the open slot.
    """
    recorder = Recorder(judge)
    stats = Counter()
    trace, lost, faults = [], set(), []
    with world() as h:
        receipts = Receipts(Path(h.path).parent / "attention.sqlite")

        def attach():
            return Attention(
                h.a,
                SCOPES,
                enabled=True,
                mode=arm,
                judge=recorder if judge else None,
                receipts=receipts,
            )

        def account(observer):
            peaks = ("max_priority_milli", "peak_backlog", "peak_impact_milli")
            for k, v in observer.stats.items():
                stats[k] = max(stats[k], v) if k in peaks else stats[k] + v

        observer = attach()
        held = None

        def record():
            rows = _state(observer)
            trace.append(
                dict(
                    at=h.at,
                    candidates=rows,
                    backlog=observer.backlog,
                    attempts=len(recorder.digests),
                    incomplete=len(observer.incomplete),
                )
            )

        def commit():
            nonlocal held
            if held:
                item, prepared = held
                observer.finish(item, prepared)
                held = None
            if not observer.turns.busy and observer.turns.remaining:
                observer.drain()
            record()

        for ev in events:
            op = ev["op"]
            if held and op != "inject":
                before = _snapshot(h.a)
                commit()
                if _snapshot(h.a) != before:
                    raise AssertionError("Attention altered Office")
            h.advance(ev["at"])
            if op == "restart":
                if observer.turns.running:
                    raise RuntimeError("Restart with active judge")
                account(observer)
                lost.update(observer.turns.unknown)
                observer.close()
                before = h.a.checkpoint()
                h.restart()
                if before != h.a.checkpoint():
                    raise AssertionError("Restart mutated business ledger")
                observer = attach()
                stats["restarts"] += 1
            changed = h.business(ev)
            if op == "inject":
                fault = ev["fault"]
                _inject(observer, recorder, fault)
                held_at_barrier = held is not None
            elif op == "foreground":
                observer.foreground(ev["busy"])
            elif op == "settle":
                observer.foreground(False)
                for ticket in observer.turns.unknown:
                    if receipts.status(ticket) != "unknown":
                        raise AssertionError("Lost receipt changed status")
                    observer.stats["status_queries"] += 1
            before = _snapshot(h.a)
            if changed and op in FORMAL:
                observer.formal(PEOPLE[ev["actor"]] if "actor" in ev else "clerk")
            if op == "inject":
                previous = observer.stats.copy()
                commit()
                attempts = observer.stats - previous
                hit = bool(
                    held_at_barrier
                    and (
                        attempts["stale_blocked"]
                        or attempts["budget_rejected"]
                        or attempts["foreground_deferred"]
                        or attempts["unknown"]
                    )
                )
                faults.append(dict(fault=fault, hit=hit))
                recorder.lost = False
            elif op in SOURCE:
                observer.capture()
                if not observer.turns.busy:
                    claim = observer.claim()
                    if claim:
                        held = (claim, observer.prepare(claim))
                elif observer.backlog:
                    observer.stats["foreground_deferred"] += 1
                if not held:
                    record()
            else:
                observer.drain()
                record()
            if _snapshot(h.a) != before:
                raise AssertionError("Observer wrote to business ledger")
        if held:
            before = _snapshot(h.a)
            commit()
            if _snapshot(h.a) != before:
                raise AssertionError("Attention altered Office")
        account(observer)
        lost.update(observer.turns.unknown)
        if (
            h.a.one("SELECT 1 FROM sqlite_master WHERE name='central_notices'")
            or observer.turns.running
        ):
            raise AssertionError("Unisolated shadow or unfinished request")
        observer.close()
        if observer.backlog or observer.active or observer.results or observer.repeats:
            raise AssertionError("Leftover shadow references")
    return dict(
        trace=trace,
        stats=dict(stats),
        unknown_outstanding=len(lost),
        injected=faults,
        prompts=recorder.digests,
    )


def replay(events, arm, judge=None):
    """Input side only. Each arm replays #34 in its own untouched control root."""
    if arm not in (*ARMS, "structured") or not events:
        raise ValueError("Expected a replay stream and policy")
    official = control(events)
    shadow = (
        _shadow(events, arm, judge)
        if arm != "rules"
        else dict(trace=[], stats={}, injected=[], prompts=[], unknown_outstanding=0)
    )
    final = shadow["trace"][-1] if shadow["trace"] else {}
    candidates = final.get("candidates", [])
    target = official["state"]["target"]
    if shadow["unknown_outstanding"]:
        target = "unknown"
    elif final.get("incomplete"):
        target = "incomplete"
    elif final.get("backlog"):
        target = "pending"
    elif target == "none" and candidates:
        target = candidates[0]["kind"]
    attempts = len(shadow["prompts"])
    fixture = isinstance(judge, SilentFixture)
    return dict(
        arm=arm,
        policy=VERSION,
        synthetic=True,
        target=target,
        control=official,
        shadow=shadow,
        callback_attempts=attempts,
        offline=judge is None or fixture,
        fixture_calls=attempts if fixture else 0,
        model_requests=0 if judge is None or fixture else None,
        tokens=None,
        gpu_busy_s=None,
        foreground_latency_ms=None,
    )


def streams(suite):
    if suite in ("dev", "all"):
        yield from plan()
    if suite in ("holdout", "all"):
        yield from holdout()
    if suite in ("day", "all"):
        for arm in ARMS:
            yield dict(case="D01", arm=arm, events=workday(), seed=SEED)


def run(suite, arm=None, judge=None):
    for r in streams(suite):
        if arm and r["arm"] != ("rules" if arm == "structured" else arm):
            continue
        result = replay(deepcopy(r["events"]), arm or r["arm"], judge)
        yield dict(case=r["case"], input_digest=digest(r["events"]), **result)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--suite", choices=("dev", "holdout", "day", "all"), default="dev")
    p.add_argument("--arm", choices=(*ARMS, "structured"))
    p.add_argument("--jsonl", action="store_true")
    p.add_argument(
        "--fixture",
        action="store_true",
        help="Explicitly exercise the silent protocol control",
    )
    args = p.parse_args()
    rows = run(args.suite, args.arm, SilentFixture() if args.fixture else None)
    if args.jsonl:
        for row in rows:
            print(encode(row), flush=True)
    else:
        from qa_attention_review import summarize

        print(
            json.dumps(
                summarize(list(rows)), ensure_ascii=False, indent=2, sort_keys=True
            )
        )


if __name__ == "__main__":
    main()
