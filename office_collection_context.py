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


def selected(a, actor, cut, seq, version, select, *, find="", start=0):
    def checked():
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
    # The inference projection can be smaller than the host window. Retry
    # the last fragment on the next page when it was clipped mid-passage.
    seen = len(view["untrusted"])
    if view["untrusted"][-1]["text"] != packet["untrusted"][seen - 1]["text"]:
        seen -= 1
    if not seen:
        raise ValueError("projection too short to advance")
    next_index = start + seen if seen < len(packet["untrusted"]) else packet["next"]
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
