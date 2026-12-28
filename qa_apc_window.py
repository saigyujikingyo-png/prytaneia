"""Isolated pressure replay. Only the signed synthetic generator builds input.
The usual 128 KiB SSE event limit remains in effect. Do not return prompt IDs
for very long inputs. Check the full template count locally against the engine.
"""

from __future__ import annotations
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor


def encode_inputs(weights, plans):
    import office_models

    return json.loads(
        subprocess.run(
            [
                sys.executable,
                "-IB",
                str(Path(__file__).resolve()),
                str(weights),
                str(Path(office_models.__file__).resolve().parent),
            ],
            input=json.dumps(plans).encode(),
            capture_output=True,
            check=True,
            timeout=240,
            env={
                **os.environ,
                "CUDA_VISIBLE_DEVICES": "",
                "TOKENIZERS_PARALLELISM": "false",
                "OMP_NUM_THREADS": "1",
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
            },
        ).stdout
    )


def fixture(tok, size, ident):
    from qa_glimmer_pressure import context, count, plain

    if size in (7808, 32384, 294528):
        return context(tok, size + 384, ident)
    if size not in (390, 531, 3809) or not 1 <= ident < 10000:
        raise ValueError("unreviewed input")
    key = str(12000 + (ident * 9239) % 65000)

    def make(n):
        return plain(
            f"Synthetic ticket D{ident:04}. "
            + " x" * n
            + f" Final release label {key}. Repeat the five digits only."
        )

    n = size - count(tok, make(0))
    for _ in range(4):
        body = make(n)
        actual = count(tok, body)
        if actual == size:
            return body, key, size
        n += size - actual
    raise ValueError("length mismatch")


def run_trial(bench, waves):
    from office_apc import Bound, digest
    from office_models import ProfileChat
    from qa_apc_probe import Meter
    from qa_glimmer_monitor import watch
    from qa_model_candidates import require

    class Timed(Meter, ProfileChat):
        def _request_body(self, run, measure):
            return dict(run["body"])

        def _decode_event(self, payload, prior_id):
            event, current = super()._decode_event(payload, prior_id)
            if event.get("usage"):
                require(self.usage is None, "duplicate final report")
                self.usage = event["usage"]
            return event, current

    class Scoped(Bound, Timed):
        pass

    plans = sorted({(n, i) for _, items, _ in waves for n, i, _ in items})
    samples = encode_inputs(bench.weights, plans)
    book = dict(zip(plans, samples, strict=True))

    def trial(row, begin):
        n, i, owner = row
        body, want, actual = book[(n, i)]
        require(actual == n and "return_token_ids" not in body, "bad length")
        lease = bench.lease(
            "item-" + str(i), str(owner), adapter="pressure", company=f"org{owner % 2}"
        )
        cls = Scoped if bench.host else Timed
        engine = cls(f"http://127.0.0.1:{bench.port}/v1", "glimmer")
        engine.first = engine.usage = engine.seen = None
        slots = []
        engine.timeout = (
            3600
            if n >= 32768
            else (320 if bench.checked.get("window_trial") == "mixed294" else 150)
        )
        if bench.host:
            engine.bind_host(bench.host, lambda _: (lease, False, slots.append))
        start = time.monotonic_ns()
        text = engine.generate(dict(body=body), lambda: True)
        end = time.monotonic_ns()
        usage = engine.usage
        hit = engine.seen.get("cached_tokens") if bench.host else 0
        require(
            usage and usage["prompt_tokens"] == n and type(hit) is int and 0 <= hit < n,
            "length disagreement",
        )
        require(
            engine.first
            and start <= engine.first <= engine.last <= end
            and usage["completion_tokens"] > 0,
            "empty",
        )
        return dict(
            owner=owner,
            i=i,
            n=n,
            ok=text.strip() == want,
            expected=digest(want),
            answer=digest(text.strip()),
            hit=hit,
            input_hash=digest(body),
            prefill=n - hit,
            out=usage["completion_tokens"],
            start=start,
            first=engine.first,
            last=engine.last,
            end=end,
            submitted=begin,
            trace=slots[0] if slots else None,
        )

    with (
        ThreadPoolExecutor(max_workers=10) as pool,
        (bench.out / "pressure.jsonl").open("x") as sink,
    ):
        for name, items, delay in waves:
            label = name.replace("-", "_")
            series = bench.out / (label + ".samples")
            series.mkdir(mode=0o700)
            with watch(bench.port, series):
                pending = []
                begin = time.monotonic_ns()
                for idx, item in enumerate(items):
                    if idx == 1 and delay:
                        time.sleep(delay)
                    pending.append(pool.submit(trial, item, time.monotonic_ns()))
                rows = [job.result() for job in pending]
                ended = time.monotonic_ns()
            print(
                json.dumps(dict(wave=name, rows=rows, start=begin, end=ended)),
                file=sink,
                flush=True,
            )
            ok = sum(int(r["ok"]) for r in rows)
            bench.report(
                "pressure",
                wave=name,
                ok=ok,
                n=len(rows),
                hit=sum(r["hit"] for r in rows),
                seconds=round((ended - begin) / 1e9, 3),
            )
            if "hot" in name:
                require(
                    not bench.host or all(r["hit"] > 0 for r in rows),
                    "hot same-task miss",
                )
            else:
                require(not any(r["hit"] for r in rows), "cross-scope or cold hit")


