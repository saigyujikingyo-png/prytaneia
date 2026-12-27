"""Executable examples bound to the private host and the shared synthetic specification."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
import json
import unittest
import xml.etree.ElementTree as ET

from office_files import sha
import office_forms as f
from office_form_parts import Review, inspect, node
from qa_form_examples import EXAMPLE, ONE, TWO, book, letter, package

SPEC = json.loads(
    (Path(__file__).parent / "docs/prytaneia/forms-cases.synthetic.json").read_text()
)
FIX = SPEC["setup"]
NOW = datetime.fromisoformat("2030-01-05T16:00:01+00:00").timestamp()
ENV = dict(actor=FIX["actor"], company=FIX["company"], audience="private-test", now=NOW)
SOURCE = f.Basis(
    FIX["actor"],
    FIX["company"],
    "private-test",
    f.PURPOSE,
    "party-demo",
    "示例甲",
    "kg",
    "38.50",
    "r1",
    "p1",
    NOW + 120,
    source="erp_fixture",
)
ORDER = json.dumps(FIX["intent"])
PATH = "xl/worksheets/sheet1.xml"


def change(raw, what, other, path=PATH):
    src = inspect(raw)
    part = src.parts[path].decode()
    assert what in part
    return src.rebuild({path: part.replace(what, other, 1).encode()})


class FormCase(unittest.TestCase):
    def setUp(self):
        self.raw = book()
        self.profile = f.mapping(self.raw, ONE, sha(self.raw))

    def blocked(self, code, fn, *args, **kwargs):
        with self.assertRaises(Review) as err:
            fn(*args, **kwargs)
        self.assertEqual(err.exception.code, code)

    def draft(self, basis=SOURCE, order=ORDER):
        return f.prepare(self.raw, self.profile, order, basis, **ENV)

    def test_F01_verified_private_draft(self):
        data, rec = self.draft()
        expect = FIX["expected_draft"]
        self.assertEqual(
            {i["location"]: i["value"] for i in rec["inputs"] if not i["derived"]},
            expect["cells"],
        )
        self.assertEqual(
            [i["location"] for i in rec["inputs"] if i["changed"] and not i["derived"]],
            expect["changed_inputs"],
        )
        self.assertEqual(rec["status"], "verified_private_draft")
        self.assertEqual(rec["checked"]["digest"], sha(data))
        self.assertEqual(rec["inputs"][-1]["value"], expect["formula_result_cny"])
        self.assertEqual(self.raw, book())
        src = inspect(data)
        original = inspect(self.raw)
        self.assertEqual(src.xml[PATH].find(".//" + node("f")).text, "ROUND(D8*E8,2)")
        self.assertEqual(
            [p for p in src.parts if src.parts[p] != original.parts[p]], [PATH]
        )
        self.assertIn("固定说明", src.parts[PATH].decode())
        self.assertIn(b"B12:F12", src.parts[PATH])
        self.assertEqual(f.describe(self.raw)["sheets"][0]["suggested"], ONE["cells"])

    def test_F02_replay_offline_and_business_day(self):
        self.assertEqual(self.draft(), self.draft(order=f.intent("800", "38.50")))
        self.assertEqual(f.at_day(NOW - 2), "2030-01-05")
        self.assertEqual(f.at_day(NOW), "2030-01-06")
        self.assertFalse(f.schema()["additionalProperties"])
        self.assertFalse(f.schema()["properties"]["fields"]["additionalProperties"])

    def test_F03_ask_price(self):
        for value in ("", None, " ", "-1", "-0", "1e3", 38.5, False, "39.50"):
            self.blocked("ask_price", self.draft, replace(SOURCE, price=value))
        self.blocked("ask_customer", self.draft, replace(SOURCE, customer=""))

    def test_F04_zero_price_draft(self):
        data, rec = self.draft(replace(SOURCE, price="0.00"), f.intent("800", "0.00"))
        self.assertIn(b"<v>0.00</v>", inspect(data).parts[PATH])
        self.assertEqual(rec["inputs"][-1]["value"], "0.00")
        _, rec = self.draft(replace(SOURCE, price="0.01"), f.intent("0.5", "0.01"))
        self.assertEqual(rec["inputs"][-1]["value"], "0.01")

    def test_F05_reject_intent(self):
        for key in [
            "cell",
            "file",
            "run",
            "actor",
            "auth",
            "revision",
            "sender",
            "recipient",
            "path",
            "approved",
        ]:
            self.blocked(
                "reject_intent",
                f.decode,
                json.dumps(dict(FIX["intent"], **{key: "A1"})),
            )
        for input_text in [
            ORDER.replace('"800"', '"900","quantity_kg":"800"'),
            ORDER.replace('"800"', "true"),
            ORDER.replace('"t1"', '"t2"'),
            ORDER.replace('"s1"', '"s2"'),
            ORDER.replace("private_draft", "send"),
            ORDER.replace('"800"', "800"),
            "null",
            "[]",
            "{" * 1200,
            f.intent("1 KG", "2"),
            f.intent("-2", "2"),
            f.intent("0", "20"),
            f.intent("1", ""),
            f.intent("1", "=1+1"),
            f.intent("1", "1.236"),
        ]:
            self.blocked("reject_intent", f.decode, input_text)

    def test_F06_ask_unit(self):
        self.blocked("ask_unit", self.draft, replace(SOURCE, unit="箱"))
        self.blocked("ask_unit", self.draft, replace(SOURCE, currency="USD"))
        raw = change(self.raw, ">kg<", ">箱<")
        self.blocked("ask_unit", f.mapping, raw, ONE, sha(raw))

    def test_F07_remap_required(self):
        raw = book(v2=True)
        self.blocked(
            "remap_required", f.prepare, raw, self.profile, ORDER, SOURCE, **ENV
        )
        self.blocked("remap_required", f.mapping, raw, ONE, sha(raw))
        result = f.migration(self.profile, raw)
        self.assertEqual(len(result["locationChanges"]), 3)
        self.assertEqual(
            result["locationChanges"][-1],
            {"field": "amount", "previous": "F8", "current": "G8"},
        )

    def test_F08_block_output(self):
        raw, _ = self.draft()
        for a, b in [
            ("<f>ROUND(D8*E8,2)</f>", ""),
            ("800</v>", "801</v>"),
            ("固定说明", "变更说明"),
            ("B12:F12", "B12:E12"),
            ("30800.00", "30800.01"),
            ("D8*E8", "D8*E9"),
        ]:
            self.blocked(
                "block_output",
                f.verify,
                self.raw,
                change(raw, a, b),
                self.profile,
                EXAMPLE,
            )
        for path, old, new in [
            ("xl/styles.xml", 'numFmtId="4"', 'numFmtId="0"'),
            ("xl/workbook.xml", 'state="hidden"', 'state="visible"'),
            ("xl/worksheets/sheet2.xml", "合成内部核对", "替换后的明细"),
        ]:
            self.blocked(
                "block_output",
                f.verify,
                self.raw,
                change(raw, old, new, path),
                self.profile,
                EXAMPLE,
            )

    def test_F09_literal_or_block(self):
        for title in ["=1+1", "+批准", "-例子", "@测试", "甲<&>乙"]:
            result, _ = self.draft(replace(SOURCE, customer=title))
            tree = ET.fromstring(inspect(result).parts[PATH])
            self.assertEqual(len(list(tree.iter(node("f")))), 1)
            self.assertEqual(
                tree.find(f'.//{node("c")}[@r="B4"]/{node("is")}/{node("t")}').text,
                title,
            )
        for text in ["_x000D_", " 1", "\x00测试", "a\u202ez"]:
            self.blocked("ask_customer", self.draft, replace(SOURCE, customer=text))

    def test_F10_manual_review(self):
        parts = inspect(self.raw).parts
        for part in (
            "xl/vbaProject.bin",
            "xl/embeddings/blob.bin",
            "xl/externalLinks/link1.xml",
            "_xmlsignatures/sig1.xml",
            "../report.xml",
            "xl/activeX/active1.xml",
        ):
            self.blocked(
                "manual_review", f.describe, package({**parts, part: b"ignored"})
            )
        for data in [
            b"",
            b"PK",
            self.raw + b"data",
            self.raw[:-100],
            b"a" * 1048577,
            change(
                self.raw,
                'Target="xl/',
                'TargetMode="External" Target="https://test.invalid/',
                "_rels/.rels",
            ),
            change(self.raw, "<sheetData>", "<sheetData/><sheetData>"),
            change(self.raw, "<sheetData>", "<!DOCTYPE ignored><sheetData>"),
            change(self.raw, '<row r="8">', '<row r="8"><c r="D8"/>'),
            change(self.raw, "<sheetData>", "<sheetData><object/>"),
            change(self.raw, "<f>ROUND", "<f>ROUND(D8*E8,2)</f><f>ROUND"),
            change(self.raw, "ROUND(D8*E8,2)", "RAND()"),
        ]:
            self.blocked("manual_review", f.describe, data)

    def test_F18_personal_v2(self):
        nxt = book(v2=True)
        new = f.mapping(nxt, TWO, sha(nxt))
        self.assertNotEqual(new["version"], self.profile["version"])
        out, report = f.prepare(nxt, new, ORDER, SOURCE, **ENV)
        self.assertIn(b"ROUND(E8*F8,2)", inspect(out).parts[PATH])
        self.assertEqual(report["inputs"][-1]["location"], "G8")
        self.assertEqual(self.draft()[1]["inputs"][-1]["location"], "F8")
        neutral = json.dumps(f.neutral(new), ensure_ascii=False)
        for private in (
            "示例乙",
            sha(nxt),
            "38.50",
            "r1",
            "采购意向",
            "party-demo",
            "SYN-",
        ):
            self.assertNotIn(private, neutral)

    def test_F19_block_share(self):
        raw = book(hidden="非本客户的合成记录")
        profile = f.mapping(raw, ONE, sha(raw))
        out, report = f.prepare(raw, profile, ORDER, SOURCE, **ENV)
        self.assertIn("hidden_sheet", report["flags"])
        self.assertEqual(report["share"], "block_share")
        self.assertEqual(report["hidden"], 1)
        self.assertIn(
            "非本客户的合成记录",
            inspect(out).parts["xl/worksheets/sheet2.xml"].decode(),
        )
        self.assertNotIn(
            "非本客户",
            json.dumps(
                [report, f.describe(raw), f.neutral(profile)], ensure_ascii=False
            ),
        )

    def test_numeric_date_and_negative_permissions(self):
        for key in ("company", "purpose", "audience", "actor", "through"):
            self.blocked(
                "deny_and_hide",
                self.draft,
                replace(SOURCE, **{key: NOW if key == "through" else "other"}),
            )
        self.blocked("unknown_not_clear", self.draft, replace(SOURCE, checked=False))
        data = change(
            self.raw,
            's="0" t="inlineStr"><is><t>2029-12-01</t></is>',
            's="3"><v>47453</v>',
        )
        data = change(
            data,
            "</cellXfs>",
            '<xf numFmtId="14" xfId="0"/></cellXfs>',
            "xl/styles.xml",
        )
        profile = f.mapping(data, ONE, sha(data))
        out, _ = f.prepare(data, profile, ORDER, SOURCE, **ENV)
        self.assertIn(b'<c r="F4" s="3"><v>47489</v>', inspect(out).parts[PATH])

    def test_word_header_table_split_fragments(self):
        raw = letter()
        info = f.describe(raw)
        page = info["sheets"][0]
        choice = dict(sheet=page["sheet"], cells=page["suggested"])
        profile = f.mapping(raw, choice, sha(raw))
        self.assertEqual(info["kind"], "docx")
        for value in ("示例甲", "A & B", "新公司", "=1+1"):
            out, report = f.prepare(
                raw, profile, ORDER, replace(SOURCE, customer=value), **ENV
            )
            self.assertIn("header_footer", report["flags"])
            data = f.describe(out)["sheets"][0]
            self.assertEqual(
                {p["at"][7:]: p["value"] for p in data["locations"]},
                dict(EXAMPLE, customer=value),
            )
            self.blocked(
                "block_output",
                f.verify,
                raw,
                change(out, "固定说明", "x", "word/document.xml"),
                profile,
                dict(EXAMPLE, customer=value),
            )
        for old, new in [
            ("hestia.customer", "hestia.amount"),
            ("w:sdtPr", "w:bad"),
            ("<w:b/>", "<w:vanish/>"),
        ]:
            self.blocked(
                "manual_review", f.describe, change(raw, old, new, "word/document.xml")
            )
