"""One in-memory event stream, using the original observer and the Office writer.

The caller may inject a bounded in-process solver. The standalone default is
always a script. There is no transport, employee input, daemon or send surface.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from clock_runtime import ROOT, require
from office_library import digest
from office_observer import Observer
from office_publication import PublicationTurn
from office_quiet import Evidence
from office_resume import DAY
from qa_quiet import QA_PROJECT, Clock, lab
import synthetic_supply


ACTOR = "qa"
REF = digest("synthetic-input")


class Bridge:
    """A fixed synthetic scope. Optional receipt checks cannot select a subject."""

    def __init__(self, clock, case):
        self.provider, self.source = synthetic_supply.make(
            ACTOR, QA_PROJECT, REF, clock, Evidence, case=case)
        self.receipt = None

    def inquiry(self, actor, project, ref):
        inquiry = self.provider.inquiry(actor, project, ref)
        if self.receipt is not None and inquiry is not None:
            return self.receipt.checked(inquiry)
        return inquiry


def _row(f):
    return f.app.one(
        """SELECT route,ref,case_id,version,decision,revision,question,probe,gap,refs,
                  valid_until,wake,generation,seen FROM focus WHERE ref=?""", (REF,))


def _arm(f, solver):
    f.host.connection("model", True)
    observer = Observer(f.host, solver)
    return observer, PublicationTurn(observer, ACTOR, REF)


def _release(f, listener, bridge, number, label):
    """Only a controlled change is published. No call to scan, wake or step."""
    host = f.host
    ready = Event()
    source = bridge.source
    reads = len(source.calls)
    require(not f.spaces._live and not f.desks and not host.frames)
    event = dict(source="authority" if label == "revoked" else "evidence",
                 event="notice-"+str(number), ref=REF)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with host.foreground():
            result = pool.submit(listener.wait_once, 3, ready)
            require(ready.wait(2), "Listener did not arm")
            with f.app.cv:
                source.change(label)
                seq = host.changed(**event)
                require(host.changed(**event) == seq)
            require(len(source.calls) == reads and not result.done(),
                    "Optional investigation started during foreground work")
        outcome = result.result(timeout=125)
    require(not host.frames and not f.spaces._live)
    return outcome, seq, source.calls[reads:], event


def _snapshot(f, observer, bridge, number, label, aliases, listener):
    outcome, seq, calls, event = _release(f, listener, bridge, number, label)
    row = _row(f)
    require(row and row["decision"] == outcome and row["seen"] == seq,
            "Missing or unrelated evidence revision")
    trace = f.app.one(
        """SELECT seen,revision,decision,steps,refs FROM focus_log
           WHERE route=? AND ref=? AND generation=?""",
        (row["route"], REF, row["generation"]))
    require(trace and trace["decision"] == outcome and trace["seen"] == seq
            and trace["revision"] == row["revision"])
    actions = json.loads(trace["steps"])
    require([name for name in actions if name in synthetic_supply.TOOLS] == calls)
    # Re-delivery of this same notice after commit must not create a new turn.
    before = len(bridge.source.calls)
    require(f.host.changed(**event) == seq and listener.wait_once(0) is None)
    require(before == len(bridge.source.calls) and row == _row(f))
    require(not f.host.frames and not f.spaces._live)
    key = row["case_id"]
    if outcome in ("open", "reopened", "resolved"):
        require(key and row["question"] and row["probe"] and row["refs"])
        require(f.clock() < row["wake"] <= row["valid_until"])
        require(dict(json.loads(row["refs"])) == dict.fromkeys(calls, row["revision"]))
    if outcome == "revoked":
        require(not row["wake"] and not row["refs"] and not row["question"])
    return dict(trigger=seq, label=label, state=outcome,
                case=aliases.setdefault(key, len(aliases)+1) if key else None,
                version=row["version"], steps=actions, reads=calls, gap=row["gap"],
                evidence=(row["revision"] or "")[:12], recheck_at=row["wake"],
                metadata=bool(row["question"] and row["probe"]),
                changed_while_closed=True, foreground_yield=True, duplicate_silent=True,
                synthetic_frames=len(f.host.frames))


def run(solver, labels=("short", "earlier", "late"), *, tapes=None, revoke=True,
        rollover=False):
    """Each publication gets one finite waiting turn. Host owns all authority.

    A frozen replay uses the original fixture epoch. Advancing the clock is
    separately exercised with live synthetic evidence, never by rewriting a tape.
    """
    require(callable(solver) and 1 <= len(labels) <= 3)
    require(all(case in synthetic_supply.CASES and case not in ("revoked", "offline")
                for case in labels))
    require(len(set(labels)) == len(labels))
    require(not tapes or not rollover)
    aliases, timeline = {}, []
    clock = Clock()
    bridge = Bridge(clock, labels[0])

    def publish(f, observer, listener, label):
        tape = tapes[label] if tapes and label != "revoked" else None
        if tape:
            solver.use(tape)
            bridge.receipt = tape
        else:
            bridge.receipt = None
        row = _snapshot(f, observer, bridge, len(timeline)+1, label, aliases, listener)
        if tape:
            tape.accept(row)
        timeline.append(row)

    def withdraw(f, observer, turn):
        if revoke:
            publish(f, observer, turn, "revoked")
            require(observer.next_at() is None)
        observer.disable()

    with TemporaryDirectory(dir=ROOT, prefix=".event-") as directory:
        root = Path(directory) / "office"
        with lab(root, clock, bridge) as f:
            observer, listener = _arm(f, solver)
            # No placeholder material, candidate, prompt or task before a notice.
            require(listener.wait_once(0) is None and not bridge.source.calls and not _row(f))
            for label in labels[:2]:
                publish(f, observer, listener, label)
            if len(labels) < 3:
                withdraw(f, observer, listener)
            else:
                observer.disable()

        if len(labels) == 3:
            if rollover:
                clock.now += DAY
            with lab(root, clock, bridge, resume=True) as f:
                observer, listener = _arm(f, solver)
                # A real ledger reopen restores the already registered subject.
                # The foreground fence prevents a stale replay until publication.
                publish(f, observer, listener, labels[2])
                timeline[-1]["after_ledger_reopen"] = True
                withdraw(f, observer, listener)
    return timeline


if __name__ == "__main__":
    from test_office_observer import Script
    peer = Script()
    timeline = run(peer, rollover=True)
    require([r["state"] for r in timeline] == ["open", "resolved", "reopened", "revoked"])
    require([r["version"] for r in timeline] == [1, 2, 3, 3])
    require(peer.calls == 15 and all(r["case"] == 1 for r in timeline))
    print(json.dumps(dict(peer="scripted", synthetic=True, real_model_calls=0,
                          user_turns=0, external_sends=0, simulated_rollover=True,
                          trajectory=timeline), sort_keys=True))
