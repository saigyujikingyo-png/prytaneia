"""Synthetic-only curator read exercise. No HTTP route or new permission.

The selector only proposes local refs, which are checked under the current
grant and exact file revision. It receives no tools or original bytes.
"""

import json
from office_context import window, model_view, resolve
from office_collection import original
from office_collection_review import _cut, _source, _last, _same, _custodian, _evidence
from office_files import fail
from office_location_selector import selector
from office_collection_evidence_groups import _iso
from office_document_planner import align, continuation, read


def _checked(a, actor, cut, seq, version):
    project = _cut(a, cut)["project"]
    audience = _custodian(a, actor, project)
    row = _source(a, cut, seq)
    _same(row["project"], project)
    step = _last(a, row)
    if not step or step["kind"] != "clean":
        fail(409, "Inspection required")
    _same((step["pin"], step["audience"], step["actor"]), (version, audience, actor))
    report = _evidence(a, step, project)
    _same((report["digest"], report["size"]), (row["blob"], row["size"]))
    _, _, obj = original(a, actor, row["batch"], row["position"])
    _same((obj.digest, obj.size), (row["blob"], row["size"]))
    return report


def selected(a, actor, cut, seq, version, select, *, find="", start=0):
    def checked():
        return _checked(a, actor, cut, seq, version)

    with a.cv:
        evidence = checked()
    packet = window(evidence, find=find, start=start)
    view = model_view(packet)
    with a.cv:
        _same(checked(), evidence)
        if not view["untrusted"]:
            return dict(
                matched=False,
                authoritative=False,
                citations=[],
                next=packet["next"],
                flags=packet["flags"],
                status=packet["status"],
                partial=view["partial"],
            )
    next_index = continuation(packet, view)
    # No caller mutation of the trusted view can reveal a withheld location.
    proposal = select(json.loads(json.dumps(view)))
    citations = resolve(packet, view, proposal)
    with a.cv:
        _same(checked(), evidence)
        return dict(
            matched=bool(citations),
            authoritative=False,
            citations=citations,
            flags=packet["flags"],
            status=packet["status"],
            next=next_index,
            partial=view["partial"],
        )


def locate(a, actor, cut, seq, version, question, local_infer, *, find="", start=0):
    return selected(
        a, actor, cut, seq, version, selector(question, local_infer), find=find, start=start
    )


def _investigate(a, actor, cut, sources, question, local_infer, max_windows, as_of):
    def checked():
        return [_checked(a, actor, cut, seq, pin) for seq, pin in sources]

    with a.cv:
        reports = checked()
    if not callable(local_infer):
        fail(503, "Local document planning unavailable")

    def guarded(*args):
        # Keep the authority lock outside inference. Both sources must still be
        # eligible before each request, on completion and at delivery.
        with a.cv:
            _same(checked(), reports)
        proposal = local_infer(*args)
        with a.cv:
            _same(checked(), reports)
        return proposal

    results = [read(r, question, guarded, max_windows) for r in reports]
    output = results[0] if len(results) == 1 else align(
        reports, results, question, guarded, as_of
    )
    with a.cv:
        _same(checked(), reports)
        return output


def investigate(a, actor, cut, seq, version, question, local_infer, *, max_windows=3):
    """Trusted host only. The model can search one checked revision, never choose a file."""
    return _investigate(
        a, actor, cut, [(seq, version)], question, local_infer, max_windows, None
    )


def investigate_pair(a, actor, cut, left, right, question, local_infer, *,
                     as_of, max_windows=3):
    """Two (sequence, pin) bindings in the same cut. No publication or approval."""
    if (
        any(type(v) is not tuple or len(v) != 2 for v in (left, right))
        or left[0] == right[0] or type(as_of) is not str or not _iso(as_of)
    ):
        fail(400, "Invalid comparison context")
    return _investigate(
        a, actor, cut, [left, right], question, local_infer, max_windows, as_of
    )
