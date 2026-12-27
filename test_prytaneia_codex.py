"""Offline Hestia protocol, authority and failure tests. No CLI or GPU required."""

from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from central import Obsolete, Rejected
from office_authority import Office
from office_codex import CodexChat, Evidence, Turn, _object
from office_codex_relay import events
from office_codex_runtime import Runtime, frames
from office_models import CODEX_VERSION, GLIMMER, PROFILE_NAMES, ProfileChat
import office_web
from test_alpha_files import Fixture

BASE = "http://127.0.0.1:8311/v1"


def job():
    return dict(
        owner="desk-secret",
        question="private request",
        topics=["document", "stock"],
        facts=[
            dict(
                topic="document", text="Lot S470, 2031-01-02. Released 42.15 kg", id=141
            ),
            dict(topic="stock", text="More 0.85 Kg, awaiting 900 g", id=787),
        ],
    )


def chat():
    with patch("office_codex.Runtime"):
        return CodexChat(BASE, GLIMMER.key, "/synthetic")


class Scope(unittest.TestCase):
    def setUp(self):
        self.e = Evidence(job())

    def read(self):
        self.e.perform(self.e.propose('{"read":[1,2]}'))

    def test_progressively_disclosed_and_local_handles_only(self):
        _, before = self.e.prompt()
        self.assertNotIn("S470", str(before))
        self.assertEqual(before["evidence"], [])
        d = self.e.propose('{"read":[2]}')
        self.assertNotIn("private", str(d))
        self.e.perform(d)
        _, after = self.e.prompt()
        self.assertEqual(after["available"], [{"ref": 1, "topic": "document"}])
        self.assertNotIn("S470", str(after))
        self.assertNotIn("desk-secret", str(after))
        self.assertNotIn("787", str(after))
        self.assertIn("0.85", str(after))
        self.assertRaises(ValueError, self.e.propose, '{"read":[2]}')
        self.assertRaises(ValueError, self.e.propose, '{"answer":"premature"}')

    def test_reject_identity_redirection_or_unapproved_tool(self):
        for bad in (
            '{"read":[1],"actor":"lead"}',
            '{"read":[1],"doc":2}',
            '{"read":[1],"read":[2]}',
            '{"read":[1,1]}',
            '{"read":[true]}',
            '{"read":[1.0]}',
            '{"read":[0]}',
            '{"read":[-1]}',
            '{"read":[141]}',
            '{"read":[]}',
            '{"sum":[1,2]}',
            '{"exec":"ignored"}',
            '{"write":{"field":"post"}}',
            '{"search":"all"}',
            '{"read":"1"}',
            '{"answer":"missing evidence"}',
            "[]",
            "null",
            "not json",
        ):
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, self.e.propose, bad)

    def test_only_one_split_read(self):
        data = job()
        data["facts"].append(dict(topic="other", text="a"))
        e = Evidence(data)
        e.perform(e.propose('{"read":[3]}'))
        self.assertRaises(ValueError, e.propose, '{"read":[1]}')
        e.perform(e.propose('{"read":[1,2]}'))
        self.assertIn("answer", e.prompt()[0])

    def test_quantity_handles_reject_mixed_units_ids_and_reuse(self):
        self.read()
        _, view = self.e.prompt()
        self.assertEqual(
            [x["value"] for x in view["numbers"]], ["42.15", "0.85", "900"]
        )
        for bad in ("[1,3]", "[1,2,4]", "[1,1]", "[true,2]", '["42.15","0.85"]'):
            self.assertRaises(ValueError, self.e.propose, '{"sum":' + bad + "}")
        self.e.perform(self.e.propose('{"sum":[2,1]}'))
        _, result = self.e.prompt()
        self.assertEqual(result["calculation"]["result"], "43.00")
        self.assertEqual(result["calculation"]["unit"], "kg")
        self.assertRaises(ValueError, self.e.propose, '{"sum":[1,2]}')

    def test_opaque_answer_receipt_and_no_partial_output(self):
        self.read()
        for text in ("", "   ", None, 42, "\0", "x" * 32001, "\ud800"):
            self.assertRaises(ValueError, self.e.propose, json.dumps({"answer": text}))
        final = self.e.propose('{"answer":"not in sandbox"}')
        self.assertNotIn("not in sandbox", str(list(events(final))))
        self.assertRaises(ValueError, self.e.propose, '{"answer":"new"}')

    def test_local_output_shape_changes_only_with_permitted_tools(self):
        engine = chat()

        def schema():
            system, view = self.e.prompt()
            body = engine._request_body(dict(system=system, view=view), False)
            self.assertEqual(body["model"], GLIMMER.served)
            self.assertNotIn("tools", body)
            return body["response_format"]["json_schema"]["schema"]

        self.assertEqual(schema()["properties"]["read"]["items"]["enum"], [1, 2])
        self.e.perform(self.e.propose('{"read":[1]}'))
        self.assertEqual(schema()["properties"]["read"]["items"]["enum"], [2])
        self.e.perform(self.e.propose('{"read":[2]}'))
        answer, arithmetic = schema()["anyOf"]
        self.assertEqual(arithmetic["properties"]["sum"]["items"]["enum"], [1, 2, 3])
        self.e.perform(self.e.propose('{"sum":[1,2]}'))
        self.assertEqual(schema(), answer)
        self.assertEqual(answer["required"], ["answer"])

    def test_negative_decimal_quantities_are_exact(self):
        data = job()
        data["facts"][0]["text"] = "item 4711 -0.30 kg"
        data["facts"][1]["text"] = "item 08 + adjustment 0.1 kg"
        e = Evidence(data)
        e.perform(e.propose('{"read":[1,2]}'))
        e.perform(e.propose('{"sum":[1,2]}'))
        self.assertEqual(e.calculation["result"], "-0.20")


