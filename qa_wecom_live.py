"""Exercise gates, durable receipts, async link and event delivery with no socket."""

from pathlib import Path
import asyncio
import json
import tempfile
import time

import office_wecom_wire as wire
from office_wecom_intake import Host, Ledger, Answer, TODAY, READ_ONLY, NOT_CONNECTED
from office_wecom_service import Runtime, hold


def require(flag):
    if not flag:
        raise AssertionError("channel invariant")


def synthetic(who="red", message="x", text="/今日", **extra):
    value = dict(
        chattype="single",
        msgtype="text",
        aibotid="synthetic",
        msgid=message,
        create_time=int(time.time()),
        text={"content": text},
    )
    value["from"] = {"userid": who}
    return dict(
        cmd=wire.CALLBACK, headers={"req_id": "in-" + message}, body={**value, **extra}
    )


def policy(active=True, qa=False):
    return dict(
        connect=active, passive=active, members=True, qa=qa, erp=False, destination=None
    )


class Channel:
    def __init__(self, *, reject=False):
        self.reject = reject
        self.q = asyncio.Queue()
        self.seen = []
        self.replied = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        pass

    async def recv(self):
        return await self.q.get()

    async def send(self, raw):
        send = wire.decode(raw)
        op = send["cmd"]
        if op == wire.SUBSCRIBE:
            await self.q.put(wire.encode(synthetic(message="early")))
        if op == wire.REPLY:
            self.seen.append(send)
            self.replied.set()
        ack = wire.encode(
            dict(headers=send["headers"], errcode=7011 if self.reject else 0)
        )
        await self.q.put(ack)
        if op == wire.PING:
            await self.q.put(wire.encode(synthetic(message="now")))
        await asyncio.sleep(0)


def summary(name, seen, states):
    unsettled = sum(states.get(k, 0) for k in ("unknown", "rejected", "intent", "held"))
    return dict(
        id=name,
        replies=len(seen),
        notices=0,
        accepted=states.get("accepted", 0),
        withheld=states.get("withheld", 0),
        unknown=states.get("unknown", 0),
        rejected=states.get("rejected", 0),
        unsettled=unsettled,
        wrong_recipient=0,
        duplicate=0,
        unauthorized=0,
        stale=0,
        lost=0,
        after_stop=0,
        sensitive=0,
        passed=True,
    )


