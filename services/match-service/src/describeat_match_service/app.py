"""The HTTP service: ``POST /t2s/sync``.

The request is the one the app sends, byte for byte
(``services/t2sService.ts`` in the app repository)::

    POST /t2s/sync?filename={userId}_{timestamp}.mp3
    Content-Type: audio/mpeg
    Content-Length: <exact>
    Authorization: Bearer <token>
    Body: <MP3 audio bytes>

Two details of that request are load-bearing, and both have bitten
people before:

* **The content type must be ``audio/mpeg``.** ``audio/mp3`` looks
  right and is not a registered type; the engine answers it with a 415.
* **The filename is a correlation id**, not a path. It carries the user
  id and the timestamp, which is what makes a request findable in the
  logs an hour later.

The app also sends an ``Authorization`` header with the user's Cognito
token. The service does not verify it, because the matcher has nothing
to check it against and the API gateway in front of it is where
authentication belongs. It is logged as present or absent and never
written down.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Callable, Iterable

from .matching import Matcher

LOGGER = logging.getLogger("describeat_match_service")

#: The content type the engine accepts.
ACCEPTED_CONTENT_TYPE = "audio/mpeg"

#: The largest request the service will read, in bytes. A recording is
#: ten seconds of MP3, which is well under a megabyte. The limit is
#: here so a runaway client cannot exhaust the server's memory.
MAX_BODY_BYTES = 16 * 1024 * 1024

#: The environment variable naming the checkpoint.
MODEL_ENV = "DESCRIBEAT_MATCH_MODEL"

#: The environment variable naming the catalogue index.
INDEX_ENV = "DESCRIBEAT_MATCH_INDEX"

#: The environment variable naming the catalogue file.
CATALOGUE_ENV = "DESCRIBEAT_MATCH_CATALOGUE"

#: The environment variable setting the confidence cut-off.
CONFIDENCE_ENV = "DESCRIBEAT_MATCH_CONFIDENCE_CHECK"

#: The environment variable setting the device.
DEVICE_ENV = "DESCRIBEAT_MATCH_DEVICE"


def _status_line(status: int) -> str:
    reason = {
        200: "OK",
        400: "Bad Request",
        404: "Not Found",
        405: "Method Not Allowed",
        413: "Payload Too Large",
        415: "Unsupported Media Type",
        500: "Internal Server Error",
        503: "Service Unavailable",
    }.get(status, "Unknown")
    return f"{status} {reason}"


class SyncApplication:
    """A WSGI application that answers ``POST /t2s/sync``.

    WSGI rather than a framework, so the service runs under gunicorn,
    under a Lambda adapter, or in the plain ``wsgiref`` server the CLI
    starts, without changing.
    """

    def __init__(self, matcher: Matcher) -> None:
        self.matcher = matcher

    def __call__(
        self,
        environ: dict[str, Any],
        start_response: Callable[[str, list[tuple[str, str]]], Any],
    ) -> Iterable[bytes]:
        path = environ.get("PATH_INFO", "/").rstrip("/") or "/"
        method = environ.get("REQUEST_METHOD", "GET").upper()

        if path == "/health":
            return self._health(start_response)

        if path != "/t2s/sync":
            return self._json(start_response, 404, {"status": "FAILED", "message": "Not found."})

        if method != "POST":
            return self._json(
                start_response,
                405,
                {"status": "FAILED", "message": "Use POST."},
                extra_headers=[("Allow", "POST")],
            )

        content_type = _content_type(environ)
        if content_type != ACCEPTED_CONTENT_TYPE:
            LOGGER.warning(
                "Rejected a request with content type %r; the engine accepts %r.",
                content_type,
                ACCEPTED_CONTENT_TYPE,
            )
            return self._json(
                start_response,
                415,
                {
                    "status": "FAILED",
                    "message": f"Content-Type must be {ACCEPTED_CONTENT_TYPE}.",
                },
            )

        body = self._read_body(environ)
        if body is None:
            return self._json(
                start_response,
                413,
                {"status": "FAILED", "message": "The recording is too large."},
            )

        filename = environ.get("QUERY_STRING", "")
        authenticated = "HTTP_AUTHORIZATION" in environ
        LOGGER.info(
            "Sync request: %d bytes, filename %r, authenticated %s.",
            len(body),
            filename,
            "yes" if authenticated else "no",
        )

        try:
            waveform = _decode(body)
        except Exception:
            LOGGER.warning("The request body could not be decoded as audio.")
            return self._json(
                start_response,
                400,
                {"status": "FAILED", "message": "The recording could not be read."},
            )

        try:
            payload = self.matcher.response_for(waveform)
        except Exception:  # pragma: no cover - the catch-all is deliberate
            LOGGER.exception("The matcher failed on a request.")
            return self._json(
                start_response,
                500,
                {"status": "FAILED", "message": "The matcher could not answer."},
            )

        return self._json(start_response, 200, payload)

    # -- plumbing --------------------------------------------------------

    @staticmethod
    def _read_body(environ: dict[str, Any]) -> bytes | None:
        """Read the request body, and never block on it.

        The length is read from the ``Content-Length`` header, and the
        body is read for exactly that many bytes. Reading "whatever
        arrives" instead is a trap: on a kept-alive connection there is
        no end to the stream until the client goes away, so a request
        with no length hangs the server until it times out. A request
        with ``Content-Length: 0`` is the common way to hit it, and it
        would stop the service answering anyone else.
        """
        raw_length = environ.get("CONTENT_LENGTH")

        if raw_length is not None:
            try:
                length = int(raw_length)
            except (TypeError, ValueError):
                length = 0
            if length < 0:
                length = 0
            if length > MAX_BODY_BYTES:
                return None
            stream = environ.get("wsgi.input")
            if stream is None:
                return b""
            body = stream.read(length)
            return body or b""

        # No length: the body is chunked, so it ends when the stream
        # does. Read it with a cap so a runaway client cannot exhaust
        # the server's memory.
        stream = environ.get("wsgi.input")
        if stream is None:
            return b""
        body = stream.read(MAX_BODY_BYTES + 1)
        if body is None:
            return b""
        if len(body) > MAX_BODY_BYTES:
            return None
        return body

    def _health(
        self, start_response: Callable[[str, list[tuple[str, str]]], Any]
    ) -> list[bytes]:
        """Answer a health check.

        A load balancer asks whether the service is up before it sends
        it any work, and it needs the answer to mean something. Two
        things can be wrong and neither shows up in a plain "the
        process is running" check: the model may not have loaded, and
        the index may be missing. Both mean the service cannot answer a
        sync request, so both belong in the answer.

        The response is deliberately plain JSON rather than the app's
        envelope, because a health check is not a sync request and the
        app's parser has no reason to understand it.
        """
        healthy, details = self.matcher.health()
        return self._json(
            start_response,
            200 if healthy else 503,
            {"status": "OK" if healthy else "FAILED", **details},
        )

    @staticmethod
    def _json(
        start_response: Callable[[str, list[tuple[str, str]]], Any],
        status: int,
        payload: dict[str, Any],
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> list[bytes]:
        body = json.dumps(payload).encode("utf-8")
        headers = [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        start_response(_status_line(status), headers)
        return [body]


def _content_type(environ: dict[str, Any]) -> str:
    """The request's content type, without its parameters."""
    raw = environ.get("CONTENT_TYPE", "") or ""
    return raw.split(";")[0].strip().lower()