def thread(**changes):
    fields = dict(
        thread={"ephemeral": True, "id": "thread"},
        modelProvider="prytaneia",
        model="hestia-local",
        cwd="/work",
        instructionSources=[],
        approvalPolicy="never",
        sandbox={"type": "readOnly", "networkAccess": False},
    )
    return {"id": 2, "result": {**fields, **changes}}


def rpc(method, **params):
    return {"method": method, "params": {"threadId": "thread", **params}}


def initial():
    t = Turn(job())
    t.receive({"id": 1, "result": {"userAgent": f"prytaneia/{CODEX_VERSION} fixture"}})
    return t


def start_item(method, **change):
    item = dict(
        id="first",
        type="userMessage",
        content=[
            {"text": "Process the approved task.", "type": "text", "text_elements": []}
        ],
    )
    return rpc("item/" + method, turnId="turn", item={**item, **change})


def started():
    t = initial()
    t.receive(thread())
    t.receive({"id": 3, "result": {"turn": {"id": "turn", "status": "inProgress"}}})
    t.receive(rpc("turn/started", turn={"id": "turn", "status": "inProgress"}))
    t.receive(start_item("started"))
    t.receive(start_item("completed"))
    return t


def read_request(t):
    choice = t.provider({"start": True}, lambda *_: '{"read":[1,2]}')
    call = rpc(
        "item/tool/call",
        turnId="turn",
        callId=choice["id"],
        tool=choice["tool"],
        arguments=choice["args"],
    )
    call["id"] = 0
    return call


def read_back(t):
    call = read_request(t)
    (reply,) = t.receive(call)
    item = dict(
        type="dynamicToolCall",
        id=call["params"]["callId"],
        status="completed",
        tool="hestia_read",
        arguments={"refs": [1, 2]},
        **reply["result"],
    )
    t.receive(rpc("item/completed", turnId="turn", item=item))
    return {"call": item["id"], "receipt": reply["result"]["contentItems"][0]["text"]}


