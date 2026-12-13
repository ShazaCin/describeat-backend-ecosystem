"""Shared fixtures for the fingerprinter tests.

The audio is synthesised rather than checked in, and so is the model: a
tiny untrained encoder is enough to test that titles are added,
replaced and removed, and that the index is written safely. What is
being tested here is the bookkeeping, not the matching.

The WAVs are written with the standard library rather than through
ffmpeg, so the tests do not need ffmpeg at all.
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
    """Write a mono WAV of random tone and noise bursts.

    Every title is a different random sequence, so no two positions in
    the catalogue sound alike. A pure sine wave would match itself
    everywhere.
    """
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
        samples.extend(int(max(-1.0, min(1.0, s) * 32000)) for s in burst)
    del samples[total:]

    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes(samples.tobytes())
    return path


@pytest.fixture
def reference_dir(tmp_path) -> Path:
    """A folder of reference WAV files, one per title."""
    folder = tmp_path / "references"
    folder.mkdir()
    for index in range(3):
        write_reference(folder / f"title-{index}.wav", seconds=20.0, seed=10 + index)
    return folder


@pytest.fixture
def checkpoint(tmp_path) -> Path:
    """A checkpoint written from a small untrained encoder."""
    import torch

    from describeat_match_train.model import ModelConfig, PatchEncoder, save_checkpoint

    torch.manual_seed(0)
    model = PatchEncoder(ModelConfig())
    config = ModelConfig()

    path = tmp_path / "checkpoint.pt"
    save_checkpoint(path, model, config)
    return path


@pytest.fixture
def index_path(tmp_path, reference_dir, checkpoint) -> Path:
    """An index built from the reference audio with that checkpoint."""
    from describeat_match_train.index import build_index
    from describeat_match_train.model import load_checkpoint

    model, _ = load_checkpoint(checkpoint, device="cpu")
    references = {p.stem: p for p in sorted(reference_dir.glob("*.wav"))}
    index = build_index(references, model)
    return index.save(tmp_path / "index.pt")
