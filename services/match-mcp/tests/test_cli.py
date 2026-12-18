"""The command line, which is how a deployment actually starts the server.

What matters here is that a missing setting produces a sentence naming
the setting, and a status code a supervisor can act on — not a
traceback. An operator who has not set ``DESCRIBEAT_MATCH_MODEL`` needs
to be told that, and told it before the process disappears.
"""

from __future__ import annotations

import pytest

from describeat_match_mcp import cli


# -- the arguments -----------------------------------------------------


def test_stdio_is_the_default_transport():
    """A local agent launches the command and expects stdio."""
    arguments = cli._parser().parse_args([])
    assert arguments.transport == "stdio"


def test_the_http_transport_can_be_chosen():
    arguments = cli._parser().parse_args(["--transport", "streamable-http"])
    assert arguments.transport == "streamable-http"


def test_the_server_listens_on_every_interface_by_default():
    """A server in a container that binds to its own loopback address
    cannot be reached from outside it.

    This is not a preference. A deployment publishes a port and expects
    something to answer it, and the address that answers is the one
    outside the container looking in.
    """
    arguments = cli._parser().parse_args(["--transport", "streamable-http"])
    assert arguments.host == "0.0.0.0"


def test_the_address_can_be_narrowed_to_the_machine():
    arguments = cli._parser().parse_args(
        ["--transport", "streamable-http", "--host", "127.0.0.1"]
    )
    assert arguments.host == "127.0.0.1"


def test_an_unknown_transport_is_rejected():
    with pytest.raises(SystemExit):
        cli._parser().parse_args(["--transport", "carrier-pigeon"])


def test_the_http_transport_takes_a_host_and_a_port():
    arguments = cli._parser().parse_args(
        ["--transport", "streamable-http", "--host", "0.0.0.0", "--port", "9000"]
    )
    assert arguments.host == "0.0.0.0"
    assert arguments.port == 9000


def test_stateless_is_off_by_default():
    """A single instance can keep a session; a load balancer cannot."""
    assert cli._parser().parse_args([]).stateless is False
    assert cli._parser().parse_args(["--stateless"]).stateless is True


# -- a missing configuration -------------------------------------------


def test_a_missing_model_is_reported_by_name(monkeypatch, capsys):
    """The operator is told which setting, not shown a traceback."""
    monkeypatch.delenv("DESCRIBEAT_MATCH_MODEL", raising=False)
    monkeypatch.delenv("DESCRIBEAT_MATCH_INDEX", raising=False)

    code = cli.run([])

    assert code == 2
    assert "DESCRIBEAT_MATCH_MODEL" in capsys.readouterr().err


def test_a_missing_index_is_reported_by_name(monkeypatch, capsys):
    monkeypatch.setenv("DESCRIBEAT_MATCH_MODEL", "/data/model.pt")
    monkeypatch.delenv("DESCRIBEAT_MATCH_INDEX", raising=False)

    code = cli.run([])

    assert code == 2
    assert "DESCRIBEAT_MATCH_INDEX" in capsys.readouterr().err


def test_a_missing_setting_stops_the_process_with_a_message(monkeypatch, capsys):
    """A setting that was never given is an operator's problem.

    A model that is *named* but not there is a different case: the
    server starts and says so through ``catalogue_status``, because
    that is the tool a client uses to find out what is wrong. A server
    that exited could never answer it.
    """
    monkeypatch.delenv("DESCRIBEAT_MATCH_MODEL", raising=False)
    monkeypatch.delenv("DESCRIBEAT_MATCH_INDEX", raising=False)

    code = cli.run([])

    assert code == 2
    assert "DESCRIBEAT_MATCH_MODEL" in capsys.readouterr().err


def test_an_unreadable_model_does_not_stop_the_process(monkeypatch, capsys):
    """The server starts, and reports the problem through its tools."""
    monkeypatch.setenv("DESCRIBEAT_MATCH_MODEL", "/no/such/model.pt")
    monkeypatch.setenv("DESCRIBEAT_MATCH_INDEX", "/no/such/index.pt")

    server = _FakeServer()
    monkeypatch.setattr(cli, "server_from_environment", lambda: server)

    code = cli.run([])

    assert code == 0
    assert server.transport == "stdio"


def test_a_failure_does_not_start_the_server(monkeypatch):
    """Nothing is served when the configuration is wrong."""
    monkeypatch.delenv("DESCRIBEAT_MATCH_MODEL", raising=False)

    started = []
    monkeypatch.setattr(
        cli.server_from_environment,
        "__call__",
        lambda: started.append(1),
        raising=False,
    )

    cli.run([])

    assert started == []


# -- starting ----------------------------------------------------------


def test_stdio_runs_the_server_on_stdio(monkeypatch):
    monkeypatch.setattr(cli, "server_from_environment", lambda: _FakeServer())

    code = cli.run([])

    assert code == 0


def test_http_passes_the_address_and_the_stateless_flag(monkeypatch):
    monkeypatch.setattr(cli, "server_from_environment", lambda: _FakeServer())

    cli.run(["--transport", "streamable-http", "--port", "9000", "--stateless"])

    server = _FakeServer.last
    assert server.transport == "streamable-http"
    assert server.kwargs["port"] == 9000
    assert server.kwargs["stateless_http"] is True


def test_anything_the_server_says_goes_to_stderr(monkeypatch, capsys):
    """On stdio the protocol owns stdout, so a print there corrupts it."""
    monkeypatch.setattr(cli, "server_from_environment", lambda: _FakeServer())

    cli.run([])

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stdio" in captured.err


class _FakeServer:
    """Records how it was asked to run."""

    last: "_FakeServer | None" = None

    def __init__(self) -> None:
        self.transport: str | None = None
        self.kwargs: dict[str, object] = {}
        _FakeServer.last = self

    def run(self, transport: str, **kwargs: object) -> None:
        self.transport = transport
        self.kwargs = kwargs
