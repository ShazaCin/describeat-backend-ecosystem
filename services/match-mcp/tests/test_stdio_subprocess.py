"""The server as a client actually launches it: a child process on stdio.

The other tests talk to the server in memory, which is fast and checks
the contract. This one checks the thing in-memory tests cannot: that
the console script starts, that the protocol handshake completes over a
real pipe, and that nothing the server prints for itself corrupts the
stream.

That last one is the reason this test exists. On stdio the protocol
owns stdout, and a single stray ``print`` anywhere in the import path
would break every client while every in-memory test still passed.
"""

from __future__ import annotations

import os
import sys

import pytest
from mcp import Client, StdioServerParameters

from describeat_match_mcp.server import LazyMatcher, build_server


def _command() -> tuple[str, list[str]]:
    """The console script, or the module when it is not installed."""
    from pathlib import Path

    scripts = Path(sys.executable).parent
    for name in ("describeat-match-mcp.exe", "describeat-match-mcp"):
        candidate = scripts / name
        if candidate.exists():
            return str(candidate), []

    return sys.executable, ["-m", "describeat_match_mcp"]


def _parameters(environment: dict[str, str]) -> StdioServerParameters:
    command, arguments = _command()
    return StdioServerParameters(
        command=command,
        args=arguments,
        env={**os.environ, **environment},
    )


# -- a real process ----------------------------------------------------


async def test_a_client_can_launch_the_server_and_list_its_tools():
    """The whole path a local agent takes, end to end."""
    parameters = _parameters(
        {
            # The tools are listed before anything is matched, so the
            # settings are read but no model is loaded.
            "DESCRIBEAT_MATCH_MODEL": "/nonexistent/model.pt",
            "DESCRIBEAT_MATCH_INDEX": "/nonexistent/index.pt",
        }
    )

    async with Client(parameters) as client:
        listing = await client.list_tools()

    names = {tool.name for tool in listing.tools}
    assert names == {"match_audio", "search_catalogue", "catalogue_status"}


async def test_the_server_describes_itself_to_a_client():
    """A model reads the instructions before it chooses a tool."""
    parameters = _parameters(
        {
            "DESCRIBEAT_MATCH_MODEL": "/nonexistent/model.pt",
            "DESCRIBEAT_MATCH_INDEX": "/nonexistent/index.pt",
        }
    )

    async with Client(parameters) as client:
        instructions = client.instructions

    assert instructions
    assert "match_audio" in instructions
    # The thing it cannot do is said up front, so a client does not
    # spend a turn looking for a tool that is not there.
    assert "cannot say what happens" in instructions


async def test_nothing_the_server_prints_for_itself_breaks_the_stream():
    """A stray print on stdout would corrupt stdio, and in-memory tests
    would never notice."""
    parameters = _parameters(
        {
            "DESCRIBEAT_MATCH_MODEL": "/nonexistent/model.pt",
            "DESCRIBEAT_MATCH_INDEX": "/nonexistent/index.pt",
        }
    )

    async with Client(parameters) as client:
        result = await client.call_tool("catalogue_status", {})

    # Reaching here at all means the handshake survived whatever the
    # server printed. The answer itself is a failure, because there is
    # no model — and an answer is what matters.
    assert result is not None


def _structured(result: object) -> dict:
    """The tool's structured answer.

    The SDK has spelled this field differently between versions, so the
    test describes the contract rather than the SDK's spelling.
    """
    value = getattr(result, "structured_content", None)
    if value is None:
        value = getattr(result, "structuredContent")
    return value


async def test_a_search_reports_a_missing_model_rather_than_failing():
    """An empty catalogue would look like the truth rather than a fault."""
    parameters = _parameters(
        {
            "DESCRIBEAT_MATCH_MODEL": "/nonexistent/model.pt",
            "DESCRIBEAT_MATCH_INDEX": "/nonexistent/index.pt",
        }
    )

    async with Client(parameters) as client:
        result = await client.call_tool("search_catalogue", {"query": "anything"})

    structured = _structured(result)
    assert structured["status"] == "FAILED"
    assert structured["message"]


async def test_the_status_tool_reports_a_missing_model():
    """The server started, so it can say what is wrong with it."""
    parameters = _parameters(
        {
            "DESCRIBEAT_MATCH_MODEL": "/nonexistent/model.pt",
            "DESCRIBEAT_MATCH_INDEX": "/nonexistent/index.pt",
        }
    )

    async with Client(parameters) as client:
        result = await client.call_tool("catalogue_status", {})

    structured = _structured(result)
    assert structured["status"] == "FAILED"
    assert structured["problems"]


# -- the HTTP transport ------------------------------------------------


async def test_a_client_can_use_the_server_over_http():
    """The transport a hosted deployment uses, not just the in-memory one.

    The streamable HTTP transport runs uvicorn, so a client connecting
    to it exercises the whole path: the endpoint, the session and the
    protocol over a real socket.
    """
    import asyncio

    from mcp import Client

    server = build_server(LazyMatcher("/no/such/model.pt", "/no/such/index.pt"))

    serving = asyncio.create_task(
        server.run_streamable_http_async(
            host="127.0.0.1",
            port=8123,
            streamable_http_path="/mcp",
        )
    )

    # Give uvicorn a moment to bind the port.
    for _ in range(50):
        await asyncio.sleep(0.1)
        if serving.done():
            serving.result()
            raise AssertionError("the server stopped before it was asked anything")

    try:
        async with Client("http://127.0.0.1:8123/mcp") as client:
            listing = await client.list_tools()
            names = {tool.name for tool in listing.tools}
            assert names == {"match_audio", "search_catalogue", "catalogue_status"}

            result = await client.call_tool("catalogue_status", {})
            answer = _structured(result)
            # The model is not there, and the server says so rather than
            # refusing to answer.
            assert answer["status"] == "FAILED"
            assert answer["problems"]
    finally:
        serving.cancel()
        try:
            await serving
        except asyncio.CancelledError:
            pass


# -- a misconfigured process -------------------------------------------


def test_a_missing_model_stops_the_process_with_a_message():
    """A process that cannot start must say why and exit, not hang.

    A client that launched this and got a hang would wait forever for a
    handshake that is never coming.
    """
    import subprocess

    command, arguments = _command()
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("DESCRIBEAT_MATCH_")
    }

    finished = subprocess.run(
        [command, *arguments],
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert finished.returncode == 2
    assert "DESCRIBEAT_MATCH_MODEL" in finished.stderr
    # Nothing on stdout, which a client would have tried to parse as
    # protocol.
    assert finished.stdout.strip() == ""
