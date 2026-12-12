"""Persistent task owner and execution profile across cold local restarts."""

import threading
from unittest.mock import patch

from office_authority import Office, Offline
from office_fields import FIELD_ADAPTER
from test_alpha_files import Fixture


class LocalProfile:
    """Synthetic execution boundary. Does not use a model or remote endpoint."""

    def __init__(self, name):
        self.name = name
        self.calls = []

    def generate(self, run, current):
        self.calls.append(run["id"])
        return self.name + " result"


class ProfileTests(Fixture):
    def setUp(self):
        super().setUp()
        self.formal = self.publish()
        self.first = LocalProfile("synthetic.a")
        self.second = LocalProfile("synthetic.b")

    def boot(self, profile):
        self.app.stop()
        self.app = Office(
            self.root, engine=profile, workers=1, clock=lambda: self.now[0]
        )

    def register(self):
        return self.app.watch(
            "p0", self.d, "synthetic", "latest", None, ["eta"], 180, 3, self.nonce()
        )["task"]

    def ready(self, expected=0):
        return self.app.fact("p0", self.d, "eta", "new", expected, self.nonce())[
            "event"
        ]

    def settled(self, task):
        a = self.app
        with a.cv:
            self.assertTrue(
                a.cv.wait_for(
                    lambda: a.report("p0", task)["state"]
                    in ("closed", "answered", "blocked", "review"),
                    timeout=2,
                )
            )
            return a.report("p0", task)

    def test_offline_intent_cannot_start_on_a_replacement_worker(self):
        self.boot(Offline())
        task = self.register()
        self.boot(self.second)
        with patch.object(
            self.app, "_materialize", wraps=self.app._materialize
        ) as materialize:
            self.ready()
            state = self.settled(task)
            self.assertEqual(self.second.calls, [])
            materialize.assert_not_called()
        self.assertEqual(state["state"], "blocked")
        self.assertEqual(state["adapter"], "off")
        self.assertEqual(self.app.messages("p0"), [])
        self.assertFalse(self.app.one("SELECT 1 FROM attempts WHERE task=?", (task,)))
        # Manual document access and bounded tools are independent of model execution.
        result = self.app.tool_batch(
            "p0", task, "read", 1050, [dict(tool="read", args={"doc": self.d})]
        )
        self.assertEqual(result[0]["version"], self.formal)

    def test_two_profiles_are_not_interchangeable_but_new_work_is_allowed(self):
        self.boot(self.first)
        old = self.register()
        self.boot(self.second)
        self.ready()
        state = self.settled(old)
        self.assertEqual((self.first.calls, self.second.calls), ([], []))
        self.assertEqual(
            (state["state"], state["reason"]), ("blocked", "adapter changed")
        )
        self.app.cancel("p0", old, self.nonce())
        fresh = self.register()
        self.assertNotEqual(fresh, old)
        self.assertEqual(self.settled(fresh)["adapter"], self.second.name)
        self.assertEqual(self.second.calls, [fresh])
        self.assertEqual(self.app.messages("p0", task=old), [])

    def test_deterministic_follow_up_and_same_declared_profile_survive(self):
        self.boot(self.first)
        first = self.register()
        replacement = LocalProfile(self.first.name)
        self.boot(replacement)
        self.ready()
        self.assertEqual(self.settled(first)["state"], "answered")
        self.assertEqual(replacement.calls, [first])
        t = self.app.follow_field("p0", self.d, "delivery", None, 120, 3, self.nonce())[
            "task"
        ]
        self.boot(self.second)
        self.app.set_field(
            "p0", self.d, "delivery", self.formal, "exact", 0, self.nonce()
        )
        self.assertEqual(self.app.report("p0", t)["adapter"], FIELD_ADAPTER)
        self.assertEqual(self.app.messages("p0", task=t)[0]["text"], "exact")
        self.assertEqual(
            self.app.messages("p0", task=first)[0]["text"], "synthetic.a result"
        )
        self.assertFalse(self.second.calls)
        self.assertFalse(self.first.calls)

    def test_switch_after_materialization_never_hands_content_to_new_engine(self):
        self.boot(self.first)
        task = self.register()
        original = self.app._materialize

        def switch(run):
            original(run)
            self.app.engine = self.second

        with patch.object(self.app, "_materialize", switch):
            self.ready()
            state = self.settled(task)
        self.assertFalse(self.second.calls)
        self.assertFalse(self.first.calls)
        self.assertEqual(state["state"], "blocked")
        self.assertFalse(self.app.messages("p0", task=task))

    def test_late_completion_cannot_commit_under_another_profile(self):
        entered, finish = threading.Event(), threading.Event()
        original = self.first.generate

        def delay(run, current):
            entered.set()
            finish.wait(3)
            return original(run, current)

        self.boot(self.first)
        task = self.register()
        with patch.object(self.first, "generate", side_effect=delay):
            self.ready()
            try:
                self.assertTrue(entered.wait(2))
                with self.app.cv:
                    self.app.engine = self.second
            finally:
                finish.set()
            state = self.settled(task)
        self.assertEqual(self.first.calls, [task])
        self.assertEqual(self.second.calls, [])
        self.assertEqual(state["state"], "blocked")
        self.assertEqual(
            [
                r[0]
                for r in self.app.db.execute(
                    "SELECT state FROM attempts WHERE task=?", (task,)
                )
            ],
            ["obsolete"],
        )
        self.assertFalse(self.app.messages("p0", task=task))
