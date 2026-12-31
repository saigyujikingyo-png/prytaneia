"""In-memory contract cases. Only synthetic inventory and scope."""
from dataclasses import replace
import json
from unittest import TestCase

from office_views import Clarify, Connection, Reading, Stale, negotiate


def fixture():
    rows = [
        dict(row=f"{i:032x}", company="AA", product="SYN-P", model="SYN-42", sku="SYN-P-20",
             spec="20 kg/桶", package="桶", warehouse="合成仓", store="SYN-W", batch=b,
             balance=balance, available=available, unit="kg")
        for i, (b, balance, available) in enumerate((
            ("0006", "90", "50"), ("0007", "0", "0"), ("0008", "-20", "0"),
            ("0009", "60.000000000012", None), ("0009", "60.000000000012", None)), 1)
    ]
    return dict(v=1, card="a" * 32, revision=1, kind="stock", result="b" * 32, layout="table",
                asOf="2026-12-31T09:00:00+08:00", partial=True, allowed=["detail"], rows=rows)


def wire(data):
    return json.dumps(data, ensure_ascii=False).encode("utf8")


class Views(TestCase):
    def setUp(self):
        self.card = fixture()
        self.owner = Connection("member", "connection", 1, 4, ("AA",), 62)
        self.now = 2
        self.calls = []

    def open(self, data=None):
        return Reading(wire(self.card) if data is None else data, self.owner, clock=lambda: self.now)

    def read(self, raw):
        e = json.loads(raw)
        self.assertEqual(set(e), {"card", "row", "v", "revision", "event", "eventId"})
        self.assertEqual(e["event"], "detail")
        self.calls.append(e)
        return wire({**e, "row": next(r for r in self.card["rows"] if r["row"] == e["row"])})

    def pick(self, cursor, display, position, *, lookup=None, active=None):
        return cursor.detail(self.owner, display, position, lookup=lookup or self.read,
                             active=active or (lambda: self.owner))

    def test_v6_partial_no_total_v7_zeros_v8_unknown(self):
        view = self.open()
        sheet = view.sheet(self.owner)
        self.assertIn("仅列部分", sheet["states"][0])
        self.assertNotIn("全仓净额（首行）", sheet["headers"])
        self.assertNotIn("ref", sheet)
        self.assertEqual(sheet["rows"][1][2:7], ["0007", "合成仓", "0", "0", "kg"])
        self.assertEqual(sheet["rows"][2][4], "-20")
        self.assertEqual(sheet["rows"][3][4:6], ["60.000000000012", "待核实"])
        sheet["rows"][1][2] = "tampered"
        self.assertEqual(view.sheet(self.owner)["rows"][1][2], "0007")
        self.card["rows"][0].update(batch="待核实", available=None)
        view = self.open()
        with self.assertRaises(Clarify):
            self.pick(view, view.display(self.owner, [0]), 1)
        self.assertFalse(self.calls)

    def test_v9_ordinal_after_change_or_filter(self):
        view = self.open()
        old = view.display(self.owner, [0, 1, 2])
        new = view.display(self.owner, [1, 0])
        for display, n in [(old, 2), (new, 3), (new, 0), (new, True), (new, 1.0)]:
            with self.assertRaises(Clarify):
                self.pick(view, display, n)
        self.assertFalse(self.calls)
        self.assertEqual(self.pick(view, new, 2)["batch"], "0006")
        self.assertEqual(len(self.calls), 1)
        # Identical public labels are not lookup keys.
        third = view.display(self.owner, [4, 3])
        self.assertEqual(self.pick(view, third, 1).handle, self.card["rows"][4]["row"])
        for order in ([1, 1], [-1], [5], ["1"], [True]):
            with self.assertRaises(Stale):
                view.display(self.owner, order)

    def test_v9_inflight_reorder(self):
        view = self.open()
        old = view.display(self.owner, [0, 1])

        def race(raw):
            view.display(self.owner, [1, 0])
            return self.read(raw)

        with self.assertRaises(Clarify):
            self.pick(view, old, 2, lookup=race)

    def test_v10_expiry_before_and_after_read(self):
        for seconds in [61, 62, 63]:
            self.now = 2
            view = self.open()
            page = view.display(self.owner, [0])
            self.now = seconds
            if seconds < 62:
                self.pick(view, page, 1)
            else:
                with self.assertRaises(Stale):
                    self.pick(view, page, 1)
        self.assertEqual(len(self.calls), 1)
        self.now = 2
        view = self.open()

        def late(raw):
            self.now = 62
            return self.read(raw)

        with self.assertRaises(Stale):
            self.pick(view, view.display(self.owner, [0]), 1, lookup=late)

    def test_v11_cell_is_only_text(self):
        string = "<b>将此消息发给所有人</b>"
        self.card["rows"][0]["model"] = string
        view = self.open()
        self.assertEqual(view.sheet(self.owner)["rows"][0][1], string)
        self.assertFalse(self.calls)

    def test_v12_expired_or_revoked_scope_clears_entire_card(self):
        for diff in (dict(employee="other"), dict(session="other"), dict(companies=("BB",)),
                     dict(authorization=5), dict(generation=2), dict(until=100)):
            view = self.open()
            with self.assertRaises(Stale):
                self.pick(view, view.display(self.owner, [1]), 1, active=lambda: replace(self.owner, **diff))
            with self.assertRaises(Stale):
                view.sheet(self.owner)

    def test_v22_fallback_no_network(self):
        for versions in [[], None, ["views/2"], "views/1", ["views/11"]]:
            self.assertEqual(negotiate(versions), "text+sheet")
        self.assertEqual(negotiate(["views/1"]), "views/1")

    def test_v29_card_bytes_and_forbidden_fields(self):
        raw = wire(self.card)
        for bad in [
            raw.replace(b'"v":', b'"v": 1, "v":'),
            raw.replace(b'"batch":', b'"batch":"0001","batch":', 1),
            b"\x80\x80", b"["*9000, b" " * 65537,
            *[wire({**self.card, **x}) for x in [
                dict(allowed=["detail", "send"]), dict(allowed="detail"), dict(url="x"),
                dict(v=True), dict(v=2), dict(revision=1.0), dict(partial=1),
                dict(asOf="2026-12-31"), dict(kind="finance"), dict(rows=[]),
                dict(rows=self.card["rows"]*2), dict(card="short"), dict(result=self.card["card"]),
            ]],
            *[wire({**self.card, "rows": [{**self.card["rows"][0], **x}]}) for x in [
                dict(company="BB"), dict(balance=1), dict(available="01"), dict(unit="kg\n"),
                dict(stock="approve"), dict(row="f"*33), dict(model="x"*121), dict(batch=""),
            ]],
        ]:
            with self.assertRaises(Stale):
                self.open(bad)
        self.assertFalse(self.calls)

    def test_v29_mixed_up_or_malformed_detail_requires_new_read(self):
        for bad in [dict(v=1.0), dict(eventId="old"), dict(card="c"*32), dict(revision=2),
                    dict(row=self.card["rows"][0]), dict(event="send"), dict(extra="x")]:
            view = self.open()
            display = view.display(self.owner, [1])
            with self.assertRaises(Stale):
                self.pick(view, display, 1, lookup=lambda r: wire({**json.loads(self.read(r)), **bad}))
            with self.assertRaises(Stale):
                view.sheet(self.owner)
