"""The command that runs the MCP server.

Two transports, because the two audiences are different. A local agent
launches the command over stdio and speaks to it as a child process; a
hosted deployment runs it over streamable HTTP and reaches it over the
network.

Both say what they are doing on stderr, never on stdout, because on
stdio the protocol itself owns stdout and a stray print corrupts the
stream.
"""

from __future__ import annotations

import argparse
import sys

from .server import server_from_environment


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="describeat-match-mcp",
        description=(
            "Serve the DescribeAT catalogue and matcher over the Model "
            "Context Protocol. Needs DESCRIBEAT_MATCH_MODEL and "
            "DESCRIBEAT_MATCH_INDEX; DESCRIBEAT_MATCH_CATALOGUE, "
            "DESCRIBEAT_MATCH_DEVICE and DESCRIBEAT_MATCH_CONFIDENCE "
            "are optional."
        ),
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help=(
            "stdio for a local agent that launches this as a child "
            "process (the default); streamable-http for a hosted "
            "deployment."
        ),
    )
    parser.add_argument(
        "--host",
        default="0.0.0.0",
        help=(
            "The address to bind to, for streamable-http. Default "
            "0.0.0.0, which is every interface, because a server in a "
            "container that binds to 127.0.0.1 can only be reached from "
            "inside that container. Pass 127.0.0.1 to keep it local."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="The port to listen on, for streamable-http. Default 8000.",
    )
    parser.add_argument(
        "--stateless",
        action="store_true",
        help=(
            "For streamable-http: do not keep a session per client. "
            "Suits a deployment behind a load balancer, where a client's "
            "next request may reach a different instance."
        ),
    )
    return parser


def run(argv: list[str] | None = None) -> int:
    """Build the server and run it. Returns the process exit code."""
    arguments = _parser().parse_args(argv)

    try:
        server = server_from_environment()
    except RuntimeError as error:
        # A missing setting is an operator's problem, and saying which
        # setting is more use than a traceback.
        print(f"describeat-match-mcp: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        print(
            f"describeat-match-mcp: the model or index could not be read: {error}",
            file=sys.stderr,
        )
        return 2

    if arguments.transport == "stdio":
        print(
            "describeat-match-mcp: serving over stdio",
            file=sys.stderr,
            flush=True,
        )
        server.run("stdio")
        return 0

    print(
        f"describeat-match-mcp: serving over streamable-http on "
        f"http://{arguments.host}:{arguments.port}/mcp",
        file=sys.stderr,
        flush=True,
    )
    server.run(
        "streamable-http",
        host=arguments.host,
        port=arguments.port,
        stateless_http=arguments.stateless,
    )
    return 0


def main() -> None:
    """The console script's entry point."""
    raise SystemExit(run())


if __name__ == "__main__":  # pragma: no cover
    main()
