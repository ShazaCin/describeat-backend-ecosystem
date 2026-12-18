"""The DescribeAT MCP server.

It exposes the catalogue and the matcher to other agents, so that a
client does not have to reimplement access to either. The point is
that the matcher underneath can change — a different model, a
different index, a different algorithm — without breaking the clients.

That is why the tools here are coarse and stable:

``search_catalogue``
    What titles are there, and what does the catalogue say about them.

``match_audio``
    What is playing in this recording, and where in it.

``catalogue_status``
    What the service can do, and what it cannot.

The names and the shapes are the contract. The implementation behind
them is not.

There is deliberately no tool for describing what happens at a moment
in a title. See ``docs/04-t2s-sync-engine.md`` for why: an audio
description track in DescribeAT is a whole narrated audio file, and
the descriptions are spoken inside it. Nothing in the catalogue says
where any one of them starts, so the answer cannot be assembled from
what this service holds. A tool that returned an empty list would be
worse than no tool, because a client would read the emptiness as "this
title has no description here" rather than "this service does not
know".
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

#: The instructions a client reads before it starts. They are part of
#: the contract, because a model decides what to call from them.
INSTRUCTIONS = """\
DescribeAT matches a recording of what a listener is hearing against a
catalogue of described titles, and says which title it is and how far
into it the recording starts.

Use `match_audio` when you have a recording of programme audio and want
to know what is playing. Use `search_catalogue` to look through what
the catalogue holds without a recording. Use `catalogue_status` to find
out whether a matching answer can be trusted.

A match below the confidence cut-off comes back as suggestions rather
than an answer, because the honest thing to do with an unsure match is
to offer the listener the choice. Do not present a suggestion as a
certainty.

