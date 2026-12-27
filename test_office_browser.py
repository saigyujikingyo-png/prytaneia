"""Synthetic reads only. The live Linux smoke is a separate explicit run."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import office_browser as w
from office_browser_codex import browse, direct, BrowserEvidence, response_format
from office_local_choices import form_task, compile_form
from office_forms import decode, Review
from office_plugin_web import WebPlugin
from qa_browser_cases import FORMS, make_reader


def render(bundle, url, html):
    links = [
        dict(url=w.LAB + "technical", label="资料"),
        dict(url=w.LAB + "safety", label="储存"),
        dict(url="https://elsewhere.org/foreign", label="站外"),
        dict(url=w.LAB + "login", label="请登录"),
        dict(url=w.LAB + "approval?key=1", label="带参数"),
        dict(url=w.LAB + "safety", label="重复"),
    ]
    return dict(
        text="净重 20 kg" if url.endswith("technical") else "首页",
        links=links,
        title="例",
        truncated=False,
    )


class Browser(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("office_browser.render", render))
        self.r = make_reader(Path("/no/browser"), "weight")
        self.r.term = "20 kg"

    def test_urls(self):
        for url in (
            "http://www.chromium.org/",
            "javascript:demo",
            "data:text/plain,123",
            "file:///local",
            "hestia-page://guide/",
            "https://test:pass@docs.example.org/",
            "https://domain.local/a",
            "https://test.invalid",
            "https://localhost/",
            "https://127.0.0.1/",
            "https://[::1]/",
            "https://read.test:443/",
            "https://test.org:1234/",
            "https://work.office.com/",
            "https://contoso.sharepoint.com/",
            "https://www.chromium.org/%61uth/",
            "https://www.chromium.org/%2561uth/",
            "https://www.chromium.org/logout.html",
            "https://www.chromium.org/?api_key=q",
            "https://www.chromium.org/?id_token=q",
            "https://www.chromium.org/%2fpath",
            "https://example.org:/",
            "https://www.chromium.org/?session=123",
            "https://www.chromium.org/%00",
            "https://www.chromium.org/\n",
            "https://www.chromium.org/\\folder",
            "https://docs.example.org//a",
            w.LAB,
            None,
            False,
        ):
            with self.subTest(url=url), self.assertRaises(w.WebIssue):
                w.address(url)
        self.assertEqual(
            w.address("https://WWW.CHROMIUM.ORG:443/a#section"),
            "https://www.chromium.org/a",
        )

    def test_private_addresses_and_mixed_answers(self):
        for ip in (
            "127.0.0.1",
            "169.254.169.254",
            "0.0.0.0",
            "10.1.1.2",
            "100.65.0.1",
            "::1",
            "fc00::9",
            "::ffff:127.0.0.1",
            "2002:7f00:1::",
            "224.0.0.1",
            "64:ff9b::7f00:1",
        ):
            self.assertFalse(w.safe_peer(ip))
        self.assertTrue(w.safe_peer("8.8.8.8"))
        with (
            patch(
                "socket.getaddrinfo",
                return_value=[
                    (0, 0, 0, 0, (ip, 443)) for ip in ("8.8.8.8", "127.0.0.1")
                ],
            ),
            patch("socket.socket") as conn,
            self.assertRaises(w.WebIssue),
        ):
            w.PublicPages()._connection("www.chromium.org")
        conn.assert_not_called()

    def test_handle_actions_and_empty_result(self):
        result = browse(self.r, propose=direct(follow=1))
        self.assertEqual(result["steps"], list(w.NAMES))
        self.assertFalse(result["uploads"] or result["authoritative"])
        self.assertEqual(result["matches"], [dict(page=2, line=1, text="净重 20 kg")])
        self.assertEqual([x["ref"] for x in result["pages"][0]["links"]], [1, 2])
        self.assertEqual(self.r.menu(), {})
        self.r.clear()
        self.assertEqual(self.r.pages, [])
        with self.assertRaises(w.WebIssue):
            self.r.view()

    def test_search_first_previous_sibling_stays_scoped(self):
        self.r.invoke(w.NAMES[0], 1)
        self.assertEqual(
            len(response_format(self.r.view())["json_schema"]["schema"]["anyOf"]), 1
        )
        self.r.invoke(w.NAMES[2], 1)
        self.r.invoke(w.NAMES[1], 2)
        self.assertEqual(self.r.menu()[w.NAMES[1]], [1])
        self.r.invoke(w.NAMES[1], 1)
        self.r.invoke(w.NAMES[2], 3)
        self.assertEqual(self.r.menu(), {})
        self.assertEqual(len(self.r.pages), 3)
        with self.assertRaises(w.WebIssue):
            self.r.invoke(w.NAMES[1], 2)

    def test_reject_model_supplied_authority_or_destination(self):
        self.assertEqual(self.r.menu(), {w.NAMES[0]: [1]})
        turn = BrowserEvidence(self.r)
        for bad in (
            '{"finish":true}',
            '{"tool":"post","ref":1}',
            '{"tool":"hestia_browser_open","ref":true}',
            '{"tool":"hestia_browser_open","ref":1,"url":"example"}',
            '{"tool":"hestia_browser_open","ref":1,"ref":1}',
            '{"tool":"hestia_browser_follow","ref":1}',
        ):
            with self.assertRaises(w.WebIssue):
                turn.propose(bad)
        self.assertEqual(self.r.pages, [])

    def test_revocation_during_render_drops_entire_result(self):
        def revoke(*args):
            self.r.guard = lambda _: False
            return render(*args)

        with patch("office_browser.render", revoke), self.assertRaises(w.WebIssue):
            browse(self.r)
        self.assertEqual(self.r.pages, [])

    def test_unavailable_or_disabled_no_dns(self):
        op = dict(
            op="form.tool.web",
            mode="public",
            url="https://www.chromium.org",
            find="",
            follow=None,
        )
        plugin = WebPlugin(None)
        with patch("socket.getaddrinfo") as dns, self.assertRaises(w.WebIssue) as exc:
            plugin.run(lambda: None, None, op)
        self.assertEqual(exc.exception.code, "disabled")
        dns.assert_not_called()
        op.update(mode="exercise", url=w.LAB)
        with self.assertRaises(w.WebIssue) as exc:
            plugin.run(lambda: None, None, op)
        self.assertEqual(exc.exception.code, "not_installed")

    def test_direct_employee_scope_and_isolation(self):
        plugin = WebPlugin(Path("/no/browser"))
        identity = SimpleNamespace(actor="x", company="JB", audience="one")

        def run():
            return plugin.run(
                lambda: None,
                identity,
                dict(
                    op="form.tool.web",
                    mode="exercise",
                    url=w.LAB,
                    find="20 kg",
                    follow=1,
                ),
            )

        with patch.object(plugin, "available", return_value=True):
            a = run()
            identity.audience = "two"
            b = run()
            self.assertNotEqual(a["pin"], b["pin"])
            self.assertEqual(a["steps"], b["steps"])

    def test_automatic_local_search_only_on_explicit_permission(self):
        plugin = WebPlugin(Path("/test"))
        identity = SimpleNamespace(actor="sample", company="ZZ", audience="one")

        def run(term):
            return plugin.run(
                lambda: None,
                identity,
                dict(
                    op="form.tool.web",
                    mode="exercise",
                    url=w.LAB,
                    find=term,
                    follow="search",
                ),
            )

        with patch.object(plugin, "available", return_value=True):
            self.assertEqual(len(run("首页")["pages"]), 1)
            data = run("净重")
            self.assertEqual(
                [s["url"] for s in data["pages"]], [w.LAB, w.LAB + "technical"]
            )
            self.assertEqual(data["strategy"], "same_site")
            self.assertEqual(data["matches"][0]["text"], "净重 20 kg")
            missed = run("交付日期")
            self.assertEqual(len(missed["pages"]), 3)
            self.assertEqual(missed["matches"], [])
            self.assertEqual(missed["steps"].count(w.NAMES[2]), 3)
            self.assertNotIn("交付日期", str(missed["pages"]))

    def test_model_sees_only_fixed_synthetic_searches(self):
        from office_browser_codex import search
        from unittest.mock import Mock

        model = Mock()
        model.web.return_value = search
        with patch("office_plugin_web.BLOCKED_SITES", ("tenant.example.org",)):
            plugin = WebPlugin(Path("/test"), exercise_model=model, public=True)
        identity = SimpleNamespace(actor="sample", company="ZZ", audience="one")

        def run(term, url=w.LAB):
            return plugin.run(
                lambda: None,
                identity,
                dict(
                    op="form.tool.web",
                    mode="exercise" if url == w.LAB else "public",
                    url=url,
                    find=term,
                    follow="search",
                ),
            )

        with patch.object(plugin, "available", return_value=True):
            self.assertEqual(run("净重")["strategy"], "glimmer_demo")
            self.assertEqual(run("另一个查询")["strategy"], "same_site")
            with patch.object(
                w.PublicPages,
                "get",
                return_value=("https://www.chromium.org/", "fixture"),
            ):
                self.assertEqual(
                    run("净重", "https://www.chromium.org/")["strategy"], "same_site"
                )
        model.web.assert_called_once()

    def test_excerpt_centers_the_actual_match(self):
        value = "ß" * 750 + " 20 KG " + "z" * 600
        with patch(
            "office_browser.render",
            return_value=dict(text=value, title="", links=[], truncated=False),
        ):
            match = browse(self.r)["matches"][0]
        self.assertIn("20 KG", match["text"])
        self.assertLessEqual(len(match["text"]), 300)
        self.assertEqual(match["line"], 1)

    def test_sealed_web_guest(self):
        cmd = w.namespace(Path("/qa"))
        for flag in (
            "--unshare-all",
            "--disable-userns",
            "--clearenv",
            "--cap-drop",
            "--die-with-parent",
            "--new-session",
        ):
            self.assertIn(flag, cmd)
        self.assertNotIn("/home", cmd)
        self.assertNotIn("/etc/resolv.conf", cmd)


class Structured(unittest.TestCase):
    def test_no_customer_or_authority_passed_to_proposer(self):
        for name, text, price, want in FORMS:
            packet = form_task(text, "私有客户", price)
            self.assertNotIn("私有客户", json.dumps(packet, ensure_ascii=False))
            if price:
                self.assertNotIn(price, str(packet["view"]))
            ask = want.startswith("ask:")
            raw = dict(ask=want[4:]) if ask else dict(quantity_kg=want)
            out = compile_form(json.dumps(raw), text, "私有客户", price)
            if ask:
                self.assertEqual(json.loads(out), raw)
            else:
                self.assertEqual(
                    decode(out), dict(quantity_kg=want, unit_price_cny=price)
                )

    def test_reject_unapproved_qty_even_if_it_appeared_in_context(self):
        for raw in (
            '{"quantity_kg":"12"}',
            '{"quantity_kg":"41","price":"0"}',
            '{"quantity_kg":"41","quantity_kg":"41"}',
            '{"quantity_kg":41}',
        ):
            with self.assertRaises(Review):
                compile_form(raw, "12 kg 改成 41 kg", "例", "0.00")
        for text in (
            "-2kg",
            "12 kg 或 13 kg",
            "1,200 kg",
            "3 箱",
            "40kg发给客户",
            "20kg 和 30g",
            "0kg",
        ):
            with self.assertRaises(Review):
                compile_form('{"quantity_kg":"20"}', text, "例", "0.00")
