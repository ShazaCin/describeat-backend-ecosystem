"""Tests for the fingerprinter's command line.

The CLI is what an operator and a deployment pipeline actually call, so
its output matters as much as its behaviour. The output is plain text
that reads aloud, and there is a JSON form for scripts.
"""

from __future__ import annotations

import json

from describeat_match_fingerprint.cli import main

from describeat_match_train.index import CatalogueIndex


def _run(capsys, *args) -> tuple[int, str]:
    code = main(list(args))
    return code, capsys.readouterr().out


def test_add_prints_a_sentence(capsys, checkpoint, index_path, reference_dir):
    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    code, out = _run(
        capsys, "add",
        "--title-id", "title-3",
        "--reference", str(new_reference),
        "--model", str(checkpoint),
        "--index", str(index_path),
    )

    assert code == 0
    assert "title-3" in out
    assert "4 title" in out


def test_add_writes_json(capsys, checkpoint, index_path, reference_dir):
    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    code, out = _run(
        capsys, "add",
        "--title-id", "title-3",
        "--reference", str(new_reference),
        "--model", str(checkpoint),
        "--index", str(index_path),
        "--json",
    )

    assert code == 0
    payload = json.loads(out)
    assert payload["title_id"] == "title-3"
    assert payload["titles"] == 4
    assert payload["replaced"] is False
    assert payload["patches"] > 0


def test_status_lists_the_titles(capsys, checkpoint, index_path):
    code, out = _run(capsys, "status", "--index", str(index_path))

    assert code == 0
    assert "3 title" in out
    assert "title-0" in out
    assert "title-2" in out


def test_status_writes_json(capsys, checkpoint, index_path):
    code, out = _run(capsys, "status", "--index", str(index_path), "--json")

    assert code == 0
    payload = json.loads(out)
    assert payload["titles"] == 3
    assert len(payload["title_ids"]) == 3


def test_remove_takes_a_title_out(capsys, checkpoint, index_path):
    code, out = _run(capsys, "remove", "--title-id", "title-1", "--index", str(index_path))

    assert code == 0
    assert "title-1" in out
    assert "2 title" in out

    titles = {t.title_id for t in CatalogueIndex.load(index_path).titles}
    assert "title-1" not in titles


def test_add_updates_the_catalogue_file(capsys, checkpoint, index_path, reference_dir, tmp_path):
    catalogue_path = tmp_path / "catalogue.json"
    catalogue_path.write_text(json.dumps({"titles": {}}), encoding="utf-8")

    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    code, out = _run(
        capsys, "add",
        "--title-id", "title-3",
        "--reference", str(new_reference),
        "--model", str(checkpoint),
        "--index", str(index_path),
        "--catalogue", str(catalogue_path),
        "--title-uuid", "2b237778-288a-4b05-b075-798804d26537",
        "--song-id", "42",
        "--title-name", "Title Three",
    )

    assert code == 0
    payload = json.loads(catalogue_path.read_text(encoding="utf-8"))
    entry = payload["titles"]["title-3"]
    assert entry["title_id"] == "2b237778-288a-4b05-b075-798804d26537"
    assert entry["song_id"] == 42
    assert entry["name"] == "Title Three"


def test_the_catalogue_file_is_written_before_the_index(
    capsys, monkeypatch, checkpoint, index_path, reference_dir, tmp_path
):
    """The order of the two writes matters, and it is not obvious.

    The matcher answers with the title id from the catalogue file. If
    the index were written first there would be a moment when the
    matcher knew a title that the catalogue file did not describe, and
    it would answer with the index key as the title id. The app looks
    a title up by its title id, so it would find nothing, and the sync
    would land nowhere without anything failing.
    """
    catalogue_path = tmp_path / "catalogue.json"
    catalogue_path.write_text(json.dumps({"titles": {}}), encoding="utf-8")

    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    # What the catalogue file held at the moment the index was written.
    seen = {}

    from describeat_match_fingerprint import fingerprinter

    original = fingerprinter.add_title

    def watched(*args, **kwargs):
        seen["catalogue_at_index_write"] = json.loads(
            catalogue_path.read_text(encoding="utf-8")
        )
        return original(*args, **kwargs)

    monkeypatch.setattr(fingerprinter, "add_title", watched)

    code = main([
        "add",
        "--title-id", "title-3",
        "--reference", str(new_reference),
        "--model", str(checkpoint),
        "--index", str(index_path),
        "--catalogue", str(catalogue_path),
        "--title-uuid", "2b237778-288a-4b05-b075-798804d26537",
    ])

    assert code == 0
    # The title was already described by the catalogue file by the time
    # the index was written.
    assert "title-3" in seen["catalogue_at_index_write"]["titles"]


