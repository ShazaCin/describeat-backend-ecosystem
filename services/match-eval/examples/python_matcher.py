"""A skeleton for evaluating an in-process model with the harness.

Copy this into your model's package and fill in the two marked places. Then:

    MODEL_CHECKPOINT=checkpoints/epoch-12.pt \\
    describeat-match-eval run --manifest eval/manifest.csv \\
        --matcher python:my_model.eval_adapter:load -o runs/epoch-12.jsonl

The harness calls ``load()`` once, then ``match(path)`` for every clip. If
``match`` raises, the clip is recorded as an error and the run carries on.
"""

from __future__ import annotations

import os
from pathlib import Path

from describeat_match_eval.matchers import Candidate, MatchResponse

#: Mirrors the engine's ``confidence_check_value``: at or above this, the
#: app would sync automatically. Tune it with the threshold sweep.
ACCEPT_THRESHOLD = float(os.environ.get("MODEL_ACCEPT_THRESHOLD", "0.85"))


class ModelMatcher:
    def __init__(self, checkpoint: str, index_dir: str | None) -> None:
        self.name = f"model:{Path(checkpoint).name}"
        # Fill in: load the model and the fingerprint index of the catalogue.
        self.model = None
        self.index = None

    def match(self, audio_path: Path) -> MatchResponse:
        # Fill in: decode the clip, embed it, search the index. Produce a list of
        # (title_id, offset_seconds, confidence), best first.
        ranked: list[tuple[str, float, float]] = []

        candidates = [Candidate(title, offset, confidence) for title, offset, confidence in ranked[:5]]
        if candidates and candidates[0].confidence >= ACCEPT_THRESHOLD:
            return MatchResponse(accepted=candidates[0], suggestions=tuple(candidates[1:]))
        return MatchResponse(suggestions=tuple(candidates))


def load() -> ModelMatcher:
    checkpoint = os.environ.get("MODEL_CHECKPOINT")
    if not checkpoint:
        raise RuntimeError("Set MODEL_CHECKPOINT to the checkpoint to evaluate.")
    return ModelMatcher(checkpoint, os.environ.get("MODEL_INDEX_DIR"))
