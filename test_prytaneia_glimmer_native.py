"""No model or real identity. Only the dedicated native lab profile may erase an echo."""

from base64 import b64encode
from copy import deepcopy
import json
import unittest

from office_codex_relay import events
from qa_glimmer_codex import _project
from qa_glimmer_native import annotations, consume, without_echo
from qa_glimmer_wire import ALIAS

READ = dict(id="call_one", tool="hestia_read", args=dict(refs=[1]))
ACK = dict(id="ACK")
NOTE = dict(
    type="reasoning",
    id="rs_1",
    summary=[],
    content=[dict(type="reasoning_text", text="test")],
)
META = dict(type="reasoning", id="rs_1", summary=[], content=["test"])


def frames(decision):
    result = []
    for kind, value in events(decision):
        data = deepcopy(value)
        if kind == "output_item.added":
            result.append(
                dict(
                    type="response.output_item.added",
                    item=dict(NOTE, content=[]),
                    output_index=0,
                )
            )
            result.append(
                dict(
                    type="response.output_item.done",
                    item=deepcopy(NOTE),
                    output_index=0,
                )
            )
        if "response" in data:
            data["response"].update(model=ALIAS)
        if kind == "output_item.done" and "tool" in decision:
            item = data["item"]
            result.append(
                dict(
                    type="response.function_call_arguments.delta",
                    item_id=item["id"],
                    delta=item["arguments"],
                    output_index=1,
                )
            )
        if kind == "completed":
            data["response"]["output"].insert(0, deepcopy(NOTE))
            data["response"]["usage"] = dict(
                input_tokens=901, output_tokens=54, total_tokens=955
            )
        result.append(dict(data, type="response." + kind, output_index=1))
    return result


def pack(items):
    return b64encode(
        b"".join(
            b"event: "
            + item["type"].encode()
            + b"\ndata: "
            + json.dumps(item).encode()
            + b"\n\n"
            for item in items
        )
    ).decode()


