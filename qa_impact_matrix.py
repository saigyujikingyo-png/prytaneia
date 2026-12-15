"""Eight field combinations in two independent synthetic factories per mask."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from office_authority import Office, Offline
from office_tools import LocalFixtureSink
from qa_backend import require
from qa_coordination import loopback
from qa_dependency_map import DOCS, FIELDS, provision, receipt, record

# Handwritten business cases, independent of release policy and projection code.
CHANGES = (
    ("date", "2032-04-11", "quote"),
    ("pack", "pallet", "cartons"),
    ("terms", "60 days", "invoice"),
)
JOBS = sorted(job for _, _, job in CHANGES)


def exercise(mask, scoped):
    revised = dict(FIELDS, memo="internal revision")
    material = []
    for bit, (field, new, job) in enumerate(CHANGES):
        if mask & (1 << bit):
            revised[field] = new
            material.append(job)
    expected = sorted(material) if scoped else JOBS
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        client = provision(root / "data")
        app = Office(root / "data", Offline(), workers=0)
        sink = root / "fixture-sink"
        calls = client.call
        try:
            with loopback(app, client, LocalFixtureSink(sink)):
                client.start(scoped=scoped)
                client.submit_quote()
                pending = {job: client.acknowledge(job) for job in JOBS}
                source = client.docs["order"]
                candidate = client.draft("order", record(revised))
                calls("buyer", "review", doc=source, draft=candidate)
                before = {job: calls(DOCS[job][0], "briefing") for job in JOBS}
                checkpoint = app.checkpoint()
                preview = calls("buyer", "impact.preview", doc=source, draft=candidate)
                require(app.checkpoint() == checkpoint, "preview modified state")
                routes = {
                    client.label[r["doc"]]: r["effect"] for r in preview["routes"]
                }
                require(
                    len(preview["routes"]) == 3 and sorted(routes) == JOBS,
                    "incomplete preview",
                )
                predicted = sorted(j for j in JOBS if routes[j] != "unchanged")
                require(predicted == expected, "wrong forecast")
                require(
                    preview["summary"]["recheck_jobs"] == len(expected),
                    "wrong job count",
                )
                client.publish("order", candidate, pin=preview["pin"])
                outcomes = {
                    client.label[doc]: outcome
                    for doc, outcome in app.db.execute(
                        """SELECT a.doc,c.outcome FROM record_checks c
                        JOIN attestations a ON a.id=c.decision WHERE c.version=?""",
                        (client.versions["order"],),
                    )
                }
                require(
                    outcomes == (routes if scoped else {}), "durable check disagrees"
                )
                recheck = []
                accepted = []
                for job in JOBS:
                    who = DOCS[job][0]
                    doc = client.docs[job]
                    valid = calls(who, "basis.get", doc=doc)["basis"] is not None
                    after = calls(who, "briefing")
                    require((before[job] == after) == valid, "wrong workday change")
                    work = calls(who, "flow.get", doc=doc)["nodes"][0]
                    require(work["inputs_ready"] == valid, "wrong job state")
                    if not valid:
                        require(
                            "recheck" in {t["action"] for t in work["actions"]},
                            "no recheck",
                        )
                        recheck.append(job)
                        calls(who, "deliver", 409, **pending[job])
                    else:
                        receipt(client, who, pending[job], root)
                        accepted.append(job)
                require(recheck == predicted, "actual effect disagrees with preview")
                require(set(material).isdisjoint(accepted), "stale action")
                require(
                    {p.name for p in sink.iterdir()}
                    == {pending[j]["i"] for j in accepted},
                    "unexpected delivery",
                )
                return dict(
                    mask=mask,
                    material=sorted(material),
                    mode="fields" if scoped else "version",
                    forecast=predicted,
                    recheck=recheck,
                    retained_delivery=accepted,
                )
        finally:
            app.stop()


def run():
    rows = [exercise(mask, scoped) for mask in range(8) for scoped in (False, True)]
    totals = {}
    for mode in ("version", "fields"):
        records = [r for r in rows if r["mode"] == mode]
        totals[mode] = dict(
            jobs=len(records) * len(JOBS),
            rechecks=sum(len(r["recheck"]) for r in records),
            unrelated_rechecks=sum(
                len(set(r["recheck"]) - set(r["material"])) for r in records
            ),
            missed_changes=sum(
                len(set(r["material"]) - set(r["recheck"])) for r in records
            ),
            local_receipts=sum(len(r["retained_delivery"]) for r in records),
        )
    return dict(
        synthetic=True,
        external_transactions=0,
        worlds=len(rows),
        totals=totals,
        cases=rows,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    result = run()
    with parser.parse_args().out.open("x") as target:
        json.dump(result, target, indent=2, sort_keys=True)
        target.write("\n")
    print(json.dumps(result["totals"], sort_keys=True))
