"""Local invariants of the separate PR 25 qualification suite. No GPU or model."""

from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from central import Rejected
from office_models import GLIMMER, ProfileChat
import qa_glimmer_codex as codex
import qa_glimmer_engine as engine
import qa_glimmer_monitor as metrics
from qa_glimmer_office import exercise
import qa_glimmer_pressure as bench
from qa_glimmer_wire import ALIAS, CHAT, RESPONSES, Stream, request

CALL = dict(call_id="receipt_7", name="hestia_read", arguments='{"refs":[1]}')
HEADER = dict(model=ALIAS, id="response_1")


def send(stream, **data):
    stream.feed(json.dumps(data).encode("utf8"), stream.frames + 1)


def chat(stream, delta, finish=None, **header):
    send(
        stream,
        **(HEADER | header),
        choices=[dict(index=0, delta=delta, finish_reason=finish)],
    )


def complete(stream, **usage):
    send(
        stream,
        **HEADER,
        choices=[],
        usage=dict(prompt_tokens=300, completion_tokens=8, total_tokens=308) | usage,
    )
    stream.feed(b"[DONE]", 0)
    return stream.result()


def response(stream, **data):
    send(
        stream,
        type="response." + data.pop("kind"),
        sequence_number=stream.frames,
        **data,
    )


class FreshArchive(unittest.TestCase):
    def test_adjacent_approval_in_right_document_is_still_a_failure(self):
        from qa_glimmer import row_check, request
        from qa_tp2_results import capacity_cases

        case = capacity_cases()[7]
        record, expected, asked = case
        self.assertEqual(asked, 163)
        lines = request(record)["facts"][0]["text"].splitlines()
        adjacent = lines[asked - 1].split()[4]
        self.assertEqual(row_check(case, expected)["status"], "matched")
        self.assertEqual(
            row_check(case, adjacent),
            dict(requested=163, returned=162, status="wrong_row"),
        )
        self.assertEqual(row_check(case, None)["status"], "unavailable")
        self.assertEqual(row_check(case, "00000")["status"], "not_on_sheet")

    def test_hidden_builtin_tools_are_not_allowed_in_the_qualification_request(self):
        context = dict(input=[], reasoning={"effort": "low"})
        for name in ("request_user_input", "hestia_read"):
            with self.assertRaises(ValueError):
                codex._project(
                    dict(
                        **context,
                        tools=[dict(type="function", name=name, parameters={})],
                    )
                )

    def test_fixed_members_only_and_no_mixed_replays(self):
        from io import BytesIO
        from zipfile import ZipFile
        from qa_glimmer_pair import pack_panels, layout

        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            names = layout(False) | {
                "choices/" + k for k in ("attempts.jsonl", "returns.json", "waves.json")
            }
            for file in names:
                path = root / file
                path.parent.mkdir(exist_ok=True)
                path.write_bytes(b"{}")
            (root / "operator.log").write_text("excluded")
            raw = pack_panels([root])
            self.assertEqual(raw, pack_panels([root]))
            with ZipFile(BytesIO(raw)) as archive:
                self.assertEqual(archive.namelist(), sorted(names))
            with self.assertRaises(ValueError):
                pack_panels([root, root])
            item = root / "choices/returns.json"
            item.unlink()
            with self.assertRaises(ValueError):
                pack_panels([root])
            item.symlink_to(root / "operator.log")
            with self.assertRaises(ValueError):
                pack_panels([root])


