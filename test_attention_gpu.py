"""In-memory HTTP, synthetic Office and simulated Codex frames. No model or device."""

from contextlib import contextmanager, nullcontext, redirect_stderr
from copy import deepcopy
from io import BytesIO, StringIO
import json
import unittest
from unittest.mock import MagicMock, patch

from central import Obsolete, encode
from office_attention_cycle import turn
from office_models import GLIMMER
import qa_attention_gpu as gpu


def sample():
    order = dict(
        task="group-a",
        material="mat-a",
        name="装箱附件",
        unit="件",
        units=9,
        need_day=2,
        note="非必要字段",
        condition="仅适用于附加运输。",
    )
    plan = dict(task="group-a", unit="件", need_day=2, note="实际路线尚未确定。")
    return turn([("pack_order", order), ("schedule", plan)], "applicability")


class MemoryHTTP:
    """Only the socket boundary is replaced. Exercise real HTTP parsing and SSE."""

    def __init__(self):
        self.packets, self.connections = [], []
        self.response = lambda v: encode(v["options"][0])
        self.model = self.listed = GLIMMER.served
        self.status = 200
        self.fail = None
        self.after = lambda: None
        self.cache = 0
        self.partial = self.missing = self.bad_usage = False

    def connect(self, conn):
        assert (conn.host, conn.port) == ("127.0.0.1", 1234)
        self.connections.append(conn)
        sock = conn.sock = MagicMock()
        pending = bytearray()

        def send(data):
            if self.fail == "write" and bytes(data).startswith(b"POST "):
                raise TimeoutError
            pending.extend(data)
            return len(data)

        def makefile(mode):
            header, _, raw = pending.partition(b"\r\n\r\n")
            pending.clear()
            assert b"Authorization" not in header
            if header.startswith(b"GET /v1/models HTTP"):
                body = encode(dict(data=[dict(id=self.listed)])).encode()
                status, kind = 200, b"application/json"
            else:
                assert header.startswith(b"POST /v1/chat/completions HTTP")
                body = self.generate(json.loads(raw))
                status, kind = self.status, b"text/event-stream"
            return BytesIO(
                b"HTTP/1.1 %d reply\r\nContent-Type: %s\r\nContent-Length: %d\r\n\r\n"
                % (status, kind, len(body))
                + body
            )

        sock.send = send
        sock.makefile = makefile

    def generate(self, body):
        self.packets.append(body)
        if self.fail == "read":
            raise TimeoutError
        view = json.loads(body["messages"][1]["content"])
        text = self.response(view)
        self.after()

        def event(content=None, finish=None, usage=None):
            choices = (
                []
                if content is None
                else [dict(index=0, delta=dict(content=content), finish_reason=finish)]
            )
            packet = dict(
                id="sample-" + str(len(self.packets)),
                model=self.model,
                choices=choices,
                usage=usage,
            )
            return b"data: " + encode(packet).encode() + b"\n\n"

        stream = event(" ") + event(text, "stop")
        if self.partial:
            return stream
        if not self.missing:
            stream += event(
                usage=dict(
                    prompt_tokens=110,
                    completion_tokens=18,
                    total_tokens=129 if self.bad_usage else 128,
                    prompt_tokens_details=dict(cached_tokens=self.cache),
                )
            )
        return stream + b"data: [DONE]\n\n"


@contextmanager
def loopback():
    wire = MemoryHTTP()
    with patch.object(gpu._Wire, "connect", lambda conn: wire.connect(conn)):
        yield wire


def active():
    return True


