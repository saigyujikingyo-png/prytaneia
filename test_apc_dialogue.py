"""No GPU, no access to the network or staff accounts."""

from copy import deepcopy
from dataclasses import replace
import unittest

from office_apc import Assignment, Host, Lease, Profile, digest
from office_apc_public import Editions
from office_models import GLIMMER
from qa_apc_cohorts import subjects, tickets
from qa_apc_day import issue
from qa_glimmer_dialogue import CHAT, compile_request


class DialogueScope(unittest.TestCase):
    def setUp(self):
        self.host = Host()
        self.addCleanup(self.host.close)
        self.lease = Lease(
            Assignment("co", "test", "desk-1", "ticket", 1, "qa"),
            Profile("model", "tok", "tmpl", "policy", "qa-dialogue-v1", "tp2"),
            lambda: True,
        )
        self.request = dict(
            compile_request(CHAT, 1, ["start"], None), model=GLIMMER.served
        )

    def test_mints_only_once(self):
        packet, tag = self.host.issue(self.lease, self.request)
        t = packet["cache_salt"]
        claim = self.host.redeem(t, digest(self.request))
        self.assertEqual(claim.trace, tag)
        self.assertIsNone(claim.public)
        with self.assertRaises(PermissionError):
            self.host.redeem(t, digest(self.request))

    def test_deny_custom_tools_and_admin_flags(self):
        for key, value in [
            ("cache_salt", "caller"),
            ("request_id", "h123"),
            ("tool_choice", "required"),
            ("parallel_tool_calls", True),
            ("tools", []),
            ("priority", 0),
        ]:
            with self.subTest(key=key), self.assertRaises(PermissionError):
                self.host.issue(self.lease, {**self.request, key: value})
        forged = deepcopy(self.request)
        forged["tools"][0]["function"]["name"] = "hestia_write"
        with self.assertRaises(PermissionError):
            self.host.issue(self.lease, forged)

    def test_no_cross_profile_or_bulletin(self):
        for lease in [
            replace(self.lease, shared=object()),
            replace(self.lease, profile=replace(self.lease.profile, adapter="staff")),
            replace(self.lease, scope=replace(self.lease.scope, purpose="read")),
        ]:
            with self.assertRaises(PermissionError):
                self.host.issue(lease, self.request)

    def test_after_revocation(self):
        b, _ = self.host.issue(self.lease, self.request)
        self.host.retire(self.lease)
        with self.assertRaises(PermissionError):
            self.host.redeem(b["cache_salt"], digest(self.request))

    def test_two_disjoint_audiences_same_inputs(self):
        rows = list(subjects())
        self.assertEqual(len({digest(c) for _, _, c in rows}), 1)
        self.assertEqual(len({m["desk"] for m, _, _ in rows}), 10)
        self.assertEqual(len({m["scope"] for m, _, _ in rows}), 2)
        editions = issue(rows, Editions(lambda *_: None))
        self.assertEqual(len(editions), 2)

    def test_each_desk_has_a_unique_marker(self):
        items = [i for j in range(3) for i in tickets(j)]
        self.assertEqual(len(set(x[1] for x in items)), 30)
        for body, key in items:
            self.assertIn(key, str(body))
            self.assertNotIn("cache_salt", body)
            self.assertNotIn("tools", body)
        for val in (True, None, -1, 3):
            with self.assertRaises(ValueError):
                list(tickets(val))


class DialogueDriver(unittest.TestCase):
    def connect(self, flags):
        from contextlib import redirect_stderr
        import io
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from qa_apc_office import main

        with TemporaryDirectory() as folder:
            argv = [
                "driver",
                "--out",
                folder + "/test",
                "--codex",
                "local-cli",
                "--server",
                "offline-engine",
                "--",
                *flags,
            ]
            with (
                patch("sys.argv", argv),
                patch("subprocess.Popen") as process,
                patch("qa_apc_dialogue.run_connected") as dialogue,
                patch("qa_apc_office.run_connected") as office,
                redirect_stderr(io.StringIO()),
            ):
                try:
                    main()
                except SystemExit as e:
                    process.assert_not_called()
                    self.assertEqual(e.code, 2)
                    return "refused"
                run = dialogue if dialogue.called else office
                self.assertEqual(dialogue.call_count + office.call_count, 1)
                run.assert_called_once_with(
                    process.return_value.__enter__.return_value,
                    Path("local-cli"),
                    Path(folder) / "test",
                    10,
                )
                return "compact" if dialogue.called else "office"

    def test_attach_expected_driver(self):
        for action in ("compact", "office"):
            self.assertEqual(
                self.connect(["--serve-synthetic", "--action", action]), action
            )

    def test_no_implicit_actions(self):
        for flags in (
            [],
            ["--action", "compact"],
            ["--serve-synthetic", "--action"],
            ["--serve-synthetic", "--action", "office", "--action", "compact"],
            ["--serve-synthetic", "--action", "office", "--action=compact"],
            ["--serve-synthetic", "--action", "smoke", "--out", "office"],
        ):
            self.assertEqual(self.connect(flags), "refused")
