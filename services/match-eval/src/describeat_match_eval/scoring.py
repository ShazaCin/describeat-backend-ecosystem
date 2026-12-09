"""Turning raw matcher answers into verdicts and metrics.

Every clip gets exactly one outcome, judged from the listener's point of
view -- what the app would actually do with the answer.

For a clip of a title **in the catalogue**:

``synced``
    The engine matched automatically, to the right title, within the offset
    tolerance. The listener hears the right description at the right time.
``wrong_offset``
    Matched automatically to the right title, but too far from the right
    position. The description plays out of step with the picture.
``wrong_title``
    Matched automatically to a different title. The worst outcome.
``suggested``
    No automatic match, but the right title at the right position is among
    the suggestions, so the listener can pick it.
``missed``
    No automatic match and no usable suggestion.
``error``
    The matcher failed on this clip. Counted as a failure.

For a clip of something **not in the catalogue** (a negative):

``rejected``
    No automatic match. Correct.
``false_match``
    Matched automatically to some title. Wrong.
``error``
    The matcher failed on this clip.

``wrong_offset``, ``wrong_title`` and ``false_match`` are the outcomes that
put the wrong audio in someone's ears. A matcher that syncs more often but
also does those more often is not an improvement, which is why the report
keeps them separate from plain misses.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

from .matchers import Candidate, MatchResponse
from .runner import ClipResult, RunInfo

SYNCED = "synced"
WRONG_OFFSET = "wrong_offset"
WRONG_TITLE = "wrong_title"
SUGGESTED = "suggested"
MISSED = "missed"
REJECTED = "rejected"
FALSE_MATCH = "false_match"
ERROR = "error"

POSITIVE_OUTCOMES = (SYNCED, WRONG_OFFSET, WRONG_TITLE, SUGGESTED, MISSED, ERROR)
NEGATIVE_OUTCOMES = (REJECTED, FALSE_MATCH, ERROR)

#: How far from the right position still counts as in sync. One second is
#: the point where narration starts to land on the wrong shot.
DEFAULT_TOLERANCE_SECONDS = 1.0

DEFAULT_THRESHOLDS = (0.05, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95)


@dataclass(frozen=True)
class Verdict:
    """The outcome for one clip."""

    clip_id: str
    outcome: str
    offset_error_seconds: float | None = None

    def describe(self) -> dict:
        return {
            "clip_id": self.clip_id,
            "outcome": self.outcome,
            "offset_error_seconds": (
                None if self.offset_error_seconds is None else round(self.offset_error_seconds, 4)
            ),
        }


def _decide(response: MatchResponse, threshold: float | None) -> tuple[Candidate | None, tuple[Candidate, ...]]:
    """Return (accepted, suggestions) as the engine -- or a threshold -- decides."""
    if threshold is None:
        return response.accepted, response.suggestions

    top = response.top()
    if top is not None and top.confidence is not None and top.confidence >= threshold:
        others = tuple(c for c in response.candidates if c is not top)
        return top, others
    return None, response.candidates


def classify(result: ClipResult, *, tolerance: float = DEFAULT_TOLERANCE_SECONDS, threshold: float | None = None) -> Verdict:
    """Judge one clip.

    With ``threshold`` left as ``None`` the engine's own decision stands.
    With a threshold, the most confident candidate is accepted if and only
    if its confidence reaches it -- which is how the sweep asks "what if the
    cut-off were different?".
    """
    clip = result.clip
    if result.error is not None or result.response is None:
        return Verdict(clip.clip_id, ERROR)

    accepted, suggestions = _decide(result.response, threshold)

    if clip.is_negative:
        return Verdict(clip.clip_id, FALSE_MATCH if accepted else REJECTED)

    expected_title = clip.expected_title_id
    expected_offset = clip.expected_offset_seconds or 0.0

    if accepted is not None:
        if accepted.title_id != expected_title:
            return Verdict(clip.clip_id, WRONG_TITLE)
        error = accepted.offset_seconds - expected_offset
        outcome = SYNCED if abs(error) <= tolerance else WRONG_OFFSET
        return Verdict(clip.clip_id, outcome, error)

    for candidate in suggestions:
        if candidate.title_id == expected_title and abs(candidate.offset_seconds - expected_offset) <= tolerance:
            return Verdict(clip.clip_id, SUGGESTED, candidate.offset_seconds - expected_offset)
    return Verdict(clip.clip_id, MISSED)


# ---------------------------------------------------------------------------
# Statistics helpers


def _rate(count: int, total: int) -> float | None:
    return None if total == 0 else count / total


def _percentile(values: Sequence[float], fraction: float) -> float | None:
    """Nearest-rank percentile. Good enough for reporting, and has no dependencies."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[rank - 1]


