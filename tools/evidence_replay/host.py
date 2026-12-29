"""Single-stream lab bridge for an approved, stateless, local inference callable.

The grading host supplies a frozen request file. No runtime imports, endpoints,
answer keys or production dispatch. Keep this loop outside the model process.
"""

import json
import time


def run(envelopes, local_infer, output):
    for line in envelopes:
        task = json.loads(line)
        phase, system, data, schema, limit, effort = task["request"]
        if (phase != "semantic" or limit != 24 or effort != "low"
                or schema != {"decision": {"type": "integer", "enum": [0, 1, 2, 3]}}):
            raise ValueError("unexpected lab task")
        start = time.monotonic_ns()
        reply = local_infer(phase, system, data, schema, limit, effort)
        ms = (time.monotonic_ns() - start) // 1_000_000
        if (type(reply) is not dict or set(reply) != {"decision"}
                or type(reply["decision"]) is not int or reply["decision"] not in range(4)):
            raise ValueError("invalid model result")
        print(json.dumps(dict(ticket=task["ticket"], decision=reply["decision"], ms=ms)),
              file=output, flush=True)