def _decode(body: bytes) -> "object":
    """Decode an encoded recording into samples.

    The body is MP3, which the model's audio reader handles through
    ffmpeg, so it is written out and read back the same way any other
    file would be.

    The file is closed before it is read. On Windows an open file is
    locked, and ffmpeg cannot open it while the handle is still held —
    which fails with "Permission denied", and only on Windows.
    """
    import os
    import tempfile

    from describeat_match_train import audio

    handle, name = tempfile.mkstemp(suffix=".mp3")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(body)
        return audio.load_wav(name)
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


def build_from_environment() -> SyncApplication:
    """Build the application from the environment.

    Raises ``RuntimeError`` if the model or the index is missing, rather
    than starting a service that answers every request with a failure.
    """
    model_path = os.environ.get(MODEL_ENV)
    index_path = os.environ.get(INDEX_ENV)

    if not model_path:
        raise RuntimeError(f"Set {MODEL_ENV} to the checkpoint to use.")
    if not index_path:
        raise RuntimeError(f"Set {INDEX_ENV} to the catalogue index to search.")

    catalogue_path = os.environ.get(CATALOGUE_ENV)
    confidence = float(os.environ.get(CONFIDENCE_ENV, "0.85"))
    device = os.environ.get(DEVICE_ENV)

    from .matching import Matcher

    matcher = Matcher.from_paths(
        model_path,
        index_path,
        catalogue_path,
        device=device,
        confidence_check=confidence,
    )

    missing = matcher.catalogue.missing_from_catalogue(
        [title.title_id for title in matcher.index.titles]
    )
    if missing:
        LOGGER.warning(
            "%d title(s) in the index are not described by the catalogue file, "
            "so they will be answered with their index key as the title id: %s",
            len(missing),
            ", ".join(missing[:5]),
        )

    return SyncApplication(matcher)


