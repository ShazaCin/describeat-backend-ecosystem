"""Tests for the matcher, in the shape the evaluation harness expects."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from describeat_match_train.matcher import (
    MARGIN_MIDPOINT,
    MIN_CONFIDENCE,
    ModelMatcher,
    score_to_confidence,
)


def test_a_good_score_on_its_own_is_not_enough():
    """A clip that only just beats the field is not a confident match."""
    # The score is high, but nothing separates it from the runner-up.
    assert score_to_confidence(0.95, margin=0.0) < MIN_CONFIDENCE
    assert score_to_confidence(0.95, margin=0.0) < 0.1


def test_a_clear_margin_gives_a_confident_match():
    confidence = score_to_confidence(0.95, margin=0.39)
    assert confidence >= 0.95


def test_the_confidence_never_exceeds_the_score_justification():
    """The score and the margin both have to be good enough."""
    # A good margin but a poor score is not a match.
    assert score_to_confidence(0.2, margin=0.5) < 1.0
    # A good score but no margin is not a match either.
    assert score_to_confidence(0.99, margin=0.0) < 1.0


def test_the_confidence_rises_with_the_margin():
    low = score_to_confidence(0.9, margin=0.01)
    high = score_to_confidence(0.9, margin=0.20)
    assert high > low


def test_the_midpoint_margin_is_the_uncertain_one():
    """At the calibrated midpoint the match is a coin toss."""
    assert score_to_confidence(0.9, margin=MARGIN_MIDPOINT) == pytest.approx(0.5, abs=0.01)


def test_the_confidence_stays_within_zero_and_one():
    for score in (-1.0, 0.0, 0.5, 1.0):
        for margin in (-1.0, 0.0, 0.1, 5.0):
            confidence = score_to_confidence(score, margin)
            assert 0.0 <= confidence <= 1.0


def test_the_matcher_reads_the_model_and_index_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("MATCH_MODEL", str(tmp_path / "model.pt"))
    monkeypatch.setenv("MATCH_INDEX", str(tmp_path / "index.pt"))

    from describeat_match_train.matcher import load

    with pytest.raises(RuntimeError, match="MATCH_MODEL"):
        monkeypatch.delenv("MATCH_MODEL")
        load()

    with pytest.raises(RuntimeError, match="MATCH_INDEX"):
        monkeypatch.setenv("MATCH_MODEL", str(tmp_path / "model.pt"))
        monkeypatch.delenv("MATCH_INDEX")
        load()


def test_the_matcher_names_itself_after_the_checkpoint(monkeypatch, tmp_path):
    monkeypatch.setenv("MATCH_MODEL", str(tmp_path / "epoch-12.pt"))
    matcher = ModelMatcher(model=None, index=None, device="cpu")
    assert matcher.name == "model:epoch-12.pt"


def test_a_clip_too_short_to_match_is_not_matched(catalogue_dir):
    """A clip with no usable content is a miss, not a crash."""
    pytest.importorskip("describeat_match_eval")

    from describeat_match_eval.matchers import MatchResponse
    from describeat_match_train.index import build_index
    from describeat_match_train.model import ModelConfig, PatchEncoder

    model = PatchEncoder(ModelConfig())
    index = build_index(
        {path.stem: path for path in sorted(catalogue_dir.glob("*.wav"))}, model
    )

    import tempfile
    import wave

    with tempfile.TemporaryDirectory() as folder:
        clip = Path(folder) / "tiny.wav"
        with wave.open(str(clip), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(b"\x00\x00" * 100)

        matcher = ModelMatcher(model=model, index=index, device="cpu")
        response = matcher.match(clip)

    assert isinstance(response, MatchResponse)
    assert response.accepted is None


def test_a_silent_clip_is_never_matched(catalogue_dir):
    """The app can record a clip of nothing, and it must match nothing."""
    pytest.importorskip("describeat_match_eval")

    from describeat_match_eval.matchers import MatchResponse
    from describeat_match_train.index import build_index
    from describeat_match_train.model import ModelConfig, PatchEncoder

    model = PatchEncoder(ModelConfig())
    index = build_index(
        {path.stem: path for path in sorted(catalogue_dir.glob("*.wav"))}, model
    )

    import tempfile
    import wave

    with tempfile.TemporaryDirectory() as folder:
        clip = Path(folder) / "silence.wav"
        with wave.open(str(clip), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(b"\x00\x00" * 16000)

        matcher = ModelMatcher(model=model, index=index, device="cpu")
        response = matcher.match(clip)

    assert isinstance(response, MatchResponse)
    assert response.accepted is None
    assert response.suggestions == ()
