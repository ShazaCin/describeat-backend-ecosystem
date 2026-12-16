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

import asyncio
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


#: The environment for a server that starts but has no model. The tools
#: are listed before anything is matched, so the settings are read but
#: no model is loaded.
_NO_MODEL = {
    "DESCRIBEAT_MATCH_MODEL": "/nonexistent/model.pt",
    "DESCRIBEAT_MATCH_INDEX": "/nonexistent/index.pt",
}


async def test_a_client_can_launch_the_server_and_use_it():
    """The whole path a local agent takes, end to end.

    The four checks live in one test because each one costs a server
    start, and a server start imports torch. Four tests would spend
    most of the suite's time paying for the same import.

    What is being checked is that a real child process, speaking the
    real protocol over a real pipe, answers every question a client
    asks. A stray print on stdout would corrupt that stream, and no
    in-memory test would notice.
    """
    parameters = _parameters(_NO_MODEL)

    async with Client(parameters) as client:
        # The server is up and speaks the protocol.
        listing = await client.list_tools()
        names = {tool.name for tool in listing.tools}
        assert names == {"match_audio", "search_catalogue", "catalogue_status"}

        # A model reads the instructions before it chooses a tool, and
        # the thing the server cannot do is said up front.
        instructions = client.instructions
        assert instructions
        assert "match_audio" in instructions
        assert "cannot say what happens" in instructions

        # The tools answer.
        status = _structured(await client.call_tool("catalogue_status", {}))
        assert status["status"] == "FAILED"
        assert status["problems"]

        search = _structured(await client.call_tool("search_catalogue", {"query": "x"}))
        assert search["status"] == "FAILED"
        assert search["message"]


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
    parameters = _parameters(_NO_MODEL)

    async with Client(parameters) as client:
        result = await client.call_tool("search_catalogue", {"query": "anything"})

    structured = _structured(result)
    assert structured["status"] == "FAILED"
    assert structured["message"]


# -- the HTTP transport ------------------------------------------------


async def test_a_client_can_use_the_server_over_http():
    """The transport a hosted deployment uses, not just the in-memory one.

    The streamable HTTP transport runs uvicorn, so a client connecting
    to it exercises the whole path: the endpoint, the session and the
    protocol over a real socket.
    """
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


async def test_a_plain_client_can_complete_the_handshake():
    """The handshake a deployment's check performs.

    A client that is not the SDK — a script, a probe, a load balancer's
    health check — sends one JSON-RPC message and reads the answer. If
    that works, the endpoint is really serving the protocol and not
    merely answering on the port.
    """
    import json
    import urllib.request

    def _send() -> str:
        """The request, on its own thread.

        A blocking read on the event loop would stop the loop, and the
        loop is what serves the request. The two would wait for each
        other for ever.
        """
        request = urllib.request.Request(
            "http://127.0.0.1:8124/mcp",
            data=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "probe", "version": "1"},
                    },
                }
            ).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.read().decode()

    server = build_server(LazyMatcher("/no/such/model.pt", "/no/such/index.pt"))

    serving = asyncio.create_task(
        server.run_streamable_http_async(
            host="127.0.0.1",
            port=8124,
            streamable_http_path="/mcp",
        )
    )

    for _ in range(50):
        await asyncio.sleep(0.1)
        if serving.done():
            serving.result()
            raise AssertionError("the server stopped before it was asked anything")

    try:
        body = ""
        for _ in range(20):
            try:
                body = await asyncio.to_thread(_send)
                break
            except Exception:
                await asyncio.sleep(0.5)

        assert body, "the endpoint never answered"
        # The answer carries the server's identity and its instructions.
        assert "serverInfo" in body
        assert "match_audio" in body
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
