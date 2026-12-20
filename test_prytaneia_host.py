"""Synthetic inventory and placement arithmetic. No devices or model inference."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import qa_host as host
from qa_model_candidates import GEMMA_NVFP4, QWEN36_NVFP4

MIB = 1 << 20
GIB = 1 << 30


class MemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.proc = self.root / "proc"
        self.group = self.root / "cgroup"
        (self.proc / "self").mkdir(parents=True)
        (self.proc / "meminfo").write_text(
            "MemTotal: 96468992 kB\nMemFree: 100 kB\nMemAvailable: 62914560 kB\n"
        )
        (self.proc / "self/cgroup").write_text("0::/private-tenant/worker\n")
        self.group.mkdir()
        (self.group / "cgroup.controllers").write_text("cpu memory")
        self.parent = self.group / "private-tenant"
        self.leaf = self.parent / "worker"
        for directory in (self.parent, self.leaf):
            directory.mkdir()
            (directory / "memory.current").write_text(str(2 * GIB))
            (directory / "memory.max").write_text("max\n")
            (directory / "memory.high").write_text("max\n")

    def memory(self):
        return host.memory_snapshot(self.proc, self.group)

    def test_tightest_ancestor_subtracts_its_own_charge(self):
        (self.parent / "memory.current").write_text(str(23 * GIB))
        (self.parent / "memory.max").write_text(str(30 * GIB))
        (self.leaf / "memory.max").write_text(str(12 * GIB))
        (self.parent / "memory.high").write_text(str(29 * GIB))
        mem = self.memory()
        self.assertEqual(mem["available_bytes"], 60 * GIB)
        self.assertEqual(mem["headroom_bytes"], 6 * GIB)
        self.assertEqual(mem["hard_headroom_bytes"], 7 * GIB)
        self.assertNotIn("private-tenant", json.dumps(mem))
        self.assertEqual(mem["groups"][0]["current_bytes"], 2 * GIB)

    def test_visible_mount_root_is_also_a_finite_group(self):
        (self.group / "memory.current").write_text(str(GIB))
        (self.group / "memory.high").write_text(str(2 * GIB))
        (self.group / "memory.max").write_text(str(3 * GIB))
        for location, count in (("/", 1), ("/private-tenant/worker", 3)):
            (self.proc / "self/cgroup").write_text("0::" + location + "\n")
            mem = self.memory()
            self.assertEqual(mem["cgroup"], "VISIBLE_V2")
            self.assertEqual(mem["headroom_bytes"], GIB)
            self.assertEqual(mem["hard_headroom_bytes"], 2 * GIB)
            self.assertEqual(len(mem["groups"]), count)

    def test_incomplete_root_limit_cannot_be_silently_ignored(self):
        (self.group / "memory.high").write_text("0")
        self.assertIsNone(self.memory()["headroom_bytes"])
        self.assertEqual(self.memory()["cgroup"], "UNKNOWN")

    def test_unlimited_is_capped_by_available(self):
        mem = self.memory()
        self.assertEqual(mem["headroom_bytes"], 60 * GIB)
        self.assertEqual(mem["total_bytes"], 92 * GIB)
        self.assertEqual(host.plan(mem, 44, 12)["model_host_budget_bytes"], 36 * GIB)
        self.assertEqual(
            host.plan(mem, 44, 12)["group_limited_increment_bytes"], 60 * GIB
        )

    def test_zero_high_and_excess_current_do_not_mean_unlimited(self):
        (self.leaf / "memory.high").write_text("0\n")
        self.assertEqual(self.memory()["headroom_bytes"], 0)
        (self.parent / "memory.max").write_text(str(GIB))
        self.assertEqual(self.memory()["hard_headroom_bytes"], 0)

    def test_missing_parent_control_has_no_estimate(self):
        (self.parent / "memory.current").unlink()
        mem = self.memory()
        self.assertIsNone(mem["headroom_bytes"])
        self.assertIsNone(mem["hard_headroom_bytes"])
        self.assertEqual(mem["available_bytes"], 60 * GIB)
        self.assertEqual(mem["cgroup"], "UNKNOWN")

    def test_incomplete_meminfo_and_malformed_group_are_not_green(self):
        for bad in ("0::/../a", "0::/missing", "1:memory:/worker", "0::/worker\n0::/x"):
            (self.proc / "self/cgroup").write_text(bad)
            self.assertIsNone(self.memory()["headroom_bytes"])
        (self.proc / "self/cgroup").write_text("0::/\n")
        for bad in (
            "",
            "MemAvailable: 100 kB",
            "MemTotal: 1 kB\nMemAvailable: 2 kB",
            "MemTotal: 10 kB\nMemAvailable: 1 MB",
        ):
            (self.proc / "meminfo").write_text(bad)
            self.assertIsNone(self.memory()["headroom_bytes"])

    def test_no_leaf_limit_does_not_imply_infinite_physical_ram(self):
        (self.proc / "self/cgroup").write_text("0::/\n")
        mem = self.memory()
        self.assertEqual(mem["headroom_bytes"], 60 * GIB)
        self.assertEqual(mem["groups"], [])
        self.assertLess(host.plan(mem, 88, 12)["model_host_budget_bytes"], 0)


class BoardTests(unittest.TestCase):
    GPU = (
        "0, NVIDIA RTX PRO 4000 Blackwell, 24100, 21945, 0, 12.0, 5, 8, 1, 8, 111.22\n"
    )
    SECOND = "1, small, 23000, 12000, 3, 12.0, 5, 8, 2, 8, 111.22\n"

    def test_weights_on_distinct_asymmetric_devices(self):
        boards = host.parse_boards(self.GPU + self.SECOND)
        self.assertEqual(boards[0]["free_bytes"], 21945 * MIB)
        self.assertEqual(boards[0]["max_width"], 8)
        self.assertEqual(boards[0]["current_gen"], 1)
        estimates = host.placement(boards)
        self.assertEqual(
            estimates[QWEN36_NVFP4]["free_less_payload_bytes"],
            [21945 * MIB - 21921428072, 12000 * MIB - 21921428072],
        )
        self.assertTrue(
            all(v < 0 for v in estimates[GEMMA_NVFP4]["free_less_payload_bytes"])
        )
        # A positive sum must not certify tensor parallelism or two replicas.
        self.assertEqual(
            estimates[GEMMA_NVFP4]["aggregate_less_payload_bytes"],
            33945 * MIB - 32633255032,
        )
        for row in estimates.values():
            self.assertEqual(row["inference"], "NOT_RUN")
        self.assertEqual(
            estimates[GEMMA_NVFP4]["logical_8192_bf16_kv_bytes"], 1509949440
        )

    def test_missing_gpu_data_cannot_qualify(self):
        for text in (
            "",
            self.GPU * 2,
            self.GPU.replace("21945", "24800"),
            self.GPU.replace("21945", "[N/A]"),
            self.GPU + "truncated",
        ):
            with self.assertRaises(ValueError):
                host.parse_boards(text)
        self.assertEqual(host.placement([]), {})

    def test_unsupported_link_width_retains_memory_only(self):
        (board,) = host.parse_boards(
            self.GPU.replace("5, 8, 1, 8", "[N/A], [N/A], [N/A], [N/A]")
        )
        self.assertIsNone(board["current_gen"])
        self.assertIsNone(board["max_width"])
        self.assertEqual(board["total_bytes"], 24100 * MIB)

    def test_disabled_probe_executes_no_driver_command(self):
        with patch("qa_host.subprocess.run") as proc:
            report = host.gpus(False)
            proc.assert_not_called()
        self.assertEqual(report["status"], "NOT_RUN")

    def test_driver_failure_does_not_expose_messages_or_assume_a_pair(self):
        for error in (
            FileNotFoundError(),
            PermissionError(),
            subprocess.TimeoutExpired("probe", 1),
            subprocess.CalledProcessError(1, "probe", stderr="secret"),
        ):
            with patch("qa_host.subprocess.run", side_effect=error):
                result = host.gpus(True)
            self.assertEqual(result["status"], "UNKNOWN")
            self.assertEqual(result["boards"], [])
            self.assertNotIn("secret", json.dumps(result))

    def test_overwrite_refused_before_observation(self):
        with tempfile.TemporaryDirectory() as root:
            out = Path(root) / "existing"
            out.write_text("previous")
            with patch("qa_host.gpus") as probe:
                with self.assertRaises(FileExistsError):
                    host.run(out, True)
                probe.assert_not_called()
            self.assertEqual(out.read_text(), "previous")
