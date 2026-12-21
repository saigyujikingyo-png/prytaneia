"""Optional personal contact for one job, role and audience. No staff directory."""

import math

from central import Rejected, encode, ident
from office_files import fail, finite, key, sha
from office_storage import DIGEST


AUDIENCE = {
    "source": "receiving_coordinators",
    "recipient": "input_stewards",
    "reviewer": "receiving_editors",
}
CONTACT_LIMIT = 256


def _hash(parts):
    return sha(encode(parts).encode())


def _selector(role, slot):
    if ident(role) not in AUDIENCE:
        fail(400, "Unknown contact role")
    if role == "reviewer":
        if slot is not None:
            fail(400, "Review contact belongs to the document")
        return ""
    return ident(slot)


class Contacts:
    def _can_coordinate(self, actor, plan):
        return bool(
            plan
            and self._coordinator(actor, plan)
            and self.allowed(actor, plan["doc"], "discover")
        )

    def _can_supply(self, actor, rule):
        return self._steward(actor, rule) and self.allowed(
            actor, rule["source"], "discover"
        )

    def _coordinator_deadline(self, actor, doc):
        # Either of the existing coordinator grants is sufficient.
        choices = [self._active_grant(actor, doc, cap) for cap in ("edit", "publish")]
        last = max(
            (math.inf if g[0] is None else g[0] for g in choices if g),
            default=0,
        )
        return min(self._grant_deadline(actor, doc, "read", "discover"), last)

    def _contact_scope(self, actor, plan, role, slot, expires):
        """Check the named participant. Never infer contact consent from a field grant."""
        if not plan or not plan["entity"]:
            fail()
        doc = plan["doc"]
        rule = None
        if slot:
            rule = next((r for r in self._slots(doc) if r["slot"] == slot), None)
            if not rule or not rule["entity"]:
                fail()
        if role == "source":
            if not self._can_supply(actor, rule):
                fail()
            until = self._grant_deadline(
                actor, rule["source"], "read", "discover", "publish"
            )
        else:
            if not self._can_coordinate(actor, plan):
                fail()
            if role == "reviewer":
                if not self._in_team(actor, plan["reviewers"]):
                    fail()
                until = self._grant_deadline(
                    actor, doc, "read", "discover", "history", "publish"
                )
            else:
                until = self._coordinator_deadline(actor, doc)
        if not self.now() < expires <= until:
            fail(409, "Contact period exceeds current rights")
        public = dict(
            person=actor,
            doc=doc,
            role=role,
            slot=slot or None,
            audience=AUDIENCE[role],
            # The document and the people permitted to see this name may
            # belong to different entities. Both are part of the consent.
            entity=plan["entity"],
            audience_entity=rule["entity"] if role == "recipient" else plan["entity"],
            purpose=plan["purpose"],
            expires=expires,
        )
        # A withdrawn use ends prior links in both directions. A material
        # change need not hide people who volunteered to coordinate it.
        audience = [plan["epoch"], plan["recipients"], plan["reviewers"]]
        if rule:
            withdrawal = self.one(
                """SELECT max(id) FROM attestations
                                    WHERE doc=? AND slot=? AND expires IS NULL""",
                (doc, slot),
            )[0]
            audience.extend([rule["team"], rule["epoch"], withdrawal])
        return public, _hash(["contact.v1", public, audience])

    def _contact_preview(self, actor, doc, role, slot, expires):
        public, scope = self._contact_scope(actor, self._plan(doc), role, slot, expires)
        previous = self.one(
            """SELECT id,closed FROM contact_offers
            WHERE actor=? AND doc=? AND role=? AND slot=? ORDER BY issued DESC LIMIT 1""",
            (actor, doc, role, slot),
        )
        pin = _hash([scope, list(previous) if previous else None])
        return dict(public, pin=pin), scope

    def contact_preview(self, actor, doc, role, expires, *, slot=None):
        slot = _selector(role, slot)
        return self._read_graph(
            lambda: self._contact_preview(
                actor, ident(doc), role, slot, float(finite(expires))
            )[0]
        )

    def _check_contact_capacity(self, actor, doc, role, slot):
        # Never create an offer which makes a personal withdrawal list or
        # a job unreadable. Replacements have already closed their old row.
        for condition, keys in (
            ("actor=?", (actor,)),
            ("doc=? AND role=? AND slot=?", (doc, role, slot)),
        ):
            query = f"FROM contact_offers WHERE closed IS NULL AND expires>? AND {condition}"
            params = (self.now(), *keys)
            if not self.one(
                f"SELECT 1 {query} LIMIT 1 OFFSET ?", (*params, CONTACT_LIMIT - 1)
            ):
                continue
            rows = self.db.execute(f"SELECT * {query}", params)
            active = 0
            for row in rows:
                if self._live_contact(self._plan(row["doc"]), row):
                    active += 1
                    if active >= CONTACT_LIMIT:
                        fail(409, "Contact capacity reached")

    def offer_contact(self, actor, doc, role, expires, pin, nonce, *, slot=None):
        slot = _selector(role, slot)
        expires = float(finite(expires))
        if not isinstance(pin, str) or not DIGEST.fullmatch(pin):
            fail(400, "Expected a personal contact preview")
        ident(doc)
        with self.tx():

            def issue():
                current, scope = self._contact_preview(actor, doc, role, slot, expires)
                if current["pin"] != pin:
                    fail(409, "Refresh the contact preview")
                # Scope has checked that this offer cannot outlive any
                # authority on which it depends. Other offers may expire.
                self._valid_until(expires)
                change = self.event("contact.offer", doc, actor)
                self.db.execute(
                    """UPDATE contact_offers SET closed=? WHERE
                      actor=? AND doc=? AND role=? AND slot=? AND closed IS NULL""",
                    (change, actor, doc, role, slot),
                )
                self._check_contact_capacity(actor, doc, role, slot)
                token = key()
                self.db.execute(
                    """INSERT INTO contact_offers
                    (id,actor,doc,role,slot,scope,expires,issued) VALUES (?,?,?,?,?,?,?,?)""",
                    (token, actor, doc, role, slot, scope, expires, change),
                )
                return {"offer": token}

            # The historical reply proves only the command's original opaque ID.
            return self.remember(
                actor, "contact.offer", nonce, [doc, role, slot, expires, pin], issue
            )

    def withdraw_contact(self, actor, offer, nonce):
        """Only the owner may retract, even after losing access to the job."""
        ident(offer)
        with self.tx():

            def close():
                row = self.one(
                    "SELECT doc,closed FROM contact_offers WHERE id=? AND actor=?",
                    (offer, actor),
                )
                if not row:
                    fail()
                if row["closed"] is not None:
                    fail(409, "Already closed")
                change = self.event("contact.withdraw", row["doc"], actor)
                self.db.execute(
                    "UPDATE contact_offers SET closed=? WHERE id=?", (change, offer)
                )
                return {"withdrawn": offer}

            return self.remember(actor, "contact.withdraw", nonce, [offer], close)

    def _live_contact(self, plan, row):
        try:
            public, scope = self._contact_scope(
                row["actor"], plan, row["role"], row["slot"], row["expires"]
            )
        except Rejected as e:
            if e.status in (404, 409):
                return None
            raise
        return public if row["scope"] == scope else None

    def _contacts(self, viewer, plan, role, rule=None):
        """Check both ends. A contact is never a grant or a review allocation."""
        doc = plan["doc"]
        if role == "recipient":
            if not self._can_supply(viewer, rule):
                return []
        elif not self._can_coordinate(viewer, plan) or (
            role == "reviewer" and not self.allowed(viewer, doc, "edit")
        ):
            return []
        result = []
        for row in self.db.execute(
            """SELECT * FROM contact_offers WHERE doc=? AND role=? AND slot=?
              AND closed IS NULL AND expires>? AND actor<>? ORDER BY actor""",
            (doc, role, rule["slot"] if rule else "", self.now(), viewer),
        ):
            if self._live_contact(plan, row):
                if len(result) >= CONTACT_LIMIT:
                    fail(409, "Too many contacts for a single view")
                result.append(dict(person=row["actor"], expires=row["expires"]))
        return result

    def organization(self, actor):
        """Private membership readback and the caller's own effective offers."""

        def project():
            projects = {}
            for p, t in self.db.execute(
                """SELECT m.project,t.id FROM members m
                LEFT JOIN teams t ON t.project=m.project AND EXISTS(
                SELECT 1 FROM team_members tm WHERE tm.team=t.id AND tm.person=m.person)
                WHERE m.person=? ORDER BY m.project,t.id""",
                (actor,),
            ):
                teams = projects.setdefault(p, [])
                if t:
                    teams.append(t)
            offers = []
            for row in self.db.execute(
                """SELECT * FROM contact_offers WHERE actor=?
                    AND closed IS NULL AND expires>? ORDER BY doc,slot,role""",
                (actor, self.now()),
            ):
                item = self._live_contact(self._plan(row["doc"]), row)
                if item:
                    if len(offers) >= CONTACT_LIMIT:
                        fail(409, "Too many active contact offers")
                    offers.append(dict(item, offer=row["id"]))
            view = dict(
                projects=[dict(project=p, teams=t) for p, t in projects.items()],
                offers=offers,
            )
            status = self.staff.state(actor)
            if status:
                view["staff_revision"] = status["revision"]
                view["connections"] = [
                    dict(r)
                    for r in self.db.execute(
                        "SELECT team,provider FROM staff_sources WHERE person=? ORDER BY team,provider",
                        (actor,),
                    )
                ]
            return view

        return self._read_graph(project)
