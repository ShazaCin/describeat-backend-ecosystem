"""Shared fixtures for the match-train tests.

The audio is synthesised rather than checked in. Every title is a
different random sequence of tone and noise bursts, so no two positions in
the catalogue sound alike -- which is what a matcher needs to be tested
honestly. A pure sine wave would match itself everywhere.
"""

from __future__ import annotations

import array
import math
import random
import wave
from pathlib import Path

import pytest

SAMPLE_RATE = 16_000


def write_reference(path: Path, *, seconds: float = 20.0, seed: int = 7) -> Path:
    """Write a mono WAV of random tone and noise bursts."""
    rng = random.Random(seed)
    total = int(seconds * SAMPLE_RATE)
    samples = array.array("h")
    while len(samples) < total:
        length = int(rng.uniform(0.08, 0.35) * SAMPLE_RATE)
        kind = rng.random()
        amplitude = rng.uniform(0.15, 0.6)
        if kind < 0.55:
            freq = rng.uniform(250, 3500)
            phase = rng.uniform(0, math.tau)
            step = math.tau * freq / SAMPLE_RATE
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
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(samples.tobytes())
    return path


@pytest.fixture
def catalogue_dir(tmp_path) -> Path:
    """A folder of reference WAV files, one per title."""
    folder = tmp_path / "catalogue"
    folder.mkdir()
    for index in range(3):
        write_reference(folder / f"title-{index}.wav", seconds=20.0, seed=10 + index)
    return folder


@pytest.fixture
def catalogue(catalogue_dir):
    from describeat_match_train.catalogue import Catalogue

    return Catalogue.from_directory(catalogue_dir)
