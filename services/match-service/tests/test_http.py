"""Tests for the HTTP layer.

The content type is the one that bites: the app sends ``audio/mpeg``,
the engine answers anything else with a 415, and ``audio/mp3`` — which
looks right and is not a registered type — is the mistake people make.
"""

from __future__ import annotations

import io
import json

import numpy as np
import pytest

from describeat_match_service.app import SyncApplication


class _StubMatcher:
    def __init__(self, ranked=None):
        self._ranked = ranked or []
        self.confidence_check = 0.85

    def response_for(self, waveform):
        if not self._ranked:
            return {"status": "FAILED", "message": "No match found in the catalogue."}
        key, offset, confidence = self._ranked[0]
        return {
            "status": "SUCCESS",
            "message": {
                "match": {
                    "song_id": 42,
                    "song_name": "2b237778-288a-4b05-b075-798804d26537",
                    "input_confidence": confidence,
                    "offset": int(offset * 1000),
                    "offset_seconds": offset,
                    "input_total_hashes": 0,
                    "fingerprinted_hashes_in_db": 0,
                    "hashes_matched_in_input": 0,
                    "fingerprinted_confidence": confidence,
                    "file_sha1": None,
                },
                "confidence_check_value": self.confidence_check,
            },
        }


def _call(app, *, method="POST", path="/t2s/sync", content_type="audio/mpeg", body=None, query=""):
    """Make one request and return the status, the headers and the body."""
    captured = {}

    def start_response(status, headers):
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = dict(headers)

    if body is None:
        body = _mp3_bytes()

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "CONTENT_TYPE": content_type,
        "CONTENT_LENGTH": str(len(body)),
        "wsgi.input": io.BytesIO(body),
    }

    chunks = app(environ, start_response)
    payload = b"".join(chunks)
    return captured["status"], captured["headers"], json.loads(payload.decode("utf-8"))


def _mp3_bytes(seconds: float = 1.0) -> bytes:
    """A real MP3, so the service decodes what it would really receive."""
    import subprocess

    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
             "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
             "-ac", "1", "-ar", "44100", "-b:a", "128k", "-f", "mp3", "-"],
            capture_output=True,
            timeout=120,
        )
    except FileNotFoundError:
        pytest.skip("ffmpeg is not installed, so the test cannot make an MP3.")
    if result.returncode != 0:
        pytest.skip("ffmpeg could not make an MP3 for the test.")
    return result.stdout


def test_a_well_formed_request_is_answered():
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))
    status, headers, payload = _call(app)

    assert status == 200
    assert headers["Content-Type"] == "application/json"
    assert payload["status"] == "SUCCESS"
    assert payload["message"]["match"]["offset_seconds"] == 12.5


def test_the_wrong_content_type_is_refused():
    """The engine answers anything but audio/mpeg with a 415."""
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))
    status, _, payload = _call(app, content_type="audio/mp3")

    assert status == 415
    assert payload["status"] == "FAILED"


def test_a_content_type_with_parameters_is_accepted():
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))
    status, _, _ = _call(app, content_type="audio/mpeg; charset=binary")
    assert status == 200


def test_a_get_is_not_allowed():
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))
    status, headers, _ = _call(app, method="GET")
    assert status == 405
    assert headers["Allow"] == "POST"


def test_an_unknown_path_is_not_found():
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))
    status, _, _ = _call(app, path="/something-else")
    assert status == 404


def test_the_filename_is_read_from_the_query_string():
    """It carries the user id and the timestamp, for the logs."""
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))
    status, _, _ = _call(app, query="filename=user_at_example.com_1700000000000.mp3")
    assert status == 200


def test_a_failed_match_is_still_a_200():
    """A clip that matches nothing is an answer, not a server error."""
    app = SyncApplication(_StubMatcher([]))
    status, _, payload = _call(app)
    assert status == 200
    assert payload["status"] == "FAILED"


def test_a_body_that_is_not_audio_is_a_bad_request():
    """A recording that cannot be decoded is the client's mistake."""
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))
    status, _, payload = _call(app, body=b"this is not audio at all")
    assert status == 400
    assert payload["status"] == "FAILED"


def test_the_response_is_json():
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))
    _, headers, _ = _call(app)
    assert headers["Content-Type"] == "application/json"
    assert int(headers["Content-Length"]) > 0


def test_an_empty_body_is_answered_rather_than_hanging():
    """A request with no body must not block the server.

    Reading "whatever arrives" instead of reading the declared length
    hangs on a kept-alive connection, because the stream has no end
    until the client goes away. That would stop the service answering
    anyone else, not just the client that sent the empty request.
    """
    app = SyncApplication(_StubMatcher([("oppenheimer", 12.5, 0.93)]))

    captured = {}

    def start_response(status, headers):
        captured["status"] = int(status.split(" ", 1)[0])

    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/t2s/sync",
        "QUERY_STRING": "",
        "CONTENT_TYPE": "audio/mpeg",
        "CONTENT_LENGTH": "0",
        "wsgi.input": io.BytesIO(b""),
    }

    # If the body read blocked, this would never return.
    app(environ, start_response)
    assert captured["status"] == 400
