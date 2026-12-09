from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from describeat_match_eval.errors import MatcherError
from describeat_match_eval.matchers import (
    Candidate,
    HttpT2sMatcher,
    MatchResponse,
    load_matcher,
    parse_t2s_response,
)


def _entry(title="T1", offset=12.5, confidence=0.9):
    return {
        "song_id": 1,
        "song_name": title,
        "input_total_hashes": 500,
        "fingerprinted_hashes_in_db": 1000,
        "hashes_matched_in_input": 450,
        "input_confidence": confidence,
        "fingerprinted_confidence": 0.5,
        "offset": 1000,
        "offset_seconds": offset,
        "file_sha1": None,
    }


# ---------------------------------------------------------------------------
# Parsing the contract the way the app does


def test_success_with_match_is_accepted():
    response = parse_t2s_response(
        {"status": "SUCCESS", "message": {"match": _entry(), "confidence_check_value": 0.85}}
    )
    assert response.accepted == Candidate("T1", 12.5, 0.9)
    assert response.suggestions == ()


def test_closest_matches_are_suggestions():
    response = parse_t2s_response(
        {"status": "FAILED", "message": {"closest_matches": [_entry("A", 1, 0.4), _entry("B", 2, 0.3)]}}
    )
    assert response.accepted is None
    assert [c.title_id for c in response.suggestions] == ["A", "B"]
    assert response.top().title_id == "A"


def test_a_match_without_success_status_is_not_accepted():
    # The app only auto-syncs on status SUCCESS.
    response = parse_t2s_response({"status": "FAILED", "message": {"match": _entry()}})
    assert response.accepted is None


@pytest.mark.parametrize(
    "payload",
    [
        {"status": "FAILED", "message": "No match found"},
        {"status": "FAILED", "message": {"closest_matches": []}},
        {"status": "SUCCESS", "message": {}},
    ],
)
def test_no_match_shapes(payload):
    response = parse_t2s_response(payload)
    assert response.accepted is None and response.suggestions == ()


def test_explicit_confidence_field_wins():
    entry = _entry(confidence=0.2)
    entry["confidence"] = 0.7
    response = parse_t2s_response({"status": "SUCCESS", "message": {"match": entry}})
    assert response.accepted.confidence == 0.7


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"status": "SUCCESS", "message": {"match": {"song_name": "T1"}}},
        {"status": "SUCCESS", "message": {"match": {"song_name": "T1", "offset_seconds": "soon"}}},
    ],
)
def test_malformed_responses_raise(payload):
    with pytest.raises(MatcherError):
        parse_t2s_response(payload)


def test_response_round_trips_through_dict():
    original = MatchResponse(
        accepted=Candidate("T1", 1.0, 0.9), suggestions=(Candidate("T2", 2.0, None),), raw={"x": 1}
    )
    assert MatchResponse.from_dict(original.describe()) == original


# ---------------------------------------------------------------------------
# HTTP


class _Handler(BaseHTTPRequestHandler):
    reply: dict = {}
    status: int = 200
    seen: list = []

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        type(self).seen.append(
            {
                "path": self.path,
                "content_type": self.headers.get("Content-Type"),
                "authorization": self.headers.get("Authorization"),
                "body": body,
            }
        )
        payload = json.dumps(type(self).reply).encode()
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # keep test output quiet
        pass


@pytest.fixture
def server():
    _Handler.reply = {"status": "SUCCESS", "message": {"match": _entry("T9", 42.0, 0.95)}}
    _Handler.status = 200
    _Handler.seen = []
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/t2s/sync"
    httpd.shutdown()
    httpd.server_close()


def test_http_matcher_posts_mp3_like_the_app(server, tmp_path):
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"ID3 fake mp3 bytes")
    matcher = HttpT2sMatcher(server, headers={"Authorization": "Bearer t0ken"})

    response = matcher.match(clip)

    assert response.accepted == Candidate("T9", 42.0, 0.95)
    request = _Handler.seen[0]
    assert request["content_type"] == "audio/mpeg"
    assert request["authorization"] == "Bearer t0ken"
    assert request["body"] == b"ID3 fake mp3 bytes"
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(request["path"]).query)
    assert query["filename"][0].endswith(".mp3")


def test_http_errors_become_matcher_errors(server, tmp_path):
    _Handler.status = 415
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"x")
    with pytest.raises(MatcherError, match="415"):
        HttpT2sMatcher(server).match(clip)


def test_unreachable_server_is_a_matcher_error(tmp_path):
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"x")
    with pytest.raises(MatcherError, match="reach"):
        HttpT2sMatcher("http://127.0.0.1:9/t2s/sync", timeout=2).match(clip)


def test_matcher_name_never_includes_the_query_string():
    matcher = HttpT2sMatcher("https://example.test/t2s/sync?key=secret")
    assert matcher.name == "https://example.test/t2s/sync"
    assert "secret" not in matcher.name


# ---------------------------------------------------------------------------
# Loading from a spec


def test_load_http_matcher():
    assert isinstance(load_matcher("http://localhost:1/t2s/sync"), HttpT2sMatcher)


def test_load_python_matcher(tmp_path, monkeypatch):
    answers = tmp_path / "answers.json"
    answers.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FAKE_MATCHER_ANSWERS", str(answers))
    matcher = load_matcher("python:tests.fake_matchers:table")
    assert matcher.name == "table:answers"


@pytest.mark.parametrize(
    "spec, message",
    [
        ("ftp://x", "Unrecognised"),
        ("python:nomodule", "not a valid Python matcher"),
        ("python:no_such_module_here:f", "Could not import"),
        ("python:tests.fake_matchers:missing", "no callable"),
        ("python:tests.fake_matchers:not_a_matcher", "match\\(path\\)"),
    ],
)
def test_bad_specs_explain_themselves(spec, message):
    with pytest.raises(MatcherError, match=message):
        load_matcher(spec)
