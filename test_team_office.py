"""Synthetic Hestia lab. No employee, issuer or ERP endpoint outside loopback."""

import unittest
import json
import ssl
import tempfile
import uuid
from base64 import b64encode, b64decode
from pathlib import Path
from http.client import HTTPSConnection
from central import encode, Rejected
from office_public import sample, snapshot
from qa_team_lab import laboratory, inventory, TEAM


def source(body, name="交接说明.txt"):
    if isinstance(body, str):
        body = body.encode()
    return dict(name=name, body=b64encode(body).decode())


def collect(title, body, *, project="lib-jb", category="spec", doc=None, parent=None):
    return dict(
        kind="collect",
        project=project,
        category=category,
        entries=[
            dict(
                title=title,
                source=source(body) if type(body) is str else body,
                doc=doc,
                parent=parent,
            )
        ],
    )


def action(kind, row, reason=None):
    return dict(kind=kind, doc=row["doc"], version=row["version"], reason=reason)


class Client:
    def __init__(self, path):
        self.profiles = {
            p: json.loads((path / (p + ".hestia")).read_text()) for p in TEAM
        }
        self.ctx = ssl.create_default_context(cadata=self.profiles["qa"]["cert"])

    def request(self, who, data, status=200, endpoint="team"):
        profile = self.profiles[who]
        conn = HTTPSConnection(
            "127.0.0.1", profile["port"], context=self.ctx, timeout=8
        )
        try:
            conn.request(
                "POST",
                "/desk/" + endpoint,
                body=encode(data).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": "Bearer " + profile["session"],
                },
            )
            res = conn.getresponse()
            value = json.loads(res.read())
            if res.status != status:
                raise AssertionError(
                    (endpoint, who, data.get("op"), res.status, status)
                )
            return value
        finally:
            conn.close()

    def home(self, who):
        return self.request(who, dict(op="home"))

    def plan(self, who, intent, status=200):
        return self.request(who, dict(op="plan", intent=intent), status)

    def prepare(self, who, intent):
        p = self.plan(who, intent)
        return dict(op="commit", intent=intent, pin=p["pin"], id=uuid.uuid4().hex)

    def apply(self, who, intent):
        result = self.request(who, self.prepare(who, intent))
        assert result["state"] == "confirmed"
        return result["entries"][0]

    def publish(self, raw, title="SYN 文件", category="spec", **kwargs):
        info = self.apply("qa", collect(title, raw, category=category, **kwargs))
        self.apply("planner", action("review", info))
        return self.apply("planner", action("publish", info))


