"""The embedding model, and the loss that teaches it to ignore noise.

This is deliberately **not** a classifier. Classifying a clip into one of
thousands of titles does not work, and the evidence is in issue 44 of the
app repository: a spectrogram classifier that reaches 59 percent on ten
broad classes falls to 14 percent on fifty, and the trend is against us as
the catalogue grows. Matching is a retrieval problem.

So the model is an encoder. It maps a patch of log-mel spectrogram to a
vector, and two patches of the same audio embed close together even when
one of them has been through a phone microphone and a busy kitchen. A
catalogue is then indexed once, and matching is a similarity search
against that index. The catalogue can grow to any size without the model
being retrained.

The training signal is a contrastive one, built around the same idea:

* the **anchor** is a patch of degraded audio,
* the **positive** is the same patch of the clean reference, at the same
  position,
* the **negatives** are the clean patches of other titles in the batch.

So the model is taught that noise is not part of the identity of a moment
in a programme, while the content around it is.

The architecture is a small convolutional network over the log-mel
spectrogram, deliberately small: it has to run on a laptop, and it has to
be quick enough to train on a machine that is not a datacentre.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn as nn
import torch.nn.functional as F

from .audio import N_MELS, PATCH_FRAMES


@dataclass(frozen=True)
class ModelConfig:
    """The shape of the encoder."""

    n_mels: int = N_MELS
    frames: int = PATCH_FRAMES
    embedding_dim: int = 128
    channels: tuple[int, ...] = (32, 64, 128)
    dropout: float = 0.1


class PatchEncoder(nn.Module):
    """Turns a batch of spectrogram patches into normalised embeddings."""

    def __init__(self, config: ModelConfig | None = None) -> None:
        super().__init__()
        self.config = config or ModelConfig()

        layers: list[nn.Module] = []
        in_channels = 1
        for out_channels in self.config.channels:
            layers += [
                nn.Conv2d(in_channels, out_channels, kernel_size=3, padding=1),
                nn.BatchNorm2d(out_channels),
                nn.ReLU(inplace=True),
                nn.Conv2d(out_channels, out_channels, kernel_size=3, padding=1),
                nn.BatchNorm2d(out_channels),
                nn.ReLU(inplace=True),
                nn.MaxPool2d(2),
            ]
            in_channels = out_channels
        self.features = nn.Sequential(*layers)

        self.pool = nn.AdaptiveAvgPool2d(1)
        self.project = nn.Linear(self.config.channels[-1], self.config.embedding_dim)
        self.dropout = nn.Dropout(self.config.dropout)

    def forward(self, patches: torch.Tensor) -> torch.Tensor:
        """Embed a batch of patches.

        ``patches`` is ``[batch, n_mels, frames]``, or a single patch of
        ``[n_mels, frames]``. The result is ``[batch, embedding_dim]``,
        L2-normalised so that a dot product is a cosine similarity.
        """
        if patches.dim() == 2:
            patches = patches.unsqueeze(0)
        if patches.dim() == 3:
            patches = patches.unsqueeze(1)

        hidden = self.features(patches)
        pooled = self.pool(hidden).flatten(1)
        projected = self.project(self.dropout(pooled))
        return F.normalize(projected, dim=-1)


def contrastive_loss(
    anchors: torch.Tensor,
    positives: torch.Tensor,
    *,
    temperature: float = 0.1,
) -> torch.Tensor:
    """InfoNCE loss over a batch of anchor and positive pairs.

    Every anchor is pulled towards its own positive and pushed away from
    every other positive in the batch. Because a batch can hold several
    patches from the same title at different positions, those count as
    negatives too, which is what teaches the model to tell one moment in a
    programme from another.
    """
    anchors = F.normalize(anchors, dim=-1)
    positives = F.normalize(positives, dim=-1)

    logits = anchors @ positives.transpose(0, 1) / temperature
    targets = torch.arange(anchors.shape[0], device=anchors.device)
    return F.cross_entropy(logits, targets)


def save_checkpoint(path, model: PatchEncoder, config: ModelConfig, extra: dict | None = None) -> None:
    """Write the model and its configuration to a file."""
    from pathlib import Path

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "state_dict": model.state_dict(),
        "config": {
            "n_mels": config.n_mels,
            "frames": config.frames,
            "embedding_dim": config.embedding_dim,
            "channels": list(config.channels),
            "dropout": config.dropout,
        },
    }
    if extra:
        payload.update(extra)
    torch.save(payload, path)


def load_checkpoint(path, device: torch.device | str = "cpu") -> tuple[PatchEncoder, dict]:
    """Read a model back, and hand back the metadata stored with it."""
    from pathlib import Path

    payload = torch.load(Path(path), map_location=device, weights_only=False)
    config = ModelConfig(
        n_mels=payload["config"]["n_mels"],
        frames=payload["config"]["frames"],
        embedding_dim=payload["config"]["embedding_dim"],
        channels=tuple(payload["config"]["channels"]),
        dropout=payload["config"]["dropout"],
    )
    model = PatchEncoder(config)
    model.load_state_dict(payload["state_dict"])
    model.to(device)
    model.eval()
    return model, payload