def pressure(bench):
    rows = []
    for group, n in enumerate((390, 531, 3809, 7808)):
        rows.append(("single-" + str(n), [(n, 100 + group, 0)], 0))
    rows += [
        (
            "one-long-nine-short",
            [(7808, 201, 0)] + [(390, 201 + i, i) for i in range(1, 10)],
            0.15,
        ),
        ("ten-short", [(390, 220 + i, i) for i in range(10)], 0),
        ("ten-long", [(7808, 240 + i, i) for i in range(10)], 0),
        ("ten-long-hot", [(7808, 240 + i, i) for i in range(10)], 0),
        ("other-reader", [(7808, 240 + i, i + 10) for i in range(10)], 0),
    ]
    run_trial(bench, rows)


def mixedcheck(bench):
    run_trial(
        bench,
        [
            ("mixed-short", [(531, 315, 1)], 0),
            ("mixed-32", [(32384, 308, 0)], 0),
            ("mixed-32-hot", [(32384, 308, 0)], 0),
            ("new-reader", [(32384, 308, 2)], 0),
            (
                "mixed-one-long",
                [(32384, 402, 0)] + [(390, 402 + i, i) for i in range(1, 10)],
                0.15,
            ),
        ],
    )


def longcheck(bench):
    run_trial(
        bench,
        [
            ("long", [(294528, 501, 0)], 0),
            ("long-hot", [(294528, 501, 0)], 0),
            (
                "long-nine",
                [(294528, 521, 0)] + [(390, 521 + i, i) for i in range(1, 10)],
                0.15,
            ),
        ],
    )


def capacity(bench):
    import re
    from qa_model_candidates import require

    # Use the capacity for this window. The separate 32K engine reported
    # a very different block budget despite the same KV dtype.
    log = (bench.out / "vllm.log").read_text(errors="replace")
    caps = re.findall(
        r"Maximum concurrency for 294,?912 tokens per request: ([0-9.]+)x",
        log,
    )
    require(caps and min(map(float, caps)) >= 11, "insufficient KV headroom")
    run_trial(bench, [("long-ten", [(294528, 650 + i, i) for i in range(10)], 0)])


if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).resolve().parent), sys.argv[2]]
    from transformers import AutoTokenizer

    tok = AutoTokenizer.from_pretrained(
        sys.argv[1], local_files_only=True, trust_remote_code=False
    )
    print(json.dumps([fixture(tok, *x) for x in json.load(sys.stdin)]))
