"""Tests for the health endpoint.

A load balancer asks the service whether it is up before it sends it
any work. The answer has to mean something: a process running with no
index is alive and useless, and a health check that says "fine" for it
sends real listener requests into a service that cannot answer them.

These are the cases that matter in a deployment:

* the endpoint answers, and answers with the truth;
* a missing or empty index is reported as unhealthy, not as fine;
* a model and an index from different checkpoints are reported as
  incompatible, because that is a silent failure otherwise — the
  search runs and matches nothing;
* the check is cheap, so it does not reload the model on every probe.
"""

from __future__ import annotations

import json

import pytest

from describeat_match_service.app import SyncApplication
from describeat_match_service.matching import Matcher


class _Index:
    """A stand-in for the catalogue index."""

    def __init__(self, titles=1, embedding_dim=128):
        self._titles = titles
        self.embedding_dim = embedding_dim

    @property
    def titles(self):
        return [_Title() for _ in range(self._titles)]


class _Title:
    patch_count = 42


class _Config:
    def __init__(self, embedding_dim):
        self.embedding_dim = embedding_dim


class _Model:
    def __init__(self, embedding_dim=128):
        self.config = _Config(embedding_dim)


def _call(app, path="/health", method="GET"):
    """Make a request and return (status, body)."""
    captured = {}

    def start_response(status, headers):
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = dict(headers)

    environ = {
        "PATH_INFO": path,
        "REQUEST_METHOD": method,
        "CONTENT_TYPE": "audio/mpeg",
        "CONTENT_LENGTH": "0",
    }
    body = b"".join(app(environ, start_response))
    return captured["status"], json.loads(body)


def _matcher(index=None, model="__default__"):
    matcher = Matcher.__new__(Matcher)
    # ``None`` is a meaningful value here — it is how a failed model
    # load looks — so the default cannot be ``None``.
    matcher.model = _Model() if model == "__default__" else model
    matcher.index = _Index() if index is None else index
    matcher.device = "cpu"
    matcher.confidence_check = 0.85
    return matcher


# -- the happy path ------------------------------------------------------


def test_a_healthy_service_answers_ok():
    status, body = _call(SyncApplication(_matcher()))

    assert status == 200
    assert body["status"] == "OK"
    assert body["problems"] == []


def test_the_health_check_says_what_the_service_can_do():
    """A deployer needs to see the catalogue size without logging in."""
    status, body = _call(SyncApplication(_matcher(index=_Index(titles=173))))

    assert status == 200
    assert body["titles"] == 173
    assert body["patches"] == 173 * 42
    assert body["device"] == "cpu"
    assert body["confidence_check"] == 0.85


# -- the unhealthy cases -------------------------------------------------


def test_an_empty_index_is_unhealthy():
    """A service with nothing to match cannot answer a sync request."""
    status, body = _call(SyncApplication(_matcher(index=_Index(titles=0))))

    assert status == 503
    assert body["status"] == "FAILED"
    assert any("index" in problem for problem in body["problems"])


def test_a_missing_model_is_unhealthy():
    status, body = _call(SyncApplication(_matcher(model=None)))

    assert status == 503
    assert any("model" in problem.lower() for problem in body["problems"])


def test_a_model_and_index_from_different_checkpoints_are_unhealthy():
    """This one is silent otherwise: the search runs and matches nothing."""
    matcher = _matcher(index=_Index(embedding_dim=128), model=_Model(embedding_dim=256))
    status, body = _call(SyncApplication(matcher))

    assert status == 503
    assert any("different" in problem for problem in body["problems"])


def test_the_problems_are_readable_sentences():
    """The answer is read by a person when a deployment is broken."""
    status, body = _call(SyncApplication(_matcher(index=_Index(titles=0))))

    assert status == 503
    for problem in body["problems"]:
        assert problem.endswith(".")
        assert problem[0].isupper()


# -- the shape of the endpoint -------------------------------------------


def test_the_health_endpoint_is_not_the_app_envelope():
    """A health check is not a sync request.

    The app's parser has no reason to understand this, and using the
    app's envelope would suggest a sync happened when none did.
    """
    status, body = _call(SyncApplication(_matcher()))

    assert "message" not in body
    assert "match" not in body


def test_health_is_a_get():
    status, body = _call(SyncApplication(_matcher()), method="GET")

    assert status == 200


