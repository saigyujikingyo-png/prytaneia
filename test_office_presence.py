"""Synthetic TLS, real authority, no external traffic, employee or model."""

import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory

from central import encode
from office_differences import differences
from qa_team_lab import inventory, laboratory
from qa_team_vault import vault
from test_team_office import Client, action, collect
from test_team_vault import connected


def where(item):
    return {k: item[k] for k in ("doc", "version", "key")}


def issue(c, who):
    return c.home(who)["coordination"]["issues"][0]


def detail(c, who):
    return c.request(who, dict(op="consult.view", **where(issue(c, who))))


def edit(c, actor, base, text, title="演练 · 放行说明"):
    return c.apply(actor, collect(title, text, doc=base["doc"], parent=base["version"]))


def start(c):
    base = c.publish("包装：10 kg\n交期：周二\n", "演练 · 放行说明")
    left = edit(c, "qa", base, "包装：20 kg\n交期：周三\n")
    frozen = c.prepare("planner", action("review", left))
    quiet = [c.home(w)["coordination"] for w in ("qa", "viewer", "lead")]
    right = edit(c, "clerk", base, "包装：10 kg\n交期：周五\n")
    return base, left, right, frozen, quiet


def ask(c):
    return c.prepare(
        "planner",
        dict(
            kind="consult",
            reason="请按本组手中的签收单核对日期。",
            **where(issue(c, "planner")),
        ),
    )


def reply(c, actor, text):
    return c.prepare(actor, dict(kind="respond", reason=text, **where(issue(c, actor))))


def observe(c, actor, since=None, wait=0, status=200):
    return c.request(actor, dict(op="watch", since=since, wait_ms=wait), status)


def await_signal(f, actor, predicate):
    monitor = f.lab.team.presence
    with f.a.cv:

        def complete():
            signal = monitor.signals.get(actor)
            return (
                signal
                and signal[0] == (f.a.db.total_changes, f.a.erp.serial)
                and predicate(signal[-1])
            )

        if not f.a.cv.wait_for(complete, timeout=4):
            raise AssertionError(
                (actor, monitor.completed, monitor.faults, monitor.signals.get(actor))
            )
        return monitor.signals[actor][-1]


class PresenceTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.path = Path(root) / "office"

    def test_unattended_parallel_edit_consult_and_fresh_preview(self):
        with vault(self.path) as f:
            c = connected(f)
            a = f.a
            base, left, right, old, before = start(c)
            # No client refresh, no human or model call triggers this discovery.
            signal = await_signal(f, "planner", lambda s: s.questions == 1)
            self.assertEqual(issue(c, "planner")["finding"], "overlap")
            self.assertNotIn("周五", repr(f.lab.team.presence.findings))
            self.assertNotIn("包装", repr(f.lab.team.presence.findings))
            self.assertEqual(signal.revision, observe(c, "planner")["revision"])
            self.assertEqual(
                signal.revision, c.home("planner")["coordination"]["revision"]
            )
            self.assertEqual(
                [c.home(w)["coordination"] for w in ("qa", "viewer", "lead")], before
            )
            c.request("planner", old, 409)
            v = detail(c, "planner")
            self.assertEqual(v["state"], "compare")
            self.assertEqual(v["differences"]["result"], "overlap")
            self.assertEqual(
                v["differences"]["fields"][0]["values"], ["周二", "周三", "周五"]
            )
            self.assertEqual(v["base"], base["version"])
            for person in ("viewer", "lead", "qa", "clerk"):
                c.request(person, dict(op="consult.view", **where(v)), 404)
            msg = ask(c)
            self.assertEqual(c.request("planner", msg), c.request("planner", msg))
            self.assertEqual(detail(c, "planner")["state"], "waiting")
            self.assertEqual(len(c.home("viewer")["coordination"]["issues"]), 0)
            self.assertNotIn("周五", encode(detail(c, "qa")))
            self.assertNotIn(right["version"], encode(detail(c, "qa")))
            self.assertNotIn(left["version"], encode(detail(c, "clerk")))
            self.assertNotIn("clerk", encode(detail(c, "qa")))
            self.assertNotIn("differences", detail(c, "qa"))
            waiting = c.prepare("planner", action("review", left))
            answer = reply(c, "qa", "第一组仅给复核人的答复")
            expected = c.request("qa", answer)
            self.assertEqual(c.request("qa", answer), expected)
            c.request("planner", waiting, 409)
            c.plan("qa", answer["intent"], 409)
            self.assertEqual(detail(c, "qa")["state"], "answered")
            self.assertNotIn("第一组", encode(detail(c, "clerk")))
            self.assertEqual(detail(c, "planner")["answered"], 1)
            c.request("clerk", reply(c, "clerk", "第二组同意周三"))
            self.assertNotIn("第二组", encode(detail(c, "qa")))
            ready = detail(c, "planner")
            self.assertEqual(ready["state"], "ready")
            self.assertEqual(ready["answered"], 2)
            self.assertIn("第二组", encode(ready))
            self.assertEqual(
                a.one("SELECT head FROM docs WHERE id=?", (base["doc"],))[0],
                base["version"],
            )
            self.assertFalse(
                a.one("SELECT 1 FROM reviews WHERE draft=?", (left["version"],))
            )
            # A person returns the other edition, then reviews and issues the chosen edition.
            c.apply("planner", action("return", right, "已核对按周三办理"))
            c.request("planner", dict(op="consult.view", **where(v)), 409)
            c.apply("planner", action("review", left))
            final = c.apply("planner", action("publish", left))
            self.assertEqual(
                a.one("SELECT head FROM docs WHERE id=?", (base["doc"],))[0],
                final["version"],
            )
            for person in ("qa", "clerk", "planner"):
                self.assertFalse(c.home(person)["coordination"]["issues"])
            self.assertEqual(
                c.home("qa")["coordination"]["decisions"][0]["status"], "issued"
            )
            self.assertEqual(
                c.home("clerk")["coordination"]["decisions"][0]["status"], "returned"
            )
            self.assertFalse(c.home("viewer")["coordination"]["decisions"])
            request = dict(op="view", doc=final["doc"], version=final["version"])
            self.assertIn("第一组", encode(c.request("qa", request)["exchanges"]))
            self.assertIn("第一组", encode(c.request("planner", request)["exchanges"]))
            self.assertNotIn(
                "第二组", encode(c.request("planner", request)["exchanges"])
            )
            for actor in ("clerk", "viewer"):
                self.assertNotIn("exchanges", c.request(actor, request))
            with a.tx():
                joined = a.event("membership", "lib-jb-editor", "local-operator")
                a.db.execute(
                    "UPDATE team_members SET joined=? WHERE person='qa' AND team='lib-jb-editor'",
                    (joined,),
                )
            self.assertNotIn("exchanges", c.request("qa", request))
            self.assertFalse(c.home("qa")["coordination"]["decisions"])
            self.assertEqual(
                a.one("SELECT count(*) FROM changes WHERE kind='shelf-question'")[0], 2
            )
            self.assertEqual(
                a.one("SELECT count(*) FROM changes WHERE kind='shelf-answer'")[0], 2
            )
            self.assertEqual(f.lab.team.presence.faults, 0)

    def test_role_lost_while_comparing_must_discard_both_result_and_text(self):
        from unittest.mock import patch
        from central import Rejected
        import office_consult as consult

        with vault(self.path) as f:
            c = connected(f)
            start(c)
            await_signal(f, "planner", lambda s: s.questions == 1)
            question = issue(c, "planner")
            inspect = consult._inspect

            def revoke_during_io(a, sources):
                info = inspect(a, sources)
                self.assertEqual(info["result"], "overlap")
                with a.tx():
                    a.db.execute(
                        "DELETE FROM team_members WHERE team='lib-jb-reviewer' AND person='planner'"
                    )
                return info

            with patch.object(consult, "_inspect", revoke_during_io):
                with self.assertRaises(Rejected):
                    consult.classify(f.a, "planner", question)
            await_signal(f, "planner", lambda s: not s.questions)
            self.assertFalse(f.lab.team.presence.findings["planner"])
            self.assertFalse(c.home("planner")["coordination"]["issues"])
            c.request("planner", dict(op="consult.view", **where(question)), 404)
            for actor in ("qa", "clerk"):
                self.assertFalse(c.home(actor)["coordination"]["issues"])

    def test_read_failure_is_not_automatic_agreement_and_recovers(self):
        from unittest.mock import patch

        with vault(self.path) as f:
            c = connected(f)
            with patch(
                "office_presence.classify",
                side_effect=OSError("synthetic read failure"),
            ):
                start(c)
                first = await_signal(f, "planner", lambda s: s.questions == 1)
                self.assertEqual(issue(c, "planner")["finding"], "unverified")
                self.assertEqual(first.attention, 1)
                self.assertFalse(c.home("clerk")["coordination"]["issues"])
            # A normal authorized change wakes the reader. Finding a stronger
            # label alone cannot create an extra badge or send a request.
            c.apply("buyer", collect("合成备忘", "仅另一公司可见", project="lib-prk"))
            current = await_signal(f, "planner", lambda s: s.questions == 1)
            self.assertEqual(first, current)
            self.assertEqual(issue(c, "planner")["finding"], "overlap")
            self.assertFalse(c.home("qa")["coordination"]["issues"])
            self.assertFalse(c.home("clerk")["coordination"]["issues"])
            self.assertEqual(f.lab.team.presence.faults, 0)

    def test_locked_newer_input_and_revocation(self):
        with vault(self.path) as f:
            c = connected(f)
            base, left, right, _, _ = start(c)
            c.request("planner", ask(c))
            old = reply(c, "qa", "先不定稿")
            previous = detail(c, "planner")
            edit(c, "clerk", base, "包装：10 kg\n交期：周一\n")
            c.request("qa", old, 404)
            c.request("planner", dict(op="consult.view", **where(previous)), 409)
            self.assertFalse(c.home("qa")["coordination"]["issues"])
            self.assertIsNone(detail(c, "planner")["question"])
            c.request("planner", ask(c))
            msg = reply(c, "clerk", "已核对最新一份")
            with f.a.tx():
                f.a.db.execute(
                    "DELETE FROM team_members WHERE team='lib-jb-editor' AND person='qa'"
                )
            c.request("clerk", msg, 404)
            self.assertFalse(c.home("clerk")["coordination"]["issues"])
            self.assertFalse(c.home("planner")["coordination"]["issues"])

    def test_warm_reboot_and_unknown_receipt(self):
        with vault(self.path) as f:
            c = connected(f)
            start(c)
            c.request("planner", ask(c))
            old = reply(c, "qa", "处理意见")
            missing = reply(c, "clerk", "尚未发送")
            c.request("qa", old)
            sig = observe(c, "planner")
            count = f.a.one("SELECT count(*) FROM changes WHERE kind='shelf-answer'")[0]
        with vault(self.path, resume=True) as f:
            self.assertFalse(f.lab.team.spaces._live)
            self.assertEqual(
                await_signal(f, "planner", lambda s: s.questions == 1).revision,
                sig["revision"],
            )
            c = connected(f)
            self.assertEqual(detail(c, "planner")["answered"], 1)
            for who, msg, expected in (
                ("qa", old, "confirmed"),
                ("clerk", missing, "unknown"),
            ):
                proof = c.request(who, dict(op="receipt", pin=msg["pin"], id=msg["id"]))
                self.assertEqual(proof["state"], expected)
            self.assertEqual(
                count,
                f.a.one("SELECT count(*) FROM changes WHERE kind='shelf-answer'")[0],
            )

    def test_watch_silent_for_unrelated_people_and_bounded(self):
        with vault(self.path) as f, ThreadPoolExecutor(max_workers=2) as pool:
            c = connected(f)
            base, *_ = start(c)
            signals = {p: observe(c, p) for p in ("qa", "lead")}
            pending = {
                p: pool.submit(observe, c, p, signals[p]["revision"], 1300)
                for p in signals
            }
            end = time.monotonic() + 1
            while len(f.lab.team.presence.waiters) != 2 and time.monotonic() < end:
                time.sleep(0.01)
            observe(c, "qa", signals["qa"]["revision"], 10, 429)
            c.request("planner", ask(c))
            self.assertNotEqual(signals["qa"], pending["qa"].result(timeout=1))
            self.assertFalse(pending["lead"].done())
            self.assertEqual(signals["lead"], pending["lead"].result(timeout=1.6))
            for since, wait in (
                (None, 10),
                ("wrong", 0),
                ("0" * 64, 3001),
                ("0" * 64, -1),
                ("0" * 64, True),
            ):
                observe(c, "qa", since, wait, 400)
            c.request("qa", dict(op="watch", since=None, wait_ms=0, actor="lead"), 400)

    def test_overnight_recap_uses_current_access_and_no_login(self):
        from office_resume import start as day_start

        with vault(self.path) as f:
            c = connected(f)
            start(c)
            c.request("planner", ask(c))
            c.request("qa", reply(c, "qa", "合成答复"))
            stamp = f.a.now()
            # Re-date only this isolated fixture to the last workday. A
            # restarted reader has no session, browser history or sent messages.
            with f.a.tx():
                f.a.db.execute(
                    "UPDATE changes SET at=? WHERE actor IN ('qa','planner')",
                    (day_start(stamp) - 1,),
                )
        with vault(self.path, resume=True) as f:
            signal = await_signal(f, "planner", lambda s: s.questions == 1)
            self.assertFalse(f.lab.team.spaces._live)
            c = connected(f)
            for who, actions in (
                ("qa", ["draft", "respond"]),
                ("planner", ["review", "publish", "consult"]),
            ):
                view = c.home(who)["coordination"]
                if who == "planner":
                    self.assertEqual(view["revision"], signal.revision)
                prev = view["recap"]
                self.assertTrue(prev["yesterday"])
                self.assertEqual(prev["total"], 1)
                self.assertEqual(prev["entries"][0]["actions"], actions)
                self.assertNotIn("合成答复", encode(prev))
                self.assertNotIn("周五", encode(prev))
            self.assertIsNone(c.home("clerk")["coordination"]["recap"])
            with f.a.tx():
                f.a.db.execute(
                    "DELETE FROM team_members WHERE team='lib-jb-editor' AND person='qa'"
                )
            self.assertIsNone(c.home("qa")["coordination"]["recap"])

    def test_unattended_delivery_signal_changes_on_new_proof(self):
        with laboratory(self.path, sample_sources=False) as f:
            c = Client(self.path)
            c.request("viewer", {}, endpoint="session")
            first = observe(c, "viewer")
            self.assertEqual(
                first["revision"], await_signal(f, "viewer", lambda s: True).revision
            )
            inventory(f, False)
            nxt = await_signal(f, "viewer", lambda s: s.revision != first["revision"])
            self.assertEqual(observe(c, "viewer")["revision"], nxt.revision)
            self.assertNotIn(
                "review_delivery", encode(c.home("viewer")["day"]["queue"])
            )


class ComparisonTest(unittest.TestCase):
    def test_table_exact_cells_and_fallback(self):
        t = "编号,数量,日期\nA,10,周五\nB,3,周六"
        names = ["试表.csv"] * 3
        cells = [t, t.replace("10", "20"), t.replace("周五", "周日")]
        result = differences(names, cells)
        self.assertEqual(result["result"], "distinct")
        self.assertEqual(
            {r["label"] for r in result["fields"]}, {"A · 数量", "A · 日期"}
        )
        cells[2] = t.replace("10", "15")
        self.assertEqual(differences(names, cells)["result"], "overlap")
        for changed in (
            "A,=1+2,周一",
            "A, ＋9,周一",
            "B,5,周一",
            "C,20,周一",
            "A,20",
            "A,20,周一,x",
        ):
            cells[1] = t.replace("A,10,周五", changed)
            self.assertEqual(differences(names, cells)["result"], "manual")
        for ext in ("pdf", "xlsx", "jpg"):
            self.assertEqual(differences(["X." + ext] * 3, cells)["result"], "manual")