class Protocol(unittest.TestCase):
    def test_fail_closed_sandbox_profile_and_version(self):
        for change in (
            dict(thread={"ephemeral": False}),
            dict(approvalPolicy="on-request"),
            dict(modelProvider="other"),
            dict(model="fallback"),
            dict(cwd="/"),
            dict(instructionSources=["local"]),
            dict(sandbox={"type": "readOnly", "networkAccess": True}),
        ):
            self.assertRaises(ValueError, initial().receive, thread(**change))
        self.assertRaises(
            ValueError, Turn(job()).receive, {"id": 1, "result": {"userAgent": "old"}}
        )

    def test_notification_before_start_response_needs_both_identifiers(self):
        t = initial()
        t.receive(thread())
        event = rpc("turn/started", turn={"id": "turn", "status": "inProgress"})
        self.assertEqual(t.receive(event), [])
        self.assertFalse(t.ready or t.started or t.turn)
        with self.assertRaises(ValueError):
            t.provider({"start": True}, lambda *_: self.fail("ran without receipt"))
        self.assertEqual(
            t.receive({"id": 3, "result": {"turn": event["params"]["turn"]}}), []
        )
        self.assertTrue(t.started)
        self.assertFalse(t.ready)
        t.receive(start_item("started"))
        t.receive(start_item("completed"))
        self.assertTrue(t.ready)
        self.assertEqual(t.turn, "turn")
        read_back(t)
        self.assertRaises(ValueError, t.receive, event)

    def test_early_turn_announcement_never_authorizes_another_turn_or_command(self):
        stage = {"id": "turn", "status": "inProgress"}
        event = rpc("turn/started", turn=stage)
        self.assertRaises(ValueError, initial().receive, event)
        for bad in (
            dict(event, id=8),
            rpc("turn/started", threadId="different", turn=stage),
            rpc("turn/started", turn={**stage, "status": "completed"}),
            rpc("turn/started", turn={**stage, "error": {"message": "failed"}}),
            rpc("turn/started", turn={**stage, "id": True}),
            rpc("turn/started", turn={**stage, "id": ""}),
            {"method": "turn/started", "params": {"turn": stage}},
        ):
            t = initial()
            t.receive(thread())
            self.assertRaises(ValueError, t.receive, bad)
            self.assertFalse(t.ready)
            t = initial()
            t.receive(thread())
            t.receive({"id": 3, "result": {"turn": stage}})
            self.assertRaises(ValueError, t.receive, bad)
            self.assertFalse(t.ready)
        for frame in (
            event,
            rpc("item/tool/call", turnId="turn", arguments={"refs": [1]}),
            rpc("turn/completed", turn={**stage, "status": "completed"}),
            {"id": 4, "result": {"turn": stage}},
            {"id": 3, "result": {"turn": {**stage, "id": "other"}}},
            {"id": 3, "result": {"turn": {**stage, "status": "failed"}}},
            {"id": 3, "result": {"turn": {**stage, "error": {"message": "failed"}}}},
        ):
            t = initial()
            t.receive(thread())
            t.receive(event)
            self.assertRaises(ValueError, t.receive, frame)
            self.assertFalse(t.ready or t.started or t.turn)
            self.assertEqual(t.steps, [])

    def test_start_response_may_arrive_before_during_or_after_the_fixed_input(self):
        turn = dict(id="turn", status="inProgress")
        reply = {"id": 3, "result": {"turn": turn}}
        for pos in range(4):
            t = initial()
            t.receive(thread())
            start = [
                rpc("turn/started", turn=turn),
                start_item("started"),
                start_item("completed"),
            ]
            start.insert(pos, reply)
            for frame in start:
                self.assertFalse(t.ready)
                with self.assertRaises(ValueError):
                    t.provider(
                        {"start": True},
                        lambda *_: self.fail("ran without full handshake"),
                    )
                self.assertEqual(t.receive(frame), [])
            self.assertTrue(t.ready)
            read_back(t)
            self.assertRaises(ValueError, t.receive, start_item("completed"))

    def test_early_input_must_match_the_static_message_and_never_grants_access(self):
        turn = dict(id="turn", status="inProgress")
        for method, change in (
            ("started", {"id": ""}),
            ("started", {"type": "dynamicToolCall"}),
            (
                "started",
                {"content": [{"text": "change", "type": "text", "text_elements": []}]},
            ),
            ("completed", {"id": "other"}),
            ("completed", {"content": []}),
        ):
            t = initial()
            t.receive(thread())
            t.receive(rpc("turn/started", turn=turn))
            if method == "completed":
                t.receive(start_item("started"))
            self.assertRaises(ValueError, t.receive, start_item(method, **change))
            self.assertFalse(t.ready)
        for bad in (
            dict(start_item("started"), id=123),
            start_item("completed"),
            rpc(
                "item/started",
                turnId="other",
                item=start_item("started")["params"]["item"],
            ),
            rpc(
                "item/started",
                threadId="other",
                turnId="turn",
                item=start_item("started")["params"]["item"],
            ),
        ):
            t = initial()
            t.receive(thread())
            t.receive(rpc("turn/started", turn=turn))
            self.assertRaises(ValueError, t.receive, bad)
            self.assertFalse(t.ready)
        t = initial()
        t.receive(thread())
        t.receive(rpc("turn/started", turn=turn))
        t.receive(start_item("started"))
        self.assertRaises(ValueError, t.receive, start_item("started"))
        t.receive(start_item("completed"))
        self.assertRaises(
            ValueError,
            t.receive,
            {"id": 3, "result": {"turn": {**turn, "id": "other"}}},
        )
        self.assertFalse(t.ready)

    def test_wrong_tool_identity_args_and_replayed_callback(self):
        for change in (
            {"threadId": "other"},
            {"turnId": "wrong"},
            {"callId": "foreign"},
            {"tool": "shell"},
            {"namespace": "sibling"},
            {"arguments": {"refs": [2]}},
            {"arguments": {"refs": [True, 2]}},
            {"arguments": {"refs": [1, 2], "other": 0}},
        ):
            t = started()
            request = read_request(t)
            request["params"].update(change)
            self.assertRaises(ValueError, t.receive, request)
            self.assertFalse(t.evidence.seen)
        t = started()
        request = read_request(t)
        t.receive(request)
        self.assertRaises(ValueError, t.receive, request)

    def test_no_approval_or_early_completion(self):
        for frame in (
            {"method": "item/commandExecution/requestApproval", "id": 3},
            dict(rpc("other"), id=2),
            {"method": "error"},
            rpc("item/started", turnId="turn", item={"type": "commandExecution"}),
            rpc(
                "turn/completed",
                turn={"id": "turn", "status": "completed", "error": None},
            ),
        ):
            self.assertRaises(ValueError, started().receive, frame)

    def test_provider_must_echo_the_original_receipt(self):
        t = started()
        marker = read_back(t)
        for changed in (
            dict(marker, call="x"),
            dict(marker, receipt="x"),
            {"start": True},
        ):
            self.assertRaises(ValueError, t.provider, changed, lambda *_: self.fail())
        self.assertNotIn("0.85", str(marker))
        self.assertRaises(ValueError, t.provider, marker, lambda *_: '{"sum":[1,3]}')

    def test_only_correlated_completed_turn_releases_draft(self):
        t = started()
        choice = t.provider(read_back(t), lambda *_: '{"answer":"result"}')
        item = dict(type="agentMessage", id="msg_" + choice["id"], text=choice["id"])
        self.assertRaises(
            ValueError,
            t.receive,
            rpc("item/completed", turnId="turn", item=dict(item, text="untrusted")),
        )
        t.receive(rpc("item/completed", turnId="turn", item=item))
        done = dict(id="turn", status="completed", error=None, items=[item])
        for change in (
            dict(status="failed"),
            dict(status="interrupted"),
            dict(id="foreign"),
            dict(error={"message": "failure"}),
            dict(items=[]),
            dict(items=[dict(item, text="other")]),
        ):
            self.assertRaises(
                ValueError, t.receive, rpc("turn/completed", turn={**done, **change})
            )
            self.assertFalse(t.complete)
        t.receive(rpc("turn/completed", turn=done))
        self.assertTrue(t.complete)
        self.assertEqual(t.evidence.answer, "result")
        self.assertRaises(ValueError, t.receive, rpc("turn/completed", turn=done))

    def test_malformed_and_duplicate_events(self):
        for raw in (b"[]", b'{"id":1,"id":2}', b'{"result":{"host":1,"host":2}}', b"{"):
            self.assertRaises(ValueError, _object, raw)

    def test_dead_or_oversized_stdio_never_releases_partial_text(self):
        for oversized in (True, False):
            stream, writer = socket.socketpair()
            relay, partner = socket.socketpair()
            with stream, writer, relay, partner:
                proc = type("Proc", (), {"stdout": stream})
                if oversized:
                    writer.sendall(b"x" * 65537)
                writer.close()
                self.assertRaises(ValueError, next, frames(proc, relay, lambda: None))


