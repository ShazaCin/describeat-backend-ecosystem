"""The service's command line.

Two commands:

``describeat-match serve``
    Start the HTTP service. This is what a deployment runs.

``describeat-match check``
    Check that a checkpoint, an index and a catalogue agree with each
    other, and that the service can answer a request. Useful before a
    deployment, and as a smoke test in CI.

The output is plain text so it reads well through a screen reader, with
``--json`` for machine-readable output.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from .app import (
    CATALOGUE_ENV,
    CONFIDENCE_ENV,
    DEVICE_ENV,
    INDEX_ENV,
    MODEL_ENV,
    SyncApplication,
    build_from_environment,
)


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--model",
        default=os.environ.get(MODEL_ENV),
        help="The checkpoint to use. Defaults to $DESCRIBEAT_MATCH_MODEL.",
    )
    parser.add_argument(
        "--index",
        default=os.environ.get(INDEX_ENV),
        help="The catalogue index to search. Defaults to $DESCRIBEAT_MATCH_INDEX.",
    )
    parser.add_argument(
        "--catalogue",
        default=os.environ.get(CATALOGUE_ENV),
        help="The catalogue file mapping index keys to title ids. "
        "Defaults to $DESCRIBEAT_MATCH_CATALOGUE.",
    )
    parser.add_argument(
        "--device",
        default=os.environ.get(DEVICE_ENV),
        help="cuda or cpu. Defaults to cuda when it is available.",
    )
    parser.add_argument(
        "--confidence-check",
        type=float,
        default=float(os.environ.get(CONFIDENCE_ENV, "0.85")),
        help="The confidence at or above which the app syncs automatically "
        "(default 0.85, which is what the app assumes).",
    )
    parser.add_argument("--json", action="store_true", help="Print as JSON.")


def _load(args: argparse.Namespace):
    if not args.model:
        raise SystemExit(
            "No checkpoint. Pass --model or set DESCRIBEAT_MATCH_MODEL."
        )
    if not args.index:
        raise SystemExit(
            "No index. Pass --index or set DESCRIBEAT_MATCH_INDEX."
        )

    from .matching import Matcher

    return Matcher.from_paths(
        args.model,
        args.index,
        args.catalogue,
        device=args.device,
        confidence_check=args.confidence_check,
    )


def command_serve(args: argparse.Namespace) -> int:
    """Start the HTTP service."""
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer, make_server

    class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
        """A server that answers one request per thread.

        The plain server handles one request at a time, so a single slow
        one stops the service answering anyone else. A deployment
        should use gunicorn, which does this anyway; this keeps the
        plain server honest for development.
        """

        daemon_threads = True

    matcher = _load(args)

    missing = matcher.catalogue.missing_from_catalogue(
        [title.title_id for title in matcher.index.titles]
    )
    if missing:
        print(
            f"Warning: {len(missing)} title(s) in the index are not in the "
            "catalogue file. They will be answered with their index key as "
            "the title id, which the app will not resolve."
        )
        for key in missing[:10]:
            print(f"  {key}")
        if len(missing) > 10:
            print(f"  ... and {len(missing) - 10} more")

    application = SyncApplication(matcher)

    print(
        f"Serving {len(matcher.index.titles)} title(s) on "
        f"http://{args.host}:{args.port}/t2s/sync"
    )
    print(f"Confidence cut-off: {matcher.confidence_check}")

    with make_server(args.host, args.port, application, server_class=ThreadingWSGIServer) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")
    return 0


def command_check(args: argparse.Namespace) -> int:
    """Check that the pieces agree, and that a request can be answered."""
    matcher = _load(args)

    report: dict[str, object] = {
        "titles_in_index": len(matcher.index.titles),
        "titles_in_catalogue": len(matcher.catalogue),
        "device": matcher.device,
        "confidence_check": matcher.confidence_check,
    }

    missing = matcher.catalogue.missing_from_catalogue(
        [title.title_id for title in matcher.index.titles]
    )
    report["titles_missing_from_catalogue"] = missing

    problems: list[str] = []
    if missing:
        problems.append(
            f"{len(missing)} title(s) in the index are not described by the "
            "catalogue file, so the app will not be able to resolve them."
        )

    if args.clip:
        from describeat_match_train import audio

        waveform = audio.load_wav(args.clip)
        response = matcher.response_for(waveform)
        report["clip"] = str(args.clip)
        report["response"] = response
        message = response.get("message", {})
        if isinstance(message, dict) and message.get("match"):
            match = message["match"]
            print(
                f"Matched {match['song_name']} at {match['offset_seconds']:.1f} s "
                f"with confidence {match['input_confidence']:.2f}."
            )
        else:
            print("The clip did not match the catalogue.")

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(f"Titles in the index:    {report['titles_in_index']}")
        print(f"Titles in the catalogue: {report['titles_in_catalogue']}")
        print(f"Device:                 {report['device']}")
        print(f"Confidence cut-off:     {report['confidence_check']}")

    for problem in problems:
        print(f"Problem: {problem}", file=sys.stderr)
    return 1 if problems else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="describeat-match",
        description="The /t2s/sync matcher service for DescribeAT.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Start the HTTP service.")
    _add_common(serve)
    serve.add_argument("--host", default="0.0.0.0", help="Address to listen on.")
    serve.add_argument("--port", type=int, default=5000, help="Port to listen on.")
    serve.set_defaults(handler=command_serve)

    check = sub.add_parser("check", help="Check the deployment.")
    _add_common(check)
    check.add_argument("--clip", help="A clip to try matching.")
    check.set_defaults(handler=command_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    sys.exit(main())