def wilson_interval(successes: int, total: int, z: float = 1.96) -> tuple[float, float] | None:
    """95 percent Wilson score interval for a proportion.

    Evaluation sets are small. With 40 clips, a 75 percent sync rate could
    plausibly be anything from about 60 to 86 percent, and the report says
    so rather than pretending to a precision it does not have.
    """
    if total == 0:
        return None
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return max(0.0, centre - margin), min(1.0, centre + margin)


def _summarise(verdicts: Iterable[Verdict], negatives_flags: Iterable[bool]) -> dict:
    counts = {name: 0 for name in (*POSITIVE_OUTCOMES, REJECTED, FALSE_MATCH)}
    positives = negatives = positive_errors = negative_errors = 0
    for verdict, negative in zip(verdicts, negatives_flags):
        counts[verdict.outcome] += 1
        if negative:
            negatives += 1
            negative_errors += verdict.outcome == ERROR
        else:
            positives += 1
            positive_errors += verdict.outcome == ERROR

    wrong = counts[WRONG_OFFSET] + counts[WRONG_TITLE]

    return {
        "clips": positives + negatives,
        "positives": positives,
        "negatives": negatives,
        "counts": counts,
        "synced": counts[SYNCED],
        "wrong_syncs": wrong,
        "false_matches": counts[FALSE_MATCH],
        "sync_rate": _rate(counts[SYNCED], positives),
        "wrong_sync_rate": _rate(wrong, positives),
        "suggestion_rate": _rate(counts[SUGGESTED], positives),
        "miss_rate": _rate(counts[MISSED], positives),
        "false_match_rate": _rate(counts[FALSE_MATCH], negatives),
        "error_rate": _rate(counts[ERROR], positives + negatives),
        "positive_errors": positive_errors,
        "negative_errors": negative_errors,
    }


# ---------------------------------------------------------------------------
# The report


def score_results(
    info: RunInfo,
    results: Sequence[ClipResult],
    *,
    tolerance: float = DEFAULT_TOLERANCE_SECONDS,
    thresholds: Sequence[float] = DEFAULT_THRESHOLDS,
) -> dict:
    """Score a run and return the full report as plain data."""
    verdicts = [classify(r, tolerance=tolerance) for r in results]
    negative_flags = [r.clip.is_negative for r in results]
    summary = _summarise(verdicts, negative_flags)

    interval = wilson_interval(summary["synced"], summary["positives"])
    summary["sync_rate_interval"] = list(interval) if interval else None

    offset_errors = [
        v.offset_error_seconds
        for v in verdicts
        if v.outcome in (SYNCED, WRONG_OFFSET) and v.offset_error_seconds is not None
    ]
    synced_errors = [v.offset_error_seconds for v in verdicts if v.outcome == SYNCED and v.offset_error_seconds is not None]
    latencies = [r.latency_seconds for r in results if r.error is None and r.response is not None]

    report = {
        "type": "score",
        "run": info.describe(),
        "settings": {"tolerance_seconds": tolerance},
        "scored_clips": len(results),
        "complete": len(results) == info.clip_count,
        **summary,
        "offset_error_seconds": {
            "count": len(offset_errors),
            "median_abs": _percentile([abs(e) for e in offset_errors], 0.5),
            "p90_abs": _percentile([abs(e) for e in offset_errors], 0.9),
            "max_abs": max((abs(e) for e in offset_errors), default=None),
            "synced_mean_signed": (sum(synced_errors) / len(synced_errors)) if synced_errors else None,
        },
        "latency_seconds": {
            "count": len(latencies),
            "median": _percentile(latencies, 0.5),
            "p95": _percentile(latencies, 0.95),
            "max": max(latencies, default=None),
        },
        "by_tag": _by_tag(results, verdicts),
        "threshold_sweep": _sweep(results, tolerance, thresholds),
        "verdicts": [v.describe() for v in verdicts],
    }
    return report


def _by_tag(results: Sequence[ClipResult], verdicts: Sequence[Verdict]) -> dict:
    groups: dict[str, list[int]] = {}
    for index, result in enumerate(results):
        for tag in result.clip.tags:
            groups.setdefault(tag, []).append(index)

    breakdown = {}
    for tag in sorted(groups):
        indices = groups[tag]
        summary = _summarise(
            (verdicts[i] for i in indices),
            (results[i].clip.is_negative for i in indices),
        )
        breakdown[tag] = {
            key: summary[key]
            for key in (
                "clips", "positives", "negatives", "synced", "wrong_syncs", "false_matches",
                "sync_rate", "wrong_sync_rate", "false_match_rate", "error_rate",
            )
        }
    return breakdown


