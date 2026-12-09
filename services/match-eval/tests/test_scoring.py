from __future__ import annotations

import pytest

from describeat_match_eval import scoring
from describeat_match_eval.matchers import Candidate, MatchResponse
from describeat_match_eval.scoring import classify, format_report, score_results, wilson_interval

from .conftest import accepted, make_clip, result, run_info, suggested


@pytest.mark.parametrize(
    "response, expected",
    [
        (accepted("T1", 100.4), scoring.SYNCED),
        (accepted("T1", 98.9), scoring.WRONG_OFFSET),
        (accepted("T2", 100.0), scoring.WRONG_TITLE),
        (suggested(("T2", 100.0, 0.5), ("T1", 100.2, 0.4)), scoring.SUGGESTED),
        (suggested(("T1", 140.0, 0.5)), scoring.MISSED),
        (MatchResponse(), scoring.MISSED),
    ],
)
def test_positive_outcomes(response, expected):
    assert classify(result(make_clip(), response)).outcome == expected


def test_offset_error_is_signed():
    verdict = classify(result(make_clip(offset=100.0), accepted("T1", 99.75)))
    assert verdict.offset_error_seconds == pytest.approx(-0.25)


def test_tolerance_is_inclusive_and_configurable():
    r = result(make_clip(offset=100.0), accepted("T1", 101.0))
    assert classify(r, tolerance=1.0).outcome == scoring.SYNCED
    assert classify(r, tolerance=0.5).outcome == scoring.WRONG_OFFSET


def test_negative_outcomes():
    negative = make_clip(title=None)
    assert classify(result(negative, MatchResponse())).outcome == scoring.REJECTED
    assert classify(result(negative, suggested(("T1", 1.0, 0.3)))).outcome == scoring.REJECTED
    assert classify(result(negative, accepted("T1", 1.0))).outcome == scoring.FALSE_MATCH


def test_errors_and_missing_responses():
    assert classify(result(make_clip(), error="boom")).outcome == scoring.ERROR
    assert classify(result(make_clip(), None)).outcome == scoring.ERROR


def test_threshold_overrides_the_engine_decision():
    low = result(make_clip(), suggested(("T1", 100.0, 0.4)))
    assert classify(low).outcome == scoring.SUGGESTED
    assert classify(low, threshold=0.3).outcome == scoring.SYNCED
    assert classify(low, threshold=0.5).outcome == scoring.SUGGESTED

    high = result(make_clip(), accepted("T1", 100.0, 0.86))
    assert classify(high, threshold=0.9).outcome == scoring.SUGGESTED


def _sample_results():
    return [
        result(make_clip("s1", tags=["preset:clean"]), accepted("T1", 100.1, 0.9), latency=1.0),
        result(make_clip("s2", tags=["preset:clean"]), accepted("T1", 99.8, 0.88), latency=2.0),
        result(make_clip("w1", tags=["preset:noisy"]), accepted("T2", 50.0, 0.86), latency=3.0),
        result(make_clip("m1", tags=["preset:noisy"]), suggested(("T1", 300.0, 0.2)), latency=1.5),
        result(make_clip("e1", tags=["preset:noisy"]), error="timeout"),
        result(make_clip("n1", title=None, tags=["negative"]), MatchResponse(), latency=1.0),
        result(make_clip("n2", title=None, tags=["negative"]), accepted("T1", 3.0, 0.87), latency=1.0),
    ]


def test_report_counts_and_rates():
    results = _sample_results()
    report = score_results(run_info(results), results)

    assert report["positives"] == 5 and report["negatives"] == 2
    assert report["synced"] == 2
    assert report["sync_rate"] == pytest.approx(2 / 5)  # the error counts as a failure
    assert report["wrong_sync_rate"] == pytest.approx(1 / 5)
    assert report["false_match_rate"] == pytest.approx(1 / 2)
    assert report["error_rate"] == pytest.approx(1 / 7)
    assert report["positive_errors"] == 1 and report["negative_errors"] == 0
    assert report["complete"] is True
    assert len(report["verdicts"]) == 7

    offsets = report["offset_error_seconds"]
    assert offsets["count"] == 2
    assert offsets["max_abs"] == pytest.approx(0.2)
    assert offsets["synced_mean_signed"] == pytest.approx(-0.05)

    assert report["latency_seconds"]["count"] == 6
    assert report["latency_seconds"]["max"] == 3.0

    low, high = report["sync_rate_interval"]
    assert low < 0.4 < high


def test_report_breaks_down_by_tag():
    results = _sample_results()
    by_tag = score_results(run_info(results), results)["by_tag"]
    assert by_tag["preset:clean"]["sync_rate"] == 1.0
    assert by_tag["preset:noisy"]["sync_rate"] == 0.0
    assert by_tag["preset:noisy"]["wrong_syncs"] == 1
    assert by_tag["negative"]["false_match_rate"] == 0.5


def test_sweep_trades_syncs_against_wrong_answers():
    results = _sample_results()
    sweep = score_results(run_info(results), results, thresholds=(0.1, 0.89, 0.95))["threshold_sweep"]
    assert sweep["available"]
    loose, mid, strict = sweep["points"]
    # At 0.1 the low-confidence suggestion would be accepted, but at the wrong offset.
    assert loose["wrong_sync_rate"] > strict["wrong_sync_rate"]
    assert mid["sync_rate"] == pytest.approx(1 / 5)
    assert strict["sync_rate"] == 0.0
    assert strict["false_match_rate"] == 0.0


def test_sweep_is_unavailable_without_confidences():
    results = [result(make_clip(), MatchResponse(accepted=Candidate("T1", 100.0, None)))]
    sweep = score_results(run_info(results), results)["threshold_sweep"]
    assert not sweep["available"]
    assert "confidence" in sweep["reason"]


def test_incomplete_run_is_flagged():
    results = _sample_results()
    info = run_info(results)
    report = score_results(info, results[:3])
    assert report["complete"] is False
    assert "incomplete" in format_report(report)


def test_text_report_reads_as_sentences():
    results = _sample_results()
    text = format_report(score_results(run_info(results), results))
    assert "Synced correctly: 2 of 5 (40.0 percent" in text
    assert "False matches on audio not in the catalogue: 1 of 2" in text
    assert "preset:noisy:" in text
    assert "|" not in text  # no tables


def test_wilson_interval():
    assert wilson_interval(0, 0) is None
    low, high = wilson_interval(30, 40)
    assert 0.59 < low < 0.61 and 0.85 < high < 0.87
    assert wilson_interval(10, 10)[1] == pytest.approx(1.0)
