from __future__ import annotations

from pathlib import Path

import pytest

from describeat_match_eval.errors import ManifestError
from describeat_match_eval.manifest import Clip, manifest_digest, parse_tags, read_manifest, write_manifest

HEADER = "clip_id,audio_path,expected_title_id,expected_offset_seconds,tags,notes\n"


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "manifest.csv"
    path.write_text(HEADER + body, encoding="utf-8")
    return path


def test_reads_positive_and_negative_rows(tmp_path):
    path = _write(
        tmp_path,
        "a,clips/a.mp3,T1,12.5,source:real;noise:kitchen,first\n"
        "b,clips/b.mp3,,,negative,\n",
    )
    clips = read_manifest(path)

    assert clips[0].clip_id == "a"
    assert clips[0].audio_path == tmp_path / "clips" / "a.mp3"
    assert clips[0].expected_title_id == "T1"
    assert clips[0].expected_offset_seconds == 12.5
    assert clips[0].tags == ("source:real", "noise:kitchen")
    assert not clips[0].is_negative

    assert clips[1].is_negative
    assert clips[1].expected_offset_seconds is None


def test_tolerates_a_byte_order_mark(tmp_path):
    path = tmp_path / "manifest.csv"
    path.write_text("﻿" + HEADER + "a,a.mp3,T1,1,,\n", encoding="utf-8")
    assert read_manifest(path)[0].clip_id == "a"


@pytest.mark.parametrize(
    "body, message",
    [
        ("a,a.mp3,T1,1,,\na,b.mp3,T1,2,,\n", "more than once"),
        (",a.mp3,T1,1,,\n", "clip_id is empty"),
        ("a,,T1,1,,\n", "audio_path is empty"),
        ("a,a.mp3,,5,,\n", "offset is given without a title"),
        ("a,a.mp3,T1,,,\n", "required when a title"),
        ("a,a.mp3,T1,soon,,\n", "not a number"),
        ("a,a.mp3,T1,-1,,\n", "cannot be negative"),
    ],
)
def test_rejects_bad_rows_with_a_line_number(tmp_path, body, message):
    with pytest.raises(ManifestError, match=message) as excinfo:
        read_manifest(_write(tmp_path, body))
    assert "line" in str(excinfo.value)


def test_rejects_missing_columns(tmp_path):
    path = tmp_path / "manifest.csv"
    path.write_text("clip_id,audio_path\na,a.mp3\n", encoding="utf-8")
    with pytest.raises(ManifestError, match="expected_title_id"):
        read_manifest(path)


def test_rejects_empty_and_missing_manifests(tmp_path):
    with pytest.raises(ManifestError, match="no clips"):
        read_manifest(_write(tmp_path, ""))
    with pytest.raises(ManifestError, match="does not exist"):
        read_manifest(tmp_path / "nope.csv")


def test_round_trip_keeps_paths_relative(tmp_path):
    clips = [
        Clip("a", tmp_path / "audio" / "a.mp3", "T1", 1.23456, ("x", "y"), "note"),
        Clip("b", tmp_path / "audio" / "b.mp3", None, None, ("negative",)),
    ]
    path = write_manifest(tmp_path / "manifest.csv", clips)
    text = path.read_text(encoding="utf-8")
    assert "audio/a.mp3" in text
    assert str(tmp_path) not in text

    again = read_manifest(path)
    assert [c.clip_id for c in again] == ["a", "b"]
    assert again[0].expected_offset_seconds == pytest.approx(1.235)
    assert again[0].audio_path.resolve() == (tmp_path / "audio" / "a.mp3").resolve()
    assert again[1].is_negative


def test_digest_ignores_order_and_paths_but_not_answers():
    one = [Clip("a", Path("x/a.mp3"), "T1", 1.0), Clip("b", Path("x/b.mp3"), None, None)]
    moved = [Clip("b", Path("y/b.mp3"), None, None), Clip("a", Path("y/a.mp3"), "T1", 1.0)]
    changed = [Clip("a", Path("x/a.mp3"), "T1", 2.0), Clip("b", Path("x/b.mp3"), None, None)]

    assert manifest_digest(one) == manifest_digest(moved)
    assert manifest_digest(one) != manifest_digest(changed)


def test_parse_tags_drops_blanks_and_duplicates():
    assert parse_tags(" a ; ;b;a ") == ("a", "b")
    assert parse_tags("") == ()
