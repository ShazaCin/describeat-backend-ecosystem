from __future__ import annotations

import pytest

from describeat_match_eval.compare import (
    FAIL,
    NOT_COMPARABLE,
    PASS,
    compare_reports,
    format_comparison,
    sign_test_p_value,
)
from describeat_match_eval.matchers import MatchResponse
from describeat_match_eval.scoring import score_results

from .conftest import accepted, make_clip, result, run_info


def _report(outcomes, digest="abc", matcher="m"):
    """Build a report from a list of 'sync' / 'miss' / 'wrong' / 'false' / 'reject'."""
    results = []
    for index, outcome in enumerate(outcomes):
        if outcome in ("false", "reject"):
            clip = make_clip(f"c{index}", title=None)
            response = accepted("T1", 1.0) if outcome == "false" else MatchResponse()
        else:
            clip = make_clip(f"c{index}")
            response = {
                "sync": accepted("T1", 100.0),
                "miss": MatchResponse(),
                "wrong": accepted("T2", 100.0),
            }[outcome]
        results.append(result(clip, response))
    return score_results(run_info(results, digest=digest, matcher=matcher), results)


def test_better_candidate_passes():
    baseline = _report(["sync", "miss", "miss", "miss", "reject"])
    candidate = _report(["sync", "sync", "sync", "miss", "reject"])
    comparison = compare_reports(baseline, candidate)

    assert comparison["verdict"] == PASS
    assert comparison["metrics"]["sync_rate"]["change"] == pytest.approx(0.5)
    assert comparison["paired"]["gained"] == 2
    assert comparison["paired"]["lost"] == 0
    assert "Verdict: pass." in format_comparison(comparison)


def test_more_syncs_but_more_wrong_answers_fails():
    baseline = _report(["sync", "miss", "miss", "miss"])
    candidate = _report(["sync", "sync", "sync", "wrong"])
    comparison = compare_reports(baseline, candidate)
    assert comparison["verdict"] == FAIL
    assert any("Wrong-place syncs rose" in r for r in comparison["reasons"])


def test_new_false_matches_fail():
    baseline = _report(["sync", "reject"])
    candidate = _report(["sync", "false"])
    comparison = compare_reports(baseline, candidate)
    assert comparison["verdict"] == FAIL
    assert any("False matches" in r for r in comparison["reasons"])


def test_tolerated_harm_and_required_gain():
    baseline = _report(["sync", "miss", "miss", "miss"])
    candidate = _report(["sync", "sync", "sync", "wrong"])
    assert compare_reports(baseline, candidate, max_harm_increase=0.25)["verdict"] == PASS
    assert compare_reports(baseline, candidate, min_gain=0.6, max_harm_increase=0.25)["verdict"] == FAIL


def test_different_clip_sets_are_not_comparable():
    comparison = compare_reports(_report(["sync"], digest="one"), _report(["sync"], digest="two"))
    assert comparison["verdict"] == NOT_COMPARABLE
    assert "different clip sets" in format_comparison(comparison)


def test_different_tolerances_are_not_comparable():
    baseline = _report(["sync"])
    candidate = _report(["sync"])
    candidate["settings"]["tolerance_seconds"] = 2.0
    assert compare_reports(baseline, candidate)["verdict"] == NOT_COMPARABLE


def test_sign_test():
    assert sign_test_p_value(0, 0) is None
    assert sign_test_p_value(5, 5) == pytest.approx(1.0)
    assert sign_test_p_value(10, 0) == pytest.approx(2 / 1024)
    assert sign_test_p_value(3, 1) == pytest.approx(0.625)


def test_small_differences_are_flagged_as_possible_chance():
    baseline = _report(["sync", "miss", "miss"])
    candidate = _report(["sync", "sync", "miss"])
    text = format_comparison(compare_reports(baseline, candidate))
    assert "could well be chance" in text
