"""Command-line interface for the DescribeAT match evaluation harness.

Commands, in the order you would normally use them:

``make-clips``  build a synthetic, labelled clip set from reference audio
``label``       align a real recording with its reference and cut labelled clips
``run``         put every clip in a manifest to a matcher
``score``       turn a run's answers into metrics
``compare``     decide whether a candidate beats a baseline
``presets``     list the degradation presets

Output is plain text written as sentences, so it reads properly through a
screen reader and pipes cleanly into a log. Every command that reports
results also takes ``--json``, for scripts and for an agent supervising a
training run.

Exit codes: 0 success (and, for ``compare``, the candidate passed); 1 the
candidate failed the comparison; 2 something went wrong.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .errors import MatchEvalError, ResultsError

EXIT_OK = 0
EXIT_FAILED_GATE = 1
EXIT_ERROR = 2

#: If set, sent as a bearer token to the matcher. Keeps tokens out of shell
#: history and out of results files.
TOKEN_ENV = "T2S_AUTH_TOKEN"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="describeat-match-eval",
        description=(
            "Measure how well a matcher finds the right title at the right moment, "
            "and how often it puts the wrong audio in a listener's ears."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # make-clips -----------------------------------------------------------
    make = sub.add_parser(
        "make-clips",
        help="Build a synthetic, labelled clip set from reference audio.",
        description=(
            "Cut clips from reference audio at random positions and degrade them with "
            "each chosen preset. Writes the clips and a manifest.csv to the output folder."
        ),
    )
    make.add_argument(
        "--reference", action="append", required=True, metavar="TITLE_ID=PATH",
        help="A title in the catalogue and the reference audio it was fingerprinted from. Repeat for each title.",
    )
    make.add_argument(
        "--negative", action="append", default=[], metavar="PATH",
        help="Audio from something NOT in the catalogue. Its clips should get no match. Repeatable.",
    )
    make.add_argument("-o", "--out-dir", required=True, help="Folder for the clips and manifest.")
    make.add_argument("-n", "--clips-per-title", type=int, default=10, help="Positions per title (default 10).")
    make.add_argument("--duration", type=float, default=10.0, help="Clip length in seconds (default 10, as the app records).")
    make.add_argument("--presets", default=None, help="Comma-separated preset names. See the presets command.")
    make.add_argument("--noise-file", help="A real background-noise recording to use instead of pink noise.")
    make.add_argument("--seed", type=int, default=0, help="Random seed, so the same command makes the same clips.")
    make.add_argument("--quiet", action="store_true", help="Do not list each clip as it is made.")

    # label ----------------------------------------------------------------
    label = sub.add_parser(
        "label",
        help="Align a real recording with its reference audio and cut labelled clips.",
        description=(
            "Find exactly where a real recording sits in a title, starting from your rough "
            "guess, then cut it into clips and add them to a manifest. Needs numpy."
        ),
    )
    label.add_argument("recording", help="The recording of the title playing.")
    label.add_argument("--title-id", required=True, help="The titleId of what was playing.")
    label.add_argument("--reference", required=True, help="The title's reference audio.")
    label.add_argument(
        "--approx-start", required=True,
        help="Roughly where in the title the recording starts: seconds, mm:ss or h:mm:ss.",
    )
    label.add_argument("--search", type=float, default=30.0, help="Search this many seconds either side of the guess (default 30).")
    label.add_argument("--clip-seconds", type=float, default=10.0, help="Clip length (default 10).")
    label.add_argument("--hop", type=float, default=None, help="Seconds between clip starts (default: the clip length).")
    label.add_argument("--min-peak-ratio", type=float, default=None, help="How clearly a clip must align to be kept (default 1.5).")
    label.add_argument("--out-dir", help="Write the clips here. Without it, only the alignment is reported.")
    label.add_argument("--manifest", help="Add the clips to this manifest, creating it if needed.")
    label.add_argument("--tags", default="", help='Extra tags, semicolon-separated, e.g. "noise:kitchen;device:pixel-7".')
    label.add_argument("--id-prefix", help="Prefix for clip IDs (default: the recording's file name).")
    label.add_argument("--json", action="store_true", help="Print the result as JSON.")

    # run ------------------------------------------------------------------
    run = sub.add_parser(
        "run",
        help="Put every clip in a manifest to a matcher.",
        description=(
            "Send each clip to the matcher, record its raw answers, then print a score. "
            f"If {TOKEN_ENV} is set, it is sent as a bearer token."
        ),
    )
    run.add_argument("--manifest", required=True, help="The clip manifest (CSV).")
    run.add_argument(
        "--matcher", required=True,
        help="An http(s):// URL of a /t2s/sync endpoint, or python:package.module:factory for an in-process model.",
    )
    run.add_argument("-o", "--out", required=True, help="Where to write the results (JSON Lines).")
    run.add_argument("--report", help="Also write the score report as JSON here.")
    run.add_argument("--header", action="append", default=[], metavar="NAME: VALUE", help="An extra HTTP header. Repeatable.")
    run.add_argument("--timeout", type=float, default=30.0, help="Seconds to wait for each answer (default 30).")
    run.add_argument("--limit", type=int, help="Only run the first N clips. Useful for a smoke test.")
    run.add_argument("--tag", action="append", default=[], help="Only run clips with this tag. Repeatable; all must match.")
    _add_scoring_options(run)
    run.add_argument("--quiet", action="store_true", help="Do not print a line per clip.")
    run.add_argument("--json", action="store_true", help="Print the score report as JSON.")

    # score ----------------------------------------------------------------
    score = sub.add_parser(
        "score",
        help="Score a results file.",
        description="Turn a run's raw answers into outcomes and metrics. Re-scoring never re-runs the matcher.",
    )
    score.add_argument("results", help="A results file written by the run command.")
    score.add_argument("-o", "--output", help="Also write the score report as JSON here.")
    _add_scoring_options(score)
    score.add_argument("--json", action="store_true", help="Print the score report as JSON.")

    # compare --------------------------------------------------------------
    compare = sub.add_parser(
        "compare",
        help="Decide whether a candidate matcher beats a baseline.",
        description=(
            "Compare two runs over the same clip set. Accepts score reports (.json) or results files "
            "(.jsonl). Exits 0 if the candidate passes, 1 if it fails, 2 if the runs cannot be compared."
        ),
    )
    compare.add_argument("baseline", help="The baseline's score report or results file.")
    compare.add_argument("candidate", help="The candidate's score report or results file.")
    compare.add_argument(
        "--min-gain", type=float, default=0.0,
        help="Required improvement in sync rate, in percentage points (default 0).",
    )
    compare.add_argument(
        "--max-harm-increase", type=float, default=0.0,
        help="Allowed rise in wrong syncs, false matches or errors, in percentage points (default 0).",
    )
    compare.add_argument(
        "--tolerance", type=float, default=None,
        help="Offset tolerance in seconds, used only when scoring results files (default 1.0).",
    )
    compare.add_argument("--json", action="store_true", help="Print the comparison as JSON.")

    # presets --------------------------------------------------------------
    presets = sub.add_parser("presets", help="List the degradation presets.")
    presets.add_argument("--json", action="store_true", help="Print the presets as JSON.")

    return parser


def _add_scoring_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--tolerance", type=float, default=None,
        help="How far from the right position still counts as in sync, in seconds (default 1.0).",
    )
    parser.add_argument(
        "--thresholds", default=None,
        help="Comma-separated confidence thresholds for the sweep (default 0.05 to 0.95).",
    )


def _scoring_kwargs(args: argparse.Namespace) -> dict:
    from .scoring import DEFAULT_TOLERANCE_SECONDS

    kwargs: dict = {"tolerance": DEFAULT_TOLERANCE_SECONDS if args.tolerance is None else args.tolerance}
    if kwargs["tolerance"] <= 0:
        raise MatchEvalError("The tolerance must be greater than zero.")
    if getattr(args, "thresholds", None):
        try:
            kwargs["thresholds"] = tuple(float(t) for t in args.thresholds.split(",") if t.strip())
        except ValueError as exc:
            raise MatchEvalError(f"{args.thresholds!r} is not a list of numbers.") from exc
    return kwargs


def _write_json(path: str | Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# Commands


def _cmd_make_clips(args: argparse.Namespace) -> int:
    from .clips import DEFAULT_PRESETS, NoiseSource, make_clip_set, resolve_presets

    references: dict[str, Path] = {}
    for entry in args.reference:
        title_id, sep, path = entry.partition("=")
        if not sep or not title_id.strip() or not path.strip():
            raise MatchEvalError(f"{entry!r} should be TITLE_ID=PATH.")
        if title_id.strip() in references:
            raise MatchEvalError(f"The title {title_id.strip()} is given more than once.")
        references[title_id.strip()] = Path(path.strip())

    for path in [*references.values(), *map(Path, args.negative)]:
        if not path.is_file():
            raise MatchEvalError(f"{path} does not exist.")
    if args.clips_per_title < 1 or args.duration <= 0:
        raise MatchEvalError("--clips-per-title and --duration must be positive.")

    presets = resolve_presets((args.presets or ",".join(DEFAULT_PRESETS)).split(","))
    noise = NoiseSource(Path(args.noise_file)) if args.noise_file else NoiseSource()

    def progress(clip):
        if not args.quiet:
            print(f"Made {clip.clip_id}", flush=True)

    manifest_path, clips = make_clip_set(
        references, Path(args.out_dir),
        clips_per_title=args.clips_per_title, duration=args.duration, presets=presets,
        negatives=[Path(p) for p in args.negative], seed=args.seed, noise=noise,
        on_progress=progress,
    )
    negatives = sum(1 for c in clips if c.is_negative)
    print(
        f"Wrote {len(clips)} clips ({len(clips) - negatives} in the catalogue, {negatives} not) "
        f"and the manifest {manifest_path}."
    )
    print("These are synthetic. Judge a matcher on real recordings too; see the label command.")
    return EXIT_OK


def _cmd_label(args: argparse.Namespace) -> int:
    from .label import DEFAULT_MIN_PEAK_RATIO, cut_slices, label_recording, parse_time
    from .manifest import read_manifest, write_manifest

    recording = Path(args.recording)
    reference = Path(args.reference)
    for path in (recording, reference):
        if not path.is_file():
            raise MatchEvalError(f"{path} does not exist.")
    if args.manifest and not args.out_dir:
        raise MatchEvalError("--manifest needs --out-dir, so there are clips to add to it.")

    min_ratio = DEFAULT_MIN_PEAK_RATIO if args.min_peak_ratio is None else args.min_peak_ratio
    anchor, slices = label_recording(
        recording, reference,
        approx_offset=parse_time(args.approx_start), search_seconds=args.search,
        clip_seconds=args.clip_seconds, hop_seconds=args.hop, min_peak_ratio=min_ratio,
    )

    clips = []
    if args.out_dir:
        clips = cut_slices(
            recording, slices, title_id=args.title_id, out_dir=Path(args.out_dir),
            clip_seconds=args.clip_seconds, tags=args.tags, id_prefix=args.id_prefix,
        )
        if args.manifest:
            manifest_path = Path(args.manifest)
            existing = read_manifest(manifest_path) if manifest_path.is_file() else []
            clashes = {c.clip_id for c in existing} & {c.clip_id for c in clips}
            if clashes:
                raise MatchEvalError(
                    f"The manifest already has clip(s) {', '.join(sorted(clashes))}. Use --id-prefix to keep them apart."
                )
            write_manifest(manifest_path, [*existing, *clips])

    if args.json:
        print(json.dumps({
            "recording": str(recording),
            "title_id": args.title_id,
            "recording_starts_at_seconds": round(anchor.offset_seconds, 3),
            "anchor_peak_ratio": round(anchor.peak_ratio, 3),
            "slices": [
                {
                    "index": s.index,
                    "recording_start_seconds": s.recording_start,
                    "title_offset_seconds": round(s.alignment.offset_seconds, 3),
                    "peak_ratio": round(s.alignment.peak_ratio, 3),
                    "reliable": s.reliable,
                }
                for s in slices
            ],
            "clips_written": [c.clip_id for c in clips],
        }, indent=2))
        return EXIT_OK

    print(f"The recording starts at {anchor.offset_seconds:.2f} s into the title (peak ratio {anchor.peak_ratio:.2f}).")
    reliable = sum(1 for s in slices if s.reliable)
    print(f"Slices aligned reliably: {reliable} of {len(slices)}.")
    for item in slices:
        state = "kept" if item.reliable else "left out, alignment unclear"
        print(
            f"  Slice {item.index} at {item.recording_start:.1f} s in the recording: title position "
            f"{item.alignment.offset_seconds:.2f} s, peak ratio {item.alignment.peak_ratio:.2f}, {state}."
        )
    if args.out_dir:
        print(f"Wrote {len(clips)} clips to {args.out_dir}.")
        if args.manifest:
            print(f"Added them to {args.manifest}.")
    return EXIT_OK


def _parse_headers(entries: Sequence[str]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for entry in entries:
        name, sep, value = entry.partition(":")
        if not sep or not name.strip():
            raise MatchEvalError(f"{entry!r} should be 'Name: value'.")
        headers[name.strip()] = value.strip()
    token = os.environ.get(TOKEN_ENV)
    if token and not any(name.lower() == "authorization" for name in headers):
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _cmd_run(args: argparse.Namespace) -> int:
    from .manifest import read_manifest
    from .matchers import load_matcher
    from .runner import run_evaluation
    from .scoring import ERROR, classify, format_report, score_results

    scoring = _scoring_kwargs(args)
    clips = read_manifest(args.manifest)
    if args.tag:
        clips = [c for c in clips if all(t in c.tags for t in args.tag)]
    if args.limit is not None:
        clips = clips[: max(0, args.limit)]
    if not clips:
        raise MatchEvalError("No clips are left to run after filtering.")

    matcher = load_matcher(args.matcher, headers=_parse_headers(args.header), timeout=args.timeout)
    label = Path(args.manifest).name
    if args.tag or args.limit is not None:
        label += " (filtered)"

    def progress(index, total, result):
        if args.quiet:
            return
        verdict = classify(result, tolerance=scoring["tolerance"])
        detail = ""
        if verdict.outcome == ERROR:
            detail = f": {result.error}"
        elif verdict.offset_error_seconds is not None:
            detail = f", offset error {verdict.offset_error_seconds:+.2f} s"
        print(
            f"Clip {index} of {total}, {result.clip.clip_id}: {verdict.outcome.replace('_', ' ')}{detail} "
            f"({result.latency_seconds:.2f} s).",
            file=sys.stderr if args.json else sys.stdout,
            flush=True,
        )

    info, results = run_evaluation(clips, matcher, args.out, manifest_label=label, on_progress=progress)
    report = score_results(info, results, **scoring)
    if args.report:
        _write_json(args.report, report)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("")
        print(format_report(report))
        print("")
        print(f"Raw answers are in {args.out}. Re-score them any time with the score command.")
    return EXIT_OK


def _cmd_score(args: argparse.Namespace) -> int:
    from .runner import load_results
    from .scoring import format_report, score_results

    info, results = load_results(args.results)
    if not results:
        raise ResultsError(f"{args.results} has no clip results.")
    report = score_results(info, results, **_scoring_kwargs(args))
    if args.output:
        _write_json(args.output, report)
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return EXIT_OK


def _load_report(path: str, tolerance: float | None) -> dict:
    from .runner import load_results
    from .scoring import DEFAULT_TOLERANCE_SECONDS, score_results

    file = Path(path)
    if not file.is_file():
        raise ResultsError(f"{file} does not exist.")
    if file.suffix.lower() == ".jsonl":
        info, results = load_results(file)
        return score_results(info, results, tolerance=tolerance or DEFAULT_TOLERANCE_SECONDS)
    try:
        report = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ResultsError(f"{file} is not valid JSON.") from exc
    if tolerance is not None and report.get("settings", {}).get("tolerance_seconds") != tolerance:
        raise ResultsError(
            f"{file} was scored with a different tolerance. Re-score it, or pass the results file instead."
        )
    return report


def _cmd_compare(args: argparse.Namespace) -> int:
    from .compare import NOT_COMPARABLE, PASS, compare_reports, format_comparison

    baseline = _load_report(args.baseline, args.tolerance)
    candidate = _load_report(args.candidate, args.tolerance)
    result = compare_reports(
        baseline, candidate,
        min_gain=args.min_gain / 100, max_harm_increase=args.max_harm_increase / 100,
    )
    print(json.dumps(result, indent=2) if args.json else format_comparison(result))
    if result["verdict"] == PASS:
        return EXIT_OK
    if result["verdict"] == NOT_COMPARABLE:
        return EXIT_ERROR
    return EXIT_FAILED_GATE


def _cmd_presets(args: argparse.Namespace) -> int:
    from .clips import DEFAULT_PRESETS, PRESETS

    if args.json:
        print(json.dumps(
            [
                {
                    "name": p.name, "description": p.description, "default": p.name in DEFAULT_PRESETS,
                    "speed": p.speed, "noise_snr_db": p.noise_snr_db, "bitrate": p.bitrate,
                }
                for p in PRESETS.values()
            ],
            indent=2,
        ))
        return EXIT_OK
    for preset in PRESETS.values():
        marker = " Used by default." if preset.name in DEFAULT_PRESETS else ""
        print(f"{preset.name}: {preset.description}{marker}")
    return EXIT_OK


_COMMANDS = {
    "make-clips": _cmd_make_clips,
    "label": _cmd_label,
    "run": _cmd_run,
    "score": _cmd_score,
    "compare": _cmd_compare,
    "presets": _cmd_presets,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return _COMMANDS[args.command](args)
    except MatchEvalError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("Stopped. Any results written so far are kept.", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