class AdapterTest(unittest.TestCase):
    def test_minimal_one_call(self):
        source = sample()
        before = deepcopy(source)
        with loopback() as http:
            http.response = lambda v: encode(v["options"][1])
            judge = gpu.Judge(1234)
            self.assertEqual(json.loads(judge(source, active)), source["options"][1])
        self.assertEqual(source, before)
        self.assertEqual(len(http.connections), 1)
        (packet,) = http.packets
        self.assertEqual(packet["model"], GLIMMER.served)
        self.assertTrue(packet["response_format"]["json_schema"]["strict"])
        self.assertTrue(packet["continue_final_message"])
        self.assertEqual(packet["max_completion_tokens"], gpu.CAP)
        body = json.loads(packet["messages"][1]["content"])
        self.assertEqual(body["options"], source["options"][:2])
        self.assertNotIn("mat-a", encode(body))
        self.assertNotIn("非必要字段", encode(body))
        self.assertNotIn("group-a", encode(body))
        self.assertIn("实际路线尚未确定", encode(body))
        self.assertNotIn("实际路线尚未确定", encode(judge.calls))
        self.assertNotIn("sample-1", encode(judge.calls))
        measure = gpu.metrics(judge.calls)
        self.assertEqual(measure["model_requests"], 1)
        self.assertEqual(measure["tokens"], 128)
        self.assertEqual(measure["states"], {"returned": 1})
        self.assertEqual(measure["first_text_ms"]["n"], 1)

    def test_reject_metadata_and_control_before_network(self):
        with loopback() as http:
            for key in ("arm", "case", "future", "followup"):
                with self.assertRaises(RuntimeError):
                    gpu.Judge(1234)(dict(sample(), **{key: "secret"}), active)
            for key, val in (
                ("reader", "private"),
                ("condition", "<|system|>"),
                ("units", True),
            ):
                source = sample()
                source["evidence"][0]["fields"][key] = val
                with self.assertRaises(RuntimeError):
                    gpu.Judge(1234)(source, active)
            self.assertEqual(http.connections, [])

    def test_model_and_authority_fences(self):
        with loopback() as http:
            judge = gpu.Judge(1234)
            with self.assertRaises(Obsolete):
                judge(sample(), lambda: False)
            self.assertEqual(http.connections, [])
            http.listed = "incorrect-revision"
            with self.assertRaises(RuntimeError):
                judge(sample(), active)
            self.assertEqual(http.packets, [])
            http.listed = GLIMMER.served
            ok = [True]
            http.after = lambda: ok.pop()
            with self.assertRaises(Obsolete):
                judge(sample(), lambda: bool(ok))
            self.assertEqual(len(http.packets), 1)
            self.assertEqual(
                [c["state"] for c in judge.calls], ["cancelled", "blocked", "cancelled"]
            )

    def test_cannot_retry_followup_or_repair(self):
        for bad in (
            encode(sample()["options"][2]),
            '{"action":"SILENT","action":"SILENT","reason":"stop","refs":[]}',
            '{"action":"ASK","reason":"applicability","refs":[1,1]}',
        ):
            with loopback() as http:
                http.response = lambda _: bad
                judge = gpu.Judge(1234)
                with self.assertRaises(ValueError):
                    judge(sample(), active)
                self.assertEqual(len(http.packets), 1)
                self.assertEqual(judge.calls[0]["state"], "invalid")
                self.assertEqual(gpu.totals(judge.calls)["tokens"], 128)

    def test_count_partial_writes_and_missing_usage(self):
        for key, value, exception, state, count in (
            ("fail", "write", TimeoutError, "timeout", 0),
            ("fail", "read", TimeoutError, "timeout", 1),
            ("partial", True, ConnectionError, "unknown", 1),
            ("status", 503, RuntimeError, "http_error", 1),
            ("model", "wrong-model", ValueError, "invalid", 1),
            ("bad_usage", True, ValueError, "invalid", 1),
            ("missing", True, ValueError, "invalid", 1),
            ("cache", 64, ValueError, "invalid", 1),
        ):
            with self.subTest(issue=key, value=value), loopback() as http:
                setattr(http, key, value)
                judge = gpu.Judge(1234)
                with self.assertRaises(exception):
                    judge(sample(), active)
                self.assertEqual(judge.calls[0]["state"], state)
                info = gpu.metrics(judge.calls)
                self.assertEqual(info["model_requests"], count)
                self.assertEqual(info["partial_writes"], 1 - count)
                self.assertEqual(info["tokens"], 128 if key == "cache" else None)
                self.assertEqual(len(http.connections), 1)

    def test_codex_fixed_read_and_one_generation(self):
        def drive(task, proc, channel, infer, check):
            check()
            task.ready = True
            read = task.provider({"start": True}, infer)
            self.assertEqual(read["tool"], "hestia_read")
            self.assertEqual(read["args"], {"refs": [1, 2]})
            task.evidence.perform(read)
            task.steps.append(read["tool"])
            task.marker = {"call": read["id"], "receipt": "ok"}
            task.ready = True
            receipt = task.provider(task.marker, infer)
            self.assertEqual(set(receipt), {"id"})
            with self.assertRaises(ValueError):
                infer(*task.evidence.prompt())
            task.complete = True
            return task.evidence.answer

        runtime = MagicMock()
        runtime.session.return_value = nullcontext((None, None))
        with patch.object(gpu, "drive", drive), loopback() as http:
            judge = gpu.Judge(1234, runtime)
            self.assertEqual(judge(sample(), active), encode(sample()["options"][0]))
            self.assertEqual(len(http.packets), 1)
        runtime.session.return_value = nullcontext((None, None))
        with patch.object(gpu, "drive", side_effect=ValueError), loopback() as http:
            with self.assertRaises(RuntimeError):
                gpu.Judge(1234, runtime)(sample(), active)
            self.assertEqual(http.connections, [])


