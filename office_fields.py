"""Explicit, version-bound publications and private, deterministic follow-ups."""

from datetime import date

from central import ident, integer
from office_files import fail, scalar

# Distinct from the document-wide "office" facts, and not a valid desk ID.
FIELD_AUDIENCE = "office:confirmed"
FIELD_ADAPTER = "confirmed-field.v1"
FIELD_ADAPTERS = {"confirmed": FIELD_ADAPTER, "shipment": "shipment.v1"}
SHIPMENT_TOPICS = ("ship.earliest", "ship.promised")


def shipment_status(facts):
    """Return a comparison of two confirmed calendar dates on a single head."""
    if tuple(f["topic"] for f in facts) != SHIPMENT_TOPICS:
        return "incomplete", None
    try:
        earliest, promised = (date.fromisoformat(f["text"]) for f in facts)
    except ValueError:
        return "invalid", None
    # Require YYYY-MM-DD even on Python versions accepting other ISO forms.
    if any(d.isoformat() != f["text"] for d, f in zip((earliest, promised), facts)):
        return "invalid", None
    days = (earliest - promised).days
    return ("conflict" if days > 0 else "aligned"), days


def shipment_alert(doc, version, facts):
    status, days = shipment_status(facts)
    if status != "conflict":
        fail(409, "No verified shipment conflict")
    earliest, promised = facts
    text = (
        f"承诺发货日为 {promised['text']}，比最早可发货日 {earliest['text']} "
        f"提前 {days} 天。请销售和生产核对排期。"
    )
    detail = {"doc": doc, "version": version, "days": days}
    for name, f in zip(("earliest", "promised"), facts):
        detail[name] = {"date": f["text"], "author": f["author"], "event": f["id"]}
    return text, detail


class Fields:
    def _withdraw_field(self, w, revision):
        # A reader using inbox(after) may already have advanced past the
        # original. Add a content-free invalidation for that reader.
        if w["selector"] not in FIELD_ADAPTERS:
            return
        last = self.one(
            "SELECT id,kind FROM mail WHERE task=? ORDER BY id DESC LIMIT 1",
            (w["task"],),
        )
        if last is None or last["kind"] == "withdrawn":
            return
        notice = self.db.execute(
            """INSERT INTO mail(task,owner,version,kind,replaces,text,evidence)
               VALUES(?,?,?,'withdrawn',?,'','[]')""",
            (w["task"], w["owner"], revision, last["id"]),
        ).lastrowid
        self.db.execute("INSERT INTO projections VALUES(?,?,NULL)", (notice, w["doc"]))

    def _latest_field(self, version, topic, *, metadata_only=False):
        # Select the last event first. A withdrawal must mask every preceding
        # publication, even when the subscriber asked for one particular author.
        columns = "e.id,e.author" if metadata_only else "e.id,e.topic,e.author,e.text"
        return self.one(
            f"""SELECT {columns},c.event IS NOT NULL AS confirmed
               FROM events e LEFT JOIN confirmations c ON c.event=e.id
               WHERE e.subject=? AND e.topic=? AND e.audience=?
               ORDER BY e.id DESC LIMIT 1""",
            (version, topic, FIELD_AUDIENCE),
        )

    def get_field(self, actor, doc, topic, *, include_follows=False):
        ident(topic)
        if type(include_follows) is not bool:
            fail(400, "Expected a boolean")
        with self.cv:
            self.need(actor, doc, "read")
            version, title = self.one("SELECT head,title FROM docs WHERE id=?", (doc,))
            row = self._latest_field(version, topic) if version else None
            result = dict(
                doc=doc,
                topic=topic,
                version=version,
                event=row["id"] if row else 0,
                can_publish=self.allowed(actor, doc, "publish"),
                title=title if self.allowed(actor, doc, "discover") else None,
            )
            if include_follows:
                # One coherent view, even after many older closed tasks.
                # No unrelated subscriptions or other people's interests.
                result["active"] = [
                    dict(item)
                    for item in self.db.execute(
                        """SELECT w.task,t.state,c.author AS confirmer FROM work w
                    JOIN tasks t ON t.id=w.task JOIN interests i ON i.task=w.task
                    LEFT JOIN wait_confirmations c ON c.task=w.task
                    WHERE w.doc=? AND i.topic=? AND w.selector='confirmed' AND t.owner=?
                    AND t.state NOT IN ('closed','expired','exhausted') AND w.deadline>?
                    ORDER BY w.task DESC""",
                        (doc, topic, actor, self.now()),
                    )
                ]
            if not row:
                return dict(result, state="waiting" if version else "unpublished")
            if not row["confirmed"]:
                return dict(result, state="withdrawn")
            return dict(
                result, state="confirmed", author=row["author"], value=row["text"]
            )

    def set_field(self, actor, doc, topic, version, value, expected, nonce):
        # Keep waiting readers outside the commit-to-projection boundary.
        # A failed write cannot install a comparison for a rolled-back event ID.
        with self.cv:
            receipt = self._commit_field(
                actor, doc, topic, version, value, expected, nonce
            )
            self.erp.field_changed(doc, topic)
            return receipt

    def _commit_field(self, actor, doc, topic, version, value, expected, nonce):
        ident(topic)
        ident(version)
        integer(expected)
        if value is not None:
            scalar(value, 2000)
        with self.tx():
            self.need(actor, doc, "read", "publish")

            def save():
                if version != self.one("SELECT head FROM docs WHERE id=?", (doc,))[0]:
                    fail(409, "Formal version changed")
                row = self._latest_field(version, topic)
                if expected != (row["id"] if row else 0):
                    fail(409, "Field changed")
                if value is None and (not row or not row["confirmed"]):
                    fail(409, "No current value to withdraw")
                event = self.db.execute(
                    "INSERT INTO events(subject,topic,audience,author,text) VALUES(?,?,?,?,?)",
                    (version, topic, FIELD_AUDIENCE, actor, value or ""),
                ).lastrowid
                if value is not None:
                    self.db.execute("INSERT INTO confirmations VALUES(?)", (event,))
                change = self.event(
                    "field.withdraw" if value is None else "field.confirm", doc, actor
                )
                self._reconcile_topic(doc, change, topic, confirmed=True)
                return {"event": event}

            return self.remember(
                actor, "field.set", nonce, [doc, topic, version, value, expected], save
            )

    def follow_field(self, actor, doc, topic, confirmer, ttl, budget, nonce):
        # A name limits what satisfies the wait. It grants nothing and is
        # deliberately not resolved into a directory lookup.
        ident(topic)
        if confirmer is not None:
            ident(confirmer)
        return self._register(
            actor,
            doc,
            topic,
            "confirmed",
            None,
            [topic],
            ttl,
            budget,
            nonce,
            confirmer=confirmer,
        )

    def follow_shipment(self, actor, doc, ttl, budget, nonce):
        return self._register(
            actor,
            doc,
            "核对承诺发货日与最早可发货日",
            "shipment",
            None,
            SHIPMENT_TOPICS,
            ttl,
            budget,
            nonce,
        )