This server cannot say what happens at a moment inside a title. It
knows which titles exist and where a recording sits in one; it does not
hold the description timeline.
"""

#: The environment variables, matching the matcher service's own names,
#: so that one deployment's configuration works for both.
MODEL_ENV = "DESCRIBEAT_MATCH_MODEL"
INDEX_ENV = "DESCRIBEAT_MATCH_INDEX"
CATALOGUE_ENV = "DESCRIBEAT_MATCH_CATALOGUE"
DEVICE_ENV = "DESCRIBEAT_MATCH_DEVICE"
CONFIDENCE_ENV = "DESCRIBEAT_MATCH_CONFIDENCE"


class LazyMatcher:
    """A matcher that is built the first time it is needed.

    The HTTP service has the same problem and the same answer: a WSGI
    server imports the application by name, so the real thing cannot
    be built at import time without every importer loading the model.
    Here the server has to start, list its tools and answer
    ``catalogue_status`` even when the model is not there — because
    ``catalogue_status`` is the tool a client uses to find out what is
    wrong, and a server that exits on a missing model can never
    answer it.

    So the failure is remembered rather than raised, and the tools
    report it.
    """

    def __init__(
        self,
        model_path: str,
        index_path: str,
        catalogue_path: str | None = None,
        *,
        device: str | None = None,
        confidence_check: float = 0.85,
    ) -> None:
        self._model_path = model_path
        self._index_path = index_path
        self._catalogue_path = catalogue_path
        self._device = device
        self._confidence_check = confidence_check
        self._matcher: Any = None
        self._failure: str | None = None

    def _build(self) -> Any:
        if self._matcher is not None or self._failure is not None:
            return self._matcher

        # The artifacts are checked before the matcher is imported.
        # Importing it pulls in torch, which takes several seconds, and
        # a missing file is a fact about the filesystem that is known
        # without it. A client asking what is wrong should not wait for
        # a heavyweight import to be told the answer.
        missing = [
            path
            for path in (self._model_path, self._index_path)
            if not Path(path).is_file()
        ]
        if missing:
            self._failure = (
                "No such file: " + ", ".join(missing)
            )
            return None

        from describeat_match_service.matching import Matcher

        try:
            self._matcher = Matcher.from_paths(
                self._model_path,
                self._index_path,
                self._catalogue_path,
                device=self._device,
                confidence_check=self._confidence_check,
            )
        except (RuntimeError, OSError, ValueError) as error:
            # The artifact is there but could not be read, or the model
            # and the index do not go together. The message is kept so
            # that the tool which reports the state can say what is
            # wrong.
            self._failure = str(error)
            return None
        return self._matcher

    @property
    def failure(self) -> str | None:
        """Why the matcher could not be built, if it could not be."""
        self._build()
        return self._failure

    @property
    def catalogue(self) -> Any:
        matcher = self._build()
        if matcher is None:
            raise RuntimeError(self._failure)
        return matcher.catalogue

    @property
    def confidence_check(self) -> float:
        return self._confidence_check

    def refresh_if_changed(self) -> bool:
        matcher = self._build()
        if matcher is None:
            return False
        return matcher.refresh_if_changed()

    def health(self) -> tuple[bool, dict[str, Any]]:
        matcher = self._build()
        if matcher is None:
            # The shape is the same as a working matcher's, so a client
            # parses one answer the same way whichever it is.
            return False, {
                "device": self._device or "unknown",
                "titles": 0,
                "patches": 0,
                "confidence_check": self._confidence_check,
                "problems": [self._failure or "The matcher could not be built."],
            }
        return matcher.health()

    def match_file(self, path: Any) -> list[tuple[str, float, float]]:
        matcher = self._build()
        if matcher is None:
            raise RuntimeError(self._failure)
        return matcher.match_file(path)


def build_server(matcher: Any) -> MCPServer:
    """Build the MCP server around a matcher.

    The matcher is the same object the HTTP service uses, so the two
    agree about what is in the catalogue and how sure it is. That
    matters: an agent and the app asking the same question should get
    the same answer.

    The tools are ordinary functions with type hints, and the SDK turns
    the hints into the JSON Schema that a client reads.
    """
    server = MCPServer(
        "describeat",
        instructions=INSTRUCTIONS,
        version="0.1.0",
    )

    @server.tool(
        name="match_audio",
        description=(
            "Match a recording of programme audio against the catalogue. "
            "Answers with the title that is playing and how far into it "
            "the recording starts. A recording that cannot be matched "
            "confidently comes back as suggestions rather than an answer."
        ),
    )
    def match_audio(audio_path: str) -> dict[str, Any]:
        """Match a recording against the catalogue.

        ``audio_path`` is a path to a readable audio file, in any format
        ffmpeg can decode.
        """
        path = Path(audio_path)
        if not path.is_file():
            return {
                "status": "FAILED",
                "message": f"No such file: {audio_path}",
            }

        # The catalogue may have changed since the last call — that is
        # what happens when the fingerprinter adds a title — so it is
        # refreshed before the recording is matched against it.
        matcher.refresh_if_changed()

        try:
            ranked = matcher.match_file(path)
        except (OSError, ValueError, RuntimeError) as error:
            # An unreadable or undecodable recording is a failure of
            # that recording, not of the service. Saying so keeps a
            # client from concluding the catalogue is broken. A matcher
            # that could not be built at all is the service's problem,
            # and the message says which.
            return {
                "status": "FAILED",
                "message": f"The recording could not be matched: {error}",
            }

        return _answer(matcher, ranked)

    @server.tool(
        name="search_catalogue",
        description=(
            "Search the catalogue for titles. Returns the titles that "
            "match the text, with their identifiers and names. Use this "
            "to find out what is in the catalogue without a recording to "
            "match."
        ),
    )
    def search_catalogue(query: str = "", limit: int = 20) -> dict[str, Any]:
        """Search the catalogue by name.

        An empty query lists the catalogue from the beginning. The
        search is a plain case-insensitive substring, because the
        catalogue is a few hundred titles and a fuzzy index would be
        more machinery than the question deserves.
        """
        if limit < 1:
            return {"status": "FAILED", "message": "The limit must be at least 1."}

        # The catalogue may have changed since the last call — that is
        # what happens when the fingerprinter adds a title — so it is
        # refreshed before it is read.
        matcher.refresh_if_changed()
        try:
            catalogue = matcher.catalogue
        except RuntimeError as error:
            # The matcher could not be built, so there is no catalogue
            # to search. That is the service's problem, and saying so
            # is more use than an empty list would be.
            return {"status": "FAILED", "message": str(error)}

        needle = query.strip().lower()

        found = []
        for key in sorted(catalogue.keys()):
            entry = catalogue.entry_for(key)
            name = getattr(entry, "name", "") or key
            if needle and needle not in name.lower() and needle not in key.lower():
                continue
            found.append(
                {
                    "title_id": entry.title_id,
                    "song_id": entry.song_id,
                    "name": name,
                    "key": key,
                }
            )
            if len(found) >= limit:
                break

        return {
            "status": "SUCCESS",
            "titles": found,
            "returned": len(found),
            "total_in_catalogue": len(catalogue),
        }

    @server.tool(
        name="catalogue_status",
        description=(
            "Report what the service can do: how many titles and patches "
            "it holds, the confidence cut-off it applies, and any "
            "problems it has. Use this to find out whether a matching "
            "answer can be trusted."
        ),
    )
    def catalogue_status() -> dict[str, Any]:
        """Report the state of the catalogue and the matcher."""
        matcher.refresh_if_changed()
        healthy, details = matcher.health()
        return {"status": "OK" if healthy else "FAILED", **details}

    return server


def _answer(matcher: Any, ranked: list[tuple[str, float, float]]) -> dict[str, Any]:
    """Turn ranked matches into the same shape the HTTP service gives.

    The app's shape is used rather than a new one, so that an agent and
    the app are talking about the same thing when they describe a match.
    """
    catalogue = matcher.catalogue
    candidates = []
    for key, offset, confidence in ranked:
        entry = catalogue.entry_for(key)
        candidates.append(
            {
                "title_id": entry.title_id,
                "song_id": entry.song_id,
                "name": getattr(entry, "name", "") or key,
                "key": key,
                "offset_seconds": round(float(offset), 3),
                "confidence": round(float(confidence), 4),
            }
        )

    if candidates and candidates[0]["confidence"] >= matcher.confidence_check:
        return {
            "status": "SUCCESS",
            "match": candidates[0],
            "confidence_check_value": matcher.confidence_check,
        }

    if candidates:
        return {
            "status": "SUCCESS",
            "closest_matches": candidates,
            "confidence_check_value": matcher.confidence_check,
        }

    return {
        "status": "FAILED",
        "message": "No match found in the catalogue.",
    }


def server_from_environment() -> MCPServer:
    """Build the server from the environment, as a deployment does.

    The same environment variables as the HTTP service, so that one
    deployment's configuration works for both.

    The matcher is built lazily, so that the server starts and can
    answer ``catalogue_status`` even when the model is missing. A
    server that exits on a missing model cannot report the missing
    model.
    """
    model_path = os.environ.get(MODEL_ENV)
    index_path = os.environ.get(INDEX_ENV)
    catalogue_path = os.environ.get(CATALOGUE_ENV) or None

    # The settings are checked before the matcher is imported. Importing
    # it pulls in torch, which takes a few seconds and needs a working
    # install, and an operator who has not set the model is owed the
    # name of the setting rather than a wait and an ImportError.
    if not model_path:
        raise RuntimeError(f"Set {MODEL_ENV} to the checkpoint to use.")
    if not index_path:
        raise RuntimeError(f"Set {INDEX_ENV} to the catalogue index to search.")

    confidence = os.environ.get(CONFIDENCE_ENV)
    matcher = LazyMatcher(
        model_path,
        index_path,
        catalogue_path,
        device=os.environ.get(DEVICE_ENV) or None,
        confidence_check=float(confidence) if confidence else 0.85,
    )
    return build_server(matcher)


def main() -> None:
    """Run the server. Used by the console script."""
    from .cli import run

    run()


if __name__ == "__main__":  # pragma: no cover
    main()