class Admission(unittest.TestCase):
    def test_reject_unknown_binary_without_starting_it(self):
        with tempfile.TemporaryDirectory() as path, patch("subprocess.run") as run:
            file = Path(path) / "unknown"
            file.write_bytes(b"not codex")
            file.chmod(0o700)
            for wrong in (file, "codex", file.parent, file.with_name("missing")):
                self.assertRaises(ValueError, Runtime, wrong)
            run.assert_not_called()

    def test_invalid_commands_do_not_open_a_ledger(self):
        for flags in (
            "--harness codex",
            "--harness codex --model http --http-synthetic-only --served-model any",
            "--harness codex --model off --codex-bin /missing",
            "--harness codex --model glimmer --codex-bin /missing",
            "--codex-bin /missing",
            "--harness codex --model glimmer --http-synthetic-only --codex-bin /missing",
        ):
            args = ["office_web.py", "serve", "--data", "unused", *flags.split()]
            with patch.object(sys, "argv", args), redirect_stderr(StringIO()):
                with (
                    self.assertRaises(SystemExit) as error,
                    patch("office_web.Office") as office,
                ):
                    office_web.main()
                self.assertEqual(error.exception.code, 2)
                office.assert_not_called()

    def test_no_remote_model_even_with_valid_harness(self):
        for base in ("https://example.invalid/v1", "http://localhost:2/v1", BASE + "/"):
            with patch("office_codex.Runtime") as runtime:
                self.assertRaises(ValueError, CodexChat, base, "glimmer", "/binary")
                runtime.assert_not_called()
        engine = chat()
        engine.host = "example.invalid"
        self.assertFalse(engine.configured())
        self.assertRaises(Obsolete, engine.generate, job(), lambda: True)
        engine.runtime.session.assert_not_called()

    def test_revoked_job_never_launches(self):
        engine = chat()
        self.assertRaises(Obsolete, engine.generate, job(), lambda: False)
        engine.runtime.session.assert_not_called()

    def test_codex_has_a_separate_capability_identity(self):
        engine = chat()
        self.assertNotEqual(engine.name, GLIMMER.adapter)
        self.assertIn(engine.name, PROFILE_NAMES)
        self.assertIn(GLIMMER.adapter, PROFILE_NAMES)
        self.assertTrue(engine.configured())
        engine.name = GLIMMER.adapter
        self.assertFalse(engine.configured())


