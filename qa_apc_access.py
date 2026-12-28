"""Offline host binding for approved synthetic Office publications.

The caller is the isolated lab supervisor. No request, employee or model can
supply approvals, audiences, role definitions, evidence order or epoch values.
A curator's metadata pin is checked without conferring download on a reader.
"""

from dataclasses import dataclass, replace
from hashlib import sha256
import threading
import re
import unicodedata

from central import Rejected
from office_apc import Lease
from office_hestia import source_review_required


def review_required(body):
    # Quoted instructions never grant rights. In addition to the usual control
    # frames, decline role-prefixed lines from even a reviewed common source.
    plain = "".join(
        c
        for c in unicodedata.normalize("NFKC", body)
        if unicodedata.category(c) != "Cf"
    )
    return (
        source_review_required(body)
        or re.search(
            r"^\s*(system|developer|assistant|tool|系统(?:指令|消息)?|开发者|助手|工具)\s*:",
            plain,
            re.I | re.M,
        )
        is not None
    )


class Unavailable(PermissionError):
    def __init__(self):
        super().__init__("Evidence unavailable")


@dataclass(frozen=True)
class Reviewed:
    doc: str
    curator: str
    company: str
    project: str
    audience: frozenset[str]
    classification: str
    pin: tuple[str, int]
    digest: str


class Roster:
    """One generation per trusted approval set, with no listing for readers."""

    def __init__(self, app, reviews):
        self._app = app
        self._approved = {}
        self._lock = threading.Lock()
        for doc in reviews:
            if type(doc) is not Reviewed or doc.doc in self._approved:
                raise ValueError("ambiguous source")
            if doc.classification != "approved-shared-note":
                continue
            if type(doc.audience) is not frozenset or len(doc.audience) < 2:
                raise ValueError("need a reviewed audience")
            self._approved[doc.doc] = doc

    def _match(self, doc, employee, company, project):
        with self._lock:
            review = self._approved.get(doc)
        if (
            review is None
            or employee not in review.audience
            or company != review.company
            or project != review.project
        ):
            raise Unavailable()
        app = self._app
        try:
            with app.cv:
                app.need(employee, doc, "read")
                app.need(review.curator, doc, "publish")
                head = app.attachment(review.curator, doc)
                if head.revision != review.pin or head.digest != review.digest:
                    raise Unavailable()
        except Rejected:
            raise Unavailable() from None
        return review

    def validate(self, doc, employee, company, project, version, body):
        result = self._match(doc, employee, company, project)
        if (
            result.pin[0] != version
            or type(body) is not str
            or sha256(body.encode()).hexdigest() != result.digest
            or review_required(body)
        ):
            raise Unavailable()
        with self._lock:
            if result is not self._approved.get(doc):
                raise Unavailable()
        return result

    def attach(self, lease, doc, project, version, text):
        if type(lease) is not Lease or lease.shared is not None:
            raise Unavailable()
        lease.check()
        scope = lease.scope
        if scope.audience != project or scope.purpose != "qa":
            raise Unavailable()
        args = doc, scope.actor, scope.company, project, version, text
        authority = self.validate(*args)

        def live():
            try:
                return lease.current() is True and authority is self.validate(*args)
            except PermissionError:
                return False

        if scope.acl_epoch != authority.pin[1] + 1:
            raise Unavailable()
        return replace(lease, current=live)

    def withdraw(self, doc):
        with self._lock:
            self._approved.pop(doc, None)
