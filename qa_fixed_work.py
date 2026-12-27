"""Inspect or exercise one of the sealed, synthetic Hestia job examples.

No arbitrary text, staff controls, database, relay, endpoint URLs or auto-start.
Running without both local model options is a strictly offline demonstration.
"""

import argparse
from dataclasses import asdict
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode
from office_codex_runtime import Runtime
from office_fixed import TEXT_TASKS, VERSION
from office_fixed_codex import FixedGlimmer, recommend
from office_fixed_review import from_rules, prepare_review, preview
from qa_fixed_followup import suite


def inspect(case, *, port=None, binary=None):
    available = {key: card for key, card, _ in suite()}
    if type(case) is not str or case not in available:
        raise ValueError("Expected a sealed synthetic case")
    if (port is None) != (binary is None):
        raise ValueError("Use both hardware options or neither")
    card = available[case]

    def resolve():
        return card

    result = dict(
        synthetic=True,
        case=case,
        version=VERSION,
        task=card.task,
        input=card.view(),
        instruction=card.instruction,
        response_format=card.response_format(),
        review_only=True,
        model_called=False,
    )
    if port is None:
        if card.task in TEXT_TASKS:
            result.update(
                source="needs_review",
                suggestion=None,
                preview=asdict(prepare_review(resolve)),
            )
            return result
        suggestion = from_rules(resolve)
        result["source"] = "rules"
    else:
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError("Expected unprivileged local port")
        runtime = Runtime(binary)
        chat = FixedGlimmer(f"http://127.0.0.1:{port}/v1")
        suggestion = recommend(resolve, runtime, chat.complete)
        result.update(model_called=True, source="codex_glimmer")
    result.update(
        suggestion={
            k: v
            for k, v in asdict(suggestion).items()
            if k not in ("revision", "review_only")
        },
        preview=asdict(preview(resolve, suggestion)),
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("case", help="Example: stock-4, long-4, intake-1, watch-01")
    parser.add_argument("--port", type=int)
    parser.add_argument("--codex", type=Path)
    args = parser.parse_args()
    print(encode(inspect(args.case, port=args.port, binary=args.codex)))


if __name__ == "__main__":
    main()