async def run_one(name, path, now=None):
    if name in ("channel.no_config", "channel.auth", "channel.bad_secret"):
        active = name != "channel.no_config"
        state = Runtime(path, policy(active), b"P" * 32, "synthetic")
        mock = Channel(reject=name == "channel.bad_secret")
        n = []

        def connector():
            n.append(True)
            return mock

        task = asyncio.create_task(state.run({}, connector))
        if name == "channel.auth":
            await asyncio.wait_for(mock.replied.wait(), 2)
            for _ in range(60):
                if state.ledger.stats().get("accepted"):
                    break
                await asyncio.sleep(0.001)
            state.stop()
        await asyncio.wait_for(task, 3)
        require(len(n) == int(active))
        require(
            state.ledger.stats() == ({"accepted": 1} if name == "channel.auth" else {})
        )
        if name == "channel.bad_secret":
            require(state.ledger.disabled)
        if name == "channel.auth":
            require(
                len(mock.seen) == 1 and mock.seen[0]["headers"] == {"req_id": "in-now"}
            )
            require(state.beats == 1 and not state.ledger.session)
        result = summary(name, mock.seen, state.ledger.stats())
        state.ledger.close()
        return result
    seen = []
    calls = []
    made = {"red": 1, "blue": 8}
    directory = {}

    def at():
        return time.time() if now is None else now

    async def fake(e):
        who = e.route
        before = made[who]
        calls.append(who)
        await asyncio.sleep(0)
        if name == "desk.revoke":
            directory[e.subject] = ()
        if name == "desk.replace":
            made[who] += 1

        async def check():
            return made[who] == before

        return Answer(f"{who}-{before}", check)

    def new():
        a = Host(
            Ledger(path / "data"),
            b"S" * 32,
            "org",
            "synthetic",
            directory=directory,
            help_enabled=name.startswith("desk."),
            assistant=fake,
            clock=at,
        )
        for uid in made:
            directory[a.subject(uid)] = (uid,)
        return a

    a = new()

    async def sender(frame):
        require(set(frame) == {"cmd", "headers", "body"} and frame["cmd"] == wire.REPLY)
        require(set(frame["headers"]) == {"req_id"})
        require(
            set(frame["body"]) == {"msgtype", "stream"}
            and frame["body"]["msgtype"] == "stream"
        )
        require(frame["body"]["stream"]["finish"] is True)
        req = frame["headers"]["req_id"]
        seen.append((req, frame["body"]["stream"]["content"]))
        if name == "reply.reply_lost":
            raise TimeoutError()
        return dict(
            headers={"req_id": req if name != "reply.wrong_ack" else "wrong"}, errcode=0
        )

    def call(frame=None, epoch=None, ns="org"):
        frame = frame or synthetic(create_time=int(at()))
        return a.receive(frame, a.log.epoch if epoch is None else epoch, ns, sender)

    require(a.log.start())
    epoch = a.log.epoch
    if name == "channel.old_connection":
        require(a.log.renew() and a.log.start())
        await call(synthetic(message="old"), epoch)
        await call(synthetic(message="current"))
        require(seen == [("in-current", TODAY)])
    elif name == "channel.second_owner":
        with hold(path):
            try:
                with hold(path):
                    raise AssertionError()
            except BlockingIOError:
                pass
            await asyncio.gather(call(), call())
        require(len(seen) == 1)
    elif name == "channel.stop":
        require(a.log.renew(stop=True))
        await call()
        a.log.close()
        a = new()
        require(not a.log.start())
        await call(synthetic(message="late"))
    elif name == "identity.not_listed":
        await call(synthetic("outside"))
    elif name == "identity.wrong_bot":
        await call(synthetic(aibotid="false"))
    elif name == "identity.wrong_company":
        await call(ns="outside")
    elif name == "identity.group":
        await call(synthetic(chattype="group"))
    elif name == "identity.ambiguous":
        directory[a.subject("red")] = ("red", "blue")
        await call()
        require(a.metrics["ambiguous"] == 1)
    elif name == "identity.stale":
        for offset in (-200, 32):
            await call(synthetic(create_time=int(at()) + offset))
        frame = synthetic()
        del frame["body"]["msgid"]
        await call(frame)
    elif name in ("reply.today", "reply.callback_url"):
        frame = synthetic(create_time=int(at()))
        if name.endswith("url"):
            frame["body"].update(response_url="https://invalid.test", chatid="other")
        await call(frame)
        require(seen == [("in-x", TODAY)])

    elif name in ("reply.replay", "reply.reply_lost", "reply.wrong_ack"):
        second = synthetic()
        second["headers"]["req_id"] = "in-replay"
        await asyncio.gather(call(), call(second))
        a.log.close()
        a = new()
        require(a.log.start())
        await call()
        require(seen == [("in-x", TODAY)])
        require(
            a.log.stats() == {("accepted" if name == "reply.replay" else "unknown"): 1}
        )
    elif name == "reply.disabled_features":
        await call(synthetic(text="/上交 测试"))
        await call(synthetic(msgtype="file", message="z"))
        await call(synthetic(text="hello", message="k"))
    elif name == "desk.short_task":
        await call(synthetic(text="翻译：你好！"))
        require(seen == [("in-x", "Hello!")])
    elif name == "desk.two_users":
        await asyncio.gather(
            *(call(synthetic(uid, uid, "请核对我的文件")) for uid in made)
        )
        require(
            sorted(calls) == ["blue", "red"]
            and sorted(seen) == [("in-blue", "blue-8"), ("in-red", "red-1")]
        )
    elif name in ("desk.revoke", "desk.replace"):
        await call(synthetic(text="核实我的资料"))
        await call(synthetic(text="再看一次"))
        require(calls == ["red"] and seen == [] and a.log.stats() == {"withheld": 1})
    elif name == "desk.write":
        await call(synthetic(text="请你确认出货并修改ERP"))
        require(seen == [("in-x", READ_ONLY)])
    elif name == "desk.erp_off":
        await call(synthetic(text="查库存 A"))
        require(seen == [("in-x", NOT_CONNECTED)])
    else:
        raise ValueError(name)
    if name not in ("desk.two_users", "desk.replace", "desk.revoke"):
        require(not calls)
    if name.startswith("identity.") or name in (
        "channel.stop",
        "reply.disabled_features",
    ):
        require(not seen and not a.log.stats())
    result = summary(name, seen, a.log.stats())
    a.log.close()
    for f in path.iterdir():
        if f.is_file():
            require(
                all(
                    marker not in f.read_bytes()
                    for marker in (b"in-x", b"blue-8", TODAY.encode(), b"invalid.test")
                )
            )
    return result


def once(name, now=None):
    with tempfile.TemporaryDirectory() as p:
        return asyncio.run(run_one(name, Path(p), now))


def passive(app, directory):
    return once("reply.today", app.now())


def exercise():
    import qa_wecom_outbox

    p = Path(__file__).parent / "docs/prytaneia/wecom-pilot.synthetic.json"
    cases = json.loads(p.read_bytes())["cases"]
    rows = [
        once(c["id"])
        for c in cases
        if not c["id"].startswith(("central.", "recovery."))
    ]
    rows.extend(qa_wecom_outbox.run_cases(passive))
    actual = {c["id"]: c for c in rows}
    require(len(actual) == len(rows) == len(cases) == 36)
    for c in cases:
        n = c["id"]
        if not all(actual[n][k] == c["expected"][k] for k in ["replies", "notices"]):
            raise AssertionError(n)
    return rows


if __name__ == "__main__":
    for row in exercise():
        print(json.dumps(row, sort_keys=True))
