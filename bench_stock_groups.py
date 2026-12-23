"""Local ten-desk Office Git exercise with real loopback requests and synthetic data."""

from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil
from pathlib import Path
import sys
import tempfile
from threading import Barrier

sys.path.insert(0, str(Path(__file__).resolve().parent))
from qa_backend import require
from qa_coordination import Client
from qa_stock_groups import TEAM, VISIBLE, notified, signals, trial


def stage(f, *, conflict=False):
    rounds = 10
    cohort = Barrier(len(TEAM), timeout=8)
    before = f.provider.book.counts()
    logins = f.provider.endpoints.count("/oauth2/introspect")

    def desk(person):
        c = Client({person: f.client.tokens[person]})
        c.port = f.client.port
        first = None
        for _ in range(rounds):
            cohort.wait()
            day = c.call(person, "workday.get")
            if first is None:
                first = day
            require(day == first, "View changed under unchanged inputs")
            require(
                len(signals(day)) == int(conflict and person in VISIBLE),
                "Unexpected disclosure",
            )
        return person, first, [r["ns"] for r in c.calls]

    with ThreadPoolExecutor(len(TEAM)) as pool:
        rows = list(pool.map(desk, TEAM))
    views = {person: first for person, first, _ in rows}
    sample = {person: times for person, _, times in rows}
    times = sorted(t for run in sample.values() for t in run)
    checked = f.provider.endpoints.count("/oauth2/introspect") - logins
    require(len(times) == checked == len(TEAM) * rounds, "Missing identity check")
    require(before == f.provider.book.counts(), "Dashboard executed a business read")
    return views, dict(
        audience=notified(views),
        requests=len(times),
        verified_logins=checked,
        extra_source_reads=0,
        desk_ns=sample,
        p50_ns=times[ceil(len(times) * 0.50) - 1],
        p95_ns=times[ceil(len(times) * 0.95) - 1],
    )


def exercise():
    with tempfile.TemporaryDirectory() as d, trial(Path(d)) as f:
        results = {}
        f.offer()
        for i in (0, 1):
            f.process(i)
        solo, results["individual"] = stage(f)
        f.grant()
        group = f.plan()
        f.approve(group)
        f.offer(group)
        f.process(0)
        _, results["partial"] = stage(f)
        f.process(1)
        shared, results["complete"] = stage(f, conflict=True)
        changed = sorted(p for p in TEAM if shared[p] != solo[p])
        require(changed == list(VISIBLE), "Unrelated desk changed")
        f.provider.book.revoke(f.orders[0].scope)
        _, results["withdrawn"] = stage(f)
        for person in VISIBLE:
            f.client.call(
                person,
                "workday.trace",
                409,
                revision=shared[person]["revision"],
                ref=shared[person]["first"],
            )
        return dict(
            synthetic=True,
            operator="workday.get",
            order=list(results),
            simultaneous_desks=len(TEAM),
            changed_from_individual=changed,
            rejected_stale_links=len(VISIBLE),
            source=f.provider.book.counts(),
            stages=results,
        )


if __name__ == "__main__":
    print(json.dumps(exercise(), sort_keys=True, indent=2))
