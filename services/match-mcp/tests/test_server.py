"""The MCP server, exercised the way a client would exercise it.

The tests go through a real ``mcp.Client`` talking to the real server,
rather than calling the tool functions directly. The point is that the
*contract* is what a client sees: the tool names, the argument schemas
and the result shapes. A test that called the function underneath would
pass while a client could not call it at all.

The matcher is a stand-in, because these tests are about the protocol
and the shapes rather than about matching. The matcher itself is tested
in ``services/match-service``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from describeat_match_mcp.server import LazyMatcher, build_server


# -- a stand-in for the matcher ----------------------------------------


@dataclass(frozen=True)
class FakeEntry:
    """One catalogue entry, as the fingerprint service writes it."""

    key: str
    title_id: str
    song_id: int
    name: str = ""


@dataclass
class FakeCatalogue:
    entries: dict[str, FakeEntry]

    def __len__(self) -> int:
        return len(self.entries)

    def keys(self) -> list[str]:
        return list(self.entries)

    def get(self, key: str) -> FakeEntry | None:
        return self.entries.get(key)

    def entry_for(self, key: str) -> FakeEntry:
        return self.entries.get(
            key, FakeEntry(key=key, title_id=key, song_id=0, name=key)
        )


@dataclass
class FakeMatcher:
    """Answers what a test tells it to, and records what it was asked."""

    ranked: list[tuple[str, float, float]] = field(default_factory=list)
    healthy: bool = True
    details: dict[str, Any] = field(
        default_factory=lambda: {
            "device": "cpu",
            "titles": 2,
            "patches": 484781,
            "confidence_check": 0.85,
            "problems": [],
        }
    )
    confidence_check: float = 0.85
    refreshed: int = 0
    raise_on_match: Exception | None = None

    def __post_init__(self) -> None:
        self.catalogue = FakeCatalogue(
            {
                "kitchen-001": FakeEntry(
                    key="kitchen-001",
                    title_id="2b237778-0000-4000-8000-000000000001",
                    song_id=11,
                    name="The Kitchen",
                ),
                "other-show-001": FakeEntry(
                    key="other-show-001",
                    title_id="2b237778-0000-4000-8000-000000000002",
                    song_id=12,
                    name="Other Show",
                ),
            }
        )

    def refresh_if_changed(self) -> bool:
        self.refreshed += 1
        return False

    def health(self) -> tuple[bool, dict[str, Any]]:
        return self.healthy, dict(self.details)

    def match_file(self, path: Path | str) -> list[tuple[str, float, float]]:
        if self.raise_on_match is not None:
            raise self.raise_on_match
        return list(self.ranked)


# -- helpers -----------------------------------------------------------


async def call(server: Any, name: str, arguments: dict[str, Any] | None = None):
    """Call a tool through a real client, and return its structured result."""
    async with Client(server) as client:
        result = await client.call_tool(name, arguments or {})
        return result


def structured(result: Any) -> dict[str, Any]:
    """The tool's structured answer.

    The SDK returns the structured output separately from the text a
    model would read, and this server returns dictionaries, so the
    structured side is the one under test.
    """
    value = getattr(result, "structured_content", None)
    if value is None:
        value = getattr(result, "structuredContent", None)
    if value is None:
        raise AssertionError(f"the tool returned no structured content: {result!r}")
    return value


# -- the tools a client can see ----------------------------------------


async def test_a_client_sees_the_three_tools():
    matcher = FakeMatcher()
    server = build_server(matcher)

    async with Client(server) as client:
        listing = await client.list_tools()

    names = {tool.name for tool in listing.tools}
    assert names == {"match_audio", "search_catalogue", "catalogue_status"}


async def test_a_client_sees_no_scene_description_tool():
    """There is no tool for describing a moment in a title.

    The catalogue holds no description timeline, so such a tool could
    only ever answer with an empty list — and a client would read that
    as "nothing is described here" rather than "this service does not
    know". Its absence is the honest answer.
    """
    server = build_server(FakeMatcher())

    async with Client(server) as client:
        listing = await client.list_tools()

    names = {tool.name for tool in listing.tools}
    assert "describe_current_scene" not in names
    assert not any("scene" in name or "describe" in name for name in names)


async def test_every_tool_has_a_description_a_model_can_act_on():
    """A model chooses what to call from the description alone."""
    server = build_server(FakeMatcher())

    async with Client(server) as client:
        listing = await client.list_tools()

    for tool in listing.tools:
        assert tool.description, f"{tool.name} has no description"
        assert len(tool.description) > 40, f"{tool.name}'s description is too terse"


async def test_match_audio_takes_a_path_and_needs_nothing_else():
    """The schema is what a client fills in, so it must be minimal."""
    server = build_server(FakeMatcher())

    async with Client(server) as client:
        listing = await client.list_tools()

    tool = next(t for t in listing.tools if t.name == "match_audio")
    # The SDK renamed this field between major versions, and the test
    # should describe the contract rather than the SDK's spelling.
    schema = getattr(tool, "input_schema", None)
    if schema is None:
        schema = getattr(tool, "inputSchema")
    assert list(schema.get("properties", {})) == ["audio_path"]
    assert schema.get("required") == ["audio_path"]


# -- match_audio -------------------------------------------------------


async def test_a_confident_match_is_an_answer(tmp_path):
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"not really audio")
    matcher = FakeMatcher(ranked=[("kitchen-001", 3227.73, 0.94)])

    result = structured(await call(build_server(matcher), "match_audio", {"audio_path": str(clip)}))

    assert result["status"] == "SUCCESS"
    assert result["match"]["title_id"] == "2b237778-0000-4000-8000-000000000001"
    assert result["match"]["song_id"] == 11
    assert result["match"]["name"] == "The Kitchen"
    assert result["match"]["offset_seconds"] == pytest.approx(3227.73, abs=0.001)
    assert result["match"]["confidence"] == pytest.approx(0.94, abs=0.0001)
    assert "closest_matches" not in result


async def test_an_unsure_match_is_offered_as_a_choice(tmp_path):
    """Below the cut-off the answer is suggestions, not a match."""
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"not really audio")
    matcher = FakeMatcher(
        ranked=[("kitchen-001", 10.0, 0.61), ("other-show-001", 12.0, 0.55)]
    )

    result = structured(await call(build_server(matcher), "match_audio", {"audio_path": str(clip)}))

    assert result["status"] == "SUCCESS"
    assert "match" not in result
    assert len(result["closest_matches"]) == 2
    assert result["closest_matches"][0]["confidence"] == pytest.approx(0.61, abs=0.0001)
    assert result["confidence_check_value"] == 0.85


async def test_a_recording_that_matches_nothing_is_a_failure(tmp_path):
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"not really audio")

    result = structured(
        await call(build_server(FakeMatcher(ranked=[])), "match_audio", {"audio_path": str(clip)})
    )

    assert result["status"] == "FAILED"
    assert "No match" in result["message"]


async def test_a_missing_recording_is_a_failure_not_a_crash():
    """A path that is not there must not take the server down."""
    result = structured(
        await call(
            build_server(FakeMatcher()),
            "match_audio",
            {"audio_path": "/no/such/recording.mp3"},
        )
    )

    assert result["status"] == "FAILED"
    assert "No such file" in result["message"]


async def test_an_unreadable_recording_is_a_failure_not_a_crash(tmp_path):
    """A decoder that fails is a problem with that recording only."""
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"not really audio")
    matcher = FakeMatcher(raise_on_match=OSError("ffmpeg could not decode it"))

    result = structured(await call(build_server(matcher), "match_audio", {"audio_path": str(clip)}))

    assert result["status"] == "FAILED"
    assert "could not be matched" in result["message"]
    assert "ffmpeg could not decode it" in result["message"]


# -- search_catalogue --------------------------------------------------


async def test_a_search_finds_titles_by_name():
    result = structured(await call(build_server(FakeMatcher()), "search_catalogue", {"query": "kitchen"}))

    assert result["status"] == "SUCCESS"
    assert result["returned"] == 1
    assert result["titles"][0]["name"] == "The Kitchen"
    assert result["total_in_catalogue"] == 2


async def test_a_search_is_case_insensitive():
    result = structured(await call(build_server(FakeMatcher()), "search_catalogue", {"query": "KITCHEN"}))

    assert result["returned"] == 1


async def test_an_empty_search_lists_the_catalogue():
    result = structured(await call(build_server(FakeMatcher()), "search_catalogue", {}))

    assert result["status"] == "SUCCESS"
    assert result["returned"] == 2
    assert result["total_in_catalogue"] == 2


async def test_a_search_that_finds_nothing_is_an_empty_list_not_a_failure():
    """An empty result is an answer, and must not read as an error."""
    result = structured(await call(build_server(FakeMatcher()), "search_catalogue", {"query": "zzzz"}))

    assert result["status"] == "SUCCESS"
    assert result["titles"] == []
    assert result["returned"] == 0
    assert result["total_in_catalogue"] == 2


async def test_a_search_respects_its_limit():
    result = structured(await call(build_server(FakeMatcher()), "search_catalogue", {"limit": 1}))

    assert result["returned"] == 1
    assert result["total_in_catalogue"] == 2


async def test_a_limit_of_zero_is_rejected_rather_than_returning_nothing():
    """Zero would look like "the catalogue is empty", which is untrue."""
    result = structured(await call(build_server(FakeMatcher()), "search_catalogue", {"limit": 0}))

    assert result["status"] == "FAILED"
    assert "at least 1" in result["message"]


async def test_a_search_refreshes_the_catalogue_first():
    """A title added by the fingerprinter must be findable at once."""
    matcher = FakeMatcher()

    await call(build_server(matcher), "search_catalogue", {})

    assert matcher.refreshed >= 1


# -- catalogue_status --------------------------------------------------


async def test_status_reports_what_the_service_can_do():
    result = structured(await call(build_server(FakeMatcher()), "catalogue_status"))

    assert result["status"] == "OK"
    assert result["titles"] == 2
    assert result["patches"] == 484781
    assert result["confidence_check"] == 0.85
    assert result["problems"] == []


async def test_status_says_so_when_the_service_cannot_work():
    matcher = FakeMatcher(
        healthy=False,
        details={"titles": 0, "problems": ["The index holds no titles."]},
    )

    result = structured(await call(build_server(matcher), "catalogue_status"))

    assert result["status"] == "FAILED"
    assert result["problems"] == ["The index holds no titles."]


async def test_status_refreshes_before_it_reports():
    """A status that was stale would send traffic into a broken instance."""
    matcher = FakeMatcher()

    await call(build_server(matcher), "catalogue_status")

    assert matcher.refreshed >= 1


# -- a matcher that could not be built ---------------------------------


async def test_a_missing_model_is_reported_through_status_not_a_crash():
    """The tool whose job is to report a broken service must still answer.

    A server that exited on a missing model could never answer the
    question its own status tool exists to answer.
    """
    matcher = LazyMatcher("/no/such/model.pt", "/no/such/index.pt")

    result = structured(await call(build_server(matcher), "catalogue_status"))

    assert result["status"] == "FAILED"
    assert result["problems"]
    assert result["titles"] == 0
    assert result["patches"] == 0


async def test_a_missing_model_is_reported_through_a_search_too():
    """An empty catalogue would look like the truth rather than a fault."""
    matcher = LazyMatcher("/no/such/model.pt", "/no/such/index.pt")

    result = structured(await call(build_server(matcher), "search_catalogue", {}))

    assert result["status"] == "FAILED"
    assert result["message"]


async def test_a_missing_model_is_reported_through_a_match_too(tmp_path):
    clip = tmp_path / "clip.mp3"
    clip.write_bytes(b"not really audio")
    matcher = LazyMatcher("/no/such/model.pt", "/no/such/index.pt")

    result = structured(await call(build_server(matcher), "match_audio", {"audio_path": str(clip)}))

    assert result["status"] == "FAILED"
    assert result["message"]


async def test_a_lazy_matcher_builds_only_once():
    """The model is not loaded again for every tool call."""
    matcher = LazyMatcher("/no/such/model.pt", "/no/such/index.pt")

    await call(build_server(matcher), "catalogue_status")
    first = matcher.failure
    await call(build_server(matcher), "catalogue_status")

    assert matcher.failure == first
