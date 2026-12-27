"""Deliberate cold switches. All identities and local responses are synthetic."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from central import Rejected
from office_authority import Office, Offline
import office_gemma
import office_web
from qa_model_candidates import TP2_SOURCES
from test_alpha_files import Fixture

GLIMMER = (
    "meta-models/Muse-Glimmer-1.5-30B-NVFP4@10be8b0abc62ea899ac715f7d9ad29517b203604"
)
QWEN = "nvidia/Qwen3.8-27B-NVFP4@482ca0f3832238542f8f5295dde86b5f22711d80"
BASE = "http://127.0.0.1:18501/v1"


class Profiles(unittest.TestCase):
    def test_two_reviewed_profiles_keep_the_selected_default_and_pin_the_snapshot(self):
        import office_models as m

        self.assertEqual(m.PROFILES["glimmer"].served, GLIMMER)
        self.assertEqual(m.PROFILES["qwen38"].served, QWEN)
        self.assertEqual(m.ProfileChat(BASE, "glimmer").name, "glimmer-tp2:" + GLIMMER)
        with tempfile.TemporaryDirectory() as root:
            for key, served, budget in (
                ("glimmer", GLIMMER, "0.88"),
                ("qwen38", QWEN, "0.88"),
            ):
                with self.subTest(profile=key):
                    source = (
                        TP2_SOURCES.with_name(m.GLIMMER.manifest)
                        if key == "glimmer"
                        else TP2_SOURCES
                    )
                    entry = json.loads(source.read_bytes())[served.split("@")[0]]
                    with patch("qa_tp2_snapshot.verify_files") as check:
                        _, argv = m.prepare(Path(root), 18501, key)
                        check.assert_called_once_with(Path(root), entry)
                    for option, value in {
                        "--served-model-name": served,
                        "--tensor-parallel-size": "2",
                        "--gpu-memory-utilization": budget,
                        "--host": "127.0.0.1",
                    }.items():
                        self.assertEqual(argv.count(option), 1)
                        self.assertEqual(argv[argv.index(option) + 1], value)
                    self.assertIn("--disable-prefix-caching", argv)
                    self.assertNotIn("--trust-remote-code", argv)
                    chat = m.ProfileChat(BASE, key)
                    self.assertEqual(chat.name, key + "-tp2:" + served)
                    self.assertEqual(chat.model, served)
            with self.assertRaises(ValueError):
                m.prepare(Path(root), 18501, "unknown")
            with self.assertRaises(ValueError):
                m.ProfileChat(BASE, "qwen4")

    def test_second_revision_of_the_same_repository_has_a_separate_inventory(self):
        from dataclasses import replace
        from hashlib import sha256
        import office_models as m

        old = m.QWEN38
        revised = json.loads(TP2_SOURCES.read_bytes())[old.repository]
        revised["revision"] = "a" * 40
        digest = sha256(
            json.dumps(revised, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        new = replace(
            old,
            key="qwen-test",
            revision=revised["revision"],
            entry_sha256=digest,
            manifest="test.json",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "baseline.json"
            path.write_bytes(TP2_SOURCES.read_bytes())
            (root / "test.json").write_text(json.dumps({old.repository: revised}))
            with (
                patch("qa_model_candidates.TP2_SOURCES", path),
                patch.object(m, "PROFILES", m._registry(old, new)),
                patch("qa_tp2_snapshot.verify_files") as check,
            ):
                for selected in (old, new, old):
                    _, argv = m.prepare(root, 8000, selected.key)
                    self.assertEqual(
                        argv[argv.index("--served-model-name") + 1], selected.served
                    )
                    self.assertEqual(
                        check.call_args.args[1]["revision"], selected.revision
                    )
                self.assertEqual(path.read_bytes(), TP2_SOURCES.read_bytes())
                self.assertNotEqual(
                    m.ProfileChat(BASE, new.key).name, m.ProfileChat(BASE, old.key).name
                )
                with self.assertRaises(ValueError):
                    m.ProfileChat(BASE, new.key)._decode_event(
                        json.dumps(dict(model=old.served, id="x")), None
                    )

        for invalid in (
            replace(new, key=old.key),
            replace(new, key="http"),
            replace(new, revision=old.revision),
            replace(new, revision="main"),
            replace(new, entry_sha256="short"),
            replace(new, manifest="../file.json"),
        ):
            with self.assertRaises(ValueError):
                m._registry(old, invalid)

    def test_new_profile_cannot_silently_use_a_different_snapshot(self):
        import office_models as m

        raw = json.loads(TP2_SOURCES.read_bytes())
        raw[QWEN.split("@")[0]]["files"]["tokenizer.json"]["sha256"] = "0" * 64
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "altered.json"
            path.with_name(m.GLIMMER.manifest).write_bytes(
                TP2_SOURCES.with_name(m.GLIMMER.manifest).read_bytes()
            )
            path.write_text(json.dumps(raw))
            with (
                patch("qa_model_candidates.TP2_SOURCES", path),
                patch("qa_tp2_snapshot.verify_files") as verify,
            ):
                with self.assertRaisesRegex(ValueError, "manifest"):
                    m.prepare(Path(tmp), 18501, "qwen38")
                verify.assert_not_called()
                m.prepare(Path(tmp), 18501, "glimmer")
                self.assertEqual(verify.call_count, 1)

    def test_no_cli_backdoor_to_arbitrary_models_or_endpoints(self):
        import office_models as m

        user = ["office_web.py", "serve", "--data", "unused", "--model"]
        for extra in (
            ["qwen38"],
            ["qwen38", "--http-synthetic-only", "--base-url", "http://example.org/v1"],
            ["qwen38", "--http-synthetic-only", "--served-model", "override"],
            ["qwen38", "--http-synthetic-only", "--context", "8192"],
            ["qwen4", "--http-synthetic-only"],
        ):
            with (
                self.subTest(args=extra),
                patch.object(sys, "argv", user + extra),
                patch("office_web.Office") as opened,
                redirect_stderr(StringIO()),
                self.assertRaises(SystemExit) as err,
            ):
                office_web.main()
            self.assertEqual(err.exception.code, 2)
            opened.assert_not_called()

        args = ["launcher", "--weights", "unused"]
        for launch, flags in (
            (m.main, []),
            (m.main, ["--profile", "new"]),
            (office_gemma.main, ["--profile", "qwen38"]),
        ):
            with (
                self.subTest(flags=flags),
                patch.object(sys, "argv", args + flags),
                patch("os.execve") as start,
                redirect_stderr(StringIO()),
                self.assertRaises(SystemExit) as err,
            ):
                launch()
            self.assertEqual(err.exception.code, 2)
            start.assert_not_called()


def local(key):
    """No sockets in state-machine tests. The CLI exercise uses real HTTP."""
    from office_models import ProfileChat

    engine = ProfileChat(BASE, key)
    engine.calls = []

    def answer(run, current):
        engine.calls.append((run["id"], list(run["evidence"])))
        return "synthetic response"

    engine.generate = answer
    return engine


class Switches(Fixture):
    def setUp(self):
        super().setUp()
        self.v = self.publish()
        self.glimmer, self.qwen = local("glimmer"), local("qwen38")
        self.boot(self.glimmer)

    def boot(self, engine, workers=1):
        self.app.stop()
        self.app = Office(self.root, engine, workers=workers, clock=lambda: self.now[0])

    def follow(self, *, owner="p0", topic=("eta",), pinned=None, budget=3):
        return self.app.watch(
            owner,
            self.d,
            "Check only this order",
            "latest" if pinned is None else "exact",
            pinned,
            list(topic),
            180,
            budget,
            self.nonce(),
        )["task"]

    def fact(self, topic="eta", old=0):
        return self.app.fact("p0", self.d, topic, "private value", old, self.nonce())[
            "event"
        ]

    def plan(self, owner="p0"):
        (item,) = self.app.watch_switches(owner)
        return item

    def switch(self, plan, *, who="p0", nonce=None):
        return self.app.switch_watch(
            who, plan["task"], plan["pin"], nonce or self.nonce()
        )

    def test_waiting_owner_approves_once_then_new_evidence_wakes_successor(self):
        self.right("p:p1", "read")
        old = self.follow(owner="p1", topic=("eta", "stock"))
        self.boot(self.qwen)
        self.assertEqual(self.app.watch_switches("p0"), [])
        with patch.object(self.app, "read", side_effect=AssertionError("read content")):
            plan = self.plan("p1")
            self.assertEqual(plan["task"], old)
            self.assertEqual(plan["from_adapter"], "glimmer-tp2:" + GLIMMER)
            self.assertEqual(plan["to_adapter"], "qwen38-tp2:" + QWEN)
            self.assertFalse(plan["ready"])
            self.assertNotIn("Check only this order", json.dumps(plan))
            self.assertRaises(Rejected, self.switch, plan)
            self.now[0] += 42
            transfer = self.switch(plan, who="p1", nonce="yes")
            self.assertEqual(self.switch(plan, who="p1", nonce="yes"), transfer)
        new = transfer["task"]
        self.assertEqual(transfer, {"task": new, "previous": old})
        self.assertNotEqual(new, old)
        self.assertEqual(self.app.report("p1", old)["state"], "closed")
        state = self.app.report("p1", new)
        self.assertEqual(state["state"], "waiting")
        self.assertEqual(state["deadline"], 1180)
        self.assertEqual(state["budget"], 3)
        self.assertEqual(state["objective"], "Check only this order")
        self.assertEqual(self.app.watch_switches("p1"), [])
        stock = self.fact("stock")
        self.assertEqual(self.qwen.calls, [])
        eta = self.fact()
        self.wait(new, owner="p1")
        self.assertEqual(self.qwen.calls, [(new, [self.v, eta, stock])])
        self.assertEqual(self.glimmer.calls, [])
        self.assertEqual(self.app.messages("p1", task=old), [])
        self.assertEqual(self.app.messages("p0"), [])
        self.right("p:p1", "read", active=False)
        self.assertIsNone(self.app.messages("p1", task=new)[0]["text"])

    def test_current_answer_survives_and_confirmation_is_for_changed_evidence_only(
        self,
    ):
        old = self.follow(budget=2)
        first = self.fact()
        self.wait(old)
        original = self.app.messages("p0")
        self.boot(self.qwen)
        self.assertEqual(self.app.messages("p0"), original)
        self.assertEqual(self.app.watch_switches("p0"), [])
        second = self.fact(old=first)
        self.wait(old, "blocked")
        plan = self.plan()
        self.assertTrue(plan["ready"])
        self.assertEqual(plan["remaining"], 1)
        self.assertEqual(self.qwen.calls, [])
        self.assertIsNone(self.app.messages("p0", task=old)[0]["text"])
        self.now[0] = 1100.5
        new = self.switch(plan)["task"]
        self.wait(new)
        self.assertEqual(self.qwen.calls, [(new, [self.v, second])])
        self.assertEqual(self.app.report("p0", new)["deadline"], 1180)
        self.assertEqual(self.app.report("p0", old)["adapter"], self.glimmer.name)
        self.assertEqual(self.app.report("p0", new)["budget"], 1)
        self.fact(old=second)
        self.wait(new, "exhausted")
        self.assertEqual(len(self.glimmer.calls) + len(self.qwen.calls), 2)

    def test_partial_facts_and_selected_version_invalidate_but_other_work_is_silent(
        self,
    ):
        old = self.follow(topic=("eta", "source", "stock"))
        self.boot(self.qwen)
        prior = self.plan()
        self.fact("stock")
        self.assertEqual(self.app.report("p0", old)["state"], "waiting")
        self.assertRaises(Rejected, self.switch, prior)
        next_plan = self.plan()
        self.assertNotEqual(next_plan["pin"], prior["pin"])
        self.assertNotIn("private value", json.dumps(next_plan))
        self.assertEqual(next_plan["missing_topics"], ["eta", "source"])
        self.publish(b"new", self.v)
        self.assertRaises(Rejected, self.switch, next_plan)
        final = self.plan()
        self.fact("unrelated")
        self.assertEqual(final, self.plan())
        self.assertEqual(self.switch(final)["previous"], old)

    def test_exact_pin_requires_historical_right_and_cannot_cross_a_regrant(self):
        self.right("p:p1", "read")
        old = self.follow(owner="p1", pinned=self.v)
        self.boot(self.qwen)
        plan = self.plan("p1")
        self.publish(b"updated", self.v)
        self.assertEqual(self.app.watch_switches("p1"), [])
        self.assertRaises(Rejected, self.switch, plan, who="p1")
        self.right("p:p1", "history")
        history = self.plan("p1")
        self.assertEqual(history["selector"], "exact")
        self.assertEqual(history["version"], self.v)
        self.right("p:p1", "history", active=False)
        self.right("p:p1", "history")
        self.assertRaises(Rejected, self.switch, history, who="p1")
        fresh = self.plan("p1")
        new = self.switch(fresh, who="p1")["task"]
        f = self.fact()
        self.wait(new, owner="p1")
        self.assertEqual(self.qwen.calls, [(new, [self.v, f])])
        self.assertEqual(self.app.report("p1", old)["state"], "closed")

    def test_reversed_switch_and_rollback_recheck_the_serving_profile(self):
        self.boot(self.qwen)
        old = self.follow()
        self.boot(self.glimmer)
        plan = self.plan()
        self.boot(self.qwen)
        self.assertRaises(Rejected, self.switch, plan)
        self.assertEqual(self.app.watch_switches("p0"), [])
        self.boot(Offline())
        self.assertRaises(Rejected, self.switch, plan)
        self.assertEqual(self.app.watch_switches("p0"), [])
        self.boot(self.glimmer)
        self.assertEqual(self.switch(self.plan())["previous"], old)

    def test_unrelated_manual_and_deterministic_tasks_never_route_to_inference(self):
        self.boot(Offline())
        off = self.follow()
        exact = self.app.follow_field("p0", self.d, "eta", None, 60, 2, self.nonce())[
            "task"
        ]
        self.boot(self.qwen)
        self.assertEqual(self.app.watch_switches("p0"), [])
        for task in (off, exact):
            self.assertRaises(
                Rejected, self.app.switch_watch, "p0", task, "0" * 64, self.nonce()
            )
        self.fact()
        self.wait(off, "blocked")
        self.app.set_field("p0", self.d, "eta", self.v, "allowed", 0, self.nonce())
        self.assertEqual(self.app.messages("p0", task=exact)[0]["text"], "allowed")
        self.assertFalse(self.qwen.calls)

    def test_no_switch_for_still_live_task_workspace_or_derived_draft(self):
        old = self.follow()
        self.boot(self.qwen)
        self.fact()
        self.wait(old, "blocked")
        stale = self.plan()
        self.app.workspace_put("p0", "own", b"own work", 45, "keep", task=old)
        self.assertEqual(self.app.watch_switches("p0"), [])
        self.assertRaises(Rejected, self.switch, stale)
        self.assertEqual(self.app.report("p0", old)["state"], "blocked")
        self.now[0] += 46
        self.assertEqual(self.plan()["task"], old)

    def test_time_expiry_rollback_and_duplicate_after_lost_success(self):
        self.right("p:p1", "read", expires=1040)
        old = self.follow(owner="p1")
        self.boot(self.qwen)
        plan = self.plan("p1")
        before = self.app.checkpoint()

        def expire(point):
            if point == "before_commit":
                self.now[0] = 1040

        self.app.fault = expire
        self.assertRaises(Rejected, self.switch, plan, who="p1")
        self.app.fault = lambda _: None
        self.assertEqual(self.app.checkpoint(), before)
        self.assertEqual(self.app.watch_switches("p1"), [])
        self.right("p:p1", "read")
        plan = self.plan("p1")

        def lose_reply(point):
            if point == "after_commit":
                raise RuntimeError("connection lost")

        self.app.fault = lose_reply
        with self.assertRaisesRegex(RuntimeError, "connection lost"):
            self.switch(plan, who="p1", nonce="known")
        self.boot(self.qwen)
        result = self.switch(plan, who="p1", nonce="known")
        self.assertEqual(result["previous"], old)
        self.assertEqual(self.app.one("SELECT count(*) FROM work")[0], 2)
        self.assertEqual(
            self.app.one("SELECT count(*) FROM receipts WHERE op='watch.switch'")[0], 1
        )
        self.assertRaises(Rejected, self.switch, plan, who="p1", nonce="other")
        self.assertRaises(Rejected, self.app.switch_watch, "p1", old, "1" * 64, "known")
        self.assertFalse(self.qwen.calls)

    def test_concurrent_different_nonces_admit_only_one_successor_at_cap(self):
        tasks = [self.follow() for i in range(32)]
        self.boot(self.qwen)
        plans = self.app.watch_switches("p0")
        self.assertEqual([item["task"] for item in plans], tasks)
        start = Barrier(2, timeout=5)

        def approve(nonce):
            start.wait()
            try:
                return self.switch(plans[0], nonce=nonce)
            except Rejected:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(approve, ["left", "right"]))
        self.assertEqual(sum(r is not None for r in result), 1)
        self.assertEqual(len(self.app.watch_switches("p0")), 31)
        self.assertEqual(self.app.one("SELECT count(*) FROM work")[0], 33)
        self.assertRaises(Rejected, self.follow)

    def test_dependent_draft_survives_expiry_of_personal_copy(self):
        task = self.follow()
        self.boot(self.qwen)
        self.fact()
        self.wait(task, "blocked")
        before = self.plan()
        item = self.app.workspace_put(
            "p0", "own", b"work for review", 45, "keep", task=task
        )["item"]
        draft = self.app.workspace_draft("p0", item, self.d, self.v, "promote")["draft"]
        self.now[0] += 46
        self.assertEqual(self.app.read("p0", self.d, draft), b"work for review")
        self.assertEqual(self.app.watch_switches("p0"), [])
        self.assertRaises(Rejected, self.switch, before)
        self.assertEqual(self.app.read("p0", self.d, draft), b"work for review")
        self.assertFalse(self.qwen.calls)

    def test_no_replay_of_a_claim_found_running_after_restart(self):
        self.boot(self.glimmer, workers=0)
        old = self.follow(topic=())
        # Crash the real worker after a complete local SSE answer and before
        # the ledger can record it. The successor can see only the claim.
        import subprocess
        from test_prytaneia_profile import provider

        self.app.stop()
        self.app = None
        child = """
