"""Exercise independent synthetic workspaces and emit no document content or identities."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from office_delivery_notes import end_of
from office_workflow import visible

from qa_hestia_presence import check
from qa_team_lab import TEAM
from qa_team_vault import vault
from test_office_memory import act, choose, item, put, source
from test_office_workflow import day, flow, receipt
from test_team_office import action, collect
from test_team_vault import connected


def views():
    stages = {}
    readers = {
        "lib-jb": ("qa", "clerk", "planner", "viewer", "manager"),
        "lib-prk": ("editor", "buyer", "lead", "manager", "viewer"),
    }
    check(len(TEAM) == 10, "Expected ten synthetic people")

    def snapshot(c, name, expected, *, example=False, extra=False):
        rows = {}
        for who in TEAM:
            base = flow(c, who)
            b = base.get("memory", {})
            check(not base["limited"] and not b.get("limited"), "Partial read")
            records = b.get("records", [])
            shown = []
            links = {}
            for company, (state, finding, rights) in expected.items():
                people = readers[company][:3]
                if state == "verify":
                    people = people[::2]
                if who not in people:
                    continue
                company_rows = [r for r in records if r["company"] == company]
                mark = example and company == "lib-jb"
                check(
                    len(company_rows) == (2 if mark else 1), "Missing or duplicate item"
                )
                row = company_rows[0]
                check(
                    (row["state"], row["finding"]) == (state, finding),
                    "Unexpected workflow",
                )
                check(
                    sorted(row["actions"]) == sorted(rights.get(who, [])),
                    "Incorrect authority",
                )
                check(
                    len(row["sources"]) == (1 if state == "verify" else 2),
                    "Unexpected source",
                )
                if mark:
                    prior = company_rows[1]
                    check(
                        prior["state"] == "confirmed" and prior["outcome"] == "aligned",
                        "Unconfirmed reference",
                    )
                    check(
                        row["history"] == [] and row["outcome"] is None,
                        "Imported decision",
                    )
                    links[row["id"]] = prior["id"]
                shown.extend(company_rows)
            check(
                shown == records and b.get("examples", {}) == links,
                "Unexpected reader or precedent",
            )
            rows[who] = [
                dict(
                    state=r["state"],
                    finding=r["finding"],
                    actions=r["actions"],
                    attention=r["attention"],
                    outcome=r["outcome"],
                    earlier=r["id"] in links,
                )
                for r in records
            ]
        stages[name] = [rows[k] for k in readers["lib-prk" if extra else "lib-jb"]]

    def jb(state, finding, **rights):
        return {"lib-jb": (state, finding, rights)}

    with TemporaryDirectory() as d:
        root = Path(d) / "lab"
        with vault(root) as f:
            c = connected(f)
            expires = day(2)
            put(c, through=expires)
            snapshot(c, "single", {})
            draft = c.apply(
                "clerk",
                collect("演练 · 仓库 · 记录", source("仓库"), category="collaboration"),
            )
            snapshot(c, "draft", {})
            c.apply("planner", action("review", draft))
            snapshot(c, "reviewed", {})
            b = c.apply("planner", action("publish", draft))
            open_overlap = jb("open", "overlap", qa=["take"], clerk=["take"])
            snapshot(c, "overlap", open_overlap)
            original = item(c)
            c.plan("viewer", choose(original, "take"), 409)
            act(c, "qa", "take")
            owner = jb("owned", "overlap", qa=["submit", "release"])
            review = jb(
                "review", "overlap", qa=["release"], planner=["confirm", "return"]
            )
            snapshot(c, "owned", owner)
            act(c, "qa", "submit", "先核对样品去向", "distinct")
            snapshot(c, "review", review)
            act(c, "planner", "return", "请明确分别送往哪个试验组")
            snapshot(c, "returned", owner)
            act(c, "qa", "submit", "销售负责甲组，仓库负责乙组", "distinct")
            snapshot(c, "clarified", review)
            token = act(c, "planner", "confirm", "已对照两组独立需求")
            complete = jb("confirmed", "overlap")
            snapshot(c, "settled", complete)
            prior = item(c)
            check(f.lab.team.presence.faults == 0, "Monitor failed")
        with vault(root, resume=True) as f:
            c = connected(f)
            check(prior == item(c), "Restart lost the decision")
            check(
                c.request("planner", receipt(token))["state"] == "confirmed",
                "Missing receipt",
            )
            snapshot(c, "restart", complete)
            b = put(c, "仓库", b, order="暂缓")
            snapshot(c, "conflict", jb("open", "conflict", qa=["take"], clerk=["take"]))
            act(c, "clerk", "take")
            snapshot(c, "blocked", jb("owned", "conflict", clerk=["release"]))
            c.plan(
                "clerk", choose(item(c, "clerk"), "submit", "尚未解决", "aligned"), 409
            )
            b = put(c, "仓库", b, order="已撤回")
            snapshot(
                c, "revised", jb("owned", "consistent", clerk=["submit", "release"])
            )
            act(c, "clerk", "submit", "仓库复核后撤回本次安排", "aligned")
            snapshot(
                c,
                "resubmitted",
                jb(
                    "review",
                    "consistent",
                    clerk=["release"],
                    planner=["confirm", "return"],
                ),
            )
            act(c, "planner", "confirm", "按新依据核对完成")
            snapshot(c, "aligned", jb("confirmed", "consistent"))
            put(c, ref="SYN-M8", shared="SYN-NEXT")
            put(c, "仓库", ref="SYN-N8", shared="SYN-NEXT")
            snapshot(c, "previous", open_overlap, example=True)
            put(c, company="lib-prk", shared="SYN-NEXT", ref="SYN-M8")
            snapshot(c, "separate", open_overlap, example=True, extra=True)
            put(
                c,
                "仓库",
                company="lib-prk",
                shared="SYN-NEXT",
                ref="SYN-N8",
                order="暂缓",
            )
            second = ("open", "conflict", {"editor": ["take"], "buyer": ["take"]})
            snapshot(
                c,
                "parallel",
                dict(open_overlap, **{"lib-prk": second}),
                example=True,
                extra=True,
            )
            # Advance only the view clock. Pairing and session clocks stay real.
            expired = jb("verify", "expired")
            expiry_rows = {}
            for who in TEAM:
                with f.a.cv, patch.object(f.a, "now", return_value=end_of(expires)):
                    current = visible(f.a, who).get("memory", {})
                check(not current.get("examples"), "Expired precedent still visible")
                states = sorted(
                    (r["state"], r["finding"]) for r in current.get("records", [])
                )
                check(
                    states
                    == sorted(
                        ([("open", "overlap")] if who in readers["lib-jb"][:3] else [])
                        + ([expired["lib-jb"][:2]] if who in ("qa", "planner") else [])
                        + ([second[:2]] if who in readers["lib-prk"][:3] else [])
                    ),
                    "Unexpected expiry audience",
                )
                expiry_rows[who] = [
                    dict(
                        state=r["state"],
                        finding=r["finding"],
                        actions=r["actions"],
                        attention=r["attention"],
                        outcome=r["outcome"],
                        earlier=False,
                    )
                    for r in current.get("records", [])
                ]
            stages["expired"] = [expiry_rows[k] for k in readers["lib-jb"]]
            check(f.lab.team.presence.faults == 0, "Monitor failed")
    return dict(
        synthetic=True,
        people=len(TEAM),
        reads=len(stages) * len(TEAM),
        paired_reads=(len(stages) - 1) * len(TEAM),
        expiry_view_reads=len(TEAM),
        roles=["author", "colleague", "reviewer", "reader", "other_company"],
        stages=stages,
    )


if __name__ == "__main__":
    print(json.dumps(views(), indent=2))
