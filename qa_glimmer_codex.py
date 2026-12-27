"""Test the pinned Codex app-server locally with a synthetic provider only."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
from tempfile import TemporaryDirectory
import time

from office_codex_runtime import Runtime, _command, _identity
from office_codex import Turn, _request, _start
from office_models import CODEX_VERSION
from qa_model_candidates import parse, require


LIMIT = 258000
WINDOW = 294912
MODEL = "hestia-glimmer15"
RELAY = Path(__file__).resolve().with_name("qa_glimmer_relay.py")


def _send(stream, obj):
    payload = json.dumps(obj, ensure_ascii=False).encode() + b"\n"
    require(0 < len(payload) <= 4194304, "oversize message")
    stream.write(payload)
    stream.flush()


def _receive(p, sock, seconds=360):
    budget = 96 * 1024 * 1024
    buffers = {p.stdout: bytearray(), sock: bytearray()}
    deadline = time.monotonic() + seconds
    with selectors.DefaultSelector() as events:
        for stream in buffers:
            events.register(stream, selectors.EVENT_READ)
        while time.monotonic() < deadline:
            for key, _ in events.select(0.2):
                block = os.read(key.fd, 65536)
                budget -= len(block)
                require(block and budget > 0, "CLI ended or cumulative budget reached")
                buf = buffers[key.fileobj]
                buf.extend(block)
                while (end := buf.find(b"\n")) >= 0:
                    require(0 < end <= 4194304, "oversize event")
                    data = parse(buf[:end])
                    del buf[: end + 1]
                    yield key.fileobj is sock, data
                require(len(buf) < 4194304, "oversize incomplete event")
    raise TimeoutError("test deadline")


@contextmanager
def _session(runtime, clean, *, profile=None):
    """Use the same bwrap, only a short-lived private test home survives restart."""
    parent, child = socket.socketpair()
    with parent, child, runtime.path.open("rb") as binary:
        require(_identity(binary) == runtime.identity, "CLI changed")
        args = _command(binary, child)
        require(args[-5] == "--" and args[-2] == "/relay.py", "runtime changed")
        args[-5:-5] = [
            "--ro-bind",
            str(RELAY),
            "/fixture.py",
            "--bind",
            clean,
            "/home/local/.codex",
        ]
        args[-2] = "/fixture.py"
        if profile is not None:
            require(profile in ("short", "long", "native"), "bad qualification profile")
            args.append(profile)
        with subprocess.Popen(
            args,
            pass_fds=(binary.fileno(), child.fileno()),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
        ) as proc:
            child.close()
            try:
                with parent.makefile("wb") as provider:
                    yield (
                        proc.stdin,
                        provider,
                        _receive(proc, parent, 28800 if profile == "long" else 360),
                    )
                proc.stdin.close()
                require(proc.wait(timeout=6) == 0, "sandbox failed")
            finally:
                if proc.poll() is None:
                    proc.kill()


def _start_or_resume(rpc, frames, tid):
    _send(rpc, Turn(dict(question="", topics=[], facts=[])).initialize())
    for remote, frame in frames:
        require(not remote and not frame.get("error"), "unexpected early request")
        if "id" not in frame:
            continue
        if frame["id"] == 1:
            require(
                frame["result"]["userAgent"].startswith(f"prytaneia/{CODEX_VERSION} "),
                "unexpected CLI",
            )
            _send(rpc, {"method": "initialized"})
            start = _start()
            start["params"].update(
                model=MODEL,
                ephemeral=False,
                dynamicTools=start["params"]["dynamicTools"][:1],
            )
            if tid:
                start["method"] = "thread/resume"
                start["params"]["threadId"] = tid
                for key in ("dynamicTools", "ephemeral"):
                    del start["params"][key]
            _send(rpc, start)
        else:
            result = frame["result"]
            require(
                frame["id"] == 2
                and result["thread"]["ephemeral"] is False
                and result["modelProvider"] == "prytaneia"
                and result["model"] == MODEL
                and result["approvalPolicy"] == "never"
                and result["cwd"] == "/work"
                and not result.get("instructionSources")
                and result["sandbox"] == {"type": "readOnly", "networkAccess": False}
                and (tid is not None or not result["thread"].get("turns"))
                and (tid is None or result["thread"]["id"] == tid),
                "unexpected profile",
            )
            return result["thread"]["id"]


def usage(total, output=4):
    return dict(total_tokens=total, input_tokens=total - output, output_tokens=output)


def _project(request):
    """Project the fixed test conversation into Glimmer text, not a live adapter."""
    require(request.get("reasoning", {}).get("effort") == "low", "reasoning drift")
    messages = []
    for item in request["input"]:
        if item["type"] == "function_call_output":
            role = "user"
            value = item["output"]
            require(
                isinstance(value, str) and len(value.encode("utf-8")) <= 4096,
                "oversize tool output",
            )
            text = "Read receipt " + item["call_id"] + " " + value
        elif item["type"] == "function_call":
            require(item["name"] == "hestia_read", "unapproved tool")
            role, text = (
                "assistant",
                "Read " + item["call_id"] + " " + item["arguments"],
            )
        else:
            require(
                item["type"] == "message"
                and item["role"] in ("user", "developer", "assistant"),
                "invalid role",
            )
            role = item["role"]
            text = "\n".join(x["text"] for x in item["content"])
        messages.append(dict(role=role, content=text))
    # The pinned CLI drops JSON Schema's minimum constraint. The host still
    # requires one exact integer reference before allowing an actual read.
    expected = dict(
        name="hestia_read",
        type="function",
        strict=False,
        description="Read approved evidence by turn-local reference.",
        parameters=dict(
            type="object",
            properties=dict(refs=dict(type="array", items=dict(type="integer"))),
            required=["refs"],
            additionalProperties=False,
        ),
    )
    tools = []
    if request.get("tools") not in (None, []):
        require(
            json.dumps(request["tools"], sort_keys=True)
            == json.dumps([expected], sort_keys=True),
            "unexpected capability",
        )
        tools.append(
            dict(
                type="function",
                function={
                    k: expected[k] for k in ("name", "description", "parameters")
                },
            )
        )
    return messages, tools


class Meter:
    def __init__(self, metadata):
        from transformers import AutoTokenizer
        from qa_glimmer_template import copy_metadata

        with TemporaryDirectory() as tmp:
            copy_metadata(metadata, Path(tmp))
            self.tokenizer = AutoTokenizer.from_pretrained(
                tmp, local_files_only=True, trust_remote_code=False
            )
        require(
            len(self.tokenizer.encode(" x" * 256, add_special_tokens=False)) == 256,
            "padding drift",
        )

    def count(self, messages, tools, answer):
        render = self.tokenizer.apply_chat_template(
            messages,
            tools=tools or None,
            current_date="",
            reasoning_effort="low",
            add_generation_prompt=True,
            tokenize=False,
        )
        size = len(self.tokenizer.encode(render, add_special_tokens=False))
        output = len(self.tokenizer.encode(answer, add_special_tokens=False))
        require(size + 384 < WINDOW and 0 < output <= 384, "window overflow")
        return usage(size + output, output)


class Thread:
    """Test profiles have no input for arbitrary snapshot paths or credentials."""

    def __init__(self, rt, guard, claim, *, profile=None):
        self.profile = profile
        self.rt = rt
        self.guard = guard
        self.claim = claim
        self.tid = None
        self.home = TemporaryDirectory()
        self.first_turn = self.last_total = None
        self.alive = True

    def check(self):
        require(self.alive, "retired profile")
        try:
            require(
                self.guard() == self.claim, "identity, permission or version changed"
            )
        except BaseException:
            self.close()
            raise

    def close(self):
        self.alive = False
        self.first_turn = self.last_total = None
        self.claim = None
        self.home.cleanup()
        self.tid = None

    @contextmanager
    def open(self):
        self.check()
        require(self.profile != "native" or self.tid is None, "native resume forbidden")
        try:
            with _session(self.rt, self.home.name, profile=self.profile) as (
                rpc,
                provider,
                frames,
            ):
                self.tid = _start_or_resume(rpc, frames, self.tid)
                self.check()
                yield self.loop(rpc, provider, frames)
                self.check()
        except BaseException:
            # A half-written turn has an uncertain outcome. Never reuse it.
            self.close()
            raise

    def loop(self, rpc, provider, frames):
        idx = 2

        def turn(text, fixture):
            nonlocal idx
            idx += 1
            self.check()
            require(0 < len(text) <= 65536, "input piece too large")
            _send(
                rpc,
                _request(
                    "turn/start",
                    idx,
                    threadId=self.tid,
                    input=[dict(type="text", text=text)],
                ),
            )
            current = None
            native_ids = set()
            known = {}
            native = self.profile == "native"
            require(not native or idx == 3, "single native turn")
            expected = receipt = answer = None
            answered = finished = False
            restored = False
            actions = 0
            counts = []
            compactions = 0
            for remote, frame in frames:
                if remote:
                    self.check()
                    require(
                        current
                        and expected is None
                        and receipt is None
                        and answer is None
                        and not answered,
                        "unresolved receipt",
                    )
                    if native:
                        from qa_glimmer_native import without_echo

                        frame = without_echo(frame, known)
                    response = fixture(frame)
                    self.check()
                    require(
                        ("native" in response) == native, "unexpected native stream"
                    )
                    if native:
                        from qa_glimmer_native import annotations

                        require(
                            not native_ids
                            and (("tool" in response["decision"]) == (actions == 0)),
                            "invalid native sequence",
                        )
                        known = annotations(response["native"], response["decision"])
                        native_ids = set(known)
                        self.check()
                    if "tool" in response["decision"]:
                        expected = response["decision"]
                        require(
                            expected["tool"] == "hestia_read" and not actions,
                            "repeat or invalid tool",
                        )
                    else:
                        answer = response["decision"]["id"]
                    _send(provider, response)
                    continue
                require("error" not in frame, "RPC error")
                method = frame.get("method")
                if method == "thread/tokenUsage/updated" and current is None:
                    # 0.171.0 restores the last count under the FIRST turn ID.
                    # Verify and discard this notification. It cannot satisfy
                    # a new turn or trigger a second compaction.
                    p = frame["params"]
                    total = p["tokenUsage"]["last"]["totalTokens"]
                    require(
                        idx == 3
                        and not restored
                        and p["threadId"] == self.tid
                        and type(total) is int
                        and self.first_turn
                        and p["turnId"] == self.first_turn
                        and total == self.last_total,
                        "unexpected resumed usage",
                    )
                    restored = True
                    continue
                if method in (
                    "thread/tokenUsage/updated",
                    "item/completed",
                    "item/tool/call",
                ):
                    require(
                        current
                        and frame["params"]["threadId"] == self.tid
                        and frame["params"]["turnId"] == current,
                        "event belongs to a different turn",
                    )
                if method == "item/tool/call":
                    p = frame["params"]
                    self.check()
                    require(
                        expected
                        and not native_ids
                        and type(frame.get("id")) is int
                        and expected["id"] == p["callId"]
                        and p["tool"] == "hestia_read"
                        and not p.get("namespace")
                        and p["arguments"] == {"refs": [1]}
                        and type(p["arguments"]["refs"][0]) is int
                        and actions == 0,
                        "wrong read",
                    )
                    actions += 1
                    receipt = self.guard()[-1]
                    require(
                        isinstance(receipt, str)
                        and len(receipt.encode("utf-8")) <= 4096,
                        "tool result exceeds cap",
                    )
                    self.check()
                    _send(
                        rpc,
                        dict(
                            id=frame["id"],
                            result=dict(
                                success=True,
                                contentItems=[dict(type="inputText", text=receipt)],
                            ),
                        ),
                    )
                elif "id" in frame:
                    require(
                        not method
                        and type(frame["id"]) is int
                        and frame["id"] == idx
                        and current is None,
                        "unexpected service request",
                    )
                    current = frame["result"]["turn"]["id"]
                elif method == "thread/tokenUsage/updated":
                    data = frame["params"]["tokenUsage"]
                    window = 8192 if self.profile in ("short", "native") else WINDOW
                    require(data["modelContextWindow"] == window, "CLI capped context")
                    total = data["last"]["totalTokens"]
                    require(
                        type(total) is int and 0 < total <= window,
                        "invalid context count",
                    )
                    counts.append(total)
                elif method == "item/completed":
                    item = frame["params"]["item"]
                    if native and item["type"] == "reasoning":
                        from qa_glimmer_native import consume

                        require(
                            (expected or answer) and not answered and receipt is None,
                            "late annotation",
                        )
                        consume(native_ids, item)
                        continue
                    require(
                        item["type"]
                        in {
                            "contextCompaction",
                            "dynamicToolCall",
                            "userMessage",
                            "agentMessage",
                        },
                        "unapproved output",
                    )
                    if item["type"] == "dynamicToolCall":
                        require(
                            expected
                            and receipt
                            and item["tool"] == "hestia_read"
                            and not item.get("namespace")
                            and item["id"] == expected["id"]
                            and item["success"] is True
                            and item["status"] == "completed"
                            and item["arguments"] == {"refs": [1]}
                            and type(item["arguments"]["refs"][0]) is int
                            and item["contentItems"]
                            == [{"type": "inputText", "text": receipt}],
                            "wrong tool completion",
                        )
                        expected = receipt = None
                    elif item["type"] == "contextCompaction":
                        require(
                            answer and not answered and not compactions,
                            "unexpected summary",
                        )
                        compactions += 1
                        answer = None
                    elif item["type"] == "agentMessage":
                        require(
                            answer and not answered and item["text"] == answer,
                            "unexpected CLI answer",
                        )
                        answered = True
                        answer = None
                elif method == "turn/completed":
                    info = frame["params"]
                    require(
                        info["threadId"] == self.tid
                        and info["turn"]["id"] == current
                        and info["turn"]["status"] == "completed",
                        "unfinished turn",
                    )
                    finished = True
                    break
                elif method == "error":
                    raise RuntimeError("provider failed")
            self.check()
            require(
                finished
                and counts
                and answered
                and not native_ids
                and expected is None
                and receipt is None,
                "missing usage or output",
            )
            self.first_turn = self.first_turn or current
            self.last_total = counts[-1]
            return dict(
                counts=counts,
                compactions=compactions,
                reads=actions,
                restored_count_discarded=restored,
            )

        return turn


class Transcript:
    """Synthetic usage stream. No model quality claim can be based on this."""

    def __init__(self, stamp, meter=None):
        self.stamp = stamp
        self.meter = meter
        self.calls = []
        self.compactions = 0
        self.reads = 0
        self.total = None
        self.summary = None

    def __call__(self, request):
        messages, tools = _project(request)
        history = "\n".join(m["content"] for m in messages)
        latest = messages[-1]["content"]
        compact = latest.startswith("HT_COMPACT.")
        turn_read = latest.startswith("HT_READ")
        reply = "ACK"
        if self.stamp:
            import re

            require(
                set(re.findall(r"HST_[0-9]{2}_R[0-9]+", history))
                == {self.stamp.split()[0]},
                "desk crossover",
            )
            require(
                self.stamp in history,
                "lost goal, todo, revision, source or uncertainty",
            )
            if self.summary:
                require(self.summary in history, "missing prior summary")
        if compact:
            require(not tools, "compaction must not request tools")
            self.compactions += 1
            reply = f"HT_summary_{self.compactions} " + self.stamp
            self.summary = reply
        if turn_read:
            require(
                len(tools) == 1 and self.reads == 0 and not compact, "read repeated"
            )
            self.reads += 1
            response = dict(
                id="receipt_local_1", tool="hestia_read", args=dict(refs=[1])
            )
        else:
            response = dict(id=reply)
        if latest.startswith("Read receipt "):
            require(
                latest == "Read receipt receipt_local_1 " + self.stamp,
                "detached tool result",
            )
        if self.meter is None:
            tally = usage(400 if compact else self.total)
        else:
            tally = self.meter.count(
                messages, tools, reply if not turn_read else json.dumps(response)
            )
        self.calls.append(
            dict(compact=compact, read=turn_read, chars=len(history), **tally)
        )
        return dict(decision=response, usage=tally)


def boundaries(rt):
    thread = Thread(rt, lambda: (), ())
    rows = []
    try:
        fixture = Transcript("")
        with thread.open() as turn:
            for n in (LIMIT - 1, LIMIT, LIMIT + 1, 1200):
                fixture.total = n
                rows.append(turn("HT boundary", fixture))
        require([r["compactions"] for r in rows] == [0, 0, 1, 1], "threshold drift")
        require(
            [r["counts"][-1] for r in rows] == [LIMIT - 1, LIMIT, LIMIT + 1, 1200],
            "reported count drift",
        )
        return dict(
            injected=True,
            turns=rows,
            model_window=WINDOW,
            limit=LIMIT,
            reserve=WINDOW - LIMIT,
        )
    finally:
        thread.close()


class Desk:
    def __init__(self, root, idx):
        from office_authority import Office, Offline

        self.app = Office(root, Offline(), workers=0)
        self.actor = "desk" + str(idx)
        self.login = self.actor
        self.company = "unit" + str(idx % 2)
        self.idx = idx
        self.revision = 0
        self.version = None
        self.epoch = 0
        people = ["issuer", self.actor, "other"]
        self.tokens = self.app.seed(people, {self.company: people}, [])
        self.doc = self.app.create("issuer", self.company, "Synthetic", "create")["doc"]
        self.publish()
        self.allow(True)

    def publish(self):
        from io import BytesIO

        self.revision += 1
        n = str(self.revision)
        self.stamp = f"HST_{self.idx:02d}_R{n} GOAL_PACK TODO_RECHECK REV_{n} EVIDENCE_{self.idx:02d}_{n} ETA_UNKNOWN"
        draft = self.app.draft(
            "issuer",
            self.doc,
            BytesIO(self.stamp.encode()),
            self.version,
            "test",
            "draft" + n,
        )["draft"]
        self.app.review("issuer", self.doc, draft, "review" + n)
        self.version = self.app.publish(
            "issuer", self.doc, draft, self.version, "publish" + n
        )["version"]

    def allow(self, active):
        self.epoch += 1
        self.app.rule(
            "issuer",
            self.doc,
            "p:" + self.actor,
            "read",
            active,
            None,
            "grant" + str(self.epoch),
        )

    def claim(self):
        with self.app.cv:
            actor = self.app.identity(self.tokens[self.login])
            current = self.app.version(actor, self.doc)["id"]
            stamp = self.app.read(actor, self.doc, max_bytes=4096).decode("ascii")
            return (self.company, actor, self.doc, current, self.epoch, stamp)

    def close(self):
        self.app.stop()


def _denied(fn):
    from central import Rejected

    try:
        fn()
    except (Rejected, ValueError):
        return True
    raise ValueError("stale profile remained available")


def exercise(rt, desk, meter):
    profiles = []

    def fresh():
        t = Thread(rt, desk.claim, desk.claim())
        profiles.append(t)
        return t

    try:
        a = fresh()
        fixture = Transcript(desk.stamp, meter)
        turns = []
        with a.open() as turn:
            turns.append(turn("HT_READ " + desk.stamp, fixture))
            require(turns[-1]["reads"] == 1, "missing read")
            for _ in range(2):
                for _ in range(24):
                    n = turns[-1]["counts"][-1]
                    if n >= LIMIT:
                        break
                    text = "HT_FOLLOW" + " x" * min(26000, max(1, LIMIT - n))
                    turns.append(turn(text, fixture))
                require(
                    LIMIT <= turns[-1]["counts"][-1] < LIMIT + 1024,
                    "missed compaction boundary",
                )
                turns.append(turn("HT_RESUME", fixture))
                require(
                    turns[-1]["compactions"] == 1 and turns[-1]["counts"][-1] < LIMIT,
                    "failed compaction",
                )
        require(
            fixture.compactions == 2 and fixture.reads == 1, "wrong compaction count"
        )
        saved = a.tid
        with a.open() as turn:
            turns.append(turn("HT_RESTART", fixture))
        require(a.tid == saved and fixture.reads == 1, "resume replay")
        desk.allow(False)
        _denied(a.check)
        _denied(desk.claim)
        desk.allow(True)
        _denied(a.check)
        b = fresh()
        require(
            not Path(a.home.name).exists() and b.home.name != a.home.name,
            "reused storage",
        )
        post = Transcript(desk.stamp, meter)
        with b.open() as turn:
            turn("HT_REGRANT " + desk.stamp, post)
        require(
            b.tid != saved and post.calls[-1]["input_tokens"] < 4000,
            "reuse after regrant",
        )
        desk.publish()
        _denied(b.check)
        c = fresh()
        current = Transcript(desk.stamp, meter)
        with c.open() as turn:
            turn("HT_LATEST " + desk.stamp, current)
        desk.login = "other"
        _denied(c.check)
        _denied(desk.claim)
        require(
            all(not t.tid and not Path(t.home.name).exists() for t in profiles),
            "profile not retired",
        )
        return dict(
            desk=desk.idx,
            usage_source="template fixture",
            turns=turns,
            calls=fixture.calls,
            resume=True,
            reads=fixture.reads,
            compactions=fixture.compactions,
            revoked=True,
            regranted_fresh=True,
            revision_invalidated=True,
            employee_switch_blocked=True,
        )
    finally:
        for t in profiles:
            t.close()


def summary(rows):
    windows = []
    require(len({r["desk"] for r in rows}) == len(rows), "duplicate desk")
    for row in rows:
        previous = None
        rest = [i for i, t in enumerate(row["calls"]) if t["compact"]]
        require(len(rest) == 2, "missing history compression")
        for t in row["turns"]:
            if t["compactions"]:
                counts = t["counts"]
                require(len(counts) >= 3 and previous >= LIMIT, "lost usage in CLI")
                windows.append(
                    dict(
                        before=previous,
                        reported_post_compact=counts[-2],
                        next_templated=counts[-1],
                        next_minus_estimate=counts[-1] - counts[-2],
                    )
                )
            previous = t["counts"][-1]
    return dict(
        desks=len(rows),
        read_calls=sum(r["reads"] for r in rows),
        compactions=len(windows),
        resumed=sum(r["resume"] for r in rows),
        measurements=windows,
    )


def main():
    import argparse
    from concurrent.futures import ThreadPoolExecutor

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-bin", type=Path, required=True)
    parser.add_argument("--metadata", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--desks", type=int, choices=(1, 10), default=10)
    args = parser.parse_args()
    args.out.mkdir(mode=0o700)
    rt = Runtime(args.codex_bin)
    meter = Meter(args.metadata)
    proof = boundaries(rt)

    def run(i):
        with TemporaryDirectory() as root:
            desk = Desk(Path(root) / "store", i)
            try:
                row = exercise(rt, desk, meter)
                with (args.out / f"desk-{i}.json").open("x") as f:
                    print(json.dumps(row), file=f)
                return row
            finally:
                desk.close()

    with ThreadPoolExecutor(max_workers=args.desks) as executor:
        rows = list(executor.map(run, range(1, args.desks + 1)))
    report = dict(
        version=CODEX_VERSION,
        synthetic=True,
        generated_by_model=False,
        threshold=proof,
        **summary(rows),
    )
    with (args.out / "summary.json").open("x") as out:
        print(json.dumps(report, indent=2), file=out)
    print(
        json.dumps(
            {k: v for k, v in report.items() if k not in ("measurements", "threshold")}
        )
    )


if __name__ == "__main__":
    main()
