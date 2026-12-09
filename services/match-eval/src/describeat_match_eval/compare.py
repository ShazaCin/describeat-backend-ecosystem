"""Comparing two score reports: is the candidate actually better?

This is the go/no-go gate. It refuses to compare runs over different clip
sets, and it judges the candidate on three things at once:

1. It must sync at least as many clips as the baseline (plus any required
   margin).
2. It must not put the wrong audio in front of listeners more often:
   wrong-title and wrong-offset syncs, and false matches on audio outside
   the catalogue.
3. It must not error more often.

Because both runs answered the *same* clips, the comparison also counts the
clips each one got right that the other did not, and runs an exact sign
test on those. With small evaluation sets that is far more telling than
the difference between two percentages.
"""

from __future__ import annotations

import math

from .errors import ResultsError
from .scoring import SYNCED

PASS = "pass"
FAIL = "fail"
NOT_COMPARABLE = "not_comparable"


def sign_test_p_value(gained: int, lost: int) -> float | None:
    """Two-sided exact sign test on the clips where the runs disagree.

    Answers: if the two matchers were really equally good, how surprising
    would a split this lopsided be? Small values (below about 0.05) mean
    the difference is unlikely to be luck.
    """
    n = gained + lost
    if n == 0:
        return None
    k = min(gained, lost)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def _delta(candidate: float | None, baseline: float | None) -> float | None:
    if candidate is None or baseline is None:
        return None
    return candidate - baseline


def compare_reports(
    baseline: dict,
    candidate: dict,
    *,
    min_gain: float = 0.0,
    max_harm_increase: float = 0.0,
) -> dict:
    """Compare two score reports and return a verdict with its reasons.

    ``min_gain`` is how much the sync rate must improve by (as a fraction,
    so 0.05 means five percentage points). ``max_harm_increase`` is how much
    the wrong-sync, false-match and error rates may rise before the
    candidate fails.
    """
    for name, report in (("baseline", baseline), ("candidate", candidate)):
        if report.get("type") != "score":
            raise ResultsError(f"The {name} is not a score report.")

    base_digest = baseline["run"]["manifest_digest"]
    cand_digest = candidate["run"]["manifest_digest"]
    base_tol = baseline["settings"]["tolerance_seconds"]
    cand_tol = candidate["settings"]["tolerance_seconds"]

    result = {
        "type": "comparison",
        "baseline": {"matcher": baseline["run"]["matcher"], "manifest_digest": base_digest},
        "candidate": {"matcher": candidate["run"]["matcher"], "manifest_digest": cand_digest},
        "settings": {"min_gain": min_gain, "max_harm_increase": max_harm_increase, "tolerance_seconds": cand_tol},
        "metrics": {},
        "paired": None,
        "by_tag": {},
        "reasons": [],
        "verdict": None,
    }

    problems = []
    if base_digest != cand_digest:
        problems.append("The two runs used different clip sets, so their numbers cannot be compared.")
    if base_tol != cand_tol:
        problems.append(f"The runs were scored with different offset tolerances ({base_tol:g} s and {cand_tol:g} s).")
    if not baseline.get("complete", True) or not candidate.get("complete", True):
        problems.append("At least one run is incomplete. Finish both runs before comparing.")
    if problems:
        result["reasons"] = problems
        result["verdict"] = NOT_COMPARABLE
        return result

    for key in ("sync_rate", "wrong_sync_rate", "false_match_rate", "suggestion_rate", "miss_rate", "error_rate"):
        result["metrics"][key] = {
            "baseline": baseline.get(key),
            "candidate": candidate.get(key),
            "change": _delta(candidate.get(key), baseline.get(key)),
        }
    for key in ("median_abs", "p90_abs"):
        result["metrics"][f"offset_error_{key}"] = {
            "baseline": baseline["offset_error_seconds"].get(key),
            "candidate": candidate["offset_error_seconds"].get(key),
            "change": _delta(candidate["offset_error_seconds"].get(key), baseline["offset_error_seconds"].get(key)),
        }
    for key in ("median", "p95"):
        result["metrics"][f"latency_{key}"] = {
            "baseline": baseline["latency_seconds"].get(key),
            "candidate": candidate["latency_seconds"].get(key),
            "change": _delta(candidate["latency_seconds"].get(key), baseline["latency_seconds"].get(key)),
        }

    result["paired"] = _paired(baseline, candidate)

    for tag in sorted(set(baseline.get("by_tag", {})) | set(candidate.get("by_tag", {}))):
        base_entry = baseline["by_tag"].get(tag, {})
        cand_entry = candidate["by_tag"].get(tag, {})
        result["by_tag"][tag] = {
            "sync_rate": {
                "baseline": base_entry.get("sync_rate"),
                "candidate": cand_entry.get("sync_rate"),
                "change": _delta(cand_entry.get("sync_rate"), base_entry.get("sync_rate")),
            },
            "wrong_sync_rate_change": _delta(cand_entry.get("wrong_sync_rate"), base_entry.get("wrong_sync_rate")),
        }

    reasons, passed = _judge(result["metrics"], min_gain, max_harm_increase)
    result["reasons"] = reasons
    result["verdict"] = PASS if passed else FAIL
    return result


