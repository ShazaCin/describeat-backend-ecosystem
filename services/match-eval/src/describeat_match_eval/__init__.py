"""Evaluation harness for DescribeAT match and sync.

Answers one question with evidence: given a recording of someone's TV, does
this matcher find the right title at the right moment -- and how often does
it put the wrong audio in a listener's ears instead?

The pieces::

    manifest   which clips to test, and the right answer for each
    matchers   the engine under test: a /t2s/sync URL or an in-process model
    runner     puts every clip to the matcher and records the raw answers
    scoring    turns answers into outcomes and metrics
    compare    the go/no-go gate between a baseline and a candidate
    clips      synthetic clips, degraded on purpose, for quick baselines
    label      aligns real recordings with their reference to label them
"""

from __future__ import annotations

__version__ = "0.1.0"

from .errors import (  # noqa: E402
    LabelError,
    ManifestError,
    MatcherError,
    MatchEvalError,
    MediaError,
    ResultsError,
    ToolNotFoundError,
)
from .manifest import Clip, read_manifest, write_manifest  # noqa: E402
from .matchers import Candidate, HttpT2sMatcher, Matcher, MatchResponse, load_matcher  # noqa: E402

__all__ = [
    "Candidate",
    "Clip",
    "HttpT2sMatcher",
    "LabelError",
    "ManifestError",
    "MatchEvalError",
    "MatchResponse",
    "Matcher",
    "MatcherError",
    "MediaError",
    "ResultsError",
    "ToolNotFoundError",
    "__version__",
    "load_matcher",
    "read_manifest",
    "write_manifest",
]
