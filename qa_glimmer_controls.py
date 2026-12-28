"""Re-run the unchanged short, coordination and sheet panels on synthetic loopback."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

from office_models import GLIMMER
from qa_glimmer import adapter, request, row_check, workloads
from qa_glimmer_monitor import watch
from qa_model_candidates import require
from qa_model_loopback import measure_one
from qa_model_workload import grade


def bench(port, root, report, action="baseline"):
    """Retain every result, including unknowns. No gold fields go to the model."""
    panels = workloads()
    require(action == "baseline", "unknown control")
    for name in ("c10", "structured", "capacity"):
        cases, _, width, schema = panels[name]
        dest = root / name
        dest.mkdir(mode=0o700)
        factory = adapter(schema)
        exact = generated = 0
        elapsed = 0
        with watch(port, dest), (dest / "rows.jsonl").open("x") as sink:
            with ThreadPoolExecutor(max_workers=width) as pool:
                for offset in range(0, len(cases), width):
                    batch = cases[offset : offset + width]
                    jobs = [(record["id"], request(record)) for record, _, _ in batch]
                    start = time.monotonic_ns()
                    pending = [
                        pool.submit(
                            measure_one,
                            key,
                            run,
                            port,
                            GLIMMER.served,
                            start,
                            True,
                            factory,
                        )
                        for key, run in jobs
                    ]
                    results = [f.result() for f in pending]
                    wall = time.monotonic_ns() - start
                    elapsed += wall / 1e9
                    for j, (event, text) in enumerate(results):
                        if name == "capacity":
                            evaluation = row_check(batch[j], text)
                            passed = evaluation["status"] == "matched"
                        else:
                            evaluation = grade(text, batch[j][1])
                            passed = evaluation.get("exact", False)
                        exact += int(passed)
                        generated += event.get("usage", {}).get("completion_tokens", 0)
                        print(
                            json.dumps(
                                dict(
                                    case=offset + j + 1,
                                    wave_ns=wall,
                                    event=event,
                                    grade=evaluation,
                                    answer_sha256=sha256(text.encode()).hexdigest()
                                    if text
                                    else None,
                                )
                            ),
                            file=sink,
                            flush=True,
                        )
                    require(
                        all(e["state"] != "unknown" for e, _ in results),
                        "transport error",
                    )
        report(
            "panel",
            name=name,
            rows=len(cases),
            correct=exact,
            tokens=generated,
            seconds=round(elapsed, 3),
            tps=round(generated / elapsed, 3),
        )
