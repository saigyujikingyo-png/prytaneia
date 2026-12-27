"""Private intake fixtures and optional pinned SDK exercise. No sockets to providers."""

import asyncio
from contextlib import contextmanager
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import Mock
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_files import sha
from office_intake import preview, apply_import
from office_wecom import Intake, Assignment, OriginalCopy, receive_drive
from office_wedrive import Folder, Original, Reply, Download, page_request, parse_page

BOT = "sample-bot"
OWNER = "sample-employee"
CHAT = "上交原件请由资料员核对。"
FILE = "合成检验说明。".encode()


def message(i, text=None):
    body = dict(
        aibotid=BOT,
        chattype="single",
        create_time=int(time.time()),
        msgid=i,
        msgtype="text" if text else "file",
    )
    body["from"] = dict(userid=OWNER)
    if text:
        body["text"] = dict(content=text)
    else:
        body["file"] = dict(url="https://unused.invalid/never-open")
    return dict(
        cmd="aibot_msg_callback",
        headers=dict(
            req_id="ack-dropped" if i == "dropped" else "ack-" + sha(i.encode())[:16]
        ),
        body=body,
    )


def owner(a):
    return Assignment(
        "qa", "lib-jb", a.staff.state("qa")["revision"], int(a.now()) + 300, True
    )


def bot(a):
    def select(assignment, message_id):
        if message_id in ("sdk-file", "demo-file"):
            return OriginalCopy(
                "qa", "lib-jb", message_id, "检验要求.txt", FILE, sha(FILE)
            )

    return Intake(a, BOT, {OWNER: owner(a)}, select)


@contextmanager
def transfer(a):
    folder = Folder(
        "qa", "JB", "approved", "office-archive", OWNER, "sample", "intake", 1
    )
    data = "合成原料验收规范，修订 2。".encode()
    name = "验收规范.md"
    row = dict(
        spaceid="sample",
        fatherid="intake",
        fileid="abc",
        file_status=1,
        file_type=2,
        mtime=80,
        file_name=name,
        file_size=len(data),
    )

    def listing(req):
        body = dict(errcode=0, file_list=dict(item=[row]), has_more=False)
        return Reply(req.fingerprint, encode(body).encode())

    req = page_request(folder, "selection", "0")
    current = parse_page(req, listing(req))[1][0]
    original = Original(current.remote, current.revision, current.size, sha(data))
    with tempfile.TemporaryDirectory() as directory:
        (Path(directory) / name).write_bytes(data)
        receipt = encode(dict(file_path=name, size=len(data))).encode()
        read = Download(
            a.store, folder, original, directory, name, receipt, exit_code=0
        )
        yield dict(
            a=a,
            assignment=owner(a),
            folder=folder,
            ticket="selection",
            original=original,
            list_folder=listing,
            transfer=read,
            check_copy=lambda f, o: f == folder and o == original,
        )


class Memory:
    async def reply_stream(self, frame, stream, content, finish):
        return dict(headers=dict(frame["headers"]), errcode=0)


def synthetic_sources(a, owner_host=None):
    client = Memory()
    connector = bot(a)
    frame = message("demo-chat", "/上交 交班摘录.txt\n" + CHAT)
    if owner_host:
        if asyncio.run(owner_host.messages([frame])) != [frame["headers"]["req_id"]]:
            raise RuntimeError("No SDK acknowledgement")
    elif asyncio.run(connector.handle(client, frame)) != "accepted":
        raise RuntimeError("chat intake failed")
    with transfer(a) as config:
        if owner_host:
            config["assignment"] = owner_host.assignment()
        receive_drive(**config)
    with tempfile.TemporaryDirectory() as root:
        name = "员工选交清单.txt"
        (Path(root) / name).write_text(
            "本次只包含本人核对过的合成资料。", encoding="utf-8"
        )
        plan = preview(a, "qa", root, [name])
        apply_import(a, "qa", root, plan["plan"], plan["pin"], "sample-handoff")


async def exercise(a, client, manager, handler):
    """Actual pinned frame router and reply ACK path. Only the wire and emitter are inert."""
    frames, tasks, callbacks = [], [], {}
    transport = manager(Mock())
    transport._reply_ack_timeout = 0.035

    async def receive(encoded):
        import json

        outgoing = json.loads(encoded)
        frames.append(outgoing)
        if outgoing["headers"]["req_id"] != "ack-dropped":
            asyncio.get_running_loop().call_soon(
                transport._handle_frame,
                dict(headers=dict(outgoing["headers"]), errcode=0),
            )

    transport._ws = SimpleNamespace(open=True, send=receive)

    class Fixture:
        _ws_manager = transport
        reply = client.reply
        reply_stream = client.reply_stream

        def on(self, name):
            def add(fn):
                callbacks[name] = fn
                return fn

            return add

        def emit(self, name, frame):
            if name in callbacks:
                tasks.append(asyncio.create_task(callbacks[name](frame)))

    channel = Fixture()
    bot(a).bind(channel)
    router = handler(Mock())
    transport.on_message = lambda f: router.handle_frame(f, channel)
    outcomes = []
    for event in [
        message("text", "/上交 本日.txt\n合成材料"),
        message("sdk-file"),
        message("work", "/今日"),
        message("dropped", "/上交 记录.md\n未回执"),
        message("dropped", "/上交 记录.md\n未回执"),
    ]:
        transport._handle_frame(event)
        outcomes.append(await asyncio.wait_for(tasks.pop(), 2))
    if (
        outcomes != ["accepted", "accepted", "accepted", "unknown", "ignored"]
        or len(frames) != 4
    ):
        raise RuntimeError("Unexpected SDK receipt path " + str(outcomes))
    if any(
        w in encode(frames)
        for w in ["合成材料", "未回执", "sdk-file", "检验要求.txt", "https:"]
    ):
        raise RuntimeError("Original in receipt")
    return dict(transport="memory", replies=len(frames), outcomes=outcomes)


def main(folder):
    from qa_team_lab import laboratory
    from qa_wecom_receipts import isolated_client, REVISION
    import importlib.util

    with (
        tempfile.TemporaryDirectory() as d,
        laboratory(Path(d) / "pair", sample_sources=False) as f,
    ):
        client, manager, _ = isolated_client(folder, Path(d))
        data = (folder / "message_handler.py").read_bytes()
        if (
            sha(data)
            != "7273f4190c198439f33a8322026515cf94bcc6f15a9035c966c7d3aa8a838042"
        ):
            raise RuntimeError("SDK handler pin")
        pkg = Path(d) / "aibot"
        (pkg / "message_handler.py").write_bytes(data)
        sys.path.insert(0, d)
        try:
            module = importlib.import_module("aibot.message_handler")
            result = asyncio.run(exercise(f.a, client, manager, module.MessageHandler))
        finally:
            sys.path.pop(0)
        print(encode(dict(revision=REVISION, **result)))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
