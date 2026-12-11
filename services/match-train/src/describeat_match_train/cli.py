"""The command line for training and evaluating the matcher.

Commands, in the order they are used:

``catalogue``  build a catalogue of reference audio from a folder of recordings
``train``      train the encoder and write a checkpoint
``index``      index a catalogue so it can be searched
``evaluate``   score a checkpoint against a labelled clip set
``validate``   report how a checkpoint does on held-out damaged audio

Output is plain text written as sentences, so it reads properly through a
screen reader and pipes cleanly into a log. Every command takes ``--json``
as well, for scripts and for an agent supervising a training run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

EXIT_OK = 0
EXIT_ERROR = 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="describeat-match-train",
        description="Train and evaluate a noise-robust audio matcher for DescribeAT.",
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    catalogue = sub.add_parser(
        "catalogue",
        help="Build a catalogue of reference audio.",
        description="Cut a folder of recordings into per-title reference WAV files.",
    )
    catalogue.add_argument("--source", required=True, help="Folder of recordings to cut up.")
    catalogue.add_argument("--out-dir", required=True, help="Where to write the reference WAV files.")
    catalogue.add_argument("--title-id", required=True, help="The title id these recordings belong to.")
    catalogue.add_argument("--seconds", type=float, default=600.0, help="Seconds of reference audio per title (default 600).")
    catalogue.add_argument("--json", action="store_true")

    train = sub.add_parser(
        "train",
        help="Train the encoder.",
        description="Train the embedding model against degraded audio.",
    )
    train.add_argument("--catalogue", required=True, help="Folder of reference WAV files, one per title.")
    train.add_argument("--out", required=True, help="Where to write the checkpoint.")
    train.add_argument("--steps", type=int, default=2000, help="Training steps (default 2000).")
    train.add_argument("--batch-size", type=int, default=32, help="Clips per step (default 32).")
    train.add_argument("--learning-rate", type=float, default=1e-3, help="Learning rate (default 0.001).")
    train.add_argument("--temperature", type=float, default=0.1, help="Contrastive temperature (default 0.1).")
    train.add_argument("--seed", type=int, default=0, help="Random seed (default 0).")
    train.add_argument("--titles-per-batch", type=int, default=8, help="Titles per training batch (default 8). Each is sampled at several positions, so the batch holds same-title negatives.")
    train.add_argument("--device", default="cuda", help="cuda or cpu (default cuda).")
    train.add_argument("--validation-catalogue", help="Folder of held-out reference WAV files.")
    train.add_argument("--validation-every", type=int, default=250, help="Validate every N steps (default 250).")
    train.add_argument("--json", action="store_true")

    index = sub.add_parser(
        "index",
        help="Index a catalogue.",
        description="Embed every patch of every title, so a clip can be matched against them.",
    )
    index.add_argument("--catalogue", required=True, help="Folder of reference WAV files, one per title.")
    index.add_argument("--model", required=True, help="The checkpoint to embed with.")
    index.add_argument("--out", required=True, help="Where to write the index.")
    index.add_argument("--device", default="cuda", help="cuda or cpu (default cuda).")
    index.add_argument("--json", action="store_true")

    evaluate = sub.add_parser(
        "evaluate",
        help="Score a checkpoint against a labelled clip set.",
        description="Match every clip in a manifest against the catalogue, and report what was found.",
    )
    evaluate.add_argument("--manifest", required=True, help="The clip manifest (CSV).")
    evaluate.add_argument("--model", required=True, help="The checkpoint to use.")
    evaluate.add_argument("--index", required=True, help="The catalogue index to search.")
    evaluate.add_argument("--tolerance", type=float, default=1.0, help="Offset tolerance in seconds (default 1.0).")
    evaluate.add_argument("--device", default="cuda", help="cuda or cpu (default cuda).")
    evaluate.add_argument("--json", action="store_true")

    validate = sub.add_parser(
        "validate",
        help="Report how a checkpoint does on held-out damaged audio.",
        description="Damage held-out audio the way a living room does, and see whether the model still finds it.",
    )
    validate.add_argument("--catalogue", required=True, help="Folder of held-out reference WAV files.")
    validate.add_argument("--model", required=True, help="The checkpoint to use.")
    validate.add_argument("--clips", type=int, default=64, help="Clips to test (default 64).")
    validate.add_argument("--device", default="cuda", help="cuda or cpu (default cuda).")
    validate.add_argument("--json", action="store_true")

    return parser


def _cmd_catalogue(args: argparse.Namespace) -> int:
    """Cut a folder of recordings into one reference file per title."""
    from . import audio

    source = Path(args.source)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    recordings = sorted(
        path for path in source.rglob("*") if path.suffix.lower() in (".wav", ".mp3", ".m4a", ".flac", ".ogg")
    )
    if not recordings:
        raise SystemExit(f"No recordings found in {source}.")

    target_samples = int(args.seconds * audio.SAMPLE_RATE)
    collected = []
    for path in recordings:
        samples = audio.load_wav(path)
        collected.append(samples)
        if sum(len(part) for part in collected) >= target_samples:
            break

    joined = np.concatenate(collected) if collected else np.zeros(0, dtype=np.float32)
    out_path = out_dir / f"{args.title_id}.wav"
    audio.write_wav(out_path, joined)

    duration = len(joined) / audio.SAMPLE_RATE
    if args.json:
        print(json.dumps({
            "title_id": args.title_id,
            "path": str(out_path),
            "duration_seconds": round(duration, 3),
            "source_recordings": len(recordings),
        }, indent=2))
        return EXIT_OK

    print(f"Wrote {duration:.1f} seconds of reference audio for {args.title_id} to {out_path}.")
    print(f"It was cut from {len(recordings)} recording(s) in {source}.")
    return EXIT_OK


def _cmd_train(args: argparse.Namespace) -> int:
    from .catalogue import Catalogue
    from .train import TrainingConfig, train

    catalogue = Catalogue.from_directory(args.catalogue)
    if not catalogue.titles:
        raise SystemExit(f"No WAV files found in {args.catalogue}.")

    validation_catalogue = None
    if args.validation_catalogue:
        validation_catalogue = Catalogue.from_directory(args.validation_catalogue)
        if not validation_catalogue.titles:
            raise SystemExit(f"No WAV files found in {args.validation_catalogue}.")

    config = TrainingConfig(
        steps=args.steps,
        batch_size=args.batch_size,
        learning_rate=args.learning_rate,
        temperature=args.temperature,
        seed=args.seed,
        device=args.device,
        validation_every=args.validation_every,
        titles_per_batch=args.titles_per_batch,
    )

    def progress(step, total, loss, elapsed, validation=None, phase=None):
        if phase:
            print(f"Step {step} of {total}: {phase}.", flush=True)
        elif validation is not None:
            print(
                f"Step {step} of {total}: loss {loss:.4f}. Validation: title "
                f"{validation.title_accuracy * 100:.1f} percent, title and position "
                f"{validation.offset_accuracy * 100:.1f} percent. Checkpoint written.",
                flush=True,
            )
        else:
            print(f"Step {step} of {total}: loss {loss:.4f} ({elapsed:.0f} s elapsed).", flush=True)

    out_path = train(
        catalogue,
        config,
        output_path=args.out,
        validation_catalogue=validation_catalogue,
        progress=progress,
    )

    if args.json:
        print(json.dumps({
            "checkpoint": str(out_path),
            "titles": len(catalogue.titles),
            "steps": config.steps,
        }, indent=2))
    else:
        print(f"Wrote the checkpoint to {out_path}.")
    return EXIT_OK


def _cmd_index(args: argparse.Namespace) -> int:
    from .index import build_index
    from .model import load_checkpoint

    catalogue_dir = Path(args.catalogue)
    references = {path.stem: path for path in sorted(catalogue_dir.glob("*.wav"))}
    if not references:
        raise SystemExit(f"No WAV files found in {catalogue_dir}.")

    device = args.device
    model, _ = load_checkpoint(args.model, device=device)
    index = build_index(references, model, device=device)

    out_path = index.save(args.out)
    if args.json:
        print(json.dumps({
            "index": str(out_path),
            "titles": len(index.titles),
            "patches": sum(t.patch_count for t in index.titles),
            "embedding_dim": index.embedding_dim,
        }, indent=2))
    else:
        patches = sum(t.patch_count for t in index.titles)
        print(f"Indexed {len(index.titles)} title(s) and {patches} patch(es) into {out_path}.")
    return EXIT_OK


def _cmd_evaluate(args: argparse.Namespace) -> int:
    from describeat_match_eval.manifest import read_manifest

    from . import audio
    from .index import CatalogueIndex, match_clip
    from .model import load_checkpoint

    device = args.device
    model, _ = load_checkpoint(args.model, device=device)
    index = CatalogueIndex.load(args.index, device=device)

    clips = read_manifest(args.manifest)
    title_correct = 0
    offset_correct = 0
    positives = 0
    negatives = 0
    false_matches = 0

    for clip in clips:
        waveform = audio.load_wav(clip.audio_path)
        mel = audio.log_mel(audio.to_tensor(waveform, device=device), device=device)
        patches = audio.patches_from_mel(mel, frames=audio.PATCH_FRAMES, stride=audio.PATCH_STRIDE)
        if patches.shape[1] == 0:
            continue

        with __import__("torch").no_grad():
            ranked = match_clip(model, patches[0], index, device=device, top_k=5)

        if clip.is_negative:
            negatives += 1
            if ranked and ranked[0][2] > 0.0:
                false_matches += 1
            continue

        positives += 1
        if not ranked:
            continue
        best_title, best_offset, _ = ranked[0]
        if best_title == clip.expected_title_id:
            title_correct += 1
            expected = clip.expected_offset_seconds or 0.0
            if abs(best_offset - expected) <= args.tolerance:
                offset_correct += 1

    result = {
        "clips": len(clips),
        "positives": positives,
        "negatives": negatives,
        "title_accuracy": (title_correct / positives) if positives else None,
        "offset_accuracy": (offset_correct / positives) if positives else None,
        "false_matches": false_matches,
    }

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Scored {len(clips)} clip(s): {positives} in the catalogue, {negatives} not.")
        if positives:
            print(f"Right title: {title_correct} of {positives} ({title_correct / positives * 100:.1f} percent).")
            print(f"Right title and position: {offset_correct} of {positives} ({offset_correct / positives * 100:.1f} percent).")
        if negatives:
            print(f"False matches on audio not in the catalogue: {false_matches} of {negatives}.")
    return EXIT_OK


def _cmd_validate(args: argparse.Namespace) -> int:
    import torch

    from .catalogue import Catalogue
    from .index import CatalogueIndex
    from .model import load_checkpoint
    from .train import validate

    device = args.device
    model, _ = load_checkpoint(args.model, device=device)
    catalogue = Catalogue.from_directory(args.catalogue)
    if not catalogue.titles:
        raise SystemExit(f"No WAV files found in {args.catalogue}.")

    generator = torch.Generator(device=torch.device(device if torch.cuda.is_available() else "cpu"))
    generator.manual_seed(0)

    result = validate(
        model, catalogue,
        device=torch.device(device if torch.cuda.is_available() else "cpu"),
        generator=generator, clips=args.clips,
    )

    if args.json:
        print(json.dumps({
            "title_accuracy": result.title_accuracy,
            "offset_accuracy": result.offset_accuracy,
            "mean_score": result.mean_score,
            "per_degradation": result.per_degradation,
        }, indent=2))
    else:
        print(result.describe())
    return EXIT_OK


_COMMANDS = {
    "catalogue": _cmd_catalogue,
    "train": _cmd_train,
    "index": _cmd_index,
    "evaluate": _cmd_evaluate,
    "validate": _cmd_validate,
}


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return _COMMANDS[args.command](args)
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    import numpy as np

    sys.exit(main())
