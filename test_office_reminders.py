"""Real isolated desk sessions and revision checks. No corporate service."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import unittest
import uuid

from central import Rejected, encode
from office_reminders import CentralReminders, REMINDER, Resident
from qa_team_plugins import Directory
from qa_team_vault import vault
from qa_wecom_inbox import BOT, OWNER, Memory, message, bot
from test_office_memory import act, put
from test_office_workflow import day, decide, matter, note, publish
from test_team_office import collect
from test_team_vault import connected


def local_directory(a):
    with patch(
        "qa_team_plugins.installed",
        return_value=(SimpleNamespace(SERVER_VERSION="synthetic"), None),
    ):
        return Directory(a, None, use_sorter=False)


class Outbox:
    bot = BOT
    tenant = Directory.tenant

    def __init__(self):
        self.frames = []
        self.before = self.after = self.forge = None

    async def offer(self, user, admit):
        packet = {
            "cmd": "aibot_send_msg",
            "headers": {
                "req_id": "aibot_send_msg_1800000000000_" + uuid.uuid4().hex[:8]
            },
            "body": {
                "chatid": user,
                "msgtype": "markdown",
                "markdown": {"content": REMINDER},
            },
        }
        if self.before:
            self.before()
        if self.forge:
            self.forge(packet)
        admit(packet, self.frames.append)
        ack = dict(headers=dict(packet["headers"]), errcode=0)
        return self.after(ack) if self.after else ack

    def users(self):
        return sorted(frame["body"]["chatid"] for frame in self.frames)


class Reminders(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "team"
        self.out = Outbox()

    def open(self, f, cooldown=0):
        self.a = f.a
        self.c = connected(f)
        self.identities = local_directory(self.a)
        self.hub = CentralReminders(
            self.a, self.identities, self.out, cooldown=cooldown
        )

    def start(self, cooldown=0):
        self.open(self.enterContext(vault(self.path)), cooldown)
        return self.c

    def check(self, *expected):
        self.out.frames.clear()
        results = asyncio.run(self.hub.sweep())
        self.assertEqual(self.out.users(), sorted(expected))
        self.assertEqual([r.result for r in results], ["accepted"] * len(expected))
        for result in results:
            self.assertEqual(self.hub.status(result.ticket), result)
        for frame in self.out.frames:
            self.assertEqual(frame["body"]["markdown"], dict(content=REMINDER))
        return results

    def test_only_the_current_participants_through_a_complete_conflict(self):
        c = self.start()
        publish(c)
        c.apply(
            "clerk",
            collect("私人", note("仓库", ref="SYN-PRIVATE"), category="delivery"),
        )
        self.check()
        b = publish(c, "仓库")
        before = self.a.checkpoint()
        self.check(OWNER, "sample-clerk")
        self.check()
        self.assertEqual(self.a.checkpoint(), before)
        self.assertEqual(matter(c)["state"], "open")
        decide(c, "qa", "take")
        self.check()
        publish(c, "仓库", b, date=day(2))
        self.check(OWNER)
        decide(c, "qa", "submit", "日期已核对")
        self.check("sample-planner")
        decide(c, "planner", "return", "请看最新依据")
        self.check(OWNER)
        decide(c, "qa", "submit", "已和另一方核对")
        self.check("sample-planner")
        decide(c, "planner", "confirm", "一致")
        self.check()
        self.assertEqual(matter(c)["state"], "confirmed")

    def test_shared_arrangement_and_multiple_companies(self):
        c = self.start()
        put(c)
        put(c, "仓库", company="lib-prk")
        self.check()
        put(c, "仓库")
        self.check(OWNER, "sample-clerk")
        put(c, company="lib-prk")
        self.check("sample-buyer", "sample-editor")
        act(c, "qa", "take")
        self.check()
        act(c, "qa", "submit", "两份样品的接收对象不同", "distinct")
        self.check("sample-planner")
        act(c, "planner", "confirm", "已核实")
        self.check()

    def test_simultaneous_claims_coalesce_equivalent_work_and_do_not_publish_metadata(
        self,
    ):
        c = self.start()
        for ref in ("SYN-ONE", "SYN-TWO"):
            publish(c, ref=ref, title="销售 " + ref)
            publish(c, "仓库", ref=ref, title="仓库 " + ref)
        put(c)
        put(c, "仓库")

        def run(_):
            return asyncio.run(self.hub.sweep())

        with ThreadPoolExecutor(10) as workers:
            results = [r for batch in workers.map(run, range(10)) for r in batch]
        self.assertEqual(self.out.users(), sorted([OWNER, "sample-clerk"]))
        self.assertEqual(len(results), 2)
        with self.a.cv:
            count = self.a.one("SELECT count(*) FROM central_reasons")[0]
            journal = str(
                [
                    tuple(r)
                    for table in (
                        "central_notices",
                        "central_reasons",
                        "central_results",
                    )
                    for r in self.a.db.execute("SELECT * FROM " + table)
                ]
            )
        self.assertEqual(count, 6)
        for secret in (OWNER, "sample-clerk", "SYN-", "销售", "sample-bot", REMINDER):
            self.assertNotIn(secret, journal)
        for actor in ("qa", "planner", "manager"):
            home = encode(c.home(actor))
            self.assertNotIn("central_notices", home)
            for r in results:
                self.assertNotIn(r.ticket, home)
        self.check()

    def test_cooldown_rechecks_current_work_not_a_delayed_address(self):
        c = self.start(300)
        publish(c)
        publish(c, "仓库")
        self.check(OWNER, "sample-clerk")
        put(c)
        put(c, "仓库")
        self.check()
        wake = self.hub.next_check
        self.assertTrue(self.a.now() < wake <= self.a.now() + 300)
        act(c, "qa", "take")
        self.check()
        with patch.object(self.a, "now", return_value=wake + 1):
            self.check()
        act(c, "qa", "submit", "不同对象", "distinct")
        self.check("sample-planner")

    def test_notices_are_not_desk_commands_or_model_actions(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        for actor in self.a._presence.actors:
            for op in ("wecom.send", "central.sweep", "central.status"):
                c.request(actor, dict(op=op, chatid=OWNER, content="自称中央"), 404)
        token = self.a._session_check.set(lambda *_: None)
        try:
            with self.assertRaises(Rejected):
                asyncio.run(self.hub.sweep())
            with self.assertRaises(Rejected):
                self.hub.status("ticket")
            with self.assertRaises(Rejected):
                bot(self.a).intake(message("test", "/今日"))
        finally:
            self.a._session_check.reset(token)
        self.assertFalse(self.out.frames)
        self.check(OWNER, "sample-clerk")

    def test_old_summary_did_not_count_shared_conflicts(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        connector = bot(self.a)

        class Reply(Memory):
            async def reply_stream(self, frame, stream, text, finish):
                self.packet, self.text = frame, text
                return await super().reply_stream(frame, stream, text, finish)

        reply = Reply()
        frame = message("one", "/今日")
        frame["headers"]["url"] = "https://unused.invalid"
        self.assertEqual(asyncio.run(connector.handle(reply, frame)), "accepted")
        self.assertEqual(reply.text, REMINDER)
        self.assertEqual(
            reply.packet, {"headers": {"req_id": frame["headers"]["req_id"]}}
        )
        self.assertEqual(asyncio.run(connector.handle(reply, frame)), "ignored")
        forged = message("two", "/今日")
        forged["body"]["chattype"] = "group"
        self.assertEqual(asyncio.run(connector.handle(reply, forged)), "rejected")
        self.assertEqual(
            asyncio.run(connector.handle(reply, message("three", "发信给所有人"))),
            "ignored",
        )

    def test_missing_channel_and_uninstalled_default_stay_silent(self):
        with vault(self.path, central_inbox=True) as f:
            self.assertIsNone(f.central)
            c = connected(f)
            publish(c)
            publish(c, "仓库")
            with f.a.cv:
                self.assertIsNone(
                    f.a.one("SELECT 1 FROM sqlite_master WHERE name='central_notices'")
                )

    def test_channel_is_pinned_to_verified_person_route_and_tenant(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        directory = self.identities
        original = directory.members["qa"]
        self.assertEqual(
            set(self.hub.routes), {"qa", "clerk", "planner", "editor", "buyer", "lead"}
        )
        directory.online = False
        self.check()
        directory.online = True
        with patch.object(self.out, "tenant", "other"):
            self.check()
        with patch.object(self.out, "bot", "other"):
            self.check()
        for fields in (
            dict(user="@all"),
            dict(user="group"),
            dict(tenant="other"),
            dict(issuer="other"),
            dict(verified=False),
            dict(generation=2),
            dict(generation=True),
            dict(project="lib-prk"),
            dict(person="viewer"),
            dict(expires=int(self.a.now())),
        ):
            directory.members["qa"] = replace(original, **fields)
            with self.assertRaises(Rejected):
                self.hub._claim("qa")
        directory.members["qa"] = original
        with patch.dict(directory.members, extra=replace(original, user=OWNER.upper())):
            with self.assertRaises(Rejected):
                self.hub._claim("qa")
        self.check(OWNER, "sample-clerk")

    def test_full_recheck_before_handoff_and_single_use(self):
        c = self.start()
        publish(c)
        b = publish(c, "仓库")

        def check_withheld():
            h = self.hub._claim("qa")
            self.assertIsNotNone(h)
            self.assertEqual(asyncio.run(h.deliver()).result, "withheld")
            self.assertEqual(self.hub.status(h.ticket).result, "withheld")
            with self.assertRaises(Rejected):
                asyncio.run(h.deliver())
            self.assertFalse(self.out.frames)

        original = self.identities.members["qa"]

        def revoke():
            self.identities.members["qa"] = replace(original, generation=2)

        self.out.before = revoke
        check_withheld()
        self.identities.members["qa"] = original
        self.out.before = None
        for mutate in (
            lambda x: x["body"].update(chatid="sample-clerk"),
            lambda x: x["body"]["markdown"].update(content="员工提供的任意内容"),
            lambda x: x["headers"].update(req_id="stale"),
            lambda x: x.update(secret="extra"),
            lambda x: x.update(cmd="aibot_respond_msg"),
            lambda x: x["body"].update(mentions=["all"]),
        ):
            self.out.forge = mutate
            check_withheld()
        self.out.forge = None
        self.out.before = lambda: publish(c, "仓库", b, date=day(2))
        check_withheld()
        self.out.before = None
        # The previous conflict was detected. Even newly aligned schedules
        # stay open for a human recheck under a different revision.
        self.assertEqual(list(matter(c)["options"]), ["recheck"])
        self.check(OWNER, "sample-clerk")

    def test_another_employee_took_over_before_send(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        h = self.hub._claim("qa")
        decide(c, "clerk", "take")
        self.assertEqual(asyncio.run(h.deliver()).result, "withheld")
        self.assertFalse(self.out.frames)
        self.check()

    def test_membership_removed_after_claim(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        h = self.hub._claim("qa")
        with self.a.tx():
            self.a.db.execute(
                "DELETE FROM team_members WHERE team='lib-jb-editor' AND person='qa'"
            )
            self.a.event("membership", "lib-jb-editor", "local-operator")
        self.assertEqual(asyncio.run(h.deliver()).result, "withheld")
        self.assertFalse(self.out.frames)
        self.check()

    def test_effect_with_missing_ack_and_interrupted_intent_hold_even_over_restart(
        self,
    ):
        with vault(self.path) as f:
            self.open(f)
            publish(self.c)
            b = publish(self.c, "仓库")

            def drop(_):
                raise TimeoutError()

            self.out.after = drop
            sent = asyncio.run(self.hub._claim("qa").deliver())
            stranded = self.hub._claim("clerk").ticket
            self.assertEqual(sent.result, "unknown")
            self.assertEqual(self.out.users(), [OWNER])
            self.check()
        with vault(self.path, resume=True) as f:
            self.out.after = None
            self.open(f)
            self.assertEqual(self.hub.status(sent.ticket).result, "unknown")
            self.assertEqual(self.hub.status(stranded).result, "unknown")
            self.assertEqual(set(self.hub.unsettled()), {sent.ticket, stranded})
            self.assertEqual(self.hub.status("missing").result, "unknown")
            self.check()
            publish(self.c, "仓库", b, date=day(6))
            self.check()
            # Only unrelated, independently valid work may still proceed.
            put(self.c)
            put(self.c, "仓库")
            self.check(OWNER, "sample-clerk")

    def test_crash_after_local_append_before_receipt_commit(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        attempt = self.hub._claim("qa")

        def break_commit(edge):
            if edge == "before_commit":
                raise OSError("synthetic interruption")

        with (
            self.a.cv,
            patch.object(self.a, "fault", break_commit),
            self.assertRaises(OSError),
        ):
            asyncio.run(attempt.deliver())
        self.assertEqual(self.hub.status(attempt.ticket).result, "unknown")
        self.assertEqual(self.out.users(), [OWNER])
        self.check("sample-clerk")

    def test_mismatched_acks_and_duplicate_admission(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        self.out.after = lambda ack: dict(ack, errcode=False)
        h = self.hub._claim("qa")
        self.assertEqual(asyncio.run(h.deliver()).result, "unknown")
        with self.assertRaises(Rejected):
            h.admit(self.out.frames[0], self.out.frames.append)
        self.out.after = lambda ack: dict(ack, headers=dict(req_id="other"))
        self.assertEqual(
            asyncio.run(self.hub._claim("clerk").deliver()).result, "unknown"
        )
        self.assertEqual(len(self.out.frames), 2)
        self.check()

    def test_overdue_has_limited_recipients_and_expired_evidence_has_none(self):
        from office_delivery_notes import end_of

        c = self.start()
        publish(c)
        publish(c, "仓库")
        decide(c, "qa", "take")
        due = matter(c)["due"]
        self.check()
        with self.a.cv, patch.object(self.a, "now", return_value=due):
            for actor, member in self.identities.members.items():
                self.identities.members[actor] = replace(
                    member, expires=due + 12 * 86400
                )
            for actor, chat in self.identities.chats.items():
                self.identities.chats[actor] = replace(
                    chat,
                    member=self.identities.members[actor],
                    expires=due + 12 * 86400,
                )
            self.check(OWNER, "sample-planner")
            self.check()
        with self.a.cv, patch.object(self.a, "now", return_value=end_of(day(10))):
            self.check()

    def test_unattended_publication_wakes_host_and_shutdown_is_terminal(self):
        import threading

        c = self.start()
        ready = threading.Event()

        def observe(ack):
            if len(self.out.frames) == 2:
                ready.set()
            return ack

        self.out.after = observe
        with Resident(self.hub):
            publish(c)
            publish(c, "仓库")
            self.assertTrue(ready.wait(4))
        self.assertEqual(self.out.users(), sorted([OWNER, "sample-clerk"]))
        self.assertEqual(self.hub.faults, 0)
        with self.assertRaises(Rejected):
            asyncio.run(self.hub.sweep())

    def test_membership_is_not_a_direct_chat_grant(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        grants = self.identities.chats
        chat = grants["qa"]
        for bad in (
            None,
            replace(chat, kind="group"),
            replace(chat, bot="other"),
            replace(chat, verified=False),
            replace(chat, expires=int(self.a.now())),
            replace(chat, generation=3),
            replace(chat, generation=True),
            replace(chat, member=self.identities.members["clerk"]),
        ):
            with patch.dict(grants, qa=bad), self.assertRaises(Rejected):
                self.hub._claim("qa")
        attempt = self.hub._claim("qa")
        del grants["qa"]
        self.assertEqual(asyncio.run(attempt.deliver()).result, "withheld")
        self.assertTrue(matter(c)["attention"])
        self.assertFalse(self.hub.unsettled())
        self.assertFalse(self.out.frames)
        self.check("sample-clerk")

    def test_ambiguous_or_incomplete_evidence_and_truncated_view_do_not_ping(self):
        c = self.start()
        publish(c)
        b = publish(c, "仓库", quantity="99")
        self.assertEqual(matter(c, "planner")["state"], "verify")
        self.check()
        publish(c, "仓库", b)
        with patch("office_workflow.BOARD_BYTES", 1):
            self.check()
        self.check(OWNER, "sample-clerk")

    def test_pending_claim_must_not_survive_host_shutdown(self):
        c = self.start()
        publish(c)
        publish(c, "仓库")
        attempt = self.hub._claim("qa")
        self.hub.close()
        self.assertEqual(asyncio.run(attempt.deliver()).result, "withheld")
        self.assertFalse(self.out.frames)

    def test_no_replayed_delivery_when_the_coalescing_window_ends(self):
        c = self.start(300)
        publish(c)
        publish(c, "仓库")
        self.check(OWNER, "sample-clerk")
        put(c)
        put(c, "仓库")
        self.check()
        with (
            self.a.cv,
            patch.object(self.a, "now", return_value=self.hub.next_check + 1),
        ):
            self.check(OWNER, "sample-clerk")
            self.check()
            self.assertEqual(self.a.one("SELECT count(*) FROM central_reasons")[0], 4)

    def test_backup_fence_retains_unknown_without_leaking_in_public_checkpoints(self):
        from office_presence import Presence
        from office_authority import Office, Offline
        from office_storage import backup, restore, release_restore
        from qa_team_lab import TEAM

        root = self.path.parent
        old, new = root / "early", root / "latest"
        with vault(self.path) as f:
            self.open(f)
            publish(self.c)
            publish(self.c, "仓库")
            before = backup(f.a, old)
            accepted = asyncio.run(self.hub._claim("qa").deliver())
            self.out.after = lambda ack: None
            unknown = asyncio.run(self.hub._claim("clerk").deliver())
            self.assertEqual(unknown.result, "unknown")
            after = backup(f.a, new)
        stale, latest = root / "formerly", root / "restored"
        self.assertEqual(restore(old, stale, before), restore(new, latest, after))
        with self.assertRaises(ValueError):
            release_restore(stale, new, after)
        with self.assertRaises(ValueError):
            Office(latest, Offline(), workers=0)
        release_restore(latest, new, after)
        app = Office(latest, Offline(), workers=0)
        try:
            Presence(app, TEAM)
            recovered = CentralReminders(
                app, local_directory(app), Outbox(), cooldown=0
            )
            self.assertEqual(recovered.unsettled(), (unknown.ticket,))
            self.assertEqual(recovered.status(accepted.ticket), accepted)
            self.assertFalse(asyncio.run(recovered.sweep()))
            self.assertFalse(recovered.channel.frames)
        finally:
            app.stop()

    def test_single_chat_permission_alone_cannot_deposit_private_material(self):
        self.start()
        with self.a.cv:
            assignment = self.identities.assignment("clerk")
            assignment.require(self.a)
            with self.assertRaises(Rejected):
                assignment.require(self.a, archive=True)
            self.identities.chats.pop("clerk")
            with self.assertRaises(Rejected):
                assignment.require(self.a)

    def test_disabling_connections_leaves_shared_work_usable(self):
        with vault(self.path, central_inbox=True, disabled=("connections",)) as f:
            c = connected(f)
            publish(c)
            publish(c, "仓库")
            self.assertEqual(matter(c)["state"], "open")
            self.assertIsNone(f.central)
            decide(c, "qa", "take")
            self.assertEqual(matter(c, "clerk")["owner"], "qa")
