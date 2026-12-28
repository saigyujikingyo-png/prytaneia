"""Narrow, opt-in Hestia team controls, using Office as the only authority."""

import secrets
from office_files import fail, sha
from office_library import (
    _document,
    _meta,
    inspect_item,
    board,
    exact,
    file_view,
    preview,
    commit,
    receipt,
)
from office_web import stamp


def today(a, actor, *, for_monitor=False):
    day = a.workday(actor)
    by_ref = {r["ref"]: r for r in day["briefing"]["items"] + day["reminders"]}
    seen, queue = set(), []

    def push(ref, priority):
        if ref in seen:
            return
        seen.add(ref)
        item = by_ref[ref]
        title = None
        if item.get("doc") and a.allowed(actor, item["doc"], "discover"):
            title = a.one("SELECT title FROM docs WHERE id=?", (item["doc"],))[0]
        queue.append(
            dict(
                ref=ref,
                **({"doc": item["doc"]} if for_monitor and title is not None else {}),
                action=item["action"],
                priority=priority,
                first=ref == day["first"],
                title=title,
            )
        )

    for group in day["agenda"]:
        for ref in group["refs"]:
            push(ref, group["priority"])
    for ref, item in by_ref.items():
        push(ref, item.get("priority", 4))
    return dict(revision=day["revision"], queue=queue)


def _trace(a, actor, data):
    exact(data, "op", "revision", "ref")
    view = a.workday_trace(actor, data["revision"], data["ref"])
    # Never return the whole dependency graph, employee directory or stock to
    # the sales desk. The next operation is guidance, not a generic RPC route.
    result = dict(kind=view["kind"], operation=view.get("operation"))
    if view["kind"] == "delivery_watch":
        result.update(state=view["state"], slot=view["slot"], dispatch=view["dispatch"])
    if view["kind"] == "source":
        route = view["route"]
        result.update(
            state=route["state"], slot=route["slot"], topic=route.get("topic")
        )
    if view["kind"] == "work":
        flow = view["flow"]
        node = next((n for n in flow["nodes"] if n["doc"] == flow["doc"]), {})
        result.update(
            ready=node.get("inputs_ready"),
            links=[
                dict(slot=e["slot"], state=e["state"])
                for e in flow["edges"]
                if e["doc"] == flow["doc"]
            ][:20],
        )
    if view["kind"] == "intake":
        result["state"] = "check_intake"
    return result


