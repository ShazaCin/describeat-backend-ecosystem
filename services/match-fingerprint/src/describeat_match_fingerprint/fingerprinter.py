"""Fingerprint one title and add it to the catalogue index.

The catalogue index is what a sync request is searched against. Today it
is built by hand: point ``describeat-match-train index`` at a folder of
reference audio and it embeds every title in it, which is fine for a
catalogue that is finished and useless for one that is growing.

This module is the other way round. It takes the reference audio of a
**single** title, embeds it with the same checkpoint, and adds it to the
index that already exists. The titles that were there are not touched,
and they are not re-embedded: the whole point is that adding a title
costs one title's worth of work.

That is what ADR-002 describes. The fingerprinter runs when a title is
uploaded, writes its hashes to the shared database, and scales back to
zero. Nothing in the matcher is restarted, because the matcher reloads
the index when the file changes.

Two guarantees matter here, and both are about the matcher reading the
index while it is being written:

* the write is **atomic** — the index file is replaced, never modified
  in place, so a reader sees either the old index or the new one;
* a **different model** is refused rather than merged, because an index
  built with one checkpoint means nothing to a matcher running another.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from describeat_match_train.index import CatalogueIndex, TitleIndex, build_index
from describeat_match_train.model import load_checkpoint

from .catalogue import Catalogue, CatalogueError


class FingerprintError(Exception):
    """Something that stops a title being fingerprinted."""


def _atomic_save_index(index: CatalogueIndex, path: Path) -> None:
    """Write the index so a reader never sees a half-written file.

    The file is written to a temporary name in the same directory and
    then moved over the target. ``os.replace`` is atomic on both Linux
    and Windows, so a matcher reading the index at that moment gets
    either the old file or the new one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")

    try:
        index.save(temporary)
        os.replace(temporary, path)
    finally:
        # A failed write leaves the temporary file behind. It is not the
        # index, and leaving it around would be confusing.
        try:
            temporary.unlink()
        except OSError:
            pass


def _index_one(
    title_id: str,
    reference: Path,
    model: Any,
    *,
    device: str = "cpu",
) -> TitleIndex:
    """Embed one title's reference audio."""
    built = build_index({title_id: reference}, model, device=device)
    for title in built.titles:
        if title.title_id == title_id:
            return title
    raise FingerprintError(
        f"The reference audio for {title_id!r} produced no patches. "
        "Is the file silent or too short?"
    )


def add_title(
    title_id: str,
    reference: Path | str,
    model_path: Path | str,
    index_path: Path | str,
    *,
    device: str = "cpu",
    catalogue: Catalogue | None = None,
) -> dict[str, Any]:
    """Fingerprint one title and add it to the index.

    Returns a report of what happened, which the CLI prints as either
    sentences or JSON.

    ``catalogue`` is optional and only used to check that the title can
    be resolved by the app: a title that is in the index but has no
    title id in the catalogue file cannot be looked up by the listener's
    app, so it is worth saying so.
    """
    title_id = str(title_id).strip()
    if not title_id:
        raise FingerprintError("A title id is needed.")

    reference = Path(reference)
    if not reference.is_file():
        raise FingerprintError(f"The reference audio {reference} does not exist.")

    index_path = Path(index_path)
    if not index_path.is_file():
        raise FingerprintError(
            f"The index {index_path} does not exist. Build one first with "
            "'describeat-match-train index'."
        )

    model, _ = load_checkpoint(model_path, device=device)
    existing = CatalogueIndex.load(index_path, device="cpu")

    new_title = _index_one(title_id, reference, model, device=device)

    # A different checkpoint means a different embedding space, and an
    # index mixes embeddings from one space only. Merging them would
    # produce an index that matches nothing, quietly.
    if existing.embedding_dim and existing.embedding_dim != new_title.embeddings.shape[1]:
        raise FingerprintError(
            f"The checkpoint produces embeddings of {new_title.embeddings.shape[1]} "
            f"dimensions, but the index holds {existing.embedding_dim}. These are "
            "different models, so the title cannot be added to it. Rebuild the "
            "index with this checkpoint."
        )

    replaced = any(title.title_id == title_id for title in existing.titles)
    titles = [
        title for title in existing.titles if title.title_id != title_id
    ]
    titles.append(new_title)

    updated = CatalogueIndex(
        titles=titles,
        embedding_dim=existing.embedding_dim or new_title.embeddings.shape[1],
        stride_seconds=existing.stride_seconds or new_title.stride_seconds,
    )
    _atomic_save_index(updated, index_path)

    report: dict[str, Any] = {
        "title_id": title_id,
        "index": str(index_path),
        "patches": new_title.patch_count,
        "titles": len(updated.titles),
        "replaced": replaced,
    }

    if catalogue is not None:
        entry = catalogue.get(title_id)
        report["in_catalogue"] = entry is not None
        if entry is None:
            report["warning"] = (
                "The title is not in the catalogue file, so the app cannot "
                "look it up by its title id. Add it before listeners use it."
            )

    return report


