"""Local HTTP only. Ten authenticated synthetic desks read the same seven stages."""

from concurrent.futures import ThreadPoolExecutor
from math import ceil
from pathlib import Path
import sys
import tempfile
from threading import Barrier

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from qa_backend import require
from qa_coordination import Client
from qa_delivery_watch import LATE, SHORT, VALUES, Workshop, warnings
from qa_order_signals import STAFF


def measure(f, alert):
    barrier = Barrier(len(STAFF), timeout=10)
    before = f.app.checkpoint()

    def desk(person):
        c = Client({person: f.client.tokens[person]})
        c.port = f.client.port
        first = None
        for _ in range(10):
            barrier.wait()
            view = c.call(person, "workday.get")
            if first is None:
                first = view
            require(first == view, "View drift")
            require(
                len(warnings(view["briefing"]["items"]))
                == int(alert and person == "sales"),
                "Recipient or cardinality changed",
            )
        return person, first, [row["ns"] for row in c.calls]

    with ThreadPoolExecutor(len(STAFF)) as pool:
        result = list(pool.map(desk, STAFF))
    require(f.app.checkpoint() == before, "Unexpected business write")
    views = {person: view for person, view, _ in result}
    samples = {person: times for person, _, times in result}
    times = sorted(n for row in samples.values() for n in row)
    require(len(times) == 100, "Incomplete run")
    return views["sales"], dict(
        review=[p for p, v in views.items() if warnings(v["briefing"]["items"])],
        requests=len(times),
        desk_ns=samples,
        p50_ns=times[ceil(len(times) * 0.50) - 1],
        p95_ns=times[ceil(len(times) * 0.95) - 1],
    )


def exercise():
    with tempfile.TemporaryDirectory() as d, Workshop(Path(d)).session() as f:
        rows = {}

        def stage(name, expected=False):
            sales, rows[name] = measure(f, expected)
            return sales

        f.initial()
        first = stage("aligned")
        f.update("arrival", LATE, share=False)
        require(stage("local_only") == first, "Private result leaked")
        f.release("arrival")
        alert = stage("parts", True)
        f.update("available", SHORT)
        require(stage("both", True) == alert, "Extra cause leaked")
        f.update("arrival", VALUES["arrival"])
        require(stage("stock", True) == alert, "Cause change leaked")
        f.release("demand", share=False)
        require(stage("withdrawn") == first, "Stale warning")
        f.release("demand")
        f.update("ready", "2032-04-12")
        confirmed = stage("confirmed_late")
        require(
            any(
                row.get("comparison") == "shipment" and row["action"] == "coordinate"
                for row in confirmed["briefing"]["items"]
            ),
            "Lost direct discrepancy",
        )
        return dict(
            synthetic=True,
            operation="workday.get",
            simultaneous_desks=len(STAFF),
            rounds_per_stage=10,
            order=list(rows),
            stages=rows,
        )


if __name__ == "__main__":
    print(encode(exercise()))
