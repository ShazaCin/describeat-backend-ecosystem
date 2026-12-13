"""Tests for the matcher service.

The contract with the app is the thing worth testing here, because it
is the thing that breaks silently: a response the app cannot parse is a
sync that never happens, and nothing says so.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import numpy as np
import pytest

from describeat_match_service.catalogue import Catalogue, CatalogueEntry
from describeat_match_service.matching import Match, Matcher


# -- the catalogue ------------------------------------------------------


def test_a_catalogue_reads_the_title_ids(tmp_path):
    path = tmp_path / "catalogue.json"
    path.write_text(
        json.dumps(
            {
                "titles": {
                    "oppenheimer": {
                        "title_id": "2b237778-288a-4b05-b075-798804d26537",
                        "song_id": 42,
                        "name": "Oppenheimer",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    catalogue = Catalogue.load(path)
    entry = catalogue.get("oppenheimer")
    assert entry is not None
    assert entry.title_id == "2b237778-288a-4b05-b075-798804d26537"
    assert entry.song_id == 42


def test_a_catalogue_accepts_the_camel_case_spelling(tmp_path):
    """The data layer calls it titleId; the engine calls it song_name."""
    path = tmp_path / "catalogue.json"
    path.write_text(
        json.dumps({"titles": {"a": {"titleId": "uuid-a", "songId": 7}}}),
        encoding="utf-8",
    )
    entry = Catalogue.load(path).get("a")
    assert entry is not None
    assert entry.title_id == "uuid-a"
    assert entry.song_id == 7


def test_a_title_missing_from_the_catalogue_falls_back_to_its_key():
    """It is still matchable, but the app will not be able to resolve it."""
    catalogue = Catalogue.empty()
    entry = catalogue.entry_for("oppenheimer")
    assert entry.title_id == "oppenheimer"
    assert entry.song_id == 0


def test_the_missing_titles_are_reported():
    catalogue = Catalogue({"a": CatalogueEntry("a", "uuid-a", 1)})
    assert catalogue.missing_from_catalogue(["a", "b"]) == ["b"]


# -- the response shape -------------------------------------------------


def test_a_match_carries_the_fields_the_app_parses():
    payload = Match(
        key="oppenheimer",
        title_id="2b237778-288a-4b05-b075-798804d26537",
        song_id=42,
        offset_seconds=3227.73,
        confidence=0.91,
    ).as_payload()

    # These are the names in the app's TypeScript interface.
    assert payload["song_id"] == 42
    assert payload["song_name"] == "2b237778-288a-4b05-b075-798804d26537"
    assert payload["input_confidence"] == pytest.approx(0.91)
    assert payload["offset_seconds"] == pytest.approx(3227.73)
    assert isinstance(payload["offset"], int)
    assert payload["file_sha1"] is None


def test_the_offset_is_reported_in_milliseconds_as_an_integer():
    """The app reads offset_seconds; offset is the older integer field."""
    payload = Match("k", "uuid", 1, offset_seconds=12.5, confidence=0.5).as_payload()
    assert payload["offset"] == 12500
    assert isinstance(payload["offset"], int)


# -- the three answers --------------------------------------------------


class _StubMatcher(Matcher):
    """A matcher that answers with a fixed ranking."""

    def __init__(self, ranked):
        self._ranked = ranked
        self.catalogue = Catalogue(
            {
                "oppenheimer": CatalogueEntry(
                    "oppenheimer", "2b237778-288a-4b05-b075-798804d26537", 42, "Oppenheimer"
                )
            }
        )
        self.confidence_check = 0.85
        self.index = None
        self.model = None
        self.device = "cpu"

        # There are no files to reload from, so the reload does nothing.
        self._index_path = None
        self._catalogue_path = None
        self._index_stamp = None
        self._catalogue_stamp = None
        self._reload_lock = threading.Lock()

    def match_waveform(self, waveform):
        return self._ranked


def test_a_confident_match_is_answered_as_a_match():
    matcher = _StubMatcher([("oppenheimer", 10.0, 0.95)])
    response = matcher.response_for(np.zeros(1000, dtype=np.float32))

    assert response["status"] == "SUCCESS"
    assert response["message"]["match"]["song_name"].startswith("2b237778")
    assert response["message"]["confidence_check_value"] == 0.85
    # The app only offers suggestions when there is no match.
    assert "closest_matches" not in response["message"]


def test_a_weak_match_is_offered_as_a_suggestion():
    """The app shows these to the listener to choose from."""
    matcher = _StubMatcher([("oppenheimer", 10.0, 0.4)])
    response = matcher.response_for(np.zeros(1000, dtype=np.float32))

    assert response["status"] == "SUCCESS"
    assert "match" not in response["message"]
    assert len(response["message"]["closest_matches"]) == 1
    assert response["message"]["closest_matches"][0]["input_confidence"] == pytest.approx(0.4)


def test_no_match_at_all_is_a_failure():
    matcher = _StubMatcher([])
    response = matcher.response_for(np.zeros(1000, dtype=np.float32))

    assert response["status"] == "FAILED"
    assert isinstance(response["message"], str)


def test_the_cut_off_is_reported_back_so_the_app_agrees():
    matcher = _StubMatcher([("oppenheimer", 10.0, 0.5)])
    matcher.confidence_check = 0.7
    response = matcher.response_for(np.zeros(1000, dtype=np.float32))

    assert response["message"]["confidence_check_value"] == 0.7
    # 0.5 is below 0.7, so it is a suggestion rather than a match.
    assert "closest_matches" in response["message"]
