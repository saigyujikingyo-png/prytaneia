"""One independent synthetic pair of released fields. Never installs into a service."""

from io import BytesIO
from uuid import uuid4

from central import encode


def new():
    return uuid4().hex


class Supply:
    """Two existing synthetic contributors and one authorized comparison reader."""

    def __init__(self, a, *, pool=False):
        self.a = a
        self.sources = {}
        editor, desk = "lib-jb-editor", "lib-jb-reviewer"
        slots = []
        for who, slot, topic in [
            ("qa", "demand", "stock.request"),
            ("clerk", "free", "stock.available"),
        ]:
            doc = a.create(who, "lib-jb", "Synthetic " + slot, new())["doc"]
            v = a.draft(
                who,
                doc,
                BytesIO(("Synthetic input " + slot).encode()),
                None,
                "manual",
                new(),
            )["draft"]
            a.review(who, doc, v, new())
            version = a.publish(who, doc, v, None, new())["version"]
            self.sources[slot] = dict(
                doc=doc, version=version, who=who, topic=topic, event=0, decision=0
            )
            slots.append(dict(slot=slot, team=editor, source=doc, topic=topic))
        self.target = a.create("planner", "lib-jb", "合成备料 SYN-042", new())["doc"]
        rule = dict(
            id="availability",
            kind="stock",
            need="demand",
            supply="free",
            team=desk,
            sku="SYN-04",
            unit="kg",
        )
        if pool:
            rule["pool"] = "joint"
        a.configure_release(
            "local-operator",
            self.target,
            "supply",
            desk,
            desk,
            slots,
            {"lib-jb": "JB"},
            new(),
            checks=[rule],
        )
        self.release("demand", "120")
        self.release("free", "40")

    def release(self, slot, amount, *, review=False, active=True, ttl=1800):
        a, doc = self.a, self.sources[slot]
        who = doc["who"]
        if active:
            data = dict(sku="SYN-04", unit="kg", quantity=amount)
            if slot == "free":
                data["review_required"] = review
            doc["event"] = a.set_field(
                who,
                doc["doc"],
                doc["topic"],
                doc["version"],
                encode(data),
                doc["event"],
                new(),
            )["event"]
        doc["decision"] = a.attest(
            who,
            self.target,
            slot,
            doc["doc"],
            doc["version"] if active else None,
            doc["event"] if active else None,
            doc["decision"],
            active,
            a.now() + ttl if active else None,
            new(),
        )["decision"]


def rehearse():
    """Executable acceptance trace. Prints counts and states only, never profiles."""
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from qa_hestia_presence import check
    from qa_team_lab import TEAM
    from qa_team_vault import vault
    from test_office_presence import await_signal, observe
    from test_office_workflow import (
        arm,
        day,
        decide,
        enact,
        end,
        flow,
        matter,
        publish,
        receipt,
        suggest,
    )
    from test_team_vault import connected

    people = {"planner", "qa", "clerk"}
    work, watch = [], []

    def expect(c, who, expected):
        row = matter(c, who)
        check(row["state"] == expected, "Incorrect stage")
        work.append(expected)
        return row

    def evidence(c, expected):
        row = flow(c, "planner")["routines"][0]
        check(row["state"] == expected, "Incorrect condition")
        watch.append(expected)
        return row

    with (
        TemporaryDirectory() as temp,
        ThreadPoolExecutor(max_workers=len(TEAM)) as pool,
    ):
        path = Path(temp) / "exercise"
        with vault(path) as f:
            c = connected(f)
            before = {p: observe(c, p) for p in TEAM}
            publish(c)
            expect(c, "planner", "verify")
            check(not flow(c, "qa")["matters"], "A question was spread")
            b = publish(c, "仓库")
            cases = list(pool.map(lambda p: flow(c, p)["matters"], TEAM))
            visible = {p for p, v in zip(TEAM, cases) if v}
            check(visible == people, "Wrong audience")
            check(
                len({v[0]["id"] for v in cases if v}) == 1, "Separate case identifiers"
            )
            # Shared-library readers must see the new official documents,
            # but no case, action, or indication of a private discussion.
            outsiders = set(TEAM) - people
            after_files = {p: observe(c, p) for p in outsiders}
            check(
                all(
                    after_files[p]["attention"] == before[p]["attention"]
                    for p in outsiders
                ),
                "Unrelated alert",
            )
            refreshed = {p for p in outsiders if after_files[p] != before[p]}
            check(refreshed == {"viewer", "engineer"}, "Unexpected library visibility")
            check(expect(c, "qa", "open")["days"] == 2, "Date difference")
            take = decide(c, "clerk", "take")
            expect(c, "qa", "owned")
            check(
                all(observe(c, p) == after_files[p] for p in outsiders),
                "Discussion leaked",
            )
            stock = Supply(f.a)
            enact(c, "planner", arm(suggest(c, "planner", "库存够了提醒我"), "covered"))
            evidence(c, "waiting")
            stock.release("free", "140", review=True)
            check(evidence(c, "unknown")["source"] is None, "Unreleased stock")
            stock.release("free", "140")
            await_signal(f, "planner", lambda s: s.triggered == 1)
            ready = evidence(c, "ready")
            old = c.prepare("planner", end(ready))
            stock.release("free", "140", active=False)
            c.request("planner", old, 409)
            check(
                c.request("planner", receipt(old))["state"] == "unknown", "Stale click"
            )
            evidence(c, "unknown")
            stock.release("free", "125")
            publish(c, "仓库", b, date=day(1))
            faults = f.lab.team.presence.faults
        with vault(path, resume=True) as f:
            # No desktop is attached when both types of work are recovered.
            await_signal(f, "planner", lambda s: s.matters == 1 and s.triggered == 1)
            check(not f.lab.team.spaces._live, "Unexpected session")
            c = connected(f)
            check(expect(c, "qa", "ready")["owner"] == "clerk", "Owner changed")
            check(
                c.request("clerk", receipt(take))["state"] == "confirmed",
                "Lost receipt",
            )
            results = list(pool.map(lambda p: flow(c, p), TEAM))
            check(
                [p for p, v in zip(TEAM, results) if v["routines"]] == ["planner"],
                "Private condition",
            )
            enact(c, "planner", end(evidence(c, "ready")))
            check(not flow(c, "planner")["routines"], "Not acknowledged")
            decide(c, "clerk", "submit", "已核对最新交付资料")
            expect(c, "planner", "review")
            decide(c, "planner", "return", "请再核对发货日和数量")
            expect(c, "clerk", "ready")
            decide(c, "clerk", "submit", "按原数量复核，两边日期相符")
            decide(c, "planner", "confirm", "已复核两份正式版及数量")
            last = expect(c, "qa", "confirmed")
            check(
                all(matter(c, p)["state"] == "confirmed" for p in people),
                "Different outcomes",
            )
            check(faults + f.lab.team.presence.faults == 0, "Background reader fault")
    return dict(
        synthetic=True,
        desks=len(TEAM),
        related=len(people),
        unrelated_without_new_alert=len(outsiders),
        readers_with_library_refresh_only=len(refreshed),
        discussion_hidden_from=len(outsiders),
        shared_states=work,
        private_states=watch,
        private_readers=1,
        stale_confirmations=0,
        owner_restored_before_login=True,
        restarts=1,
        human_decisions=len(last["history"]),
        reader_faults=0,
    )


if __name__ == "__main__":
    print(encode(rehearse()))
