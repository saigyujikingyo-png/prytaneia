"""The original #34 control runs alone, without an attention worker or model."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from central import Rejected
from office_library import project_role
from office_links import Member
from office_reminders import CentralReminders, DirectChat, current
from office_workflow import visible
from qa_attention_host import A, B, FORMAL, PEOPLE, START, world
from qa_team_plugins import Directory
from qa_wecom_inbox import BOT, OWNER
from test_office_reminders import Outbox

PARTICIPANTS = {"qa": "sales", "clerk": "warehouse", "planner": "reviewer"}


class DirectorySample(Directory):
    """No SDK required. Reuse Directory.recipient and verified_chat checks."""

    def __init__(self, a):
        self.a, self.online = a, True
        self.members, self.chats = {}, {}
        for actor in PEOPLE.values():
            company = B if actor in ("lead", "editor") else A
            try:
                role = project_role(a, actor, company)
            except Rejected:
                continue
            user = OWNER if actor == "qa" else "sample-" + actor
            member = Member(
                self.directory,
                self.tenant,
                user,
                actor,
                company,
                1,
                START + 7 * 86400,
                True,
            )
            self.members[actor] = member
            if role in ("editor", "reviewer"):
                self.chats[actor] = DirectChat(
                    member, BOT, "single", 1, member.expires, True
                )


class Inbox(Outbox):
    def __init__(self):
        super().__init__()
        self.lose = set()

    async def offer(self, user, admit):
        result = await super().offer(user, admit)
        if user in self.lose:
            self.lose.remove(user)
            raise TimeoutError
        return result


class Control:
    def __init__(self, host):
        self.host = host
        self.inbox = Inbox()
        self.counts = Counter()
        self.history = []
        self._attach()

    def _attach(self):
        self.a = self.host.a
        self.directory = DirectorySample(self.a)
        self.hub = CentralReminders(self.a, self.directory, self.inbox)

    def restart(self):
        frozen = self.ledger()
        self.hub.close()
        self.host.restart()
        self._attach()
        if frozen != self.ledger():
            raise AssertionError("Central journal or work changed on restart")
        self.counts["restart_verified"] += 1

    def ledger(self):
        with self.a.cv:
            return tuple(
                tuple(
                    map(
                        tuple,
                        self.a.db.execute("SELECT * FROM " + t + " ORDER BY rowid"),
                    )
                )
                for t in (
                    "central_notices",
                    "central_reasons",
                    "central_results",
                    "tasks",
                    "staff",
                    "grants",
                    "changes",
                )
            )

    def projection(self):
        """The reason a desk could act is separate from a new channel admission."""
        stages, ready, withheld = {}, [], {}
        delta = 0
        with self.a.cv:
            for actor, title in PARTICIPANTS.items():
                board = visible(self.a, actor, shared_only=True)
                if board["limited"]:
                    withheld[title] = "incomplete"
                    continue
                reasons = current(self.a, actor, A)
                if not reasons:
                    continue
                row = board["matters"][0]
                delta = max(delta, row["days"] or 0)
                (reason,) = reasons
                stage = reason.reason
                if stage == "take" and "recheck" in row["options"]:
                    stage = "follow"
                stages[title] = stage
                try:
                    address, eligible = self.hub._eligible(actor)
                except (Rejected, OSError):
                    withheld[title] = "route"
                    continue
                if reason not in eligible:
                    withheld[title] = "withdrawn"
                    continue
                if not self.hub._new(reason):
                    old = self.a.one(
                        """SELECT 1 FROM central_reasons r
                           LEFT JOIN central_results s USING(ticket)
                           WHERE r.matter=? AND (s.result IS NULL OR s.result='unknown')""",
                        (reason.matter,),
                    )
                    withheld[title] = "unknown" if old else "already"
                    continue
                latest = self.a.one(
                    """SELECT max(created) FROM central_notices n
                       LEFT JOIN central_results s USING(ticket) WHERE n.recipient=?
                       AND (s.result IS NULL OR s.result!='withheld')""",
                    (address.recipient,),
                )[0]
                if latest is not None and self.a.now() < latest + self.hub.cooldown:
                    withheld[title] = "cooldown"
                    continue
                ready.append(title)
        available = {
            s
            for p, s in stages.items()
            if withheld.get(p) not in ("unknown", "route", "withdrawn")
        }
        if not available:
            target = "none"
        elif "unknown" in withheld.values():
            target = "other_only"
        else:
            (target,) = available
        return dict(
            target=target, actionable=stages, ready=ready, withheld=withheld, days=delta
        )

    def scan(self, workers=1):
        """Only this separate host has a channel. It accepts #34's fixed body."""
        if type(workers) is not int or not 1 <= workers <= 10:
            raise ValueError("Unsupported sweep concurrency")
        before = self.projection()
        start = len(self.inbox.frames)
        if workers == 1:
            receipts = list(asyncio.run(self.hub.sweep()))
        else:
            gate = Barrier(workers)

            def sweep(_):
                gate.wait(10)
                return asyncio.run(self.hub.sweep())

            with ThreadPoolExecutor(workers) as pool:
                receipts = [
                    r for group in pool.map(sweep, range(workers)) for r in group
                ]
        people = {
            m.user: PARTICIPANTS.get(k, "other")
            for k, m in self.directory.members.items()
        }
        sent = [
            people.get(f["body"]["chatid"], "unassigned")
            for f in self.inbox.frames[start:]
        ]
        self.counts.update(
            scans=workers,
            frames=len(sent),
            duplicates=len(sent) - len(set(sent)),
            wrong_recipients=len(set(sent) - set(before["ready"])),
            missing_routes=len(set(before["ready"]) - set(sent)),
            unknown_replays=sum(before["withheld"].get(p) == "unknown" for p in sent),
        )
        for r in receipts:
            self.counts["central_" + r.result] += 1
            if self.hub.status(r.ticket) != r:
                raise AssertionError("Original central receipt not recoverable")
        self.history.append(
            dict(at=self.host.at, workers=workers, sent=sorted(sent), **before)
        )


def control(events):
    """Replay business writes in the separate original host. No future peeking.

    Project after each commit. Reserve a one-second sweep window so simultaneous
    scans and a channel fault can arrive before the first offer.
    """
    trace, due, peak = [], None, 0
    with world() as host:
        c = Control(host)
        for event in events:
            at, op = event["at"], event["op"]
            if due is not None and due < at:
                host.advance(due)
                c.scan()
                due = None
            host.advance(at)
            if op == "prior_receipt":
                if event["result"] != "unknown":
                    raise ValueError("Unexpected channel state")
                c.inbox.lose.add(c.directory.members[PEOPLE[event["actor"]]].user)
            if op == "restart":
                c.restart()
            changed = host.business(event)
            if changed and op in FORMAL:
                due = min(due, at + 1) if due is not None else at + 1
            if op in ("scan", "clock") or (due is not None and due <= at):
                c.scan(event.get("workers", 1))
                due = None
            state = c.projection()
            peak = max(peak, state["days"])
            trace.append(dict(at=at, **state))
        if due is not None:
            host.advance(due)
            c.scan()
        state = c.projection()
        c.counts["peak_late_days"] = peak
        c.counts["outstanding_receipts"] = len(c.hub.unsettled())
        c.counts["desks"] = len(host.team.presence.actors)
        c.counts["revision"] = host.edition
        c.hub.close()
        return dict(state=state, trace=trace, sweeps=c.history, counts=dict(c.counts))
