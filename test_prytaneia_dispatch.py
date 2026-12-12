"""Exact topic fan-out must retain cross-cutting version and policy invalidations."""

from unittest.mock import patch

from office_authority import Office, Offline
from test_alpha_files import Fixture


class DispatchTests(Fixture):
    def make(self):
        return Office(self.root, engine=Offline(), workers=1, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.version = self.publish()
        self.right("g:team", "read")

    def follow(self, doc, topic, person="p1"):
        return self.app.follow_field(person, doc, topic, None, 600, 12, self.nonce())[
            "task"
        ]

    def touched(self, command, expected):
        app = self.app
        # Exclude the expiry sweep and the generation queue from our accounting.
        with app.cv, patch.object(app, "_refresh", wraps=app._refresh) as refresh:
            result = command()
            self.assertEqual(
                {call.args[0] for call in refresh.call_args_list}, expected
            )
            return result

    def write(self, topic, text, expected=0):
        return self.app.set_field(
            "p0", self.d, topic, self.version, text, expected, self.nonce()
        )["event"]

    def test_dispatch_intersection_and_unwatched_writes(self):
        app = self.app
        other = app.create("p0", "one", "Another document", self.nonce())["doc"]
        self.follow(other, "delivery", "p0")
        self.follow(self.d, "payment")
        reader = self.follow(self.d, "delivery")
        colleague = self.follow(self.d, "delivery", "p2")
        waiting = app.watch(
            "p1",
            self.d,
            "Unconfirmed facts",
            "latest",
            None,
            ["delivery", "supplier"],
            600,
            12,
            self.nonce(),
        )["task"]
        pair = {reader, colleague}
        first = self.touched(lambda: self.write("delivery", "June"), pair)
        self.touched(lambda: self.write("location", "Here"), set())
        self.touched(
            lambda: app.fact("p0", self.d, "delivery", "planning", 0, self.nonce()),
            {waiting},
        )
        self.touched(lambda: self.write("delivery", None, first), pair)
        self.assertEqual(app.report("p1", waiting)["state"], "waiting")
        for person in ("p1", "p2"):
            self.assertEqual(
                [(m["kind"], m["text"]) for m in app.messages(person)],
                [("withdrawn", None), ("withdrawn", None)],
            )

    def test_replacement_and_membership_are_not_pruned(self):
        app = self.app
        tasks = {
            (actor, topic): self.follow(self.d, topic, actor)
            for actor in ("p1", "p2")
            for topic in ("location", "delivery")
        }
        self.write("location", "Here")
        self.write("delivery", "June")
        self.touched(
            lambda: app.membership("local-operator", "p1", "team", False),
            {task for (actor, _), task in tasks.items() if actor == "p1"},
        )
        self.assertTrue(all(m["text"] is None for m in app.messages("p1")))
        self.assertCountEqual([m["text"] for m in app.messages("p2")], ["Here", "June"])
        self.touched(lambda: self.publish(b"next", self.version), set(tasks.values()))
        self.assertTrue(all(m["text"] is None for m in app.messages("p2")))
