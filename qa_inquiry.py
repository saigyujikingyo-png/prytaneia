"""Optional integration with a trusted synthetic source fixture for #50.

An operator injects the model in process. This file cannot start a model,
open a connection, issue business commands or send anything.
"""
import hashlib
import time

from office_inquiry import investigate

CASES = ("short", "enough", "earlier", "late", "reserved", "replacement",
         "unit", "split", "unknown", "revoked", "offline", "unseen")


def probe(complete, case, *, current=lambda: True):
    """Single synthetic scene. Export no prompts, raw answers or private IDs."""
    from tools.quiet_replay import synthetic_supply

    if case not in CASES:
        raise ValueError("Unknown synthetic case")
    actor, project = "synthetic-editor", "synthetic-project"
    ref = hashlib.sha256(b"synthetic-paper").hexdigest()
    clock = lambda: 1_900_000_000
    wall = time.monotonic()
    try:
        provider, _ = synthetic_supply.make(actor, project, ref, clock, dict, case=case)
        inquiry = provider.inquiry(actor, project, ref)
        outcome = investigate(inquiry, complete, current)
        summary = dict(case=case, state=outcome.outcome, steps=list(outcome.steps),
                       calls=outcome.calls, version=outcome.revision[:12],
                       question=bool(outcome.question), gap=outcome.gap,
                       sources={k: v[:12] for k, v in outcome.sources},
                       verified=outcome.verified[:12])
    except (PermissionError, OSError) as error:
        summary = dict(case=case, state="denied" if isinstance(error, PermissionError)
                       else "offline", steps=[], calls=0)
    summary["elapsed_ms"] = round((time.monotonic() - wall) * 1000, 1)
    return summary
