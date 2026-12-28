"""Ten synthetic employees and an isolated desktop handoff. No external URLs."""

import argparse
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import signal
import sys
import threading

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from office_desk_lab import LabServer, _seal, _write, LAB
from office_library import team
from office_team import Team
from qa_inventory_delivery import Workshop, SIGNERS, TEAM, ITEM
from office_storage import private_dir


def provision(a):
    grant = {
        "lib-jb": dict(
            editor=["qa", "clerk"], reviewer=["planner"], reader=["viewer", "engineer"]
        ),
        "lib-prk": dict(
            editor=["editor", "buyer"], reviewer=["lead"], reader=["manager"]
        ),
    }
    projects = {
        p: [person for group in grant[p].values() for person in group] for p in grant
    }
    teams = [
        (team(p, role), p, members) for p in grant for role, members in grant[p].items()
    ]
    for project, custodian in (("lib-jb", "qa"), ("lib-prk", "editor")):
        teams.append((team(project, "custodian"), project, [custodian]))
        teams.append((team(project, "intake"), project, grant[project]["reader"]))
    a.seed([], projects, teams)


def inventory(f, short=True):
    f.owner.book.change(f.owner.short if short else f.owner.full)
    f.assign()
    for who in SIGNERS:
        f.consent(who)
    f.read()
    f.alerts(short)


@contextmanager
def laboratory(
    path,
    port=0,
    *,
    sample_sources=True,
    plugins=None,
    plugin_manifest=None,
    public_web=False,
    tone_preview=False,
    central_inbox=False,
    exercise_port=None,
    disabled=(),
):
    path = Path(path)
    path.mkdir(mode=0o700)
    root = private_dir(path)
    _seal(root)
    cert = (root / "cert.pem").read_text("ascii")
    with (
        Workshop().start(replace(ITEM, company="JB"), prepare=provision) as f,
        f.session(),
    ):
        inventory(f)
        from office_plugin_bundle import unavailable

        disabled = unavailable(plugins, plugin_manifest, disabled)
        owner = None
        if plugins and "connections" not in disabled:
            from qa_team_plugins import Directory

            owner = Directory(
                f.a, plugins, lambda: f.scope, use_sorter="sorter" not in disabled
            )
        bridge = Team(f.server.workspaces, owner=owner, participants=TEAM)
        from office_form_desk import Forms
        from qa_form_provider import SyntheticProvider

        from office_plugins import install

        bridge.forms = install(
            Forms(bridge, SyntheticProvider(f.a)),
            plugins,
            public=public_web,
            disabled=disabled,
            exercise_port=exercise_port,
        )
        if tone_preview is True:
            from office_tone_desk import PersonalCards

            bridge.personal_cards = PersonalCards(bridge)
        if sample_sources:
            from qa_wecom_inbox import synthetic_sources

            synthetic_sources(f.a, owner)
        with LabServer(port, f.a, root, team=bridge) as server:
            f.lab = server
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                for person in TEAM:
                    _write(
                        root / (person + ".hestia"),
                        dict(
                            format=LAB,
                            employee=person,
                            session=bridge.pair(person, f.c.tokens[person]),
                            port=server.server_port,
                            cert=cert,
                        ),
                    )
                from qa_central_wecom import simulated

                with simulated(f.a, owner, central_inbox) as central:
                    f.central = central
                    yield f
            finally:
                server.shutdown()
                thread.join(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--new", required=True)
    parser.add_argument("--plugins", type=Path)
    from office_plugins import arguments

    arguments(parser)
    parser.add_argument("--tone-preview", action="store_true")
    parser.add_argument(
        "--central-inbox",
        action="store_true",
        help="Only simulate central reminders in memory with the installed connectors",
    )
    parser.add_argument("--port", default=0, type=int)
    options = parser.parse_args()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    with laboratory(
        options.new,
        options.port,
        plugins=options.plugins,
        plugin_manifest=options.plugin_manifest,
        public_web=options.public_web,
        tone_preview=options.tone_preview,
        central_inbox=options.central_inbox,
        exercise_port=options.exercise_glimmer_port,
        disabled=options.disable_plugin,
    ):
        print("Synthetic team ready", flush=True)
        stop.wait()


if __name__ == "__main__":
    main()
