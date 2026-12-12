"""The matcher: turn a recording into a title and a position.

This is where the trained model meets the contract the app already
speaks. The app sends a clip of what the listener's microphone picked
up, and expects back the title that is playing and the position in it,
in the shape ``/t2s/sync`` has always had.

The response is one of three things, and the app treats them differently:

* a **match**, when the confidence is at or above the cut-off. The app
  syncs to it automatically.
* **suggestions**, when nothing clears the cut-off but something is
  close. The app offers them to the listener.
* **nothing**, when the clip does not match the catalogue at all.

The cut-off is reported back as ``confidence_check_value`` so the app
and the operator agree on what it was.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from describeat_match_train import audio
from describeat_match_train.index import CatalogueIndex, match_clip_detailed
from describeat_match_train.model import load_checkpoint

from .catalogue import Catalogue

#: The confidence at or above which the app syncs automatically. This is
#: the value the app falls back to when the engine does not say, so
#: answering with a different one changes what the app does.
DEFAULT_CONFIDENCE_CHECK = 0.85


@dataclass(frozen=True)
class Match:
    """One answer: a title, a position in it, and how sure we are."""

    key: str
    title_id: str
    song_id: int
    offset_seconds: float
    confidence: float

    def as_payload(self) -> dict[str, Any]:
        """The shape the app parses out of a match."""
        return {
            "song_id": self.song_id,
            "song_name": self.title_id,
            "input_total_hashes": 0,
            "fingerprinted_hashes_in_db": 0,
            "hashes_matched_in_input": 0,
            "input_confidence": round(self.confidence, 4),
            "fingerprinted_confidence": round(self.confidence, 4),
            "offset": int(round(self.offset_seconds * 1000)),
            "offset_seconds": round(self.offset_seconds, 3),
            "file_sha1": None,
        }


class Matcher:
    """Answers sync requests from a trained model and a catalogue index."""

    def __init__(
        self,
        model: Any,
        index: CatalogueIndex,
        catalogue: Catalogue | None = None,
        *,
        device: str = "cpu",
        confidence_check: float = DEFAULT_CONFIDENCE_CHECK,
        max_suggestions: int = 5,
    ) -> None:
        self.model = model
        self.index = index
        self.catalogue = catalogue or Catalogue.empty()
        self.device = device
        self.confidence_check = confidence_check
        self.max_suggestions = max_suggestions

    # -- loading ---------------------------------------------------------

    @classmethod
    def from_paths(
        cls,
        model_path: Path | str,
        index_path: Path | str,
        catalogue_path: Path | str | None = None,
        *,
        device: str | None = None,
        confidence_check: float = DEFAULT_CONFIDENCE_CHECK,
    ) -> "Matcher":
        """Build a matcher from a checkpoint, an index and a catalogue."""
        import torch

        if device is None:
            device = "cuda" if torch.cuda.is_available() else "cpu"

        model, _ = load_checkpoint(model_path, device=device)
        index = CatalogueIndex.load(index_path, device=device)
        catalogue = (
            Catalogue.load(catalogue_path)
            if catalogue_path is not None
            else Catalogue.empty()
        )

        return cls(
            model,
            index,
            catalogue,
            device=device,
            confidence_check=confidence_check,
        )

    # -- matching --------------------------------------------------------

    def match_waveform(self, waveform: np.ndarray) -> list[tuple[str, float, float]]:
        """Rank the catalogue against a waveform.

        Returns ``(title_key, offset_seconds, confidence)`` best first.
        """
        if waveform.size == 0:
            return []

        mel = audio.log_mel(
            audio.to_tensor(waveform, device=self.device), device=self.device
        )
        patches = audio.patches_from_mel(
            mel, frames=audio.PATCH_FRAMES, stride=audio.PATCH_STRIDE
        )
        if patches.shape[1] == 0:
            return []

        import torch

        with torch.no_grad():
            ranked = match_clip_detailed(
                self.model, patches[0], self.index, device=self.device, top_k=self.max_suggestions
            )

        # The confidence is the model's own: the score of the alignment,
        # tempered by how far ahead of the field the match is.
        from describeat_match_train.matcher import score_to_confidence

        return [
            (key, offset, score_to_confidence(score, margin))
            for key, offset, score, margin in ranked
        ]

    def match_file(self, path: Path | str) -> list[tuple[str, float, float]]:
        """Rank the catalogue against an audio file."""
        return self.match_waveform(audio.load_wav(path))

    def match_bytes(self, payload: bytes, suffix: str = ".mp3") -> list[tuple[str, float, float]]:
        """Rank the catalogue against an encoded audio file in memory.

        The app sends the raw bytes of a recording, so they are written
        to a temporary file and read back the same way any other file
        would be.

        The file is closed before it is read. On Windows an open file is
        locked, and ffmpeg cannot open it while the handle is still held.
        """
        import os
        import tempfile

        handle, name = tempfile.mkstemp(suffix=suffix)
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(payload)
            return self.match_file(name)
        finally:
            try:
                os.unlink(name)
            except OSError:
                pass

    # -- the response ----------------------------------------------------

    def response_for(self, waveform: np.ndarray) -> dict[str, Any]:
        """The JSON body the app expects.

        A match at or above the cut-off is answered with ``match``. Below
        it, the best candidates are offered as ``closest_matches``, which
        is what the app shows the listener to choose from. Below both,
        the answer is a failure with a plain message.
        """
        ranked = self.match_waveform(waveform)

        candidates = []
        for key, offset, confidence in ranked:
            entry = self.catalogue.entry_for(key)
            candidates.append(
                Match(
                    key=key,
                    title_id=entry.title_id,
                    song_id=entry.song_id,
                    offset_seconds=offset,
                    confidence=confidence,
                )
            )

        if candidates and candidates[0].confidence >= self.confidence_check:
            return {
                "status": "SUCCESS",
                "message": {
                    "match": candidates[0].as_payload(),
                    "confidence_check_value": self.confidence_check,
                },
            }

        if candidates:
            return {
                "status": "SUCCESS",
                "message": {
                    "closest_matches": [
                        candidate.as_payload() for candidate in candidates
                    ],
                    "confidence_check_value": self.confidence_check,
                },
            }

        return {
            "status": "FAILED",
            "message": "No match found in the catalogue.",
        }


def sha1_of(payload: bytes) -> str:
    """The fingerprint of a request body, for logging."""
    return hashlib.sha1(payload).hexdigest()