def remove_title(
    title_id: str,
    index_path: Path | str,
    *,
    catalogue: Catalogue | None = None,
    catalogue_path: Path | str | None = None,
) -> dict[str, Any]:
    """Take a title out of the index, and out of the catalogue file.

    A title is withdrawn, or its reference audio was replaced and is
    being fingerprinted again, and the old entry has to go. This does
    not need a model, because it does not embed anything.

    ``catalogue`` is the catalogue file's contents and ``catalogue_path``
    is where it is written. When both are given the title is taken out
    of the catalogue file as well, so the two agree on which titles
    exist. A title left in the catalogue file would still be listed by
    anything that searches it, even though it can no longer be
    matched.

    The index is written **before** the catalogue file, which is the
    opposite of the order an addition uses, and for the same reason
    inverted. If the catalogue file were written first there would be
    a moment when the index still held the title and the catalogue
    file did not, and the matcher would answer it with its index key
    as the title id — which the app cannot resolve, so the sync would
    land nowhere without anything failing. The index going first
    leaves a title in the catalogue file that cannot be matched, which
    is harmless.
    """
    index_path = Path(index_path)
    if not index_path.is_file():
        raise FingerprintError(f"The index {index_path} does not exist.")

    existing = CatalogueIndex.load(index_path, device="cpu")
    titles = [title for title in existing.titles if title.title_id != title_id]

    if len(titles) == len(existing.titles):
        raise FingerprintError(f"The index has no title {title_id!r}.")

    updated = CatalogueIndex(
        titles=titles,
        embedding_dim=existing.embedding_dim,
        stride_seconds=existing.stride_seconds,
    )
    _atomic_save_index(updated, index_path)

    report: dict[str, Any] = {
        "title_id": title_id,
        "index": str(index_path),
        "titles": len(updated.titles),
        "removed": True,
    }

    if catalogue is not None and catalogue_path is not None:
        # The index no longer holds the title, so the catalogue file
        # should not describe it either.
        remaining = catalogue.without_title(title_id)
        if len(remaining) != len(catalogue):
            remaining.save(catalogue_path)
            report["catalogue"] = str(catalogue_path)
            report["catalogue_removed"] = True

    return report


def describe_index(index_path: Path | str) -> dict[str, Any]:
    """What the index holds."""
    index_path = Path(index_path)
    if not index_path.is_file():
        raise FingerprintError(f"The index {index_path} does not exist.")

    index = CatalogueIndex.load(index_path, device="cpu")
    return {
        "index": str(index_path),
        "titles": len(index.titles),
        "patches": sum(title.patch_count for title in index.titles),
        "embedding_dim": index.embedding_dim,
        "stride_seconds": index.stride_seconds,
        "title_ids": [title.title_id for title in index.titles],
    }