class NativeProbe(unittest.TestCase):
    def test_only_annotations_of_the_current_stream_may_be_consumed(self):
        for decision in (READ, ACK):
            ids = set(annotations(pack(frames(decision)), decision))
            self.assertEqual(ids, {"rs_1"})
            for bad in [
                dict(META, id="another"),
                dict(META, tool="hestia_read"),
                dict(META, content=[True]),
                dict(META, type="agentMessage"),
            ]:
                with self.assertRaises(ValueError):
                    consume(ids, bad)
            consume(ids, META)
            self.assertEqual(ids, set())
            with self.assertRaises(ValueError):
                consume(ids, META)

    def test_native_event_shape_and_decision_are_bound_before_any_action(self):
        items = frames(READ)
        for decision in (
            dict(READ, id="other"),
            dict(READ, args=dict(refs=[True])),
            ACK,
        ):
            with self.assertRaises(ValueError):
                annotations(pack(items), decision)
        for bad in [
            items[:-1],
            items + [items[-1]],
            items[:3] + items[1:],
            items[:2] + items[3:],
            items[:-1]
            + [dict(type="response.custom_tool_call_input.delta")]
            + items[-1:],
        ]:
            with self.assertRaises(ValueError):
                annotations(pack(bad), READ)
        for which in (2, -1):
            corrupt = deepcopy(items)
            if which == 2:
                corrupt[which]["item"]["id"] = "unverified"
            else:
                corrupt[which]["response"]["output"][0]["content"] = []
            with self.assertRaises(ValueError):
                annotations(pack(corrupt), READ)
        with self.assertRaises(ValueError):
            annotations(pack(frames(ACK)), dict(id="other"))
        with self.assertRaises(ValueError):
            annotations(
                b64encode(
                    b"event: response.failed\ndata: "
                    + json.dumps(items[0]).encode()
                    + b"\n\n"
                ).decode(),
                READ,
            )

    def test_completion_status_only_on_a_verified_read_and_matching_receipt(self):
        from qa_glimmer_native import _bind_receipt

        call = dict(
            type="function_call",
            name="hestia_read",
            arguments='{"refs": [1]}',
            call_id="call_one",
        )
        receipt = dict(type="function_call_output", call_id="call_one", output="marker")
        a, b = dict(call), dict(receipt)
        _bind_receipt(a, b, "call_one")
        completed, out = dict(call, status="completed"), dict(receipt)
        _bind_receipt(completed, out, "call_one")
        self.assertEqual((a, b), (completed, out))
        self.assertEqual(out["output"], "marker")
        for overrides in (
            dict(status="failed"),
            dict(status="in_progress"),
            dict(status=None),
            dict(status=True),
            dict(type="message"),
            dict(name="shell"),
            dict(arguments='{"refs":[true]}'),
            dict(call_id="other"),
        ):
            with self.assertRaises(ValueError):
                _bind_receipt(dict(call, **overrides), dict(receipt), "call_one")
        for overrides in (dict(type="message"), dict(call_id="other")):
            with self.assertRaises(ValueError):
                _bind_receipt(
                    dict(call, status="completed"),
                    dict(receipt, **overrides),
                    "call_one",
                )
        for status in ("failed", "incomplete", "in_progress", None):
            for envelope in (False, True):
                items = frames(READ)
                row = (
                    items[-1]["response"]["output"][-1]
                    if envelope
                    else items[-2]["item"]
                )
                self.assertEqual(row["type"], "function_call")
                row["status"] = status
                with self.assertRaises(ValueError):
                    annotations(pack(items), READ)

    def test_bind_and_drop_only_the_exact_in_memory_echo(self):
        history = [
            dict(
                type="function_call",
                name="hestia_read",
                arguments='{"refs":[1]}',
                call_id="call_one",
            ),
            dict(type="function_call_output", call_id="call_one", output="verified"),
        ]
        actual = dict(
            input=[dict(NOTE, encrypted_content=None), *history],
            reasoning=dict(effort="low"),
        )
        known = annotations(pack(frames(READ)), READ)
        clean = without_echo(actual, known)
        self.assertEqual(clean["input"], history)
        self.assertNotIn("rs_1", json.dumps(clean))
        with self.assertRaises(ValueError):
            _project(actual)
        _project(clean)
        for alt in [
            dict(NOTE, id="other"),
            dict(NOTE, content=[]),
            dict(NOTE, summary=["new"]),
            dict(NOTE, tool="read"),
            dict(NOTE, encrypted_content="x"),
        ]:
            with self.assertRaises(ValueError):
                without_echo(dict(input=[alt, *history]), known)
        for invalid in [
            [NOTE, NOTE, *history],
            [*history, NOTE],
            [NOTE, *reversed(history)],
        ]:
            with self.assertRaises(ValueError):
                without_echo(dict(input=invalid), known)
        with self.assertRaises(ValueError):
            without_echo(actual, {})

    def test_synthetic_capture_never_records_internal_content_in_the_receipt(self):
        from base64 import b64decode
        from io import BytesIO
        from unittest.mock import patch
        from qa_glimmer_pressure import tool_body
        from qa_glimmer_wire import request, RESPONSES, CHAT

        data = b64decode(pack(frames(READ)))
        body = tool_body(RESPONSES, "low", "test")
        with patch("qa_glimmer_wire.http.client.HTTPConnection") as conn:
            with self.assertRaises(ValueError):
                request(18511, CHAT, body, _capture=bytearray())
            with self.assertRaises(ValueError):
                request(18511, RESPONSES, body, _capture=bytearray(b"used"))
            with self.assertRaises(ValueError):
                request(18511, RESPONSES, body, cancel=True, _capture=bytearray())
            conn.assert_not_called()
            resp = conn.return_value.getresponse.return_value.__enter__.return_value
            resp.status = 200
            resp.getheader.return_value = "text/event-stream"
            resp.readline.side_effect = BytesIO(data).readline
            buf = bytearray()
            receipt, answer, tool = request(18511, RESPONSES, body, _capture=buf)
            self.assertEqual(buf, data)
            self.assertEqual(
                (receipt["state"], answer, tool["call_id"]),
                ("returned", "", READ["id"]),
            )
            self.assertNotIn("rs_1", json.dumps(receipt))
            self.assertNotIn("test", json.dumps(receipt))
            resp.readline.side_effect = BytesIO(
                (b":" + b"x" * 65000 + b"\n") * 5 + data
            ).readline
            buf = bytearray()
            receipt, answer, tool = request(18511, RESPONSES, body, _capture=buf)
            self.assertEqual((receipt["state"], answer, tool), ("unknown", None, None))
            self.assertLessEqual(len(buf), 262144)

    def test_a_modified_prompt_never_opens_a_tool_channel(self):
        from qa_glimmer_native import fixture_packet

        item = dict(
            role="user",
            type="message",
            content=[dict(type="input_text", text="a different question")],
        )
        with self.assertRaisesRegex(ValueError, "fixture drift"):
            fixture_packet(dict(input=[item] * 4, reasoning={"effort": "low"}))
        with self.assertRaises(ValueError):
            fixture_packet(
                dict(
                    input=[item] * 4,
                    reasoning={"effort": "low"},
                    tools=[dict(name="shell")],
                )
            )
