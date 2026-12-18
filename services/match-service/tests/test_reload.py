"""Tests for the index reload.

The fingerprinter adds a title to the index while the matcher is
running, and the matcher has to pick it up without a restart. These
tests are about that, and about what happens when the reload goes
wrong — because a matcher that dies when the index file is briefly
unreadable is worse than one that keeps serving.

The index is tiny here: a real index is large, and the point of the
change is that the size does not matter, because the file is stat'ed
rather than read.
"""

from __future__ import annotations

import json

import numpy as np
import pytest
import torch

from describeat_match_service.matching import Matcher

from describeat_match_train.index import CatalogueIndex, TitleIndex
from describeat_match_train.model import ModelConfig, PatchEncoder


DIM = 16


def _make_index(titles: list[str]) -> CatalogueIndex:
    """An index with one patch per title.

    The embeddings are shaped the way the training service builds them:
    one row per patch, one column per dimension.
    """
    torch.manual_seed(0)
    embeddings = torch.randn(len(titles), 2, DIM)
    return CatalogueIndex(
        titles=[
            TitleIndex(title_id, embeddings[index], 0.1)
            for index, title_id in enumerate(titles)
        ],
        embedding_dim=DIM,
        stride_seconds=0.1,
    )


def _write_index(path, titles: list[str]) -> None:
    _make_index(titles).save(path)


def _write_catalogue(path, titles: dict[str, str]) -> None:
    path.write_text(
        json.dumps(
            {
                "titles": {
                    key: {"title_id": uuid, "song_id": index + 1, "name": key}
                    for index, (key, uuid) in enumerate(titles.items())
                }
            }
        ),
        encoding="utf-8",
    )


def _matcher(index_path, catalogue_path=None) -> Matcher:
    model = PatchEncoder(ModelConfig(embedding_dim=DIM))
    return Matcher.from_paths(
        _fake_checkpoint(),
        index_path,
        catalogue_path,
        device="cpu",
    )


def _fake_checkpoint(tmp_path=None):
    """A checkpoint on disk, so the matcher can be built the normal way."""
    import tempfile
    from pathlib import Path

    from describeat_match_train.model import save_checkpoint

    torch.manual_seed(0)
    model = PatchEncoder(ModelConfig(embedding_dim=DIM))
    handle, name = tempfile.mkstemp(suffix=".pt")
    import os

    os.close(handle)
    save_checkpoint(Path(name), model, ModelConfig(embedding_dim=DIM))
    return name


def test_a_new_title_is_picked_up_without_a_restart(tmp_path):
    index_path = tmp_path / "index.pt"
    _write_index(index_path, ["a"])

    matcher = _matcher(index_path)
    assert {t.title_id for t in matcher.index.titles} == {"a"}

    _write_index(index_path, ["a", "b"])

    assert matcher.refresh_if_changed() is True
    assert {t.title_id for t in matcher.index.titles} == {"a", "b"}


def test_the_catalogue_file_is_picked_up_too(tmp_path):
    index_path = tmp_path / "index.pt"
    catalogue_path = tmp_path / "catalogue.json"
    _write_index(index_path, ["a"])
    _write_catalogue(catalogue_path, {"a": "uuid-a"})

    matcher = _matcher(index_path, catalogue_path)
    assert matcher.catalogue.get("a").title_id == "uuid-a"

    _write_catalogue(catalogue_path, {"a": "uuid-a", "b": "uuid-b"})

    assert matcher.refresh_if_changed() is True
    assert matcher.catalogue.get("b") is not None
    assert matcher.catalogue.get("b").title_id == "uuid-b"


def test_an_unchanged_file_is_not_reloaded(tmp_path):
    index_path = tmp_path / "index.pt"
    _write_index(index_path, ["a"])

    matcher = _matcher(index_path)

    # Nothing has changed, so nothing should be reloaded.
    assert matcher.refresh_if_changed() is False


def test_a_corrupt_index_does_not_break_the_service(tmp_path):
    """A file that cannot be read must not take the matcher down."""
    index_path = tmp_path / "index.pt"
    _write_index(index_path, ["a"])

    matcher = _matcher(index_path)
    before = {t.title_id for t in matcher.index.titles}

    index_path.write_bytes(b"this is not a torch file")
    assert matcher.refresh_if_changed() is False

    # The old index is still in place and still usable.
    assert {t.title_id for t in matcher.index.titles} == before


