"""Private Windows intake rehearsal. Explicitly mounted by office_desk_lab only.

Office owns authentication, transactions, audit, private workspace and deduplication.
A non-formal source stays private. Nothing here registers a document, publishes a
version, sends a message, creates an ERP grant or resumes an interrupted attempt.
"""

from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
from pathlib import PurePath
import re

from central import RevisionSignal, encode
from office_files import fail, scalar, sha


LIMIT = 1 << 20
TEXT_BYTES = 9000
FORMATS = {".txt", ".md", ".csv", ".tsv"}
PRIVATE = {".docx", ".xlsx", ".pptx", ".pdf", ".jpg", ".jpeg", ".png"}
START = "desk.accept"
END = "desk.result"
TTL = 8 * 3600


def _id(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{32}", value):
        fail(400, "Invalid request ID")
    return value


def _digest(data):
    return sha(encode(data).encode())


def _extract(files):
    if not isinstance(files, list) or len(files) > 4:
        fail(400, "Select up to four files")
    summary, texts, total = [], [], 0
    for f in files:
        if not isinstance(f, dict) or set(f) != {"name", "body"}:
            fail(400)
        name = scalar(f["name"], 140)
        ext = PurePath(name).suffix.lower()
        if (
            re.search(r'[\\/:*?"<>|\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', name)
            or ext not in FORMATS | PRIVATE
        ):
            fail(400, "Unsupported document")
        if not isinstance(f["body"], str):
            fail(400)
        try:
            data = b64decode(f["body"], validate=True)
        except ValueError:
            fail(400, "Invalid document data")
        total += len(data)
        if not data or total > LIMIT or b64encode(data).decode() != f["body"]:
            fail(413, "Invalid or oversized intake")
        summary.append(dict(name=name, digest=sha(data), size=len(data)))
        if ext in FORMATS and total <= TEXT_BYTES:
            try:
                text = data.decode("utf-8-sig")
                if text.strip() and "\0" not in text:
                    texts.append(text)
            except UnicodeDecodeError:
                pass
    # Never answer a question using an unannounced subset or truncated file.
    readable = len(texts) == len(files)
    for row in summary:
        row["readable"] = readable
    return summary, texts if readable else None


def confirmation(actor, backend, request, summary, basis):
    return _digest(
        [
            actor,
            backend,
            request["id"],
            request["parent"],
            request["question"],
            basis,
            [[x["name"], x["digest"]] for x in summary],
        ]
    )


@dataclass
class Attempt:
    actor: str
    nonce: str
    auth: str
    expires: float
    adapter: str
    signal: RevisionSignal


class Desk:
    def __init__(self, app):
        self.app = app
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="private-desk")
        self.live = {}
        self.stopping = False

    def close(self):
        with self.app.cv:
            self.stopping = True
            for turn in self.live.values():
                turn.signal.revoke("shutdown")
        self.pool.shutdown(wait=True)

    def _read(self, actor, op, nonce):
        row = self.app.one(
            "SELECT reply FROM receipts WHERE actor=? AND op=? AND nonce=?",
            (actor, op, nonce),
        )
        return json.loads(row[0]) if row else None

    def _stored(self, actor, raw, expires):
        data = encode(raw).encode()
        self.app._check_workspace(actor, len(data))
        return self.app._insert_workspace(
            actor, "Hestia AI · 私人演练", data, sha(data), len(data), expires
        )

    def _task(self, actor, nonce):
        record = self._read(actor, START, _id(nonce))
        if not record:
            fail()
        if record["expires"] <= self.app.now():
            fail(410, "Expired private task")
        return record

    def _view(self, actor, nonce, *, with_text=False):
        ack = self._task(actor, nonce)
        result = self._read(actor, END, nonce)
        request = json.loads(self.app.workspace_get(actor, ack["item"]))
        public = {k: request[k] for k in ("id", "parent", "question", "files")}
        public.update(
            {k: ack[k] for k in ("created", "basis", "pin", "adapter", "expires")}
        )
        if (
            with_text
            and request["files"]
            and all(f.get("readable") is True for f in request["files"])
        ):
            # Never return raw containers, paths or a partial extraction. Only the
            # owner can ask for the exact text bound to their original request.
            summary, texts = _extract(
                json.loads(self.app.workspace_get(actor, ack["source"]))
            )
            if texts is None or summary != request["files"]:
                fail(409, "Source record changed")
            public["files"] = [
                {**info, "excerpt": text} for info, text in zip(summary, texts)
            ]
        if result:
            public.update(json.loads(self.app.workspace_get(actor, result["item"])))
        else:
            public["state"] = "running" if (actor, nonce) in self.live else "unknown"
        return public

    def _records(self, actor):
        for r in self.app.db.execute(
            "SELECT nonce,reply FROM receipts WHERE actor=? AND op=? ORDER BY rowid DESC",
            (actor, START),
        ):
            if json.loads(r["reply"])["expires"] > self.app.now():
                yield self._view(actor, r["nonce"])

    def _current(self, attempt):
        a = self.app
        with a.cv:
            return bool(
                not self.stopping
                and not attempt.signal.is_set()
                and attempt.expires > a.now()
                and a.engine.name == attempt.adapter
                and self.live.get((attempt.actor, attempt.nonce)) is attempt
                and a.one(
                    "SELECT 1 FROM auth WHERE person=? AND token=? AND expires>?",
                    (attempt.actor, attempt.auth, a.now()),
                )
            )

    def _finish(self, actor, nonce, expires, state, text="", steps=()):
        if self._read(actor, END, nonce):
            fail(409, "Task already settled")
        now = self.app.now()
        outcome = dict(state=state, answer=text, steps=list(steps), finished=now)
        item = self._stored(actor, outcome, expires)
        self.app.remember(
            actor, END, nonce, [state, _digest(outcome)], lambda: dict(item=item)
        )
        self.app.event("desk-" + state, nonce, actor)

    def _run(self, turn, job):
        a = self.app
        key = (turn.actor, turn.nonce)
        try:
            try:
                if not self._current(turn):
                    return
                answer = a.engine.generate(job, lambda: self._current(turn))
                scalar(answer, 32000).encode()
                state = "answered"
            except Exception:
                state, answer = "review", ""
            with a.tx():
                if self._current(turn):
                    a._valid_until(turn.expires)
                    self._finish(
                        *key, turn.expires, state, answer, job.get("_codex_steps", ())
                    )
        finally:
            with a.cv:
                self.live.pop(key, None)
                a.cv.notify_all()

    def _submit(self, actor, auth, request):
        if set(request) != {"id", "parent", "question", "basis", "files", "pin"}:
            fail(400)
        a = self.app
        nonce = _id(request["id"])
        parent = request["parent"]
        if parent != "":
            _id(parent)
        question = scalar(request["question"], 1600)
        if not isinstance(request["pin"], str) or not re.fullmatch(
            "[0-9a-f]{64}", request["pin"]
        ):
            fail(400)
        summary, texts = _extract(request["files"])
        with a.cv:
            turn = None
            with a.tx():
                token = a.one(
                    "SELECT expires FROM auth WHERE token=? AND person=? AND expires>?",
                    (auth, actor, a.now()),
                )
                if not token:
                    fail(401)
                # Previously attempted IDs are never relaunched, even after a crash.
                _, old = a._receipt(actor, START, nonce, request)
                if old:
                    self._task(actor, nonce)
                    return dict(id=nonce, pin=old["pin"])
                if self.stopping or len(self.live) >= 16:
                    fail(429)
                expires = min(a.now() + TTL, token[0])
                basis = nonce
                if parent:
                    prev = self._view(actor, parent)
                    if prev["state"] not in ("answered", "review", "stored"):
                        fail(409, "Parent result is not known")
                    expires = min(expires, prev["expires"])
                    if not request["files"]:
                        basis = prev["basis"]
                        original = self._task(actor, basis)
                        inherited = json.loads(
                            a.workspace_get(actor, original["source"])
                        )
                        summary, texts = _extract(inherited)
                        expires = min(expires, original["expires"])
                pin = confirmation(actor, a.engine.name, request, summary, basis)
                if pin != request["pin"] or request["basis"] != basis:
                    fail(409, "Preview changed")
                a._valid_until(expires)
                payload = {k: request[k] for k in ("id", "parent", "question")}
                item = self._stored(actor, dict(**payload, files=summary), expires)
                source = (
                    self._stored(actor, request["files"], expires)
                    if basis == nonce
                    else original["source"]
                )
                ack = dict(
                    item=item,
                    pin=pin,
                    created=a.now(),
                    adapter=a.engine.name,
                    expires=expires,
                    source=source,
                    basis=basis,
                )
                a.remember(actor, START, nonce, request, lambda: ack)
                a.event("desk-accepted", nonce, actor)
                if texts is None or a.engine.name == "off":
                    self._finish(actor, nonce, expires, "stored")
                else:
                    turn = Attempt(
                        actor, nonce, auth, expires, a.engine.name, RevisionSignal(a.cv)
                    )
            if turn:
                job = dict(
                    question=question,
                    topics=["document"] if texts else [],
                    facts=[dict(text=text, topic="document") for text in texts],
                    _revoked=turn.signal,
                )
                self.live[actor, nonce] = turn
                try:
                    self.pool.submit(self._run, turn, job)
                except Exception:
                    self.live.pop((actor, nonce), None)
                    raise
            return dict(id=nonce, pin=pin)

    def handle(self, actor, auth, op, data):
        if not isinstance(data, dict):
            fail(400)
        if op == "submit":
            # File validation runs outside the write lock.
            return self._submit(actor, auth, data)
        a = self.app
        with a.cv:
            # Check again under the same lock as the requested operation.
            row = a.one(
                "SELECT expires FROM auth WHERE token=? AND person=? AND expires>?",
                (auth, actor, a.now()),
            )
            if not row:
                fail(401)
            if op == "session" and not data:
                return dict(
                    format="hestia-lab/1",
                    employee=actor,
                    adapter=a.engine.name,
                    expires=row[0],
                )
            if op == "history" and not data:
                # Limit metadata independently of the length of answers.
                rows = []
                for row in self._records(actor):
                    rows.append(
                        {
                            k: row[k]
                            for k in (
                                "id",
                                "parent",
                                "state",
                                "created",
                                "question",
                                "expires",
                            )
                        }
                    )
                    if len(rows) == 100:
                        break
                return rows
            if op == "task" and set(data) == {"id"}:
                return self._view(actor, data["id"], with_text=True)
            if op == "stop" and set(data) == {"id"}:
                nonce = _id(data["id"])
                turn = self.live.get((actor, nonce))
                if not turn:
                    fail(409, "Check original result")
                with a.tx():
                    record = self._task(actor, nonce)
                    self._finish(actor, nonce, record["expires"], "cancelled")
                turn.signal.revoke("cancelled")
                return dict(id=nonce)
            fail(404)