def _sweep(results: Sequence[ClipResult], tolerance: float, thresholds: Sequence[float]) -> dict:
    answered = [r for r in results if r.response is not None and r.error is None]
    lacking = sum(
        1 for r in answered
        if any(c.confidence is None for c in r.response.candidates)
    )
    if not answered:
        return {"available": False, "reason": "No clips were answered.", "points": []}
    if lacking:
        return {
            "available": False,
            "reason": f"{lacking} answered clip(s) have candidates without a confidence score.",
            "points": [],
        }

    negative_flags = [r.clip.is_negative for r in results]
    points = []
    for threshold in thresholds:
        verdicts = [classify(r, tolerance=tolerance, threshold=threshold) for r in results]
        summary = _summarise(verdicts, negative_flags)
        points.append(
            {
                "threshold": threshold,
                "sync_rate": summary["sync_rate"],
                "wrong_sync_rate": summary["wrong_sync_rate"],
                "false_match_rate": summary["false_match_rate"],
            }
        )
    return {"available": True, "reason": None, "points": points}


# ---------------------------------------------------------------------------
# Plain-text rendering


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f} percent"


def _secs(value: float | None, signed: bool = False) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.2f} s" if signed else f"{value:.2f} s"


def format_report(report: dict, *, show_tags: bool = True, show_sweep: bool = True) -> str:
    """Render a score report as plain text.

    Written as sentences rather than a table so it reads properly through a
    screen reader and stays legible in a log.
    """
    run = report["run"]
    counts = report["counts"]
    positives = report["positives"]
    negatives = report["negatives"]
    tolerance = report["settings"]["tolerance_seconds"]
    lines = [
        f"Matcher: {run['matcher']}",
        f"Clip set: {run['manifest'] or 'unnamed'} (digest {run['manifest_digest']})",
        f"Clips scored: {report['scored_clips']}: {positives} in the catalogue, {negatives} not in the catalogue.",
    ]
    if not report["complete"]:
        lines.append(f"Warning: the run is incomplete. {report['scored_clips']} of {run['clip_count']} clips were answered.")
    lines.append("")

    if positives:
        interval = report.get("sync_rate_interval")
        interval_text = (
            f", plausible range {interval[0] * 100:.0f} to {interval[1] * 100:.0f} percent" if interval else ""
        )
        lines += [
            f"Synced correctly: {report['synced']} of {positives} ({_pct(report['sync_rate'])}{interval_text}).",
            f"Synced to the wrong place: {report['wrong_syncs']} of {positives} ({_pct(report['wrong_sync_rate'])}).",
            f"  Wrong title: {counts[WRONG_TITLE]}.",
            f"  Right title, more than {tolerance:g} s out: {counts[WRONG_OFFSET]}.",
            f"Right answer offered as a suggestion: {counts[SUGGESTED]} of {positives} ({_pct(report['suggestion_rate'])}).",
            f"Missed: {counts[MISSED]} of {positives} ({_pct(report['miss_rate'])}).",
        ]
    if negatives:
        lines.append(
            f"False matches on audio not in the catalogue: {counts[FALSE_MATCH]} of {negatives} "
            f"({_pct(report['false_match_rate'])})."
        )
    lines.append(f"Errors: {counts[ERROR]} ({_pct(report['error_rate'])}).")

    offsets = report["offset_error_seconds"]
    if offsets["count"]:
        lines += [
            "",
            f"Offset error on automatic matches to the right title: median {_secs(offsets['median_abs'])}, "
            f"90th percentile {_secs(offsets['p90_abs'])}, worst {_secs(offsets['max_abs'])}.",
            f"Average signed error on synced clips: {_secs(offsets['synced_mean_signed'], signed=True)}. "
            f"A consistent bias here can be corrected with a fixed adjustment.",
        ]
    latency = report["latency_seconds"]
    if latency["count"]:
        lines.append(
            f"Response time: median {_secs(latency['median'])}, 95th percentile {_secs(latency['p95'])}, "
            f"slowest {_secs(latency['max'])}."
        )

    if show_tags and report["by_tag"]:
        lines += ["", "By condition:"]
        for tag, entry in report["by_tag"].items():
            parts = []
            if entry["positives"]:
                parts.append(
                    f"synced {entry['synced']} of {entry['positives']} ({_pct(entry['sync_rate'])}), "
                    f"wrong {entry['wrong_syncs']}"
                )
            if entry["negatives"]:
                parts.append(f"false matches {entry['false_matches']} of {entry['negatives']}")
            lines.append(f"  {tag}: {'; '.join(parts) or 'no scored clips'}.")

    sweep = report["threshold_sweep"]
    if show_sweep:
        lines += ["", "Confidence threshold sweep (accept the top candidate at or above the threshold):"]
        if not sweep["available"]:
            lines.append(f"  Not available: {sweep['reason']}")
        else:
            for point in sweep["points"]:
                text = (
                    f"  {point['threshold']:.2f}: synced {_pct(point['sync_rate'])}, "
                    f"wrong {_pct(point['wrong_sync_rate'])}"
                )
                if point["false_match_rate"] is not None:
                    text += f", false matches {_pct(point['false_match_rate'])}"
                lines.append(text + ".")

    return "\n".join(lines)
