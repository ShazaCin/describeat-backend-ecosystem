"""The artefact tool's command line.

Two commands:

``describeat-match-artifacts publish``
    Put the checkpoint, the index and the catalogue file in a bucket,
    and point at them.

``describeat-match-artifacts fetch``
    Fetch them back into a directory a deployment can mount.

The output is plain text so it reads well through a screen reader, and
``--json`` is there for scripts.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .storage import (
    BUCKET_ENV,
    PREFIX_ENV,
    ArtifactError,
    fetch,
    load_bucket,
    load_prefix,
    publish,
    watch,
)


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--bucket",
        default=load_bucket(),
        help=f"The bucket to use. Defaults to ${BUCKET_ENV}.",
    )
    parser.add_argument(
        "--prefix",
        default=load_prefix(),
        help=f"The prefix within the bucket. Defaults to ${PREFIX_ENV}.",
    )
    parser.add_argument("--json", action="store_true", help="Print as JSON.")


def command_publish(args: argparse.Namespace) -> int:
    """Publish the three artefacts."""
    if not args.bucket:
        print(
            "No bucket. Pass --bucket or set "
            f"${BUCKET_ENV}.",
            file=sys.stderr,
        )
        return 2

    try:
        report = publish(
            args.model,
            args.index,
            args.catalogue,
            args.bucket,
            prefix=args.prefix,
        )
    except ArtifactError as exc:
        print(f"Could not publish the artefacts: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Published to {report['bucket']}.")
    if report["prefix"]:
        print(f"Under the prefix {report['prefix']}.")
    print(f"The set is version {report['version']}.")
    print(f"  The checkpoint is at {report['model']}.")
    print(f"  The index is at {report['index']}.")
    print(f"  The catalogue file is at {report['catalogue']}.")
    return 0


def command_fetch(args: argparse.Namespace) -> int:
    """Fetch the three artefacts."""
    if not args.bucket:
        print(
            "No bucket. Pass --bucket or set "
            f"${BUCKET_ENV}.",
            file=sys.stderr,
        )
        return 2

    try:
        report = fetch(
            args.bucket,
            args.destination,
            prefix=args.prefix,
        )
    except ArtifactError as exc:
        print(f"Could not fetch the artefacts: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"Fetched version {report['version']} from {report['bucket']}.")
    print(f"  The checkpoint is at {report['model']}.")
    print(f"  The index is at {report['index']}.")
    print(f"  The catalogue file is at {report['catalogue']}.")
    return 0


def command_watch(args: argparse.Namespace) -> int:
    """Keep the artefacts up to date."""
    if not args.bucket:
        print(
            "No bucket. Pass --bucket or set "
            f"${BUCKET_ENV}.",
            file=sys.stderr,
        )
        return 2

    def report(fetched: dict[str, object]) -> None:
        print(
            f"Fetched version {fetched['version']} into {args.destination}.",
            flush=True,
        )

    try:
        watch(
            args.bucket,
            args.destination,
            prefix=args.prefix,
            interval=args.interval,
            on_fetch=report,
        )
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="describeat-match-artifacts",
        description="Publish and fetch the matcher's artefacts.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    publish_parser = sub.add_parser(
        "publish",
        help="Publish the checkpoint, the index and the catalogue file.",
    )
    publish_parser.add_argument("--model", required=True, help="The checkpoint to publish.")
    publish_parser.add_argument("--index", required=True, help="The index to publish.")
    publish_parser.add_argument(
        "--catalogue", required=True, help="The catalogue file to publish."
    )
    _add_common(publish_parser)
    publish_parser.set_defaults(handler=command_publish)

    fetch_parser = sub.add_parser(
        "fetch",
        help="Fetch the checkpoint, the index and the catalogue file.",
    )
    fetch_parser.add_argument(
        "--destination",
        required=True,
        help="The directory to fetch them into.",
    )
    _add_common(fetch_parser)
    fetch_parser.set_defaults(handler=command_fetch)

    watch_parser = sub.add_parser(
        "watch",
        help="Keep the artefacts up to date, fetching them again when they change.",
    )
    watch_parser.add_argument(
        "--destination",
        required=True,
        help="The directory to fetch them into.",
    )
    watch_parser.add_argument(
        "--interval",
        type=float,
        default=60.0,
        help="How long to wait between checks, in seconds (default 60).",
    )
    _add_common(watch_parser)
    watch_parser.set_defaults(handler=command_watch)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    sys.exit(main())