def test_a_failed_add_leaves_the_catalogue_file_alone(
    capsys, checkpoint, index_path, reference_dir, tmp_path
):
    """The catalogue file and the index must agree on which titles exist.

    The catalogue file is written first, so a failure has to put it
    back. Otherwise the catalogue file would name a title that the
    index does not have, and the two would disagree about what the
    service knows.
    """
    catalogue_path = tmp_path / "catalogue.json"
    catalogue_path.write_text(json.dumps({"titles": {}}), encoding="utf-8")

    # A reference that does not exist, so the fingerprinting fails.
    code = main([
        "add",
        "--title-id", "title-3",
        "--reference", str(reference_dir / "not-here.wav"),
        "--model", str(checkpoint),
        "--index", str(index_path),
        "--catalogue", str(catalogue_path),
        "--title-uuid", "2b237778-288a-4b05-b075-798804d26537",
    ])

    assert code == 2
    payload = json.loads(catalogue_path.read_text(encoding="utf-8"))
    assert payload["titles"] == {}, "the catalogue file was not put back"


def test_remove_takes_a_title_out_of_the_catalogue_file(
    capsys, checkpoint, index_path, tmp_path
):
    """A withdrawn title must not still be described by the catalogue.

    Anything that searches the catalogue file would otherwise offer a
    title that can no longer be matched.
    """
    catalogue_path = tmp_path / "catalogue.json"
    catalogue_path.write_text(
        json.dumps(
            {
                "titles": {
                    "title-0": {"title_id": "uuid-0", "song_id": 1, "name": "Zero"},
                    "title-1": {"title_id": "uuid-1", "song_id": 2, "name": "One"},
                }
            }
        ),
        encoding="utf-8",
    )

    code, out = _run(
        capsys, "remove",
        "--title-id", "title-1",
        "--index", str(index_path),
        "--catalogue", str(catalogue_path),
    )

    assert code == 0
    assert "title-1" in out

    payload = json.loads(catalogue_path.read_text(encoding="utf-8"))
    assert "title-1" not in payload["titles"]
    assert "title-0" in payload["titles"], "another title was removed too"


def test_the_index_is_written_before_the_catalogue_file(
    capsys, monkeypatch, checkpoint, index_path, tmp_path
):
    """A removal writes the two files in the opposite order to an addition.

    If the catalogue file were written first there would be a moment
    when the index still held the title and the catalogue file did not.
    The matcher would answer it with its index key as the title id,
    which the app cannot resolve, so the sync would land nowhere
    without anything failing.

    The index going first leaves a title in the catalogue file that
    cannot be matched, which is harmless.
    """
    catalogue_path = tmp_path / "catalogue.json"
    catalogue_path.write_text(
        json.dumps(
            {"titles": {"title-1": {"title_id": "uuid-1", "song_id": 2, "name": "One"}}}
        ),
        encoding="utf-8",
    )

    # What the catalogue file held at the moment the index was written.
    seen = {}

    from describeat_match_fingerprint import fingerprinter

    original = fingerprinter._atomic_save_index

    def watched(index, path):
        seen["catalogue_at_index_write"] = json.loads(
            catalogue_path.read_text(encoding="utf-8")
        )
        return original(index, path)

    monkeypatch.setattr(fingerprinter, "_atomic_save_index", watched)

    code = main([
        "remove",
        "--title-id", "title-1",
        "--index", str(index_path),
        "--catalogue", str(catalogue_path),
    ])

    assert code == 0
    # The catalogue file still described the title when the index was
    # written, so the index was never ahead of it.
    assert "title-1" in seen["catalogue_at_index_write"]["titles"]


def test_a_new_title_needs_a_title_uuid(capsys, checkpoint, index_path, reference_dir, tmp_path):
    """Without a title id the listener's app cannot find the title."""
    catalogue_path = tmp_path / "catalogue.json"
    catalogue_path.write_text(json.dumps({"titles": {}}), encoding="utf-8")

    new_reference = reference_dir / "title-3.wav"
    new_reference.write_bytes((reference_dir / "title-0.wav").read_bytes())

    code = main([
        "add",
        "--title-id", "title-3",
        "--reference", str(new_reference),
        "--model", str(checkpoint),
        "--index", str(index_path),
        "--catalogue", str(catalogue_path),
    ])

    assert code == 2
    # And the title was not added, because the command failed.
    titles = {t.title_id for t in CatalogueIndex.load(index_path).titles}
    assert "title-3" not in titles


def test_an_existing_title_keeps_its_uuid(capsys, checkpoint, index_path, reference_dir, tmp_path):
    catalogue_path = tmp_path / "catalogue.json"
    catalogue_path.write_text(
        json.dumps(
            {"titles": {"title-0": {"title_id": "keep-me", "song_id": 7, "name": "Zero"}}}
        ),
        encoding="utf-8",
    )

    code, _ = _run(
        capsys, "add",
        "--title-id", "title-0",
        "--reference", str(reference_dir / "title-0.wav"),
        "--model", str(checkpoint),
        "--index", str(index_path),
        "--catalogue", str(catalogue_path),
    )

    assert code == 0
    payload = json.loads(catalogue_path.read_text(encoding="utf-8"))
    assert payload["titles"]["title-0"]["title_id"] == "keep-me"


def test_a_missing_index_is_an_error(capsys, checkpoint, tmp_path, reference_dir):
    code = main([
        "add",
        "--title-id", "title-3",
        "--reference", str(reference_dir / "title-0.wav"),
        "--model", str(checkpoint),
        "--index", str(tmp_path / "nope.pt"),
    ])

    assert code == 2
