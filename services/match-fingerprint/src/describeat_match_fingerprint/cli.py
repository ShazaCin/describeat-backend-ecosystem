"""The fingerprinter's command line.

Three commands:

``describeat-match-fingerprint add``
    Fingerprint one title and add it to the index.

``describeat-match-fingerprint remove``
    Take one title out of the index.

``describeat-match-fingerprint status``
    Report what the index holds.

Output is plain text written as sentences, so it reads properly through
a screen reader and pipes cleanly into a log. Every command takes
``--json`` as well, for scripts and for an agent supervising an upload.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_ERROR = 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="describeat-match-fingerprint",
        description=(
            "Fingerprint a title's reference audio and add it to the "
            "catalogue index, so a new title is matchable without "
            "re-indexing the whole catalogue."
        ),
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    add = sub.add_parser(
        "add",
        help="Fingerprint a title and add it to the index.",
        description="Embed one title's reference audio and add it to the index.",
    )
    add.add_argument("--title-id", required=True, help="The key this title is known by in the index.")
    add.add_argument("--reference", required=True, help="The title's reference audio.")
    add.add_argument("--model", required=True, help="The checkpoint to embed with.")
    add.add_argument("--index", required=True, help="The catalogue index to add to.")
    add.add_argument("--catalogue", help="The catalogue file to add the title to.")
    add.add_argument("--title-uuid", help="The app's titleId for this title. Needed for a new title.")
    add.add_argument("--song-id", type=int, default=0, help="The app's integer id for this title.")
    add.add_argument("--title-name", default="", help="The title's name, for the operator's benefit.")
    add.add_argument("--device", default="cpu", help="cuda or cpu (default cpu).")
    add.add_argument("--json", action="store_true")

    remove = sub.add_parser(
        "remove",
        help="Take a title out of the index.",
        description="Remove one title from the catalogue index.",
    )
    remove.add_argument("--title-id", required=True, help="The key this title is known by in the index.")
    remove.add_argument("--index", required=True, help="The catalogue index to change.")
    remove.add_argument(
        "--catalogue",
        help=(
            "The catalogue file to change as well. A withdrawn title is "
            "taken out of it, so the two agree on which titles exist."
        ),
    )
    remove.add_argument("--json", action="store_true")

    status = sub.add_parser(
        "status",
        help="Report what the index holds.",
        description="Report the titles, patches and shape of the catalogue index.",
    )
    status.add_argument("--index", required=True, help="The catalogue index to read.")
    status.add_argument("--json", action="store_true")

    return parser


def _cmd_add(args: argparse.Namespace) -> int:
    from .catalogue import Catalogue, CatalogueError
    from .fingerprinter import FingerprintError, add_title

    catalogue = None
    catalogue_path = Path(args.catalogue) if args.catalogue else None

    if catalogue_path is not None:
        try:
            catalogue = Catalogue.load(catalogue_path)
        except CatalogueError as exc:
            print(f"Could not read the catalogue file: {exc}", file=sys.stderr)
            return EXIT_ERROR

        # A title that is already in the catalogue keeps its title id. A
        # new one needs one, because the app looks the title up by it.
        existing = catalogue.get(args.title_id)
        if existing is not None and not args.title_uuid:
            args.title_uuid = existing.title_id
            args.song_id = args.song_id or existing.song_id
            args.title_name = args.title_name or existing.name
        elif not args.title_uuid:
            print(
                "A new title needs --title-uuid, the id the app looks the "
                "title up by. Without it the listener's app cannot find it.",
                file=sys.stderr,
            )
            return EXIT_ERROR

    # The catalogue file is written **before** the index, and the order
    # matters.
    #
    # The matcher reads both files, and it answers with the title id
    # from the catalogue file. If the index were written first there
    # would be a moment when the matcher knew a title that the
    # catalogue file did not describe yet, and it would answer with
    # the index key as the title id. The app looks a title up by its
    # title id, so it would find nothing and the sync would land
    # nowhere — silently, because nothing failed.
    #
    # Writing the catalogue first makes the gap harmless: a title in
    # the catalogue file that the index does not know about yet is
    # simply not matchable, which is what a title that has not arrived
    # should look like.
    #
    # The catalogue file is written first because the title id cannot
    # be derived from the audio. It has to be supplied, and a failure
    # to write it leaves the index untouched — which is the right way
    # round, because an index entry with no title id cannot be used by
    # anybody.
    #
    # If the index cannot be written, the catalogue file is put back
    # the way it was, so the two always agree on which titles exist.
    original_catalogue = catalogue

    if catalogue is not None and catalogue_path is not None and args.title_uuid:
        catalogue = catalogue.with_title(
            args.title_id,
            title_id=args.title_uuid,
            song_id=args.song_id,
            name=args.title_name,
        )
        catalogue.save(catalogue_path)

    try:
        report = add_title(
            args.title_id,
            Path(args.reference),
            Path(args.model),
            Path(args.index),
            device=args.device,
            catalogue=catalogue,
        )
    except FingerprintError as exc:
        if (
            catalogue is not None
            and catalogue_path is not None
            and original_catalogue is not None
            and original_catalogue is not catalogue
        ):
            original_catalogue.save(catalogue_path)
        print(f"Could not fingerprint the title: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if catalogue is not None and catalogue_path is not None and args.title_uuid:
        report["catalogue"] = str(catalogue_path)
    if args.json:
        print(json.dumps(report, indent=2))
        return EXIT_OK

    if report["replaced"]:
        print(
            f"Replaced {args.title_id} in the index. It now holds "
            f"{report['titles']} title(s)."
        )
    else:
        print(
            f"Added {args.title_id} to the index, with {report['patches']} "
            f"patch(es). The index now holds {report['titles']} title(s)."
        )
    if report.get("catalogue"):
        print(f"The catalogue file was updated with the title id for {args.title_id}.")
    if report.get("warning"):
        print(report["warning"], file=sys.stderr)
    return EXIT_OK


def _cmd_remove(args: argparse.Namespace) -> int:
    from .catalogue import Catalogue, CatalogueError
    from .fingerprinter import FingerprintError, remove_title

    catalogue = None
    catalogue_path = Path(args.catalogue) if args.catalogue else None

    if catalogue_path is not None:
        try:
            catalogue = Catalogue.load(catalogue_path)
        except CatalogueError as exc:
            print(f"Could not read the catalogue file: {exc}", file=sys.stderr)
            return EXIT_ERROR

    try:
        report = remove_title(
            args.title_id,
            Path(args.index),
            catalogue=catalogue,
            catalogue_path=catalogue_path,
        )
    except FingerprintError as exc:
        print(f"Could not remove the title: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.json:
        print(json.dumps(report, indent=2))
        return EXIT_OK

    print(
        f"Removed {args.title_id} from the index. It now holds "
        f"{report['titles']} title(s)."
    )
    if report.get("catalogue_removed"):
        print(f"The catalogue file no longer describes {args.title_id}.")
    return EXIT_OK


def _cmd_status(args: argparse.Namespace) -> int:
    from .fingerprinter import FingerprintError, describe_index

    try:
        report = describe_index(Path(args.index))
    except FingerprintError as exc:
        print(f"Could not read the index: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if args.json:
        print(json.dumps(report, indent=2))
        return EXIT_OK

    print(f"The index holds {report['titles']} title(s) and {report['patches']} patch(es).")
    print(
        f"Each embedding is {report['embedding_dim']} dimensions, and the "
        f"patches step by {report['stride_seconds']:.2f} seconds."
    )
    print("The titles are:")
    for title_id in report["title_ids"]:
        print(f"  {title_id}")
    return EXIT_OK


_COMMANDS = {
    "add": _cmd_add,
    "remove": _cmd_remove,
    "status": _cmd_status,
}


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return _COMMANDS[args.command](args)
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
