"""Ten simultaneous synthetic desks. Local HTTP, TLS and a fixed business clock."""

from contextlib import ExitStack
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_stock_groups import stage
from qa_backend import require
from qa_stock_groups import TEAM, VISIBLE
from qa_stock_handover import SCOPE, Shifts, active, private, provision, review, take


def exercise():
    with tempfile.TemporaryDirectory() as d, ExitStack() as stack:
        shifts = Shifts(Path(d), stack)
        results = {}

        def measure(f, name, *, conflict=False, priority=(), personal=()):
            rows, elapsed = stage(f, conflict=conflict)
            due_to_act = active(rows)
            reminded = sorted(who for who, day in rows.items() for _ in private(day))
            require(
                due_to_act == list(priority) and reminded == list(personal),
                "incorrect shift audience",
            )
            results[name] = dict(elapsed, priority=due_to_act, private=reminded)
            return rows

        with shifts.shift() as f:
            shifts.load(f)
            f.pair(review_scope=SCOPE)
            first = measure(f, "open", conflict=True, priority=VISIBLE)
            prior = take(f, "lead", shifts.now + 12 * 3600, "evening")["case"]
            working = measure(f, "handling", conflict=True, priority=["lead"])
            unaffected = [p for p in TEAM if first[p] == working[p]]
            require(
                set(unaffected) == set(TEAM) - set(VISIBLE), "unrelated desk changed"
            )
            pin = review(f, "lead", prior)["handoff_pin"]
            f.client.call(
                "lead", "followup.handoff", case=prior, pin=pin, nonce="end-shift"
            )
            measure(f, "offered", conflict=True, priority=VISIBLE)
            case = take(f, "editor", shifts.now + 12 * 3600, "next")["case"]
        shifts.advance(13 * 3600)
        with shifts.shift() as f:
            measure(f, "morning", priority=["editor"], personal=["editor"])
            shifts.load(f)
            provision(f, available="52", replace_grants=False)
            f.process(0)
            measure(f, "one_of_two", priority=["editor"], personal=["editor"])
            f.process(1)
            measure(f, "verified", priority=["editor"], personal=["editor"])
            proof = review(f, "editor", case)["proof"]
            f.client.call(
                "editor", "followup.finish", case=case, proof=proof, nonce="verified"
            )
            measure(f, "reviewed")
        totals = shifts.provider.book.counts()
        require(totals["spent"] == totals["verified"] == 4, "unexpected stock requests")
        return dict(
            synthetic=True,
            operation="workday.get",
            order=list(results),
            simultaneous_desks=len(TEAM),
            unaffected_on_take=len(unaffected),
            source=totals,
            stages=results,
        )


if __name__ == "__main__":
    print(json.dumps(exercise(), indent=2, sort_keys=True))