def _paired(baseline: dict, candidate: dict) -> dict | None:
    base = {v["clip_id"]: v["outcome"] for v in baseline.get("verdicts", [])}
    cand = {v["clip_id"]: v["outcome"] for v in candidate.get("verdicts", [])}
    if not base or not cand:
        return None
    shared = base.keys() & cand.keys()
    gained = sorted(c for c in shared if cand[c] == SYNCED and base[c] != SYNCED)
    lost = sorted(c for c in shared if base[c] == SYNCED and cand[c] != SYNCED)
    return {
        "gained": len(gained),
        "lost": len(lost),
        "gained_clips": gained,
        "lost_clips": lost,
        "p_value": sign_test_p_value(len(gained), len(lost)),
    }


def _judge(metrics: dict, min_gain: float, max_harm_increase: float) -> tuple[list[str], bool]:
    reasons: list[str] = []
    passed = True
    epsilon = 1e-9

    sync = metrics["sync_rate"]
    if sync["change"] is None:
        reasons.append("Neither run has clips from the catalogue, so the sync rate cannot be judged.")
        passed = False
    elif sync["change"] + epsilon < min_gain:
        reasons.append(
            f"Sync rate changed by {sync['change'] * 100:+.1f} points; at least {min_gain * 100:+.1f} is required."
        )
        passed = False
    else:
        reasons.append(f"Sync rate changed by {sync['change'] * 100:+.1f} points.")

    labels = {
        "wrong_sync_rate": "Wrong-place syncs",
        "false_match_rate": "False matches on audio not in the catalogue",
        "error_rate": "Errors",
    }
    for key, label in labels.items():
        change = metrics[key]["change"]
        if change is None:
            continue
        if change > max_harm_increase + epsilon:
            reasons.append(
                f"{label} rose by {change * 100:.1f} points; at most {max_harm_increase * 100:.1f} is allowed."
            )
            passed = False
    return reasons, passed


def _pct_points(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:+.1f} points"


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f} percent"


def format_comparison(result: dict) -> str:
    """Render a comparison as plain text."""
    lines = [
        f"Baseline: {result['baseline']['matcher']}",
        f"Candidate: {result['candidate']['matcher']}",
        "",
    ]
    verdict = result["verdict"]
    if verdict == NOT_COMPARABLE:
        lines.append("Verdict: not comparable.")
        lines += [f"  {reason}" for reason in result["reasons"]]
        return "\n".join(lines)

    names = {
        "sync_rate": "Synced correctly",
        "wrong_sync_rate": "Synced to the wrong place",
        "false_match_rate": "False matches outside the catalogue",
        "suggestion_rate": "Right answer suggested",
        "miss_rate": "Missed",
        "error_rate": "Errors",
    }
    for key, label in names.items():
        entry = result["metrics"][key]
        if entry["baseline"] is None and entry["candidate"] is None:
            continue
        lines.append(
            f"{label}: {_pct(entry['baseline'])} to {_pct(entry['candidate'])} ({_pct_points(entry['change'])})."
        )
    for key, label in (("offset_error_median_abs", "Median offset error"), ("latency_median", "Median response time")):
        entry = result["metrics"][key]
        if entry["baseline"] is not None and entry["candidate"] is not None:
            lines.append(f"{label}: {entry['baseline']:.2f} s to {entry['candidate']:.2f} s.")

    paired = result["paired"]
    if paired:
        p_value = paired["p_value"]
        p_text = "no clips changed" if p_value is None else f"sign test p = {p_value:.3f}"
        lines += [
            "",
            f"Clip by clip: the candidate newly synced {paired['gained']} clip(s) and lost {paired['lost']} ({p_text}).",
        ]
        if p_value is not None and p_value >= 0.05:
            lines.append("  That difference could well be chance. Add more clips before relying on it.")

    moved = [
        (tag, entry["sync_rate"]["change"])
        for tag, entry in result["by_tag"].items()
        if entry["sync_rate"]["change"] not in (None, 0)
    ]
    if moved:
        lines += ["", "Sync rate change by condition:"]
        lines += [f"  {tag}: {change * 100:+.1f} points." for tag, change in sorted(moved, key=lambda m: m[1])]

    lines += ["", f"Verdict: {'pass' if verdict == PASS else 'fail'}."]
    lines += [f"  {reason}" for reason in result["reasons"]]
    return "\n".join(lines)
