"""Persistent, loopback-only Office Git rehearsal. All ten identities are synthetic.

Each opening rotates the employee credentials. Reopening never imports new
samples, sends messages or calls a business endpoint. Only the local operator
can provide the optional read-only connector package directory.
"""

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import signal
import sys
import tempfile
import threading

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import Rejected
from office_authority import Office, Offline
from office_desk_lab import LabServer, LAB, _seal, _write
from office_files import sha
from office_identity import Session, Workspaces
from office_library import _receipt
from office_storage import private_dir, regular
from office_team import Team
from qa_team_lab import TEAM, provision
from qa_workweek import OP, apply

VAULT = "team.synthetic.1"


class Issuer:
    issuer = "https://local.invalid/synthetic-staff"
    revocation_stream = None

    def __init__(self, a):
        self.a, self.tickets = a, {}

    def grant(self, person):
        issued = int(self.a.now())
        token = secrets.token_urlsafe(32)
        state = self.a.staff.state(person)
        if not state or not state["active"] or person not in TEAM:
            raise ValueError("Inactive synthetic identity")
        self.tickets[sha(token.encode())] = (
            Session(
                secrets.token_hex(16),
                person,
                state["revision"],
                issued + 3600,
                "enterprise:" + secrets.token_hex(32),
            ),
            issued,
        )
        return token

    def inspect(self, bearer):
        return self.tickets.get(sha(bearer.encode()))


def _new(a, seal):
    a.seed(TEAM, {})
    provision(a)
    changes = []
    for person in TEAM:
        row = a.staff.current(OP, person)
        del row["revision"]
        changes.append(row)
    apply(a, changes, "initialize-synthetic-vault")
    with a.tx():
        a.remember(OP, VAULT, "identity", [seal], lambda: seal)


@dataclass
class Vault:
    a: Office
    root: Path
    lab: LabServer
    profiles: Path
    central: object = None


def _verify(path, resume):
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError("Expected private absolute rehearsal path")
    if not resume:
        path.mkdir(mode=0o700)
    elif not path.is_dir():
        raise ValueError("No synthetic vault")
    root = private_dir(path)
    tag = root / "vault.json"
    if not resume:
        _seal(root, days=30)
    with regular(root / "cert.pem") as f:
        cert = f.read(8192)
    seal = dict(kind=VAULT, tls=sha(cert))
    if resume:
        with regular(tag) as f:
            if json.loads(f.read(2048)) != seal:
                raise ValueError("Wrong synthetic identity")
        ledger = root / "office" / "ledger.sqlite"
        if ledger.is_symlink() or not ledger.is_file() or ledger.resolve() != ledger:
            raise ValueError("Missing synthetic ledger")
    return root, tag, cert, seal