from pathlib import Path
import os, sys, time
from office_authority import Office
from office_models import ProfileChat

class LoseReply(ProfileChat):
    def generate(self, run, current):
        answer = super().generate(run, current)
        os._exit(73 if answer == "81452" else 74)

office = Office(Path(sys.argv[1]), LoseReply("http://127.0.0.1:" + sys.argv[2] + "/v1", "glimmer"),
                workers=1, clock=lambda: 1000.0)
time.sleep(5)
raise SystemExit(75)
"""
        with provider("normal") as (port, seen, _, _):
            process = subprocess.run(
                [sys.executable, "-SB", "-c", child, str(self.root), str(port)],
                cwd=Path(__file__).resolve().parent,
                timeout=10,
            )
            self.assertEqual(process.returncode, 73)
            self.assertEqual(
                [r[0] for r in seen], ["/v1/models", "/v1/chat/completions"]
            )
        self.app = Office(self.root, self.glimmer, workers=1, clock=lambda: self.now[0])
        self.wait(old, "review")
        self.assertEqual(self.glimmer.calls, [])
        self.assertEqual(
            [
                r[0]
                for r in self.app.db.execute(
                    "SELECT state FROM attempts WHERE task=?", (old,)
                )
            ],
            ["abandoned_restart"],
        )
        self.boot(self.qwen)
        self.assertEqual(self.app.watch_switches("p0"), [])
        self.assertEqual(self.app.messages("p0"), [])
        self.assertFalse(self.qwen.calls)
        # A genuinely changed formal input is a new revision.
        self.publish(b"revised", self.v)
        self.wait(old, "blocked")
        self.assertEqual(self.plan()["remaining"], 2)
        self.wait(self.switch(self.plan())["task"])
        self.assertEqual(len(self.qwen.calls), 1)

    def test_stop_in_flight_withholds_and_never_repeats_same_revision(self):
        started = Event()
        seen = []

        def pending(run, current):
            seen.append(run["id"])
            started.set()
            if not run["_revoked"].wait(5):
                raise AssertionError("stop signal missing")
            return "late response"

        self.glimmer.generate = pending
        task = self.follow(topic=())
        self.assertTrue(started.wait(3))
        self.assertEqual(self.app.watch_switches("p0"), [])
        self.assertRaises(
            Rejected, self.app.switch_watch, "p0", task, "0" * 64, "inflight"
        )
        self.boot(local("glimmer"))
        self.wait(task, "review")
        self.assertEqual(seen, [task])
        self.assertEqual(self.app.engine.calls, [])
        self.assertEqual(self.app.messages("p0"), [])
        self.boot(self.qwen)
        self.assertEqual(self.app.watch_switches("p0"), [])

    def test_disabled_then_restored_profile_needs_explicit_owner_confirmation(self):
        old = self.follow()
        self.boot(Offline())
        self.fact()
        self.wait(old, "blocked")
        self.boot(self.glimmer)
        self.assertEqual(self.glimmer.calls, [])
        plan = self.plan()
        self.assertEqual(plan["from_adapter"], plan["to_adapter"])
        self.assertTrue(plan["ready"])
        self.assertEqual(
            self.wait(self.switch(plan)["task"])["adapter"], self.glimmer.name
        )
        self.assertEqual(len(self.glimmer.calls), 1)

    def test_regrant_does_not_disguise_an_unknown_attempt_as_new_evidence(self):
        self.right("p:p1", "read")
        self.boot(self.glimmer, workers=0)
        task = self.follow(topic=(), owner="p1")
        with self.app.cv, self.app.db:
            self.app._claim_doc(self.app._next_office_task())
        self.boot(self.glimmer, workers=0)
        self.right("p:p1", "read", active=False)
        self.right("p:p1", "read")
        self.boot(self.glimmer)
        self.wait(task, "review", owner="p1")
        self.assertEqual(self.glimmer.calls, [])
        self.assertEqual(self.app.messages("p1"), [])

    def test_target_cannot_change_between_consent_and_registration(self):
        old = self.follow()
        self.boot(self.qwen)
        plan = self.plan()
        close = self.app._close_watch

        def replace_engine(*args):
            close(*args)
            self.app.engine = self.glimmer

        with patch.object(self.app, "_close_watch", side_effect=replace_engine):
            self.assertRaises(Rejected, self.switch, plan)
        self.assertEqual(self.app.report("p0", old)["state"], "waiting")
        self.assertEqual(self.app.one("SELECT count(*) FROM work")[0], 1)
        self.assertFalse(self.glimmer.calls)
        self.assertFalse(self.qwen.calls)

    def test_expiry_at_switch_commit_leaves_no_new_owner_or_receipt(self):
        old = self.follow()
        self.boot(self.qwen)
        plan = self.plan()

        def expire(label):
            if label == "before_commit":
                self.now[0] = plan["deadline"]

        self.app.fault = expire
        self.assertRaises(Rejected, self.switch, plan)
        self.app.fault = lambda _: None
        self.assertEqual(self.app.report("p0", old)["state"], "expired")
        self.assertEqual(self.app.watch_switches("p0"), [])
        self.assertEqual(self.app.one("SELECT count(*) FROM work")[0], 1)
        self.assertIsNone(
            self.app.one("SELECT 1 FROM receipts WHERE op='watch.switch'")
        )
        self.assertFalse(self.qwen.calls)

    def test_preview_never_reads_fact_text_even_when_source_is_ready(self):
        import sqlite3

        task = self.follow()
        self.boot(self.qwen)
        self.fact()
        self.wait(task, "blocked")
        seen = []

        def allow_metadata(action, table, column, db, source):
            if action == sqlite3.SQLITE_READ and table == "events":
                seen.append(column)
                if column == "text":
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        with self.app.cv:
            self.app.db.set_authorizer(allow_metadata)
            try:
                plan = self.plan()
                self.assertEqual(plan["missing_topics"], [])
                self.assertTrue(plan["ready"])
            finally:
                self.app.db.set_authorizer(None)
        self.assertIn("id", seen)
        self.assertNotIn("text", seen)
        self.assertFalse(self.qwen.calls)


class Service(unittest.TestCase):
    def test_ten_desks_across_cold_start_handover_off_wrong_identity_and_return(self):
        from qa_model_switch import exercise

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "office"
            result = exercise(root)
            self.assertEqual(result["api_process_exits"], [0] * 5)
            self.assertEqual(result["switches"], 8)
            self.assertEqual(
                result["published"],
                {
                    "glimmer-tp2:" + GLIMMER: 4,
                    "qwen38-tp2:" + QWEN: 6,
                    "confirmed-field.v1": 1,
                },
            )
            self.assertEqual(result["model_execution"], "NOT_RUN")
            self.assertRaisesRegex(RuntimeError, "fresh", exercise, root)

    def test_same_two_document_acceptance_with_another_registered_id(self):
        import qa_profile
        from test_prytaneia_profile import provider

        with (
            tempfile.TemporaryDirectory() as tmp,
            provider("overlap", served=QWEN) as (port, seen, _, _),
        ):
            out = Path(tmp) / "result"
            args = [
                "qa_profile.py",
                "--profile",
                "qwen38",
                "--port",
                str(port),
                "--out",
                str(out),
            ]
            with patch.object(sys, "argv", args):
                qa_profile.main()
                self.assertRaises(FileExistsError, qa_profile.main)
            self.assertEqual(
                json.loads((out / "intent.json").read_text())["model"], QWEN
            )
            result = json.loads((out / "result.json").read_text())
            self.assertEqual(result["backend"], "qwen38-tp2:" + QWEN)
            self.assertEqual(result["api_exit"], [0])
            self.assertTrue(
                result["withdrawn_hidden"] and result["unaffected_readable"]
            )
            self.assertEqual([r[2]["model"] for r in seen if len(r) == 3], [QWEN, QWEN])
