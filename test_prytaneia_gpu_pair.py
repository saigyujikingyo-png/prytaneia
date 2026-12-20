"""Exercise the transfer harness without loading a driver or running on hardware."""

from collections import Counter
import ctypes as c
from types import SimpleNamespace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from qa_gpu_pair import idle_pair, measure, probe


class MemoryFixture:
    def __init__(self, access=(1, 1), *, fail=None, corrupt=None):
        self.access = access
        self.fail = fail
        self.corrupt = corrupt
        self.current = None
        self.contexts = set()
        self.buffers = {}
        self.enabled = set()
        self.seen = Counter()

    def __call__(self, name, *a):
        self.seen[name] += 1
        if (name, self.seen[name]) == self.fail:
            raise RuntimeError("synthetic driver error")
        if name == "cuDeviceGetCount":
            a[0]._obj.value = 2
        elif name == "cuDeviceGet":
            a[0]._obj.value = a[1]
        elif name == "cuDeviceGetPCIBusId":
            a[0].value = f"0000:0{a[2].value + 1}:00.0".encode()
        elif name == "cuDevicePrimaryCtxRetain":
            ctx = a[1].value + 1
            self.contexts.add(ctx)
            a[0]._obj.value = ctx
        elif name == "cuDevicePrimaryCtxRelease_v2":
            self.contexts.remove(a[0].value + 1)
        elif name == "cuCtxSetCurrent":
            self.current = a[0].value if a[0] else None
        elif name in ("cuMemAlloc_v2", "cuMemHostAlloc"):
            tmp = c.create_string_buffer(a[1])
            ptr = c.addressof(tmp)
            self.buffers[ptr] = (self.current, tmp)
            a[0]._obj.value = ptr
        elif name in ("cuMemFree_v2", "cuMemFreeHost"):
            owner, _ = self.buffers.pop(a[0].value)
            if owner != self.current:
                raise AssertionError("wrong cleanup context")
        elif name == "cuDeviceCanAccessPeer":
            a[0]._obj.value = self.access[a[1].value]
        elif name == "cuCtxEnablePeerAccess":
            self.enabled.add((self.current, a[0].value))
        elif name == "cuCtxDisablePeerAccess":
            self.enabled.remove((self.current, a[0].value))
        elif name == "cuMemcpyPeer":
            dst, dctx, src, sctx, size = a
            if (
                self.current,
                dctx.value,
            ) not in self.enabled or self.current != sctx.value:
                raise AssertionError("wrong pair or context")
            if self.corrupt != "no_copy":
                c.memmove(dst.value, src.value, size)
            if self.corrupt == "last_byte":
                c.c_ubyte.from_address(dst.value + size - 1).value ^= 1
        elif name in ("cuMemcpyHtoD_v2", "cuMemcpyDtoH_v2"):
            dev = a[0] if name == "cuMemcpyHtoD_v2" else a[1]
            if self.buffers[dev.value][0] != self.current:
                raise AssertionError("wrong device")
            c.memmove(a[0].value, a[1].value, a[2])
        elif name not in ("cuInit", "cuCtxSynchronize", "cuDevicePrimaryCtxGetState"):
            raise AssertionError(name)


@patch("qa_gpu_pair.link", return_value=None)
class TransferTests(unittest.TestCase):
    def drained(self, lib):
        self.assertFalse(lib.enabled or lib.contexts or lib.buffers or lib.current)

    def test_all_samples_and_separate_full_readbacks(self, _):
        lib = MemoryFixture()
        result = measure(lib, (37, 211), rounds=3)
        self.assertEqual(lib.seen["cuMemcpyDtoH_v2"], 48)
        self.assertEqual(len(result["summary"]), 8)
        self.assertEqual(len({r["sha256"] for r in result["samples"]}), 32)
        self.assertEqual(sum(r["warmup"] for r in result["samples"]), 8)
        for summary in result["summary"]:
            self.assertEqual(summary["count"], 3)
            self.assertGreaterEqual(summary["p95_ns"], summary["median_ns"])
        self.assertEqual(result["driver_route"], "UNKNOWN")
        self.drained(lib)

    def test_one_way_is_not_a_symmetric_pair(self, _):
        lib = MemoryFixture((1, 0))
        result = measure(lib, (113,), rounds=2)
        self.assertEqual(result["peer_test"], "NOT_RUN")
        self.assertEqual(lib.seen["cuMemcpyPeer"], 0)
        self.assertEqual(lib.seen["cuCtxEnablePeerAccess"], 0)
        self.assertEqual(len(result["samples"]), 6)
        self.drained(lib)

    def test_corrupt_tail_and_stale_buffer_both_fail(self, _):
        for corruption in ("last_byte", "no_copy"):
            lib = MemoryFixture(corrupt=corruption)
            with self.assertRaisesRegex(ValueError, "destination mismatch"):
                measure(lib, (131,), rounds=2)
            self.drained(lib)

    def test_partial_failure_releases_only_acquired_resources(self, _):
        for action in (
            "cuDevicePrimaryCtxRetain",
            "cuMemAlloc_v2",
            "cuCtxEnablePeerAccess",
            "cuMemcpyDtoH_v2",
            "cuMemcpyPeer",
            "cuCtxSynchronize",
        ):
            with self.subTest(action=action):
                lib = MemoryFixture(fail=(action, 2))
                with self.assertRaisesRegex(RuntimeError, "synthetic driver"):
                    measure(lib, (111,), rounds=2)
                self.drained(lib)


class GateTests(unittest.TestCase):
    @patch("qa_gpu_pair.subprocess.run")
    @patch("qa_gpu_pair.gpus")
    def test_busy_unknown_or_existing_compute_client(self, probe, clients):
        for utilization, free, num in (
            (None, 4, 2),
            (20, 4, 2),
            (0, 1, 2),
            (0, 4, 1),
            (0, 4, 3),
        ):
            probe.return_value = dict(
                status="OBSERVED",
                boards=[
                    dict(utilization_percent=utilization, free_bytes=free * (1 << 30))
                ]
                * num,
            )
            with self.assertRaises(ValueError):
                idle_pair()
        clients.assert_not_called()
        probe.return_value["boards"].pop()
        clients.return_value = SimpleNamespace(stdout=b"16\n")
        with self.assertRaisesRegex(ValueError, "client active"):
            idle_pair()
        clients.return_value = SimpleNamespace(stdout=b"")
        self.assertEqual(idle_pair(), probe.return_value)

    def test_partial_failure_is_unknown_and_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            with (
                patch("qa_gpu_pair.idle_pair", return_value={}) as gate,
                patch(
                    "qa_gpu_pair.driver",
                    return_value=MemoryFixture(fail=("cuMemAlloc_v2", 1)),
                ),
            ):
                with self.assertRaises(RuntimeError):
                    probe(path)
                self.assertEqual(json.loads(path.read_text())["peer_test"], "UNKNOWN")
                with self.assertRaises(FileExistsError):
                    probe(path)
                gate.assert_called_once()

    def test_busy_gpu_is_not_run_and_opens_no_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "result.json"
            with (
                patch(
                    "qa_gpu_pair.idle_pair", side_effect=ValueError("private failure")
                ),
                patch("qa_gpu_pair.driver") as lib,
            ):
                with self.assertRaises(ValueError):
                    probe(path)
                self.assertEqual(json.loads(path.read_text())["peer_test"], "NOT_RUN")
                self.assertNotIn("private failure", path.read_text())
                lib.assert_not_called()
