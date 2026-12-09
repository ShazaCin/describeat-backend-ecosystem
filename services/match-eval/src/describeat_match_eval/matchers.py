"""Matchers: the engines under test.

A matcher takes one audio clip and answers in the same three ways the app
understands:

* an **accepted** match, which the app syncs to automatically;
* **suggestions** (``closest_matches``), which the app offers the listener
  to choose from;
* or nothing.

Two kinds of matcher are supported.

``HttpT2sMatcher`` speaks the ``/t2s/sync`` contract that the app already
uses, so it can test the current engine, a self-hosted Dejavu, or any new
service that implements the same contract -- without changing the app.

A **Python matcher** is any object with a ``match(path) -> MatchResponse``
method, loaded with ``python:package.module:factory``. This is the hook for
model training: evaluate a checkpoint in-process, without deploying it.
"""

from __future__ import annotations

import importlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

from . import media
from .errors import MatcherError

DEFAULT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True)
class Candidate:
    """One title and position that a matcher proposes."""

    title_id: str
    offset_seconds: float
    confidence: float | None = None

    def describe(self) -> dict:
        return {
            "title_id": self.title_id,
            "offset_seconds": self.offset_seconds,
            "confidence": self.confidence,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Candidate":
        confidence = data.get("confidence")
        return cls(
            title_id=str(data["title_id"]),
            offset_seconds=float(data["offset_seconds"]),
            confidence=None if confidence is None else float(confidence),
        )


@dataclass(frozen=True)
class MatchResponse:
    """What a matcher said about one clip."""

    accepted: Candidate | None = None
    suggestions: tuple[Candidate, ...] = field(default_factory=tuple)
    raw: Any = None

    @property
    def candidates(self) -> tuple[Candidate, ...]:
        """The accepted match (if any) followed by the suggestions."""
        return ((self.accepted,) if self.accepted else ()) + self.suggestions

    def top(self) -> Candidate | None:
        """The single most confident candidate, accepted or not.

        Used by the threshold sweep to ask "what if the engine had accepted
        anything above *t*?". Candidates without a confidence rank last.
        """
        candidates = self.candidates
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda c: -1.0 if c.confidence is None else c.confidence,
        )

    def describe(self) -> dict:
        return {
            "accepted": self.accepted.describe() if self.accepted else None,
            "suggestions": [c.describe() for c in self.suggestions],
            "raw": self.raw,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MatchResponse":
        accepted = data.get("accepted")
        return cls(
            accepted=Candidate.from_dict(accepted) if accepted else None,
            suggestions=tuple(Candidate.from_dict(c) for c in data.get("suggestions") or ()),
            raw=data.get("raw"),
        )


@runtime_checkable
class Matcher(Protocol):
    """Anything that can be evaluated."""

    name: str

    def match(self, audio_path: Path) -> MatchResponse:  # pragma: no cover - protocol
        ...


# ---------------------------------------------------------------------------
# The /t2s/sync contract


def _candidate_from_t2s(entry: Any) -> Candidate:
    if not isinstance(entry, Mapping):
        raise MatcherError("A match in the response is not an object.")
    title = entry.get("song_name")
    offset = entry.get("offset_seconds")
    if title is None or offset is None:
        raise MatcherError("A match in the response has no song_name or offset_seconds.")
    confidence = entry.get("confidence", entry.get("input_confidence"))
    try:
        return Candidate(
            title_id=str(title),
            offset_seconds=float(offset),
            confidence=None if confidence is None else float(confidence),
        )
    except (TypeError, ValueError) as exc:
        raise MatcherError(f"A match in the response has a non-numeric field: {exc}") from exc


def parse_t2s_response(payload: Any) -> MatchResponse:
    """Interpret a ``/t2s/sync`` response exactly as the app does.

    The app (``hooks/useStore.ts``) syncs automatically when ``status`` is
    ``SUCCESS`` and ``message.match`` is present. Otherwise, if
    ``message.closest_matches`` is a non-empty list, it offers those as
    suggestions. Anything else is "no match".
    """
    if not isinstance(payload, Mapping):
        raise MatcherError("The response is not a JSON object.")

    message = payload.get("message")
    if not isinstance(message, Mapping):
        # A plain-text message, as the engine sends on failure.
        return MatchResponse(raw=payload)

    if payload.get("status") == "SUCCESS" and message.get("match"):
        return MatchResponse(accepted=_candidate_from_t2s(message["match"]), raw=payload)

    closest = message.get("closest_matches")
    if isinstance(closest, list) and closest:
        return MatchResponse(
            suggestions=tuple(_candidate_from_t2s(entry) for entry in closest),
            raw=payload,
        )

    return MatchResponse(raw=payload)


class HttpT2sMatcher:
    """A matcher reached over HTTP through the ``/t2s/sync`` contract.

    The request mirrors ``services/t2sService.ts`` in the app: a POST of the
    raw MP3 bytes with ``Content-Type: audio/mpeg``, and a ``filename``
    query parameter used by the engine for logging.
    """

    def __init__(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise MatcherError(f"{url!r} is not an http or https URL.")
        self.url = url
        self.headers = dict(headers or {})
        self.timeout = timeout
        # The name goes into results files, so it must never carry a token
        # that someone put in the query string.
        self.name = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

    def _request_url(self) -> str:
        filename = f"match-eval_{int(time.time() * 1000)}.mp3"
        separator = "&" if urllib.parse.urlsplit(self.url).query else "?"
        return f"{self.url}{separator}filename={urllib.parse.quote(filename)}"

    def match(self, audio_path: Path) -> MatchResponse:
        audio_path = Path(audio_path)
        if audio_path.suffix.lower() == ".mp3":
            body = audio_path.read_bytes()
        else:
            body = media.to_mp3_bytes(audio_path)

        request = urllib.request.Request(
            self._request_url(),
            data=body,
            method="POST",
            headers={**self.headers, "Content-Type": "audio/mpeg"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                text = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            raise MatcherError(f"The matcher returned HTTP {exc.code} {exc.reason}.") from exc
        except urllib.error.URLError as exc:
            raise MatcherError(f"Could not reach the matcher: {exc.reason}") from exc
        except TimeoutError as exc:
            raise MatcherError(f"The matcher did not answer within {self.timeout:g} seconds.") from exc

        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MatcherError("The matcher's response is not valid JSON.") from exc
        return parse_t2s_response(payload)


# ---------------------------------------------------------------------------
# Loading a matcher from a command-line spec


def load_matcher(
    spec: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Matcher:
    """Build a matcher from a spec string.

    ``http://...`` or ``https://...``
        The ``/t2s/sync`` endpoint of a running engine.

    ``python:package.module:factory``
        Calls ``factory()`` and uses the object it returns. The factory can
        read its own configuration (a checkpoint path, an index folder) from
        environment variables.
    """
    if spec.startswith(("http://", "https://")):
        return HttpT2sMatcher(spec, headers=headers, timeout=timeout)

    if spec.startswith("python:"):
        target = spec[len("python:"):]
        module_name, _, attribute = target.partition(":")
        if not module_name or not attribute:
            raise MatcherError(
                f"{spec!r} is not a valid Python matcher. Use python:package.module:factory."
            )
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            raise MatcherError(f"Could not import {module_name}: {exc}") from exc
        factory = getattr(module, attribute, None)
        if factory is None or not callable(factory):
            raise MatcherError(f"{module_name} has no callable named {attribute}.")
        matcher = factory()
        if not callable(getattr(matcher, "match", None)):
            raise MatcherError(f"{spec} did not return an object with a match(path) method.")
        if not getattr(matcher, "name", None):
            try:
                matcher.name = spec
            except AttributeError:
                pass
        return matcher

    raise MatcherError(
        f"Unrecognised matcher {spec!r}. Use an http(s):// URL for a running engine, "
        f"or python:package.module:factory for an in-process model."
    )
