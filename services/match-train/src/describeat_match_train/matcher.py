"""The matcher, in the shape the evaluation harness expects.

The harness can put any Python object with a ``match(path)`` method in
front of a clip set. This module is that object. It is loaded by the
harness with::

    describeat-match-eval run \\
        --manifest eval/real/manifest.csv \\
        --matcher python:describeat_match_train.matcher:load

The harness calls ``load()`` once, then ``match(path)`` for every clip.

Two things are read from the environment, because the harness's factory
takes no arguments:

``MATCH_MODEL``
    The checkpoint to use.
``MATCH_INDEX``
    The catalogue index to search.

The confidence the matcher reports is the score of the best alignment,
mapped onto a zero-to-one scale. The harness sweeps the confidence
threshold, so it is the number that decides whether a match is offered or
acted on, and it has to mean the same thing for every clip.
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import torch

from . import audio
from .index import CatalogueIndex, match_clip
from .model import load_checkpoint

#: Environment variable naming the checkpoint.
MODEL_ENV = "MATCH_MODEL"

#: Environment variable naming the catalogue index.
INDEX_ENV = "MATCH_INDEX"

#: Below this score the matcher reports no match at all. A clip that
#: matches nothing should not be given a confident answer.
MIN_SCORE = 0.0


def score_to_confidence(score: float) -> float:
    """Map an alignment score onto a confidence between 0 and 1.

    The raw score is a weighted mean of cosine similarities, so it lives
    between -1 and 1. A clip that matches well scores close to 1; a clip
    that matches nothing scores near 0. The curve is deliberately gentle
    in the middle, because that is where the decisions get made, and
    steeper at the top, so that a clear match is not held back by a
    slightly better one.
    """
    clipped = float(np.clip(score, -1.0, 1.0))
    return float(1.0 / (1.0 + np.exp(-8.0 * (clipped - 0.45))))


class ModelMatcher:
    """Matches a clip against the catalogue index."""

    def __init__(self, model, index: CatalogueIndex, *, device: torch.device | str = "cpu") -> None:
        self.model = model
        self.index = index
        self.device = device
        self.name = f"model:{Path(os.environ.get(MODEL_ENV, 'checkpoint')).name}"

    def match(self, audio_path: Path):
        """Match one clip.

        Returns a :class:`describeat_match_eval.matchers.MatchResponse`.
        """
        from describeat_match_eval.matchers import Candidate, MatchResponse

        waveform = audio.load_wav(audio_path)
        mel = audio.log_mel(audio.to_tensor(waveform, device=self.device), device=self.device)
        patches = audio.patches_from_mel(mel, frames=audio.PATCH_FRAMES, stride=audio.PATCH_STRIDE)

        if patches.shape[1] == 0:
            return MatchResponse()

        with torch.no_grad():
            ranked = match_clip(self.model, patches[0], self.index, device=self.device, top_k=5)

        candidates = [
            Candidate(title_id, offset, score_to_confidence(score))
            for title_id, offset, score in ranked
            if score >= MIN_SCORE
        ]

        if not candidates:
            return MatchResponse()

        # The engine's own rule is that the app syncs automatically at or
        # above its confidence cut-off, and offers the rest as
        # suggestions. The harness sweeps that cut-off, so the matcher
        # reports the best candidate as accepted and the rest as
        # suggestions; the sweep then asks what would happen at any other
        # threshold.
        from .model import ModelConfig  # noqa: F401  (kept for clarity of intent)

        threshold = float(os.environ.get("MATCH_ACCEPT_THRESHOLD", "0.85"))
        best, rest = candidates[0], candidates[1:]
        if best.confidence is not None and best.confidence >= threshold:
            return MatchResponse(accepted=best, suggestions=tuple(rest))
        return MatchResponse(suggestions=tuple(candidates))


def load() -> ModelMatcher:
    """Build the matcher from the environment.

    This is the factory the harness calls.
    """
    model_path = os.environ.get(MODEL_ENV)
    index_path = os.environ.get(INDEX_ENV)

    if not model_path:
        raise RuntimeError(f"Set {MODEL_ENV} to the checkpoint to use.")
    if not index_path:
        raise RuntimeError(f"Set {INDEX_ENV} to the catalogue index to search.")

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model, _ = load_checkpoint(model_path, device=device)
    index = CatalogueIndex.load(index_path, device=device)
    return ModelMatcher(model, index, device=device)