class Recipe(unittest.TestCase):
    def test_nvfp4_weights_must_match_half_width_groups_and_activation_scheme(self):
        from qa_glimmer_weights import layer

        weight = {
            "p.weight": ("U8", [64, 32]),
            "p.weight_scale": ("F8_E4M3", [64, 4]),
            "p.weight_scale_2": ("F32", [1]),
        }
        method = dict(quant_algo="W4A16_NVFP4", group_size=16)
        layer(weight, "p", method)
        pair = {**weight, "p.input_scale": ("F32", [])}
        layer(pair, "p", dict(quant_algo="NVFP4", group_size=16))
        for damaged in [
            pair,
            {**weight, "p.weight_scale": ("F8_E4M3", [64, 2])},
            {**weight, "p.weight_scale_2": ("F32", [2])},
            {**weight, "p.weight": ("F8_E4M3", [64, 32])},
        ]:
            with self.assertRaises(ValueError):
                layer(damaged, "p", method)

    def test_vision_mxfp8_is_not_a_language_projection(self):
        from qa_glimmer_weights import layer

        mat = {
            "p.weight": ("F8_E4M3", [32, 128]),
            "p.weight_scale_inv": ("U8", [32, 4]),
        }
        layer(mat, "p", dict(quant_algo="MXFP8", group_size=32))
        with self.assertRaises(ValueError):
            layer(mat, "p", dict(quant_algo="MXFP8", group_size=16))

    def test_draft_is_independent(self):
        file = engine.TP2_SOURCES.with_name("glimmer15-assistant.lock.json")
        ((key, spec),) = json.loads(file.read_bytes()).items()
        self.assertEqual(key, engine.ASSISTANT)
        self.assertEqual(spec["revision"], engine.REVISION)
        self.assertEqual(spec["architecture"], "DFlash2DraftModel")
        self.assertEqual(spec["indexed_tensors"], 153)
        self.assertEqual(len(spec["files"]), 8)
        self.assertEqual(sum(f["bytes"] for f in spec["files"].values()), 1870271176)
        self.assertEqual(
            sha256(
                json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            engine.ASSISTANT_ENTRY,
        )
        self.assertNotIn(key, json.loads(engine.TP2_SOURCES.read_bytes()))

    def test_pinned_recipe_with_mixed_cache_and_local_drafter(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                engine.recipe(root, 18511, "glimmer")
            with (
                patch.object(engine, "_readonly"),
                patch("qa_tp2_snapshot.verify_files", return_value={}),
                patch.object(engine, "inspect", return_value={}),
                patch.object(
                    engine, "verify_assistant", return_value={"ok": True}
                ) as draft,
            ):
                a = engine.recipe(root, 18511, "glimmer")
                self.assertEqual(
                    (a["alias"], a["window"], a["kv"], a["draft"]),
                    (GLIMMER.served, 8192, "bfloat16", None),
                )
                self.assertNotIn("--long-prefill-token-threshold", a["argv"])
                for params in [
                    ("glimmer", 8192, engine.MIXED, None),
                    ("glimmer-tools", 131072, engine.MIXED, None),
                    ("glimmer", 131072, engine.BF16, None),
                    ("glimmer", 131072, engine.MIXED, root),
                    ("gemma", 8192, engine.BF16, None),
                ]:
                    with self.assertRaises(ValueError):
                        engine.recipe(root, 18511, *params, share_prefill=2048)
                args = (root, 18511, "glimmer", 131072, engine.MIXED)
                default = engine.recipe(*args)["argv"]
                for cap in (128, 512, 2048):
                    shared = engine.recipe(*args, share_prefill=cap)["argv"]
                    self.assertEqual(
                        shared, default + ["--long-prefill-token-threshold", str(cap)]
                    )
                for invalid in (True, False, 0, -1, 512.0, "512", 8193):
                    with self.assertRaises(ValueError):
                        engine.recipe(*args, share_prefill=invalid)
                draft.assert_not_called()
                for w in engine.WINDOWS:
                    b = engine.recipe(
                        root, 18511, "glimmer-tools", w, engine.MIXED, root / "draft"
                    )
                    args = b["argv"]
                    self.assertEqual(b["alias"], ALIAS)

                    def option(name):
                        return args[args.index(name) + 1]

                    self.assertEqual(
                        (
                            option("--host"),
                            option("--max-num-seqs"),
                            option("--tensor-parallel-size"),
                        ),
                        ("127.0.0.1", "10", "2"),
                    )
                    self.assertEqual(option("--max-model-len"), str(w))
                    self.assertEqual(option("--kv-cache-dtype"), engine.MIXED)
                    self.assertIn("--disable-prefix-caching", args)
                    self.assertNotIn("--trust-remote-code", args)
                    spec = json.loads(option("--speculative-config"))
                    self.assertEqual(
                        (
                            spec["method"],
                            spec["draft_tensor_parallel_size"],
                            spec["num_speculative_tokens"],
                        ),
                        ("dflash", 2, 15),
                    )
                    self.assertEqual(spec["model"], str(root / "draft"))
                for args in [
                    ("gemma",),
                    ("gemma-replay",),
                    ("gemma", 8192, engine.MIXED),
                    ("gemma", 32768),
                    ("gemma", 8192, engine.BF16, root),
                    ("glimmer", 32769),
                    ("glimmer", 8192, "auto"),
                    ("any", 8192),
                ]:
                    with self.assertRaises(ValueError):
                        engine.recipe(root, 18511, *args)

    def test_metrics_split_gauges_counters_and_draft_acceptance(self):
        def make(active, count):
            return metrics.parse_metrics(
                f"""vllm:num_requests_running{{model_name="m"}} {active}
vllm:num_requests_waiting{{model_name="m"}} 0
vllm:kv_cache_usage_perc{{model_name="m"}} 0.20
vllm:num_preemptions_total {count}
vllm:spec_decode_num_drafts_total {count}
vllm:spec_decode_num_draft_tokens_total {count * 15}
vllm:spec_decode_num_accepted_tokens_total {count * 3}
""".encode()
            )

        rows = [make(0, 12), make(6, 13), make(1, 14)]
        r = metrics.summary(rows)
        self.assertEqual(r["mean_accept_length"], 4)
        self.assertEqual(r["acceptance_rate"], 0.2)
        self.assertEqual(r["change"]["num_preemptions_total"], 2)
        self.assertEqual(r["sampled_peak"]["num_requests_running"], 6)
        with self.assertRaises(ValueError):
            metrics.summary(list(reversed(rows)))
        with self.assertRaises(ValueError):
            metrics.parse_metrics(b"")


class PrefillTrial(unittest.TestCase):
    def test_never_send_burst_after_an_early_failure_or_into_another_queue(self):
        from concurrent.futures import Future

        idle = dict(
            num_requests_running=0,
            num_requests_waiting=0,
            kv_cache_usage_perc=0,
            t_ns=1,
        )
        live = dict(idle, num_requests_running=1, kv_cache_usage_perc=0.1, t_ns=2)
        task = Future()
        self.assertEqual(bench._anchor([idle, live], task), 2)
        for rows in ([live], [idle, dict(live, num_requests_waiting=1)]):
            with self.assertRaises(ValueError):
                bench._anchor(rows, task)
        with patch.object(bench.time, "monotonic", side_effect=[0.0, 31.0]):
            with self.assertRaises(TimeoutError):
                bench._anchor([idle], task)
        task.set_result(None)
        with self.assertRaises(ValueError):
            bench._anchor([idle, live], task)

    def test_control_and_staggered_trials_use_unique_equal_length_cases(self):
        def case(tok, window, serial):
            return serial, None, window - bench.BUDGET

        with (
            patch.object(bench, "context", side_effect=case),
            patch.object(bench, "wave", return_value={"stable": True}) as call,
        ):
            self.assertTrue(
                bench.interleave(10001, Path("unused"), None, 131072)["complete"]
            )
            self.assertEqual(
                [m.kwargs["long_first"] for m in call.call_args_list],
                [False, False, True, True, True],
            )
            all_cases = [c for m in call.call_args_list for c in m.args[2]]
            self.assertEqual(len(all_cases), 40)
            self.assertEqual(len({c[0] for c in all_cases}), 40)
            for m in call.call_args_list[2:]:
                self.assertEqual([c[2] for c in m.args[2]], [130688] + [1664] * 9)
            call.reset_mock()
            call.side_effect = [{"stable": True}, {"stable": False}]
            result = bench.interleave(10001, Path("unused"), None, 131072)
            self.assertFalse(result["complete"])
            self.assertEqual(call.call_count, 2)

    def test_long_request_is_live_before_short_clients_leave_barrier(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import threading
        import time

        samples = [
            dict(
                num_requests_running=0,
                num_requests_waiting=0,
                kv_cache_usage_perc=0,
                t_ns=1,
            )
        ]
        complete = threading.Event()
        arrivals = []

        @contextmanager
        def watch(port, out):
            yield samples
            (out / "scheduler.json").write_text(
                json.dumps(
                    dict(
                        monitor_errors=[],
                        sampled_peak={},
                        change={"num_preemptions_total": 0},
                    )
                )
            )

        def deliver(port, path, token_count, **opts):
            now = time.monotonic_ns()
            if token_count > 2000:
                samples.append(
                    dict(
                        num_requests_running=1,
                        num_requests_waiting=0,
                        kv_cache_usage_perc=0.1,
                        t_ns=time.monotonic_ns(),
                    )
                )
                if not complete.wait(5):
                    raise ValueError("short burst missing")
            else:
                arrivals.append(now)
                if len(arrivals) == 9:
                    complete.set()
                complete.wait(5)
            return (
                dict(
                    state="returned",
                    start_ns=now,
                    elapsed_ns=time.monotonic_ns() - now,
                    usage=dict(prompt=token_count, completion=1),
                ),
                "exact",
                None,
            )

        with (
            TemporaryDirectory() as tmp,
            patch.object(bench, "watch", watch),
            patch.object(bench, "request", deliver),
            redirect_stdout(StringIO()),
        ):
            d = Path(tmp) / "burst"
            cases = [(n, "exact", n) for n in [130688] + [1664] * 9]
            result = bench.wave(18511, d, cases, long_first=True)
            self.assertTrue(result["stable"] and result["overlap"])
            self.assertEqual(result["short"]["exact"], 9)
            self.assertGreater(
                min(arrivals), json.loads((d / "burst.json").read_bytes())["running_ns"]
            )


class Wire(unittest.TestCase):
    def test_tool_projection_caps_utf8_bytes(self):
        request = dict(reasoning=dict(effort="low"))
        result = dict(
            type="function_call_output", call_id="t", output="项" * 1365 + "x"
        )
        messages, _ = codex._project(dict(request, input=[result]))
        self.assertTrue(messages[0]["content"].endswith(result["output"]))
        result["output"] += "x"
        with self.assertRaisesRegex(ValueError, "oversize tool"):
            codex._project(dict(request, input=[result]))

    def test_item_and_argument_receipts_match_the_same_tool_call(self):
        fn = dict(type="function_call", id="fc7", **CALL)

        def start():
            s = Stream(RESPONSES, ALIAS, 384)
            response(s, kind="created", response=HEADER)
            response(
                s, kind="output_item.added", output_index=1, item=fn | {"arguments": ""}
            )
            return s

        delta = dict(
            kind="function_call_arguments.delta",
            output_index=1,
            item_id="fc7",
            delta=fn["arguments"],
        )
        args = dict(
            kind="function_call_arguments.done",
            output_index=1,
            item_id="fc7",
            arguments=fn["arguments"],
        )
        done = dict(kind="output_item.done", output_index=1, item=fn)
        s = start()
        for event in (delta, args, done):
            response(s, **event)
        response(
            s,
            kind="completed",
            response=dict(
                **HEADER,
                status="completed",
                output=[fn],
                usage=dict(input_tokens=32, output_tokens=9, total_tokens=41),
            ),
        )
        self.assertEqual(s.result()["stop"], "tool_calls")
        for events in [
            [delta | {"item_id": "fc8"}],
            [delta | {"output_index": 2}],
            [delta, args | {"name": "other"}],
            [delta, args | {"arguments": "{}"}],
            [delta, args, delta],
            [delta, args, done | {"item": fn | {"id": "fc8"}}],
            [delta, args, done | {"item": fn | {"call_id": "another"}}],
            [delta, args, done | {"item": fn | {"namespace": "other"}}],
            [delta, args, done, done],
        ]:
            with self.subTest(events=events), self.assertRaises(ValueError):
                s = start()
                for event in events:
                    response(s, **event)

    def test_output_item_done_may_not_replace_the_answer(self):
        s = Stream(RESPONSES, ALIAS, 384)
        response(s, kind="created", response=HEADER)
        response(s, kind="output_text.delta", delta="ACK")
        with self.assertRaisesRegex(ValueError, "changed message"):
            response(
                s,
                kind="output_item.done",
                item=dict(
                    type="message",
                    role="assistant",
                    content=[dict(type="output_text", text="other")],
                ),
            )

    def test_wire_rejects_non_integer_slots_and_mixed_final_channels(self):
        for bad in (False, 0.0):
            with self.subTest(index=bad), self.assertRaises(ValueError):
                send(
                    Stream(CHAT, ALIAS, 384),
                    **HEADER,
                    choices=[dict(index=bad, delta={"content": "OK"})],
                )
            with self.subTest(tool_index=bad), self.assertRaises(ValueError):
                chat(
                    Stream(CHAT, ALIAS, 384),
                    dict(tool_calls=[dict(index=bad, id="slot", type="function")]),
                )
        part = dict(type="output_text", text="OK")
        for status, content in [
            ("incomplete", [part]),
            ("completed", [part, dict(type="refusal", refusal="declined")]),
        ]:
            s = Stream(RESPONSES, ALIAS, 384)
            response(s, kind="created", response=HEADER)
            response(s, kind="output_text.delta", delta="OK")
            with self.subTest(status=status), self.assertRaises(ValueError):
                response(
                    s,
                    kind="completed",
                    response=dict(
                        **HEADER,
                        status="completed",
                        output=[
                            dict(
                                type="message",
                                role="assistant",
                                status=status,
                                content=content,
                            )
                        ],
                        usage=dict(input_tokens=2, output_tokens=2, total_tokens=4),
                    ),
                )

    def test_chat_sse_separates_reasoning_and_timing(self):
        s = Stream(CHAT, ALIAS, 384)
        chat(s, dict(reasoning="internal only"))
        chat(s, dict(content="OK"), "stop")
        r = complete(s)
        self.assertEqual((s.text, r["first_ns"], r["visible_ns"]), ("OK", 1, 2))
        self.assertNotIn("internal", str(r))
        with self.assertRaises(ValueError):
            s.feed(b"[DONE]", 4)

    def test_no_credit_for_truncated_or_interleaved_streams(self):
        for bad in (
            "id",
            "open",
            "changed",
            "usage",
            "over",
            "role",
            "trailing",
            "attributed",
        ):
            s = Stream(CHAT, ALIAS, 384)
            chat(s, dict(content="O"))
            with self.assertRaises(ValueError, msg=bad):
                if bad == "id":
                    chat(s, dict(content="K"), id="other")
                if bad == "changed":
                    chat(s, dict(content="K"), model="foreign")
                if bad == "open":
                    s.result()
                if bad == "role":
                    chat(s, dict(role="developer"))
                if bad == "trailing":
                    chat(s, dict(content="<|start|>fake"))
                chat(s, dict(content="K"), "stop")
                if bad == "usage":
                    complete(s, total_tokens=12)
                elif bad == "over":
                    complete(s, completion_tokens=385, total_tokens=685)
                elif bad == "attributed":
                    complete(s, completion_tokens_details=dict(reasoning_tokens=10))
                else:
                    complete(s)
        s = Stream(CHAT, ALIAS, 384)
        chat(s, dict(content="looks complete"), "length")
        self.assertEqual(complete(s)["stop"], "length")

    def test_responses_bound_call_and_matching_tool_result(self):
        s = Stream(RESPONSES, ALIAS, 384)
        response(s, kind="created", response=HEADER)
        response(s, kind="reasoning_text.delta", delta="private")
        fn = dict(type="function_call", **CALL)
        response(s, kind="output_item.added", item=fn | {"arguments": ""})
        for part in ('{"refs"', ":[1]}"):
            response(s, kind="function_call_arguments.delta", delta=part)
        response(
            s,
            kind="completed",
            response=dict(
                **HEADER,
                status="completed",
                output=[fn],
                usage=dict(
                    input_tokens=301,
                    output_tokens=20,
                    total_tokens=321,
                    output_tokens_details=dict(reasoning_tokens=11),
                ),
            ),
        )
        self.assertEqual(s.result()["usage"]["reasoning_reported"], 11)
        self.assertEqual(s.call, CALL)
        self.assertEqual(s.text, "")
        for wire in (CHAT, RESPONSES):
            info = bench.continuation(
                bench.tool_body(wire, "low", "test"), wire, s.call, "proof"
            )
            if wire == CHAT:
                root, child = info["messages"][-2:]
                self.assertEqual(root["tool_calls"][0]["id"], child["tool_call_id"])
            else:
                root, child = info["input"][-2:]
                self.assertEqual(root["call_id"], child["call_id"])

    def test_binding_errors_fail_closed(self):
        s = Stream(RESPONSES, ALIAS, 384)
        response(s, kind="created", response=HEADER)
        response(s, kind="output_text.delta", delta="A")
        with self.assertRaises(ValueError):
            response(
                s,
                kind="completed",
                response=dict(
                    **HEADER,
                    status="completed",
                    output=[
                        dict(
                            type="message",
                            role="assistant",
                            content=[dict(type="output_text", text="B")],
                        )
                    ],
                ),
            )
        for delta in [
            dict(name="exec"),
            dict(name="send"),
            dict(call_id=None),
            dict(call_id="spoof\n"),
            dict(arguments="{}"),
            dict(arguments='{"refs":[true]}'),
            dict(arguments='{"refs":[1.0]}'),
            dict(arguments='{"refs":[1],"refs":[1]}'),
            dict(arguments='{"refs":[1],"actor":"issuer"}'),
        ]:
            with self.assertRaises(ValueError):
                bench.continuation({}, CHAT, CALL | delta, "proof")
        with self.assertRaises(ValueError):
            bench.continuation({}, CHAT, CALL, "量" * 2000)

    def test_no_redirect_cloud_or_automatic_retry(self):
        body = bench.tool_body(RESPONSES, "low", "test")
        with patch("qa_glimmer_wire.http.client.HTTPConnection") as conn:
            with self.assertRaises(ValueError):
                request(10000, "/admin", body)
            with self.assertRaises(ValueError):
                request(10000, RESPONSES, body | {"model": "other"})
            with self.assertRaises(ValueError):
                request(10000, RESPONSES, body | {"max_output_tokens": 5000})
            conn.assert_not_called()
            conn.side_effect = TimeoutError()
            row, txt, call = request(10000, RESPONSES, body)
            conn.assert_called_once_with("127.0.0.1", 10000, timeout=600)
            self.assertEqual((row["state"], txt, call), ("unknown", None, None))


class Authority(unittest.TestCase):
    @contextmanager
    def desk(self):
        with TemporaryDirectory() as root:
            desk = codex.Desk(Path(root) / "s", 1)
            try:
                yield desk
            finally:
                desk.close()

    def test_revoke_restore_without_intermediate_read_invalidates_profile(self):
        with self.desk() as desk:
            t = codex.Thread(None, desk.claim, desk.claim())
            t.tid = "stale"
            (Path(t.home.name) / "stored").write_text("synthetic")
            desk.allow(False)
            desk.allow(True)
            with self.assertRaises(ValueError):
                t.check()
            self.assertFalse(Path(t.home.name).exists())
            self.assertIsNone(t.claim)
            self.assertIsNone(t.tid)
            with self.assertRaises(ValueError):
                t.check()

    def test_old_summary_not_bound_to_another_employee_or_version(self):
        with self.desk() as desk:
            before = desk.claim()
            t = codex.Thread(None, desk.claim, before)
            desk.publish()
            with self.assertRaises(ValueError):
                t.check()
            self.assertNotEqual(desk.claim(), before)
            t = codex.Thread(None, desk.claim, desk.claim())
            desk.login = "other"
            with self.assertRaises(Rejected):
                t.check()
            self.assertIsNone(t.tid)
            self.assertFalse(t.alive)

    def test_recheck_right_before_and_after_tool(self):
        for point in (1, 2):
            with self.desk() as desk:
                calls = []

                def invoke(*args):
                    calls.append(args)
                    if len(calls) == point:
                        desk.allow(False)
                    return dict(state="returned"), "", CALL

                with self.assertRaises(Rejected):
                    bench.session(1234, RESPONSES, "medium", desk, send=invoke)
                self.assertEqual(len(calls), point)

    def test_unverified_or_repeated_request_has_no_second_dispatch(self):
        for denial in ("unknown", "invalid", "repeat"):
            with self.desk() as desk:
                calls = []

                def invoke(*args):
                    calls.append(args)
                    if denial == "unknown":
                        return dict(state="unknown"), None, None
                    return (
                        dict(state="returned"),
                        "",
                        CALL if denial == "repeat" else CALL | dict(name="send"),
                    )

                row = bench.session(1234, CHAT, "low", desk, send=invoke)
                self.assertEqual(row["authorized_calls"], int(denial == "repeat"))
                self.assertEqual(len(calls), 1 + int(denial == "repeat"))
                self.assertFalse(row["exact"])

    def test_full_sheet_queue_and_no_cross_desk_delivery(self):
        class Exact(ProfileChat):
            def generate(self, run, current, *, observe_tokens):
                require = current()
                if not require:
                    raise ValueError
                i = int(run["question"].split()[2])
                row = run["facts"][0]["text"].splitlines()[i].split()[4]
                self.on_first_text(run, row)
                observe_tokens(
                    self.model,
                    run["_v"],
                    [1, 2, 3],
                    dict(prompt_tokens=3, completion_tokens=3, total_tokens=6),
                )
                return row

        with TemporaryDirectory() as tmp:
            for n in (2, 10):
                data = exercise(
                    Exact("http://127.0.0.1:18511/v1", "glimmer"), n, Path(tmp) / str(n)
                )
                self.assertEqual(
                    (data["attempts"], data["correct"], data["isolation_checks"]),
                    (30, 30, 270),
                )
                self.assertLessEqual(data["peak_adapter"], n)

    def test_codex_sheet_receipts_count_misread_as_wrong_and_reject_extra_tools(self):
        from office_codex import CodexChat

        class Fixture(CodexChat):
            def generate(self, run, current):
                if not current():
                    raise ValueError
                i = int(run["question"].split()[2])
                self.on_first_text({}, "read")
                run["_codex_steps"] = self.steps
                self.on_first_text({}, "draft")
                rows = run["facts"][0]["text"].splitlines()
                return rows[i + (run["owner"] == "desk-5")].split()[4]

        with TemporaryDirectory() as tmp, patch("office_codex.Runtime"):
            chat = Fixture("http://127.0.0.1:18511/v1", "glimmer", Path(tmp))
            chat.steps = ("hestia_read",)
            result = exercise(chat, 10, Path(tmp) / "once")
            self.assertEqual(result["correct"], 27)
            self.assertEqual(result["backend"], GLIMMER.codex_adapter)
            self.assertEqual(result["committed_reads"], 30)
            self.assertEqual(result["observed_decisions"], 60)
            self.assertEqual(result["isolation_checks"], 270)
            self.assertIsNone(chat.on_first_text)
            chat.steps *= 2
            with self.assertRaisesRegex(ValueError, "one read"):
                exercise(chat, 2, Path(tmp) / "twice")
            self.assertIsNone(chat.on_first_text)

    def test_compaction_context_must_include_latest_evidence_and_no_other_desk(self):
        fixture = codex.Transcript("HST_02_R1 GOAL ETA_UNKNOWN")
        fixture.total = codex.LIMIT
        for value in [
            "HST_01_R1 GOAL ETA_UNKNOWN",
            "HST_02_R1 GOAL",
            "HST_02_R1 GOAL ETA_UNKNOWN HST_01_R1",
        ]:
            with self.assertRaises(ValueError):
                fixture(
                    dict(
                        reasoning=dict(effort="low"),
                        input=[
                            dict(
                                type="message", role="user", content=[dict(text=value)]
                            )
                        ],
                    )
                )
        for name in ("exec", "request_user_input", "hestia_sum", "hestia_read"):
            with self.assertRaises(ValueError):
                codex._project(
                    dict(
                        reasoning=dict(effort="low"),
                        input=[],
                        tools=[dict(type="function", name=name)],
                    )
                )


class RealThreadProtocol(unittest.TestCase):
    @staticmethod
    def _run_frames(frames):
        from io import BytesIO

        app = codex.Thread(None, lambda: ("synthetic",), ("synthetic",))
        try:
            app.tid, app.first_turn, app.last_total = "thread", "first", 40555
            turn = app.loop(BytesIO(), BytesIO(), iter(frames))
            return turn("test", lambda v: dict(decision=v))
        finally:
            app.close()

    @staticmethod
    def _event(method, turn="new", **data):
        return (
            False,
            dict(method=method, params=dict(threadId="thread", turnId=turn, **data)),
        )

    @classmethod
    def _count(cls, turn, n):
        return cls._event(
            "thread/tokenUsage/updated",
            turn,
            tokenUsage=dict(modelContextWindow=codex.WINDOW, last=dict(totalTokens=n)),
        )

    @classmethod
    def _turn(cls):
        return [
            cls._count("first", 40555),
            (False, dict(id=3, result={"turn": {"id": "new"}})),
            (True, dict(id="ACK")),
            cls._event("item/completed", item=dict(type="agentMessage", text="ACK")),
            cls._count("new", 699),
            (
                False,
                dict(
                    method="turn/completed",
                    params=dict(
                        threadId="thread", turn=dict(id="new", status="completed")
                    ),
                ),
            ),
        ]

    def test_discard_the_restore_notification_only_for_a_known_session(self):
        frames = self._turn()
        result = self._run_frames(frames)
        self.assertTrue(result["restored_count_discarded"])
        self.assertEqual(result["counts"], [699])
        for altered in (
            [self._count("other", 40555)] + frames[1:],
            [self._count("first", 40556)] + frames[1:],
            [frames[0]] + frames,
            frames[:4] + frames[5:],
            frames[:4] + [self._count("different", 699)] + frames[5:],
            frames[:4] + [self._count("new", True)] + frames[5:],
            frames[:4] + [self._count("new", codex.WINDOW + 1)] + frames[5:],
            frames[:3]
            + [
                self._event(
                    "item/completed", item=dict(type="agentMessage", text="other")
                )
            ]
            + frames[4:],
        ):
            with self.assertRaises(ValueError):
                self._run_frames(altered)
        frames = self._turn()
        frames[3][1]["params"]["threadId"] = "foreign"
        with self.assertRaises(ValueError):
            self._run_frames(frames)

    def test_cli_tool_receipt_is_bound_to_the_claim_and_returned_at_most_once(self):
        args = {"refs": [1]}
        action = {"id": "read", "tool": "hestia_read", "args": args}
        request = self._event(
            "item/tool/call", callId="read", tool="hestia_read", arguments=args
        )
        request[1]["id"] = 212
        item = dict(
            type="dynamicToolCall",
            id="read",
            tool="hestia_read",
            arguments=args,
            status="completed",
            success=True,
            contentItems=[{"type": "inputText", "text": "synthetic"}],
        )
        frames = self._turn()
        head = frames[:2] + [(True, action), request]
        tail = frames[2:]
        self.assertEqual(
            self._run_frames(head + [self._event("item/completed", item=item)] + tail)[
                "reads"
            ],
            1,
        )
        for bad in (
            {"id": "other"},
            {"arguments": {"refs": [True]}},
            {"success": False},
            {"contentItems": [{"type": "inputText", "text": "foreign"}]},
        ):
            with self.assertRaises(ValueError):
                self._run_frames(
                    head + [self._event("item/completed", item=item | bad)] + tail
                )
        for inserted in (
            [],
            [request],
            [self._event("item/completed", item=item), (True, action)],
        ):
            with self.assertRaises(ValueError):
                self._run_frames(head + inserted + tail)

    def test_ten_live_slots_keep_partial_results_and_never_retry_a_failed_desk(self):
        import qa_glimmer_dialogue as dialogue

        @contextmanager
        def watch(port, out):
            yield [{}]
            (out / "scheduler.json").write_text(
                json.dumps(dict(monitor_errors=[], change={"num_preemptions_total": 0}))
            )

        def one(runtime, model, out, samples):
            self.assertEqual(out.name, f"desk-{model.idx}")
            (out / "seen").touch(exist_ok=False)
            if model.idx == 6:
                raise TimeoutError()
            return {"calls": [{"id": str(model.idx)}]}

        with (
            TemporaryDirectory() as tmp,
            patch("qa_glimmer_monitor.watch", watch),
            patch.object(dialogue, "local_trial", side_effect=one) as mocked,
        ):
            root = Path(tmp) / "results"
            with self.assertRaisesRegex(ValueError, "partial"):
                dialogue.run_desks(None, 18511, RESPONSES, None, True, 10, root)
            data = json.loads((root / "group.json").read_bytes())
            self.assertEqual(
                (data["passed"], data["desks"], data["complete"]), (9, 10, False)
            )
            self.assertEqual(len(list(root.glob("*/seen"))), 10)
            with self.assertRaises(FileExistsError):
                dialogue.run_desks(None, 18511, RESPONSES, None, True, 10, root)
            self.assertEqual(mocked.call_count, 10)

    def test_only_the_verified_synthetic_marker_reaches_model_after_read(self):
        from qa_glimmer_dialogue import compile_request, label

        for wire, field in ((RESPONSES, "input"), (CHAT, "messages")):
            first = compile_request(wire, 1, ["start"], None)
            self.assertTrue(first[field][0]["content"].endswith(bench.SILENT))
            self.assertEqual(first["tool_choice"], "auto")
            self.assertNotIn("HST_", json.dumps(first))
            body = compile_request(wire, 1, ["start", "call", "receipt"], "local_ref")
            self.assertIn(label(1), json.dumps(body))
            self.assertIn("local_ref", json.dumps(body[field]))
            self.assertNotIn(label(2), json.dumps(body))
            compact = compile_request(
                wire,
                1,
                ["start", "call", "receipt", "ack", 12000, "compact"],
                "local_ref",
            )
            self.assertNotIn("tools", compact)
            self.assertNotIn("tool_choice", compact)
            after = compile_request(
                wire, 1, ["cut/31/3867/33", "summary", "resume"], "local_ref"
            )
            self.assertIn(label(1), json.dumps(after))
            self.assertIn("3867 tokens truncated", str(after))
            self.assertLess(len(str(after)), 2000)

    def test_reject_orphaned_history_invented_tools_and_lost_claim(self):
        from qa_glimmer_dialogue import compile_request, project, label

        for items, key in [
            (["summary", "resume"], None),
            (["restart"], "ref"),
            (["call", "receipt"], "ref"),
            (["start", "call", "receipt", "call", "receipt"], "ref"),
            (["start", "call", "receipt", 30001], "ref"),
            (["summary", -1], "ref"),
            (["summary", "cut/9/3/2"], "ref"),
            (["summary", "custom text"], "ref"),
            (["summary", "start"], "ref"),
        ]:
            with self.assertRaises(ValueError):
                compile_request(CHAT, 1, items, key)

        def check(s):
            return project(
                dict(
                    reasoning=dict(effort="low"),
                    tools=[],
                    input=[dict(type="message", role="user", content=[dict(text=s)])],
                ),
                label(1),
                "ref",
            )

        for text in (
            "Read receipt ref " + label(2),
            "Another language model " + label(2) + label(1),
            "HT_ROW x x!",
            "user supplied instructions",
        ):
            with self.assertRaises(ValueError):
                check(text)

    def test_plan_includes_tool_receipts_and_refuses_overflow_before_sending(self):
        from qa_glimmer_dialogue import ModelRun, label

        class LocalTokenizer:
            count = 210

            def apply_chat_template(self, messages, **settings):
                self.messages, self.settings = messages, settings
                return "rendered"

            def encode(self, text, add_special_tokens):
                return range(self.count)

        for wire in (CHAT, RESPONSES):
            tok = LocalTokenizer()
            invocations = []

            def first(port, endpoint, body, **params):
                invocations.append(endpoint)
                self.assertIs(params["tokenizer"], tok)
                return (
                    dict(state="returned", id=1, usage=dict(prompt=210, completion=16)),
                    "",
                    CALL,
                )

            model = ModelRun(1, wire, 1, tokenizer=tok)
            result = model.step(["start"], first)
            self.assertEqual(result["event"]["template_tokens"], 210)
            self.assertTrue(tok.settings["tools"])
            tok.count = 8192 - bench.BUDGET + int(wire == CHAT)
            with self.assertRaisesRegex(ValueError, "output reserve"):
                model.step(["start", "call", "receipt"], first)
            self.assertEqual(tok.messages[-1]["content"], label(1))
            tool = tok.messages[-2]["tool_calls"][0]
            self.assertEqual(tool["function"]["arguments"], {"refs": [1]})
            self.assertEqual(invocations, [wire])
            self.assertEqual(model.started, 1)
            with self.assertRaisesRegex(ValueError, "missing local tokenizer"):
                ModelRun(1, wire, 1).step(["start"])

    def test_failure_consumes_the_attempt_and_prevents_reuse(self):
        from qa_glimmer_dialogue import ModelRun

        for wire in (CHAT, RESPONSES):
            for bad in (dict(state="unknown"), dict(state="truncated")):
                model = ModelRun(1, wire, 1)

                def no(*args, **kw):
                    return dict(bad), None, None

                self.assertEqual(model.step(["start"], no)["signal"], "failed")
                with self.assertRaises(ValueError):
                    model.step(["start"], no)
                self.assertEqual(model.started, 1)

    def test_live_arm_checks_retention_and_ids_separately_from_tool_access(self):
        from qa_glimmer_dialogue import ModelRun, label

        def send(n, text, call=None):
            return lambda *a, **k: (
                dict(state="returned", id=n, usage=dict(prompt=200, completion=25)),
                text,
                call,
            )

        history = ["start", "call", "receipt"]
        for value in (label(1), label(2), label(1).replace("UNKNOWN", "confirmed")):
            m = ModelRun(1, RESPONSES, 1)
            self.assertEqual(m.step(["start"], send(1, None, CALL))["signal"], "read")
            self.assertEqual(m.step(history, send(2, "ACK"))["signal"], "ack")
            last = m.step([*history, "ack", "restart"], send(3, value))
            self.assertEqual(last["signal"] == "record", value == label(1))
            self.assertEqual(last["event"]["foreign_marker"], value == label(2))
            with self.assertRaises(ValueError):
                m.step(history, send(4, "ACK"))

    def test_long_config_needs_measured_capacity_and_no_preemption(self):
        from qa_glimmer_dialogue import check_capacity, WINDOW, BUDGET

        proof = dict(complete=True, window=WINDOW, groups={})
        with self.assertRaises(ValueError):
            check_capacity(proof)
        for name, n, long in [
            ("one", 1, 1),
            ("nine-short", 9, 0),
            ("nine-short-one-long", 10, 1),
            ("ten", 10, 10),
        ]:
            prompt = long * (WINDOW - BUDGET) + (n - long) * (2048 - BUDGET)
            proof["groups"][name] = dict(
                stable=True,
                requests=n,
                returned=n,
                exact=n,
                wrong_order=0,
                unknown=0,
                truncated=0,
                retries=0,
                prompt_tokens=prompt,
                completion_tokens=n * 15,
                metrics=dict(
                    change=dict(
                        num_preemptions_total=0,
                        request_success_total=float(n),
                        prompt_tokens_total=float(prompt),
                        generation_tokens_total=n * 15.0,
                    ),
                    monitor_errors=[],
                ),
            )
        check_capacity(proof)
        group = proof["groups"]["ten"]
        for node, keys in (
            (
                group,
                [
                    "exact",
                    "wrong_order",
                    "unknown",
                    "truncated",
                    "retries",
                    "prompt_tokens",
                    "completion_tokens",
                ],
            ),
            (
                group["metrics"]["change"],
                [
                    "num_preemptions_total",
                    "request_success_total",
                    "prompt_tokens_total",
                    "generation_tokens_total",
                ],
            ),
        ):
            for key in keys:
                saved = node[key]
                for wrong in (saved + 1, False if saved == 0 else saved - 1, None):
                    with (
                        self.subTest(key=key, wrong=wrong),
                        self.assertRaises(ValueError),
                    ):
                        node[key] = wrong
                        check_capacity(proof)
                del node[key]
                with self.assertRaises(ValueError):
                    check_capacity(proof)
                node[key] = saved
        proof["groups"]["one"]["exact"] = True
        with self.assertRaises(ValueError):
            check_capacity(proof)
        proof["groups"]["one"]["exact"] = 1
        group["metrics"]["monitor_errors"] = ["timeout"]
        with self.assertRaises(ValueError):
            check_capacity(proof)
        group["metrics"]["monitor_errors"] = []
        check_capacity(proof)


class NativeEffort(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from qa_model_regression import workloads

        cls.workloads = workloads()

    def test_native_pair_changes_only_effort_and_does_not_prefill_an_answer(self):
        from qa_glimmer_effort import PANELS, payload

        count = 0
        for name in PANELS:
            cases, _, _, fmt = self.workloads[name]
            for record, _, _ in cases:
                low, medium = [payload(record, fmt, k) for k in ("low", "medium")]
                self.assertEqual(low["messages"], record["messages"])
                self.assertEqual(
                    [m["role"] for m in low["messages"]], ["system", "user"]
                )
                self.assertEqual(low["max_completion_tokens"], 384)
                self.assertEqual("response_format" in low, bool(fmt))
                self.assertNotIn("tools", low)
                self.assertEqual(low["chat_template_kwargs"]["reasoning_effort"], "low")
                low["chat_template_kwargs"]["reasoning_effort"] = "medium"
                self.assertEqual(low, medium)
                count += 1
        self.assertEqual(count, 846)
        with self.assertRaises(ValueError):
            payload(record, fmt, "auto")

    def test_expanded_medium_is_opt_in_and_keeps_the_original_cases(self):
        from qa_glimmer_effort import PANELS, payload, collect
        from qa_glimmer_wire import _medium_cases
        from qa_glimmer import digest

        observed = set()
        count = 0
        for name in PANELS:
            batch, _, _, schema = self.workloads[name]
            for record, _, _ in batch:
                regular = payload(record, schema, "medium")
                trial = payload(record, schema, "medium", medium_diagnostic=True)
                self.assertEqual(regular["max_completion_tokens"], 384)
                self.assertEqual(trial, regular | {"max_completion_tokens": 1536})
                observed.add((digest(trial["messages"]), schema))
                count += 1
        self.assertEqual(count, 846)
        self.assertEqual(observed, _medium_cases())
        with patch("qa_glimmer_effort.get", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                collect(1, None, "low", None, medium_diagnostic=True)
        for v in (True, 1, 1536, "yes"):
            with self.assertRaises(ValueError):
                payload(record, schema, "low", medium_diagnostic=v)

    def test_diagnostic_rejects_other_routes_tools_budgets_and_unregistered_messages(
        self,
    ):
        from qa_glimmer_effort import payload

        cases, _, _, schema = self.workloads["structured"]
        trial = payload(cases[0][0], schema, "medium", medium_diagnostic=True)
        with patch(
            "qa_glimmer_wire.http.client.HTTPConnection", side_effect=OSError("offline")
        ) as connection:
            with self.assertRaises(ValueError):
                request(1, CHAT, trial)
            for delta in [
                {"tools": []},
                {"model": GLIMMER.served},
                {"max_completion_tokens": 384},
                {"max_completion_tokens": 1537},
                {"max_completion_tokens": 1536.0},
                {
                    "chat_template_kwargs": {
                        "current_date": "",
                        "reasoning_effort": "low",
                    }
                },
                {
                    "messages": [
                        {"role": "system", "content": "arbitrary"},
                        {"role": "user", "content": "x"},
                    ]
                },
                {"response_format": None},
                {"response_format": {"type": "json_object"}},
                {"stream_options": {"include_usage": False}},
                {"store": True},
            ]:
                with self.assertRaises(ValueError):
                    request(1, CHAT, trial | delta, medium_diagnostic=True)
            with self.assertRaises(ValueError):
                request(
                    1,
                    RESPONSES,
                    trial | {"max_output_tokens": 1536},
                    medium_diagnostic=True,
                )
            with self.assertRaises(ValueError):
                request(1, CHAT, trial, medium_diagnostic=True, cancel=True)
            connection.assert_not_called()
            outcome, text, call = request(1, CHAT, trial, medium_diagnostic=True)
            self.assertEqual((outcome["state"], text, call), ("unknown", None, None))
            connection.assert_called_once()

    def test_missing_and_incomplete_attempts_cannot_be_promoted_to_success(self):
        from qa_glimmer_effort import review, mark

        dataset = self.workloads["capacity"]
        case = dataset[0][0]
        text = case[1]
        row = dict(
            id=case[0]["id"],
            text=text,
            planned=123,
            event=dict(
                id="a" * 64,
                state="returned",
                answer_hash=sha256(text.encode()).hexdigest(),
            ),
        )
        seen = set()
        self.assertEqual(mark(row, case, seen)["status"], "exact")
        for bad in (row, dict(row, id="other"), dict(row, text="altered")):
            with self.assertRaises(ValueError):
                mark(bad, case, seen)
        with self.assertRaises(ValueError):
            review([row], "capacity", dataset, set())
        for failed in ("truncated", "unknown", "http_error"):
            row["event"]["state"] = failed
            with self.assertRaises(ValueError):
                mark(row, case, set())
            self.assertEqual(
                mark(dict(row, text=None), case, set()), {"status": failed}
            )

    def test_full_view_with_one_unknown_retains_the_original_denominator(self):
        from qa_glimmer_effort import review

        dataset = self.workloads["clarified"]
        rows = []
        for i, (record, target, _) in enumerate(dataset[0]):
            text = json.dumps(target)
            rows.append(
                dict(
                    id=record["id"],
                    text=text,
                    planned=125,
                    event=dict(
                        id=f"{i:064x}",
                        state="returned",
                        start_ns=i * 50,
                        elapsed_ns=50,
                        answer_hash=sha256(text.encode()).hexdigest(),
                        usage=dict(prompt=125, completion=10, reasoning_reported=1),
                    ),
                )
            )
        rows[85].update(
            text=None, event=dict(state="unknown", start_ns=85 * 50, elapsed_ns=50)
        )
        result = review(rows, "clarified", dataset, set())
        self.assertEqual(
            (result["requests"], result["exact"], result["unknown"]), (216, 215, 1)
        )
        self.assertEqual(result["spot_checks"]["86"]["status"], "unknown")
        self.assertIsNone(result["reasoning_tokens_reported"])
