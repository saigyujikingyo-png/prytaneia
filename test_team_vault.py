"""Persistent synthetic team service and stale authority tests."""

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from central import encode
from office_links import Links, Member, Employee
from office_library import inbox
from qa_team_vault import vault
from test_team_office import Client, collect


def connected(f):
    client = Client(f.profiles)
    for actor in client.profiles:
        client.request(actor, {}, endpoint="session")
    return client


class Example:
    directory = "synthetic"
    erp = "test-erp"
    tenant = "example"
    plugin = "test"
    wecom = "test"

    def __init__(self, a):
        self.online = True
        self.now = a.now
        end = int(a.now()) + 100
        self.member = Member(
            self.directory, self.tenant, "u", "qa", "lib-jb", 1, end, True
        )
        self.employee = Employee(
            self.erp, self.tenant, "u", "qa", "syn", "JB", 2, 1, end, True
        )

    def inspect(self, session):
        if not self.online:
            raise OSError("disconnected")
        return self.member, self.employee

    def read(self, session, employee):
        return dict(company=employee.company), lambda: None


def offline(f):
    b = f.lab.team
    owner = Example(f.a)
    b.links = Links(b.spaces, owner)
    return owner


class VaultTest(unittest.TestCase):
    def test_fenced_rehearsal_works_even_when_optional_export_fails(self):
        from qa_team_check import rehearse
        from office_storage import filehash

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "backup"
            with (
                self.assertRaisesRegex(ValueError, "separate directory"),
                vault(root / "vault", export=root / "vault", backup_to=dest) as f,
            ):
                connected(f).publish("仅限备份演练")
            pin = filehash(dest / "manifest.json")
            with self.assertRaises(ValueError):
                rehearse(dest, "0" * 64)
            result = rehearse(dest, pin)
            self.assertTrue(result["fenced"])
            self.assertEqual(result["objects"], 1)
            next((dest / "objects").iterdir()).write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                rehearse(dest, pin)
            with vault(root / "vault", resume=True):
                pass

    def test_operator_audit_and_offline_publication(self):
        from qa_team_check import audit
        from office_storage import filehash
        from office_public import sample
        from test_team_office import action

        with TemporaryDirectory() as root:
            folder = Path(root)
            output = folder / "snapshot"
            store = folder / "vault"
            with vault(store, export=output, backup_to=folder / "backup") as f:
                c = connected(f)
                row = c.publish(
                    encode(sample()), title="待公开的合成资料", category="public"
                )
                c.apply("planner", action("release", row))
            self.assertEqual(
                len(json.loads((output / "catalogue.json").read_text())["rows"]), 1
            )
            self.assertTrue((folder / "backup/manifest.json").exists())
            before = filehash(store / "office/ledger.sqlite")
            report = audit(store)
            self.assertEqual(report["formal"], 1)
            self.assertEqual(report["objects"], 1)
            self.assertEqual(before, filehash(store / "office/ledger.sqlite"))
            with vault(store, resume=True, export=folder / "removed") as f:
                c = connected(f)
                c.apply("planner", action("withdraw", row, "合成撤回"))
            self.assertEqual(
                json.loads((folder / "removed/catalogue.json").read_text())["rows"], []
            )
            self.assertEqual(audit(store)["formal"], 1)
            first = next((store / "office/objects").iterdir())
            first.write_bytes(b"damaged")
            with self.assertRaises(ValueError):
                audit(store)

    def test_resume(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "vault"
            with vault(root, samples=True) as f:
                source = f.profiles
                offline(f)
                c = connected(f)
                selected = next(
                    i for i in inbox(f.a, "qa") if i["source"] == "transfer"
                )
                p = c.prepare("qa", dict(kind="link"))
                ack = c.request("qa", p)
                doc = c.publish(dict(item=selected["item"]), "受控版本")
                self.assertFalse(
                    any(
                        r["action"] == "check_intake"
                        for r in c.home("qa")["day"]["queue"]
                    )
                )
            self.assertFalse(source.exists())
            with vault(root, resume=True) as f:
                offline(f)
                old = c.profiles["qa"]
                old["port"] = f.lab.server_port
                c.request("qa", {}, 401, "session")
                c = connected(f)
                self.assertEqual(c.home("qa")["connection"]["state"], "linked")
                self.assertEqual(
                    c.request("qa", dict(op="connection"))["company"], "JB"
                )
                self.assertEqual(
                    c.request("qa", dict(op="receipt", id=p["id"], pin=p["pin"])), ack
                )
                self.assertEqual(c.home("planner")["connection"]["state"], "unassigned")
                self.assertTrue(
                    c.request("viewer", dict(op="view", **doc))["text"].startswith(
                        "本次"
                    )
                )
                self.assertTrue(
                    all(i["item"] != selected["item"] for i in inbox(f.a, "qa"))
                )
                self.assertEqual(len(inbox(f.a, "qa")), 2)
                self.assertEqual(len(c.home("viewer")["library"]["entries"]), 1)
                c.request("qa", c.prepare("qa", dict(kind="unlink")))
            with vault(root, resume=True) as f:
                offline(f)
                c = connected(f)
                self.assertEqual(c.home("qa")["connection"]["state"], "ready")
                c.request("qa", dict(op="connection"), 403)
                c.request("qa", p)
                self.assertFalse(c.home("qa")["connection"]["linked"])

    def test_exact_duplicates_and_changed_draft(self):
        from test_team_office import action

        with TemporaryDirectory() as tmp, vault(Path(tmp) / "fresh") as f:
            c = connected(f)
            first = c.apply("qa", collect("资料", "版本 1"))
            renamed = collect("资料 - 复制", "版本 1")
            self.assertEqual(c.plan("clerk", renamed)["entries"][0]["action"], "new")
            plan = c.plan("qa", renamed)["entries"][0]
            self.assertEqual(
                (plan["title"], plan["submitted"], plan["matched"]),
                ("资料", "资料 - 复制", first["version"]),
            )
            self.assertEqual(c.apply("qa", renamed)["action"], "identical")
            self.assertEqual(len(c.home("planner")["library"]["entries"]), 1)
            stale = c.prepare("planner", action("review", first))
            second = c.apply("qa", collect("资料", "版本 2", doc=first["doc"]))
            c.request("planner", stale, 409)
            c.plan("planner", action("review", first), 409)
            c.apply("planner", action("review", second))
            c.plan("qa", collect("资料", "版本 3", doc=first["doc"]), 409)
            doc = c.apply("planner", action("publish", second))
            c.plan("qa", collect("资料", "版本 4"), 409)
            same = c.apply("clerk", collect("其他文件名", "版本 2"))
            self.assertEqual(
                (same["action"], same["version"]), ("identical", doc["version"])
            )
            for actor, project, category in (
                ("qa", "lib-jb", "quality"),
                ("editor", "lib-prk", "spec"),
            ):
                other = c.plan(
                    actor,
                    collect("不同范围", "版本 2", project=project, category=category),
                )
                self.assertEqual(other["entries"][0]["action"], "new")

    def test_conflicts(self):
        with TemporaryDirectory() as tmp, vault(Path(tmp) / "fresh") as f:
            owner = offline(f)
            c = connected(f)
            c.request("qa", dict(op="connection"), 403)
            c.plan("qa", dict(kind="link", employee="qa"), 400)
            c.plan("viewer", dict(kind="link"), 409)
            plan = c.prepare("qa", dict(kind="link"))
            owner.employee = replace(owner.employee, revision=3)
            c.request("qa", plan, 409)
            c.request("qa", c.prepare("qa", dict(kind="link")))
            member = owner.member
            for change in (
                dict(tenant="other"),
                dict(person="viewer"),
                dict(user="b"),
                dict(verified=False),
                dict(expires=1),
                dict(issuer="other"),
                dict(generation=2),
            ):
                owner.member = replace(member, **change)
                self.assertNotEqual(c.home("qa")["connection"]["state"], "linked")
                c.request(
                    "qa", dict(op="connection"), 409 if "generation" in change else 403
                )
            owner.member = member
            employee = owner.employee
            for change in (
                dict(tenant="other"),
                dict(person="clerk"),
                dict(company="PRK"),
                dict(issuer="other"),
                dict(verified=False),
                dict(expires=1),
            ):
                owner.employee = replace(employee, **change)
                c.request("qa", dict(op="connection"), 403)
            owner.employee = replace(employee, account="different")
            c.request("qa", dict(op="connection"), 409)
            self.assertEqual(c.home("qa")["connection"]["state"], "changed")
            owner.online = False
            self.assertEqual(c.home("qa")["connection"]["state"], "offline")
            c.request("qa", c.prepare("qa", dict(kind="unlink")))
            owner.online = True
            owner.employee = employee
            c.request("qa", dict(op="connection"), 403)
            c.request("qa", dict(op="connection", company="PRK"), 400)
            self.assertFalse(c.home("qa")["connection"]["linked"])

    def test_rehearsal_identity_and_visibility(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "private"
            with self.assertRaises(ValueError), vault(root, resume=True):
                pass
            with vault(root) as f:
                c = Client(f.profiles)
                c.request("qa", dict(op="home"), 401)
                c = connected(f)
                self.assertIsNone(c.home("qa")["connection"])
                c.plan("qa", dict(kind="link"), 400)
                c.request("qa", dict(op="connection"), 404)
            with self.assertRaises(FileExistsError), vault(root):
                pass
            with self.assertRaises(ValueError), vault(root, resume=True, samples=True):
                pass
            marker = root / "vault.json"
            marker.write_text(encode({"kind": "other"}))
            with self.assertRaises(ValueError), vault(root, resume=True):
                pass
