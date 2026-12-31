"""Finite host turn for an already approved synthetic evidence subscription.

No chat text, actor assignment by an event, scheduler, model transport or send
method. The host binds the subject and credential resolver before a publication.
"""
from time import monotonic

from central import Rejected
from office_files import fail
from office_quiet import _hash


class PublicationTurn:
    def __init__(self, observer, actor, ref):
        self.observer = observer
        self.ref = _hash(ref)
        self.actor = actor
        self._rejected = self._offline_head = 0
        # Do not follow future rebindings to another account or route.
        with observer.app.cv:
            observer._require()
            address = observer.host._hub._recipient(actor)
            self._owner = address.recipient
            self._route = address.route
            if self._route != observer.host._hub.routes.get(actor):
                fail(403)

    def _enrolled(self):
        return self.observer.app.one(
            "SELECT 1 FROM focus WHERE owner=? AND route=? AND ref=?",
            (self._owner, self._route, self.ref),
        )

    def _notice(self):
        return self.observer.app.one(
            "SELECT coalesce(max(seq),0) FROM quiet_events WHERE source='evidence' AND ref=?",
            (self.ref,),
        )[0]

    def _enroll(self):
        o = self.observer
        address = o.host._hub._recipient(self.actor)
        if (address.recipient, address.route) != (self._owner, self._route):
            fail(403)
        # watch checks the current grant and scene, without pre-reading tools.
        o.watch(self.actor, self.ref)

    def wait_once(self, seconds, ready=None):
        """Wait for a change, a due task, or the finite timeout. Never poll a model."""
        if type(seconds) not in (int, float) or not 0 <= seconds <= 30:
            fail(400)
        o = self.observer
        a, h = o.app, o.host
        end = monotonic() + seconds
        with a.cv:
            o._require()
            if ready is not None:
                ready.set()
            while not self._enrolled():
                if a.stopping or h._observer is not o or h is not a._quiet_owner:
                    return
                now = a.now()
                # Existing mandatory work has priority over a first enrollment.
                due = h.health()["next_at"]
                other = o.next_at() if not h._foreground else None
                alarms = [t - now for t in (due, other) if t is not None]
                if alarms and min(alarms) <= 0:
                    break
                seq = self._notice()
                head = o._head(self.ref)
                if not h._foreground and seq > self._rejected and head > self._offline_head:
                    try:
                        self._enroll()
                    except (PermissionError, Rejected):
                        self._rejected = seq
                        return "denied"
                    except OSError:
                        self._offline_head = head
                        return "offline"
                    break
                left = end - monotonic()
                if left <= 0:
                    return
                a.cv.wait(min([left, *alarms]))
        # Delivery, budget, fresh authorization, invalidation and final commit
        # are still performed by the original Office host and observer.
        return o.wait_once(max(0, end - monotonic()))
