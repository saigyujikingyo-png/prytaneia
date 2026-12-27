"""Check an explicit Qwen -> Glimmer handover and an off/on restart.

Real local Office APIs and pinned Codex processes, simulated model streams.
There is no way to supply an existing workspace or a non-loopback service.
"""

import argparse
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from central import encode
from office_authority import Office, Offline
from office_models import GLIMMER, QWEN38
from qa_backend import require, server
from qa_codex import fixture
from qa_coordination import Client
from qa_shared_work import STAFF


def exercise(binary):
    with TemporaryDirectory() as tmp:
        return _exercise(Path(tmp).resolve() / "synthetic", binary)


def _exercise(store, binary):
    setup = Office(store, Offline(), workers=0)
    try:
        client = Client(setup.seed(STAFF, {"orders": STAFF}, []))
    finally:
        setup.stop()
    call = client.call
    current, hold, unknown, stable = "sales-a", "sales-b", "buyer", "maker"
    exits = []
    states = []
    docs = {}
    tasks = {}

    @contextmanager
    def profile(model, expected):
        def decide(view):
            if view.get("available"):
                require(view["evidence"] == [], "unselected source was exposed")
                return {"read": [1]}
            (row,) = view["evidence"]
            return {"answer": model.key + " " + row["text"]}

        with fixture(model, decide) as (port, calls):
            with server(
                store, exits, fixture_port=port, profile=model.key, codex_bin=binary
            ) as client.port:
                yield
        require(len(calls) == expected, "unexpected automatic generation")
        states.append(dict(profile=model.key, decisions=len(calls)))

    def wait(who, state):
        task = tasks[who]
        stop = monotonic() + 18
        while monotonic() < stop:
            row = call(who, "task", task=task)
            if row["state"] == state:
                return row
            sleep(0.05)
        raise RuntimeError(f"expected {state} for {who}")

    def check(who, model, v, text):
        info = wait(who, "answered")
        require(
            info["adapter"] == model.codex_adapter, "answer lost its original profile"
        )
        (reply,) = call(who, "inbox", task=tasks[who])
        require(
            reply["evidence"] == [v] and reply["text"] == model.key + " " + text,
            "wrong answer or revision",
        )
        return info

    def confirm(who, target):
        (p,) = call(who, "watch.switches")
        require(
            p["task"] == tasks[who] and p["to_adapter"] == target.codex_adapter,
            "wrong handover",
        )
        args = dict(task=tasks[who], pin=p["pin"], nonce="transfer-" + str(tasks[who]))
        call("lead", "watch.switch", 404, **args)
        receipt = call(who, "watch.switch", **args)
        require(receipt == call(who, "watch.switch", **args), "duplicate successor")
        require(receipt["previous"] == tasks[who], "lost predecessor")
        wait(who, "closed")
        tasks[who] = receipt["task"]
        new = call(who, "task", task=tasks[who])
        require(
            new["deadline"] == p["deadline"] and new["budget"] == p["remaining"],
            "budget was extended",
        )
        return args, receipt

    def pending():
        wait(unknown, "review")
        require(
            not call(unknown, "watch.switches")
            and not call(unknown, "inbox", task=tasks[unknown]),
            "unknown was replayed",
        )

    with profile(QWEN38, 6):
        versions = {}
        for who in (current, hold, unknown, stable):
            doc = docs[who] = call(who, "create", project="orders", title="Synthetic")[
                "doc"
            ]
            versions[who] = client.issue(who, doc, who)
            args = dict(
                doc=doc,
                question="truncated" if who == unknown else "verify",
                topics=["eta"] if who == hold else [],
                selector="latest",
                pinned=None,
                ttl=600,
                budget=2,
                nonce="create-watch",
            )
            task = tasks[who] = call(who, "watch", **args)["task"]
            require(
                call(who, "watch", **args)["task"] == task,
                "duplicated initial submission",
            )
        for who in (current, stable):
            check(who, QWEN38, versions[who], who)
        pending()
        wait(hold, "waiting")
    with profile(GLIMMER, 2):
        pending()
        check(current, QWEN38, versions[current], current)
        require(not call(current, "watch.switches"), "approved answer was rerouted")
        new = client.issue(
            current, docs[current], "revision-two", parent=versions[current]
        )
        wait(current, "blocked")
        args, receipt = confirm(current, GLIMMER)
        require(
            check(current, GLIMMER, new, "revision-two")["budget"] == 1,
            "retried old work",
        )
        confirm(hold, GLIMMER)
        wait(hold, "waiting")
        check(stable, QWEN38, versions[stable], stable)
    with server(store, exits) as client.port:
        require(call("lead", "health")["backend"] == "off", "inference still enabled")
        pending()
        require(not call(hold, "watch.switches"), "offered a disabled engine")
        check(current, GLIMMER, new, "revision-two")
        check(stable, QWEN38, versions[stable], stable)
        wait(hold, "waiting")
        states.append(dict(profile="off", decisions=0))
    with profile(GLIMMER, 0):
        pending()
        require(
            call(current, "watch.switch", **args) == receipt, "lost receipt on restart"
        )
        check(current, GLIMMER, new, "revision-two")
        check(stable, QWEN38, versions[stable], stable)
        wait(hold, "waiting")
        require(not call(hold, "watch.switches"), "duplicated waiting handover")
    return dict(
        synthetic=True,
        inference="fixture",
        api_exits=exits,
        phases=states,
        switches=2,
        unauthorized_denied=2,
        off_and_restart_preserved=True,
        unresolved_replays=0,
        unchanged_preserved=True,
        published_answer_preserved=True,
        budget_and_deadline_preserved=True,
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(allow_abbrev=False, description=__doc__)
    cli.add_argument("--codex-bin", type=Path, required=True)
    print(encode(exercise(cli.parse_args().codex_bin)))
