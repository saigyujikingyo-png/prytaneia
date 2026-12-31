"""Joint optional #50 run using the reviewed in-memory supply fixture.

Call run(complete) with a host-provided solver. Running this file directly uses
a scripted protocol peer, never a model. Output contains no inputs or replies.
"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from tools.quiet_replay import synthetic_supply
from office_library import digest
from office_observer import Observer
from office_quiet import Evidence
from office_resume import DAY
from qa_inquiry import CASES, probe
from qa_quiet import QA_PROJECT, Clock, lab


def run(complete):
    """Resolve and reopen an authorized question across a real ledger reopen."""
    clock = Clock()
    ref = digest("synthetic-material")
    provider, source = synthetic_supply.make("qa", QA_PROJECT, ref, clock, Evidence)
    aliases, trajectory = {}, []

    def publish(f, observer, event, case):
        if f.spaces._live:
            raise AssertionError("Unexpected open desk")
        if event != 1:
            source.change(case)
        before = len(source.calls)
        result = observer.published(ref, "event-" + str(event))
        record = f.app.one(
            "SELECT * FROM focus_log ORDER BY rowid DESC LIMIT 1"
        )
        if record and record["case_id"]:
            alias = aliases.setdefault(record["case_id"], len(aliases)+1)
        else:
            alias = None
        trajectory.append(dict(
            event=event, scenario=case, state=result, registered=alias,
            version=record and record["version"], reads=source.calls[before:],
            dependency=(record["revision"] or "")[:12] if record else "",
            selections=json.loads(record["steps"]) if record else [],
            frames=len(f.host.frames)
        ))

    with TemporaryDirectory() as folder:
        root = Path(folder) / "office"
        with lab(root, clock, provider) as f:
            f.host.connection("model", True)
            observer = Observer(f.host, complete)
            observer.watch("qa", ref)
            publish(f, observer, 1, "short")
            publish(f, observer, 2, "earlier")
        clock.now += DAY
        with lab(root, clock, provider, resume=True) as f:
            f.host.connection("model", True)
            observer = Observer(f.host, complete)
            publish(f, observer, 3, "late")
            publish(f, observer, 4, "revoked")
        return trajectory


if __name__ == "__main__":
    from test_office_observer import Script

    trajectory = run(Script())
    if ([row["state"] for row in trajectory] != ["open", "resolved", "reopened", "revoked"]
            or [row["version"] for row in trajectory] != [1, 2, 3, 3]
            or any(r["registered"] != 1 or r["frames"] for r in trajectory)):
        raise AssertionError("Lifecycle mismatch")
    print(json.dumps(dict(peer="scripted", trajectory=trajectory), sort_keys=True))
    for case in CASES:
        print(json.dumps(probe(Script(), case), sort_keys=True))
