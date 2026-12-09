"""The clip manifest: which recordings to test, and what the right answer is.

A manifest is a CSV file with one row per clip::

    clip_id,audio_path,expected_title_id,expected_offset_seconds,tags,notes
    kitchen-001,clips/kitchen-001.mp3,2b237778-...,3227.730,source:real;noise:kitchen,
    other-show-001,clips/other-001.mp3,,,source:real;negative,Not in the catalogue

``expected_offset_seconds`` is the position in the title's timeline at the
moment the clip *starts*. That is the same meaning the app gives to the
matcher's ``offset_seconds``: it adds the time elapsed since recording began
and seeks the AD track there.

A row with no ``expected_title_id`` is a *negative*: audio from something
that is not in the catalogue. The right answer for a negative is "no match",
and an automatic match on one is a false match.

``tags`` are semicolon-separated labels such as ``noise:kitchen`` or
``device:pixel-7``. The score report breaks every metric down by tag, which
is how you find out *where* a matcher fails rather than just how often.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .errors import ManifestError

FIELDS = (
    "clip_id",
    "audio_path",
    "expected_title_id",
    "expected_offset_seconds",
    "tags",
    "notes",
)

REQUIRED_FIELDS = FIELDS[:4]


@dataclass(frozen=True)
class Clip:
    """One test recording and its known answer."""

    clip_id: str
    audio_path: Path
    expected_title_id: str | None
    expected_offset_seconds: float | None
    tags: tuple[str, ...] = field(default_factory=tuple)
    notes: str = ""

    @property
    def is_negative(self) -> bool:
        """True when the clip comes from something outside the catalogue."""
        return self.expected_title_id is None

    def describe(self) -> dict:
        """Return the clip as plain JSON-serialisable data."""
        return {
            "clip_id": self.clip_id,
            "audio_path": str(self.audio_path),
            "expected_title_id": self.expected_title_id,
            "expected_offset_seconds": self.expected_offset_seconds,
            "tags": list(self.tags),
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Clip":
        """Rebuild a clip from :meth:`describe` output."""
        offset = data.get("expected_offset_seconds")
        return cls(
            clip_id=str(data["clip_id"]),
            audio_path=Path(data["audio_path"]),
            expected_title_id=data.get("expected_title_id") or None,
            expected_offset_seconds=None if offset is None else float(offset),
            tags=tuple(data.get("tags") or ()),
            notes=data.get("notes") or "",
        )


def parse_tags(text: str) -> tuple[str, ...]:
    """Split a semicolon-separated tag string, dropping blanks and duplicates."""
    seen: list[str] = []
    for part in (text or "").split(";"):
        tag = part.strip()
        if tag and tag not in seen:
            seen.append(tag)
    return tuple(seen)


def read_manifest(path: Path | str) -> list[Clip]:
    """Read and validate a manifest.

    Relative audio paths are resolved against the manifest's own folder, so
    a manifest and its clips can be moved together.
    """
    path = Path(path)
    if not path.is_file():
        raise ManifestError(f"The manifest {path} does not exist.")

    base = path.parent
    clips: list[Clip] = []
    seen_ids: set[str] = set()

    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames or []
        missing = [name for name in REQUIRED_FIELDS if name not in header]
        if missing:
            raise ManifestError(
                f"The manifest {path} is missing the column(s): {', '.join(missing)}. "
                f"The header must include: {', '.join(FIELDS)}."
            )

        for line_number, row in enumerate(reader, start=2):
            clips.append(_parse_row(row, line_number, base, seen_ids, path))

    if not clips:
        raise ManifestError(f"The manifest {path} has no clips.")
    return clips


def _parse_row(row: dict, line_number: int, base: Path, seen_ids: set[str], path: Path) -> Clip:
    where = f"{path.name}, line {line_number}"

    clip_id = (row.get("clip_id") or "").strip()
    if not clip_id:
        raise ManifestError(f"{where}: clip_id is empty.")
    if clip_id in seen_ids:
        raise ManifestError(f"{where}: clip_id {clip_id!r} appears more than once.")
    seen_ids.add(clip_id)

    audio_text = (row.get("audio_path") or "").strip()
    if not audio_text:
        raise ManifestError(f"{where}: audio_path is empty.")
    audio_path = Path(audio_text)
    if not audio_path.is_absolute():
        audio_path = base / audio_path

    title_id = (row.get("expected_title_id") or "").strip() or None
    offset_text = (row.get("expected_offset_seconds") or "").strip()

    if title_id is None:
        if offset_text:
            raise ManifestError(
                f"{where}: an offset is given without a title. Leave both empty for a "
                f"clip that is not in the catalogue."
            )
        offset = None
    else:
        if not offset_text:
            raise ManifestError(f"{where}: expected_offset_seconds is required when a title is given.")
        try:
            offset = float(offset_text)
        except ValueError as exc:
            raise ManifestError(f"{where}: expected_offset_seconds {offset_text!r} is not a number.") from exc
        if offset < 0:
            raise ManifestError(f"{where}: expected_offset_seconds cannot be negative.")

    return Clip(
        clip_id=clip_id,
        audio_path=audio_path,
        expected_title_id=title_id,
        expected_offset_seconds=offset,
        tags=parse_tags(row.get("tags") or ""),
        notes=(row.get("notes") or "").strip(),
    )


def write_manifest(path: Path | str, clips: Iterable[Clip]) -> Path:
    """Write clips to a manifest, with audio paths relative to it where possible."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    base = path.parent.resolve()

    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        for clip in clips:
            writer.writerow(
                {
                    "clip_id": clip.clip_id,
                    "audio_path": _relative(clip.audio_path, base),
                    "expected_title_id": clip.expected_title_id or "",
                    "expected_offset_seconds": (
                        "" if clip.expected_offset_seconds is None else f"{clip.expected_offset_seconds:.3f}"
                    ),
                    "tags": ";".join(clip.tags),
                    "notes": clip.notes,
                }
            )
    return path


def _relative(audio_path: Path, base: Path) -> str:
    try:
        return Path(os.path.relpath(audio_path.resolve(), base)).as_posix()
    except ValueError:
        # Different drives on Windows: no relative path exists.
        return audio_path.resolve().as_posix()


def manifest_digest(clips: Iterable[Clip]) -> str:
    """Return a fingerprint of the *questions* in a clip set.

    Two runs can only be compared if they answered the same questions, so
    this hashes the clip IDs and their expected answers -- not the file
    paths, which differ between machines.
    """
    canonical = sorted(
        (clip.clip_id, clip.expected_title_id or "", round(clip.expected_offset_seconds or 0.0, 3))
        for clip in clips
    )
    payload = json.dumps(canonical, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]
