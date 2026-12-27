"""Pair three synthetic variants without introducing a new assistant endpoint.

The optional run requires an existing synthetic-only local model and the pinned
sandboxed executable. No free text or network target can be passed to the CLI.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import sys
from threading import Barrier
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from central import encode, Obsolete
from office_codex import CodexChat, Evidence, Turn, drive
from office_codex_runtime import Runtime
from office_fixed_codex import FixedGlimmer, recommend
from office_fixed_review import preview
from office_models import GLIMMER, ProfileChat
from office_tone import Presentation
from qa_hestia_transfer import FROZEN
from qa_model_candidates import require
from qa_tone_candidate import choose, fingerprint, policy_id
from qa_tone_cases import CASUAL, EXACT, EXPECTED, FIXED, MIX, scenario

TRIAL = "942576589b0183b188ef1a9fee4e98c29cbac8a83066602924c15feec95c7ba4"


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def packet(request, view, context):
    require(fingerprint() == FROZEN and policy_id() == TRIAL, "freeze new policy first")
    prompt, version, key = choose(context, view)
    # Same checked v3 payload. Only the private, no-tool QA path may differ.
    base = ProfileChat("http://127.0.0.1:8080/v1", GLIMMER.key)
    body = CodexChat._request_body(base, dict(system=request, view=view), False)
    body["messages"][0]["content"] = prompt
    return dict(version=version, partition=key, body=body)


def fixed_packet(card):
    from office_fixed import VERSION

    base = FixedGlimmer("http://127.0.0.1:8080/v1")
    return dict(
        version=VERSION,
        partition=card.revision,
        body=base._request_body({"card": card}, False),
    )


def sealed():
    """Precompile the finite inputs. No key, target or scoring rule in model data."""
    result = {}

    def add(p):
        result[digest(p)] = p

    for card in FIXED.values():
        add(fixed_packet(card))
    for key in [*EXACT, *CASUAL]:
        for enabled in [False, True] if key in CASUAL else [False]:
            run, context = scenario(key, enabled)
            if run is None:
                continue
            evidence = Evidence(run)

            def save():
                add(packet(*evidence.prompt(), context))

            save()
            if evidence.remaining:
                evidence.perform(evidence.propose(encode({"read": [1]})))
                save()
                if (
                    len(evidence.numbers) == 2
                    and len({i["unit"] for i in evidence.numbers.values()}) == 1
                ):
                    for refs in ([1, 2], [2, 1]):
                        evidence.calculation = None
                        evidence.perform(evidence.propose(encode(dict(sum=refs))))
                        save()
    return result


def execute(runtime, provide, key, variant, barrier=None):
    """One original turn. B renders its A receipt without a new model request."""
    require(variant in ("A", "C"), "Reuse the original receipt for B")
    if barrier is not None:
        barrier.wait(10)
    start = time.monotonic()

    def elapsed():
        return round((time.monotonic() - start) * 1000, 3)

    def current():
        if elapsed() >= 90000:
            raise Obsolete("Turn timed out")

    calls = []
    out = dict(key=key, variant=variant, calls=calls, steps=[])

    def submit(p):
        current()
        rec = dict(
            start_ms=elapsed(),
            version=p["version"],
            partition=p["partition"],
            pin=digest(p),
        )
        calls.append(rec)

        def first():
            rec.setdefault("first_ms", elapsed())

        answer, metrics = provide(p, first)
        rec.update(end_ms=elapsed(), **metrics)
        current()
        return answer

    try:
        if key in FIXED:
            card = FIXED[key]
            rec = recommend(
                lambda: card, runtime, lambda item, _: submit(fixed_packet(item))
            )
            out["decision"] = asdict(rec)
            out["steps"] = [
                "hestia_read"
            ]  # recommend verifies this exact sequence before returning.
            a = preview(lambda: card, rec)
            b = preview(
                lambda: card,
                rec,
                presentation=Presentation(
                    "friendly", enabled=True, complete=True, exact=key == "T06"
                ),
            )
            require(a == replace(b, title=a.title), "Non-title change")
            out.update(screen=asdict(a), paired=asdict(b))
            out["exact"] = (
                rec.next == "choose_stock"
                if key == "T12"
                else a == b
                and all(getattr(rec, k) == v for k, v in card.deterministic().items())
            )
        else:
            run, ctx = scenario(key, variant == "C")
            if run is None:
                out["blocked"] = "review_source"
            else:
                turn = Turn(run)
                out["steps"] = turn.steps

                def infer(system, view):
                    return submit(packet(system, view, ctx))

                with runtime.session() as (proc, channel):
                    answer = drive(turn, proc, channel, infer, current)
                current()
                out["answer"] = answer
                if key in EXACT:
                    out["exact"] = answer == EXPECTED[key]
                    if key in ("T05", "N13"):
                        out["exact"] &= turn.steps == ["hestia_read", "hestia_sum"]
                else:
                    require(
                        not turn.steps and len(calls) == 1, "Unexpected tool or request"
                    )
        out.update(ok=True)
    except (
        ValueError,
        RuntimeError,
        OSError,
        TimeoutError,
        Obsolete,
        AssertionError,
    ) as e:
        out.update(ok=False, error=type(e).__name__)
    out["elapsed_ms"] = elapsed()
    return out


def schedule(runtime, provide, record, *, repeats=3):
    """Balanced, independent executions. B is paired with each A. No retries."""
    for n, key in enumerate([*EXACT, *FIXED, *CASUAL]):
        lanes = ["A", "C"] if key in CASUAL else ["A"]
        for variant in reversed(lanes) if n % 2 else lanes:
            record(dict(batch=0, **execute(runtime, provide, key, variant)))
    with ThreadPoolExecutor(10) as ex:
        for i in range(1, repeats + 1):
            for v in ("A", "C") if i % 2 else ("C", "A"):
                bar = Barrier(10)
                pending = [
                    ex.submit(execute, runtime, provide, key, v, bar) for key in MIX
                ]
                for f in pending:
                    record(dict(batch=i, **f.result()))


class _Replay(ProfileChat):
    def _request_body(self, run, measure):
        return dict(
            run["body"], stream_options={"include_usage": True}, return_token_ids=True
        )


def local(port, runtime):
    from qa_model_loopback import TokenStats

    frozen = sealed()

    def generate(p, first):
        require(frozen.get(digest(p)) == p, "Use sealed requests only")
        profile = _Replay(f"http://127.0.0.1:{port}/v1", GLIMMER.key)
        stats = TokenStats(GLIMMER.served)
        profile.on_first_text = lambda *_: first()
        answer = profile.generate(p, lambda: True, observe_tokens=stats.observe)
        return answer, stats.receipt()

    schedule(runtime, generate, lambda r: print(encode(r), flush=True))


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    cli.add_argument("--port", type=int)
    cli.add_argument("--binary", type=Path)
    args = cli.parse_args()
    if not args.port and args.binary is None:
        print(
            json.dumps(
                {"manifest": digest(sealed()), "count": len(sealed()), "online": False}
            )
        )
    elif args.port and 1024 <= args.port <= 65535 and args.binary:
        local(args.port, Runtime(args.binary))
    else:
        cli.error("Use both local options or neither")
