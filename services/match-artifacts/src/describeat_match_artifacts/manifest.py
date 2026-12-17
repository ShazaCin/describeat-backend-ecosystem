"""What is published, and under which names.

The matcher needs three artefacts: the checkpoint, the catalogue index
and the catalogue file. They belong together. An index that is newer
than the catalogue file describes titles the app cannot resolve, so a
deployment that fetched the two at different moments would be broken
in a way nothing reports.

The naming here is what stops that. Each artefact is published under a
key derived from its own contents, so publishing the same catalogue
twice does not write two copies. A small manifest names the current
set, and it is written **last**: it is the pointer that says "these
three go together", so a fetcher that reads it always gets a matched
set.

Without this, a fetcher could take the index from one publish and the
catalogue file from another, and get a pair that does not agree.

The version is not the point of the manifest. It is a cheap way for a
fetcher to tell whether anything changed without downloading anything,
which matters because the index is large.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The key the manifest itself is published under.
CURRENT_KEY = "current.json"

#: The prefix each artefact is published under.
MODEL_PREFIX = "model"
INDEX_PREFIX = "index"
CATALOGUE_PREFIX = "catalogue"

#: How much of each digest is kept. Enough that a collision is not a
#: thing anyone will meet, short enough to read in a log line.
DIGEST_LENGTH = 16


class ManifestError(Exception):
    """Something wrong with a manifest."""


def file_digest(path: Path | str) -> str:
    """The digest of a file's contents.

    Read in chunks, because the index is large and reading it whole to
    compute a digest would cost the memory it is meant to avoid.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()[:DIGEST_LENGTH]


@dataclass(frozen=True)
class Manifest:
    """The three artefacts a deployment needs, and the keys they are at."""

    #: A digest of all three. Changes when any of them changes.
    version: str

    #: The key the checkpoint is published under.
    model: str

    #: The key the catalogue index is published under.
    index: str

    #: The key the catalogue file is published under.
    catalogue: str

    def as_dict(self) -> dict[str, str]:
        """The manifest as it is written to storage."""
        return {
            "version": self.version,
            "model": self.model,
            "index": self.index,
            "catalogue": self.catalogue,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Manifest:
        """Read a manifest back.

        Raises:
            ManifestError: If the manifest is missing a key or is not
                an object.
        """
        if not isinstance(payload, dict):
            raise ManifestError("The manifest is not an object.")

        missing = [
            field
            for field in ("version", "model", "index", "catalogue")
            if not payload.get(field)
        ]
        if missing:
            raise ManifestError(
                "The manifest is missing " + ", ".join(missing) + "."
            )

        return cls(
            version=str(payload["version"]),
            model=str(payload["model"]),
            index=str(payload["index"]),
            catalogue=str(payload["catalogue"]),
        )

    @classmethod
    def from_json(cls, text: str) -> Manifest:
        """Read a manifest from its JSON text."""
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ManifestError(f"The manifest is not valid JSON: {exc}") from exc
        return cls.from_dict(payload)


def build_manifest(
    model: Path | str,
    index: Path | str,
    catalogue: Path | str,
) -> Manifest:
    """Build the manifest for three artefacts on disk.

    Each artefact is named after its own contents, so an artefact that
    has not changed keeps its key and is not written again.

    The version is a digest of all three digests, so it changes when
    any of them does and nothing else.
    """
    model_digest = file_digest(model)
    index_digest = file_digest(index)
    catalogue_digest = file_digest(catalogue)

    version = hashlib.sha256(
        f"{model_digest}:{index_digest}:{catalogue_digest}".encode("utf-8")
    ).hexdigest()[:DIGEST_LENGTH]

    return Manifest(
        version=version,
        model=f"{MODEL_PREFIX}/{model_digest}.pt",
        index=f"{INDEX_PREFIX}/{index_digest}.pt",
        catalogue=f"{CATALOGUE_PREFIX}/{catalogue_digest}.json",
    )
