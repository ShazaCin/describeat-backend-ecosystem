"""Running a matcher over a manifest, and storing what it said.

Results are written as JSON Lines, one line per clip, flushed as they arrive.
If a long run is interrupted, everything up to that point is kept and can
still be scored. The first line describes the run itself: which matcher,
which clip set, and when.

Results store *raw answers*, not verdicts. Scoring happens afterwards, so the
same run can be re-scored with a different offset tolerance or confidence
threshold without asking the matcher again.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from . import __version__
from .errors import MatchEvalError, ResultsError
from .manifest import Clip, manifest_digest
from .matchers import Matcher, MatchResponse


@dataclass(frozen=True)
class ClipResult:
    """What happened when one clip was put to the matcher."""

    clip: Clip
    response: MatchResponse | None
    error: str | None
    latency_seconds: float

    def describe(self) -> dict:
        return {
            "type": "clip",
            "clip": self.clip.describe(),
            "response": self.response.describe() if self.response else None,
            "error": self.error,
            "latency_seconds": round(self.latency_seconds, 4),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ClipResult":
        response = data.get("response")
        return cls(
            clip=Clip.from_dict(data["clip"]),
            response=MatchResponse.from_dict(response) if response else None,
            error=data.get("error"),
            latency_seconds=float(data.get("latency_seconds") or 0.0),
        )


@dataclass(frozen=True)
class RunInfo:
    """The header of a results file."""

    matcher: str
    manifest: str
    manifest_digest: str
    clip_count: int
    started_at: str
    tool_version: str = __version__

    def describe(self) -> dict:
        return {
            "type": "run",
            "matcher": self.matcher,
            "manifest": self.manifest,
            "manifest_digest": self.manifest_digest,
            "clip_count": self.clip_count,
            "started_at": self.started_at,
            "tool_version": self.tool_version,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RunInfo":
        return cls(
            matcher=str(data.get("matcher", "unknown")),
            manifest=str(data.get("manifest", "")),
            manifest_digest=str(data.get("manifest_digest", "")),
            clip_count=int(data.get("clip_count", 0)),
            started_at=str(data.get("started_at", "")),
            tool_version=str(data.get("tool_version", "")),
        )


ProgressCallback = Callable[[int, int, ClipResult], None]


def run_evaluation(
    clips: Sequence[Clip],
    matcher: Matcher,
    out_path: Path | str,
    *,
    manifest_label: str = "",
    on_progress: ProgressCallback | None = None,
) -> tuple[RunInfo, list[ClipResult]]:
    """Put every clip to ``matcher`` and write the answers to ``out_path``.

    A failure on one clip -- an HTTP error, a crash inside a model -- is
    recorded against that clip and the run carries on. Errors count as
    failures when scored, so a flaky matcher cannot look better by erroring
    on its hardest clips.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    info = RunInfo(
        matcher=str(getattr(matcher, "name", "") or type(matcher).__name__),
        manifest=manifest_label,
        manifest_digest=manifest_digest(clips),
        clip_count=len(clips),
        started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )

    results: list[ClipResult] = []
    with out_path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(info.describe()) + "\n")
        handle.flush()

        for index, clip in enumerate(clips, start=1):
            result = _evaluate_clip(matcher, clip)
            results.append(result)
            handle.write(json.dumps(result.describe()) + "\n")
            handle.flush()
            if on_progress:
                on_progress(index, len(clips), result)

    return info, results


def _evaluate_clip(matcher: Matcher, clip: Clip) -> ClipResult:
    if not clip.audio_path.is_file():
        return ClipResult(clip, None, f"Audio file not found: {clip.audio_path}", 0.0)

    started = time.perf_counter()
    try:
        response = matcher.match(clip.audio_path)
        if not isinstance(response, MatchResponse):
            raise MatchEvalError(
                f"The matcher returned {type(response).__name__}, not a MatchResponse."
            )
        error = None
    except MatchEvalError as exc:
        response, error = None, str(exc)
    except Exception as exc:  # noqa: BLE001 - a model crash must not end the run
        response, error = None, f"{type(exc).__name__}: {exc}"
    elapsed = time.perf_counter() - started
    return ClipResult(clip, response, error, elapsed)


def load_results(path: Path | str) -> tuple[RunInfo, list[ClipResult]]:
    """Read a results file written by :func:`run_evaluation`."""
    path = Path(path)
    if not path.is_file():
        raise ResultsError(f"The results file {path} does not exist.")

    info: RunInfo | None = None
    results: list[ClipResult] = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError as exc:
                # A run killed mid-write leaves a partial last line; keep the rest.
                if _is_last_line(path, line_number):
                    break
                raise ResultsError(f"{path.name}, line {line_number}: not valid JSON.") from exc
            kind = data.get("type")
            if kind == "run":
                info = RunInfo.from_dict(data)
            elif kind == "clip":
                try:
                    results.append(ClipResult.from_dict(data))
                except (KeyError, TypeError, ValueError) as exc:
                    raise ResultsError(f"{path.name}, line {line_number}: malformed clip result.") from exc

    if info is None:
        raise ResultsError(f"{path} has no run header. Was it written by this tool?")
    return info, results


def _is_last_line(path: Path, line_number: int) -> bool:
    with path.open(encoding="utf-8") as handle:
        return sum(1 for _ in handle) == line_number
