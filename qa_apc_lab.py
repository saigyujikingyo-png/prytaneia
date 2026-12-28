"""Opt-in qualification on an idle, locked lab pair with offline, verified weights."""

import argparse
import contextlib
import csv
import fcntl
import hashlib
import http.client
import json
import os
import signal
import socket
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from central import encode
from office_apc import Host
from office_models import GLIMMER
from qa_apc_gate import approvals
from qa_apc_serve import treatment


def sha(data):
    return hashlib.sha256(data).hexdigest()


def get(p):
    return json.loads(p.read_bytes())


def idle(gpu):
    return (
        not gpu["compute"]
        and len(gpu["cards"]) == 2
        and all(
            int(i) == rank
            and "RTX PRO 4000 Blackwell" in name
            and int(total) == 24467
            and int(left) > 23000
            and int(pct) <= 5
            for rank, (i, name, total, left, pct) in enumerate(gpu["cards"])
        )
    )


def stats():
    def read(kind, fmt):
        out = sp.check_output(
            [
                "nvidia-smi",
                "--query-" + kind + "=" + fmt,
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=10,
        )
        return [[k.strip() for k in row] for row in csv.reader(out.splitlines()) if row]

    return dict(
        cards=read("gpu", "index,name,memory.total,memory.free,utilization.gpu"),
        compute=read("compute-apps", "pid,used_memory"),
    )


def child(pid, root):
    for _ in range(12):
        if pid == root:
            return True
        if pid <= 1:
            return False
        try:
            pid = int(
                Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1]
            )
        except OSError:
            return False
    return False


def fetch(port, path):
    with contextlib.closing(
        http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    ) as c:
        c.request("GET", path)
        r = c.getresponse()
        data = r.read(8388609)
        if r.status != 200 or len(data) > 8388608:
            raise ValueError((r.status, len(data)))
        return data


def stop(signum, frame):
    raise InterruptedError(signum)


def store(name, data):
    with (run / name).open("x") as f:
        print(encode(data), file=f)


def tell(event, **extra):
    line = encode(dict(event=event, t=round(time.monotonic() - start, 3), **extra))
    with (run / "events.jsonl").open("a") as f:
        print(line, file=f)
    with contextlib.suppress(OSError):
        print(line, flush=True)


def run_sealed(port):
    from qa_glimmer_controls import bench

    if args.action == "baseline":
        return bench(port, run, tell, args.action)
    from qa_apc_probe import smoke

    smoke(port, host, get(run / "launch.json"), tell, run, native=args.action == "compact")
    from qa_apc_batches import Bench

    b = Bench(port, host, get(run / "launch.json"), run, tell)
    b.weights = args.weights
    for name in args.action.split(","):
        if name == "smoke":
            continue
        elif name == "surge":
            from qa_apc_cohorts import surge

            surge(b)
        elif name == "cohorts":
            from qa_apc_cohorts import cohorts

            cohorts(b)
        elif name == "compact":
            from qa_apc_dialogue import serve

            serve(b)
        elif name == "capacity":
            from qa_apc_window import capacity

            capacity(b)
        elif name == "longcheck":
            from qa_apc_window import longcheck

            longcheck(b)
        elif name == "mixedcheck":
            from qa_apc_window import mixedcheck

            mixedcheck(b)
        elif name == "pressure":
            from qa_apc_window import pressure

            pressure(b)
        elif name == "office":
            from qa_apc_office import serve

            serve(b)
        elif name == "matrix":
            from qa_apc_day import matrix

            matrix(b)
        elif name == "notes":
            from qa_apc_day import notes

            notes(b)
        elif name == "scale":
            from qa_apc_day import scale

            scale(b)
        elif name == "day":
            from qa_apc_day import day

            day(b)
        elif name == "boundary":
            from qa_apc_day import isolate

            isolate(b)
        elif name == "life":
            from qa_apc_lifetime import life

            life(b)
        elif name == "contest":
            from qa_apc_handoff import contest

            contest(b)
        elif name == "handoff":
            from qa_apc_handoff import handoff

            handoff(b)
        elif name == "repeated":
            from qa_apc_diagnose import repeated

            repeated(b)
        elif name == "diagnose":
            from qa_apc_diagnose import diagnose

            diagnose(b)
        elif name == "panels":
            b.panels()
        elif name == "pairs":
            b.paired()
        elif name == "quick":
            b.paired(1)
        else:
            raise ValueError("action")


