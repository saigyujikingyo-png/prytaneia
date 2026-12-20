"""Opt-in transfer and integrity check on an idle Linux CUDA pair. No model."""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes as c
from datetime import datetime, timezone
from hashlib import sha256, shake_128
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import time

from qa_host import GIB, MIB, gpus, require

# cuMemcpyPeer with peer access enabled versus an explicit pinned host round trip.
# The API and both endpoints are observable. The driver's internal path is not.
SIZES = (128 * 1024, 8 * MIB, 32 * MIB)
N = 20


def idle_pair():
    status = gpus(True)
    boards = status["boards"]
    require(
        status["status"] == "OBSERVED" and len(boards) == 2, "need two visible boards"
    )
    for board in boards:
        utilization = board["utilization_percent"]
        require(
            utilization is not None
            and utilization < 10
            and board["free_bytes"] >= 2 * GIB,
            "busy or unknown GPU",
        )
    rows = subprocess.run(
        [
            "nvidia-smi",
            "--query-compute-apps=used_gpu_memory",
            "--format=csv,noheader,nounits",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout
    require(not rows.strip(), "compute client active")
    return status


# Keep the small driver binding local to this standalone check. No CUDA toolkit,
# device reset, model download, system setting or long-running process.
def driver():
    require(c.sizeof(c.c_void_p) == 8, "requires a 64-bit process")
    lib = c.CDLL("libcuda.so.1")
    ptr, dev, addr, size = c.c_void_p, c.c_int, c.c_uint64, c.c_size_t
    uint = c.c_uint
    signatures = {
        "cuInit": (uint,),
        "cuDeviceGetCount": (c.POINTER(dev),),
        "cuDeviceGet": (c.POINTER(dev), dev),
        "cuDeviceGetPCIBusId": (ptr, dev, dev),
        "cuDevicePrimaryCtxGetState": (dev, c.POINTER(uint), c.POINTER(dev)),
        "cuDevicePrimaryCtxRetain": (c.POINTER(ptr), dev),
        "cuDevicePrimaryCtxRelease_v2": (dev,),
        "cuCtxSetCurrent": (ptr,),
        "cuCtxSynchronize": (),
        "cuMemAlloc_v2": (c.POINTER(addr), size),
        "cuMemFree_v2": (addr,),
        "cuMemHostAlloc": (c.POINTER(ptr), size, uint),
        "cuMemFreeHost": (ptr,),
        "cuDeviceCanAccessPeer": (c.POINTER(dev), dev, dev),
        "cuCtxEnablePeerAccess": (ptr, uint),
        "cuCtxDisablePeerAccess": (ptr,),
        "cuMemcpyHtoD_v2": (addr, ptr, size),
        "cuMemcpyDtoH_v2": (ptr, addr, size),
        "cuMemcpyPeer": (addr, ptr, addr, ptr, size),
    }
    for name, args in signatures.items():
        function = getattr(lib, name)
        function.argtypes = args
        function.restype = c.c_int

    def call(name, *args):
        status = getattr(lib, name)(*args)
        if status:
            raise RuntimeError(f"{name} returned CUDA status {status}")

    return call


@contextmanager
def cuda_pair(call, capacity):
    call("cuInit", 0)
    count = c.c_int()
    call("cuDeviceGetCount", c.byref(count))
    require(count.value == 2, "two CUDA ordinals required")
    devices, contexts, buffers, buses = [], [], [], []
    host = c.c_void_p()

    def release(dev):
        call("cuCtxSetCurrent", None)
        call("cuDevicePrimaryCtxRelease_v2", dev)

    def local(context, op, arg):
        call("cuCtxSetCurrent", context)
        call(op, arg)

    with ExitStack() as cleanup:
        for i in range(2):
            dev, active, flags = c.c_int(), c.c_int(), c.c_uint()
            ctx, address = c.c_void_p(), c.c_uint64()
            bus = c.create_string_buffer(32)
            call("cuDeviceGet", c.byref(dev), i)
            call("cuDeviceGetPCIBusId", bus, len(bus), dev)
            call("cuDevicePrimaryCtxGetState", dev, c.byref(flags), c.byref(active))
            require(not active.value, "run in a fresh process")
            call("cuDevicePrimaryCtxRetain", c.byref(ctx), dev)
            cleanup.callback(release, dev)
            call("cuCtxSetCurrent", ctx)
            call("cuMemAlloc_v2", c.byref(address), capacity)
            cleanup.callback(local, ctx, "cuMemFree_v2", address)
            devices.append(dev)
            contexts.append(ctx)
            buffers.append(address)
            buses.append(bus.value.decode("ascii").lower())
        require(
            devices[0].value != devices[1].value and buses[0] != buses[1], "same board"
        )
        call("cuMemHostAlloc", c.byref(host), capacity, 1)  # CU_MEMHOSTALLOC_PORTABLE
        cleanup.callback(local, contexts[1], "cuMemFreeHost", host)
        access = []
        for i, j in ((0, 1), (1, 0)):
            ok = c.c_int()
            call("cuDeviceCanAccessPeer", c.byref(ok), devices[i], devices[j])
            require(ok.value in (0, 1), "unknown access flag")
            access.append(bool(ok.value))
        if all(access):
            for i, j in ((0, 1), (1, 0)):
                call("cuCtxSetCurrent", contexts[i])
                call("cuCtxEnablePeerAccess", contexts[j], 0)
                cleanup.callback(
                    local, contexts[i], "cuCtxDisablePeerAccess", contexts[j]
                )
        yield contexts, buffers, host, buses, access


def link(bus):
    require(
        re.fullmatch("[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}[.][0-7]", bus), "invalid bus"
    )
    root = Path("/sys/bus/pci/devices") / bus
    try:
        return dict(
            width=int((root / "current_link_width").read_text()),
            speed=(root / "current_link_speed").read_text().strip(),
        )
    except (OSError, ValueError):
        return None


def measure(call, sizes=SIZES, rounds=N):
    require(
        rounds > 0 and all(0 < size <= max(SIZES) for size in sizes), "invalid sample"
    )
    results = []
    with cuda_pair(call, max(sizes)) as (contexts, buffers, host, buses, access):
        modes = ["host", "peer"] if all(access) else ["host"]

        def select(i):
            call("cuCtxSetCurrent", contexts[i])

        for size in sizes:
            for src, dst in ((0, 1), (1, 0)):
                for index in range(rounds + 1):
                    for path in modes if index % 2 == 0 else reversed(modes):
                        tag = f"synthetic/{size}/{src}/{index}/{path}".encode("ascii")
                        data = shake_128(tag).digest(size)
                        select(src)
                        c.memmove(host, data, size)
                        call("cuMemcpyHtoD_v2", buffers[src], host, size)
                        call("cuCtxSynchronize")
                        c.memset(host, 0, size)
                        begin = time.perf_counter_ns()
                        if path == "peer":
                            call(
                                "cuMemcpyPeer",
                                buffers[dst],
                                contexts[dst],
                                buffers[src],
                                contexts[src],
                                size,
                            )
                            call("cuCtxSynchronize")
                            select(dst)
                        else:
                            call("cuMemcpyDtoH_v2", host, buffers[src], size)
                            select(dst)
                            call("cuMemcpyHtoD_v2", buffers[dst], host, size)
                        call("cuCtxSynchronize")
                        elapsed = time.perf_counter_ns() - begin
                        # Outside the timed interval, read the whole destination
                        # back to a cleared buffer, even on the staged route.
                        c.memset(host, 0, size)
                        call("cuMemcpyDtoH_v2", host, buffers[dst], size)
                        require(c.string_at(host, size) == data, "destination mismatch")
                        results.append(
                            dict(
                                src=src,
                                dst=dst,
                                path=path,
                                bytes=size,
                                ns=elapsed,
                                warmup=index == 0,
                                sha256=sha256(data).hexdigest(),
                            )
                        )
        links = [link(bus) for bus in buses]

    summary = []
    for size in sizes:
        for src in (0, 1):
            for path in modes:
                values = sorted(
                    r["ns"]
                    for r in results
                    if not r["warmup"]
                    and (r["bytes"], r["src"], r["path"]) == (size, src, path)
                )
                require(len(values) == rounds and values[0] > 0, "incomplete sample")
                summary.append(
                    dict(
                        src=src,
                        dst=1 - src,
                        bytes=size,
                        path=path,
                        count=rounds,
                        median_ns=median(values),
                        p95_ns=values[(rounds * 95 - 1) // 100],
                    )
                )
    return dict(
        peer_enabled=all(access),
        can_access_peer=access,
        post_copy_link=links,
        peer_test="VERIFIED" if all(access) else "NOT_RUN",
        driver_route="UNKNOWN",
        inference="NOT_RUN",
        samples=results,
        summary=summary,
    )


def probe(path):
    with path.open("x") as output:
        phase = "idle_check"
        try:
            before = idle_pair()
            phase = "driver"
            api = driver()
            phase = "pair"
            result = measure(api)
        except Exception as exc:
            # A partial exchange or failed cleanup cannot certify a transfer.
            json.dump(
                dict(
                    phase=phase,
                    error=type(exc).__name__,
                    synthetic=True,
                    peer_test="UNKNOWN" if phase == "pair" else "NOT_RUN",
                    inference="NOT_RUN",
                ),
                output,
                sort_keys=True,
            )
            output.write("\n")
            raise
        result.update(
            synthetic=True,
            start_inventory=before,
            finished_utc=datetime.now(timezone.utc).isoformat(),
        )
        json.dump(result, output, indent=2, sort_keys=True)
        output.write("\n")
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exercise-idle-pair", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = probe(args.out)
    print(json.dumps(dict(peer=result["peer_test"], checks=len(result["samples"]))))
