"""One-pass trusted host and a transport-free transcript verifier, synthetic lab only."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import host
from semantic_contract import COUNT, decode, digest, encode, exact, payload, preflight, require, strict


def measure(raw, seed, trusted_digest, exchange, replies, trace):
    """Exchange receives one constrained payload and must return one raw JSON body.

    Both sinks are new, empty text streams opened exclusively by the caller.
    A failure terminates the round. The caller retains incomplete files outside
    the scored set, along with the failure reason and the independent observer log.
    """
    plan = preflight(raw, seed, trusted_digest)
    require(replies.tell() == trace.tell() == 0, "non-empty sink")
    pos = 0

    def infer(*parts):
        nonlocal pos
        ticket, request_sha, wire_sha = plan[pos]
        wire = payload(list(parts))
        require(digest(encode(parts)) == request_sha and digest(wire) == wire_sha, "changed request")
        raw_body = exchange(wire)
        decision, prompt, completion = decode(raw_body)
        record = dict(position=pos, ticket=ticket, input_sha=request_sha, wire_sha=wire_sha,
                      body_sha=digest(raw_body), prompt=prompt, completion=completion,
                      decision=decision, finish="stop")
        trace.write(encode(record).decode() + "\n")
        trace.flush()
        pos += 1
        return {"decision": decision}

    host.run(raw.split(b"\n")[:-1], infer, replies)
    require(pos == COUNT, "round incomplete")


def _rows(data):
    require(type(data) is bytes and len(data) <= 2**20 and data.endswith(b"\n"), "file size")
    lines = data[:-1].split(b"\n")
    require(len(lines) == COUNT, "row count")
    return [strict(x) for x in lines]


def check(raw, seed, trusted_digest, replies, trace):
    """Check order, ticket, limits and successful decoding across all receipts.

    The raw body digest is a comparison handle for a private receipt. This check
    alone cannot attest that a particular engine ran or that a sandbox was active.
    """
    plan = preflight(raw, seed, trusted_digest)
    outcomes = _rows(replies)
    events = _rows(trace)
    for pos, (event, answer) in enumerate(zip(events, outcomes, strict=True)):
        exact(event, "position", "ticket", "input_sha", "wire_sha", "body_sha",
              "prompt", "completion", "decision", "finish")
        exact(answer, "ticket", "decision", "ms")
        require(type(event["position"]) is int and event["position"] == pos, "order")
        require(event["finish"] == "stop", "termination")
        require((event["ticket"], event["input_sha"], event["wire_sha"]) == plan[pos], "input")
        require(event["ticket"] == answer["ticket"], "response ticket")
        fingerprint = event["body_sha"]
        require(type(fingerprint) is str and len(fingerprint) == 64 and
                set(fingerprint) <= set("abcdef0123456789"), "body digest")
        require(all(type(event[k]) is int for k in ("completion", "prompt", "decision")), "type")
        require(0 < event["completion"] <= 24 and event["prompt"] > 0 and
                event["prompt"] + event["completion"] <= 8192, "budget")
        require(type(answer["decision"]) is int and answer["decision"] == event["decision"]
                and event["decision"] in range(4), "different decision")
        require(type(answer["ms"]) is int and answer["ms"] >= 0, "elapsed time")
    return outcomes