def test_the_sync_endpoint_still_rejects_anything_else():
    """The health endpoint must not have widened the contract."""
    status, body = _call(SyncApplication(_matcher()), path="/something-else")

    assert status == 404


def test_the_health_check_does_not_reload_the_model():
    """A probe runs every few seconds, so it has to be cheap.

    If the check loaded the model it would cost a GPU second on every
    probe, and a load balancer probing a healthy service would make it
    slower than one that was not probing it.
    """
    matcher = _matcher()
    app = SyncApplication(matcher)

    calls = []
    original = matcher.health

    def counted():
        calls.append(1)
        return original()

    matcher.health = counted
    _call(app)

    assert len(calls) == 1


# -- the WSGI entry point ------------------------------------------------


def test_the_module_imports_without_a_model():
    """A WSGI server imports the application by name.

    Importing the module must not need the model, or a test, a script
    or a documentation tool cannot import it at all.
    """
    from describeat_match_service import app as module

    assert module.application is not None


def test_the_entry_point_builds_the_application_on_first_use(monkeypatch):
    """The model is loaded once, on the first request, not on import."""
    from describeat_match_service import app as module

    built = []

    class _Fake:
        def __init__(self, matcher):
            self.matcher = matcher

        def __call__(self, environ, start_response):
            start_response("200 OK", [("Content-Type", "application/json")])
            return [b"{}"]

    def fake_build():
        built.append(1)
        return _Fake(_matcher())

    monkeypatch.setattr(module, "_application_from_environment", fake_build)

    lazy = module._LazyApplication()
    status, _body = _call(lazy)
    assert status == 200

    status, _body = _call(lazy)
    assert status == 200

    # One build, two requests: the model is not loaded twice.
    assert len(built) == 1


# -- a service that could not be built ----------------------------------


def test_a_missing_model_answers_503_rather_than_crashing(monkeypatch):
    """A model that is named but not there must not kill the worker.

    This is what a container looks like when the artifacts were not
    mounted. The service is fine; the artifact is not. A worker that
    dies on the first request gives a health check no answer at all,
    which is indistinguishable from a broken deployment.
    """
    from describeat_match_service import app as module

    def fake_build():
        raise RuntimeError("Set DESCRIBEAT_MATCH_MODEL to the checkpoint to use.")

    monkeypatch.setattr(module, "_application_from_environment", fake_build)

    lazy = module._LazyApplication()
    status, body = _call(lazy)

    assert status == 503
    assert body["status"] == "FAILED"
    assert body["problems"]


def test_an_unreadable_model_answers_503_rather_than_crashing(monkeypatch):
    """A file that is named but missing raises out of the loader.

    ``FileNotFoundError`` is not the ``RuntimeError`` the builder
    raises for a missing setting, so it would otherwise escape and
    take the worker with it.
    """
    from describeat_match_service import app as module

    def fake_build():
        raise FileNotFoundError(2, "No such file", "/data/model.pt")

    monkeypatch.setattr(module, "_application_from_environment", fake_build)

    lazy = module._LazyApplication()
    status, body = _call(lazy)

    assert status == 503
    assert "model.pt" in body["message"]


def test_a_service_that_could_not_be_built_still_answers_every_request(monkeypatch):
    """The failure is remembered, so the second request does not retry.

    Retrying the load on every request would spend a GPU second on
    every health check, for a service that is known not to be ready.
    """
    from describeat_match_service import app as module

    attempts = []

    def fake_build():
        attempts.append(1)
        raise RuntimeError("no model")

    monkeypatch.setattr(module, "_application_from_environment", fake_build)

    lazy = module._LazyApplication()

    first_status, _ = _call(lazy)
    second_status, _ = _call(lazy)

    assert first_status == 503
    assert second_status == 503
    assert len(attempts) == 1


def test_a_service_that_could_not_be_built_answers_a_sync_request_too(monkeypatch):
    """A sync request gets the same answer, not a crash."""
    from describeat_match_service import app as module

    def fake_build():
        raise RuntimeError("no index")

    monkeypatch.setattr(module, "_application_from_environment", fake_build)

    lazy = module._LazyApplication()
    status, body = _call(lazy, path="/t2s/sync", method="POST")

    assert status == 503
    assert body["status"] == "FAILED"
