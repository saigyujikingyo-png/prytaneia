"""Only synthetic host records and the reviewed #33 inputs."""

import asyncio
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from office_apc import Assignment, Host, Lease, Profile, ceiling, digest
from office_models import GLIMMER
from qa_apc_gate import approvals, authorize
from qa_apc_serve import flags
from qa_glimmer_prefix_day import check
from qa_glimmer_tp2_matrix import plan


class TestAPC(unittest.TestCase):
    def setUp(self):
        self.live = True
        self.now = 0
        self.host = Host(clock=lambda: self.now)
        self.scope = Assignment("test", "orders", "desk1", "task1", 1, "read")
        self.profile = Profile("model", "tok", "tmp", "policy", "adapter", "kv")
        self.lease = Lease(self.scope, self.profile, lambda: self.live)
        self.body = dict(
            model=GLIMMER.served,
            stream=True,
            messages=[dict(role="user", content="synthetic")],
        )

    def test_prefix_bounds(self):
        data = json.loads(
            Path(__file__)
            .with_name("docs")
            .joinpath("prytaneia/glimmer-apc-cases.synthetic.json")
            .read_bytes()
        )
        self.assertEqual(len(data["prefix_cases"]), 16)
        old = data["snapshot"]
        for row in data["prefix_cases"]:
            with self.subTest(row["id"]):
                new = old | row["request_patch"]
                args = [old, new, row["same_first_tokens"]]
                self.assertEqual(
                    ceiling(*args, block=16, shared=True), row["expected_ceiling"]
                )
                foreign = old["actor"] != new["actor"] or old["task"] != new["task"]
                self.assertEqual(
                    ceiling(*args, block=16), 0 if foreign else row["expected_ceiling"]
                )

    def test_day(self):
        report = check()
        self.assertEqual(
            (report["before_user_json_chars"], report["after_user_json_chars"]),
            (2396, 62304),
        )

    def test_single_domain(self):
        original = self.host.partition(self.lease)
        self.assertEqual(self.host.partition(self.lease), original)
        self.assertNotEqual(Host().partition(self.lease), original)
        for key in vars(self.scope):
            altered = replace(self.scope, **{key: 2 if key == "acl_epoch" else "other"})
            self.assertNotEqual(
                self.host.partition(replace(self.lease, scope=altered)), original
            )
        for key in vars(self.profile):
            altered = replace(self.profile, **{key: "other"})
            self.assertNotEqual(
                self.host.partition(replace(self.lease, profile=altered)), original
            )
        for bad in (None, True, 0, -1, 1.0):
            with self.assertRaises(ValueError):
                replace(self.scope, acl_epoch=bad)

    def ticket(self):
        return self.host.issue(self.lease, self.body)[0]["cache_salt"]

    def test_malformed(self):
        for key in (
            "cache_salt",
            "principal",
            "actor",
            "task",
            "grant",
            "extra_body",
            "request_id",
            "lora",
            "prefix_cache_hit_limit",
            "prompt_embeds",
            "priority",
            "logprobs",
        ):
            with self.assertRaises(PermissionError):
                self.host.issue(self.lease, self.body | {key: "override"})
        with self.assertRaises(PermissionError):
            self.host.issue(None, self.body)
        key = self.ticket()
        for body in (self.body | {"stream": False}, self.body):
            with self.assertRaises(PermissionError):
                self.host.redeem(key, digest(body))

    def test_deny_stale(self):
        ticket = self.ticket()
        self.now = 10
        with self.assertRaises(PermissionError):
            self.host.redeem(ticket, digest(self.body))
        ticket = self.ticket()
        self.live = False
        with self.assertRaises(PermissionError):
            self.host.redeem(ticket, digest(self.body))
        self.live = True
        ticket = self.ticket()
        self.host.close()
        with self.assertRaises(PermissionError):
            self.host.redeem(ticket, digest(self.body))
        with self.assertRaises(PermissionError):
            self.ticket()

    def test_only_one_concurrent_redeemer(self):
        ticket = self.ticket()

        def use(_):
            try:
                self.host.redeem(ticket, digest(self.body))
                return 1
            except PermissionError:
                return 0

        with ThreadPoolExecutor(max_workers=10) as ex:
            self.assertEqual(sum(ex.map(use, range(30))), 1)

    def test_socket(self):
        with TemporaryDirectory() as td:
            path = Path(td) / "admit"
            with approvals(self.host, path):
                body, trace = self.host.issue(self.lease, self.body)
                raw = json.dumps(body).encode()
                result = json.loads(asyncio.run(authorize(path, raw)))
                self.assertEqual(result.pop("request_id"), "n" + trace)
                self.assertEqual(
                    result.pop("cache_salt"), self.host.partition(self.lease)
                )
                self.assertEqual(result, self.body)
                with self.assertRaises(PermissionError):
                    asyncio.run(authorize(path, raw))
            self.assertFalse(path.exists())

    def test_matrix(self):
        old = [
            "--enforce-eager",
            "--disable-prefix-caching",
            "--disable-custom-all-reduce",
        ]
        for row in plan():
            arm = row["id"].rsplit("-", 1)[0]
            candidate = flags(old, arm, "B" if row["prefix_caching"] else "A")
            self.assertEqual("--enforce-eager" in candidate, row["enforce_eager"])
            self.assertEqual(
                "--disable-custom-all-reduce" in candidate,
                not row["allow_custom_all_reduce"],
            )
            self.assertEqual("--middleware" in candidate, row["prefix_caching"])
        self.assertEqual(flags(old, "G0-p0r0", "A"), old)
        for arm, stage in (("G0-p1r0", "A"), ("G3-p1r0", "B"), ("--host", "A")):
            with self.assertRaises(ValueError):
                flags(old, arm, stage)


class TestRevoke(unittest.TestCase):
    def test_retire_withdraws_pending_and_blocks_generation_exit(self):
        from office_apc import Bound, digest

        lease = Lease(
            Assignment("C", "ops", "worker", "task", 1, "review"),
            Profile("model", "tokenizer", "template", "policy", "adapter", "kv"),
            lambda: True,
        )
        other = replace(lease, scope=replace(lease.scope, actor="other"))
        upgraded = replace(lease, scope=replace(lease.scope, acl_epoch=2))
        host = Host()
        removed = []
        host.bind_discard(removed.append)
        body = dict(
            model=GLIMMER.served,
            stream=True,
            messages=[dict(role="user", content="demo")],
        )
        ticket, _ = host.issue(lease, body)
        opaque = host.partition(lease)
        client = Bound().bind_host(host, None)
        with self.assertRaises(PermissionError):
            with client.assignment(lease):
                host.retire(replace(lease, current=lambda: False))
                host.retire(lease)
        self.assertEqual(removed, [opaque])
        with self.assertRaises(PermissionError):
            host.redeem(ticket["cache_salt"], digest(body))
        with self.assertRaises(PermissionError):
            host.issue(lease, body)
        for current in (other, upgraded):
            self.assertNotEqual(host.partition(current), opaque)
            admitted, _ = host.issue(current, body)
            self.assertEqual(
                host.redeem(admitted["cache_salt"], digest(body)).lease, current
            )
        host.close()
        with self.assertRaises(PermissionError):
            host.partition(other)
