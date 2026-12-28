"""Two isolated companies. Preinstalled SDK + TLS desks, memory transport only."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_reminders import CentralReminders, REMINDER
from qa_backend import require
from qa_central_wecom import MemoryBot
from qa_team_lab import laboratory
from qa_team_vault import vault
from qa_wecom_inbox import OWNER, message
from test_office_workflow import day, decide, matter, publish, choice, flow
from test_office_memory import put
from test_team_office import Client
from test_team_vault import connected


class LostAck(MemoryBot):
    def _ack(self, transport, packet):
        transport._reply_ack_timeout = 0.025


def check_frame(frame, user):
    require(
        frame["cmd"] == "aibot_send_msg"
        and frame["body"]
        == {
            "chatid": user,
            "msgtype": "markdown",
            "markdown": {"content": REMINDER},
        },
        "Unexpected envelope",
    )


def resident(root, settings):
    with laboratory(root, central_inbox=True, **settings) as f:
        h = f.central
        require(h is not None, "Preinstalled connectors required")
        c = Client(root)
        publish(c)
        require(not h.channel.frames, "Contact on one source")
        publish(c, "仓库")
        limit = time.monotonic() + 5
        while True:
            with f.a.cv:
                if (
                    f.a.one(
                        "SELECT count(*) FROM central_results WHERE result='accepted'"
                    )[0]
                    == 2
                ):
                    break
                remaining = limit - time.monotonic()
                require(remaining > 0, "Resident did not settle")
                f.a.cv.wait(remaining)
        require(not h.faults and len(h.channel.frames) == 2, "Incorrect reminder count")
        require(
            {p["body"]["chatid"] for p in h.channel.frames} == {OWNER, "sample-clerk"},
            "Unrelated recipient",
        )
        require(matter(c)["state"] == "open", "An ACK moved the workflow")
    require(h.closed, "Resident did not stop")
    return len(h.channel.frames)


def exercise(root, settings):
    with vault(root, **settings) as f:
        c = connected(f)
        directory = f.lab.team.links.owner
        bot = MemoryBot(directory)
        h = CentralReminders(f.a, directory, bot, cooldown=0)
        for actor in c.profiles:
            for op in ("wecom.send", "central.sweep", "central.status"):
                c.request(actor, dict(op=op, chatid=OWNER, content="hello"), 404)
        asks = []
        for actor in c.profiles:
            frame = message("today-" + actor, "/今日")
            frame["body"]["from"]["userid"] = (
                OWNER if actor == "qa" else "sample-" + actor
            )
            asks.append(frame)
        denied = message("deny", "/上交 测试.txt\n仅分配单聊")
        denied["body"]["from"]["userid"] = "sample-clerk"
        answers = asyncio.run(directory.messages(asks + [denied] + asks))
        require(
            set(answers)
            == {
                p["headers"]["req_id"]
                for p in asks
                if p["body"]["from"]["userid"]
                in {directory.members[actor].user for actor in h.routes}
            }
            and len(answers) == 6,
            "Passive callback scope",
        )
        publish(c)
        b = publish(c, "仓库")
        sales, store = matter(c, "qa"), matter(c, "clerk")
        require(
            sales["id"] == store["id"]
            and sales["revision"] != store["revision"]
            and sales["sources"] == store["sources"],
            "Shared work or personal revision changed",
        )
        require(
            not flow(c, "editor")["matters"] and not flow(c, "viewer")["matters"],
            "Outside the joint audience",
        )
        c.plan("clerk", choice(sales, "take"), 409)
        put(c)
        put(c, "仓库")
        with ThreadPoolExecutor(10) as pool:
            results = [
                r
                for group in pool.map(lambda _: asyncio.run(h.sweep()), range(10))
                for r in group
            ]
        require(
            len(results) == 2 and all(r.result == "accepted" for r in results),
            "Concurrent contact",
        )
        require(len(bot.frames) == 2, "Replay")
        for p, user in zip(
            sorted(bot.frames, key=lambda p: p["body"]["chatid"]),
            sorted([OWNER, "sample-clerk"]),
        ):
            check_frame(p, user)
        with f.a.cv:
            require(
                f.a.one("SELECT count(*) FROM central_reasons")[0] == 4,
                "Wrong aggregation",
            )
        decide(c, "qa", "take")
        c.plan("clerk", choice(store, "take"), 409)
        require(matter(c, "clerk")["owner"] == "qa", "Shared progress unavailable")
        publish(c, "仓库", b, date=day(2))
        require(len(asyncio.run(h.sweep())) == 1, "No reminder for changed sources")
        check_frame(bot.frames[-1], OWNER)
        decide(c, "qa", "submit", "已核对")
        require(len(asyncio.run(h.sweep())) == 1, "Missing reviewer")
        check_frame(bot.frames[-1], "sample-planner")
        decide(c, "planner", "confirm", "一致")
        require(not asyncio.run(h.sweep()), "Closed case received a message")
        require(matter(c)["state"] == "confirmed", "No confirmation")
        publish(c, project="lib-prk")
        publish(c, "仓库", project="lib-prk")
        silent = LostAck(directory)
        h2 = CentralReminders(f.a, directory, silent, cooldown=0)
        missed = asyncio.run(h2.sweep())
        require(
            len(missed) == 2 and all(r.result == "unknown" for r in missed),
            "Lost ACK not fenced",
        )
        require(
            len(silent.frames) == 2
            and {p["body"]["chatid"] for p in silent.frames}
            == {"sample-editor", "sample-buyer"},
            "Wrong second-company recipients",
        )
        require(not asyncio.run(h.sweep()), "Another worker replayed")
        require(directory.calls == 0, "Used ERP access to contact an employee")
        result = dict(
            profiles=len(c.profiles),
            denied_desk_calls=len(c.profiles) * 3,
            sdk=directory.wecom,
            passive_replies=len(answers),
            separate_revisions=True,
            stale_and_foreign_previews_denied=2,
            workers=10,
            coalesced_reasons=4,
            coalesced_frames=2,
            accepted=len(bot.frames),
            unknown=len(missed),
            erp_calls=directory.calls,
            final_state=matter(c)["state"],
        )
    with vault(root, resume=True, central_inbox=True, **settings) as f:
        require(f.central is not None, "Missing host")
        require(
            all(f.central.status(r.ticket) == r for r in missed + tuple(results)),
            "Receipt state changed",
        )
        require(not asyncio.run(f.central.sweep()), "Retry after restart")
    require(
        not f.central.channel.frames and not f.central.faults,
        "Unexpected restart delivery",
    )
    return dict(result, restart_frames=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--manifest", type=Path, required=True)
    options = parser.parse_args()
    settings = dict(plugins=options.bundle, plugin_manifest=options.manifest)
    with TemporaryDirectory() as base:
        path = Path(base)
        print(
            encode(
                dict(
                    synthetic=True,
                    transport="memory",
                    production=False,
                    resident_frames=resident(path / "short", settings),
                    **exercise(path / "persistent", settings),
                )
            )
        )


if __name__ == "__main__":
    main()
