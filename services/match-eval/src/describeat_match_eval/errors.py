"""Exception hierarchy for the DescribeAT match evaluation harness.

Every error raised on purpose by this package derives from
:class:`MatchEvalError`, so the command line can report it plainly and a
caller embedding the library can catch one type.
"""

from __future__ import annotations


class MatchEvalError(Exception):
    """Base class for all errors raised by this package."""


class ToolNotFoundError(MatchEvalError):
    """ffmpeg or ffprobe is not installed, or not on PATH."""


class MediaError(MatchEvalError):
    """ffmpeg or ffprobe could not read or produce some audio."""


class ManifestError(MatchEvalError):
    """A clip manifest is missing, malformed, or inconsistent."""


class MatcherError(MatchEvalError):
    """A matcher could not be loaded, or returned something unusable.

    During a run, this is recorded against the clip rather than stopping
    the run, so one bad response does not cost the rest of the evaluation.
    """


class ResultsError(MatchEvalError):
    """A results file or score report is missing or malformed."""


class LabelError(MatchEvalError):
    """A recording could not be aligned with its reference audio."""