class OwnerSwitch(Fixture):
    def test_same_weights_new_harness_requires_owner_and_preserves_scope(self):
        self.publish()
        self.right("p:p1", "read")
        self.app.stop()
        self.app = Office(
            self.root,
            ProfileChat(BASE, "glimmer"),
            workers=0,
            clock=lambda: self.now[0],
        )
        task = self.app.watch(
            "p1", self.d, "keep this private", "latest", None, ["eta"], 60, 2, "first"
        )["task"]
        self.app.stop()
        engine = chat()
        self.app = Office(self.root, engine, workers=0, clock=lambda: self.now[0])
        self.assertEqual(self.app.watch_switches("p0"), [])
        (plan,) = self.app.watch_switches("p1")
        self.assertNotIn("keep this private", str(plan))
        self.assertEqual(plan["from_adapter"], GLIMMER.adapter)
        self.assertEqual(plan["to_adapter"], GLIMMER.codex_adapter)
        self.assertRaises(
            Rejected, self.app.switch_watch, "p0", task, plan["pin"], "no"
        )
        switched = self.app.switch_watch("p1", task, plan["pin"], "yes")
        self.assertEqual(
            switched, self.app.switch_watch("p1", task, plan["pin"], "yes")
        )
        self.assertEqual(self.app.report("p1", task)["state"], "closed")
        self.assertEqual(
            self.app.report("p1", switched["task"])["adapter"], GLIMMER.codex_adapter
        )
        engine.runtime.session.assert_not_called()

    def test_revocation_prevents_using_a_preview(self):
        self.publish()
        self.right("p:p1", "read")
        self.app.stop()
        self.app = Office(self.root, chat(), workers=0, clock=lambda: self.now[0])
        task = self.app.watch(
            "p1", self.d, "private", "latest", None, ["eta"], 60, 1, self.nonce()
        )["task"]
        self.app.stop()
        self.app = Office(
            self.root,
            ProfileChat(BASE, "glimmer"),
            workers=0,
            clock=lambda: self.now[0],
        )
        (plan,) = self.app.watch_switches("p1")
        self.right("p:p1", "read", active=False)
        self.assertRaises(
            Rejected, self.app.switch_watch, "p1", task, plan["pin"], self.nonce()
        )
        self.assertFalse(self.app.watch_switches("p1"))


if __name__ == "__main__":
    unittest.main()
