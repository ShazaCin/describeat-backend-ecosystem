"""Tests for the fingerprinter.

The questions these answer are about bookkeeping and safety:

* does adding a title leave the other titles untouched?
* is the write atomic, so a reader never sees half an index?
* is a title from a different model refused?
* is a title that is already there replaced rather than duplicated?
"""

from __future__ import annotations

import json

import pytest
import torch

from describeat_match_fingerprint.catalogue import Catalogue, CatalogueError
from describeat_match_fingerprint.fingerprinter import (
    FingerprintError,
    add_title,
    describe_index,
    remove_title,
)

from describeat_match_train.index import CatalogueIndex
from describeat_match_train.model import ModelConfig, PatchEncoder, save_checkpoint


def _titles(index_path):
    return {t.title_id: t for t in CatalogueIndex.load(index_path).titles}


def test_adding_a_title_grows_the_index(checkpoint, index_path, reference_dir):
    before = _titles(index_path)
    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    report = add_title("title-3", new_reference, checkpoint, index_path)

    assert report["titles"] == 4
    assert report["replaced"] is False
    assert report["patches"] > 0

    after = _titles(index_path)
    assert set(after) == set(before) | {"title-3"}


def test_adding_a_title_leaves_the_others_untouched(checkpoint, index_path, reference_dir):
    before = _titles(index_path)
    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    add_title("title-3", new_reference, checkpoint, index_path)

    after = _titles(index_path)
    for title_id, title in before.items():
        assert title_id in after
        assert torch.allclose(after[title_id].embeddings, title.embeddings, atol=1e-6)


def test_adding_the_same_title_twice_replaces_it(checkpoint, index_path, reference_dir):
    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    add_title("title-3", new_reference, checkpoint, index_path)
    report = add_title("title-3", new_reference, checkpoint, index_path)

    assert report["replaced"] is True
    assert report["titles"] == 4, "the title was added twice rather than replaced"

    titles = _titles(index_path)
    assert list(titles).count("title-3") == 1


def test_adding_a_title_keeps_the_index_readable(checkpoint, index_path, reference_dir):
    """The written index must load again with the new title in it."""
    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    add_title("title-3", new_reference, checkpoint, index_path)

    reloaded = CatalogueIndex.load(index_path)
    assert {t.title_id for t in reloaded.titles} >= {"title-3"}
    assert reloaded.embedding_dim == ModelConfig().embedding_dim


def test_the_write_is_atomic(checkpoint, index_path, reference_dir, monkeypatch):
    """A failed write must leave the old index in place, intact.

    The matcher reads the index while it may be being written, so a
    half-written index would stop the service answering. The write goes
    to a temporary file and is then moved over the target, so a failure
    part-way through leaves the target as it was.
    """
    import describeat_match_fingerprint.fingerprinter as fingerprinter

    original = fingerprinter.os.replace

    def failing_replace(source, target):
        raise OSError("the disk filled up")

    monkeypatch.setattr(fingerprinter.os, "replace", failing_replace)

    before = index_path.read_bytes()

    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    with pytest.raises(OSError):
        add_title("title-3", new_reference, checkpoint, index_path)

    monkeypatch.setattr(fingerprinter.os, "replace", original)

    assert index_path.read_bytes() == before, "the index was changed by a failed write"
    # And no temporary file was left behind.
    leftovers = [p.name for p in index_path.parent.iterdir() if ".tmp-" in p.name]
    assert leftovers == []


def test_a_title_from_a_different_model_is_refused(tmp_path, index_path, reference_dir):
    """An index built with one checkpoint means nothing to another."""
    torch.manual_seed(1)
    other_model = PatchEncoder(ModelConfig(embedding_dim=64))
    other_checkpoint = tmp_path / "other.pt"
    save_checkpoint(other_checkpoint, other_model, ModelConfig(embedding_dim=64))

    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    with pytest.raises(FingerprintError) as excinfo:
        add_title("title-3", new_reference, other_checkpoint, index_path)

    assert "dimension" in str(excinfo.value).lower()

    # The index is untouched.
    assert len(_titles(index_path)) == 3


def test_removing_a_title_leaves_the_others(checkpoint, index_path):
    report = remove_title("title-1", index_path)

    assert report["removed"] is True
    assert report["titles"] == 2

    titles = _titles(index_path)
    assert "title-1" not in titles
    assert "title-0" in titles and "title-2" in titles


def test_removing_a_title_that_is_not_there_is_an_error(checkpoint, index_path):
    with pytest.raises(FingerprintError):
        remove_title("no-such-title", index_path)


def test_adding_to_an_index_that_does_not_exist_is_an_error(checkpoint, tmp_path, reference_dir):
    with pytest.raises(FingerprintError):
        add_title("title-3", reference_dir / "title-0.wav", checkpoint, tmp_path / "nope.pt")


def test_adding_a_reference_that_does_not_exist_is_an_error(checkpoint, index_path, tmp_path):
    with pytest.raises(FingerprintError):
        add_title("title-3", tmp_path / "missing.wav", checkpoint, index_path)


def test_status_reports_the_index(checkpoint, index_path):
    report = describe_index(index_path)

    assert report["titles"] == 3
    assert report["patches"] > 0
    assert report["embedding_dim"] == ModelConfig().embedding_dim
    assert set(report["title_ids"]) == {"title-0", "title-1", "title-2"}


def test_the_catalogue_round_trips_through_a_file(tmp_path):
    path = tmp_path / "catalogue.json"
    original = Catalogue.empty().with_title(
        "oppenheimer",
        title_id="2b237778-288a-4b05-b075-798804d26537",
        song_id=42,
        name="Oppenheimer",
    )
    original.save(path)

    loaded = Catalogue.load(path)
    entry = loaded.get("oppenheimer")
    assert entry is not None
    assert entry.title_id == "2b237778-288a-4b05-b075-798804d26537"
    assert entry.song_id == 42
    assert entry.name == "Oppenheimer"


def test_the_catalogue_write_is_atomic(tmp_path, monkeypatch):
    """A broken write must leave the old catalogue file readable."""
    import describeat_match_fingerprint.catalogue as module

    path = tmp_path / "catalogue.json"
    Catalogue.empty().with_title("a", title_id="id-a").save(path)
    before = path.read_bytes()

    original = module.os.replace

    def failing_replace(source, target):
        raise OSError("the disk filled up")

    monkeypatch.setattr(module.os, "replace", failing_replace)

    with pytest.raises(OSError):
        Catalogue.empty().with_title("b", title_id="id-b").save(path)

    monkeypatch.setattr(module.os, "replace", original)

    assert path.read_bytes() == before
    assert json.loads(path.read_text())["titles"].keys() == {"a"}


def test_a_catalogue_that_is_not_valid_json_is_an_error(tmp_path):
    path = tmp_path / "catalogue.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(CatalogueError):
        Catalogue.load(path)
