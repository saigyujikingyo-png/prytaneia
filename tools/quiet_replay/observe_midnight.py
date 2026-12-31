"""Finite, cancellable local midnight rehearsal. Never launched on import."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import sys
from tempfile import TemporaryDirectory, mkstemp
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from clock_runtime import ROOT, require
from office_library import digest
from office_observer import Observer
from office_quiet import Evidence
from office_resume import DAY, ZONE, start
from qa_quiet import QA_PROJECT, Clock, Readings, lab
import synthetic_supply
from test_office_observer import Script


SUBJECT = digest("synthetic-material")


class Interrupted(Exception):
    pass


def midnight(epoch):
    """Start only shortly before the rehearsal business day changes."""
    boundary = start(epoch) + DAY
    require(120 <= boundary - epoch <= 13 * 60, "Outside 23:47–23:58 UTC+08:00")
    return boundary


class Wall:
    simulated = False

    def __init__(self):
        self.anchor = time.monotonic()
        self.wall = time.time()
        self.stopped = False

    def __call__(self):
        return int(time.time())

    def stop(self, *_):
        self.stopped = True

    def guard(self, limit):
        if self.stopped:
            raise Interrupted
        elapsed = time.monotonic() - self.anchor
        require(0 <= elapsed <= 840 and self() < limit, "Finite window ended")
        require(abs(time.time() - self.wall - elapsed) < 3, "Clock discontinuity")

    def move(self, observer, target, limit):
        while self() < target:
            self.guard(limit)
            observer.wait_once(max(0, min(5, target - time.time())))
        self.guard(limit)
        observer.wait_once(0)
        require(self() - target <= 3, "Missed an observed checkpoint")


class Simulated(Clock):
    simulated = True
    stopped = False

    def guard(self, limit):
        if self.stopped:
            raise Interrupted
        require(self.now < limit)

    def move(self, observer, target, limit):
        require(self.now <= target)
        for _ in range(20):
            self.guard(limit)
            choices = (target, observer.next_at(), observer.host.health()["next_at"])
            self.now = max(self.now, min(t for t in choices if t is not None))
            observer.wait_once(0)
            if self.now == target:
                return
        raise ValueError("Clock failed to reach a checkpoint")


class Sources(Readings):
    """Only the pinned in-memory provider may supply the discovery view."""

    def __init__(self, clock):
        super().__init__(clock)
        self.provider, self.source = synthetic_supply.make(
            "qa", QA_PROJECT, SUBJECT, clock, Evidence, case="short")

    def inquiry(self, actor, project, ref):
        return self.provider.inquiry(actor, project, ref)


def _facts(a):
    return a.one("SELECT case_id,version,decision FROM focus WHERE ref=?", (SUBJECT,))


def _check_case(a, ident, version, state):
    record = _facts(a)
    require(record and record["case_id"] == ident and record["version"] == version
            and record["decision"] == state, "Unexpected private case transition")


def _job(f, job):
    return f.app.one(
        """SELECT j.state,i.ticket,r.result FROM quiet_jobs j
           LEFT JOIN central_reasons i ON i.matter=j.id
           LEFT JOIN central_results r USING(ticket) WHERE j.id=?""", (job,))


def _enter(f, model):
    require(not f.spaces._live and set(f.host.health()["offline"]) == {"model"})
    f.host.connection("model", True)
    observer = Observer(f.host, model)
    observer.watch("qa", SUBJECT)
    return observer


def run(clock, emit):
    """No daemon, external connection, production identity or model call."""
    begin = clock()
    boundary = midnight(begin)
    limit = boundary + 45
    started = time.monotonic()
    marks = []
    source = Sources(clock)
    peer = Script()

    def log(stage, **fields):
        clock.guard(limit)
        marks.append(stage)
        emit(dict(stage=stage, at=datetime.fromtimestamp(clock(), ZONE).isoformat(),
                  relative=clock()-boundary, simulated=clock.simulated,
                  wall_ms=round((time.monotonic()-started)*1000, 1), **fields))

    log("start", peer="scripted", endpoint="memory", real_model_calls=0)
    with TemporaryDirectory(dir=ROOT, prefix=".clock-") as folder:
        store = Path(folder) / "office"
        with lab(store, clock, source) as f:
            # Explicit confirmation uses synthetic sessions for registration.
            # Close every desk before the first observed publication.
            due = []
            for actor, label, target in (("qa", "first", boundary),
                                         ("qa", "second", boundary),
                                         ("planner", "lost", boundary-60),
                                         ("clerk", "early", boundary)):
                job, when = f.schedule(actor=actor, label=label, delay=target-clock())
                require(when == target)
                due.append(job)
            f.shut_desks()
            host = f.host
            observer = _enter(f, peer)
            log("desks_closed", registered=len(due), live_desks=len(f.spaces._live))
            with host.foreground():
                event = dict(source="evidence", ref=SUBJECT, event="released-one")
                position = host.changed(**event)
                observer.wait_once(0)
                require(not peer.calls and not host.frames, "Foreground did not preempt")
            require(observer.wait_once(0) == "open" and not f.spaces._live)
            case = _facts(f.app)["case_id"]
            require(case and peer.calls == 5)
            require(host.changed(**event) == position)
            observer.wait_once(0)
            require(peer.calls == 5 and not host.frames)
            log("private_open", version=1, duplicate_silent=True, yielded=True,
                synthetic_steps=peer.calls)

            clock.move(observer, boundary-90, limit)
            source.source.change("earlier")
            host.changed(source="evidence", ref=SUBJECT, event="released-two")
            observer.wait_once(0)
            _check_case(f.app, case, 2, "resolved")
            ref = source.change("clerk", "early", "done")
            host.changed(source="evidence", ref=ref, event="finished-before-due")
            observer.wait_once(0)
            require(_job(f, due[3])["state"] == "done")
            log("resolved_before_due", version=2, suppressed=1)

            def drop(point):
                if point == "quiet.admitted":
                    raise OSError

            f.app.fault = drop
            clock.move(observer, boundary-60, limit)
            lost = _job(f, due[2])
            require(lost["result"] == "unknown" and len(host.frames) == 1)
            ticket = lost["ticket"]
            require(host.unsettled() == (ticket,))
            log("unknown", admitted_to_memory=1, unsettled=1)
            clock.move(observer, boundary-40, limit)
            observer.disable()

        with lab(store, clock, source, resume=True) as f:
            host = f.host
            observer = _enter(f, peer)
            observer.wait_once(0)
            require(host.lookup(ticket).result == "unknown" and not host.frames)
            _check_case(f.app, case, 2, "resolved")
            require(host.health()["next_at"] == boundary and observer.next_at() == boundary)
            log("recovered", recovery_ms=round(host.health()["recovery"]*1000, 2),
                original_ticket_only=True, next_in=boundary-clock())
            clock.move(observer, boundary, limit)
            require(start(clock()) == boundary and len(host.frames) == 1)
            r1, r2 = (_job(f, item) for item in due[:2])
            require(r1["ticket"] and r1["ticket"] == r2["ticket"] and r1["result"] == "accepted")
            require(_job(f, due[3])["ticket"] is None and host.unsettled() == (ticket,))
            require(peer.calls == 10 and not f.spaces._live)
            log("midnight", admitted_to_memory=1, coalesced=2, late_seconds=clock()-boundary,
                unknown_replayed=False, no_user_turn=True)
            clock.move(observer, boundary+5, limit)
            observer.disable()

        with lab(store, clock, source, resume=True) as f:
            host = f.host
            observer = _enter(f, peer)
            observer.wait_once(0)
            require(not host.frames and host.lookup(ticket).result == "unknown")
            require(host.lookup(r1["ticket"]).result == "accepted")
            clock.move(observer, boundary+10, limit)
            source.source.change("late")
            renewed = dict(source="evidence", ref=SUBJECT, event="released-three")
            cursor = host.changed(**renewed)
            observer.wait_once(0)
            _check_case(f.app, case, 3, "reopened")
            require(peer.calls == 15 and host.changed(**renewed) == cursor)
            observer.wait_once(0)
            log("reopened", same_registration=True, version=3, synthetic_steps=peer.calls)
            clock.move(observer, boundary+15, limit)
            source.source.change("revoked")
            host.changed(source="authority", ref=SUBJECT, event="withdrawn")
            observer.wait_once(0)
            _check_case(f.app, case, 3, "revoked")
            require(not host.frames and peer.calls == 15 and not f.spaces._live)
            require(not host.health()["backlog"] and host.unsettled() == (ticket,))
            require(observer.next_at() is None and host.health()["next_at"] is None)
            observer.disable()
            log("withdrawn", queued=0, unknown_in_fixture=1, replayed=0)
        require(start(begin) != start(clock()))
    log("complete", case_versions=[1, 2, 3], external_sends=0, live_model_calls=0,
        clock_seconds=clock()-begin, ledger_reopens=2, synthetic_ledger_removed=True)
    return marks


def main():
    require(sys.argv[1:] == ["--watch-midnight"],
            "Use --watch-midnight for the bounded foreground run")
    clock = Wall()
    midnight(clock())
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fd, path = mkstemp(prefix="observation-"+stamp+"-", suffix=".jsonl", dir=ROOT)
    print("Observation", Path(path).name, flush=True)
    signal.signal(signal.SIGTERM, clock.stop)
    signal.signal(signal.SIGINT, clock.stop)
    with os.fdopen(fd, "w", encoding="utf8") as log:
        def emit(row):
            line = json.dumps(row, ensure_ascii=True, sort_keys=True, allow_nan=False)
            log.write(line + "\n")
            log.flush()
            os.fsync(log.fileno())
            print(line, flush=True)
        try:
            run(clock, emit)
        except Interrupted:
            emit(dict(stage="stopped", complete=False))
            return 130
        except Exception as error:
            emit(dict(stage="failed", reason=type(error).__name__, complete=False))
            return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(2)
