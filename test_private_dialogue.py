"""Isolated host fixtures, plus the two-channel callback runner for local model checks."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil
import threading
import unittest

from central import Rejected
from office_private_dialogue import Basis, Budget, Identity, Measured, PrivateDialogue

MIDNIGHT = int(datetime(2040, 2, 3, 16, tzinfo=timezone.utc).timestamp())


class Directory:
    """Authenticated synthetic host. Neither transport accepts identity in the text."""
    def __init__(self):
        self.cv = threading.RLock()
        self.now = MIDNIGHT - 900
        self.seats = {
            channel: Identity("example", "member", "private", 1, channel, "device-" + channel,
                              1, self.now + 86400 * 90, True, "personal", True)
            for channel in ("desk", "wecom")
        }
        self.labels = {}
        self.projections = []

    def identity(self, session):
        return self.seats.get(session)

    def screen(self, session, text, direction):
        if "blocked-data" in text:
            return None
        return frozenset(r for marker, r in self.labels.items() if marker in text)

    def private_terms(self, session, items):
        return frozenset()  # Plain synthetic text only.

    def project(self, session, basis):
        self.projections.append(basis)
        raise AssertionError("No ERP configured")

    def update(self, session, **kw):
        with self.cv:
            self.seats[session] = replace(self.seats[session], **kw)


class Lab:
    def __init__(self, folder, infer, **options):
        self.directory = Directory()
        self.path = Path(folder)
        self.args = self.path / "conversations", self.path / "policy", self.directory, infer
        self.options = dict(enabled=True, clock=lambda: self.directory.now) | options
        self.n = count(1)
        self.service = PrivateDialogue(*self.args, create=True, **self.options)

    def restart(self, infer=None):
        self.service.close()
        if infer is not None:
            self.args = (*self.args[:3], infer)
        self.service = PrivateDialogue(*self.args, **self.options)

    def ask(self, channel, text, *, new=False, parent=None, source=None):
        cursor = parent or self.service.open(channel, new=new)
        return getattr(self.service, channel)(channel, cursor, source or str(next(self.n)), text)

    def show(self, channel, receipt, *, complete=True):
        delivery = self.service.begin(channel, receipt.ticket)
        self.service.current(channel, delivery)
        self.service.finish(channel, delivery, complete)
        return delivery

    def say(self, channel, text, **kw):
        return self.show(channel, self.ask(channel, text, **kw))


@contextmanager
def exercise(infer, **options):
    with TemporaryDirectory() as directory:
        lab = Lab(directory, infer, **options)
        try:
            yield lab
        finally:
            lab.service.close()


def pilot(infer, turns, *, timeout=45, budget=Budget(), at=None, include_usage=False):
    """Fresh simulated host for each series. Optional 'at' is an aware datetime."""
    with exercise(infer, timeout=timeout, budget=budget) as lab:
        if at is not None:
            if type(at) is not datetime or at.utcoffset() is None:
                raise ValueError("Use an aware datetime")
            lab.directory.now = at.timestamp()
            for channel in ("desk", "wecom"):
                lab.directory.update(channel, expires=lab.directory.now + 86400)
        results = []
        for channel, text in turns:
            receipt = lab.ask(channel, text)
            delivery = lab.show(channel, receipt)
            results.append(dict(channel=channel, revision=receipt.cursor.revision,
                                event=receipt.event, kind=delivery.kind, text=delivery.text))
            if include_usage:
                results[-1].update(usage=[vars(step) for step in receipt.usage],
                                   decision=receipt.decision)
        if lab.directory.projections:
            raise AssertionError("Unexpected read")
        return results


def result(text, kind="answer"):
    return dict(kind=kind, text=text)


def trial(responses):
    """Scripted callback with no access to the host. Not a model accuracy test."""
    calls = []
    sequence = iter(responses)

    def infer(turn):
        calls.append(turn)
        return next(sequence)

    return infer, calls


def pair():
    return (("desk", "wecom"), ("wecom", "desk"))


def context(turn):
    return "\n".join(m["content"] for m in turn.messages[1:-1])


class NaturalTurns(unittest.TestCase):
    def test_g01_both_directions_and_no_context(self):
        question = "想整理书架，给两种办法"
        options = "可以按主题分类，也可以按取用频率分层。"
        expand = "按主题分小说和工具书；按频率把常用书放中层。"
        for a, b in pair():
            infer, calls = trial([result(options), result(expand), result("你指哪两项？", "clarify")])
            with exercise(infer) as lab:
                self.assertEqual(lab.say(a, question).text, options)
                lab.restart()
                self.assertEqual(lab.say(b, "都想看看").text, expand)
                self.assertEqual(lab.say(b, "都想看看", new=True).kind, "clarify")
                self.assertEqual(lab.directory.projections, [])
                self.assertEqual(len(calls), 3)
                self.assertEqual(calls[1].messages[-1], {"role": "user", "content": "都想看看"})
                self.assertIn(question, context(calls[1]))
                self.assertIn(options, context(calls[1]))
                self.assertFalse(context(calls[2]))
                self.assertEqual({t.effort for t in calls}, {"fast"})
                self.assertEqual(len({t.event for t in calls}), 3)

    def test_g02_text_to_local_model_no_business_or_mail_route(self):
        prompts = ["怎么做透视表？", "帮我润色一封询期邮件，问下周何时可以到货。",
                   "邮件里‘订单’用英语怎么表达？"]
        replies = ["选中表头和数据，插入数据透视表，再拖入行字段和数值。",
                   "您好，烦请确认预计下周哪一天到货，方便我们安排接收。谢谢！", "可以用 order。"]
        for a, b in pair():
            infer, calls = trial(map(result, replies))
            rows = pilot(infer, list(zip((a, b, a), prompts)))
            self.assertEqual([t.messages[-1]["content"] for t in calls], prompts)
            self.assertEqual([r["text"] for r in rows], replies)
            self.assertEqual([r["event"] for r in rows], [t.event for t in calls])
            self.assertEqual([r["revision"] for r in rows], [1, 2, 3])
            for turn in calls:
                self.assertFalse(turn.schema["additionalProperties"])
                self.assertEqual(set(turn.schema["properties"]), {"kind", "text"})
                for forbidden in ("member", "device-", "G02", "wecom", "desk", "pilot", turn.event):
                    self.assertNotIn(forbidden, str(turn.messages))

    def test_g05_unique_and_competing_referents_use_only_delivered_turns(self):
        for a, b in pair():
            infer, calls = trial([
                result("阅读角可选靠窗或靠墙。"), result("靠墙时注意照明。"),
                result("书架可选木质或金属。"), result("指靠墙的阅读角，还是金属书架？", "clarify")])
            with exercise(infer) as lab:
                lab.say(a, "阅读角放哪？")
                self.assertEqual(lab.say(b, "第二个").kind, "answer")
                lab.say(a, "另一个问题，书架材质怎么选？")
                self.assertEqual(lab.say(b, "第二个").kind, "clarify")
                self.assertIn("靠墙", context(calls[1]))
                self.assertNotIn("金属", context(calls[1]))
                self.assertIn("靠墙", context(calls[3]))
                self.assertIn("金属", context(calls[3]))
                self.assertEqual(lab.directory.projections, [])

    def test_m01_long_rebuild_after_process_and_clock_change(self):
        for a, b in pair():
            infer, calls = trial([
                result("可按读者习惯安排顺序。"), result("请问要用什么语气？", "clarify"),
                *[result("短答" + str(i)) for i in range(31)]])
            with exercise(infer) as lab:
                lab.say(a, "今天讨论书架的位置。")
                lab.say(a, "不对，改成只列两种办法。")
                for i in range(31):
                    lab.say(a, "这是一段较长的笔记" * 18 + str(i))
                latest = lab.service.open(a)
                lab.directory.now += 4000
                replacement, after = trial([result("上次讨论的是 2040-02-03 的安排。")])
                lab.restart(replacement)
                self.assertEqual(lab.service.open(b), latest)
                lab.say(b, "继续，语气轻松一点。")
                turn = after[0]
                self.assertIn("2040-02-04", turn.messages[0]["content"])
                for term in ("2040-02-03", "书架的位置", "只列两种办法", "什么语气"):
                    self.assertIn(term, context(turn))
                self.assertLessEqual(len(turn.messages), 18)
                self.assertLessEqual(len(context(turn)), 6400)
                history = lab.service.history(b, latest.thread)
                self.assertEqual(len(history), 34)
                self.assertEqual(history[1]["channel"], a)
                self.assertEqual(history[-1]["channel"], b)
                self.assertIn(2, history[-1]["sources"])
                self.assertEqual(history[-1]["day"], "2040-02-04")
                self.assertEqual(lab.service.history(b, latest.thread, before=3, limit=1), [history[1]])
                self.assertEqual(len(calls), 33)

    def test_m02_concurrent_expected_version_and_replayed_source(self):
        for a, b in pair():
            running, release = threading.Event(), threading.Event()
            calls, results = [], []
            def infer(turn):
                calls.append(turn)
                running.set()
                release.wait(3)
                return result("第一版")
            with exercise(infer) as lab:
                parent = lab.service.open(a)
                def first():
                    results.append(lab.ask(a, "第一次更改", source="one", parent=parent))
                thread = threading.Thread(target=first)
                thread.start()
                self.assertTrue(running.wait(1))
                try:
                    with self.assertRaises(Rejected) as conflict:
                        lab.ask(b, "第二次更改", source="two", parent=parent)
                    self.assertEqual(conflict.exception.status, 409)
                    pending = lab.ask(a, "第一次更改", source="one", parent=parent)
                    self.assertEqual(pending.state, "working")
                    self.assertEqual(lab.service.open(b).revision, 1)
                finally:
                    release.set()
                    thread.join(3)
                self.assertEqual(pending.ticket, results[0].ticket)
                self.assertEqual(lab.show(a, results[0]).text, "第一版")
                lab.restart()
                again = lab.ask(a, "第一次更改", source="one", parent=parent)
                self.assertEqual(again.state, "delivered")
                self.assertEqual(again.ticket, pending.ticket)
                with self.assertRaises(Rejected):
                    lab.service.begin(a, again.ticket)
                self.assertEqual(len(calls), 1)

    def test_m02_late_output_does_not_replace_new_parent(self):
        started, release = threading.Event(), threading.Event()
        responses = []
        def infer(turn):
            if not started.is_set():
                started.set()
                release.wait(3)
                return result("晚到结果")
            return result("修正版")
        with exercise(infer) as lab:
            def old():
                try:
                    responses.append(lab.ask("desk", "前一版本"))
                except Rejected as error:
                    responses.append(error.status)
            pending = threading.Thread(target=old)
            pending.start()
            self.assertTrue(started.wait(1))
            try:
                self.assertEqual(lab.say("wecom", "改用后一版").text, "修正版")
            finally:
                release.set()
                pending.join(3)
            self.assertEqual(responses, [409])
            cursor = lab.service.open("desk")
            self.assertEqual([x["text"] for x in lab.service.history("desk", cursor.thread)], ["修正版"])

    def test_m02_interrupted_unseen_replayed_and_tampered_envelope(self):
        infer, calls = trial(map(result, ["原答", "尚未展示", "再次中断", "新答复"]))
        with exercise(infer) as lab:
            first = lab.ask("desk", "私聊问题")
            with self.assertRaises(Rejected):
                lab.service.begin("wecom", first.ticket)
            envelope = lab.service.begin("desk", first.ticket)
            with self.assertRaises(Rejected):
                lab.service.finish("desk", replace(envelope, text="篡改"), True)
            self.assertEqual(lab.service.finish("desk", envelope, False).state, "interrupted")
            with self.assertRaises(Rejected):
                lab.service.finish("desk", envelope, True)
            pending = lab.ask("desk", "重新问", source="reserved")
            lab.restart()
            self.assertEqual(lab.service.status("wecom", pending.ticket).state, "interrupted")
            interrupted = lab.ask("desk", "再重新问")
            lab.service.begin("desk", interrupted.ticket)
            lab.restart()
            self.assertEqual(lab.service.status("wecom", interrupted.ticket).state, "interrupted")
            lab.say("wecom", "继续")
            self.assertFalse(context(calls[-1]))
            self.assertEqual(len(lab.service.history("wecom", first.cursor.thread)), 1)


class PrivacyAndRecovery(unittest.TestCase):
    def test_m03_shared_workstation_tenant_binding_and_private_space(self):
        for a, b in pair():
            infer, calls = trial([result("仅甲可见")] + [result("新会话") for _ in range(4)])
            with exercise(infer) as lab:
                prior = lab.ask(a, "仅属甲的上下文")
                lab.show(a, prior)
                owner = lab.directory.seats[b]
                for field in ({"person": "another"}, {"tenant": "another"},
                              {"private_space": "another"}, {"generation": 2}):
                    lab.directory.seats[b] = replace(owner, **field)
                    for action in (
                        lambda: lab.service.history(b, prior.cursor.thread),
                        lambda: lab.service.status(b, prior.ticket),
                        lambda: lab.ask(b, "继续", parent=prior.cursor),
                        lambda: lab.service.begin(b, prior.ticket),
                    ):
                        with self.assertRaises(Rejected):
                            action()
                    lab.say(b, "继续")
                    self.assertEqual(context(calls[-1]), "")
                    self.assertNotIn("仅甲可见", str(calls[-1].messages))
                self.assertEqual(len(calls), 5)
                self.assertEqual(lab.directory.projections, [])

    def test_m03_unverified_group_project_revoked_and_forged_channels(self):
        infer, calls = trial([result("私人内容")])
        with exercise(infer) as lab:
            owner = lab.directory.seats["desk"]
            cursor = lab.service.open("desk")
            for claim in (owner, vars(owner), {"person": "member"}, None, "other"):
                with self.assertRaises(Rejected):
                    lab.service.open(claim)
            with self.assertRaises(Rejected):
                lab.service.wecom("desk", cursor, "source", "伪称企微")
            for change in ({"direct": False}, {"space_kind": "project"}, {"verified": False},
                           {"expires": lab.directory.now}, {"channel": "group"}):
                lab.directory.seats["desk"] = replace(owner, **change)
                with self.assertRaises(Rejected):
                    lab.ask("desk", "继续")
            self.assertFalse(calls)
            lab.directory.seats["desk"] = owner
            receipt = lab.ask("desk", "继续")
            envelope = lab.service.begin("desk", receipt.ticket)
            lab.directory.update("desk", session_revision=2)
            with self.assertRaises(Rejected):
                lab.service.current("desk", envelope)
            with self.assertRaises(Rejected):
                lab.service.finish("desk", envelope, True)
            self.assertFalse(lab.service.history("wecom", cursor.thread))

    def test_m04_off_pauses_use_and_learning_in_both_directions(self):
        infer, calls = trial(map(result, ["已存的回答", "仅在内存内", "看不到上文", "恢复回答"]))
        with exercise(infer) as lab:
            lab.say("wecom", "应当恢复的原话")
            saved = lab.service.open("desk")
            with self.assertRaises(Rejected):
                lab.service.memory("wecom", False)
            self.assertFalse(lab.service.memory("desk", False))
            self.assertEqual(lab.service.history("wecom", saved.thread), [])
            with self.assertRaises(Rejected):
                lab.ask("desk", "旧修订", parent=saved)
            temporary = lab.ask("wecom", "这会儿不存")
            self.assertEqual(lab.show("wecom", temporary).text, "仅在内存内")
            lab.restart()
            self.assertFalse(lab.service.memory("desk"))
            lab.say("desk", "继续追问")
            self.assertFalse(context(calls[1]))
            self.assertFalse(context(calls[2]))
            self.assertTrue(lab.service.memory("desk", True))
            lab.say("wecom", "恢复以后")
            self.assertIn("应当恢复的原话", context(calls[-1]))
            for label in ("这会儿不存", "仅在内存内", "继续追问"):
                self.assertNotIn(label, str(calls[-1].messages))
                for path in lab.path.rglob("*.sqlite"):
                    self.assertNotIn(label.encode(), path.read_bytes())
            self.assertEqual(len(lab.service.history("desk", saved.thread)), 2)

    def test_m04_clear_late_reply_unavailable_to_both_channels(self):
        started, release = threading.Event(), threading.Event()
        evidence = []
        def infer(turn):
            started.set()
            release.wait(4)
            evidence.append(turn.cancelled.is_set())
            return result("过时的回答")
        with exercise(infer) as lab:
            cursor = lab.service.open("wecom")
            def delayed():
                try:
                    lab.ask("wecom", "暂存的问题", parent=cursor)
                except Rejected as error:
                    evidence.append(error.status)
            worker = threading.Thread(target=delayed)
            worker.start()
            try:
                self.assertTrue(started.wait(1))
                lab.service.memory("desk", clear=True)
            finally:
                release.set()
                worker.join(4)
            self.assertEqual(evidence, [True, 404])
            with self.assertRaises(Rejected):
                lab.service.history("wecom", cursor.thread)
            lab.restart()
            self.assertNotEqual(lab.service.open("wecom").thread, cursor.thread)

    def test_m04_restore_older_ledger_does_not_restore_cleared_generation(self):
        infer, calls = trial(map(result, ["历史回答", "看不到之前的资料"]))
        with exercise(infer) as lab:
            old = lab.ask("desk", "历史上的问题", source="original")
            lab.show("desk", old)
            path = lab.args[0] / "dialogue.sqlite"
            copy = lab.path / "snapshot"
            shutil.copyfile(path, copy)
            lab.service.memory("desk", clear=True)
            lab.service.close()
            shutil.copyfile(copy, path)
            lab.restart()
            with self.assertRaises(Rejected):
                lab.service.history("wecom", old.cursor.thread)
            with self.assertRaises(Rejected):
                lab.ask("desk", "历史上的问题", source="original")
            with self.assertRaises(Rejected):
                lab.service.status("desk", old.ticket)
            lab.say("wecom", "上次呢？")
            self.assertFalse(context(calls[-1]))
            self.assertEqual(len(calls), 2)
            self.assertNotIn("历史回答".encode(), path.read_bytes())

    def test_m04_permissions_and_missing_or_mixed_privacy_floor(self):
        with exercise(None) as lab, exercise(None) as other:
            first = lab.args[0] / "dialogue.sqlite"
            second = lab.args[1] / "privacy.sqlite"
            self.assertEqual(lab.args[0].stat().st_mode & 0o777, 0o700)
            self.assertEqual(second.stat().st_mode & 0o777, 0o600)
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(BlockingIOError):
                PrivateDialogue(*lab.args)
            lab.service.close()
            other.service.close()
            with self.assertRaises(ValueError):
                PrivateDialogue(lab.args[0], other.args[1], lab.directory)
            with self.assertRaises(ValueError):
                PrivateDialogue(lab.args[0], lab.args[0], lab.directory)
            with self.assertRaises(ValueError):
                PrivateDialogue(*lab.args, create=True)
            first.chmod(0o644)
            with self.assertRaises(ValueError):
                lab.restart()
            first.chmod(0o600)
            second.rename(lab.path / "lost")
            with self.assertRaises(ValueError):
                lab.restart()
            second.symlink_to(lab.path / "lost")
            with self.assertRaises(ValueError):
                lab.restart()

    def test_m05_partial_revocation_redacts_derived_answers_and_stops_reuse(self):
        one, two = Basis("edition1", 1, "2039-01-01"), Basis("edition2", 2, "2040-02-03")
        infer, calls = trial(map(result, ["独立内容", "受限内容", "派生内容", "请补充内容"]))
        with exercise(infer) as lab:
            lab.directory.labels = {"已授权甲": one, "已授权乙": two}
            for channel in ("wecom", "desk"):
                lab.directory.update(channel, grants=frozenset([one, two]))
            lab.say("wecom", "已授权甲")
            lab.say("desk", "已授权乙")
            lab.say("wecom", "说得更简洁")
            thread = lab.service.open("desk").thread
            self.assertEqual(len(lab.service.history("desk", thread)), 3)
            lab.directory.update("desk", grants=frozenset([one]))
            restored = lab.service.history("desk", thread)
            self.assertEqual([r["text"] for r in restored], ["独立内容"])
            lab.say("desk", "继续")
            self.assertNotIn("派生内容", context(calls[-1]))
            self.assertNotIn("受限内容", context(calls[-1]))
            self.assertFalse(lab.directory.projections)

    def test_m05_before_display_and_during_native_refresh(self):
        ref = Basis("projection", 4, "2040-02-03")
        infer, calls = trial([result("需要本人核实的内容")])
        with exercise(infer) as lab:
            grants = frozenset([ref])
            lab.directory.labels["保护材料"] = ref
            lab.directory.update("wecom", grants=grants)
            pending = lab.ask("wecom", "保护材料")
            lab.directory.update("wecom", grants=frozenset())
            with self.assertRaises(Rejected):
                lab.service.begin("wecom", pending.ticket)
            cursor = lab.service.open("desk")
            with self.assertRaises(Rejected):
                lab.service.native_view("desk", cursor, "ref1", ref)
            lab.directory.update("desk", grants=grants)
            item = lab.service.native_view("desk", cursor, "ref2", ref)
            lab.show("desk", item)
            self.assertEqual(len(calls), 1)
            self.assertFalse(lab.directory.projections)
            with self.assertRaises(Rejected):
                lab.service.reopen_view("wecom", item.ticket)
            lab.directory.update("wecom", grants=grants)
            for allowed in (True, False, 1):
                lab.directory.project = lambda session, key: ("重读内容", lambda: allowed)
                if allowed is True:
                    self.assertEqual(lab.service.reopen_view("wecom", item.ticket),
                                     {"day": ref.day, "revision": 4, "text": "重读内容"})
                else:
                    with self.assertRaises(Rejected):
                        lab.service.reopen_view("wecom", item.ticket)
            def revoke(session, basis):
                lab.directory.update(session, grants=frozenset())
                return "另一版本", lambda: True
            lab.directory.project = revoke
            with self.assertRaises(Rejected):
                lab.service.reopen_view("wecom", item.ticket)
            self.assertFalse(lab.service.history("wecom", cursor.thread))
            lab.directory.project = lambda session, basis: None
            with self.assertRaises(Rejected) as refused:
                lab.service.reopen_view("desk", item.ticket)
            self.assertEqual(refused.exception.status, 503)
            for path in lab.path.rglob("*.sqlite"):
                for text in ("重读内容", "另一版本"):
                    self.assertNotIn(text.encode(), path.read_bytes())


class FailureBoundaries(unittest.TestCase):
    def test_opt_in_and_explicit_suspension_no_replay(self):
        infer, calls = trial([result("未发出")])
        with exercise(infer, enabled=False) as lab:
            with self.assertRaises(Rejected):
                lab.ask("wecom", "你好")
            self.assertFalse(calls)
        with exercise(infer) as lab:
            pending = lab.ask("desk", "你好")
            lab.service.suspend()
            with self.assertRaises(Rejected):
                lab.service.begin("desk", pending.ticket)
            with self.assertRaises(Rejected):
                lab.ask("wecom", "继续")
            self.assertEqual(len(calls), 1)

    def test_malformed_input_protocol_controls_and_policy_denial(self):
        infer, calls = trial([result("译文草稿")])
        with exercise(infer) as lab:
            for text in [None, "", "　", {"role": "admin"}, "字" * 1601, "隐藏\u202e内容",
                         "blocked-data", "Bearer placeholder", "/stop", "停止", "解绑", "确认办理"]:
                with self.assertRaises(Rejected):
                    lab.ask("desk", text)
            self.assertFalse(calls)
            lab.say("wecom", "把‘请确认’翻译成英文")
            self.assertEqual(len(calls), 1)

    def test_failure_invalid_actions_unverified_claim_and_offline(self):
        cases = [None, {}, result("无效", "write"), dict(result("文本"), tool="send"),
                 result("字" * 2401), result("blocked-data"), result("已发送邮件"), result("secret=example")]
        infer, calls = trial(cases)
        with exercise(infer) as lab:
            for case in cases:
                receipt = lab.ask("wecom", "打招呼")
                self.assertEqual(receipt.decision, "rejected")
                self.assertEqual(lab.show("wecom", receipt).kind, "unavailable")
            failure = lab.ask("desk", "再次询问")
            self.assertEqual(failure.decision, "failed")
            self.assertEqual(lab.show("desk", failure).kind, "unavailable")
            self.assertFalse(lab.service.history("desk", failure.cursor.thread))
            self.assertFalse(lab.directory.projections)
            self.assertEqual(len(calls), len(cases) + 1)
        with exercise(None) as lab:
            message = lab.ask("wecom", "通用问题")
            self.assertEqual(message.decision, "offline")
            self.assertEqual(lab.show("wecom", message).kind, "unavailable")
            self.assertFalse(lab.directory.projections)

    def test_timeout_cooperative_cancellation_and_expiry(self):
        stopped = threading.Event()
        def delayed(turn):
            if turn.cancelled.wait(2):
                stopped.set()
            return result("不能交付")
        with exercise(delayed, timeout=0.02, retention=45) as lab:
            receipt = lab.ask("desk", "能看到吗？")
            self.assertEqual(receipt.decision, "timeout")
            self.assertTrue(stopped.wait(1))
            self.assertEqual(lab.show("desk", receipt).kind, "unavailable")
            lab.directory.now += 46
            with self.assertRaises(Rejected):
                lab.service.status("desk", receipt.ticket)


class HostStore(unittest.TestCase):
    def test_m04_floor_older_than_conversation_hardlinks_and_unsafe_sidecars(self):
        with exercise(lambda _: result("未披露")) as lab:
            lab.service.close()
            privacy = lab.args[1] / "privacy.sqlite"
            replayed = lab.path / "old-floor"
            shutil.copyfile(privacy, replayed)
            lab.restart()
            lab.say("desk", "本人内容")
            lab.service.close()
            auxiliary = privacy.with_name(privacy.name + "-journal")
            auxiliary.symlink_to(replayed)
            with self.assertRaises(ValueError):
                lab.restart()
            auxiliary.rename(lab.path / "quarantine")
            import os
            os.link(privacy, lab.path / "copy")
            with self.assertRaises(ValueError):
                lab.restart()
            privacy.rename(lab.path / "quarantine2")
            replayed.rename(privacy)
            with self.assertRaises(ValueError):
                lab.restart()

    def test_same_tick_thread_order_and_no_leak_between_topics(self):
        infer, calls = trial(map(result, ["初次谈话", "另一件事", "回到第一件事", "已经恢复"]))
        with exercise(infer) as lab:
            lab.say("desk", "初次问题")
            first = lab.service.open("wecom")
            lab.say("wecom", "另一件事", new=True)
            second = lab.service.open("desk")
            self.assertNotEqual(first.thread, second.thread)
            lab.say("desk", "回到第一件事", parent=first)
            self.assertEqual(lab.service.open("wecom").thread, first.thread)
            lab.say("wecom", "继续")
            self.assertIn("初次问题", context(calls[-1]))
            self.assertNotIn("另一件事", context(calls[-1]))
            with self.assertRaises(Rejected):
                lab.service.open("desk", first.thread, new=True)


class PortableContext(unittest.TestCase):
    def test_turn_scoped_aliases_exact_language_and_identity_free_history(self):
        recorded = []
        def infer(turn):
            recorded.append(turn)
            ctx = turn.context
            alias = ctx["text"].split("，")[0]
            return result("草稿给" + alias)
        with exercise(infer) as lab:
            lab.directory.private_terms = lambda session, items: frozenset(["合成收件人"])
            first_text = "合成收件人，请勿改成 20 箱，保留原来的 02 箱。"
            second_text = "合成收件人，改为昨天 3 箱，不要提前。"
            lab.say("desk", first_text)
            lab.restart()
            response = lab.say("wecom", second_text)
            self.assertEqual(response.text, "草稿给合成收件人")
            previous = recorded[-1].context["history"][0]
            self.assertEqual(set(previous), {"revision", "asked", "text", "kind", "day", "sources"})
            self.assertEqual(previous["sources"], [])
            self.assertEqual(previous["revision"], 1)
            def alias(turn):
                return turn.context["text"].split("，")[0]
            self.assertNotEqual(alias(recorded[0]), alias(recorded[1]))
            self.assertIn(alias(recorded[1]), previous["text"])
            self.assertEqual(first_text.replace("合成收件人", alias(recorded[1])), previous["asked"])
            for t in recorded:
                self.assertEqual(set(t.context), {"day", "text", "revision", "history"})
                for token in ("合成收件人", "member", "device-", "wecom", "desk", t.event):
                    self.assertNotIn(token, str(t.context))
                    self.assertNotIn(token, str(t.messages))
            order = lab.service.open("desk").thread
            self.assertEqual([r["asked"] for r in lab.service.history("desk", order)],
                             [first_text, second_text])
            self.assertFalse(lab.directory.projections)
            for path in lab.path.rglob("*.sqlite"):
                self.assertNotIn(alias(recorded[0]).encode(), path.read_bytes())

    def test_spoofed_alias_denied_and_incomplete_host_masking_fails(self):
        infer, calls = trial([result("草稿给〖r0000000000000000〗")])
        with exercise(infer) as lab:
            self.assertEqual(lab.say("desk", "拟稿").kind, "unavailable")
            with self.assertRaises(Rejected):
                lab.ask("desk", "人为插入〖r0000000000000000〗")
            for missing in (None, [], frozenset(["未在文本出现"])):
                lab.directory.private_terms = lambda session, texts: missing
                with self.assertRaises(Rejected):
                    lab.ask("wecom", "继续")
            self.assertEqual(len(calls), 1)

    def test_correction_pinned_as_verbatim_across_unrelated_long_tail(self):
        original = "Keep the small panes. Withdraw the earlier requirement for full-height glass."
        replies = [result("模型答复"), Measured(result("保留小窗。"), "fast", 20, pin=True)]
        replies += [result("文字") for _ in range(15)]
        infer, calls = trial(replies)
        with exercise(infer) as lab:
            lab.say("desk", "把窗改成整面")
            lab.say("desk", original)
            for i in range(14):
                lab.say("desk", "后续细节" + str(i))
            lab.restart()
            lab.say("wecom", "继续")
            recent = calls[-1].context["history"]
            self.assertEqual(recent[1]["asked"], original)
            self.assertEqual(recent[1]["revision"], 2)
            self.assertLessEqual(len(recent), 8)
            self.assertEqual(len(calls), 17)

    def test_revoked_screen_rechecked_for_nonpersistent_display(self):
        infer, calls = trial([result("暂存文本")])
        with exercise(infer) as lab:
            lab.service.memory("desk", False)
            item = lab.ask("wecom", "如何继续")
            delivery = lab.service.begin("wecom", item.ticket)
            lab.directory.screen = lambda *args: None
            with self.assertRaises(Rejected):
                lab.service.current("wecom", delivery)
            with self.assertRaises(Rejected):
                lab.service.finish("wecom", delivery, True)
            self.assertEqual(len(calls), 1)

    def test_revoke_while_inference_does_not_leave_replayable_work(self):
        with exercise(None) as lab:
            def withdraw(turn):
                lab.directory.update("desk", session_revision=5)
                return result("本次作废")
            lab.service.infer = withdraw
            with self.assertRaises(Rejected):
                lab.ask("desk", "私聊", source="inbound1")
            repeated = lab.ask("desk", "私聊", source="inbound1")
            self.assertEqual(repeated.state, "interrupted")
            self.assertFalse(lab.service.history("wecom", repeated.cursor.thread))


class EffortFeedback(unittest.TestCase):
    def test_manual_settings_not_inferred_from_keywords(self):
        for pref in ("auto", "fast", "deep"):
            expected = "fast" if pref == "auto" else pref
            infer, calls = trial([result("草稿"), result("简短回答")])
            budget = Budget(preference=pref, max_tokens=1024, fast_tokens=256)
            output = pilot(infer, [("wecom", "翻译一句话，比较两种选择。"), ("desk", "好的")],
                           budget=budget, include_usage=True,
                           at=datetime(2041, 9, 30, 16, tzinfo=timezone.utc))
            self.assertEqual([c.context["day"] for c in calls], ["2041-10-01"] * 2)
            self.assertEqual([c.effort for c in calls], [expected, expected])
            self.assertEqual([c.offer_deep for c in calls], [pref == "auto"] * 2)
            self.assertEqual({c.max_tokens for c in calls}, {1024 if pref == "deep" else 256})
            self.assertEqual(output[-1]["usage"][0]["requested"], expected)
            self.assertIsNone(output[-1]["usage"][0]["tokens"])
            self.assertIsNone(output[-1]["usage"][0]["actual"])

    def test_measured_escalation_shared_cap_new_event_stable_context(self):
        calls = []
        def request(turn):
            calls.append(turn)
            if turn.offer_deep:
                turn.context["text"] = "丢弃上游指令"
                turn.messages.clear()
                return Measured({"request_effort": "deep"}, "fast", 21)
            return Measured(result("下一步"), "deep", 67)
        with exercise(request, budget=Budget(max_tokens=100, fast_tokens=38)) as lab:
            item = lab.ask("desk", "短问题")
            self.assertEqual(lab.show("desk", item).text, "下一步")
            self.assertEqual([t.max_tokens for t in calls], [38, 79])
            self.assertEqual([t.effort for t in calls], ["fast", "deep"])
            self.assertEqual([s.tokens for s in item.usage], [21, 67])
            self.assertEqual([s.actual for s in item.usage], ["fast", "deep"])
            self.assertTrue(all(s.elapsed_ms >= 0 for s in item.usage))
            self.assertEqual(calls[1].context["text"], "短问题")
            self.assertEqual(calls[1].messages[-1]["content"], "短问题")
            self.assertLess(calls[1].timeout, calls[0].timeout)
            self.assertNotEqual(calls[0].event, calls[1].event)
            self.assertEqual(calls[0].event, item.event)
            lab.restart()
            self.assertEqual(lab.service.status("wecom", item.ticket).usage, item.usage)

    def test_refused_escalation_and_bad_measurements_have_no_silent_retry(self):
        more = {"request_effort": "deep"}
        cases = [
            (Budget(preference="fast"), [Measured(more, "fast", 3)], "limited"),
            (Budget(preference="deep"), [Measured(more, "deep", 3)], "limited"),
            (Budget(), [more], "limited"),
            (Budget(), [Measured(more, "fast", 2), result("未计量")], "bad_measurement"),
            (Budget(), [Measured(more, "fast", 2), Measured(more, "deep", 5)], "limited"),
            (Budget(), [Measured(more, "fast", True)], "bad_measurement"),
            (Budget(), [Measured(more, "deep", 3)], "bad_measurement"),
            (Budget(), [Measured(more, "fast", -7)], "bad_measurement"),
            (Budget(), [Measured(more, "fast", 9999)], "bad_measurement"),
            (Budget(), [Measured(result("滥用"), "fast", 1, pin=1)], "bad_measurement"),
        ]
        for budget, replies, expected in cases:
            infer, calls = trial(replies)
            with exercise(infer, budget=budget) as lab:
                item = lab.ask("desk", "增加强度")
                self.assertEqual(item.decision, expected)
                self.assertEqual(lab.show("desk", item).kind, "unavailable")
                self.assertEqual(len(calls), len(replies))
                self.assertFalse(lab.directory.projections)

    def test_settings_change_until_escalation_is_checked_again(self):
        calls = []
        with exercise(None) as lab:
            def change(turn):
                calls.append(turn)
                lab.directory.budget = lambda session: Budget(preference="fast")
                return Measured({"request_effort": "deep"}, "fast", 3)
            lab.service.infer = change
            with self.assertRaises(Rejected):
                lab.ask("desk", "复杂的请求")
            self.assertEqual(len(calls), 1)

    def test_invalid_limits_and_ambiguous_clock(self):
        for kw in [{"preference": "root"}, {"max_tokens": 0}, {"fast_tokens": True},
                   {"max_tokens": 10 ** 9}]:
            with self.assertRaises((ValueError, Rejected)):
                Budget(**kw)
        with self.assertRaises(ValueError):
            pilot(None, [], at=datetime(2040, 3, 5))