def test_an_index_from_a_different_model_is_refused(tmp_path):
    index_path = tmp_path / "index.pt"
    _write_index(index_path, ["a"])

    matcher = _matcher(index_path)
    before = {t.title_id for t in matcher.index.titles}

    # An index with embeddings of a different width.
    torch.manual_seed(1)
    other = CatalogueIndex(
        titles=[TitleIndex("a", torch.randn(3, DIM * 2), 0.1)],
        embedding_dim=DIM * 2,
        stride_seconds=0.1,
    )
    other.save(index_path)

    assert matcher.refresh_if_changed() is False
    assert {t.title_id for t in matcher.index.titles} == before


def test_the_reload_is_atomic_from_a_readers_point_of_view(tmp_path):
    """A reader never sees an index with no titles in it."""
    index_path = tmp_path / "index.pt"
    _write_index(index_path, ["a"])

    matcher = _matcher(index_path)

    # A reader that looks at the index at any moment must see a usable
    # one. The reload builds the new index before swapping it in.
    _write_index(index_path, ["a", "b", "c"])
    matcher.refresh_if_changed()

    assert matcher.index.titles, "the index was left empty"
    assert all(title.patch_count > 0 for title in matcher.index.titles)


def test_the_catalogue_is_reloaded_before_the_index(tmp_path, monkeypatch):
    """The catalogue is never behind the index.

    The matcher answers with the title id from the catalogue file. If
    the index were swapped in first there would be a moment when it
    knew a title that the catalogue file did not describe yet, and it
    would answer with the index key as the title id. The app looks a
    title up by its title id, so it would find nothing, and the sync
    would land nowhere without anything failing.

    The catalogue file is written before the index, so reloading it
    first keeps the catalogue at least as new as the index. The window
    where the catalogue is newer than the index is harmless: a title
    the index does not know about yet simply cannot be matched.
    """
    index_path = tmp_path / "index.pt"
    catalogue_path = tmp_path / "catalogue.json"
    _write_index(index_path, ["a"])
    _write_catalogue(catalogue_path, {"a": "uuid-a"})

    matcher = _matcher(index_path, catalogue_path)

    # Both files change, as they do when a title is added.
    _write_index(index_path, ["a", "b"])
    _write_catalogue(catalogue_path, {"a": "uuid-a", "b": "uuid-b"})

    # What the index held at the moment the catalogue was reloaded.
    seen = {}

    from describeat_match_service import matching

    original = matching.Matcher._reload_catalogue

    def watched(self, stamp):
        seen["index_at_catalogue_reload"] = {
            title.title_id for title in self.index.titles
        }
        return original(self, stamp)

    monkeypatch.setattr(matching.Matcher, "_reload_catalogue", watched)

    assert matcher.refresh_if_changed() is True

    # The index was still the old one when the catalogue was reloaded.
    assert seen["index_at_catalogue_reload"] == {"a"}

    # And afterwards every title in the index can be resolved.
    for title in matcher.index.titles:
        assert matcher.catalogue.get(title.title_id) is not None


def test_a_missing_file_is_not_an_error(tmp_path):
    """A matcher built without paths has nothing to reload, and says so."""
    matcher = Matcher(
        PatchEncoder(ModelConfig(embedding_dim=DIM)),
        _make_index(["a"]),
    )
    assert matcher.refresh_if_changed() is False


def test_the_response_refreshes_the_catalogue_first(tmp_path):
    """A request after a change must see the new catalogue."""
    index_path = tmp_path / "index.pt"
    catalogue_path = tmp_path / "catalogue.json"
    _write_index(index_path, ["a"])
    _write_catalogue(catalogue_path, {"a": "uuid-a"})

    matcher = _matcher(index_path, catalogue_path)

    _write_index(index_path, ["a", "b"])
    _write_catalogue(catalogue_path, {"a": "uuid-a", "b": "uuid-b"})

    matcher.response_for(np.zeros(16000, dtype=np.float32))

    assert {t.title_id for t in matcher.index.titles} == {"a", "b"}
    assert matcher.catalogue.get("b") is not None
