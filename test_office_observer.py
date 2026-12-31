"""Offline contract tests. No model, external source, planner or human needed."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase

from central import Rejected
from office_inquiry import TOOLS, investigate
from office_library import digest
from office_observer import DAILY, Observer
from office_quiet import Evidence
from office_resume import DAY
from qa_quiet import QA_PROJECT, Clock, lab


REF = digest("synthetic-source")


class Snapshot:
    """Mutable projection for testing host controls, independent of ERP arithmetic."""

    def __init__(self, clock):
        self.clock = clock
        self.edition = 0
        self.change("open")
        self.history = []
        self.event_due = None

    def change(self, state):
        self.state = state
        self.edition += 1
        self.rev = digest([state, self.edition])
        self.until = self.clock() + 7*DAY

    def inquiry(self, actor, project, ref):
        if self.state == "offline":
            raise OSError
        if ((actor, project, ref) != ("qa", QA_PROJECT, REF)
                or self.state == "revoked" or self.clock() >= self.until):
            return None
        return View(self, self.rev)

    def __call__(self, actor, project, ref):
        if self.inquiry(actor, project, ref):
            return Evidence(self.rev, self.until, self.state)


class View:
    def __init__(self, source, rev):
        self.source, self.rev = source, rev

    def valid(self):
        return self.source.rev == self.rev and self.source.clock() < self.source.until

    def scene(self):
        return dict(target="跟进本周备料", changed=["本周有两份修订"], revision=self.rev,
                    until=self.source.until)

    def read(self, tool):
        self.source.history.append(tool)
        return dict(revision=digest([tool, self.rev]), status="ok", changed=True)

    def verify(self, reads):
        self.source.history.append("verify")
        state = self.source.state if set(reads) == set(TOOLS) else "review"
        return dict(state=state, gap={"open": "40", "done": "0"}.get(state),
                    revision=self.rev, until=self.source.event_due or self.source.until)


def choice(action):
    return json.dumps(dict(action=action, question="修订后排程是否仍然可行？", test="查看当前证据"))


class Script:
    """Test only. Reverse the catalog and inspect every returned page."""

    def __init__(self, policy=None):
        self.calls = 0
        self.policy = policy
        self.prompts = []

    def __call__(self, messages, schema, current):
        self.prompts.append(messages)
        self.calls += 1
        if self.policy:
            return self.policy(messages, schema, current)
        data = json.loads(messages[1]["content"])
        tools = list(data["tools"])
        return choice(tools[-1] if tools else "verify")


class Autonomous(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.clock = Clock()
        self.source = Snapshot(self.clock)
        self.model = Script()

    def enter(self, f):
        f.host.connection("model", True)
        observer = Observer(f.host, self.model)
        observer.watch("qa", REF)
        return observer

    def test_reopen_same_private_case_after_restart_with_new_evidence(self):
        with lab(self.root, self.clock, self.source) as f:
            o = self.enter(f)
            self.assertFalse(f.spaces._live)
            self.assertEqual(o.wait_once(0), "open")
            self.assertEqual(self.source.history, [*reversed(TOOLS), "verify"])
            self.assertFalse(f.spaces._live)
            for index, messages in enumerate(self.model.prompts):
                self.assertEqual([m["role"] for m in messages], ["system", "user"])
                self.assertEqual(len(json.loads(messages[-1]["content"])["observations"]), index)
                self.assertNotIn(REF, str(messages))
                self.assertNotIn(self.source.rev, str(messages))
            self.assertEqual(o.private(f.employee("planner")), [])
            (first,) = o.private(f.employee())
            self.assertEqual((first["version"], first["gap"]), (1, "40"))
            f.shut_desks()
            o.published(REF, "repeat")
            self.assertIsNone(o.published(REF, "repeat"))
            self.assertEqual(self.model.calls, 5)
            self.source.change("done")
            self.assertEqual(o.private(f.employee()), [])
            f.shut_desks()
            with ThreadPoolExecutor(1) as port:
                pending = port.submit(o.wait_once, 2)
                f.host.changed(source="evidence", ref=REF, event="revised")
                self.assertEqual(pending.result(3), "resolved")
            self.assertEqual(self.model.calls, 10)
            self.assertEqual(o.private(f.employee())[0]["version"], 2)
            self.assertEqual(f.host.frames, [])
        self.clock.now += DAY
        with lab(self.root, self.clock, self.source, resume=True) as f:
            o = self.enter(f)
            self.assertEqual(o.wait_once(0), "resolved")
            self.assertEqual(self.model.calls, 10)
            self.source.change("open")
            self.assertEqual(o.published(REF, "later"), "reopened")
            (last,) = o.private(f.employee())
            self.assertEqual(first["case_id"], last["case_id"])
            self.assertEqual(last["version"], 3)
            self.assertEqual(f.host.frames, [])

    def test_no_spurious_business_claim_or_contact_on_missing_evidence(self):
        self.model.policy = lambda *args: choice("verify")
        with lab(self.root, self.clock, self.source) as f:
            o = self.enter(f)
            self.assertEqual(o.wake(), "invalid")
            self.assertFalse(self.source.history)
            self.assertFalse(o.private(f.employee()))
            self.assertFalse(f.host.frames)
            self.model.policy = lambda *args: choice("silent")
            self.source.change("done")
            self.assertEqual(o.published(REF, "quiet"), "silent")
            for _ in range(10):
                self.assertIsNone(o.wait_once(0))
            self.assertEqual(self.model.calls, 2)
            self.assertFalse(self.source.history)

    def test_expiry_before_delivery_drop_and_revoke(self):
        with lab(self.root, self.clock, self.source) as f:
            o = self.enter(f)
            self.assertEqual(o.wake(), "open")
            self.source.change("revoked")
            self.assertEqual(o.private(f.employee()), [])
            self.assertEqual(o.published(REF, "revoked"), "revoked")
            self.assertIsNone(o.next_at())
            self.source.change("open")
            self.assertIsNone(o.published(REF, "returned"))
            self.assertEqual(self.model.calls, 5)

    def test_current_is_checked_at_every_boundary_and_ignores_stale_result(self):
        for stale in range(5):
            with self.subTest(stale=stale):
                self.source.history.clear()
                inquiry = self.source.inquiry("qa", QA_PROJECT, REF)
                def change(messages, schema, current):
                    if len(self.source.history) == stale:
                        self.source.change("done")
                        self.assertFalse(current())
                    return Script()(messages, schema, current)
                result = investigate(inquiry, change)
                self.assertEqual(result.outcome, "stale")
                self.assertEqual(len(self.source.history), stale)
                self.assertFalse(result.question)

    def test_escape_malformed_and_disallowed_choices_never_reach_tools(self):
        for bad in (choice("notify"), choice("confirm"), choice("verify"),
                    choice("demand")[:-1]+',"actor":"qa"}',
                    choice("demand")[:-1]+',"action":"silent"}',
                    {}, [], 1, "☃", "a"*8192):
            view = self.source.inquiry("qa", QA_PROJECT, REF)
            self.assertEqual(investigate(view, lambda *args: bad).outcome, "invalid")
            self.assertFalse(self.source.history)
        calls = iter([choice("schedule"), choice("schedule")])
        result = investigate(view, lambda *args: next(calls))
        self.assertEqual(result.outcome, "invalid")
        self.assertEqual(self.source.history, ["schedule"])

    def test_interruptible_background_never_holds_writer_or_blocks_mandatory_check(self):
        with lab(self.root, self.clock, self.source) as f, ThreadPoolExecutor(1) as port:
            o = self.enter(f)
            _, at = f.schedule(ref=REF)
            entered, done = Event(), Event()
            def stalled(_, __, valid):
                entered.set()
                self.assertTrue(done.wait(2))
                self.assertFalse(valid())
                return choice("demand")
            self.model.policy = stalled
            pending = port.submit(o.wake)
            self.assertTrue(entered.wait(2))
            with f.host.foreground():
                self.assertEqual(len(f.host.view(f.employee())), 1)
                self.clock.now = at
                self.assertEqual(f.host.step()[0].result, "accepted")
                self.assertIsNone(o.step())
            done.set()
            self.assertEqual(pending.result(2), "stale")
            self.assertFalse(self.source.history)
            self.assertFalse(o.private(f.employee()))
            self.assertEqual(len(f.host.frames), 1)

    def test_missing_evidence_recheck_once_then_wait_and_budget_before_call(self):
        self.source.change("review")
        with lab(self.root, self.clock, self.source) as f:
            o = self.enter(f)
            self.assertEqual(o.wake(), "review")
            self.assertEqual(o.next_at(), self.clock.now+3600)
            for i in range(3):
                o.published(REF, "unchanged-"+str(i))
            self.assertEqual(self.model.calls, 5)
            self.clock.now += 3600
            self.assertEqual(o.wake(), "review")
            self.assertGreater(o.next_at(), self.clock.now + 3600)
            self.assertEqual(self.model.calls, 10)
            for i in range(6):
                self.source.change("review")
                o.published(REF, "fresh-"+str(i))
            self.assertEqual(self.model.calls, DAILY)
            self.assertFalse(o.private(f.employee()))
            self.assertFalse(f.host.frames)

    def test_first_expected_movement_is_not_a_posted_arrival(self):
        self.source.event_due = self.clock.now + 50
        with lab(self.root, self.clock, self.source) as f:
            o = self.enter(f)
            self.assertEqual(o.wake(), "open")
            self.assertEqual(o.next_at(), self.source.event_due)
            self.clock.now = self.source.event_due
            self.assertEqual(o.private(f.employee()), [])
            self.source.state = "review"
            self.source.event_due = None
            self.assertEqual(o.wake(), "review")
            self.assertIsNone(o.private(f.employee())[0]["gap"])

    def test_offline_disabled_and_withdrawn_scope(self):
        with lab(self.root, self.clock, self.source) as f:
            o = self.enter(f)
            f.host.connection("model", False)
            self.assertEqual(o.wake(), "offline")
            f.host.connection("model", True)
            f.host.connection("erp", False)
            self.assertEqual(o.wake(), "offline")
            self.assertEqual(self.model.calls, 0)
            f.host.connection("erp", True)
            self.clock.now += 7*DAY
            self.assertEqual(o.wake(), "expired")
            self.assertFalse(self.model.calls)
            o.disable()
            with self.assertRaises(Rejected):
                o.step()
