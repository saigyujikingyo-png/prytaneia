"""Synthetic workload pairs. The issuer retains all assignment and scoring keys."""

import json
import random
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from office_apc import Assignment, Bound, Lease
from office_models import ProfileChat
from qa_apc_probe import Meter, one, profile
from qa_apc_review import corroborate
from qa_glimmer import FORMATS, request, row_check, workloads
from qa_glimmer_monitor import watch
from qa_glimmer_pressure import plain
from qa_model_candidates import require
from qa_model_workload import grade


def packet(host, schema=None):
    class Build(ProfileChat):
        def _request_body(self, run, measure):
            if schema == "packet":
                value = dict(run["body"])
                value.update(
                    return_token_ids=True, stream_options=dict(include_usage=True)
                )
            else:
                value = super()._request_body(run, measure)
                if schema:
                    value["response_format"] = FORMATS[schema]()
            return value

    class Scoped(Bound, Meter, Build):
        pass

    class Plain(Meter, Build):
        pass

    return Scoped if host else Plain


class Bench:
    def __init__(self, port, host, checked, out, report):
        self.port, self.host, self.checked, self.out, self.report = (
            port,
            host,
            checked,
            Path(out),
            report,
        )

    def lease(
        self,
        task,
        actor,
        *,
        adapter="benchmark",
        acl=1,
        company="synthetic",
        audience="qa",
        current=lambda: True,
    ):
        return Lease(
            Assignment(company, audience, str(actor), str(task), acl, "qa"),
            profile(self.checked, adapter),
            current,
        )

    def wave(
        self,
        pool,
        sink,
        identity,
        cases,
        *,
        schema="packet",
        score,
        protect=False,
        delay=0,
    ):
        factory = packet(self.host, schema)
        start = time.monotonic_ns()
        pending = []
        for i, (lease, run) in enumerate(cases):
            if i == 1 and delay:
                time.sleep(delay)
            pending.append(
                pool.submit(
                    one,
                    self.port,
                    self.host,
                    lease,
                    run,
                    protect=protect,
                    factory=factory,
                )
            )
        results = [item.result() for item in pending]
        end = time.monotonic_ns()
        rows = []
        for i, (row, text) in enumerate(results):
            evaluation = score(i, text)
            rows.append(
                row
                | dict(
                    slot=i, grade=evaluation, ok=bool(evaluation.get("exact", False))
                )
            )
        data = dict(wave=identity, start=start, end=end, rows=rows)
        print(json.dumps(data, separators=(",", ":")), file=sink, flush=True)
        return rows

    def panels(self):
        panels = workloads()
        for name in ("c10", "structured", "capacity"):
            cases, _, width, schema = panels[name]
            root = self.out / ("panel-" + name)
            root.mkdir(mode=0o700)
            rows = []
            with (
                ThreadPoolExecutor(max_workers=width) as pool,
                watch(self.port, root),
                (root / "data.jsonl").open("x") as sink,
            ):
                for offset in range(0, len(cases), width):
                    batch = cases[offset : offset + width]
                    jobs = [
                        (
                            self.lease(f"{name}-{offset + i}", i, adapter=name),
                            request(r),
                        )
                        for i, (r, _, _) in enumerate(batch)
                    ]

                    def assess(i, text, batch=batch, name=name):
                        accepted = corroborate(
                            request(batch[i][0]), text, sheet=name == "capacity"
                        )
                        if name == "capacity":
                            status = row_check(batch[i], text)
                            marks = status | dict(exact=status["status"] == "matched")
                        else:
                            marks = grade(text, batch[i][1])
                        require(
                            not accepted or marks.get("exact") is True,
                            "unsupported answer accepted",
                        )
                        return dict(marks, corroborated=accepted)

                    rows.extend(
                        self.wave(pool, sink, offset, jobs, schema=schema, score=assess)
                    )
            self.report(
                "panel_check",
                name=name,
                n=len(rows),
                ok=sum(x["ok"] for x in rows),
                hit=sum(x["hit"] for x in rows),
                logical=sum(x["n"] for x in rows),
            )
            require(
                not any(r["hit"] for r in rows),
                "independent tasks unexpectedly reused pages",
            )

    def paired(self, rounds=30, *, widths=(1, 2, 4, 8, 10)):
        """Always pair a new task and an immediate repeat. All desks receive the same text."""
        launch = json.loads((self.out / "launch.json").read_bytes())
        protect = launch["stage"] == "C"
        root = self.out / "pairs"
        root.mkdir(mode=0o700)
        order = [(i, w) for i in range(rounds) for w in widths]
        random.Random(33).shuffle(order)

        def assess(_, text):
            return dict(exact=text.strip() == "71245")

        with (
            ThreadPoolExecutor(max_workers=10) as pool,
            watch(self.port, root),
            (root / "data.jsonl").open("x") as sink,
        ):
            for number, (round_no, width) in enumerate(order):
                name = f"wave-{width}-{round_no}"
                body = plain(
                    "The released approval is 71245. "
                    + ("Other rows are pending. " * 65)
                    + "Only output the five digits of the released approval."
                )
                jobs = [(self.lease(name, i), {"body": body}) for i in range(width)]
                for visit in ("cold", "warm"):
                    rows = self.wave(
                        pool,
                        sink,
                        [round_no, width, visit],
                        jobs,
                        score=assess,
                        protect=protect and visit == "cold",
                    )
                    require(all(x["ok"] for x in rows), "wrong synthetic value")
                    if visit == "warm" and self.host:
                        require(all(x["hit"] > 0 for x in rows), "lost native prefix")
                    else:
                        require(not any(x["hit"] for x in rows), "cross-desk reuse")
                if number % 30 == 0 or number == len(order) - 1:
                    self.report("paired", pairs=number + 1, total=len(order))