class Team:
    def __init__(self, spaces, *, owner=None, participants=()):
        from office_links import Links

        self.links = Links(spaces, owner) if owner else None
        self.spaces = spaces
        self._bindings = {}
        self.forms = None
        self.personal_cards = None
        self.presence = None
        if participants:
            from office_presence import Presence

            self.presence = Presence(spaces.app, participants)

    def pair(self, employee, bearer):
        # Private adapter issued by the host. No issuer token in a desktop profile.
        secret = secrets.token_urlsafe(32)
        self._bindings[sha(secret.encode())] = (employee, bearer)
        return secret

    def authenticate(self, secret, opening, throttle):
        found = self._bindings.get(sha(secret.encode()))
        if not found:
            fail(401)
        actor, bearer = found
        session = self.spaces.authenticate(bearer, opening=opening, throttle=throttle)
        if session.person != actor:
            fail(401)
        return session

    def asset(self, session, msg):
        a = self.spaces.app
        actor = self.spaces.require(session)
        if msg.get("op") == "form.file" and self.forms:
            return self.forms.asset(session, msg)
        if msg.get("op") == "personal.file":
            from office_copies import original

            exact(msg, "op", "item", "name", "digest")
            with a.cv:
                _, row, obj = original(a, actor, msg["item"])
                if row["name"] != msg["name"] or obj.digest != msg["digest"]:
                    fail(409)
                return obj
        if msg.get("op") == "archive.file":
            from office_archive import original

            exact(msg, "op", "id", "pin", "position", "name", "digest")
            _, row, obj = original(a, actor, msg["id"], msg["pin"], msg["position"])
            if obj.digest != msg["digest"] or msg["name"] != row["path"].split("/")[-1]:
                fail(409)
            return obj
        exact(msg, "op", "doc", "version", "digest", "name")
        with a.cv:
            doc, _ = _document(a, actor, msg["doc"])
            v = a.version(actor, doc["id"], msg["version"], download=True)
            info = _meta(a, actor, v)
            result = a.attachment(actor, doc["id"], v["id"])
            if info["name"] != msg["name"] or result.digest != msg["digest"]:
                fail(409)
            return result

    def request(self, session, desk, msg, *, upload=None):
        a = self.spaces.app
        if type(msg) is not dict:
            fail(400)
        op = msg.get("op")
        if (
            upload is not None
            and op not in ("archive.put", "intake.put")
            and (
                op != "commit"
                or type(msg.get("intent")) is not dict
                or msg["intent"].get("kind") not in ("collect", "deposit", "personal")
            )
        ):
            fail(400)
        actor = self.spaces.require(session)
        if type(op) is str and op.startswith("intake."):
            from office_collection import handle

            result = handle(a, actor, msg, upload)
            return result, ("intake", [msg, result, None])
        if type(op) is str and op.startswith("collection."):
            from office_collection_review import handle

            if op in (
                "collection.planCut", "collection.cuts", "collection.snapshot",
                "collection.candidate", "collection.proposals", "collection.baseline",
                "collection.compare",
            ):
                with a.cv:
                    before = stamp(a, "workday.get"), a._next_boundary()
                return handle(a, actor, msg), before
            return handle(a, actor, msg), None
        if self.forms and type(op) is str and op.startswith("form."):
            return self.forms.handle(session, msg)
        if op in ("tone.read", "tone.set") and self.personal_cards:
            return self.personal_cards.request(session, msg)
        if op == "watch" and self.presence:
            change = self.presence.watch(
                actor, msg, lambda: self.spaces.require(session)
            )
            return change, ("watch", change)
        if op == "employee.sheet" and self.links:
            info, fence = self.links.sheet(session, msg)
            return info, ("link", fence)
        if op == "employee.question" and self.links:
            info, fence = self.links.question(session, msg)
            return info, ("link", fence)
        if op == "connection" and self.links:
            info, fence = self.links.query(session, msg)
            return info, ("link", fence)
        if op == "personal.file":
            with a.tx():
                asset = self.asset(session, msg)
                a.event("copy-download-authorized", msg["item"], actor)
            return asset, None
        if op == "archive.file":
            with a.tx():
                asset = self.asset(session, msg)
                a.event(
                    "archive-download-authorized",
                    msg["id"] + "/" + str(msg["position"]),
                    actor,
                )
            return asset, None
        if isinstance(op, str) and op.startswith("archive."):
            from office_archive import handle

            if op in (
                "archive.put",
                "archive.pack",
                "archive.begin",
                "archive.seal",
                "archive.abandon",
            ):
                return handle(a, actor, msg, upload), None
            with a.cv:
                before = stamp(a, "workday.get"), a._next_boundary()
            return handle(a, actor, msg, upload), before
        if op == "commit":
            exact(msg, "op", "id", "pin", "intent")
            if (
                self.links
                and type(msg["intent"]) is dict
                and msg["intent"].get("kind") in ("link", "unlink")
            ):
                return self.links.commit(session, msg), None
            return commit(
                a,
                desk,
                actor,
                session.login,
                msg["id"],
                msg["pin"],
                msg["intent"],
                upload=upload,
            ), None
        with a.cv:
            self.spaces.require(session)
            before = stamp(a, "workday.get"), a._next_boundary()
            if op == "asset":
                with a.tx():
                    asset = self.asset(session, msg)
                    a.event("shelf-download-authorized", msg["version"], actor)
                return asset, None
            if op == "home":
                if self.presence:
                    before = before[0], self.presence.boundary()
                exact(msg, "op")
                result = dict(
                    intake=True,
                    day=today(a, actor, for_monitor=bool(self.presence)),
                    library=board(a, actor),
                    at=a.now(),
                    connection=self.links.status(session) if self.links else None,
                )
                if self.personal_cards and self.personal_cards.available(session):
                    result["personalCards"] = True
                if self.presence:
                    from office_presence import observe

                    result["coordination"] = observe(
                        a, actor, result["day"], result["library"]
                    )
                    for task in result["day"]["queue"]:
                        task.pop("doc", None)
            elif (
                op == "routine.suggest"
                and self.presence
                and actor in self.presence.actors
            ):
                from office_routines import suggest

                before = before[0], self.presence.boundary()
                result = suggest(self.spaces, session, msg)
            elif (
                op == "memory.history"
                and self.presence
                and actor in self.presence.actors
            ):
                from office_memory import history_page

                before = before[0], self.presence.boundary()
                result = history_page(a, actor, msg)
            elif op == "consult.view" and self.presence:
                from office_consult import view

                result = view(a, actor, msg)
            elif op == "personal.view":
                from office_copies import detail

                exact(msg, "op", "item")
                result = detail(a, actor, msg["item"])
            elif op == "library":
                from office_library import library_page

                exact(msg, "op", "before", "query", "category", "state")
                result = library_page(
                    a, actor, msg["before"], msg["query"], msg["category"], msg["state"]
                )
            elif op == "inspect":
                exact(msg, "op", "item")
                result = inspect_item(a, actor, msg["item"])
            elif op == "trace":
                result = _trace(a, actor, msg)
            elif op == "plan":
                exact(msg, "op", "intent")
                if self.presence:
                    before = before[0], self.presence.boundary()
                if (
                    self.links
                    and type(msg["intent"]) is dict
                    and msg["intent"].get("kind") in ("link", "unlink")
                ):
                    result = self.links.plan(session, msg["intent"])[0]
                else:
                    result = preview(a, desk, actor, session.login, msg["intent"])
            elif op == "receipt":
                exact(msg, "op", "id", "pin")
                result = receipt(a, actor, msg["id"], msg["pin"])
            elif op in ("view", "original"):
                exact(msg, "op", "doc", "version")
                result = file_view(
                    a, actor, msg["doc"], msg["version"], original=op == "original"
                )
                if op == "view" and self.presence:
                    from office_consult import exchanges

                    d, role = _document(a, actor, msg["doc"])
                    if role in ("editor", "reviewer"):
                        v = a.version(actor, d["id"], msg["version"])
                        notes = exchanges(a, actor, d, v)
                        if notes:
                            result["exchanges"] = notes
            else:
                fail(404)
        return result, before

    def guard(self, session, before):
        a = self.spaces.app
        self.spaces.require(session)
        if before:
            serial, until = before
            if serial == "intake":
                from office_collection import guard

                with a.cv:
                    # No TTL in the delivery ledger. The session itself was
                    # checked above, including its separate expiry and fencing.
                    if until[2] != a.db.total_changes:
                        guard(a, session.person, until[0], until[1])
                        until[2] = a.db.total_changes
                return
            if serial == "personal_cards":
                if not self.personal_cards:
                    fail(409)
                self.personal_cards.guard(session, until)
                return
            if serial == "forms":
                self.forms.guard(session, until)
                return
            if serial == "watch":
                actor = self.spaces.require(session)
                check = self.presence.watch(
                    actor,
                    dict(op="watch", since=None, wait_ms=0),
                    lambda: self.spaces.require(session),
                )
                if check != until:
                    fail(409, "Read the current signal")
                return
            if serial == "link":
                self.links.guard(session, until)
                return
            if (until is not None and a.now() >= until) or serial != stamp(
                a, "workday.get"
            ):
                fail(409, "Refresh your desk")
