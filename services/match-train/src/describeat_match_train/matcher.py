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
from .index import CatalogueIndex, match_clip_detailed
from .model import load_checkpoint

#: Environment variable naming the checkpoint.
MODEL_ENV = "MATCH_MODEL"

#: Environment variable naming the catalogue index.
INDEX_ENV = "MATCH_INDEX"

#: The confidence below which the matcher reports no match at all. A clip
#: that matches nothing should not be given a confident answer.
MIN_CONFIDENCE = 0.5

#: The margin over the runner-up at which the match is half as likely as
#: not. Calibrated on held-out titles: a real match clears the field by a
#: median of 0.39, and the best of a large catalogue of near-misses by a
#: median of 0.02, with the worst of them at 0.07. A midpoint of 0.08
#: sits in the gap, so a confident answer means the match is distinctly
#: better than everything else in the catalogue rather than the best of a
#: lot of noise.
MARGIN_MIDPOINT = 0.08

#: How quickly the confidence rises with the margin.
MARGIN_SCALE = 0.03

#: A clip quieter than this, relative to the loudest it could be, is
#: silence and must not be matched to anything. The app can record a
#: clip of nothing but room noise, and a matcher that offers a confident
#: answer to that is worse than one that says nothing.
SILENCE_CEILING = 1e-3


def score_to_confidence(score: float, margin: float = 0.0) -> float:
    """Map an alignment score and its margin onto a confidence.

    The raw score is a weighted mean of cosine similarities, so it lives
    between -1 and 1. A clip that matches well scores close to 1; a clip
    that matches nothing scores near 0.

    The score alone is not enough to decide. The catalogue holds
    thousands of titles, and each holds thousands of positions, so the
    best of millions of alignments is high by chance: a clip that is not
    in the catalogue at all still finds a best-of-a-million score close
    to a real match's. The **margin** is what tells them apart. A real
    match is far ahead of the field; a coincidence is barely ahead of it.

    So the confidence is driven by the margin, with the score as a
    second requirement: a match has to be both good on its own and
    better than everything else in the catalogue.
    """
    clipped = float(np.clip(score, -1.0, 1.0))
    from_score = 1.0 / (1.0 + np.exp(-8.0 * (clipped - 0.45)))

    # A margin of zero means every title is equally plausible, so the
    # match is not distinctive however good the absolute score is.
    from_margin = 1.0 / (
        1.0 + np.exp(-(margin - MARGIN_MIDPOINT) / MARGIN_SCALE)
    )

    return float(min(from_score, from_margin))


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

        # A clip of nothing must not be matched to anything.
        if float(np.abs(waveform).max()) < SILENCE_CEILING:
            return MatchResponse()

        mel = audio.log_mel(audio.to_tensor(waveform, device=self.device), device=self.device)
        patches = audio.patches_from_mel(mel, frames=audio.PATCH_FRAMES, stride=audio.PATCH_STRIDE)

        if patches.shape[1] == 0:
            return MatchResponse()

        with torch.no_grad():
            ranked = match_clip_detailed(
                self.model, patches[0], self.index, device=self.device, top_k=5
            )

        candidates = [
            Candidate(title_id, offset, score_to_confidence(score, margin))
            for title_id, offset, score, margin in ranked
            if score_to_confidence(score, margin) >= MIN_CONFIDENCE
        ]

        if not candidates:
            return MatchResponse()

        # The engine's own rule is that the app syncs automatically at or
        # above its confidence cut-off, and offers the rest as
        # suggestions. The harness sweeps that cut-off, so the matcher
        # reports the best candidate as accepted and the rest as
        # suggestions; the sweep then asks what would happen at any other
        # threshold.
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