def serve():
    import os

    os.environ["HESTIA_QA_DIALOGUE"] = "1" if args.action == "compact" else "0"
    os.environ["HESTIA_QA_WINDOW"] = {
        "mixedcheck": "mixed32",
        "longcheck": "mixed294",
        "capacity": "mixed294",
        "compact": "mixed294",
    }.get(args.action, "short")
    os.environ["HESTIA_QA_CONTEST"] = (
        "1" if args.action in ("contest", "surge") else "0"
    )
    g = stats()
    if not idle(g):
        raise SystemExit("compute pair busy, no GPU allocation")
    stored = get(args.verified)
    assert (
        stored["repository"] == GLIMMER.repository
        and stored["revision"] == GLIMMER.revision
    )
    assert len(stored["sha256"]) == 18
    for k in ("HF_HUB_OFFLINE", "HF_HUB_DISABLE_TELEMETRY", "VLLM_NO_USAGE_STATS"):
        assert os.environ[k] == "1"
    assert os.environ["CUDA_VISIBLE_DEVICES"] == "0,1"
    assert run.stat().st_mode & 0o077 == 0
    with contextlib.closing(socket.socket()) as temp:
        temp.bind(("127.0.0.1", 0))
        port = temp.getsockname()[1]
    store(
        "before.json",
        dict(
            port=port,
            cards=g["cards"],
            driver=sha(Path(__file__).read_bytes()),
            synthetic=True,
        ),
    )
    cmd = [
        sys.executable,
        "-SB",
        "office_models.py",
        "--weights",
        str(args.weights),
        "--profile",
        "glimmer",
        "--serve-synthetic",
        "--port",
        str(port),
    ]
    if args.action != "baseline":
        cmd = [
            sys.executable,
            "-IB",
            str(here / "qa_apc_serve.py"),
            "--weights",
            str(args.weights),
            "--port",
            str(port),
            "--serve-synthetic",
            "--stage",
            stage,
            "--arm",
            arm,
        ]
    tell("launch", model=GLIMMER.served, stage=stage, arm=arm)
    srv = None
    try:
        assert idle(stats()), "GPU ownership changed before starting"
        with (run / "vllm.log").open("xb") as log:
            srv = sp.Popen(
                cmd,
                stdout=log,
                stderr=sp.STDOUT,
                stdin=sp.DEVNULL,
                cwd=suite,
                start_new_session=True,
            )
        while srv.poll() is None:
            if time.monotonic() - start > 480:
                raise TimeoutError("server init")
            try:
                listing = json.loads(fetch(port, "/v1/models"))
            except (OSError, http.client.HTTPException):
                time.sleep(1)
            else:
                break
        else:
            raise RuntimeError("engine exited " + str(srv.returncode))
        store("listing.json", listing)
        assert [x["id"] for x in listing["data"]] == [GLIMMER.served]
        with (run / "vllm.log").open() as f:
            checked = json.loads(f.readline())
        assert (
            checked["model"] == GLIMMER.served
            and checked["verified"]["sha256"] == stored["sha256"]
        )
        assert (
            checked["verified"]["revision"] == GLIMMER.revision
            and checked["verified"]["indexed_tensors"] == 2778
        )
        store("launch.json", checked)
        loaded = stats()
        store("loaded.json", loaded)
        assert len(loaded["compute"]) == 2 and all(
            child(int(p), srv.pid) and int(used) > 8000 for p, used in loaded["compute"]
        )
        tell(
            "ready",
            available=[k[3] for k in loaded["cards"]],
            model_len=listing["data"][0].get("max_model_len"),
        )
        run_sealed(port)
    finally:
        if srv is not None:
            if srv.poll() is None:
                srv.terminate()
                try:
                    srv.wait(100)
                except sp.TimeoutExpired:
                    tell("owner_timeout")
                    os.killpg(srv.pid, signal.SIGTERM)
                    srv.wait(55)
            for _ in range(45):
                current = stats()
                if idle(current):
                    break
                time.sleep(1)
            store("after.json", current)
            tell(
                "closed",
                code=srv.returncode,
                free=[k[3] for k in current["cards"]],
                idle=idle(current),
            )
            assert not any(child(int(p), srv.pid) for p, _ in current["compute"])


def main():
    global arm, stage, host, run, here, suite, start, args
    cli = argparse.ArgumentParser(allow_abbrev=False)
    cli.add_argument("--pair-lock", type=Path, required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--weights", type=Path, required=True)
    cli.add_argument("--verified", type=Path, required=True)
    cli.add_argument("--stage", default="A")
    cli.add_argument("--arm", default="G0-p0r0")
    cli.add_argument("--action", default="smoke")
    cli.add_argument("--probe", action="store_true")
    cli.add_argument("--serve-synthetic", action="store_true", required=True)
    args = cli.parse_args()
    stage, arm = args.stage, args.arm
    treatment(arm, stage)
    if not __debug__ or not sys.flags.isolated or not args.pair_lock.is_file():
        cli.error("run isolated without -O and provide the existing lock")
    if args.action == "baseline" and (stage, arm) != ("A", "G0-p0r0"):
        cli.error("the baseline is the untouched G0-p0r0 launcher")
    os.umask(0o077)
    here = Path(__file__).resolve().parent
    suite = here
    run = args.out.resolve()
    args.weights = args.weights.resolve(strict=True)
    start = time.monotonic()
    for sig in [signal.SIGTERM, signal.SIGHUP]:
        signal.signal(sig, stop)
    with args.pair_lock.open("r+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        host = Host() if stage != "A" else None
        run.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(prefix="hg-") as td:
            sock = Path(td) / "a"
            os.environ.update(
                HESTIA_QA_SOCKET=str(sock),
                HESTIA_QA_PROBE=str(int(args.probe)),
                HESTIA_QA_REPORT=str(run / "scheduler-events.jsonl"),
            )
            with approvals(host, sock) if host else contextlib.nullcontext():
                serve()


if __name__ == "__main__":
    main()
