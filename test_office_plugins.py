"""Offline personal adapters. Only loopback TLS. No real employee files."""

from pathlib import Path
from tempfile import TemporaryDirectory
from email.message import EmailMessage
import base64
import unittest
from unittest.mock import patch

from office_files import sha
from office_form_parts import Review
from office_selected import combine, mail, attachment, local_draft
from office_plugin_documents import preflight, namespace
from qa_form_examples import book, letter, slides, package, ONE
from qa_team_vault import vault
from test_team_vault import connected
from test_team_office import source
from test_office_form_desk import register, item
from office_browser import LAB


def feed():
    return [
        source("物料,数量,单位\n蓝,20,kg\n蓝,18.5,kg\n", "一.csv"),
        source("物料,数量,单位\n蓝,20,kg\n紫,30,箱\n", "二.csv"),
    ]


class Toolkit(unittest.TestCase):
    def test_truncated_png_is_rejected_cleanly(self):
        with self.assertRaises(Review):
            preflight(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR", "png")

    def test_provenance_dedup_and_tallies(self):
        value = combine(feed(), "数量", "单位", False)
        self.assertEqual(value["duplicates"], 1)
        self.assertEqual(value["rows"][0]["locations"], [[1, 2], [2, 2]])
        self.assertEqual(
            value["totals"],
            [dict(unit="kg", value="58.5"), dict(unit="箱", value="30")],
        )
        self.assertFalse(value["authoritative"])
        unique = combine(feed(), "数量", "单位", True)
        self.assertEqual(unique["totals"][0]["value"], "38.5")

    def test_partial_or_non_numeric_not_guessed(self):
        for data in (
            "a,b\n1,2\n",
            "物料,数量,单位\n名称,,kg\n",
            "物料,数量,单位\n蓝,20,\n",
            "物料,数量,单位\n蓝,=9*4,kg\n",
        ):
            with self.assertRaises(Review):
                combine([feed()[0], source(data, "三.csv")], "数量", "单位", True)
        with self.assertRaises(Review):
            combine([source(book(), "隐藏表.xlsx")], "", "", True)
        self.assertEqual(
            combine([source("a,b\n=2+2,t", "a.csv")], "", "", False)["rows"][0][
                "values"
            ][0],
            "=2+2",
        )

    def test_mail_limited_to_explicit_selection(self):
        msg = EmailMessage()
        msg["Subject"] = "合成资料"
        msg.set_content("这一段仅供演练")
        msg.add_alternative(
            '<a href="https://elsewhere.invalid/">not included</a>', subtype="html"
        )
        msg.add_attachment(
            book(), maintype="application", subtype="octet-stream", filename="来表.xlsx"
        )
        raw = msg.as_bytes()
        data = mail(raw)
        self.assertEqual(data["subject"], "合成资料")
        self.assertFalse(data["sent"] or data["remoteDraft"])
        self.assertNotIn("elsewhere", str(data))
        self.assertEqual(
            attachment(raw, 1, data["attachments"][0]["digest"]),
            ("来表.xlsx", book(), "xlsx"),
        )
        with self.assertRaises(Review):
            attachment(raw, 1, "changed")

    def test_no_send_or_invites(self):
        file = local_draft("回复草稿", "人工确认", None, 1893456000)
        payload = base64.b64decode(file["body"])
        self.assertEqual(file["digest"], sha(payload))
        self.assertIn(b"X-Unsent: 1", payload)
        self.assertNotIn(b"To:", payload)
        with self.assertRaises(Review):
            local_draft("标题\r\nCc: example", "内容", None, 1893456000)
        date = local_draft(
            "核对", "内部\nATTENDEE:do-nothing", "2030-01-06T17:00", 1893456000
        )
        payload = base64.b64decode(date["body"])
        self.assertIn(b"DTSTART:20300106T090000Z", payload)
        self.assertNotIn(b"\r\nATTENDEE:", payload)

    def test_formats_and_guest_bounds(self):
        for ext, fn in (("xlsx", book), ("docx", letter), ("pptx", slides)):
            preflight(fn(), ext)
        for ext, data in (
            ("pptx", package({"sample.txt": "text"})),
            ("docx", book()),
            ("png", b"broken"),
            ("jpg", b"0" * 1048577),
            ("docm", letter()),
            ("xls", b"abcdef"),
        ):
            with self.assertRaises(Review):
                preflight(data, ext)
        args = namespace(None, "docx")
        self.assertIn("--disable-userns", args)
        self.assertIn("--unshare-all", args)
        self.assertNotIn("/home", args)


class TeamPlugin(unittest.TestCase):
    def setUp(self):
        self.host = self.enterContext(
            vault(Path(self.enterContext(TemporaryDirectory())) / "lab")
        )
        self.client = connected(self.host)
        self.plugins = self.host.lab.team.forms.plugins

    def call(self, op, **kwargs):
        return self.client.request("clerk", dict(op="form.tool." + op, **kwargs))

    def test_installed_disabled_and_reenabled_without_grant(self):
        status = self.call("status")
        self.assertTrue(status["simulation"])
        self.assertEqual(status["capabilities"]["mail"], "limited")
        self.assertIsNone(status["link"])
        self.assertFalse(status["web"]["public"])
        self.assertEqual(status["capabilities"]["browser"], "not_installed")
        self.plugins.configure(["tables"])
        lookup = dict(files=feed(), measure="数量", unit="单位", unique=False)
        self.assertEqual(self.call("combine", **lookup)["status"], "disabled")
        self.assertEqual(
            self.call("mail", subject="说明", content="选定", when=None)["status"],
            "private_artifact",
        )
        self.plugins.configure([])
        self.assertEqual(self.call("combine", **lookup)["duplicates"], 1)

    def test_unavailable_or_unknown_tool_keeps_local_forms(self):
        self.assertEqual(
            self.call("web", mode="exercise", url=LAB, follow=None, find="")["status"],
            "not_installed",
        )
        self.client.request("clerk", dict(op="form.tool.send", recipient="nobody"), 404)
        self.plugins.configure(["documents", "ocr"])
        self.assertEqual(
            self.call("scan", file=source(book(), "演练.xlsx"), attachment=None)[
                "status"
            ],
            "disabled",
        )
        self.assertIn("id", self.client.request("clerk", register(book(), ONE)))

    def test_draft_preview_cannot_cross_scope_or_replace_body(self):
        client = self.client
        ref = client.request("clerk", register(book(), ONE))["id"]
        built = client.request(
            "clerk", dict(op="form.fill", item=item(ref), nonce="build")
        )
        result = client.request("clerk", dict(op="form.inspect", item=built["id"]))
        query = dict(op="form.tool.preview", item=built["id"], digest=result["digest"])
        client.request("editor", query, 404)
        client.request("clerk", dict(query, digest="a" * 64), 409)
        with patch.object(
            self.plugins, "convert", return_value={"status": "private_preview"}
        ):
            self.assertEqual(
                client.request("clerk", query)["status"], "private_preview"
            )

        def revoked(*args):
            self.plugins.configure(["documents"])
            return {"status": "private_preview"}

        with patch.object(self.plugins, "convert", revoked):
            client.request("clerk", query, 409)
