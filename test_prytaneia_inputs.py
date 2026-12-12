"""The authority must not infer new formal actions from ambiguous values."""

from central import Rejected
from test_prytaneia_sessions import HttpFixture


class ExplicitVersions(HttpFixture):
    def setUp(self):
        super().setUp()
        self.head = self.publish()
        self.where = dict(doc=self.d)

    def test_bad_selection_never_appends_a_restore_version(self):
        for supplied in ("", False, 0, None, [], {}):
            with self.subTest(supplied=supplied):
                start = self.app.checkpoint()
                nonce = self.nonce()
                response = self.call(
                    "restore",
                    dict(**self.where, v=supplied, expected=self.head, nonce=nonce),
                )
                self.assertEqual((response[0], self.app.checkpoint()), (400, start))
                self.assertFalse(
                    self.app.one("SELECT 1 FROM receipts WHERE nonce=?", (nonce,))
                )
                self.assertEqual(self.app.listing("p0", "one")[0]["head"], self.head)

    def test_optional_current_read_and_required_comparison_have_distinct_types(self):
        self.assertEqual(self.call("read", self.where), (200, {"text": "12"}))
        self.assertEqual(
            self.call("read", dict(**self.where, v=None)), (200, {"text": "12"})
        )
        for choice in ("", False, 0, [], {}):
            with self.subTest(choice=choice):
                self.assertEqual(
                    self.call("read", dict(**self.where, v=choice))[0], 400
                )
        for side in ("left", "right"):
            args = dict(**self.where, left=self.head, right=self.head)
            args[side] = None
            self.assertEqual(self.call("diff", args)[0], 400)

    def test_no_ambiguous_pins_or_malformed_topic_acceptance(self):
        for pinned in ("", 0, False, [], {}):
            with self.subTest(pinned=pinned):
                args = dict(
                    **self.where,
                    question="review",
                    selector="latest",
                    pinned=pinned,
                    topics=[],
                    ttl=10,
                    budget=1,
                    nonce=self.nonce(),
                )
                self.assertEqual(self.call("watch", args)[0], 400)
        self.assertRaises(
            Rejected,
            self.app.watch,
            "p0",
            self.d,
            "review",
            "latest",
            None,
            [["not an ID"]],
            10,
            1,
            "nested-topic",
        )
        self.assertEqual(self.app.one("SELECT count(*) FROM work")[0], 0)

    def test_authority_bounds_the_text_it_really_stores(self):
        for command, params in [
            ("create", dict(project="one", title="a" + " " * 160, nonce=self.nonce())),
            (
                "fact",
                dict(
                    **self.where,
                    topic="eta",
                    text=" " * 2000 + "a",
                    expected=0,
                    nonce=self.nonce(),
                ),
            ),
            (
                "field.set",
                dict(
                    **self.where,
                    topic="eta",
                    value=" " * 2000 + "a",
                    version=self.head,
                    expected=0,
                    nonce=self.nonce(),
                ),
            ),
            (
                "propose",
                dict(
                    **self.where,
                    v=self.head,
                    dest="fixture:inbox",
                    purpose="a",
                    body="a" + " " * 8192,
                    expiry=1005,
                    nonce=self.nonce(),
                ),
            ),
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.call(command, params)[0], 400)
        exact = " " * 1999 + "A"
        self.assertEqual(
            self.call(
                "field.set",
                dict(
                    **self.where,
                    topic="eta",
                    version=self.head,
                    value=exact,
                    expected=0,
                    nonce=self.nonce(),
                ),
            )[0],
            200,
        )
        self.assertEqual(self.app.get_field("p0", self.d, "eta")["value"], exact)

    def test_out_of_range_policy_expiry_fails_as_a_validation_error(self):
        for expires in (2**64, 10**401):
            with self.subTest(bits=expires.bit_length()):
                self.assertRaises(Rejected, self.right, "p:p1", "read", expires=expires)
        self.assertFalse(self.app.allowed("p1", self.d, "read"))

    def test_explicit_restore_preserves_its_original_parent_and_source(self):
        newer = self.publish(b"next", self.head)
        command = dict(**self.where, v=self.head, expected=newer, nonce=self.nonce())
        status, result = self.call("restore", command)
        self.assertEqual(status, 200)
        row = self.app.history("p0", self.d)[0]
        self.assertEqual(
            (row["id"], row["parent"], row["source"]),
            (result["version"], newer, self.head),
        )
        self.assertEqual(self.app.read("p0", self.d), b"12")
