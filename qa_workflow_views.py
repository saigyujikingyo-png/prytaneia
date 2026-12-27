"""Replay the synthetic desk tour via independent readers. Emit roles, never profiles."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from qa_hestia_presence import check
from qa_team_lab import TEAM
from qa_team_vault import vault
from qa_workflow_lab import Supply
from test_office_workflow import (
    arm,
    choice,
    day,
    decide,
    enact,
    end,
    flow,
    matter,
    publish,
    suggest,
)
from test_team_vault import connected


def views():
    stages = {}
    with TemporaryDirectory() as temp, vault(Path(temp) / "desk") as f:
        c = connected(f)

        def snapshot(name, state, rights, *, private=None, second=False):
            people = (
                ("editor", "buyer", "lead", "manager", "viewer")
                if second
                else ("qa", "clerk", "planner", "viewer", "manager")
            )
            audience = set(people[:3]) if state else set()
            if state == "verify":
                audience = {people[2]}
            rows = {}
            for user in TEAM:
                board = flow(c, user)
                check(not board["limited"], "Incomplete replay")
                project = "lib-prk" if second else "lib-jb"
                expected = "lib-jb" if user in ("qa", "clerk", "planner") else "lib-prk"
                check(
                    all(m["company"] == expected for m in board["matters"]),
                    "Wrong company",
                )
                cases = [m for m in board["matters"] if m["company"] == project]
                check(len(cases) == int(user in audience), "Unexpected reader")
                row = {}
                if cases:
                    case = cases[0]
                    check(case["state"] == state, "Out of sync")
                    check(
                        sorted(case["actions"]) == sorted(rights.get(user, [])),
                        "Unexpected action",
                    )
                    row = dict(
                        state=case["state"],
                        actions=case["actions"],
                        attention=case["attention"],
                        days=case["days"],
                    )
                watches = board["routines"]
                check(
                    len(watches) == int(user == "planner" and bool(private)),
                    "Private watch leaked",
                )
                if watches:
                    check(watches[0]["state"] == private, "Unexpected watch state")
                    if private == "unknown":
                        check(watches[0]["source"] is None, "Withdrawn proof visible")
                    row["personal"] = watches[0]["state"]
                rows[user] = row
            stages[name] = [rows[user] for user in people]

        publish(c)
        snapshot("question", "verify", {})
        previous = publish(c, "仓库")
        snapshot("difference", "open", {"qa": ["take"], "clerk": ["take"]})
        take = choice(matter(c), "take")
        enact(c, "qa", dict(take, option="supply"))
        snapshot("owned", "owned", {"qa": ["release"]})
        publish(c, "仓库", previous, date=day(2))
        snapshot("aligned", "ready", {"qa": ["submit", "release"]})
        decide(c, "qa", "submit", "已核实备货日")
        snapshot(
            "submitted", "review", {"qa": ["release"], "planner": ["confirm", "return"]}
        )
        decide(c, "planner", "confirm", "已核实数量和日期")
        snapshot("confirmed", "confirmed", {})
        stock = Supply(f.a)
        enact(c, "planner", arm(suggest(c, "planner", "库存够了提醒我"), "covered"))
        snapshot("waiting", "confirmed", {}, private="waiting")
        stock.release("free", "140")
        snapshot("enough", "confirmed", {}, private="ready")
        stock.release("free", None, active=False)
        snapshot("withdrawn", "confirmed", {}, private="unknown")
        stock.release("free", "140")
        enact(c, "planner", end(flow(c, "planner")["routines"][0]))
        publish(c, project="lib-prk", ref="SYN-13-L1", sku="SYN-07", quantity="80")
        publish(
            c,
            "仓库",
            project="lib-prk",
            ref="SYN-13-L1",
            sku="SYN-07",
            quantity="80",
            date=day(5),
        )
        snapshot(
            "parallel", "open", {"editor": ["take"], "buyer": ["take"]}, second=True
        )
        check(f.lab.team.presence.faults == 0, "Background reader failed")
    return dict(
        synthetic=True,
        reads=len(stages) * len(TEAM),
        roles=["sales", "warehouse", "reviewer", "reader", "another_company"],
        stages=stages,
    )


if __name__ == "__main__":
    print(json.dumps(views(), indent=2))
