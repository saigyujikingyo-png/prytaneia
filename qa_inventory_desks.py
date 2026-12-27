"""Run the employee side with no ERP code or DB configuration in its process.

An inherited anonymous socket carries the ephemeral Office fixture and fixed
step boundaries. Only authenticated loopback HTTPS carries stock and proof.
No caller-defined commands, endpoints or scripting are accepted over HTTP.
"""

from contextlib import contextmanager
from dataclasses import asdict
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_availability import Item
from qa_backend import require
from qa_coordination import Client
from qa_inventory_delivery import DATES, SIGNERS, Workshop
from qa_office_pipelines import TEAM
from qa_service_recovery import count


def _send(channel, data):
    payload = encode(data).encode()
    require(
        len(payload) < 32768 and channel.send(payload) == len(payload), "fixture step"
    )


def _get(channel):
    payload = channel.recv(32768)
    require(0 < len(payload) < 32768, "missing isolated test step")
    return json.loads(payload)


def _only_loopback(event, args):
    if event == "socket.connect":
        address = args[1]
        require(
            isinstance(address, tuple) and address[0] == "127.0.0.1",
            "non-loopback dial",
        )
    if event == "socket.getaddrinfo":
        require(args[0] in ("127.0.0.1", None), "non-loopback lookup")


def _run(channel):
    require(
        channel.family == socket.AF_UNIX and channel.type == socket.SOCK_SEQPACKET,
        "private QA channel",
    )
    require(
        not any(k.startswith("PG") or "DATABASE" in k for k in os.environ),
        "ERP environment",
    )
    sys.addaudithook(_only_loopback)
    args = _get(channel)
    f = Workshop()
    f.root = Path.cwd()
    f.owner = SimpleNamespace()
    f.clock = {}
    f.item = Item(**args["item"])
    f.c = Client(args["accounts"])
    f.doc, f.version = args["doc"], args["version"]
    f.link, f.dates, f.routes = args["link"], args["dates"], args["routes"]
    with f.session():
        for i in range(3):
            if i:
                require(_get(channel) == {"continue": i}, "wrong test phase")
                f.c.call("qa", "erp.check", 404, scope=f.scope)
                f.alerts(False)
            f.assign()
            for actor in SIGNERS:
                f.consent(actor)
            view = f.read()
            require(
                view["anchor"] is None and view["preview_only"], "unexpected release"
            )
            extras = {}
            if args["joint"]:
                summary = f.a.erp._grants[f.scope].estimate
                require(
                    summary.desk() == view["supply_review"], "missing private review"
                )
                decision = summary.compare(DATES[1][-1], DATES[0][-1])
                sales = f.alerts(decision.review)
                extras.update(state=decision.state, planned_on=decision.planned_on)
            else:
                require("supply_review" not in view, "unexpected purpose")
                sales = f.alerts(view["comparison"] == "conflict")
            actions = [x["action"] for x in sales["briefing"]["items"]]
            affected = []
            for who in TEAM:
                day = f.c.call(who, "workday.get")
                if any(x["action"] == "coordinate" for x in day["briefing"]["items"]):
                    affected.append(who)
            require(
                not {"app", "sqlalchemy", "psycopg"}.intersection(sys.modules),
                "ERP dependency",
            )
            _send(
                channel,
                dict(
                    revision=view["revision"],
                    available=view["data"]["quantity"],
                    shortfall=view.get("shortfall"),
                    coordinator_count=len(affected),
                    sales_alerts=actions.count("review_delivery"),
                    preview_count=count(f.a),
                    **extras,
                ),
            )


@contextmanager
def isolated(f, *, joint=False):
    """The child cannot inherit a database socket, DSN, or ERP login."""
    control, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with control, child:
        control.settimeout(20)
        env = {
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(f.root),
            "TMPDIR": str(f.root),
        }
        with subprocess.Popen(
            [
                sys.executable,
                "-ISB",
                "-Werror",
                str(Path(__file__).resolve()),
                str(child.fileno()),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=f.root,
            env=env,
            close_fds=True,
            pass_fds=(child.fileno(),),
        ) as proc:
            child.close()
            try:
                _send(
                    control,
                    dict(
                        accounts=f.c.tokens,
                        joint=joint,
                        routes=f.routes,
                        item=asdict(f.item),
                        doc=f.doc,
                        version=f.version,
                        link=f.link,
                        dates=f.dates,
                    ),
                )

                def step(number):
                    if number:
                        _send(control, {"continue": number})
                    return _get(control)

                yield step
                out, err = proc.communicate(timeout=10)
                require(
                    proc.returncode == 0 and not out and not err,
                    "isolated employee process",
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(5)


if __name__ == "__main__":
    require(len(sys.argv) == 2, "only used by the local test controller")
    with socket.socket(fileno=int(sys.argv[1])) as _control:
        _control.settimeout(20)
        _run(_control)
