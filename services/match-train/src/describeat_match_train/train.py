"""Training the encoder against realistic noise.

The loop is deliberately simple, because the interesting part is the data,
not the optimiser.

Each step takes a batch of positions in the catalogue, damages the audio
the way a living room does, and asks the model to pull the damaged patch
towards the clean patch from the same position, while pushing it away from
the other patches in the batch.

Validation is the part that matters, because a contrastive loss going
down does not mean the model matches better. The validation pass asks the
question the harness will ask: given a damaged clip, does the best
alignment land on the right title, and on the right position within it?

A checkpoint is kept whenever validation improves, so the thing that ends
up on disk is the one that matches best, not the one that happened to be
saved last.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import torch

from . import audio
from .catalogue import BatchSampler, Catalogue, build_batch
from .degrade import DEGRADATIONS
from .index import CatalogueIndex, build_index, match_clip
from .model import ModelConfig, PatchEncoder, contrastive_loss, save_checkpoint


@dataclass
class TrainingConfig:
    """Everything the training loop needs to know."""

    steps: int = 2000
    batch_size: int = 32
    learning_rate: float = 1e-3
    weight_decay: float = 1e-4
    temperature: float = 0.1
    seed: int = 0
    device: str = "cuda"
    log_every: int = 50
    validation_every: int = 250
    #: How many degraded clips the validation pass uses.
    validation_clips: int = 64
    #: How many titles a training batch is drawn from. Every title in a
    #: batch is sampled at several positions, so the batch always holds
    #: same-title negatives. Too many titles and the model learns to
    #: recognise titles but not positions within them.
    titles_per_batch: int = 8


@dataclass
class ValidationResult:
    """How the model did on held-out, damaged audio."""

    title_accuracy: float
    offset_accuracy: float
    mean_score: float
    per_degradation: dict[str, float] = field(default_factory=dict)

    def describe(self) -> str:
        lines = [
            f"Title correct: {self.title_accuracy * 100:.1f} percent.",
            f"Title and position both correct: {self.offset_accuracy * 100:.1f} percent.",
            f"Mean alignment score: {self.mean_score:.3f}.",
        ]
        if self.per_degradation:
            lines.append("Title correct, by damage:")
            for name, value in sorted(self.per_degradation.items()):
                lines.append(f"  {name}: {value * 100:.1f} percent.")
        return "\n".join(lines)


def _degrade_clip(
    waveform: np.ndarray,
    degradation,
    generator: torch.Generator,
    device: torch.device,
) -> np.ndarray:
    """Damage one clip the way the training loop does."""
    from .degrade import apply_degradation

    tensor = torch.from_numpy(waveform.astype(np.float32)).unsqueeze(0).to(device)
    damaged = apply_degradation(tensor, degradation, generator=generator)
    return damaged[0].cpu().numpy()


def validate(
    model: PatchEncoder,
    catalogue: Catalogue,
    *,
    device: torch.device,
    generator: torch.Generator,
    clips: int = 64,
    offset_tolerance: float = 1.0,
) -> ValidationResult:
    """Score the model on damaged clips it has not been trained on.

    Each clip is a piece of the catalogue, damaged, and cut to the ten
    seconds the app records. The model then has to find the title and the
    position within it.

    The index is built here, with the model as it is right now, because
    the index *is* the model applied to the catalogue: an index built with
    an older checkpoint would score the new one against embeddings it has
    never seen.
    """
    model.eval()
    index = build_index(
        {title.title_id: title.path for title in catalogue.titles},
        model,
        device=device,
    )

    titles_correct = 0
    offsets_correct = 0
    scores: list[float] = []
    per_degradation: dict[str, list[bool]] = {}

    clip_seconds = 10.0
    clip_samples = int(clip_seconds * audio.SAMPLE_RATE)
    random = np.random.default_rng(20251210)

    with torch.no_grad():
        for _ in range(clips):
            title_id = catalogue.titles[int(random.integers(0, len(catalogue.titles)))].title_id
            waveform = catalogue.waveform(title_id)
            if len(waveform) < clip_samples + audio.PATCH_STRIDE:
                continue

            offset = float(random.uniform(0, len(waveform) - clip_samples)) / audio.SAMPLE_RATE
            clean_clip = waveform[int(offset * audio.SAMPLE_RATE) : int(offset * audio.SAMPLE_RATE) + clip_samples]

            degradation = DEGRADATIONS[int(random.integers(0, len(DEGRADATIONS)))]
            damaged_clip = _degrade_clip(clean_clip, degradation, generator, device)

            mel = audio.log_mel(audio.to_tensor(damaged_clip, device=device), device=device)
            patches = audio.patches_from_mel(mel, frames=audio.PATCH_FRAMES, stride=audio.PATCH_STRIDE)
            if patches.shape[1] == 0:
                continue

            ranked = match_clip(model, patches[0], index, device=device, top_k=5)
            if not ranked:
                continue

            best_title, best_offset, best_score = ranked[0]
            scores.append(best_score)

            title_ok = best_title == title_id
            titles_correct += int(title_ok)
            offset_ok = title_ok and abs(best_offset - offset) <= offset_tolerance
            offsets_correct += int(offset_ok)

            per_degradation.setdefault(degradation.name, []).append(title_ok)

    total = len(scores)
    if total == 0:
        return ValidationResult(0.0, 0.0, 0.0, {})

    return ValidationResult(
        title_accuracy=titles_correct / total,
        offset_accuracy=offsets_correct / total,
        mean_score=float(np.mean(scores)),
        per_degradation={name: float(np.mean(flags)) for name, flags in per_degradation.items()},
    )


def train(
    catalogue: Catalogue,
    config: TrainingConfig,
    *,
    output_path: Path | str,
    validation_catalogue: Catalogue | None = None,
    progress=None,
) -> Path:
    """Train the encoder and write the best checkpoint to ``output_path``.

    ``validation_catalogue`` is the held-out set of titles. When it is
    given, the model is validated as it trains and the best checkpoint is
    kept, so the file that ends up on disk is the one that matches best.
    """
    device = torch.device(config.device if torch.cuda.is_available() else "cpu")
    torch.manual_seed(config.seed)

    if progress:
        progress(0, config.steps, 0.0, 0.0, phase="preloading the catalogue")
    catalogue.preload()

    model_config = ModelConfig()
    model = PatchEncoder(model_config).to(device)
    optimiser = torch.optim.AdamW(
        model.parameters(), lr=config.learning_rate, weight_decay=config.weight_decay
    )
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
        optimiser, T_max=max(1, config.steps)
    )

    generator = torch.Generator(device=device)
    generator.manual_seed(config.seed)

    sampler = BatchSampler(catalogue, seed=config.seed, titles_per_batch=config.titles_per_batch)

    best_score = -1.0
    output_path = Path(output_path)
    started = time.perf_counter()

    for step in range(1, config.steps + 1):
        model.train()
        anchors, positives, _ = build_batch(
            catalogue, sampler, config.batch_size, device=device, generator=generator
        )

        anchor_embeddings = model(anchors)
        positive_embeddings = model(positives)
        loss = contrastive_loss(
            anchor_embeddings, positive_embeddings, temperature=config.temperature
        )

        optimiser.zero_grad(set_to_none=True)
        loss.backward()
        torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        optimiser.step()
        scheduler.step()

        if progress and (step % config.log_every == 0 or step == 1):
            elapsed = time.perf_counter() - started
            progress(step, config.steps, float(loss), elapsed)

        if validation_catalogue is not None:
            if step % config.validation_every == 0 or step == config.steps:
                result = validate(
                    model,
                    validation_catalogue,
                    device=device,
                    generator=generator,
                    clips=config.validation_clips,
                )
                if result.offset_accuracy > best_score:
                    best_score = result.offset_accuracy
                    save_checkpoint(
                        output_path,
                        model,
                        model_config,
                        {
                            "step": step,
                            "validation": {
                                "title_accuracy": result.title_accuracy,
                                "offset_accuracy": result.offset_accuracy,
                                "mean_score": result.mean_score,
                            },
                        },
                    )
                    if progress:
                        progress(step, config.steps, float(loss), 0.0, validation=result)

    if validation_catalogue is None:
        save_checkpoint(output_path, model, model_config, {"step": config.steps})

    return output_path
