"""Labelling real recordings: finding exactly where in the title they start.

A real test recording is made by playing a title on a TV and recording it
on a phone across the room. You know roughly where you started (from the
player's clock), but a label that is two seconds out would wrongly fail a
matcher that got it right.

This module finds the exact position. It is allowed to cheat in a way a
matcher is not: it already knows the title, and it only searches a window
around your rough guess. That makes it reliable on audio that a matcher
would find hard, and it means the labels are not produced by any of the
matchers under test.

Long recordings are cut into clips, and each clip is aligned on its own.
That copes with pauses, adverts and slow drift in the playback clock.

How the alignment works: both signals are reduced to 8 kHz, and for each
10 ms frame the *rise* in energy is measured in sixteen frequency bands
between 300 Hz and 3.4 kHz -- roughly, where things start. Those onset
patterns survive room echo and cheap speakers far better than the raw
waveform does. Cross-correlating them over the search window gives a peak
at the right position. The height of that peak against the next-best peak
elsewhere is the **peak ratio**: a clip whose peak does not stand out is
reported as unreliable and left out of the manifest.

This needs numpy (``pip install "describeat-match-eval[label]"``).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import media
from .errors import LabelError
from .manifest import Clip, parse_tags

ANALYSIS_RATE = 8000
FRAME = 512
HOP = 80  # 10 ms at 8 kHz
BANDS = 16
LOW_HZ = 300.0
HIGH_HZ = 3400.0

#: A clip is only trusted if its alignment peak is this many times higher
#: than the best peak more than half a second away.
DEFAULT_MIN_PEAK_RATIO = 1.5

#: Peaks closer than this to the best one are treated as the same peak.
_EXCLUSION_SECONDS = 0.5


def _numpy():
    try:
        import numpy
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise LabelError(
            'Labelling needs numpy. Install it with: pip install "describeat-match-eval[label]"'
        ) from exc
    return numpy


@dataclass(frozen=True)
class Alignment:
    """Where a stretch of recording sits in the reference."""

    offset_seconds: float
    peak_ratio: float
    score: float

    def reliable(self, min_peak_ratio: float = DEFAULT_MIN_PEAK_RATIO) -> bool:
        return self.peak_ratio >= min_peak_ratio


def parse_time(text: str) -> float:
    """Parse ``754``, ``754.5``, ``12:34`` or ``1:02:03.5`` into seconds."""
    text = text.strip()
    try:
        parts = [float(p) for p in text.split(":")]
    except ValueError as exc:
        raise LabelError(f"{text!r} is not a time. Use seconds, mm:ss or h:mm:ss.") from exc
    if not 1 <= len(parts) <= 3 or any(p < 0 for p in parts):
        raise LabelError(f"{text!r} is not a time. Use seconds, mm:ss or h:mm:ss.")
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def _load(path: Path, start: float, duration: float | None):
    np = _numpy()
    data = media.decode_pcm(path, start=start, duration=duration, sample_rate=ANALYSIS_RATE)
    return np.frombuffer(data, dtype="<f4").astype(np.float64)


def onset_features(samples):
    """Per-band energy onsets, one row per 10 ms frame, standardised per band."""
    np = _numpy()
    if len(samples) < FRAME + HOP:
        raise LabelError("Not enough audio to analyse.")

    count = 1 + (len(samples) - FRAME) // HOP
    index = np.arange(FRAME)[None, :] + HOP * np.arange(count)[:, None]
    frames = samples[index] * np.hanning(FRAME)[None, :]
    spectrum = np.abs(np.fft.rfft(frames, axis=1)) ** 2

    freqs = np.fft.rfftfreq(FRAME, 1 / ANALYSIS_RATE)
    edges = np.geomspace(LOW_HZ, HIGH_HZ, BANDS + 1)
    bands = np.stack(
        [spectrum[:, (freqs >= lo) & (freqs < hi)].sum(axis=1) for lo, hi in zip(edges[:-1], edges[1:])],
        axis=1,
    )
    energy = np.log1p(bands * 1e4)
    onsets = np.maximum(np.diff(energy, axis=0), 0.0)
    onsets -= onsets.mean(axis=0, keepdims=True)
    spread = onsets.std(axis=0, keepdims=True)
    spread[spread == 0] = 1.0
    return onsets / spread


def align_features(query, reference) -> tuple[int, float, float]:
    """Find where ``query`` best fits inside ``reference``.

    Returns (frame lag, peak ratio, peak score).
    """
    np = _numpy()
    q_len, r_len = len(query), len(reference)
    if r_len < q_len:
        raise LabelError("The search window is shorter than the recording.")

    size = 1 << int(np.ceil(np.log2(q_len + r_len)))
    q_fft = np.fft.rfft(query[::-1], n=size, axis=0)
    r_fft = np.fft.rfft(reference, n=size, axis=0)
    full = np.fft.irfft(q_fft * r_fft, n=size, axis=0).sum(axis=1)
    # Lag L (query starting at reference frame L) lands at index L + q_len - 1.
    scores = full[q_len - 1 : r_len] / (q_len * query.shape[1])

    best = int(np.argmax(scores))
    peak = float(scores[best])
    exclusion = int(round(_EXCLUSION_SECONDS * ANALYSIS_RATE / HOP))
    mask = np.ones(len(scores), dtype=bool)
    mask[max(0, best - exclusion) : best + exclusion + 1] = False
    runner_up = float(scores[mask].max()) if mask.any() else 0.0
    ratio = float("inf") if runner_up <= 0 else peak / runner_up
    return best, ratio, peak


def align(
    recording: Path,
    reference: Path,
    *,
    approx_offset: float,
    search_seconds: float = 30.0,
    recording_start: float = 0.0,
    recording_seconds: float = 20.0,
) -> Alignment:
    """Find the title position of ``recording_start`` within ``recording``.

    Searches ``approx_offset`` plus or minus ``search_seconds`` in the
    reference.
    """
    query = onset_features(_load(recording, recording_start, recording_seconds))
    actual_seconds = (len(query) + 1) * HOP / ANALYSIS_RATE

    window_start = max(0.0, approx_offset - search_seconds)
    window_length = (approx_offset - window_start) + search_seconds + actual_seconds + 1.0
    reference_features = onset_features(_load(reference, window_start, window_length))

    lag, ratio, score = align_features(query, reference_features)
    return Alignment(
        offset_seconds=window_start + lag * HOP / ANALYSIS_RATE,
        peak_ratio=ratio,
        score=score,
    )


@dataclass(frozen=True)
class SliceLabel:
    """One clip cut from a recording, with its alignment."""

    index: int
    recording_start: float
    alignment: Alignment
    reliable: bool


def label_recording(
    recording: Path,
    reference: Path,
    *,
    approx_offset: float,
    search_seconds: float = 30.0,
    clip_seconds: float = 10.0,
    hop_seconds: float | None = None,
    refine_seconds: float = 3.0,
    min_peak_ratio: float = DEFAULT_MIN_PEAK_RATIO,
) -> tuple[Alignment, list[SliceLabel]]:
    """Align a whole recording, then each clip-length slice of it.

    The first alignment uses the wide search around your rough guess. Each
    slice is then predicted from that and refined within ``refine_seconds``,
    which keeps it on track across small drifts without letting it jump to a
    repeated passage elsewhere in the title.
    """
    hop_seconds = hop_seconds or clip_seconds
    length = media.probe_duration(recording)
    anchor = align(
        recording, reference,
        approx_offset=approx_offset, search_seconds=search_seconds,
        recording_seconds=min(length, max(20.0, clip_seconds)),
    )
    if not anchor.reliable(min_peak_ratio):
        raise LabelError(
            f"Could not find the recording near {approx_offset:.1f} s with confidence "
            f"(peak ratio {anchor.peak_ratio:.2f}). Check the title and the rough start time, "
            f"or widen the search."
        )

    slices: list[SliceLabel] = []
    start = 0.0
    index = 0
    previous_offset = anchor.offset_seconds
    previous_start = 0.0
    while start + clip_seconds <= length + 1e-6:
        predicted = previous_offset + (start - previous_start)
        alignment = align(
            recording, reference,
            approx_offset=predicted, search_seconds=refine_seconds,
            recording_start=start, recording_seconds=clip_seconds,
        )
        reliable = alignment.reliable(min_peak_ratio)
        slices.append(SliceLabel(index, start, alignment, reliable))
        if reliable:
            previous_offset, previous_start = alignment.offset_seconds, start
        start += hop_seconds
        index += 1
    return anchor, slices


def cut_slices(
    recording: Path,
    slices: list[SliceLabel],
    *,
    title_id: str,
    out_dir: Path,
    clip_seconds: float,
    tags: str = "",
    id_prefix: str | None = None,
) -> list[Clip]:
    """Write each reliable slice as an MP3 clip and return manifest rows."""
    from .clips import safe_name

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = safe_name(id_prefix or recording.stem)
    extra_tags = parse_tags(tags)
    clips: list[Clip] = []
    for item in slices:
        if not item.reliable:
            continue
        clip_id = f"{prefix}-{item.index:03d}"
        out_path = out_dir / f"{clip_id}.mp3"
        media.run_ffmpeg([
            "-loglevel", "error", "-y",
            "-ss", f"{item.recording_start:.3f}", "-t", f"{clip_seconds:.3f}",
            "-i", str(recording),
            "-vn", "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "128k",
            str(out_path),
        ])
        tags_out = ("source:real", *(t for t in extra_tags if t != "source:real"))
        clips.append(
            Clip(
                clip_id=clip_id,
                audio_path=out_path,
                expected_title_id=title_id,
                expected_offset_seconds=round(item.alignment.offset_seconds, 3),
                tags=tags_out,
                notes=f"From {recording.name} at {item.recording_start:.1f} s; peak ratio {item.alignment.peak_ratio:.2f}",
            )
        )
    return clips