class TrialTest(unittest.TestCase):
    def test_schedule_and_exclusive_modes(self):
        rows = list(gpu.schedule("all"))
        self.assertEqual(len(rows), 47 * 4)
        self.assertEqual(len({r[1] for r in rows[:16:4]}), 4)
        self.assertEqual(len(list(gpu.schedule("holdout", "selective"))), 16)
        with self.assertRaises(ValueError):
            list(gpu.schedule("holdout", cases=["S07"]))
        for flags in ([], ["--port", "0"], ["--summarize", "-", "--port", "1234"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                gpu.main(flags)

    def test_full_control_receipts_and_independent_grading(self):
        with loopback() as http:
            rows = list(gpu.run(1234, cases=["H09", "S30"], thermal="cold"))
            report = gpu.summarize(json.loads(encode(rows)))
        self.assertEqual(report["pairs"], 8)
        self.assertEqual(report["central_differences"], [])
        self.assertEqual(report["transport_failures"], [])
        self.assertEqual(report["model_requests"], len(http.packets))
        self.assertEqual(report["thermal_measurements"]["cold"]["callbacks"], 1)
        self.assertEqual(report["measurements"]["structured"]["model_requests"], 0)
        self.assertEqual(report["families"]["all/execution"]["unknown"], 1)
        self.assertEqual(report["cases"]["all/S30"]["observed"], "unknown")
        self.assertEqual(report["cases"]["selective/H09"]["missed"], 1)
        self.assertIsNone(report["gpu_busy_s"])
        self.assertIsNone(report["foreground_latency_ms"])
        with self.assertRaises(ValueError):
            gpu.summarize(rows[1:])
        with self.assertRaises(ValueError):
            gpu.summarize(list(reversed(rows)))
        altered = deepcopy(rows)
        altered[1]["model_requests"] += 1
        with self.assertRaises(ValueError):
            gpu.summarize(altered)

    def test_unobserved_unknown_never_retries_or_imputes_latency(self):
        with loopback() as http:
            http.partial = True
            rows = list(gpu.run(1234, arm="selective", cases=["H09"]))
            report = gpu.summarize(rows)
        metrics = report["measurements"]["selective"]
        self.assertEqual(metrics["states"], {"unknown": 1})
        self.assertEqual(metrics["model_requests"], 1)
        self.assertIsNone(metrics["tokens"])
        self.assertIsNone(metrics["turn_ms"]["p95"])
        self.assertEqual(rows[0]["shadow"]["unknown_outstanding"], 1)


if __name__ == "__main__":
    unittest.main()
