"""The catalogue: reference audio, and the training pairs made from it.

A title in the catalogue is a piece of reference audio. The matcher is
given ten seconds of that title, damaged by a phone and a room, and has to
say which title it is and where in it the recording started.

So training needs two things from each title:

* the **clean** audio, which is what the catalogue will be indexed from,
* **damaged** copies of it, which is what the matcher will be given.

Both come from the same place. A patch of damaged audio is the anchor, the
clean patch at the same position is the positive, and the clean patches of
the other titles in the batch are the negatives.

One detail matters more than it looks. The negatives have to include other
patches of the *same* title. If they never did, the model would learn to
recognise a title but not a position within it, and every match would come
back at the wrong offset. The batch sampler below makes sure each title
appears more than once, at different positions, so those negatives are
always present.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import torch

from . import audio
from .degrade import DEGRADATIONS, apply_random_degradation

#: How long one training patch is, in seconds.
PATCH_SECONDS = audio.PATCH_FRAMES * audio.HOP / audio.SAMPLE_RATE


@dataclass(frozen=True)
class Title:
    """One title in the catalogue."""

    title_id: str
    path: Path
    duration_seconds: float


class Catalogue:
    """A set of reference audio, held in memory.

    The reference audio for a title is read once and kept as float32
    samples. A few hours of it is a couple of gigabytes, which is fine on
    a machine with room to spare, and it keeps the training loop from
    waiting on the disk.

    Reading a title costs about half a second, which is far too slow to
    do inside a training step. :meth:`preload` reads them all up front,
    so the cost is paid once.
    """

    def __init__(self, titles: list[Title]) -> None:
        if not titles:
            raise ValueError("A catalogue needs at least one title.")
        self.titles = titles
        self._waveforms: dict[str, np.ndarray] = {}

    @classmethod
    def from_directory(cls, root: Path | str, pattern: str = "*.wav") -> "Catalogue":
        """Build a catalogue from a folder of WAV files, one per title.

        The file name is the title id, without the extension.
        """
        root = Path(root)
        titles = []
        for path in sorted(root.glob(pattern)):
            title_id = path.stem
            duration = _duration_of(path)
            titles.append(Title(title_id, path, duration))
        return cls(titles)

    def preload(self, progress=None) -> None:
        """Read every title's audio, so no training step has to wait for it."""
        for index, title in enumerate(self.titles, start=1):
            if title.title_id not in self._waveforms:
                self._waveforms[title.title_id] = audio.load_wav(title.path)
            if progress:
                progress(index, len(self.titles), title.title_id)

    def waveform(self, title_id: str) -> np.ndarray:
        """The reference audio of a title, as float32 samples."""
        if title_id not in self._waveforms:
            title = self.title_of(title_id)
            self._waveforms[title_id] = audio.load_wav(title.path)
        return self._waveforms[title_id]

    def title_of(self, title_id: str) -> Title:
        for title in self.titles:
            if title.title_id == title_id:
                return title
        raise KeyError(f"No title {title_id!r} in the catalogue.")

    def total_seconds(self) -> float:
        return sum(title.duration_seconds for title in self.titles)


def _duration_of(path: Path) -> float:
    try:
        import soundfile as sf

        info = sf.info(str(path))
        return float(info.duration)
    except Exception:
        return 0.0


class BatchSampler:
    """Draws batches of anchor and positive pairs from a catalogue.

    Each item in a batch is a position in a title. The same title appears
    at several positions in one batch, so the model always has to
    distinguish one moment of a title from another, not just one title from
    another.

    That repetition is not a detail. A batch drawn from many different
    titles teaches the model to recognise *which title* is playing, and
    nothing else: every other item in the batch is a different title, so
    being able to tell titles apart is enough to get the loss down. The
    model then finds the right title and the wrong position, every time.

    So a batch is built from a handful of titles, each sampled at several
    positions. The number of positions per title is the parameter that
    decides how hard the batch is.
    """

    def __init__(
        self,
        catalogue: Catalogue,
        *,
        patch_seconds: float = PATCH_SECONDS,
        titles_per_batch: int = 8,
        seed: int = 0,
    ) -> None:
        self.catalogue = catalogue
        self.patch_seconds = patch_seconds
        self.titles_per_batch = max(2, titles_per_batch)
        self.random = np.random.default_rng(seed)

    def sample(self, batch_size: int) -> tuple[list[str], list[float]]:
        """Pick the titles and positions for one batch.

        Returns a list of title ids and a list of start offsets in seconds.
        """
        usable = [
            title
            for title in self.catalogue.titles
            if title.duration_seconds > self.patch_seconds + 0.5
        ]
        if not usable:
            raise ValueError("No title is long enough to cut a patch from.")

        # A few titles, each sampled at several positions, so that the
        # batch always contains same-title negatives.
        chosen = self.random.permutation(len(usable))[: self.titles_per_batch]
        group = [usable[index] for index in chosen]

        per_title = max(1, batch_size // len(group))
        titles: list[str] = []
        offsets: list[float] = []

        for title in group:
            for _ in range(per_title):
                titles.append(title.title_id)
                offsets.append(self._random_offset(title))

        # Fill any remainder, so the batch is the size that was asked for.
        while len(titles) < batch_size:
            title = usable[int(self.random.integers(0, len(usable)))]
            titles.append(title.title_id)
            offsets.append(self._random_offset(title))

        return titles[:batch_size], offsets[:batch_size]

    def _random_offset(self, title: Title) -> float:
        latest = max(0.0, title.duration_seconds - self.patch_seconds)
        return float(self.random.uniform(0.0, latest))


def build_batch(
    catalogue: Catalogue,
    sampler: BatchSampler,
    batch_size: int,
    *,
    device: torch.device | str,
    generator: torch.Generator,
    degradations=DEGRADATIONS,
    weights: tuple[float, ...] | None = None,
) -> tuple[torch.Tensor, torch.Tensor, list[str]]:
    """Build one batch of anchors and positives.

    The anchors are damaged. The positives are the clean audio at the same
    position.
    """
    titles, offsets = sampler.sample(batch_size)

    windows = np.stack(
        [
            catalogue.waveform(title)[
                int(offset * audio.SAMPLE_RATE) : int(offset * audio.SAMPLE_RATE)
                + int(PATCH_SECONDS * audio.SAMPLE_RATE)
            ]
            for title, offset in zip(titles, offsets)
        ]
    ).astype(np.float32)

    clean = torch.from_numpy(windows).to(device=device)
    damaged, names = apply_random_degradation(
        clean, generator=generator, degradations=degradations, weights=weights
    )

    clean_mel = audio.log_mel(clean, device=device)
    damaged_mel = audio.log_mel(damaged, device=device)

    # Take the patch at the start of each window.
    frames = min(clean_mel.shape[-1], audio.PATCH_FRAMES)
    clean_patches = clean_mel[:, :, :frames]
    damaged_patches = damaged_mel[:, :, :frames]

    return damaged_patches, clean_patches, names
