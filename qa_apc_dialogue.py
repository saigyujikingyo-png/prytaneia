"""R14. Actual pinned Codex compaction, local tools, and Glimmer over private pipes.

The CLI and the GPU worker can run on different synthetic machines. The only
outbound representation of a thread consists of the closed vocabulary checked
by qa_glimmer_dialogue. No Office documents or CLI prompts are serialized.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, monotonic_ns


def cpu():
    sys.path[:0] = [str(Path(__file__).resolve().parent), sys.argv[2]]
    from transformers import AutoTokenizer
    from qa_glimmer_dialogue import template_tokens

    tok = AutoTokenizer.from_pretrained(
        sys.argv[1], local_files_only=True, trust_remote_code=False
    )
    for line in sys.stdin:
        symbols, call_id = json.loads(line)
        print(template_tokens(tok, 1, symbols, call_id), flush=True)


@contextmanager
def measure(weights):
    """An independent render checks the output reserve before each model call."""
    with subprocess.Popen(
        [
            sys.executable,
            "-IB",
            str(Path(__file__).resolve()),
            str(weights),
            str(Path(sys.modules["office_models"].__file__).resolve().parent),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=dict(
            os.environ,
            CUDA_VISIBLE_DEVICES="",
            HF_HUB_OFFLINE="1",
            TOKENIZERS_PARALLELISM="false",
        ),
    ) as p:

        def count(symbols, call_id):
            printout = json.dumps([symbols, call_id]).encode() + b"\n"
            p.stdin.write(printout)
            p.stdin.flush()
            if not select.select([p.stdout], [], [], 90)[0]:
                raise TimeoutError("tokenizer stalled")
            return int(p.stdout.readline(24))

        try:
            yield count
        finally:
            p.stdin.close()
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        if p.returncode:
            raise RuntimeError("tokenizer failed")


def serve(bench):
    from office_models import GLIMMER
    from qa_glimmer_dialogue import ModelRun, WINDOW, BUDGET
    from qa_glimmer_wire import request, CHAT
    from qa_glimmer_monitor import watch
    from qa_model_candidates import require

    require(bench.checked["window_trial"] == "mixed294", "not the long recipe")
    model = ModelRun(bench.port, CHAT, 1, long=True)
    lease = bench.lease("dialogue", "desk-01", adapter="qa-dialogue-v1")
    prior = []
    token = None

    def generate(port, path, body, **opts):
        nonlocal token
        packet = dict(body, model=GLIMMER.served)
        if bench.host:
            packet, token = bench.host.issue(lease, packet)
        return request(port, path, packet, **opts)

    try:
        with (
            measure(bench.weights) as count,
            watch(bench.port, bench.out),
            (bench.out / "dialogue.jsonl").open("x") as log,
        ):
            bench.report("dialogue_ready")
            while True:
                if not select.select([sys.stdin], [], [], 180)[0]:
                    raise TimeoutError("missing supervisor")
                line = sys.stdin.buffer.raw.readline(4097)
                if line == b"closed\n":
                    break
                require(line.endswith(b"\n") and len(line) <= 4096, "framing")
                turn, symbols = json.loads(line)
                require(
                    type(turn) is int and turn == model.started + 1 and turn <= 40,
                    "lost or replayed request",
                )
                start = monotonic_ns()
                n = count(symbols, model.call_id)
                require(0 < n <= WINDOW - BUDGET, "no reserve")
                result = model.step(symbols, send=generate)
                event = result["event"]
                require(event["state"] == "returned", "unknown result")
                require(event["usage"]["prompt"] == n, "tokenizer mismatch")
                cached = event.pop("cached") if bench.host else 0
                require(turn > 1 or cached == 0, "cold-start cross-hit")
                row = dict(
                    event,
                    cached=cached,
                    trace=token,
                    prefill=n - cached,
                    prepared_ns=event["start_ns"] - start,
                    signal=result["signal"],
                )
                prior.append(row)
                print(json.dumps(row), file=log, flush=True)
                bench.report("dialogue_step", result=result)
                require(result["signal"] != "failed", "recall failed")
            require(
                model.closed
                and model.compactions == 2
                and prior[-1]["stage"] == "restart"
                and prior[-1]["signal"] == "record",
                "incomplete dialogue",
            )
            bench.report("dialogue_done", steps=model.started)
    finally:
        if bench.host:
            bench.host.retire(lease)


def drive(binary, exchange):
    from office_codex_runtime import Runtime
    from qa_glimmer_codex import Desk
    from qa_glimmer_dialogue import run_thread

    with TemporaryDirectory(prefix="hc-") as folder:
        desk = Desk(Path(folder) / "synthetic", 1)
        try:
            return run_thread(Runtime(binary), desk, exchange, long=True)
        finally:
            desk.close()


def run_connected(child, binary, out, slots=1):
    from qa_model_candidates import require

    def receive(want, timeout):
        limit = monotonic() + timeout
        while (left := limit - monotonic()) > 0:
            # Use the raw pipe throughout. Buffered read-ahead and select()
            # must not strand two events that arrive in the same packet.
            if not select.select([child.stdout], [], [], left)[0]:
                break
            line = child.stdout.raw.readline(65537)
            require(line.endswith(b"\n") and len(line) <= 65536, "worker ended")
            packet = json.loads(line)
            name = packet["event"]
            if name == want:
                return packet
            require(
                name in ("launch", "ready", "smoke", "blocked"),
                "unexpected worker event",
            )
        raise TimeoutError("worker response unknown")

    turn = 0

    def exchange(symbols):
        nonlocal turn
        turn += 1
        raw = json.dumps([turn, symbols]).encode() + b"\n"
        child.stdin.write(raw)
        child.stdin.flush()
        packet = receive("dialogue_step", 900)
        answer = packet["result"]
        row = answer["event"]
        print(
            json.dumps(
                {
                    "step": turn,
                    "stage": row["stage"],
                    "tokens": row["usage"]["prompt"],
                    "signal": answer["signal"],
                }
            ),
            flush=True,
        )
        return answer

    receive("dialogue_ready", 600)
    receipt = drive(binary, exchange)
    with (Path(out) / "client.json").open("x") as dest:
        json.dump(receipt, dest)
    child.stdin.write(b"closed\n")
    child.stdin.flush()
    child.stdin.close()
    done = receive("dialogue_done", 120)
    require(turn == done["steps"], "lost turns")
    for line in child.stdout.raw:
        require(json.loads(line)["event"] == "closed", "unexpected shutdown")
    require(child.wait(timeout=180) == 0, "model worker failed")


if __name__ == "__main__":
    cpu()
