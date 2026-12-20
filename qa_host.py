"""Offline Linux host inventory. Optional NVIDIA telemetry, never model execution."""

import argparse
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time

from qa_model_candidates import (
    BASE_CHECKPOINT,
    GIB,
    SOURCES,
    attention_bytes,
    parse,
    positive,
    report,
    require,
)

MIB = 1 << 20
PROBE_FIELDS = (
    "index,name,memory.total,memory.free,utilization.gpu,compute_cap,"
    "pcie.link.gen.max,pcie.link.width.max,pcie.link.gen.current,"
    "pcie.link.width.current,driver_version"
)


def _unsigned(token):
    require(re.fullmatch(r"[0-9]+", token), "invalid counter")
    return int(token)


def _read_groups(proc, root):
    # Inspect only ancestors visible from the caller's cgroup namespace.
    require((root / "cgroup.controllers").is_file(), "requires a cgroup v2 mount")
    (path,) = [
        line[3:]
        for line in (proc / "self/cgroup").read_text().splitlines()
        if line.startswith("0::")
    ]
    require(path.startswith("/") and ".." not in path.split("/"), "hidden ancestor")
    here = root / path.lstrip("/")
    groups = []
    # A full hierarchy root can lack all three controls. A namespaced
    # mount root can itself be a constrained group, even at path "/".
    controls = {"memory.current", "memory.high", "memory.max"}
    while True:
        if here == root and not controls.intersection(p.name for p in root.iterdir()):
            break

        def limit(name):
            value = (here / name).read_text().strip()
            return None if value == "max" else _unsigned(value)

        groups.append(
            dict(
                current_bytes=_unsigned((here / "memory.current").read_text().strip()),
                high_bytes=limit("memory.high"),
                max_bytes=limit("memory.max"),
            )
        )
        if here == root:
            break
        here = here.parent
    return groups


def memory_snapshot(proc=Path("/proc"), root=Path("/sys/fs/cgroup")):
    """Treat missing telemetry as unknown. Keep static budgets separate from current charges."""
    result = dict(
        total_bytes=None,
        available_bytes=None,
        groups=None,
        cgroup="UNKNOWN",
        hard_headroom_bytes=None,
        headroom_bytes=None,
    )
    try:
        fields = {}
        for line in (proc / "meminfo").read_text().splitlines():
            key, _, data = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                number, unit = data.split()
                require(unit == "kB" and key not in fields, "unexpected meminfo")
                fields[key] = 1024 * _unsigned(number)
        available = fields["MemAvailable"]
        total = positive(fields["MemTotal"])
        require(available <= total, "inconsistent memory")
        result.update(total_bytes=total, available_bytes=available)
        groups = _read_groups(proc, root)
    except (OSError, ValueError, KeyError):
        return result
    hard, high = available, available
    for g in groups:
        # A parent also carries its other descendants' allocations.
        if g["max_bytes"] is not None:
            hard = min(hard, max(0, g["max_bytes"] - g["current_bytes"]))
        if g["high_bytes"] is not None:
            high = min(high, max(0, g["high_bytes"] - g["current_bytes"]))
    result.update(
        groups=groups,
        cgroup="VISIBLE_V2",
        hard_headroom_bytes=hard,
        headroom_bytes=min(hard, high),
    )
    return result


def plan(memory, reserve_gib, parser_gib):
    """Planning scenario and transient incremental space have different denominators."""
    total = memory["total_bytes"]
    return dict(
        reserve_gib=reserve_gib,
        parser_gib=parser_gib,
        model_host_budget_bytes=None
        if total is None
        else total - (reserve_gib + parser_gib) * GIB,
        group_limited_increment_bytes=memory["headroom_bytes"],
    )


def parse_boards(output):
    def optional(token):
        return _unsigned(token) if token.isascii() and token.isdecimal() else None

    boards = {}
    for row in csv.reader(output.splitlines(), skipinitialspace=True, strict=True):
        index, name, total, free, busy, sm, gen, width, gen_now, width_now, driver = [
            s.strip() for s in row
        ]
        i = _unsigned(index)
        require(i not in boards and name and driver, "invalid device row")
        capacity = positive(_unsigned(total)) * MIB
        remaining = _unsigned(free) * MIB
        require(remaining <= capacity, "invalid board memory")
        boards[i] = dict(
            index=i,
            name=name,
            total_bytes=capacity,
            free_bytes=remaining,
            utilization_percent=optional(busy),
            compute=sm,
            driver=driver,
            max_gen=optional(gen),
            max_width=optional(width),
            current_gen=optional(gen_now),
            current_width=optional(width_now),
        )
    require(boards, "no boards returned")
    return [boards[i] for i in sorted(boards)]


def gpus(enabled):
    if not enabled:
        return dict(status="NOT_RUN", boards=[])
    try:
        result = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=" + PROBE_FIELDS,
                "--format=csv,noheader,nounits",
            ],
            check=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        return dict(status="OBSERVED", boards=parse_boards(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError, csv.Error) as exc:
        return dict(status="UNKNOWN", boards=[], reason=type(exc).__name__)


def placement(boards):
    if not boards:
        return {}
    entries = parse(SOURCES.read_bytes())
    report(entries)  # Reuse the validated public geometry and exact index sizes.
    result = {}
    for key in BASE_CHECKPOINT:
        entry = entries[key]
        payload = entry["payload_bytes"]
        free = [b["free_bytes"] for b in boards]
        result[key] = dict(
            revision=entry["revision"],
            payload_bytes=payload,
            free_less_payload_bytes=[n - payload for n in free],
            aggregate_less_payload_bytes=sum(free) - payload,
            logical_8192_bf16_kv_bytes=attention_bytes(entry["geometry"], 8192),
            omitted_linear_layers=entry["geometry"]["layers"].get(
                "linear_attention", 0
            ),
            inference="NOT_RUN",
        )
    return result


def run(path, query_gpu=False):
    with path.open("x", encoding="utf-8") as out:
        started = time.monotonic_ns()
        now = datetime.now(timezone.utc).isoformat()
        memory = memory_snapshot()
        gpu = gpus(query_gpu)
        info = Path("/proc/cpuinfo").read_text().splitlines()
        cpu = next(
            (s.partition(":")[2].strip() for s in info if s.startswith("model name")),
            None,
        )
        data = dict(
            format=1,
            observed_utc=now,
            os=platform.system(),
            kernel=platform.release(),
            machine=platform.machine(),
            python=platform.python_version(),
            cpu=cpu,
            schedulable_cpus=len(os.sched_getaffinity(0)),
            output_filesystem_free_bytes=shutil.disk_usage(path.parent).free,
            memory=memory,
            example_budget=plan(memory, 44, 12),
            gpu=gpu,
            weight_arithmetic=placement(gpu["boards"]),
            inference="NOT_RUN",
            transfer_test="NOT_RUN",
            duration_ns=time.monotonic_ns() - started,
        )
        json.dump(data, out, indent=2, sort_keys=True)
        out.write("\n")
        return data


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gpu", action="store_true", help="Also query nvidia-smi once")
    cli.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    data = run(args.out, args.gpu)
    print(
        json.dumps(
            dict(
                memory=data["memory"]["cgroup"],
                gpu=data["gpu"]["status"],
                board_count=len(data["gpu"]["boards"]),
                inference="NOT_RUN",
            )
        )
    )
