"""Rebuild a synthetic fixed task from a live Office desk.

These are host-side resolvers. There is deliberately no public prompt, schema,
identity selector, model endpoint or new team RPC. Revoke a session or change
a release and the old request can no longer yield a usable recommendation.
"""

from dataclasses import dataclass

from central import Obsolete
from office_consult import _resolve, _inspect, _sources
from office_files import fail
from office_fixed import comparison, followup, handover, intake, revision
from office_library import digest
from office_team import today


@dataclass(frozen=True, repr=False)
class LiveDesk:
    spaces: object
    session: object

    def _identity(self):
        actor = self.spaces.require(self.session)
        return actor, digest(["fixed/1", self.session.public(), self.session.epoch])

    def personal(self, expected):
        """Exact priority bands from the host. Pass the displayed day revision."""

        def resolve():
            a = self.spaces.app
            with a.cv:
                actor, scope = self._identity()
                day = today(a, actor)
                if day["revision"] != expected:
                    raise Obsolete("Day changed")
                self._identity()
                return handover(dict(day, revision=digest([scope, expected])))

        return resolve

    def submission(self, doc, version, key):
        """Do not expose comparisons, excerpts or the other reply to editors."""

        def resolve():
            a = self.spaces.app
            with a.cv:
                actor, scope = self._identity()
                case, role = _resolve(a, actor, dict(key=key, doc=doc, version=version))
                if role != "reviewer":
                    fail()
                if case["question"]:
                    raise Obsolete("Consultation already started")
                sources = _sources(a, actor, case)
                basis = digest([scope, case])
            diff = _inspect(a, sources)
            with a.cv:
                self._identity()
                current, role = _resolve(
                    a, actor, dict(key=key, doc=doc, version=version)
                )
                if (
                    role != "reviewer"
                    or basis != digest([scope, current])
                    or sources != _sources(a, actor, current)
                ):
                    raise Obsolete("Submission changed")
                return revision(basis, diff)

        return resolve

    def alert(self, doc, check, ref):
        """Restrict to one visible, current exception, never an arbitrary plan."""

        def resolve():
            a = self.spaces.app
            with a.cv:
                actor, scope = self._identity()
                row = a.comparison(actor, doc, check, ref)
                rules = [
                    r
                    for r in a._personal_checks(actor, a._plan(doc))
                    if r["id"] == check
                ]
                if len(rules) != 1 or rules[0].get("kind") not in ("stock", "dispatch"):
                    fail()
                if row["state"] not in ("conflict", "unverified"):
                    raise Obsolete("No current exception")
                self._identity()
                card = comparison(
                    digest([scope, doc, ref, row]), rules, row.get("values", {})
                )
                expected = (
                    "unknown"
                    if row["state"] == "unverified"
                    else ("shortage" if row["kind"] == "stock" else "late")
                )
                if card.deterministic()["result"] != expected:
                    raise Obsolete("Check changed")
                return card

        return resolve

    def requested_followup(self, text):
        """Preview just the reminder category. The host cannot register one here."""

        def resolve():
            _, scope = self._identity()
            return followup(scope, text)

        return resolve

    def selected_note(self, text):
        """Only an explicitly selected synthetic request in this live session."""

        def resolve():
            _, scope = self._identity()
            return intake(scope, text)

        return resolve
