"""Shared fixtures for the match evaluation tests.

Audio fixtures are synthesised rather than checked in. The reference track
is a random sequence of tone and noise bursts, so every position in it is
distinctive -- which is what an alignment or a matcher needs to be tested
honestly. (A pure sine wave would match itself everywhere.)
"""

from __future__ import annotations

import array
import math
import random
import shutil
import wave
from pathlib import Path

import pytest

from describeat_match_eval.manifest import Clip
from describeat_match_eval.matchers import Candidate, MatchResponse
from describeat_match_eval.runner import ClipResult, RunInfo

requires_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg and ffprobe are required for this test",
)

try:
    import numpy  # noqa: F401

    HAS_NUMPY = True
except ImportError:  # pragma: no cover
    HAS_NUMPY = False

requires_numpy = pytest.mark.skipif(not HAS_NUMPY, reason="numpy is required for this test")


def write_reference(path: Path, *, seconds: float = 60.0, sample_rate: int = 16000, seed: int = 7) -> Path:
    """Write a mono WAV of random tone and noise bursts."""
    rng = random.Random(seed)
    total = int(seconds * sample_rate)
    samples = array.array("h")
    while len(samples) < total:
        length = int(rng.uniform(0.08, 0.35) * sample_rate)
        kind = rng.random()
        amplitude = rng.uniform(0.15, 0.6)
        if kind < 0.55:
            freq = rng.uniform(250, 3500)
            phase = rng.uniform(0, math.tau)
            step = math.tau * freq / sample_rate
            burst = (amplitude * math.sin(phase + step * i) for i in range(length))
        elif kind < 0.85:
            burst = (amplitude * rng.uniform(-1, 1) for _ in range(length))
        else:
            burst = (0.0 for _ in range(length))
        samples.extend(int(max(-1.0, min(1.0, s)) * 32000) for s in burst)
    del samples[total:]

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(samples.tobytes())
    return path


@pytest.fixture
def reference_wav(tmp_path):
    return write_reference(tmp_path / "refs" / "title-a.wav")


@pytest.fixture
def other_wav(tmp_path):
    return write_reference(tmp_path / "refs" / "not-in-catalogue.wav", seconds=40.0, seed=99)


# ---------------------------------------------------------------------------
# Builders for scoring tests


def make_clip(clip_id="c1", title="T1", offset=100.0, tags=()):
    return Clip(
        clip_id=clip_id,
        audio_path=Path(f"{clip_id}.mp3"),
        expected_title_id=title,
        expected_offset_seconds=offset if title else None,
        tags=tuple(tags),
    )


def accepted(title, offset, confidence=0.9):
    return MatchResponse(accepted=Candidate(title, offset, confidence))


def suggested(*candidates):
    return MatchResponse(suggestions=tuple(Candidate(*c) for c in candidates))


def result(clip, response=None, error=None, latency=1.0):
    return ClipResult(clip=clip, response=response, error=error, latency_seconds=latency)


def run_info(results, digest="abc", matcher="test"):
    return RunInfo(
        matcher=matcher,
        manifest="m.csv",
        manifest_digest=digest,
        clip_count=len(results),
        started_at="2026-12-09T00:00:00+00:00",
    )
