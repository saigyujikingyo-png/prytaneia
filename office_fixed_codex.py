"""Local, synthetic-only fixed tasks. No alternative providers or output repair.

The compiler pre-plans one approved read. Codex performs the correlated tool
turn. Glimmer proposes one constrained object, never an API name or arguments.
The exact evidence is resolved again before exposing even a private suggestion.
"""

from dataclasses import dataclass
import time

from central import Obsolete, encode
from inference import data_json
from office_codex import Turn, drive
from office_fixed import Card, VERSION, _guard
from office_models import GLIMMER, ProfileChat


class FixedGlimmer(ProfileChat):
    def __init__(self, base):
        super().__init__(base, GLIMMER.key)
        self.endpoint = self.host, self.port

    def configured(self):
        return (
            self.profile is GLIMMER
            and self.endpoint == (self.host, self.port)
            and super().configured()
        )

    def _adapter(self):
        # Never resume general chat, old pending jobs or another policy here.
        return VERSION + ":" + self.profile.codex_adapter

    def _request_body(self, run, measure):
        card = run["card"]
        _guard(type(card) is Card and self.configured() and not measure)
        return self._template(
            dict(
                model=self.model,
                messages=[
                    dict(role="system", content=card.instruction),
                    dict(role="user", content=data_json(card.view())),
                ],
                response_format=card.response_format(),
                stream=True,
                temperature=0,
                max_tokens=192,
            )
        )

    def complete(self, card, current, *, revoked=None):
        """Private one-attempt inference. An interrupted stream has no result."""
        _guard(type(card) is Card and self.configured())
        if not current():
            raise Obsolete("Source changed before inference")
        raw = self.generate({"card": card, "_revoked": revoked}, current)
        card.accept(raw)
        if not current():
            raise Obsolete("Source changed after inference")
        return raw


@dataclass(frozen=True)
class Recommendation:
    revision: str
    task: str
    result: str
    evidence: int
    next: str
    review_only: bool = True


def recommend(resolve, runtime, complete):
    """resolve is trusted host code. No retries, sends, sessions or writes here.

    The service supplies a session-bound resolver. The hardware lab uses
    a private case-ID channel limited to predefined synthetic inputs.
    """
    card = resolve()
    _guard(type(card) is Card)
    deadline = time.monotonic() + 90

    def current():
        return time.monotonic() < deadline and resolve() == card

    def check():
        if not current():
            raise Obsolete("Review expired")

    facts = [dict(topic="review", text=encode(item)) for item in card.view()["rows"]]
    turn = Turn(
        dict(question="Review current evidence", topics=["review"], facts=facts)
    )
    refs = list(range(1, len(facts) + 1))
    attempted = False

    def infer(_, view):
        nonlocal attempted
        check()
        if "available" in view:
            _guard(not turn.steps and [i["ref"] for i in view["available"]] == refs)
            return encode(dict(read=refs))
        _guard(
            not attempted
            and turn.steps == ["hestia_read"]
            and view["evidence"] == [dict(ref=i, **f) for i, f in enumerate(facts, 1)]
        )
        attempted = True
        raw = complete(card, current)
        check()
        # The generic Codex controller only sees an opaque completion receipt.
        return encode(dict(answer=encode(card.accept(raw))))

    check()
    with runtime.session() as (proc, channel):
        raw = drive(turn, proc, channel, infer, check)
    check()
    _guard(attempted and turn.steps == ["hestia_read"])
    answer = card.accept(raw)
    card.recheck(resolve)
    return Recommendation(revision=card.revision, **answer)