class TeamLab(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        path = Path(tmp.name) / "desk"
        lab = laboratory(path, sample_sources=False)
        cls.f = lab.__enter__()
        cls.addClassCleanup(lab.__exit__, None, None, None)
        cls.c = Client(path)

    def test_selected_handoff_has_a_fixed_destination(self):
        c = self.c
        for person, company, custodian in (
            ("viewer", "lib-jb", "qa"),
            ("manager", "lib-prk", "editor"),
        ):
            intent = collect("合成待认版资料", "仅选交这一份示例。", project=company)
            c.plan(person, intent, 403)
            intent["kind"] = "deposit"
            plan = c.plan(person, intent)
            self.assertEqual(plan["receiver"], custodian)
            c.plan(person, dict(intent, receiver="clerk"), 400)
            c.plan(person, dict(intent, category="public"), 403)
            c.plan(
                person,
                dict(intent, project=("lib-prk" if company == "lib-jb" else "lib-jb")),
                404,
            )
            c.plan(
                person,
                dict(intent, entries=[dict(intent["entries"][0], doc="other")]),
                403,
            )
            c.plan(
                person,
                dict(
                    intent,
                    entries=[dict(intent["entries"][0], source=dict(item="private"))],
                ),
                403,
            )
            request = c.prepare(person, intent)
            result = c.request(person, request)
            self.assertEqual(
                (custodian, 1, []),
                (result["receiver"], result["count"], result["entries"]),
            )
            self.assertEqual(result, c.request(person, request))

            def incoming(who):
                return [
                    r for r in c.home(who)["library"]["inbox"] if r["sender"] == person
                ]

            self.assertEqual(len(incoming(custodian)), 1)
            self.assertEqual(incoming("clerk"), [])
            item = incoming(custodian)[0]["item"]
            details = c.request(custodian, dict(op="inspect", item=item))
            self.assertEqual(details["text"], "仅选交这一份示例。")
            c.request("clerk", dict(op="inspect", item=item), 404)
            draft = c.apply(
                custodian, collect(details["title"], dict(item=item), project=company)
            )
            self.assertEqual(incoming(custodian), [])
            self.assertFalse(
                any(
                    e["doc"] == draft["doc"]
                    for e in c.home(person)["library"]["entries"]
                )
            )
            c.plan(person, action("publish", draft), 404)

    def test_authenticated_employee_day(self):
        c = self.c
        for actor in TEAM:
            v = c.request(actor, {}, endpoint="session")
            self.assertEqual((actor, True), (v["employee"], v["team"]))
            response = c.home(actor)
            self.assertEqual(
                actor == "viewer",
                any(
                    item["action"] == "review_delivery"
                    for item in response["day"]["queue"]
                ),
            )
            self.assertNotIn("shortfall", encode(response))
        c.request("qa", dict(op="home", employee="planner"), 400)
        c.request("qa", dict(op="arbitrary"), 404)
        self.assertFalse(c.home("bookkeeper")["library"]["projects"])

    def test_collect_publish_history(self):
        c = self.c
        intent = collect("规格书", "原版。")
        command = c.prepare("qa", intent)
        ack = c.request("qa", command)
        assert ack == c.request("qa", command)
        row = ack["entries"][0]
        self.assertEqual(
            c.request("qa", dict(op="receipt", id=command["id"], pin=command["pin"])),
            ack,
        )
        self.assertEqual(
            c.request(
                "planner", dict(op="receipt", id=command["id"], pin=command["pin"])
            )["state"],
            "unknown",
        )
        c.request("qa", {**command, "pin": "1" * 64}, 409)
        self.assertEqual(c.plan("qa", intent)["entries"][0]["action"], "identical")
        c.plan("qa", action("review", row), 409)
        c.plan("planner", action("publish", row), 409)
        c.plan("viewer", collect("禁止", "draft"), 403)
        view = dict(op="view", doc=row["doc"], version=row["version"])
        c.request("viewer", view, 404)
        c.request("editor", view, 404)
        c.request("clerk", view, 404)
        self.assertEqual(c.request("planner", view)["text"], "原版。")
        with self.assertRaises(Rejected):
            self.f.a.review("planner", row["doc"], row["version"], "bypass")
        c.apply("planner", action("review", row))
        official = c.apply("planner", action("publish", row))
        get = dict(op="original", **official)
        self.assertEqual(b64decode(c.request("viewer", get)["body"]), "原版。".encode())
        c.request("bookkeeper", get, 404)
        ref = dict(doc=row["doc"], parent=official["version"])
        duplicate = c.apply("qa", collect("规格书", "原版。", **ref))
        self.assertEqual(duplicate["action"], "identical")
        p = c.prepare("clerk", collect("规格书", "旧草稿", **ref))
        new = c.apply("qa", collect("规格书", "有改动。", **ref))
        diff = c.request("planner", {**view, "version": new["version"]})
        self.assertEqual((diff["previous"], diff["text"]), ("原版。", "有改动。"))
        c.apply("planner", action("review", new))
        c.apply("planner", action("publish", new))
        c.request("clerk", p, 409)
        self.assertEqual(b64decode(c.request("viewer", get)["body"]), "原版。".encode())

    def test_return_and_race(self):
        c = self.c
        raw = collect("质量标准", "草案")
        cmd = c.prepare("qa", raw)
        altered = {**cmd, "intent": collect("质量标准", "改动")}
        c.request("qa", altered, 409)
        r = c.request("qa", cmd)["entries"][0]
        c.plan("planner", action("return", r, "  "), 400)
        torn = c.prepare("planner", action("review", r))
        c.apply("planner", action("return", r, "补齐单位"))
        c.request("planner", torn, 409)
        self.assertEqual(
            c.request("qa", dict(op="view", doc=r["doc"], version=r["version"]))[
                "entry"
            ]["reason"],
            "补齐单位",
        )
        fresh = c.apply("clerk", collect("质量标准", "12 kg", doc=r["doc"]))
        self.assertEqual(fresh["doc"], r["doc"])
        c.plan("clerk", collect("另一公司", "doc", project="lib-prk"), 404)

    def test_site_release_withdraw(self):
        c = self.c
        card = sample()
        c.plan(
            "qa",
            collect("意外", encode({**card, "staff": "personal"}), category="public"),
            400,
        )
        official = c.publish(encode(card), "合成官网字段", category="public")
        self.assertEqual(snapshot(self.f.a)["rows"], [])
        c.plan("qa", action("release", official), 409)
        c.apply("planner", action("release", official))
        authorized = snapshot(self.f.a)
        self.assertEqual(authorized["rows"], [{"company": "JB", **card}])
        self.assertNotIn(official["doc"], encode(authorized))
        c.apply("planner", action("withdraw", official, "请核实有效期"))
        removed = snapshot(self.f.a)
        self.assertFalse(removed["rows"])
        self.assertGreater(removed["revision"], authorized["revision"])

    def test_watch_replaced(self):
        c = self.c
        day = c.home("viewer")["day"]
        target = next(i for i in day["queue"] if i["action"] == "review_delivery")
        msg = dict(op="trace", ref=target["ref"], revision=day["revision"])
        self.assertEqual(c.request("viewer", msg)["state"], "review_required")
        c.request(
            "manager", {**msg, "revision": c.home("manager")["day"]["revision"]}, 404
        )
        inventory(self.f, False)
        c.request("viewer", msg, 409)
        self.assertFalse(
            any(
                i["action"] == "review_delivery"
                for i in c.home("viewer")["day"]["queue"]
            )
        )
        inventory(self.f, True)

    def test_z_revoke(self):
        c = self.c
        intent = c.prepare("buyer", collect("撤权检查", "private", project="lib-prk"))
        profile = c.profiles["buyer"]
        spaces = self.f.lab.team.spaces
        s = self.f.lab.team.authenticate(profile["session"], False, None)
        spaces.close(s)
        c.request("buyer", intent, 401)
        c.request("buyer", {}, 401, "session")
