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
import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from describeat_match_train import audio
from describeat_match_train.index import CatalogueIndex, match_clip_detailed
from describeat_match_train.model import load_checkpoint

from .catalogue import Catalogue

LOGGER = logging.getLogger("describeat_match_service")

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
    """Answers sync requests from a trained model and a catalogue index.

    The index and the catalogue file can change while the service is
    running — that is what happens when the fingerprinter adds a title —
    so the matcher notices and reloads them. The model does not change:
    a checkpoint is fixed for the life of the service, and a new one
    means a new service.
    """

    def __init__(
        self,
        model: Any,
        index: CatalogueIndex,
        catalogue: Catalogue | None = None,
        *,
        device: str = "cpu",
        confidence_check: float = DEFAULT_CONFIDENCE_CHECK,
        max_suggestions: int = 5,
        index_path: Path | str | None = None,
        catalogue_path: Path | str | None = None,
    ) -> None:
        self.model = model
        self.index = index
        self.catalogue = catalogue or Catalogue.empty()
        self.device = device
        self.confidence_check = confidence_check
        self.max_suggestions = max_suggestions

        self._index_path = Path(index_path) if index_path else None
        self._catalogue_path = Path(catalogue_path) if catalogue_path else None

        # Guards the reload, so that only one thread reads the file at a
        # time and a request sees either the old index or the new one.
        self._reload_lock = threading.Lock()
        self._index_stamp = _file_stamp(self._index_path)
        self._catalogue_stamp = _file_stamp(self._catalogue_path)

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
            index_path=index_path,
            catalogue_path=catalogue_path,
        )

    # -- reloading -------------------------------------------------------

    def refresh_if_changed(self) -> bool:
        """Reload the index and the catalogue if their files have changed.

        Returns whether anything was reloaded.

        The check is a stat, not a load: the index is large, and reading
        it on every request would cost more than the matching does. The
        size and the modification time are enough to tell whether the
        file has been replaced.

        A failed reload leaves the service with what it already had. A
        corrupt file, an index from a different model, or a file caught
        mid-write must not stop the service answering: the matcher keeps
        serving with the index it has and says so in the log.
        """
        index_stamp = _file_stamp(self._index_path)
        catalogue_stamp = _file_stamp(self._catalogue_path)

        if index_stamp == self._index_stamp and catalogue_stamp == self._catalogue_stamp:
            return False

        with self._reload_lock:
            # Another thread may have reloaded while this one waited.
            index_stamp = _file_stamp(self._index_path)
            catalogue_stamp = _file_stamp(self._catalogue_path)
            if index_stamp == self._index_stamp and catalogue_stamp == self._catalogue_stamp:
                return False

            reloaded = False

            # The catalogue file is reloaded **before** the index, and
            # the order matters.
            #
            # The matcher answers with the title id from the catalogue
            # file. If the index were swapped in first there would be a
            # moment when the matcher knew a title that the catalogue
            # file did not describe yet, and it would answer with the
            # index key as the title id. The app looks a title up by its
            # title id, so it would find nothing and the sync would
            # land nowhere — silently, because nothing failed.
            #
            # Reloading the catalogue first keeps the invariant that
            # every title in the index can be resolved: the catalogue
            # file is written before the index, so the catalogue is
            # always at least as new as the index.
            if catalogue_stamp != self._catalogue_stamp:
                if self._reload_catalogue(catalogue_stamp):
                    reloaded = True

            if index_stamp != self._index_stamp:
                if self._reload_index(index_stamp):
                    reloaded = True

            return reloaded

    def _reload_index(self, stamp: tuple[int, float] | None) -> bool:
        """Read the index afresh and swap it in."""
        if self._index_path is None:
            return False
        try:
            index = CatalogueIndex.load(self._index_path, device=self.device)
        except Exception:
            LOGGER.exception(
                "The catalogue index at %s could not be read. "
                "The service is keeping the index it already has.",
                self._index_path,
            )
            return False

        if index.embedding_dim and index.embedding_dim != self._embedding_dim():
            LOGGER.error(
                "The catalogue index at %s has embeddings of %d dimensions, "
                "but this model produces %d. The index was not loaded, and "
                "the service is keeping the index it already has.",
                self._index_path,
                index.embedding_dim,
                self._embedding_dim(),
            )
            return False

        # The whole index is built before the reference is swapped, so a
        # request either sees the old index or the new one.
        self.index = index
        self._index_stamp = stamp
        LOGGER.info(
            "Reloaded the catalogue index: %d title(s), %d patch(es).",
            len(index.titles),
            sum(title.patch_count for title in index.titles),
        )
        return True

    def _reload_catalogue(self, stamp: tuple[int, float] | None) -> bool:
        """Read the catalogue file afresh and swap it in."""
        if self._catalogue_path is None:
            return False
        try:
            catalogue = Catalogue.load(self._catalogue_path)
        except Exception:
            LOGGER.exception(
                "The catalogue file at %s could not be read. "
                "The service is keeping the catalogue it already has.",
                self._catalogue_path,
            )
            return False

        self.catalogue = catalogue
        self._catalogue_stamp = stamp
        LOGGER.info(
            "Reloaded the catalogue file: %d title(s).", len(catalogue)
        )
        return True

    def _embedding_dim(self) -> int:
        """The dimension the model's embeddings have.

        Read from the index rather than from the model, because the
        model's output width is not something the matcher can ask for
        without running it. The index says what it holds.
        """
        for title in self.index.titles:
            embeddings = title.embeddings
            if embeddings.dim() >= 2 and embeddings.shape[0]:
                return int(embeddings.shape[1])
        return 0

    # -- matching --------------------------------------------------------

    def health(self) -> tuple[bool, dict[str, Any]]:
        """Whether the service can answer a sync request, and why.

        A load balancer asks this before it sends any work. The
        answer has to be about the service's ability to do its job,
        not about whether the process is alive: a process running with
        no index, or with a model that failed to load, is alive and
        useless.

        The check is cheap on purpose. It reads what is already in
        memory rather than loading anything, because a health check
        that loads the model would cost a GPU second on every probe.
        """
        details: dict[str, Any] = {
            "device": self.device,
            "titles": len(self.index.titles),
            "patches": sum(title.patch_count for title in self.index.titles),
            "confidence_check": self.confidence_check,
        }

        problems: list[str] = []
        if self.model is None:
            problems.append("The model is not loaded.")
        if not self.index.titles:
            problems.append("The catalogue index holds no titles.")
        if self.index.embedding_dim and self.model is not None:
            expected = getattr(
                getattr(self.model, "config", None), "embedding_dim", None
            )
            if expected and expected != self.index.embedding_dim:
                problems.append(
                    "The model and the index were built by different "
                    "checkpoints and cannot be used together."
                )

        details["problems"] = problems
        return not problems, details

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
        # The catalogue may have changed since the last request — that is
        # what happens when the fingerprinter adds a title — so it is
        # refreshed before the clip is matched against it.
        self.refresh_if_changed()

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


def _file_stamp(path: Path | str | None) -> tuple[int, float] | None:
    """A cheap fingerprint of a file: its size and when it changed.

    ``None`` means the file is not there, which is itself a change worth
    noticing — a file that has gone away is not the same as a file that
    was never there.

    The modification time is compared as a float because on some
    filesystems it has more precision than a whole second, and two
    changes in the same second would otherwise look like one.
    """
    if path is None:
        return None
    try:
        info = Path(path).stat()
    except OSError:
        return None
    return info.st_size, info.st_mtime
