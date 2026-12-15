"""Ten concurrent readers while the planner changes one contact preference."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from math import ceil
from pathlib import Path
import tempfile
from threading import Barrier

from office_authority import Office, Offline
from qa_backend import require
from qa_coordination import Client, loopback
from qa_dependency_map import FIELDS, PEOPLE, persons, provision, record


def batch(client, requests):
    start = Barrier(len(PEOPLE))

    def inspect(who):
        reader = Client({who: client.tokens[who]})
        reader.port = client.port
        name, params = requests[who]
        start.wait(6)
        view = reader.call(who, name, **params)
        return who, view, reader.calls[0]["ns"]

    with ThreadPoolExecutor(max_workers=len(PEOPLE)) as pool:
        rows = list(pool.map(inspect, PEOPLE))
    return {who: view for who, view, _ in rows}, {who: ns for who, _, ns in rows}


def run():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        c = provision(root)
        app = Office(root, Offline(), workers=0)
        try:
            with loopback(app, c, None):
                c.start()
                c.submit_quote()
                incoming = c.draft("order", record(dict(FIELDS, terms="60 days")))
                requests = {
                    "planner": ("flow.get", dict(doc=c.docs["plan"])),
                    "buyer": (
                        "impact.preview",
                        dict(doc=c.docs["order"], draft=incoming),
                    ),
                    "quality": ("impact.preview", dict(doc=c.docs["certificate"])),
                    "warehouse": ("impact.preview", dict(doc=c.docs["availability"])),
                    "finance": ("flow.get", dict(doc=c.docs["invoice"])),
                    "export": ("flow.get", dict(doc=c.docs["cartons"])),
                    "visitor": ("org.mine", {}),
                }
                audience = ["lead", "relief", "sales"]
                for who in audience:
                    requests[who] = ("flow.get", dict(doc=c.docs["quote"]))
                initial, _ = batch(c, requests)
                require(
                    initial["buyer"]["summary"]["recheck_jobs"] == 1,
                    "unexpected payment effect",
                )
                ledger = app.checkpoint()
                samples = []
                previous = initial
                offer = None
                for i in range(20):
                    if i % 2 == 0:
                        offer = c.contact("planner", "source", "quote", "dispatch")
                    else:
                        c.call(
                            "planner", "contact.withdraw", offer=offer, nonce=c.nonce()
                        )
                        offer = None
                    visible, observed = batch(c, requests)
                    delta = sorted(x for x in PEOPLE if visible[x] != previous[x])
                    require(delta == audience, "wrong viewers")
                    for who in audience:
                        by_slot = {
                            edge["slot"]: persons(edge["contacts"])
                            for edge in visible[who]["edges"]
                        }
                        require(
                            by_slot["dispatch"] == (["planner"] if offer else []),
                            "wrong contact",
                        )
                        require(not by_slot["date"], "unrelated recipient")
                    if not offer:
                        require(
                            visible == initial,
                            "withdrawal did not clear a previously named link",
                        )
                    samples.append(
                        dict(offered=bool(offer), ns=observed, changed=delta)
                    )
                    previous = visible
                require(app.checkpoint() == ledger + 20, "unexpected side effects")
        finally:
            app.stop()
    elapsed = sorted(t for x in samples for t in x["ns"].values())
    return dict(
        synthetic=True,
        model="off",
        external_transactions=0,
        requests={k: v[0] for k, v in requests.items()},
        simultaneous=len(PEOPLE),
        rounds=len(samples),
        reads=len(elapsed),
        p95_ns=elapsed[ceil(0.95 * len(elapsed)) - 1],
        changed_views=sum(len(x["changed"]) for x in samples),
        samples=samples,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    out = parser.parse_args().out
    values = run()
    with out.open("x") as fh:
        json.dump(values, fh, indent=2, sort_keys=True)
        fh.write("\n")
    print(
        json.dumps({k: v for k, v in values.items() if k != "samples"}, sort_keys=True)
    )
