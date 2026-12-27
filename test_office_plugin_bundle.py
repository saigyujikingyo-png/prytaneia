"""Disposable manifests and synthetic plugin data only."""

from pathlib import Path
import json
from unittest.mock import patch
import office_plugin_bundle as catalog
import office_browser as browser
from office_plugin_web import WebPlugin
import unittest
from tempfile import TemporaryDirectory

from office_files import sha
from office_plugin_bundle import failures, unavailable, PACKAGES
from qa_team_vault import vault
from test_team_vault import connected
from test_office_form_desk import register, item
from qa_form_examples import book, ONE


class Components(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.base / "plugins"
        self.manifest = self.base / "PLUGINS.sha256"
        for name in PACKAGES:
            path = self.root / name / "fixture"
            path.parent.mkdir(parents=True)
            path.write_text(name)
        self.entries = "".join(
            f"{sha(g.encode())}  plugins/{g}/fixture\n" for g in sorted(PACKAGES)
        )
        self.manifest.write_text(self.entries)

    def test_no_operator_policy_disables_site_and_connectors(self):
        with (
            patch.object(catalog, "TRUST", None),
            patch("office_plugin_web.BLOCKED_SITES", ()),
        ):
            self.assertEqual(unavailable(self.root, self.manifest, ()), {"connections"})
            tool = WebPlugin(self.root / "browser", public=True)
            self.assertFalse(tool.specification()["public"])
            with self.assertRaises(browser.WebIssue) as raised:
                tool.approved(
                    dict(
                        op="form.tool.web",
                        url="https://example.org/",
                        find="",
                        mode="public",
                        follow=None,
                    )
                )
            self.assertEqual(raised.exception.code, "disabled")

    def test_installation_descriptor_is_independent_from_the_guest(self):
        descriptor = self.base / "site.json"
        self.assertIsNone(catalog._policy(descriptor))
        source = dict(
            blocked_sites=["tenant.example.org"],
            connector_release="1.2.3",
            connector_pins={
                name + ".py": "a" * 64
                for name in [
                    "catalog",
                    "server",
                    "client",
                    "cli",
                    "discovery",
                    "http_server",
                ]
            },
        )
        descriptor.write_text(json.dumps(source))
        names, release, pins = catalog._policy(descriptor)
        self.assertEqual(release, "1.2.3")
        self.assertEqual(len(pins), 6)
        with patch.object(browser, "TENANTS", names):
            with self.assertRaises(browser.WebIssue):
                browser.address("https://sales.tenant.example.org/")
            self.assertEqual(
                browser.address("https://other.example.org/"),
                "https://other.example.org/",
            )
        link = self.base / "link"
        link.symlink_to(descriptor)
        self.assertIsNone(catalog._policy(link))
        for change in [
            {"blocked_sites": []},
            {"blocked_sites": ["*.secret"]},
            {"connector_release": 5},
            {"connector_pins": {}},
            {"connector_pins": dict(pins, extra="b" * 64)},
            {"path": "custom"},
        ]:
            descriptor.write_text(json.dumps(source | change))
            self.assertIsNone(catalog._policy(descriptor))
        descriptor.write_text('{"a":1,"a":2}')
        self.assertIsNone(catalog._policy(descriptor))

    def test_isolates_missing_and_unpinned_files_and_links(self):
        self.assertEqual(failures(self.root, self.entries), [])
        path = self.root / "browser" / "fixture"
        target = self.base / "extra"
        path.rename(target)
        self.assertEqual(failures(self.root, self.entries), ["browser"])
        path.symlink_to(target)
        self.assertEqual(failures(self.root, self.entries), ["browser"])
        path.unlink()
        target.rename(path)
        (self.root / "erp" / "new").write_text("changed")
        (self.root / "ocr" / "fixture").write_text("changed")
        self.assertEqual(
            unavailable(self.root, self.manifest, ["mail"]),
            {"mail", "ocr", "connections"},
        )

    def test_untrusted_catalogue_rejected(self):
        for bad in [
            self.entries + self.entries,
            self.entries.replace("browser/", "browser/../"),
            self.entries.replace("plugins/erp", "plugins/unknown"),
        ]:
            with self.assertRaises(ValueError):
                failures(self.root, bad)

    def test_isolated_personal_forms_if_both_connectors_fail(self):
        for group in PACKAGES:
            (self.root / group / "fixture").unlink()
        with vault(
            self.base / "lab", plugins=self.root, plugin_manifest=self.manifest
        ) as f:
            c = connected(f)

            def do(cmd):
                return c.request("clerk", cmd)

            state = do(dict(op="form.tool.status"))
            self.assertEqual(state["capabilities"]["browser"], "disabled")
            self.assertEqual(state["capabilities"]["tables"], "ready")
            self.assertIn("connections", state["unavailable"])
            self.assertFalse(state["link"])
            self.assertEqual(do(dict(op="form.source"))["status"], "unknown_not_clear")
            ref = do(register(book(), ONE))["id"]
            draft = do(
                dict(op="form.fill", nonce="without-dependencies", item=item(ref))
            )
            self.assertEqual(draft["status"], "verified_private_draft")
