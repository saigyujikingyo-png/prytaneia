"""One central subject, two desks. Durable task scheduling; Python standard library."""
import json
import re
import sqlite3
import threading
from pathlib import Path


class Rejected(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Obsolete(Exception):
    pass


class RevisionSignal(threading.Event):
    reason = None

    def __init__(self, authority=None):
        super().__init__()
        # Office commits and withdrawal signals run under the same condition.
        self.dispatch_lock = authority if authority is not None else threading.RLock()

    def revoke(self, reason):
        with self.dispatch_lock:
            self.reason = reason
            self.set()


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def ident(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}", value):
        raise Rejected(400, "Expected an identifier of 1 to 80 ASCII characters")
    return value


def integer(value, minimum=0):
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise Rejected(400, "Expected a nonnegative integer in range")
    return value


def validated(raw):
    if not isinstance(raw, dict):
        raise Rejected(400, "Expected a command object")
    data = dict(raw)
    op = data.get("op")
    if op == "say":
        data.setdefault("confirmed", False)
    elif op == "ask":
        data.setdefault("confirmation", None)
    common = {"id", "op"}
    fields = {"say": {"case", "topic", "scope", "text", "expected", "confirmed"},
              "ask": {"case", "topics", "text", "wait", "confirmation"}, "close": {"task"}}
    if not isinstance(op, str) or op not in fields or set(data) != common | fields[op]:
        raise Rejected(400, "Unknown operation, missing or unexpected fields")
    ident(data["id"])
    if op == "close":
        integer(data["task"], 1)
        return data
    ident(data["case"])
    if not isinstance(data["text"], str) or not 0 < len(data["text"].strip()) <= 4000:
        raise Rejected(400, "Expected nonempty text, at most 4000 characters")
    if op == "say":
        ident(data["topic"])
        integer(data["expected"])
        if data["scope"] not in ("team", "me"):
            raise Rejected(400, "scope must be team or me")
        if type(data["confirmed"]) is not bool:
            raise Rejected(400, "confirmed must be boolean")
    else:
        topics = data["topics"]
        if not isinstance(topics, list) or not 1 <= len(topics) <= 12:
            raise Rejected(400, "Expected 1 to 12 topic identifiers")
        data["topics"] = sorted(ident(k) for k in topics)
        if len(set(topics)) != len(topics) or type(data["wait"]) is not bool:
            raise Rejected(400, "Repeated topics or invalid wait flag")
        gate = data["confirmation"]
        if gate is not None and (not isinstance(gate, dict) or set(gate) != {"topic", "author"}
                                 or gate["topic"] not in topics or gate["author"] not in ("sales", "procurement")):
            raise Rejected(400, "Confirmation must name a watched topic and a known desk")
    return data


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(
 id INTEGER PRIMARY KEY, subject TEXT NOT NULL, topic TEXT NOT NULL, audience TEXT NOT NULL,
 author TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS event_heads ON events(subject,topic,audience,id);
CREATE TABLE IF NOT EXISTS confirmations(event INTEGER PRIMARY KEY REFERENCES events(id));
CREATE TABLE IF NOT EXISTS tasks(
 id INTEGER PRIMARY KEY, owner TEXT NOT NULL, subject TEXT NOT NULL, question TEXT NOT NULL,
 wait_all INTEGER NOT NULL, version INTEGER NOT NULL, state TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS task_state ON tasks(state,id);
CREATE TABLE IF NOT EXISTS interests(
 task INTEGER NOT NULL REFERENCES tasks(id), topic TEXT NOT NULL, PRIMARY KEY(task,topic));
CREATE INDEX IF NOT EXISTS by_topic ON interests(topic,task);
CREATE TABLE IF NOT EXISTS wait_confirmations(
 task INTEGER PRIMARY KEY REFERENCES tasks(id), topic TEXT NOT NULL, author TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attempts(
 id INTEGER PRIMARY KEY, task INTEGER NOT NULL REFERENCES tasks(id), version INTEGER NOT NULL,
 state TEXT NOT NULL, evidence TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS mail(
 id INTEGER PRIMARY KEY, task INTEGER NOT NULL REFERENCES tasks(id), owner TEXT NOT NULL,
 version INTEGER NOT NULL, kind TEXT NOT NULL, replaces INTEGER, text TEXT NOT NULL,
 evidence TEXT NOT NULL, UNIQUE(task,version));
CREATE TABLE IF NOT EXISTS commands(
 actor TEXT NOT NULL, nonce TEXT NOT NULL, body TEXT NOT NULL, reply TEXT NOT NULL,
 PRIMARY KEY(actor,nonce));
"""


class Central:
    """A single process owns the SQLite file. Inference and socket waits run outside the state lock."""

    def __init__(self, path, engine, workers=2):
        administrative = workers == 0 and hasattr(self, "_install_alpha")
        if not administrative and not 1 <= workers <= 16:
            raise ValueError("A serving worker count must be in 1..16")
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = path.exists() and path.stat().st_size > 0
        self.cv = threading.Condition()
        self.stopping = False
        self.engine = engine
        self.native_claims = {}
        self.db = sqlite3.connect(path, timeout=0.4, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        try:
            db = self.db
            db.execute("PRAGMA locking_mode=EXCLUSIVE")
            db.execute("BEGIN EXCLUSIVE")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone()
            if app != 0x47434F31 and (app != 0 or tables):
                raise ValueError("This database belongs to another application")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            schema_version = getattr(self, "_office_schema_version", 0)
            if version > schema_version:
                raise ValueError("Unsupported database version for this service")
            db.execute("PRAGMA application_id=0x47434F31")
            db.commit()
            if existing and version < schema_version and hasattr(self, "_backup_legacy"):
                self._backup_legacy(path)
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(SCHEMA)
            if hasattr(self, "_install_alpha"):
                self._install_alpha(path, existing)
            with db:
                db.execute("INSERT OR IGNORE INTO settings VALUES('engine',?)", (engine.name,))
                if not hasattr(self, "_install_alpha") and db.execute("SELECT value FROM settings WHERE name='engine'").fetchone()[0] != engine.name:
                    raise ValueError("This data directory is bound to a different backend or model ID")
                db.execute("UPDATE attempts SET state='abandoned_restart' WHERE state='running'")
                db.execute("UPDATE tasks SET state='queued' WHERE state='running'")
        except BaseException:
            self.db.close()
            raise
        self.workers = [threading.Thread(target=self._worker, name=f"central-{i}", daemon=True)
                        for i in range(workers)]
        for thread in self.workers:
            thread.start()

    def stop(self):
        with self.cv:
            self.stopping = True
            for _, revoked in self.native_claims.values():
                revoked.revoke("stop")
            self.cv.notify_all()
        for thread in self.workers:
            thread.join()
        self.db.close()

    def _facts(self, actor, subject, topics=None):
        args = [subject, "team", actor]
        extra = ""
        if topics:
            extra = " AND topic IN (" + ",".join("?" for _ in topics) + ")"
            args.extend(topics)
        sql = ("SELECT id,topic,audience,author,text, EXISTS(SELECT 1 FROM confirmations "
               "WHERE event=events.id) AS confirmed FROM events WHERE id IN "
               "(SELECT MAX(id) FROM events WHERE subject=? AND audience IN (?,?)" + extra +
               " GROUP BY topic,audience) ORDER BY topic,audience")
        return [dict(row) for row in self.db.execute(sql, args)]

    def facts(self, actor, subject):
        with self.cv:
            return self._facts(actor, ident(subject))

    def command(self, actor, raw):
        data = validated(raw)
        body = encode(data)
        with self.cv:
            with self.db:
                old = self.db.execute("SELECT body,reply FROM commands WHERE actor=? AND nonce=?",
                                      (actor, data["id"])).fetchone()
                if old:
                    if old["body"] != body:
                        raise Rejected(409, "This command ID already belongs to a different payload")
                    self._signal_changes()
                    self.cv.notify_all()
                    return json.loads(old["reply"])
                if data["op"] == "say":
                    reply = self._say(actor, data)
                elif data["op"] == "ask":
                    cursor = self.db.execute(
                        "INSERT INTO tasks(owner,subject,question,wait_all,version,state) "
                        "VALUES(?,?,?,?,1,'queued')", (actor, data["case"], data["text"], data["wait"]))
                    task = cursor.lastrowid
                    self.db.executemany("INSERT INTO interests VALUES(?,?)",
                                        [(task, topic) for topic in data["topics"]])
                    gate = data["confirmation"]
                    if gate:
                        self.db.execute("INSERT INTO wait_confirmations VALUES(?,?,?)",
                                        (task, gate["topic"], gate["author"]))
                    reply = {"task": task}
                else:
                    task = data["task"]
                    self._owned(actor, task)
                    self.db.execute("UPDATE tasks SET state='closed' WHERE id=?", (task,))
                    reply = {"task": task, "closed": True}
                self.db.execute("INSERT INTO commands VALUES(?,?,?,?)",
                                (actor, data["id"], body, encode(reply)))
            self._signal_changes()
            self.cv.notify_all()
            return reply

    def _signal_changes(self):
        for task_id, (claimed, revoked) in tuple(self.native_claims.items()):
            row = self.db.execute("SELECT state,version FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None or row[0] != "running" or row[1] != claimed:
                revoked.revoke("close" if row and row[0] == "closed" else "revision")

    def _say(self, actor, data):
        audience = "team" if data["scope"] == "team" else actor
        key = (data["case"], data["topic"], audience)
        found = self.db.execute("SELECT MAX(id) FROM events WHERE subject=? AND topic=? AND audience=?",
                                key).fetchone()[0] or 0
        if found != data["expected"]:
            raise Rejected(409, f"Source revision is {found}; read the current fact and reconcile")
        cur = self.db.execute("INSERT INTO events(subject,topic,audience,author,text) VALUES(?,?,?,?,?)",
                              (*key, actor, data["text"]))
        if data["confirmed"]:
            self.db.execute("INSERT INTO confirmations VALUES(?)", (cur.lastrowid,))
        self.db.execute(
            "UPDATE tasks SET version=version+1, state=CASE WHEN state='running' THEN state "
            "ELSE 'queued' END WHERE state!='closed' AND subject=? AND (?='team' OR owner=?) "
            "AND id IN (SELECT task FROM interests WHERE topic=?)",
            (data["case"], audience, actor, data["topic"]))
        return {"event": cur.lastrowid}

    def _owned(self, actor, task):
        row = self.db.execute("SELECT * FROM tasks WHERE id=? AND owner=?", (task, actor)).fetchone()
        if not row:
            raise Rejected(404, "Unknown task for this desk")
        return row

    def task(self, actor, task):
        with self.cv:
            row = dict(self._owned(actor, integer(task, 1)))
            attempts = self.db.execute("SELECT version,state,evidence,detail FROM attempts "
                                       "WHERE task=? ORDER BY id", (task,))
            row["attempts"] = [dict(a, evidence=json.loads(a["evidence"])) for a in attempts]
            return row

    def inbox(self, actor, after):
        with self.cv:
            rows = self.db.execute("SELECT * FROM mail WHERE owner=? AND id>? ORDER BY id LIMIT 100",
                                   (actor, integer(after)))
            return [dict(r, evidence=json.loads(r["evidence"])) for r in rows]

    def _claim(self):
        with self.cv:
            while not self.stopping:
                with self.db:
                    if hasattr(self, "_tick"):
                        self._tick()
                    if hasattr(self,"_next_office_task"):
                        row=self._next_office_task()
                    else:
                        row = self.db.execute("SELECT * FROM tasks WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
                    if row:
                        task = dict(row)
                        if hasattr(self, "_claim_doc") and self.one("SELECT 1 FROM work WHERE task=?", (task["id"],)):
                            run = self._claim_doc(task)
                            if run is not None:
                                return run
                            continue
                        topics = [r[0] for r in self.db.execute(
                            "SELECT topic FROM interests WHERE task=? ORDER BY topic", (task["id"],))]
                        facts = self._facts(task["owner"], task["subject"], topics)
                        gate = self.db.execute("SELECT topic,author FROM wait_confirmations WHERE task=?",
                                               (task["id"],)).fetchone()
                        missing = task["wait_all"] and set(topics) - {f["topic"] for f in facts}
                        pending = gate and not any(f["topic"] == gate["topic"] and f["author"] == gate["author"]
                                                   and f["audience"] == "team" and f["confirmed"] for f in facts)
                        if missing or pending:
                            self._withdraw_if_answered(task, facts)
                            self.db.execute("UPDATE tasks SET state='waiting' WHERE id=?", (task["id"],))
                            continue
                        self.db.execute("UPDATE tasks SET state='running' WHERE id=?", (task["id"],))
                        sources = [f["id"] for f in facts]
                        cur = self.db.execute("INSERT INTO attempts(task,version,state,evidence) "
                                              "VALUES(?,?,'running',?)",
                                              (task["id"], task["version"], encode(sources)))
                        run = dict(task, attempt=cur.lastrowid, topics=topics, facts=facts, evidence=sources)
                        if getattr(self.engine, "uses_commit_signal", False):
                            revoked = RevisionSignal(self.cv)
                            self.native_claims[task["id"]] = (task["version"], revoked)
                            run["_revoked"] = revoked
                        return run
                self.cv.wait(timeout=.2)
            return None

    def _withdraw_if_answered(self, task, facts):
        old = self.db.execute("SELECT id,kind FROM mail WHERE task=? ORDER BY id DESC LIMIT 1",
                              (task["id"],)).fetchone()
        if old and old["kind"] != "pending":
            self.db.execute("INSERT INTO mail(task,owner,version,kind,replaces,text,evidence) "
                            "VALUES(?,?,?,'pending',?,?,?)",
                            (task["id"], task["owner"], task["version"], old["id"],
                             "先前答复的依据已变化，正在等待约定的确认。",
                             encode([f["id"] for f in facts])))

    def _current(self, run):
        if "_revoked" in run and run["_revoked"].is_set():
            return False
        with self.cv:
            row = self.db.execute("SELECT state,version FROM tasks WHERE id=?", (run["id"],)).fetchone()
            return (not self.stopping and row["state"] == "running" and row["version"] == run["version"]
                    and ("_doc" not in run or self._valid_doc(run)))

    def _finish(self, run, answer, error):
        with self.cv:
            self.native_claims.pop(run["id"], None)
            with self.db:
                if "_doc" in run:
                    self._finish_doc(run, answer, error)
                    self.cv.notify_all()
                    return
                row = self.db.execute("SELECT state,version FROM tasks WHERE id=?", (run["id"],)).fetchone()
                if row["state"] == "closed":
                    outcome = "closed"
                elif self.stopping or row["version"] != run["version"]:
                    outcome = "shutdown" if self.stopping else "obsolete"
                    self.db.execute("UPDATE tasks SET state='queued' WHERE id=?", (run["id"],))
                elif error:
                    outcome = "failed"
                    self.db.execute("UPDATE tasks SET state='failed' WHERE id=?", (run["id"],))
                else:
                    previous = self.db.execute("SELECT MAX(id) FROM mail WHERE task=?", (run["id"],)).fetchone()[0]
                    self.db.execute(
                        "INSERT INTO mail(task,owner,version,kind,replaces,text,evidence) VALUES(?,?,?,?,?,?,?)",
                        (run["id"], run["owner"], run["version"], "correction" if previous else "answer",
                         previous, answer, encode(run["evidence"])))
                    self.db.execute("UPDATE tasks SET state='answered' WHERE id=?", (run["id"],))
                    outcome = "published"
                self.db.execute("UPDATE attempts SET state=?,detail=? WHERE id=?",
                                (outcome, error or "", run["attempt"]))
            self.cv.notify_all()

    def _worker(self):
        while True:
            run = self._claim()
            if run is None:
                return
            try:
                if "_doc" in run:
                    self._materialize(run)
                engine = self.engine
                # A restarted or replaced worker may serve other profiles. Keep
                # this dispatch bound to the adapter that the task admitted.
                if "_doc" in run and engine.name != run["_adapter"]:
                    raise Obsolete("Execution profile changed before dispatch")
                answer = engine.generate(run, lambda: self._current(run))
                if not isinstance(answer, str) or not answer.strip() or len(answer) > 32000:
                    raise ValueError("empty or oversized model output")
                # Guard the transaction even when an adapter bypasses LocalChat.
                # A non-encodable value could otherwise kill a worker in SQLite.
                answer.encode("utf-8")
                error = None
            except Exception as exc:
                answer = None
                detail = str(exc)[:200].encode("utf-8", "backslashreplace").decode()
                error = type(exc).__name__ + ": " + detail[:200]
            self._finish(run, answer, error)
