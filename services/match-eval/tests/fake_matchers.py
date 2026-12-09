"""Python matchers used by the tests, loaded with python:tests.fake_matchers:<factory>.

They also show the shape a real in-process model needs: an object with a
``name`` and a ``match(path)`` method returning a ``MatchResponse``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from describeat_match_eval.matchers import Candidate, MatchResponse

ANSWERS_ENV = "FAKE_MATCHER_ANSWERS"


class TableMatcher:
    """Answers from a JSON file mapping a clip's file name to an answer.

    Each answer is ``{"title": ..., "offset": ..., "confidence": ...}`` for
    an automatic match, ``{"suggest": [[title, offset, confidence], ...]}``
    for suggestions, ``{"raise": "message"}`` to crash, or ``{}`` for no
    match.
    """

    def __init__(self, answers: dict, name: str = "table") -> None:
        self.answers = answers
        self.name = name

    def match(self, audio_path: Path) -> MatchResponse:
        answer = self.answers.get(Path(audio_path).name, {})
        if "raise" in answer:
            raise RuntimeError(answer["raise"])
        if "title" in answer:
            return MatchResponse(
                accepted=Candidate(answer["title"], float(answer["offset"]), answer.get("confidence"))
            )
        if "suggest" in answer:
            return MatchResponse(suggestions=tuple(Candidate(t, float(o), c) for t, o, c in answer["suggest"]))
        return MatchResponse()


def table():
    """Factory: reads the answer table from the file named in FAKE_MATCHER_ANSWERS."""
    path = os.environ[ANSWERS_ENV]
    with open(path, encoding="utf-8") as handle:
        return TableMatcher(json.load(handle), name=f"table:{Path(path).stem}")


def not_a_matcher():
    return object()