@contextmanager
def vault(
    path,
    *,
    resume=False,
    plugins=None,
    plugin_manifest=None,
    public_web=False,
    tone_preview=False,
    central_inbox=False,
    exercise_port=None,
    disabled=(),
    samples=False,
    port=0,
    export=None,
    backup_to=None,
):
    if resume and samples:
        raise ValueError("No seeding on resume")
    root, marker, cert, seal = _verify(Path(path), resume)
    with regular(root / "key.pem") as private:
        if os.fstat(private.fileno()).st_mode & 0o077:
            raise ValueError("Private TLS material required")
    a = Office(root / "office", Offline(), workers=0)
    try:
        if not resume:
            _new(a, seal)
        elif _receipt(a, OP, VAULT, "identity") != seal:
            raise ValueError("Wrong rehearsal store")
        issuer = Issuer(a)
        from office_plugin_bundle import unavailable

        disabled = unavailable(plugins, plugin_manifest, disabled)
        owner = None
        if plugins and "connections" not in disabled:
            from qa_team_plugins import Directory

            owner = Directory(a, plugins, use_sorter="sorter" not in disabled)
        if not resume:
            if samples:
                from qa_wecom_inbox import synthetic_sources

                synthetic_sources(a, owner)
            _write(marker, seal)
        bridge = Team(Workspaces(a, issuer), owner=owner, participants=TEAM)
        from office_form_desk import Forms
        from qa_form_provider import SyntheticProvider

        from office_plugins import install

        bridge.forms = install(
            Forms(bridge, SyntheticProvider(a)),
            plugins,
            public=public_web,
            disabled=disabled,
            exercise_port=exercise_port,
        )
        if tone_preview is True:
            from office_tone_desk import PersonalCards

            bridge.personal_cards = PersonalCards(bridge)
        with (
            LabServer(port, a, root, team=bridge) as server,
            tempfile.TemporaryDirectory(dir=root, prefix="profiles-") as temporary,
        ):
            profiles = private_dir(temporary)
            for employee in TEAM:
                # The shift reader may already be rebuilding from the same
                # SQLite handle. Keep activation + grant under the host lock.
                with a.cv:
                    state = a.staff.state(employee)
                    if not state or not state["active"]:
                        continue
                    session = bridge.pair(employee, issuer.grant(employee))
                _write(
                    profiles / (employee + ".hestia"),
                    dict(
                        format=LAB,
                        employee=employee,
                        session=session,
                        port=server.server_port,
                        cert=cert.decode("ascii"),
                    ),
                )
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                from qa_central_wecom import simulated

                with simulated(a, owner, central_inbox) as central:
                    yield Vault(a, root, server, profiles, central)
            finally:
                server.shutdown()
                thread.join(5)
                for attached in list(bridge.spaces._live.values()):
                    try:
                        bridge.spaces.close(attached)
                    except Rejected:
                        pass
                bridge.spaces.fence()
        if backup_to is not None:
            from office_storage import backup

            if not Path(backup_to).is_absolute() or Path(backup_to).is_relative_to(
                root
            ):
                raise ValueError("Choose a separate backup directory")
            print("Backup SHA256", backup(a, backup_to), flush=True)
        if export is not None:
            from office_public import snapshot

            dest = Path(export)
            if not dest.is_absolute() or dest.is_relative_to(root) or dest.exists():
                raise ValueError("Choose a new, separate directory")
            folder = private_dir(dest)
            data = snapshot(a)
            _write(folder / "catalogue.json", data)
            from office_storage import filehash

            pin = filehash(folder / "catalogue.json")
            print("Synthetic catalogue SHA256", pin, flush=True)
    finally:
        a.stop()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    paths = parser.add_mutually_exclusive_group(required=True)
    paths.add_argument("--new", type=Path)
    paths.add_argument("--resume", type=Path)
    parser.add_argument("--plugins", type=Path)
    from office_plugins import arguments

    arguments(parser)
    parser.add_argument("--tone-preview", action="store_true")
    parser.add_argument(
        "--central-inbox",
        action="store_true",
        help="Only simulate central reminders in memory with the installed connectors",
    )
    parser.add_argument("--samples", action="store_true")
    parser.add_argument("--export", type=Path)
    parser.add_argument("--backup-to", type=Path)
    parser.add_argument("--port", type=int, default=0)
    options = parser.parse_args()
    if options.port and not 1024 <= options.port <= 65535:
        parser.error("Unprivileged port expected")
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with vault(
        options.new or options.resume,
        resume=bool(options.resume),
        samples=options.samples,
        plugins=options.plugins,
        plugin_manifest=options.plugin_manifest,
        public_web=options.public_web,
        tone_preview=options.tone_preview,
        central_inbox=options.central_inbox,
        exercise_port=options.exercise_glimmer_port,
        disabled=options.disable_plugin,
        port=options.port,
        export=options.export,
        backup_to=options.backup_to,
    ) as lab:
        print("Synthetic one-hour profiles", str(lab.profiles), flush=True)
        stop.wait()


if __name__ == "__main__":
    main()
