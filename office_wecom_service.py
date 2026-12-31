"""Single central holder. No employee session, URLs or message text in operational logs."""

import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import os
import random
import re
import secrets
import stat
import time

import office_wecom_wire as wire
from office_wecom_intake import Host, Ledger


def private(f):
    attr = f.lstat()
    if (
        attr.st_uid != os.geteuid()
        or not stat.S_ISREG(attr.st_mode)
        or attr.st_mode & 0o077
        or attr.st_nlink != 1
    ):
        raise wire.ProtocolFailure()


def write(f, data, replace=False):
    raw = f.with_name("." + secrets.token_hex(12))
    try:
        with os.fdopen(
            os.open(raw, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600),
            "wb",
        ) as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if replace:
            os.replace(raw, f)
        else:
            os.link(raw, f)
            raw.unlink()
        d = os.open(f.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(d)
        finally:
            os.close(d)
    finally:
        raw.unlink(missing_ok=True)


@contextmanager
def hold(home):
    m = home.lstat()
    if not stat.S_ISDIR(m.st_mode) or m.st_uid != os.geteuid() or m.st_mode & 0o077:
        raise wire.ProtocolFailure()
    fd = os.open(home / "holder", os.O_NOFOLLOW | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_NB | fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def seed(home):
    # If receipts exist, a lost identity key must never turn replay into new mail.
    f = home / "domain.key"
    if not f.exists() and not (home / "receipts.db").exists():
        write(f, secrets.token_bytes(32))
    private(f)
    raw = f.read_bytes()
    if len(raw) != 32:
        raise wire.ProtocolFailure()
    return raw


class Runtime:
    def __init__(self, home, policy, secret, bot, *, readonly=None, assistant=None, natural=None):
        self.home = home
        self.policy = policy
        self.halt = asyncio.Event()
        self.stopped = False
        self.ledger = Ledger(home / "receipts.db")
        # A local unit test may inject a direct text peer into Host. The
        # service needs a verified adapter and an explicit opt-in policy.
        if (policy.get("language") is not True or not callable(getattr(natural, "turn", None))
                or not callable(getattr(natural, "negotiate", None))):
            natural = None
        self.lane = Host(
            self.ledger,
            secret,
            "single-corporate-bot-v1",
            bot,
            members=policy["members"],
            help_enabled=policy["qa"],
            allowed=self.allowed,
            readonly=readonly if policy["erp"] else None,
            assistant=assistant,
            natural=natural,
            natural_enabled=lambda: self.policy.get("language") is True,
            group=self.enrol,
        )
        self.beats = 0
        self.linked = 0
        self.reconnects = 0
        self.state = "starting"
        self.pause = 0

    def allowed(self):
        if self.halt.is_set() or (self.home / "disabled").exists():
            return False
        return self.policy["connect"] and self.policy["passive"]

    def enrol(self, text, chat, when):
        # One operator-authenticated destination proof only. Does not reply or grant membership.
        proof = self.policy.get("destination")
        marks = self.lane.metrics
        if not proof or not re.fullmatch(r"[!-~]{1,256}", chat):
            marks["room_invalid"] += 1
            return
        now = time.time()
        if not proof["start"] <= when <= now + 3 or now > proof["end"]:
            marks["room_late"] += 1
            return
        # Some clients retain the @mention, a greeting or a separator.
        # Accept only the owner-provided challenge, never the room name.
        normalized = re.sub(r"[\s\u200b-\u200f\u2060\ufeff]", "", text)
        if proof.get("spoken"):
            # A human-friendly alternative. The text digest is the proof,
            # not a room name or the asking user's display name. Require
            # an exact challenge, allowing only an SDK mention and punctuation.
            phrase = re.sub(r"^@[^@]{1,80}?(?=领安装包)", "", normalized)
            phrase = phrase.strip("「」“”‘’：:。.!！,，\"'【】")
            if re.fullmatch(r"领安装包[0-9]{8}", phrase):
                if hmac.compare_digest(
                    hashlib.sha256(phrase.encode()).hexdigest(), proof["spoken"]
                ):
                    self._remember(chat, now, proof["spoken"])
                    return
            # An incomplete registration request must never authorize delivery.
            # Keep only one short-lived pending room handle on the protected host
            # for the operator to match independently. No content, sender or names.
            if re.fullmatch(r"(领安装包|登记销售群)[0-9]{0,8}", phrase):
                if proof["start"] <= now <= proof["start"] + 3600:
                    self._remember(chat, now, proof["spoken"], pending=True)
                    marks["room_pending"] += 1
                return
        keys = re.findall(
            r"(?<![A-Za-z0-9])[A-Za-z0-9]{14,48}(?![A-Za-z0-9])", normalized
        )
        keys += re.findall(r"(?<![A-Za-z0-9])[A-Za-z0-9]{14,48}(?![A-Za-z0-9])", text)
        if normalized.startswith("@") and re.fullmatch(
            r"@[^\x00-\x1f]{1,60}[A-Za-z0-9]{20}", normalized
        ):
            keys.append(normalized[-20:])
        keys += re.findall(
            r"登记销售群[：:「『“\"']?([A-Za-z0-9]{14,48})(?![A-Za-z0-9])", normalized
        )
        if not any(
            hmac.compare_digest(hashlib.sha256(k.encode()).hexdigest(), proof["sha256"])
            for k in set(keys)
        ):
            marks["room_unmatched"] += 1
            return
        self._remember(chat, now, proof["sha256"])

    def _remember(self, chat, now, digest, *, pending=False):
        out = self.home / ("pending.room" if pending else "sales.destination")
        if not out.exists():
            write(
                out,
                wire.encode(
                    {"chat": chat, "enrolled": int(now), "challenge": digest}
                ).encode(),
            )
        elif wire.decode(out.read_bytes()).get("chat") != chat:
            write(
                self.home / ("pending.conflict" if pending else "ambiguous"),
                b"1",
                replace=True,
            )

    def record(self, state):
        self.state = state
        proof = self.policy.get("destination")
        if (
            not proof
            or time.time() > proof["start"] + 3600
            or (self.home / "sales.destination").exists()
        ):
            for name in ("pending.room", "pending.conflict"):
                (self.home / name).unlink(missing_ok=True)
        write(
            self.home / "health.json",
            wire.encode(
                dict(
                    state=state,
                    epoch=self.ledger.epoch,
                    connected_since=self.linked,
                    updated=int(time.time()),
                    beats=self.beats,
                    cycles=self.reconnects,
                    dialogue_ready=(self.lane.natural is not None and self.lane.enabled
                                    and self.lane.members and self.allowed() is True
                                    and self.policy.get("language") is True),
                    totals=self.ledger.stats(),
                    counters=dict(self.lane.metrics),
                    destination=(self.home / "sales.destination").is_file()
                    and not (self.home / "ambiguous").exists(),
                )
            ).encode(),
            True,
        )

    def stop(self):
        self.halt.set()

    def disable(self):
        self.stop()
        write(self.home / "disabled", b"1", replace=True)
        self.stopped = True
        self.ledger.renew(stop=True)

    async def run(self, auth, connect):
        if self.ledger.disabled or not self.allowed():
            self.record("disabled")
            return
        failures = 0
        while self.allowed():
            try:
                self.record("connecting")
                async with connect() as ws:
                    await wire.control(ws, wire.SUBSCRIBE, auth)
                    if not self.allowed() or not self.ledger.start():
                        break
                    self.linked = int(time.time())
                    self.record("subscribed")
                    link = Link(self, ws)
                    await link.serve()
                    return
            except wire.Replaced:
                self.disable()
                self.record("replaced")
                return
            except wire.Rejected:
                self.disable()
                self.record("refused")
                return
            except Exception:
                if self.linked and time.time() - self.linked >= 90:
                    failures = 0
                failures += 1
                self.reconnects += 1
                self.linked = 0
                self.record("offline")
            finally:
                if not self.ledger.disabled:
                    self.ledger.renew()
            if not self.allowed():
                break
            delay = min(90, 2 ** min(7, failures)) + random.uniform(0.1, 1.5)
            try:
                await asyncio.wait_for(self.halt.wait(), delay)
            except asyncio.TimeoutError:
                pass


class Link:
    def __init__(self, runtime, socket):
        self.site, self.ws = runtime, socket
        self.epoch = runtime.ledger.epoch
        self.pending = {}
        self.work = set()
        self.broken = False

    def current(self):
        return (
            not self.broken
            and self.site.allowed()
            and self.site.ledger.current(self.epoch)
        )

    async def submit(self, frame):
        if not self.current():
            raise wire.ProtocolFailure()
        req = wire.request_id(frame)
        if req in self.pending or frame["cmd"] not in (wire.REPLY, wire.PING):
            raise wire.ProtocolFailure()
        fut = asyncio.get_running_loop().create_future()
        self.pending[req] = fut
        try:
            await self.ws.send(wire.encode(frame))
            reply = await fut
            if not self.current():
                raise wire.ProtocolFailure()
            return reply
        finally:
            self.pending.pop(req, None)

    def done(self, task):
        self.work.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self.broken = True

    async def read(self):
        while self.current():
            frame = wire.decode(await self.ws.recv())
            if wire.takeover(frame):
                raise wire.Replaced()
            if "cmd" not in frame:
                future = self.pending.get(wire.request_id(frame))
                if future and not future.done():
                    future.set_result(frame)
                continue
            if frame.get("cmd") != wire.CALLBACK:
                continue
            if len(self.work) >= 16:
                self.site.lane.metrics["overflow"] += 1
                continue
            lane = self.site.lane
            task = asyncio.create_task(
                lane.receive(frame, self.epoch, lane.namespace, self.submit)
            )
            self.work.add(task)
            task.add_done_callback(self.done)
        if self.broken:
            raise wire.ProtocolFailure()

    async def pulse(self):
        while self.current():
            rid = wire.ticket(wire.PING)
            async with asyncio.timeout(9):
                result = await self.submit(
                    {"cmd": wire.PING, "headers": {"req_id": rid}}
                )
            wire.ack(result, rid)
            self.site.beats += 1
            self.site.record("online")
            for _ in range(25):
                if self.broken:
                    raise wire.ProtocolFailure()
                if not self.current():
                    return
                await asyncio.sleep(1)
        if self.broken:
            raise wire.ProtocolFailure()

    async def serve(self):
        tasks = [
            asyncio.create_task(f())
            for f in (self.pulse, self.read, self.site.halt.wait)
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.broken = True
            self.site.ledger.session = False
            cancel = [*self.work, *tasks]
            for task in cancel:
                task.cancel()
            await asyncio.gather(*cancel, return_exceptions=True)