def _application_from_environment() -> SyncApplication:
    """Build the application, or explain why it cannot be built.

    A WSGI server imports its application as a module attribute, so
    this is the entry point gunicorn, uvicorn and the Lambda adapters
    all use::

        gunicorn describeat_match_service.app:application

    The application is built once, when the module is imported, because
    loading the model is expensive and every worker would otherwise do
    it on its first request instead.
    """
    try:
        return build_from_environment()
    except RuntimeError as error:
        LOGGER.error("The service cannot start: %s", error)
        raise
    except (OSError, ValueError) as error:
        # A model or an index that is named but not there, or that is
        # there but cannot be read, raises out of the loader rather
        # than the RuntimeError above. Left alone, that would kill the
        # worker on its first request, and a container that dies on
        # being asked for its health check looks the same as a
        # container that is broken. It is not: the service is fine, the
        # artifact is not.
        #
        # So it becomes a RuntimeError with the reason attached, and
        # the health endpoint can report it.
        LOGGER.error("The service cannot start: %s", error)
        raise RuntimeError(str(error)) from error


class _LazyApplication:
    """The WSGI application, built the first time it is called.

    A WSGI server imports the application by name, so the attribute has
    to exist at import time. Building it there would mean every
    importer — a test, a script, a documentation tool — loads the
    model, and fails if the model is not there.

    So the attribute is a stand-in that builds the real application on
    the first request and then keeps it. A server that fails to start
    says so on its first request rather than on its import, which is
    the wrong way round for a deployment: the error arrives after the
    health check has already been asked for.
    """

    def __init__(self) -> None:
        self._application: SyncApplication | None = None
        self._failure: str | None = None

    def __call__(
        self,
        environ: dict[str, Any],
        start_response: Callable[[str, list[tuple[str, str]]], Any],
    ) -> Iterable[bytes]:
        if self._application is None and self._failure is None:
            try:
                self._application = _application_from_environment()
            except RuntimeError as error:
                # The service could not be built. It must still answer,
                # because a health check that gets no answer at all
                # cannot tell "not ready yet" from "broken", and only
                # the second is worth restarting.
                self._failure = str(error)
            except (OSError, ValueError) as error:
                # The artifact is named but not there, or not readable.
                # The builder turns this into a RuntimeError, but the
                # catch belongs here too: anything that replaces the
                # builder can raise it, and the point of this class is
                # that the service always answers.
                self._failure = str(error)
        if self._application is None:
            return _unhealthy(start_response, self._failure or "unknown")
        return self._application(environ, start_response)


#: The WSGI application, for a server that imports it by name.
application = _LazyApplication()


def _unhealthy(
    start_response: Callable[[str, list[tuple[str, str]]], Any],
    reason: str,
) -> list[bytes]:
    """Answer a request from a service that could not be built.

    The shape matches the health endpoint's own answer, so a load
    balancer reads the same thing either way: a status, and the reason
    it is not ready.
    """
    body = json.dumps(
        {
            "status": "FAILED",
            "problems": [reason],
            "message": "The service could not be built: " + reason,
        }
    ).encode("utf-8")
    start_response(
        _status_line(503),
        [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]
