"""Independent host grants and full-wire proofs. No hardware or network required."""

import asyncio
import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from office_apc import Assignment, Host, Lease, Profile, digest
from office_apc_public import (
    Bulletin,
    Editions,
    TokenProof,
    answer_body,
    short_note,
    view_for,
)
from qa_apc_gate import approvals, authorize, claim
from qa_apc_segment import splice


class TestPublic(unittest.TestCase):
    def setUp(self):
        self.now = 2
        self.live = True
        self.host = Host(clock=lambda: self.now)
        self.scope = Assignment("org", "team", "one", "case1", 1, "review")
        self.profile = Profile("model", "tok", "template", "policy", "desk", "engine")
        self.base = Lease(self.scope, self.profile, lambda: self.live)
        self.other = replace(
            self.base, scope=replace(self.scope, actor="two", task="case2")
        )
        self.b = Bulletin(
            "org",
            "team",
            "review",
            "issue",
            1,
            1,
            frozenset(["one", "two"]),
            "合成文件\n已放行4件。",
            10,
        )
        self.ids = list(range(175))

        def measure(body, profile):
            return TokenProof(digest(self.ids), len(self.ids), 85)

        self.authority = Editions(measure, clock=lambda: self.now)
        self.authority.publish(self.b)
        self.host.bind_public(self.authority)
        self.view = view_for(self.b.text, "剩余多少？", first=True)
        self.wire = answer_body(self.view, measure=True)

    def grant(self, employee=None, *, record=None, view=None):
        return self.authority.authorize(
            employee or self.base, record or self.b, view or self.view
        )

    def test_principal_scope_and_wire(self):
        first = self.grant()
        second = self.grant(
            self.other, view=view_for(self.b.text, "谁负责？", first=True)
        )
        self.assertEqual(first.shared.domain, second.shared.domain)
        self.assertNotEqual(self.host.partition(first), self.host.partition(second))
        self.assertNotEqual(first.shared.body, second.shared.body)
        for field in vars(self.scope):
            if field in ("actor", "task"):
                continue
            s = replace(
                self.scope, **{field: 2 if field == "acl_epoch" else "different"}
            )
            with self.subTest(field=field), self.assertRaises(PermissionError):
                self.grant(replace(self.base, scope=s))
        outside = replace(self.base, scope=replace(self.scope, actor="outside"))
        with self.assertRaises(PermissionError):
            self.grant(outside)
        with self.assertRaises(PermissionError):
            self.host.issue(second, self.wire)
        for field in vars(self.profile):
            that = self.grant(
                replace(self.base, profile=replace(self.profile, **{field: "other"}))
            )
            self.assertNotEqual(that.shared.domain, first.shared.domain)
        with self.assertRaises(PermissionError):
            self.host.bind_public(self.authority)

    def test_ignore_neither_extra_fields_nor_reordered_question(self):
        malicious = [
            dict(self.view, identity="two"),
            dict(self.view, evidence=[]),
            dict(self.view, question="  "),
            dict(self.view, available=[]),
            dict(self.view, calculation="1"),
            dict(self.view, numbers=[]),
            dict(self.view, evidence=self.view["evidence"] * 2),
            view_for(self.b.text + "0", self.view["question"], first=True),
            view_for(self.b.text, self.view["question"], first=False),
        ]
        for view in malicious:
            with self.subTest(view=view), self.assertRaises(PermissionError):
                self.grant(view=view)
        old = view_for(self.b.text, self.view["question"], first=False)
        private_first = self.authority.authorize(self.base, self.b, old, first=False)
        self.assertNotEqual(private_first.shared.domain, self.grant().shared.domain)
        for b in [
            dict(self.wire, cache_salt="a" * 48),
            dict(self.wire, temperature=2),
            dict(self.wire, messages=list(reversed(self.wire["messages"]))),
        ]:
            with self.assertRaises(PermissionError):
                self.host.issue(self.grant(), b)

    def test_cannot_copy_or_expand_a_grant(self):
        g = self.grant()
        for impostor in (
            replace(g, shared=replace(g.shared)),
            replace(g, scope=self.other.scope),
            replace(g, profile=replace(g.profile, adapter="new")),
            replace(g, shared=replace(g.shared, authorized=lambda: True)),
            replace(
                g,
                shared=replace(
                    g.shared, tokens=replace(g.shared.tokens, public_end=160)
                ),
            ),
        ):
            with self.assertRaises(PermissionError):
                self.host.partition(impostor)
        with self.assertRaises(PermissionError):
            self.grant(record=replace(self.b))
        with self.assertRaises(PermissionError):
            Host().partition(g)

    def test_revisions_and_withdrawal(self):
        g = self.grant()
        ticket, _ = self.host.issue(g, self.wire)
        for b in (
            self.b,
            replace(self.b, text="改过"),
            replace(self.b, revision=2, members=frozenset(["one"])),
        ):
            with self.assertRaises(PermissionError):
                self.authority.publish(b)
        updated = replace(self.b, revision=2)
        self.authority.publish(updated)
        with self.assertRaises(PermissionError):
            self.host.redeem(ticket["cache_salt"], digest(self.wire))
        with self.assertRaises(PermissionError):
            self.authority.revoke(self.b)
        g2 = self.grant(record=updated)
        self.assertNotEqual(g.shared.domain, g2.shared.domain)
        self.authority.revoke(updated)
        with self.assertRaises(PermissionError):
            self.host.partition(g2)
        with self.assertRaises(PermissionError):
            self.authority.publish(replace(updated, revision=3))
        current = replace(updated, acl_epoch=2, members=frozenset(["two"]))
        self.authority.publish(current)
        with self.assertRaises(PermissionError):
            self.grant(record=current)
        g3 = self.grant(
            replace(self.other, scope=replace(self.other.scope, acl_epoch=2)),
            record=current,
        )
        self.assertNotEqual(g2.shared.domain, g3.shared.domain)
        self.now = 10
        with self.assertRaises(PermissionError):
            self.host.partition(g3)
        with self.assertRaises(PermissionError):
            self.grant(record=current)

    def test_retire_parent_and_siblings(self):
        discarded = set()
        self.host.bind_discard(discarded.add)
        g = self.grant()
        one = self.host.partition(g)
        ticket, _ = self.host.issue(g, self.wire)
        new = replace(self.b, revision=2)
        self.authority.publish(new)
        sibling = self.grant(record=new)
        two = self.host.partition(sibling)
        root = self.host.partition(self.base)
        self.host.retire(g)
        self.assertEqual(discarded, {root, one, two})
        for a in (sibling, self.base, self.grant(record=new)):
            with self.assertRaises(PermissionError):
                self.host.partition(a)
        with self.assertRaises(PermissionError):
            self.host.redeem(ticket["cache_salt"], digest(self.wire))
        self.host.partition(self.grant(self.other, record=new))
        with self.assertRaises(PermissionError):
            self.host.ensure(two)
        with self.assertRaises(PermissionError):
            self.host.ensure(one)

    def test_scheduler_handoff_single_use(self):
        g = self.grant()
        with TemporaryDirectory() as root:
            path = Path(root) / "q"
            with approvals(self.host, path):

                def exchange():
                    req, _ = self.host.issue(g, self.wire)
                    result = json.loads(
                        asyncio.run(authorize(path, json.dumps(req).encode()))
                    )
                    return (path, result["request_id"], result["cache_salt"])

                info = exchange()
                domain, limit = claim(*info, self.ids)
                self.assertNotEqual(domain, info[2])
                self.assertEqual(limit, 85)
                with self.assertRaises(PermissionError):
                    claim(*info, self.ids)
                info = exchange()
                with self.assertRaises(PermissionError):
                    claim(*info, self.ids[:-1] + [0])
                with self.assertRaises(PermissionError):
                    claim(*info, self.ids)
                info = exchange()
                self.authority.revoke(self.b)
                with self.assertRaises(PermissionError):
                    claim(*info, self.ids)

    def test_splice_only_whole_blocks_after_native_verification(self):
        def chain(req):
            return [(req.cache_salt, i) for i in range(len(req.prompt_token_ids) // 64)]

        r = SimpleNamespace(
            cache_salt="private",
            prompt_token_ids=self.ids,
            num_tokens=len(self.ids),
            _block_hasher=chain,
        )
        r.block_hashes = chain(r)
        for stop in (0, -1, True, 175, 176):
            with self.assertRaises(ValueError):
                splice(r, "public", stop, 64)
        with self.assertRaises(ValueError):
            splice(r, "private", 85, 64)
        with self.assertRaises(ValueError):
            splice(r, "public", 85, 16)
        self.assertEqual(splice(r, "public", 63, 64), 0)
        self.assertEqual(splice(r, "public", 85, 64), 1)
        self.assertEqual(r.block_hashes, [("public", 0), ("private", 1)])
        with self.assertRaises(ValueError):
            splice(r, "public", 85, 64)
        self.assertEqual(r.cache_salt, "private")
        self.assertEqual(r.block_hashes, [("public", 0), ("private", 1)])

    def test_prose_is_the_only_layout_trial(self):
        self.assertTrue(short_note(self.b.text))
        for value in ("a\tb", "a|b", "1=2", "a\n" * 6, "若" * 180, "", None):
            self.assertFalse(short_note(value))
