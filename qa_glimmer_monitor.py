"""Record loopback engine activity independently of client concurrency."""

from contextlib import closing, contextmanager
import http.client
import json
import math
import re
import threading
import time

from qa_model_candidates import require


GAUGES = ("num_requests_running", "num_requests_waiting", "kv_cache_usage_perc")
COUNTERS = (
    "num_preemptions_total",
    "prompt_tokens_total",
    "generation_tokens_total",
    "request_success_total",
    "spec_decode_num_drafts_total",
    "spec_decode_num_draft_tokens_total",
    "spec_decode_num_accepted_tokens_total",
    "request_queue_time_seconds_sum",
    "request_queue_time_seconds_count",
)


def parse_metrics(raw):
    result = {}
    for line in raw.decode("utf-8").splitlines():
        match = re.fullmatch(r"vllm:([a-z0-9_]+)(?:\{.*\})?\s+(\S+)", line)
        if not match:
            continue
        name, value = match.groups()
        if name not in GAUGES + COUNTERS:
            continue
        n = float(value)
        require(math.isfinite(n) and n >= 0, "invalid metric")
        result[name] = result.get(name, 0) + n
    require(all(k in result for k in GAUGES), "missing scheduling metrics")
    return result


def get(port, path, timeout=6):
    require(
        type(port) is int and 0 < port < 65536 and path in ("/metrics", "/v1/models"),
        "not a local probe",
    )
    with closing(
        http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    ) as conn:
        conn.request("GET", path)
        response = conn.getresponse()
        data = response.read(8388609)
        require(response.status == 200 and len(data) <= 8388608, "bad monitor response")
        return data


def sample(port):
    return parse_metrics(get(port, "/metrics"))


def summary(rows):
    require(len(rows) >= 2, "missing metrics")
    head, tail = rows[0], rows[-1]
    delta = {k: tail[k] - head.get(k, 0) for k in COUNTERS if k in tail}
    require(all(n >= 0 for n in delta.values()), "server reset")
    drafts = delta.get("spec_decode_num_drafts_total", 0)
    offered = delta.get("spec_decode_num_draft_tokens_total", 0)
    accepted = delta.get("spec_decode_num_accepted_tokens_total", 0)
    return dict(
        sampled_peak={k: max(r[k] for r in rows) for k in GAUGES},
        change=delta,
        samples=len(rows),
        acceptance_rate=accepted / offered if offered else None,
        accepted_per_draft=accepted / drafts if drafts else None,
        mean_accept_length=1 + accepted / drafts if drafts else None,
    )


@contextmanager
def watch(port, out):
    """Observed scheduler peaks are lower bounds, never the configured slot cap."""
    halt = threading.Event()
    rows = []
    missed = []
    with (out / "scheduler.jsonl").open("x") as sink:

        def capture():
            value = sample(port)
            value.update(t_ns=time.monotonic_ns())
            rows.append(value)
            print(json.dumps(value, separators=(",", ":")), file=sink, flush=True)

        def poll():
            while not halt.wait(0.2):
                try:
                    capture()
                except (OSError, http.client.HTTPException, ValueError) as exc:
                    missed.append(type(exc).__name__)
                    if len(missed) > 5:
                        return

        capture()
        th = threading.Thread(target=poll, daemon=True)
        th.start()
        try:
            yield rows
        finally:
            halt.set()
            th.join(timeout=8)
            require(not th.is_alive(), "monitor timeout")
            capture()
            report = summary(rows)
            report["monitor_errors"] = missed
            with (out / "scheduler.json").open("x") as f:
                print(json.dumps(report, sort_keys=True), file=f)
