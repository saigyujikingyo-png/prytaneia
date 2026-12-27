"""Glimmer is the Codex default. Old identities remain scoped to the original task."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from central import Rejected
from inference import LocalChat
import office
from office_authority import Office, Offline
from office_codex import CodexChat
import office_gemma
import office_models as models
import office_web
import qa_gemma
import qa_profile
from test_alpha_files import Fixture

BASE = "http://127.0.0.1:18511/v1"
OLD, NEW = models.GEMMA, models.GLIMMER


class RetiredEntrypoints(unittest.TestCase):
    def test_only_allowlisted_active_targets_can_be_launched(self):
        self.assertIs(models.DEFAULT_PROFILE, NEW)
        self.assertEqual(set(models.PROFILES), {"glimmer", "qwen38"})
        for retired in (OLD.adapter, OLD.codex_adapter):
            self.assertIn(retired, models.PROFILE_NAMES)
            self.assertIn(retired, models.RETIRED_NAMES)
        with (
            patch("office_codex.Runtime") as binary,
            patch("qa_tp2_snapshot.verify_files") as verify,
        ):
            for action, args in (
                (office_gemma.prepare, (Path("unused"), 18511)),
                (office_gemma.GemmaChat, (BASE,)),
                (models.prepare, (Path("unused"), 18511, OLD.key)),
                (models.ProfileChat, (BASE, OLD.key)),
                (CodexChat, (BASE, OLD.key, Path("unused"))),
            ):
                with (
                    self.subTest(action=action),
                    self.assertRaisesRegex(ValueError, "retired"),
                ):
                    action(*args)
            binary.assert_not_called()
            verify.assert_not_called()

    def test_no_retired_command_falls_through_to_new_weights(self):
        web = ["serve", "--data", "unused"]
        for runner, flags in (
            (office_gemma.main, ["--serve-synthetic", "--weights", "unused"]),
            (qa_gemma.main, ["--port", "18511", "--out", "unused"]),
            (qa_profile.main, ["--profile", "gemma"]),
            (models.main, ["--profile", "gemma", "--weights", "unused"]),
            (office_web.main, web + ["--model", OLD.key]),
            (
                office_web.main,
                web
                + [
                    "--model",
                    "http",
                    "--http-synthetic-only",
                    "--served-model",
                    OLD.served,
                ],
            ),
            (office.main, web + ["--model", "GEMMA4-31B"]),
        ):
            with (
                self.subTest(command=runner.__module__, flags=flags),
                patch("sys.argv", ["demo", *flags]),
                patch("office_web.Office") as store,
                patch("os.execve") as launch,
                redirect_stderr(StringIO()) as error,
                self.assertRaises(SystemExit) as exit_code,
            ):
                runner()
            self.assertEqual(exit_code.exception.code, 2)
            self.assertIn("Gemma is retired", error.getvalue())
            store.assert_not_called()
            launch.assert_not_called()

    def test_disabled_http_and_adapter_ids_are_rejected_before_ledger_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ledger"
            for model in (
                "gemma",
                "Gemma4-31B",
                OLD.repository,
                OLD.served,
                OLD.adapter,
                OLD.codex_adapter,
                "google/gemma-4-31B-it",
            ):
                engine = LocalChat(BASE, model)
                with (
                    self.subTest(model=model),
                    self.assertRaisesRegex(ValueError, "retired"),
                ):
                    Office(root, engine, workers=0)
                engine.name = "custom"
                with self.assertRaisesRegex(ValueError, "retired"):
                    Office(root, engine, workers=0)
                self.assertFalse(root.exists())
        for name in ("glimmer", "qwen38", "local-chat:fixture", "off", "reference"):
            self.assertEqual(models.model_argument(name), name)

    def test_launcher_without_profile_pins_glimmer_and_checks_only(self):
        with (
            patch("sys.argv", ["launcher", "--weights", "unused"]),
            patch.object(models, "prepare", return_value=({}, [])) as prepare,
            patch("os.execve") as launch,
            redirect_stdout(StringIO()) as output,
        ):
            models.main()
        prepare.assert_called_once_with(Path("unused"), 8000, NEW.key)
        self.assertIn(NEW.served, output.getvalue())
        launch.assert_not_called()

    def test_codex_implicit_glimmer_requires_same_guards_as_explicit(self):
        web = ["office_web.py", "serve", "--data", "unused", "--harness", "codex"]
        for options in ([], ["--codex-bin", "/unused"], ["--http-synthetic-only"]):
            with (
                self.subTest(options=options),
                patch.object(sys, "argv", web + options),
                patch("office_web.Office") as store,
                patch("office_codex.Runtime") as binary,
                redirect_stderr(StringIO()),
                self.assertRaises(SystemExit) as err,
            ):
                office_web.main()
            self.assertEqual(err.exception.code, 2)
            store.assert_not_called()
            binary.assert_not_called()

    def test_ordinary_startup_never_starts_local_weights(self):
        class StopBeforeOpening(Exception):
            pass

        for options, expected in (
            ([], None),
            (["--model", "off"], "off"),
            (
                [
                    "--harness",
                    "codex",
                    "--http-synthetic-only",
                    "--codex-bin",
                    "/unused",
                ],
                NEW.codex_adapter,
            ),
            (["--model", "glimmer", "--http-synthetic-only"], NEW.adapter),
        ):
            with (
                self.subTest(options=options),
                patch("sys.argv", ["demo", "serve", "--data", "unused", *options]),
                patch("office_web.Office", side_effect=StopBeforeOpening) as store,
                patch("office_codex.Runtime") as binary,
                self.assertRaises(StopBeforeOpening),
            ):
                office_web.main()
            self.assertEqual(getattr(store.call_args.args[1], "name", None), expected)
            self.assertEqual(binary.call_count, int(expected == NEW.codex_adapter))


class ArchivedOwnership(Fixture):
    def test_each_legacy_identity_requires_a_distinct_explicit_successor(self):
        self.publish()
        # Seed old rows through watch(), without running any retired inference.
        prior = {}
        for adapter in sorted(models.RETIRED_NAMES):
            with patch.object(self.app.engine, "name", adapter):
                task = self.app.watch(
                    "p0",
                    self.d,
                    "Synthetic watch",
                    "latest",
                    None,
                    ["eta"],
                    180,
                    2,
                    self.nonce(),
                )["task"]
                prior[task] = adapter
                self.assertEqual(self.app.report("p0", task)["state"], "waiting")
        self.app.stop()
        self.app = Office(self.root, Offline(), workers=0, clock=lambda: self.now[0])
        self.assertEqual(self.app.watch_switches("p0"), [])
        self.app.stop()
        self.now[0] += 12
        self.app = Office(
            self.root,
            models.ProfileChat(BASE, NEW.key),
            workers=0,
            clock=lambda: self.now[0],
        )
        plans = self.app.watch_switches("p0")
        self.assertEqual({p["task"]: p["from_adapter"] for p in plans}, prior)
        for plan in plans:
            old = plan["task"]
            self.assertEqual(plan["to_adapter"], NEW.adapter)
            self.assertEqual(self.app.report("p0", old)["state"], "waiting")
            args = old, plan["pin"], self.nonce()
            self.assertRaises(Rejected, self.app.switch_watch, "p1", *args)
            successor = self.app.switch_watch("p0", *args)
            self.assertEqual(successor, self.app.switch_watch("p0", *args))
            prev = self.app.report("p0", old)
            new = self.app.report("p0", successor["task"])
            self.assertEqual((prev["adapter"], prev["state"]), (prior[old], "closed"))
            self.assertEqual((new["adapter"], new["state"]), (NEW.adapter, "waiting"))
            self.assertEqual((new["budget"], new["deadline"]), (2, 1180))
        self.assertEqual(self.app.watch_switches("p0"), [])
