"""Typed, separately reviewed Office records. Locators are never facts or ACLs."""

from dataclasses import dataclass
import json
from typing import Callable

from central import Rejected
from office_files import fail, sha
from office_library import _document, _meta, _receipt, digest

LIMIT = 2048


@dataclass(frozen=True)
class Evidence:
    kind: str
    space: str
    parse: Callable
    group: Callable | None = None

    def _decode(self, data):
        try:
            return self.parse(data)
        except (ValueError, OverflowError, OSError):
            fail(400, "Check the structured evidence fields")

    def _route(self, company, ref, side):
        return digest([self.kind + ".route/1", company, ref, side])

    def _stamp(self, a, op, key):
        return _receipt(a, "@library", self.space + "." + op, key)

    def _fixed(self, a, doc, route):
        fixed = self._stamp(a, "identity", doc)
        if fixed and fixed != route:
            fail(409, "Keep the original reference and side")

    def inspect_submission(self, a, actor, parts):
        """No lookups by typed references on draft submission."""
        keys, notes = set(), []
        for row, body in parts:
            if row["size"] > LIMIT or not row["name"].lower().endswith((".txt", ".md")):
                fail(400, "Expected a short text record")
            if isinstance(body, bytes):
                note = self._decode(body)
            else:
                with a.store.verified(row["digest"], row["size"]) as blocks:
                    note = self._decode(b"".join(blocks))
            key = note["ref"], note["side"]
            if key in keys:
                fail(409, "One record per reference and side")
            keys.add(key)
            if row["action"] != "identical":
                self._fresh(a, note)
                if row["doc"]:
                    d, _ = _document(a, actor, row["doc"])
                    self._fixed(a, d["id"], self._route(d["project"], *key))
            notes.append(note)
        return notes

    @staticmethod
    def _fresh(a, note):
        if note["until"] <= a.now():
            fail(409, "Expired record")
        a._valid_until(note["until"])

    def _extract(self, a, actor, doc, version):
        v = a.version(actor, doc, version)
        meta = _meta(a, actor, v)
        if (
            v["bytes"] > LIMIT
            or not meta["name"].lower().endswith((".txt", ".md"))
            or meta["category"] != self.kind
        ):
            fail(400, "Expected a short text record in this category")
        data = a.read(actor, doc, version, max_bytes=LIMIT)
        if sha(data) != v["blob"]:
            fail(503)
        return self._decode(data)

    def check(self, a, actor, d, version):
        note = self._extract(a, actor, d["id"], version)
        route = self._route(d["project"], note["ref"], note["side"])
        registered = self._stamp(a, "route", route)
        if registered and registered != d["id"]:
            fail(409, "Use the original document for this reference and side")
        self._fixed(a, d["id"], route)
        self._fresh(a, note)
        return note

    def register(self, a, actor, plan):
        """The caller is the controlled publisher inside Files.publish's transaction."""
        info, note = plan["entries"][0], plan[self.kind]
        doc, version = info["doc"], info["version"]
        route = self._route(info["company"], note["ref"], note["side"])
        index = dict(
            doc=doc,
            side=note["side"],
            ref=note["ref"],
            until=note["until"],
            signature=digest(note),
            author=info["author"],
        )
        if self.group:
            index["group"] = self.group(note)
        for op, key, value in (
            ("route", route, doc),
            ("identity", doc, route),
            ("index", version, index),
        ):
            a.remember("@library", self.space + "." + op, key, value, lambda v=value: v)
        a.event(self.space + "-issued", version, actor)

    def read(self, a, actor, d, row, index):
        try:
            if index["doc"] != d["id"] or index["author"] != row["author"]:
                return None
            note = self._extract(a, actor, d["id"], d["head"])
            route = self._route(d["project"], note["ref"], note["side"])
            if (
                digest(note) != index["signature"]
                or note["until"] != index["until"]
                or note["side"] != index["side"]
                or note["ref"] != index["ref"]
                or (self.group and self.group(note) != index["group"])
                or self._stamp(a, "identity", d["id"]) != route
                or self._stamp(a, "route", route) != d["id"]
            ):
                return None
            return note
        except (KeyError, TypeError, OSError, ValueError, Rejected):
            return None

    def candidates(self, a, actor, project):
        """Filter before grouping or counting. Disclose neither drafts nor other viewers' links."""
        query = """
            SELECT d.id, v.source, v.author AS publisher, v.created, o.author, r.reply
            FROM docs d JOIN versions v ON v.id=d.head AND v.doc=d.id AND v.kind='published'
            JOIN versions o ON o.id=v.source AND o.doc=d.id AND o.kind='draft'
            JOIN receipts r ON r.actor='@library' AND r.op=? AND r.nonce=v.source
            WHERE d.project=? ORDER BY v.rowid DESC
        """
        for row in a.db.execute(query, (self.space + ".index", project)):
            try:
                d, role = _document(a, actor, row["id"])
                if role not in ("reviewer", "editor"):
                    continue
                a.need(
                    actor, d["id"], "history", "edit" if role == "editor" else "publish"
                )
            except Rejected:
                continue
            index = json.loads(row["reply"])
            item = dict(
                doc=d["id"],
                version=d["head"],
                author=row["author"],
                publisher=row["publisher"],
                title=d["title"],
                side=index["side"],
                epoch=d["epoch"],
            )
            yield d, row, index, item
