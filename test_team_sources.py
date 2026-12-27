"""Synthetic deposit, independent approval, rollback and projection constraints."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import asyncio
import time
import unittest

from central import encode, Rejected
from office_library import inbox
from office_public import sample, snapshot, parse_card
from office_wecom import receive_drive, withdraw_private
from qa_team_lab import laboratory
from qa_wecom_inbox import transfer, bot, message, Memory, OWNER
from test_team_office import Client, collect, action


class TeamSources(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name) / "new"
        demo = laboratory(root)
        cls.f = demo.__enter__()
        cls.addClassCleanup(demo.__exit__, None, None, None)
        cls.a = cls.f.a
        cls.c = Client(root)

    def test_large_reference(self):
        from qa_team_demo import large_file
        from http.client import HTTPSConnection, IncompleteRead
        from office_files import sha

        c = self.c
        large_file(self.f)
        r = next(e for e in inbox(self.a, "qa") if e["name"] == "合成扫描件.pdf")
        inspect = c.request("qa", dict(op="inspect", item=r["item"]))
        self.assertIsNone(inspect["text"])
        self.assertGreater(inspect["size"], 3 << 20)
        doc = c.publish(dict(item=r["item"]), "大文件")
        self.assertFalse(any(x["item"] == r["item"] for x in inbox(self.a, "qa")))
        key = dict(doc=doc["doc"], version=doc["version"])
        detail = c.request("viewer", dict(op="view", **key))
        self.assertEqual(detail["entry"]["digest"], inspect["digest"])
        self.assertIsNone(detail["text"])
        obj = dict(op="asset", name=r["name"], digest=inspect["digest"], **key)
        c.request("editor", obj, 404)
        c.request("viewer", dict(obj, name="bad.pdf"), 409)

        def download(who):
            p = c.profiles[who]
            client = HTTPSConnection("127.0.0.1", p["port"], context=c.ctx, timeout=10)
            try:
                client.request(
                    "POST",
                    "/desk/team",
                    body=encode(obj).encode(),
                    headers={
                        "Authorization": "Bearer " + p["session"],
                        "Content-Type": "application/json",
                    },
                )
                res = client.getresponse()
                self.assertEqual(res.status, 200)
                self.assertEqual(
                    res.headers["Content-Type"], "application/octet-stream"
                )
                return res.read()
            finally:
                client.close()

        data = download("viewer")
        self.assertEqual(len(data), inspect["size"])
        self.assertEqual(sha(data), inspect["digest"])
        bridge = self.f.lab.team
        person = bridge.authenticate(c.profiles["engineer"]["session"], False, None)

        def cancel(position):
            if position > 0:
                self.f.lab.before_chunk = None
                bridge.spaces.close(person)

        try:
            self.f.lab.before_chunk = cancel
            with self.assertRaises(IncompleteRead) as failure:
                download("engineer")
            self.assertEqual(len(failure.exception.partial), 16384)
        finally:
            self.f.lab.before_chunk = None
        self.assertEqual(download("viewer"), data)

    def test_receive(self):
        c = self.c
        rows = c.home("qa")["library"]["inbox"]
        self.assertTrue({"transfer", "wedrive", "wecom"} <= {r["source"] for r in rows})
        for r in rows:
            chosen = collect(r["name"], dict(item=r["item"]))
            c.plan("clerk", chosen, 404)
            self.assertEqual(c.plan("qa", chosen)["entries"][0]["origin"], r["source"])
        self.assertEqual(c.home("clerk")["library"]["inbox"], [])

    def test_sdk_restrictions(self):
        sdk = bot(self.a)

        def handle(f):
            return asyncio.run(sdk.handle(Memory(), f))

        total = len(inbox(self.a, "qa"))
        for key, value in (
            ("chattype", "group"),
            ("aibotid", "different"),
            ("create_time", int(time.time()) - 301),
            ("from", {"userid": "viewer"}),
        ):
            f = message("check", "/上交 确认.md\nA")
            f["body"][key] = value
            self.assertEqual(handle(f), "rejected")
        self.assertEqual(handle(message("x", "普通消息")), "ignored")
        self.assertEqual(handle(message("wrong")), "rejected")
        self.assertEqual(handle(message("y", "/上交 ../a.txt\n文件")), "rejected")
        self.assertEqual(handle(message("f", "/上交 a.txt\nA")), "accepted")
        self.assertEqual(handle(message("f", "/上交 a.txt\nB")), "rejected")
        self.assertEqual(handle(message("f", "/上交 a.txt\nA")), "ignored")
        self.assertEqual(handle(message("demo-file")), "accepted")
        self.assertEqual(len(inbox(self.a, "qa")), total + 2)
        sdk.bindings[OWNER] = replace(sdk.bindings[OWNER], copy=False)
        self.assertEqual(handle(message("g", "/上交 z.txt\nA")), "rejected")

    def test_drive(self):
        with transfer(self.a) as cfg:
            _, fresh = receive_drive(**cfg)
            self.assertFalse(fresh)
            for change in (
                dict(check_copy=lambda *_: False),
                dict(assignment=replace(cfg["assignment"], copy=False)),
                dict(folder=replace(cfg["folder"], mode="recent")),
                dict(folder=replace(cfg["folder"], company="PRK")),
                dict(original=replace(cfg["original"], revision="3" * 64)),
            ):
                with self.assertRaises(Rejected):
                    receive_drive(**{**cfg, **change})

    def test_partial_failure(self):
        f = self.f
        cmd = collect("原件一", "原件")
        cmd["entries"].append(collect("原件二", "另一原件")["entries"][0])
        p = self.c.prepare("qa", cmd)
        calls = []

        def fail_commit(when):
            if when == "before_commit":
                calls.append(when)
                raise RuntimeError("synthetic fault")

        before = f.a.fault
        try:
            f.a.fault = fail_commit
            self.c.request("qa", p, 503)
        finally:
            f.a.fault = before
        self.assertTrue(calls)
        evidence = self.c.request("qa", dict(op="receipt", id=p["id"], pin=p["pin"]))
        self.assertEqual(evidence["state"], "unknown")
        self.assertFalse(
            any(
                r["title"] in ("原件一", "原件二")
                for r in self.c.home("qa")["library"]["entries"]
            )
        )

    def test_parallel_same_confirmation(self):
        p = self.c.prepare("qa", collect("竞争", "demo"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            got = list(pool.map(lambda _: self.c.request("qa", p), range(2)))
        self.assertEqual(got[0], got[1])
        self.assertEqual(
            len(
                [
                    r
                    for r in self.c.home("qa")["library"]["entries"]
                    if r["title"] == "竞争"
                ]
            ),
            1,
        )

    def test_public_no_passthrough(self):
        for raw in [
            dict(sample(), trace=["other"]),
            dict(sample(), family="13"),
            dict(sample(), certificate=dict(sample()["certificate"], url="external")),
            dict(sample(), grade="<img>"),
            dict(sample(), grade="S470"),
        ]:
            with self.assertRaises(Rejected):
                parse_card(encode(raw).encode())
        with self.assertRaises(Rejected):
            parse_card(b'{"grade":"SYN-B03","grade":"SYN-B03"}')
        with self.assertRaises(Rejected):
            parse_card(encode(sample()).encode(), 0)
        old = self.c.publish(encode(sample()), "暂用候选", "public")
        self.c.apply("planner", action("release", old))
        self.assertTrue(snapshot(self.a)["rows"])
        self.c.publish(
            encode(sample("SYN-M02")),
            "暂用候选",
            "public",
            doc=old["doc"],
            parent=old["version"],
        )
        self.assertFalse(snapshot(self.a)["rows"])

    def test_z_withdrawal_after_preview(self):
        r = next(r for r in inbox(self.a, "qa") if r["source"] == "wedrive")
        p = self.c.prepare("qa", collect("失效", dict(item=r["item"])))
        withdraw_private(self.a, "qa", r["item"])
        self.c.request("qa", p, 404)
