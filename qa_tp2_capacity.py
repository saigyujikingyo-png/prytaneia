"""Optional ten-client text capacity test, separate from the two-worker Office API."""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import os
from pathlib import Path
import threading
import time

from central import encode
from inference import messages
from qa_model_candidates import parse, require, TP2_SOURCES
from qa_model_loopback import measure_one, wave_stats
from qa_tp2_office import synthetic_sheet


def sheets():
    # Each input has the same shape but independent values for the selected rows.
    for wave in range(3):
        group = []
        for desk in range(10):
            index = 10 * wave + desk
            lines = synthetic_sheet().splitlines()
            # Preserve the three-digit line keys and change the approval on every row.
            for i, line in enumerate(lines):
                fields = line.split()
                fields[4] = str(
                    10000 + (int(fields[4]) - 10000 + (index + 1) * 2017) % 89999
                )
                lines[i] = " ".join(fields)
            asked = (9, 163, 311)[(desk + wave) % 3]
            role = f"desk-{desk}"
            fact = dict(
                id=10000 + index,
                author="formal",
                topic="document",
                audience=role,
                text="\n".join(lines),
            )
            run = dict(
                owner=role,
                subject=f"File-{index}",
                facts=[fact],
                topics=["document"],
                question=f"仅返回 item {asked:03d} 的五位 approval 编号。只写五位数字，不加其他文字。",
            )
            key = sha256(encode(messages(run)).encode()).hexdigest()
            group.append((key, run, asked, lines[asked].split()[4]))
        yield group


def capacity(checkpoint, port, out, slots=10):
    require(type(slots) is int and slots in (2, 10), "capacity slots")
    limiter = threading.BoundedSemaphore(slots)
    specs = parse(TP2_SOURCES.read_bytes())
    require(checkpoint in specs and type(port) is int and 0 < port < 65536, "target")
    out.mkdir(mode=0o700, exist_ok=False)
    with (
        (out / "attempts.jsonl").open("x") as log,
        ThreadPoolExecutor(max_workers=10) as clients,
    ):

        def record(**data):
            print(encode(data), file=log, flush=True)
            os.fsync(log.fileno())

        record(
            state="declared",
            checkpoint=checkpoint,
            revision=specs[checkpoint]["revision"],
            **({"slots": slots} if slots != 10 else {}),
        )
        for wave, batch in enumerate(sheets(), 1):
            gate = threading.Barrier(11, timeout=10)

            def call(key, run):
                gate.wait()
                if slots == 10:
                    return measure_one(key, run, port, checkpoint, queued, True)
                with limiter:
                    return measure_one(key, run, port, checkpoint, queued, True)

            record(state="intent", wave=wave, ids=[e[0] for e in batch])
            responses = [clients.submit(call, k, run) for k, run, *_ in batch]
            queued = time.monotonic_ns()
            gate.wait()
            rows = []
            for (key, _, asked, want), future in zip(batch, responses, strict=True):
                event, text = future.result()
                require(event["id"] == key, "mismatched request")
                rows.append(event)
                record(
                    **event,
                    wave=wave,
                    asked=asked,
                    text=text,
                    exact=text is not None and text.strip() == want,
                )
            summary = wave_stats(rows)
            record(state="wave", wave=wave, **summary)
            require(not summary["unknown"], "unknown response, stopping")


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--slots", type=int, choices=(2, 10), default=10)
    args = parser.parse_args()
    capacity(args.checkpoint, args.port, args.out, args.slots)
