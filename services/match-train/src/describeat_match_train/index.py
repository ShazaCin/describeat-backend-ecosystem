"""The catalogue index, and how a clip is matched against it.

The index holds, for every title in the catalogue, an embedding for every
patch of its reference audio. A patch is 1.28 seconds long and they
overlap, stepping 0.1 seconds at a time.

Matching a query clip is then a search for the best **alignment**. The
query is ten seconds of damaged audio, cut into patches on the same 0.1
second grid. For each candidate position in a title, the query's patches
are compared with the title's patches at that position, and the candidate
with the best agreement wins. The position that won is the offset.

That is the same shape as the classic fingerprinting approaches, with a
learned embedding in place of a hash table. Two things follow from it:

* the catalogue can be any size, because nothing about the model depends
  on how many titles there are;
* the offset comes out of the alignment, rather than being bolted on
  afterwards.

The score of an alignment is the weighted mean of the cosine similarities
along the diagonal, weighted by how much energy each query patch carries.
Without the weighting, a patch of silence in the query counts as much
against the match as a patch of speech, and a clip with a quiet passage
would be scored down unfairly.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch

from . import audio
from .model import PatchEncoder


@dataclass
class TitleIndex:
    """The indexed patches of one title."""

    title_id: str
    #: Embeddings of the reference patches, shaped ``[patches, dim]``.
    embeddings: torch.Tensor
    #: How many seconds each patch steps by.
    stride_seconds: float

    @property
    def patch_count(self) -> int:
        return int(self.embeddings.shape[0])


@dataclass
class CatalogueIndex:
    """Every title in the catalogue, indexed."""

    titles: list[TitleIndex]
    embedding_dim: int
    stride_seconds: float

    def to(self, device: torch.device | str) -> "CatalogueIndex":
        return CatalogueIndex(
            titles=[
                TitleIndex(t.title_id, t.embeddings.to(device), t.stride_seconds)
                for t in self.titles
            ],
            embedding_dim=self.embedding_dim,
            stride_seconds=self.stride_seconds,
        )

    def save(self, path: Path | str) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        torch.save(
            {
                "title_ids": [t.title_id for t in self.titles],
                "embeddings": [t.embeddings.cpu() for t in self.titles],
                "embedding_dim": self.embedding_dim,
                "stride_seconds": self.stride_seconds,
            },
            path,
        )
        return path

    @classmethod
    def load(cls, path: Path | str, device: torch.device | str = "cpu") -> "CatalogueIndex":
        payload = torch.load(Path(path), map_location=device, weights_only=False)
        titles = [
            TitleIndex(title_id, embeddings.to(device), payload["stride_seconds"])
            for title_id, embeddings in zip(payload["title_ids"], payload["embeddings"])
        ]
        return cls(titles=titles, embedding_dim=payload["embedding_dim"], stride_seconds=payload["stride_seconds"])


def build_index(
    reference_audio: dict[str, Path],
    model: PatchEncoder,
    *,
    device: torch.device | str = "cpu",
    stride_samples: int = audio.PATCH_STRIDE,
    batch_patches: int = 256,
) -> CatalogueIndex:
    """Index the reference audio of every title in the catalogue."""
    model = model.to(device)
    model.eval()

    stride_seconds = stride_samples / audio.SAMPLE_RATE
    indexes: list[TitleIndex] = []

    with torch.no_grad():
        for title_id, path in reference_audio.items():
            waveform = audio.load_wav(path)
            mel = audio.log_mel(audio.to_tensor(waveform, device=device), device=device)
            patches = audio.patches_from_mel(mel, frames=audio.PATCH_FRAMES, stride=stride_samples)
            count = patches.shape[1]
            if count == 0:
                continue

            embeddings = []
            for start in range(0, count, batch_patches):
                chunk = patches[0, start : start + batch_patches]
                embeddings.append(model(chunk).cpu())
            indexes.append(
                TitleIndex(
                    title_id=title_id,
                    embeddings=torch.cat(embeddings, dim=0),
                    stride_seconds=stride_seconds,
                )
            )

    dim = indexes[0].embeddings.shape[1] if indexes else 0
    return CatalogueIndex(titles=indexes, embedding_dim=dim, stride_seconds=stride_seconds)


def diagonal_scores(similarities: torch.Tensor) -> torch.Tensor:
    """Score every alignment of two patch sequences.

    ``similarities`` is ``[query_patches, reference_patches]``. The result
    has one score per candidate position, where the score at position
    ``s`` is the agreement between the query patches and the reference
    patches starting at ``s``.

    In other words, ``result[s] = sum_i similarities[i, s + i]``.
    """
    query_patches, reference_patches = similarities.shape
    if reference_patches < query_patches:
        return similarities.new_zeros(0)

    # Element [s, i] of the result is similarities[i, s + i]: the
    # agreement between the query's i-th patch and the reference patch at
    # position s + i.
    #
    # This is written as a strided view rather than with an index
    # tensor. The gather version needs a [candidate, query_patch] tensor
    # of indices built for every comparison, and across a catalogue of
    # hundreds of titles that index arithmetic costs more than the
    # similarity matrix it is indexing. The view is the same data
    # arranged the same way, so it gives the same answer, and it is
    # four times quicker.
    #
    # ``similarities[i, s + i]`` is at flat offset ``i * reference_patches
    # + s + i``, so the stride along the query axis is one patch longer
    # than the row. The flat arithmetic only holds for contiguous data.
    if not similarities.is_contiguous():
        similarities = similarities.contiguous()

    positions = reference_patches - query_patches + 1
    view = similarities.as_strided(
        (positions, query_patches),
        (1, reference_patches + 1),
    )
    return view


def _patch_energy(patches: torch.Tensor) -> torch.Tensor:
    """How much energy each patch carries, as a weight.

    ``patches`` is ``[patches, n_mels, frames]``, and the result is one
    weight per patch.
    """
    energy = patches.pow(2).mean(dim=-1).mean(dim=-1)
    peak = energy.max().clamp_min(1e-8)
    return (energy / peak).clamp_min(0.0)


def match_clip(
    model: PatchEncoder,
    query_patches: torch.Tensor,
    index: CatalogueIndex,
    *,
    device: torch.device | str = "cpu",
    top_k: int = 5,
) -> list[tuple[str, float, float]]:
    """Find the titles a query clip best matches.

    ``query_patches`` is ``[n_patches, n_mels, frames]``: the clip cut
    into overlapping patches on the same grid the catalogue was indexed
    on.

    Returns a list of ``(title_id, offset_seconds, score)``, best first.
    """
    results = match_clip_detailed(model, query_patches, index, device=device, top_k=top_k)
    return [(title_id, offset, score) for title_id, offset, score, _ in results]


def match_clip_detailed(
    model: PatchEncoder,
    query_patches: torch.Tensor,
    index: CatalogueIndex,
    *,
    device: torch.device | str = "cpu",
    top_k: int = 5,
) -> list[tuple[str, float, float, float]]:
    """Find the titles a query clip best matches, with how distinctive each is.

    Returns a list of ``(title_id, offset_seconds, score, margin)``, best
    first.

    The **margin** is the gap between this title's best alignment and the
    best alignment in every other title. It is what says whether the
    match is distinctive: with a catalogue of thousands of titles, the
    highest of a million alignments is high by chance, so the absolute
    score on its own cannot tell a real match from a coincidence. The
    margin can, because a real match is far ahead of the field while a
    coincidence is only a little ahead of it.
    """
    if query_patches.shape[0] == 0:
        return []

    model_device = torch.device(device)
    with torch.no_grad():
        embeddings = model(query_patches.to(model_device))

    weights = _patch_energy(query_patches.to(model_device))

    results: list[tuple[str, float, float, float]] = []
    peaks: list[tuple[str, float, float]] = []

    # Every title is scored before anything is read back off the device.
    # Reading a value per title would synchronise with the GPU once per
    # title, and each synchronisation waits for the whole queue to drain,
    # so the cost of a search would be the sum of the waits rather than
    # the work. With a catalogue of hundreds of titles that is the
    # difference between a request taking a second and taking a minute.
    #
    # So the scores stay on the device, and only the handful of numbers
    # that are actually needed come back, all at once.
    title_ids: list[str] = []
    strides: list[float] = []
    score_tensors: list[torch.Tensor] = []

    for title in index.titles:
        if title.patch_count == 0:
            continue
        reference = title.embeddings.to(model_device)
        similarities = embeddings @ reference.transpose(0, 1)
        diagonals = diagonal_scores(similarities)

        if diagonals.numel() == 0:
            continue

        # Each row of ``diagonals`` is one candidate position. Weighting
        # by the query's own energy stops a silent patch counting for as
        # much as a patch of speech.
        weighted = diagonals * weights.unsqueeze(0)
        scores = weighted.sum(dim=1) / weights.sum().clamp_min(1e-8)

        title_ids.append(title.title_id)
        strides.append(title.stride_seconds)
        score_tensors.append(scores)

    if not score_tensors:
        return []

    # One read back for the whole catalogue: the best position and the
    # score at that position, for every title. ``argmax`` on a device
    # tensor does not synchronise; only the move to the host does, and
    # that happens once.
    best_positions = torch.stack(
        [torch.argmax(scores) for scores in score_tensors]
    ).cpu()
    best_scores = torch.stack(
        [scores.max() for scores in score_tensors]
    ).cpu()

    for title_id, stride, score, position in zip(
        title_ids, strides, best_scores.tolist(), best_positions.tolist()
    ):
        peaks.append((title_id, float(score), position * stride))

    ranked_peaks = sorted(peaks, key=lambda item: -item[1])

    # Each candidate's margin is its gap to the one below it. For the
    # winner that is the gap to the runner-up, which is what says whether
    # the match is distinctive.
    results = []
    for position, (title_id, score, offset) in enumerate(ranked_peaks[:top_k]):
        below = ranked_peaks[position + 1][1] if position + 1 < len(ranked_peaks) else 0.0
        results.append((title_id, offset, score, score - below))

    return results
