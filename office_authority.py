"""Authenticated Alpha extends Central's tasks, attempts and mail; no parallel writer."""

import json
import time
from contextvars import ContextVar

from central import Central, Obsolete, RevisionSignal, encode, ident, integer
from inference import Extractive, LocalChat
from office_briefing import Briefing
from office_day import ShiftPreparation
from office_drive import Drive
from office_staff import Staff
from office_contacts import Contacts
from office_flow import WorkFlow
from office_followup import Followup
from office_reviews import ReviewAssignments
from office_delegation import DelegatedERP
from office_coordination import Coordination
from office_fields import FIELD_ADAPTERS, Fields, shipment_alert, shipment_status
from office_files import Files, fail, finite, scalar, sha
from office_schema import VERSION, migrate, backup_legacy
from office_models import (
    PROFILE_NAMES,
    RETIRED_HARNESSES,
    RETIRED_NAMES,
    RETIRED_NOTICE,
    ProfileChat,
    is_retired_model,
)
from office_storage import DIGEST, Objects, object_limit, private_dir
from office_tools import Tools


class Offline:
    name = "off"

    def generate(self, run, current):
        raise RuntimeError("Model disabled")


class Office(
    WorkFlow,
    Followup,
    Contacts,
    ShiftPreparation,
    Briefing,
    ReviewAssignments,
    Coordination,
    Fields,
    Files,
    Tools,
    Central,
):
    _office_schema_version = VERSION

    def __init__(
        self,
        directory,
        engine=None,
        workers=2,
        *,
        clock=time.time,
        fault=lambda point: None,
    ):
        if getattr(engine, "name", None) in RETIRED_HARNESSES or (
            isinstance(engine, LocalChat) and engine.model in RETIRED_HARNESSES
        ):
            raise ValueError("Retired Hestia policy")
        if is_retired_model(getattr(engine, "name", None)) or (
            isinstance(engine, LocalChat) and is_retired_model(engine.model)
        ):
            raise ValueError(RETIRED_NOTICE)
        root = private_dir(directory)
        if (root / "RESTORE-FENCED").exists():
            raise ValueError("Offline restore requires policy reconciliation")
        ledger = root / "ledger.sqlite"
        if ledger.is_symlink():
            raise ValueError("Unsafe database path")
        self.now, self.fault, self.next_tick = clock, fault, 0.0
        self.store = Objects(root, fault)
        self.collection_stores = {}
        self.last_actor = ""
        # Request credentials remain local to the authenticated caller. Workers
        # and offline commands continue to use the durable authority directly.
        self._session_check = ContextVar("session_check", default=None)
        self.erp = DelegatedERP(self)
        self.drive = Drive(self)
        self.staff = Staff(self)
        self._waiting = set()
        self._prepared = {}
        self._preparer = None
        self._pending_revocations = None
        self._write_deadline = None
        super().__init__(ledger, engine or Extractive(), workers)

    # Central also serves the original two-desk demo. A matching name in
    # that directory must never identify an employee in a migrated ledger.
    def inbox(self, actor, after=0):
        return self.messages(actor, after)

    def task(self, actor, task):
        return self.report(actor, task)

    def facts(self, actor, subject):
        fail(404, "Use the authenticated document interface")

    def command(self, actor, raw):
        fail(404, "Use the authenticated document interface")

    def collection_store(self, project):
        from office_collection_store import open_store

        with self.cv:
            if project not in self.collection_stores:
                store = open_store(self.store.root, project, self.fault)
                # Backup and GC retain the same one-writer commit boundary.
                store.lock = self.store.lock
                self.collection_stores[project] = store
            return self.collection_stores[project]

    def _backup_legacy(self, path):
        backup_legacy(self.db, path)

    def _install_alpha(self, path, existing):
        migrate(self.db, path, existing)
        self.store.limit = object_limit(self.db)
        # An ambiguous send is never reissued after owner restart.
        with self.db:
            self.db.execute(
                "UPDATE proposals SET state='unknown' WHERE state='inflight'"
            )

    def _latest_topic(self, doc, topic, *, metadata_only=False):
        fields = "id" if metadata_only else "id,topic,author,text"
        return self.one(
            f"""SELECT {fields} FROM events WHERE subject=? AND topic=?
                AND audience='office' ORDER BY id DESC LIMIT 1""",
            (doc, topic),
        )

    @staticmethod
    def _input_signature(v, ids):
        if v is None or None in ids:
            return "waiting"
        return sha(encode([v, ids]).encode())

    def _signature(
        self, actor, doc, selector, pinned, topics, *, require=False, confirmer=None
    ):
        # Observe rights for reconciliation, require them through commit when
        # acting on the evidence on behalf of a person.
        if require:
            self.need(actor, doc, "read")
        elif not self.allowed(actor, doc, "read"):
            return "blocked", None, []
        head = self.one("SELECT head FROM docs WHERE id=?", (doc,))[0]
        v = head if selector == "latest" or selector in FIELD_ADAPTERS else pinned
        if v and v != head:
            if require:
                self.need(actor, doc, "history")
            elif not self.allowed(actor, doc, "history"):
                return "blocked", None, []
        facts = []
        for topic in topics:
            if selector in FIELD_ADAPTERS:
                r = self._latest_field(v, topic)
                if (
                    not r
                    or not r["confirmed"]
                    or (confirmer and r["author"] != confirmer)
                ):
                    return "waiting", v, []
            else:
                r = self._latest_topic(doc, topic)
            if not r:
                # Deterministic tools can still read the selected formal document.
                # The missing fact prevents generation until the task wakes up.
                return "waiting", v, []
            facts.append(dict(r, audience="private"))
        if not v:
            return "waiting", None, []
        if selector == "shipment" and shipment_status(facts)[0] != "conflict":
            return "waiting", v, facts
        return self._input_signature(v, [f["id"] for f in facts]), v, facts

    def _work_info(self, task):
        w = self.one(
            """SELECT t.owner,t.state,t.version,t.subject,t.question,w.*,wc.author AS confirmer
            FROM work w JOIN tasks t ON w.task=t.id
            LEFT JOIN wait_confirmations wc ON wc.task=w.task WHERE w.task=?""",
            (task,),
        )
        topics = [
            r[0]
            for r in self.db.execute(
                "SELECT topic FROM interests WHERE task=? ORDER BY topic", (task,)
            )
        ]
        return w, topics

    def _work_signature(self, w, topics, *, require=False):
        return self._signature(
            w["owner"],
            w["doc"],
            w["selector"],
            w["pinned"],
            topics,
            require=require,
            confirmer=w["confirmer"],
        )

    def _dispatch_field(self, task):
        # Resolve small exact projections under the writer. They do not queue
        # behind model calls, and a failed commit rolls the message back too.
        row = self.one("SELECT * FROM tasks WHERE id=? AND state='queued'", (task,))
        if row:
            self._claim_doc(row)

    def reconcile(self, doc, event, owner=None):
        rows = list(
            self.db.execute(
                """SELECT w.task,w.selector FROM work w JOIN tasks t ON t.id=w.task
        WHERE w.doc=? AND t.state NOT IN ('closed','expired','exhausted') AND (? IS NULL OR t.owner=?)""",
                (doc, owner, owner),
            )
        )
        self._refresh_rows(rows, event)

    def _reconcile_topic(self, doc, event, topic, *, confirmed):
        # Only a fact changes here. Version, policy and membership changes
        # continue to reconcile the full affected document in reconcile().
        rows = self.db.execute(
            """SELECT w.task,w.selector FROM interests i
               JOIN work w ON w.task=i.task JOIN tasks t ON t.id=i.task
               WHERE i.topic=? AND w.doc=? AND (w.selector IN ('confirmed','shipment'))=?
                 AND t.state NOT IN ('closed','expired','exhausted')
               ORDER BY w.task""",
            (topic, doc, confirmed),
        ).fetchall()
        self._refresh_rows(rows, event)

    def _refresh_rows(self, rows, event):
        for task, selector in rows:
            self._refresh(task, event)
            if selector in FIELD_ADAPTERS:
                self._dispatch_field(task)

    def _refresh(self, task, event):
        w, topics = self._work_info(task)
        if w["state"] in ("closed", "expired", "exhausted"):
            return
        sig, _, _ = self._work_signature(w, topics)
        if self.now() >= w["deadline"]:
            sig = "expired"
        if sig != w["last_sig"]:
            state = sig if sig in ("blocked", "waiting", "expired") else "queued"
            # Keep the single running owner until its fenced attempt returns.
            next_state = (
                "running" if w["state"] == "running" and state != "expired" else state
            )
            self.db.execute(
                "UPDATE tasks SET version=version+1,state=? WHERE id=?",
                (next_state, task),
            )
            self.db.execute(
                "UPDATE work SET last_sig=?,reason=?,cursor=? WHERE task=?",
                (sig, state, event, task),
            )
            if next_state in ("waiting", "blocked", "expired"):
                self._withdraw_field(w, w["version"] + 1)
            self._revoke_claim(task, "policy-or-source")
        elif event > w["cursor"]:
            self.db.execute("UPDATE work SET cursor=? WHERE task=?", (event, task))

    def _next_office_task(self):
        # Leave legacy tasks in their original desk realm. Round-robin among ready principals.
        row = self.one(
            """SELECT t.* FROM tasks t JOIN work w ON w.task=t.id WHERE t.state='queued'
            ORDER BY CASE WHEN t.owner>? THEN 0 ELSE 1 END,t.owner,t.id LIMIT 1""",
            (self.last_actor,),
        )
        if row:
            self.last_actor = row["owner"]
        return row

    def _tick(self):
        if time.monotonic() < self.next_tick:
            return
        self.next_tick = time.monotonic() + 0.18
        # Expiry needs no external write. Reconciliation is bounded by the active task cap.
        for (
            task,
        ) in self.db.execute("""SELECT w.task FROM work w JOIN tasks t ON t.id=w.task
              WHERE t.state NOT IN ('closed','expired','exhausted')""").fetchall():
            self._refresh(task, self.checkpoint())

    def watch(self, actor, doc, question, selector, pinned, topics, ttl, budget, nonce):
        scalar(question, 2000)
        if selector not in ("latest", "exact") or (
            (selector == "exact") != (pinned is not None)
        ):
            fail(400, "Invalid selector")
        if pinned is not None:
            ident(pinned)
        if not isinstance(topics, list) or len(topics) > 8:
            fail(400, "Invalid prerequisites")
        topics = sorted(ident(t) for t in topics)
        if len(set(topics)) != len(topics):
            fail(400, "Duplicate prerequisites")
        return self._register(
            actor, doc, question, selector, pinned, topics, ttl, budget, nonce
        )

    def _register(
        self,
        actor,
        doc,
        question,
        selector,
        pinned,
        topics,
        ttl,
        budget,
        nonce,
        *,
        confirmer=None,
    ):
        field = selector in FIELD_ADAPTERS
        operation = {"confirmed": "field.follow", "shipment": "shipment.follow"}.get(
            selector, "watch"
        )
        if not 1 <= finite(ttl) <= 604800 or not 1 <= integer(budget, 1) <= 32:
            fail(400, "Invalid budget")
        with self.tx():
            self.need(actor, doc, "read")
            if pinned and self.version(actor, doc, pinned)["kind"] == "draft":
                fail(409, "Exact tasks require a formal version")

            def save():
                return self._open_watch(
                    actor,
                    doc,
                    question,
                    selector,
                    pinned,
                    topics,
                    deadline=self.now() + ttl,
                    budget=budget,
                    operation=operation,
                    confirmer=confirmer,
                )

            if selector == "shipment":
                return self.remember(actor, operation, nonce, [doc, ttl, budget], save)
            if field:
                return self.remember(
                    actor,
                    "field.follow",
                    nonce,
                    [doc, topics[0], confirmer, ttl, budget],
                    save,
                )
            return self.remember(
                actor,
                "watch",
                nonce,
                [doc, question, selector, pinned, topics, ttl, budget],
                save,
            )

    def _open_watch(
        self,
        actor,
        doc,
        question,
        selector,
        pinned,
        topics,
        *,
        deadline,
        budget,
        operation,
        confirmer=None,
        target=None,
    ):
        """Register under the caller's transaction, with an absolute deadline."""
        field = selector in FIELD_ADAPTERS
        engine = self.engine
        adapter = FIELD_ADAPTERS.get(selector, engine.name)
        if target is not None and (
            adapter != target
            or not isinstance(engine, ProfileChat)
            or not engine.configured()
        ):
            fail(409, "Execution profile changed")
        if (
            self.one(
                "SELECT count(*) FROM work JOIN tasks ON tasks.id=work.task WHERE state NOT IN ('closed','expired','exhausted')"
            )[0]
            >= 256
        ):
            fail(429, "Active task budget reached")
        sig, _, _ = self._signature(
            actor, doc, selector, pinned, topics, require=True, confirmer=confirmer
        )
        state = sig if sig in ("blocked", "waiting") else "queued"
        project = self.one("SELECT project FROM docs WHERE id=?", (doc,))[0]
        counts = self.one(
            """SELECT count(*) FILTER (WHERE t.owner=?),count(*) FILTER (WHERE t.subject=?)
            FROM tasks t JOIN work w ON t.id=w.task WHERE t.state NOT IN ('closed','expired','exhausted')""",
            (actor, project),
        )
        if counts[0] >= 32 or counts[1] >= 128:
            fail(429, "Personal or project task budget reached")
        task = self.db.execute(
            "INSERT INTO tasks(owner,subject,question,wait_all,version,state) VALUES(?,?,?,1,1,?)",
            (actor, project, question, state),
        ).lastrowid
        self.db.executemany(
            "INSERT INTO interests VALUES(?,?)", [(task, t) for t in topics]
        )
        if confirmer is not None:
            self.db.execute(
                "INSERT INTO wait_confirmations VALUES(?,?,?)",
                (task, topics[0], confirmer),
            )
        e = self.event(operation, doc, actor)
        self.db.execute(
            "INSERT INTO work VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                task,
                selector,
                doc,
                pinned,
                deadline,
                budget,
                adapter,
                sig,
                state,
                e,
            ),
        )
        if field:
            self._dispatch_field(task)
        return {"task": task}

    def _attempt_usage(self, w):
        if w["adapter"] not in PROFILE_NAMES:
            return self.one("SELECT count(*) FROM attempts WHERE task=?", (w["task"],))[
                0
            ], False
        # A process can die after dispatch. A grant withdrawal followed by
        # restoration changes the revision counter even with identical inputs.
        return self.one(
            """SELECT count(*), max(a.version=? OR (o.sig=? AND a.state!='published'))
               FROM attempts a LEFT JOIN observations o ON o.attempt=a.id
               WHERE a.task=?""",
            (w["version"], w["last_sig"], w["task"]),
        )

    def _switch_plan(self, w, topics):
        """Bind the existing objective without loading document or event bodies."""
        engine = self.engine
        if (
            not isinstance(engine, ProfileChat)
            or engine.name in RETIRED_NAMES
            or not engine.configured()
            or w["adapter"] not in PROFILE_NAMES
            or w["selector"] not in ("exact", "latest")
            or w["state"] not in ("blocked", "waiting")
            or w["task"] in self.native_claims
            or self.now() >= w["deadline"]
        ):
            return None
        if w["state"] == "blocked":
            # A switch back after a period with inference off also needs consent.
            if w["reason"] not in ("adapter changed", "model disabled"):
                return None
        elif w["adapter"] == engine.name:
            return None

        doc, owner = w["doc"], w["owner"]
        if not self.allowed(owner, doc, "read"):
            return None
        head, epoch = self.one("SELECT head,epoch FROM docs WHERE id=?", (doc,))
        v = head if w["selector"] == "latest" else w["pinned"]
        if v != head and not self.allowed(owner, doc, "history"):
            return None

        used, attempted = self._attempt_usage(w)
        if used >= w["budget"] or attempted:
            return None

        # A missing prerequisite must not hide changes to the others.
        refs = [self._latest_topic(doc, t, metadata_only=True) for t in topics]
        ids = [r["id"] if r else None for r in refs]
        signature = self._input_signature(v, ids)
        ready = signature != "waiting"
        if signature != w["last_sig"]:
            return None
        if ready:
            # Closing a task invalidates dependent working copies. Do not
            # silently strand a current item or a promoted draft.
            basis = (w["task"], encode([w["version"], signature]))
            if self.one(
                "SELECT 1 FROM workspaces WHERE task=? AND source_signature=? AND expires>?",
                (*basis, self.now()),
            ) or self.one(
                "SELECT 1 FROM draft_basis WHERE task=? AND source_signature=?", basis
            ):
                return None
        view = dict(
            task=w["task"],
            revision=w["version"],
            source=doc,
            version=v,
            selector=w["selector"],
            topics=topics,
            missing_topics=[
                topic for topic, event in zip(topics, ids) if event is None
            ],
            ready=ready,
            from_adapter=w["adapter"],
            to_adapter=engine.name,
            deadline=w["deadline"],
            remaining=w["budget"] - used,
        )
        scope = ["watch.switch.v1", owner, w["question"], epoch, head, ids, view]
        return dict(view, pin=sha(encode(scope).encode()))

    def watch_switches(self, actor):
        """Only this person's eligible generation tasks, bounded by the active cap."""
        with self.cv:
            rows = self.db.execute(
                """SELECT t.id FROM tasks t JOIN work w ON t.id=w.task
                   WHERE t.owner=? AND t.state IN ('blocked','waiting')
                     AND w.selector IN ('exact','latest') ORDER BY t.id""",
                (actor,),
            ).fetchall()
            return [
                plan
                for (task,) in rows
                if (plan := self._switch_plan(*self._work_info(task))) is not None
            ]

    def switch_watch(self, actor, task, pin, nonce):
        """Atomically replace one unattempted revision with the same user's watch."""
        integer(task, 1)
        if not isinstance(pin, str) or not DIGEST.fullmatch(pin):
            fail(400, "Invalid switch preview")
        with self.tx():
            self._owned(actor, task)

            def save():
                w, topics = self._work_info(task)
                plan = self._switch_plan(w, topics) if w else None
                if not plan or plan["pin"] != pin:
                    fail(409, "Switch unavailable or changed")
                self._valid_until(w["deadline"])
                self._close_watch(actor, w)
                successor = self._open_watch(
                    actor,
                    w["doc"],
                    w["question"],
                    w["selector"],
                    w["pinned"],
                    topics,
                    deadline=w["deadline"],
                    budget=plan["remaining"],
                    operation="watch.switch",
                    target=plan["to_adapter"],
                )
                return dict(previous=task, **successor)

            return self.remember(actor, "watch.switch", nonce, [task, pin], save)

    def fact(self, actor, doc, topic, text, expected, nonce):
        ident(topic)
        scalar(text, 2000)
        integer(expected)
        with self.tx():
            self.need(actor, doc, "publish", "read")

            def save():
                r = self.one(
                    "SELECT coalesce(max(id),0) FROM events WHERE subject=? AND topic=? AND audience='office'",
                    (doc, topic),
                )[0]
                if r != expected:
                    fail(409, "Fact changed")
                n = self.db.execute(
                    "INSERT INTO events(subject,topic,audience,author,text) VALUES(?,?,'office',?,?)",
                    (doc, topic, actor, text),
                ).lastrowid
                e = self.event("fact", doc, actor)
                self._reconcile_topic(doc, e, topic, confirmed=False)
                return {"event": n}

            return self.remember(
                actor, "fact", nonce, [doc, topic, text, expected], save
            )

    def _adapter_blocker(self, w):
        if w["selector"] in FIELD_ADAPTERS:
            expected = FIELD_ADAPTERS[w["selector"]]
            return None if w["adapter"] == expected else "adapter changed"
        if "off" in (w["adapter"], self.engine.name):
            return "model disabled"
        if w["adapter"] != self.engine.name:
            return "adapter changed"
        return None

    def _claim_doc(self, t):
        task = t["id"]
        self._refresh(task, self.checkpoint())
        w, topics = self._work_info(task)
        if w["state"] != "queued":
            return None
        sig, v, facts = self._work_signature(w, topics)
        if sig in ("blocked", "waiting"):
            self.db.execute("UPDATE tasks SET state=? WHERE id=?", (sig, task))
            return None
        count, attempted = self._attempt_usage(w)
        if attempted:
            self.db.execute("UPDATE tasks SET state='review' WHERE id=?", (task,))
            self.db.execute(
                "UPDATE work SET reason='Previous attempt needs review' WHERE task=?",
                (task,),
            )
            self.cv.notify_all()
            return None
        field = w["selector"] in FIELD_ADAPTERS
        blocker = self._adapter_blocker(w)
        if count >= w["budget"] or blocker:
            state = "exhausted" if count >= w["budget"] else "blocked"
            self.db.execute("UPDATE tasks SET state=? WHERE id=?", (state, task))
            self._withdraw_field(w, w["version"])
            self.db.execute(
                "UPDATE work SET reason=? WHERE task=?",
                ("attempt budget" if state == "exhausted" else blocker, task),
            )
            self.cv.notify_all()
            return None
        self.db.execute("UPDATE tasks SET state='running' WHERE id=?", (task,))
        evidence = [v, *[f["id"] for f in facts]]
        a = self.db.execute(
            "INSERT INTO attempts(task,version,state,evidence) VALUES(?,?,'running',?)",
            (task, w["version"], encode(evidence)),
        ).lastrowid
        self.db.execute(
            "INSERT INTO observations VALUES(?,?,?,?)", (a, w["doc"], v, sig)
        )
        if field:
            run = dict(
                id=task,
                version=w["version"],
                attempt=a,
                evidence=evidence,
                _v=v,
                _sig=sig,
            )
            answer = (
                shipment_alert(w["doc"], v, facts)[0]
                if w["selector"] == "shipment"
                else facts[0]["text"]
            )
            self._finish_doc(run, answer, None)
            return None
        signal = RevisionSignal(self.cv)
        self.native_claims[task] = (w["version"], signal)
        return dict(
            t,
            version=w["version"],
            attempt=a,
            facts=facts,
            topics=["document"] + topics,
            evidence=evidence,
            _doc=w["doc"],
            _adapter=w["adapter"],
            _v=v,
            _sig=sig,
            _revoked=signal,
            project=t["subject"],
            priority="background",
        )

    def _materialize(self, run):
        if not self._current(run):
            raise Obsolete()
        data = self.read(run["owner"], run["_doc"], run["_v"], max_bytes=24000)
        if len(data) > 24000:
            raise ValueError("Mandatory evidence exceeds input budget")
        text = data.decode("utf-8")
        run["facts"].insert(
            0,
            dict(
                id=run["_v"],
                topic="document",
                author="formal",
                audience="private",
                text=text,
            ),
        )
        if not self._current(run):
            raise Obsolete()

    def _valid_doc(self, run):
        w, t = self._work_info(run["id"])
        return (
            self.now() < w["deadline"]
            and self._adapter_blocker(w) is None
            and self._work_signature(w, t)[0] == run["_sig"]
        )

    def _finish_doc(self, run, answer, error):
        task = run["id"]
        self._refresh(task, self.checkpoint())
        w, _ = self._work_info(task)
        if w["state"] in ("closed", "expired"):
            outcome = w["state"]
        elif (
            self.stopping or w["version"] != run["version"] or not self._valid_doc(run)
        ):
            outcome = "obsolete"
            state = (
                w["last_sig"]
                if w["last_sig"] in ("blocked", "waiting", "expired")
                else "queued"
            )
            self.db.execute("UPDATE tasks SET state=? WHERE id=?", (state, task))
        elif error:
            outcome = "review"
            self.db.execute("UPDATE tasks SET state='review' WHERE id=?", (task,))
            self.db.execute(
                "UPDATE work SET reason=? WHERE task=?",
                ("Incomplete or unavailable evidence/backend", task),
            )
        else:
            old = self.one(
                "SELECT max(id) FROM mail WHERE task=? AND kind!='withdrawn'", (task,)
            )[0]
            m = self.db.execute(
                "INSERT INTO mail(task,owner,version,kind,replaces,text,evidence) VALUES(?,?,?,?,?,?,?)",
                (
                    task,
                    w["owner"],
                    w["version"],
                    "correction" if old else "answer",
                    old,
                    answer,
                    encode(run["evidence"]),
                ),
            ).lastrowid
            self.db.execute(
                "INSERT INTO projections VALUES(?,?,?)", (m, w["doc"], run["_v"])
            )
            self.db.execute("UPDATE tasks SET state='answered' WHERE id=?", (task,))
            self.db.execute("UPDATE work SET reason='answered' WHERE task=?", (task,))
            outcome = "published"
        detail = "result withheld" if error else ""
        if outcome == "published" and "_codex_steps" in run:
            # Keep the successful procedure with its existing attempt/evidence.
            # Never persist subprocess frames, operands or private model prompts.
            steps = run["_codex_steps"]
            if len(steps) <= 3 and all(
                s in ("hestia_read", "hestia_sum") for s in steps
            ):
                detail = encode({"tools": steps})
        self.db.execute(
            "UPDATE attempts SET state=?,detail=? WHERE id=?",
            (outcome, detail, run["attempt"]),
        )

    def report(self, actor, task):
        with self.cv:
            r = self._owned(actor, integer(task, 1))
            w, t = self._work_info(task)
            if not w:
                fail()
            visible = self.allowed(actor, w["doc"], "read")
            sig, selected, facts = self._work_signature(w, t)
            healthy = (
                visible and sig not in ("blocked", "waiting") and sig == w["last_sig"]
            )
            state = (
                r["state"]
                if healthy or r["state"] in ("closed", "expired", "exhausted")
                else ("blocked" if not visible or sig == "blocked" else "waiting")
            )
            if self.now() >= w["deadline"] and state not in ("closed", "exhausted"):
                state = "expired"
            details = {}
            if visible and w["selector"] == "confirmed":
                details["field"] = dict(topic=t[0], confirmer=w["confirmer"])
            if (
                visible
                and w["selector"] == "shipment"
                and state in ("waiting", "answered")
            ):
                details["shipment"] = dict(
                    version=selected, status=shipment_status(facts)[0]
                )
            return dict(
                **details,
                task=task,
                state=state,
                revision=r["version"],
                reason=w["reason"]
                if healthy and state not in ("closed", "expired")
                else state,
                objective=r["question"] if visible else None,
                adapter=w["adapter"],
                deadline=w["deadline"],
                budget=w["budget"],
                source=w["doc"] if visible else None,
                cursor=w["cursor"] if visible else None,
            )

    def messages(self, actor, after=0, task=None):
        with self.cv:
            if task is not None:
                integer(task, 1)
            rows = self.db.execute(
                """SELECT m.*,p.doc,p.source FROM mail m JOIN projections p ON p.mail=m.id
            WHERE m.owner=? AND m.id>? AND (? IS NULL OR m.task=?) ORDER BY m.id LIMIT 100""",
                (actor, integer(after), task, task),
            ).fetchall()
            return self._project_mail(rows)

    def inbox_page(self, actor, before=None):
        """A short newest-first view. New arrivals cannot shift the next page."""
        high = 2**63 - 1 if before is None else integer(before, 1) - 1
        size = 20
        with self.cv:
            rows = self.db.execute(
                """SELECT m.*,p.doc,p.source FROM mail m JOIN projections p ON p.mail=m.id
                   WHERE m.owner=? AND m.id<=? ORDER BY m.id DESC LIMIT ?""",
                (actor, high, size + 1),
            ).fetchall()
            return dict(
                entries=self._project_mail(rows[:size]),
                before=rows[size - 1]["id"] if len(rows) > size else None,
            )

    def _project_mail(self, rows):
        # Both views check the current source under the authority lock.
        result = []
        for r in rows:
            w, t = self._work_info(r["task"])
            sig, selected, facts = self._work_signature(w, t)
            current = (
                self.now() < w["deadline"]
                and sig not in ("blocked", "waiting", "expired")
                and sig == w["last_sig"]
                and w["version"] == r["version"]
                and w["state"] == "answered"
            )
            details = {}
            if current and w["selector"] in FIELD_ADAPTERS:
                if w["selector"] == "shipment":
                    text, notice = shipment_alert(w["doc"], selected, facts)
                else:
                    (fact,) = facts
                    text = fact["text"]
                    notice = dict(
                        doc=w["doc"],
                        version=selected,
                        topic=fact["topic"],
                        author=fact["author"],
                        event=fact["id"],
                    )
                current = (
                    r["doc"] == w["doc"]
                    and r["source"] == selected
                    and json.loads(r["evidence"])
                    == [selected, *[f["id"] for f in facts]]
                    and r["text"] == text
                    and self._adapter_blocker(w) is None
                )
                if current:
                    details["shipment" if w["selector"] == "shipment" else "field"] = (
                        notice
                    )
            result.append(
                dict(
                    **details,
                    id=r["id"],
                    task=r["task"],
                    kind=r["kind"] if current else "withdrawn",
                    replaces=r["replaces"],
                    text=r["text"] if current else None,
                    evidence=json.loads(r["evidence"]) if current else [],
                )
            )
        return result

    def _close_watch(self, actor, w):
        task = w["task"]
        self._withdraw_field(w, w["version"] + 1)
        self.db.execute(
            "UPDATE tasks SET state='closed',version=version+1 WHERE id=?",
            (task,),
        )
        self.event("close", str(task), actor)
        self._revoke_claim(task, "close")

    def cancel(self, actor, task, nonce):
        with self.tx():
            self._owned(actor, integer(task, 1))
            w, _ = self._work_info(task)
            if not w:
                fail()

            def save():
                self._close_watch(actor, w)
                return {"closed": True}

            return self.remember(actor, "cancel", nonce, [task], save)
