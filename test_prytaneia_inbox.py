"""Current mail on a long-running desk. All people, documents and changes are synthetic."""

from office_authority import Office, Offline
from test_prytaneia_sessions import HttpFixture


class PersonalInbox(HttpFixture):
    def make(self):
        return Office(self.root, engine=Offline(), workers=1, clock=lambda: self.now[0])

    def setUp(self):
        super().setUp()
        self.right("p:p1", "read")
        self.v = self.publish()
        self.event = 0

    def subscribe(self, topic="eta", user="p1", ttl=400):
        return self.app.follow_field(user, self.d, topic, "p0", ttl, 32, self.nonce())[
            "task"
        ]

    def confirm(self, value, topic="eta", expected=None):
        return self.app.set_field(
            "p0",
            self.d,
            topic,
            self.v,
            value,
            self.event if expected is None else expected,
            self.nonce(),
        )["event"]

    def page(self, before=None, who="p1"):
        status, data = self.call(
            "inbox.page", {} if before is None else {"before": before}, who
        )
        self.assertEqual(status, 200, data)
        return data

    def test_visible_corrections_after_first_hundred_and_no_paging_gap(self):
        for _ in range(6):
            self.subscribe()
        self.subscribe(user="p0")
        for i in range(19):
            self.event = self.confirm(f"delivery-{i}")
        older = self.app.messages("p1")
        self.assertEqual(len(older), 100)
        self.assertTrue(all(m["text"] is None for m in older))
        original = older + self.app.messages("p1", after=older[-1]["id"])
        head = self.page()
        self.assertEqual(len(head["entries"]), 20)
        self.assertEqual(head["entries"], original[::-1][:20])
        self.assertEqual([m["text"] for m in head["entries"][:6]], ["delivery-18"] * 6)
        ids = [m["id"] for m in head["entries"]]
        # New arrivals cannot push a duplicate onto an older page.
        self.event = self.confirm("delivery-19")
        while head["before"] is not None:
            self.assertEqual(head["before"], ids[-1])
            head = self.page(head["before"])
            ids += [m["id"] for m in head["entries"]]
            self.assertLessEqual(len(ids), 114)
        self.assertEqual(ids, [m["id"] for m in reversed(original)])
        self.assertEqual(self.page()["entries"][0]["text"], "delivery-19")
        self.assertEqual(len(self.page(who="p0")["entries"]), 20)
        self.assertEqual(self.page(who="p0")["before"], None)
        self.assertEqual(self.page(who="p9"), {"entries": [], "before": None})

    def test_later_pages_recheck_grants_even_when_cursor_was_issued_earlier(self):
        self.subscribe("location")
        self.confirm("warehouse", "location", 0)
        self.subscribe()
        for i in range(20):
            self.event = self.confirm(f"value-{i}")
        cursor = self.page()["before"]
        self.assertEqual(self.page(cursor)["entries"][0]["text"], "warehouse")
        self.right("p:p1", "read", active=False)
        withdrawn = self.page(cursor)["entries"]
        self.assertEqual(len(withdrawn), 1)
        self.assertEqual(withdrawn[0]["kind"], "withdrawn")
        self.assertIsNone(withdrawn[0]["text"])
        self.assertNotIn("field", withdrawn[0])
        self.assertEqual(withdrawn[0]["evidence"], [])
        self.assertEqual(self.page(cursor, "p2"), {"entries": [], "before": None})

    def test_withdrawal_after_first_page_omits_inactive_receipts(self):
        self.subscribe()
        self.event = self.confirm("day-1")
        self.event = self.confirm("day-2")
        self.confirm(None)
        rows = self.page()["entries"]
        self.assertEqual(len(rows), 3)
        self.assertTrue(
            all(m["text"] is None and m["kind"] == "withdrawn" for m in rows)
        )
        self.assertEqual(rows[0]["replaces"], rows[1]["id"])
        self.assertEqual(self.page(before=1), {"entries": [], "before": None})

    def test_empty_and_invalid_cursors_cannot_widen_the_read(self):
        self.assertEqual(self.page(), {"entries": [], "before": None})
        for key, val in [("before", i) for i in (True, 1.5, "3", -1, 0, 2**63, [])] + [
            ("after", 0),
            ("owner", "p0"),
            ("task", 1),
        ]:
            with self.subTest(key=key, value=val):
                self.assertEqual(self.call("inbox.page", {key: val}, "p1")[0], 400)
