"""Synthetic test clips: cut from reference audio, then degraded on purpose.

Real living-room recordings are the evaluation that matters, but they are
slow to collect. Synthetic clips are cheap, perfectly labelled, and good for
two things: a quick first baseline, and finding out *which* kind of damage a
matcher cannot cope with.

They are not a substitute for real recordings. Every synthetic clip is
tagged ``source:synthetic`` so the report keeps the two apart, and a
matcher should never be judged on synthetic clips alone.

Each degradation is a *preset*. For each chosen position, every preset is
applied to the same position, so differences between presets are not
muddied by differences in the underlying audio.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from . import media
from .errors import MediaError
from .manifest import Clip, write_manifest

#: Room-like colouring: a cheap, early-reflection echo. Not a true
#: reverberation model, but enough to smear transients the way a room does.
_ROOM = "aecho=0.8:0.6:35|80:0.3|0.15"
_TV_SPEAKER = "highpass=f=180,lowpass=f=7000"
_PHONE_MIC = "highpass=f=300,lowpass=f=3400"

#: Clips quieter than this are mostly silence and cannot be matched by
#: anything, so the generator picks another position instead.
SILENCE_FLOOR_DB = -50.0

#: PAL broadcasts play 24 fps films at 25 fps: four percent fast, pitch raised.
PAL_SPEEDUP = 25 / 23.976


@dataclass(frozen=True)
class Preset:
    """One way of damaging a clip."""

    name: str
    description: str
    filters: str | None = None
    speed: float = 1.0
    noise_snr_db: float | None = None
    bitrate: str = "128k"


PRESETS: dict[str, Preset] = {
    p.name: p
    for p in (
        Preset("clean", "Straight cut, encoded as the app would upload it."),
        Preset("low-bitrate", "Clean audio through a 32 kbps MP3 encode.", bitrate="32k"),
        Preset("tv-speaker", "Thin TV speaker: no deep bass, dull top end.", filters=_TV_SPEAKER),
        Preset("phone-mic", "Telephone-band microphone: 300 Hz to 3.4 kHz.", filters=_PHONE_MIC),
        Preset("room", "TV speaker heard across a room with reflections.", filters=f"{_TV_SPEAKER},{_ROOM}"),
        Preset("noisy-room-10db", "Room, plus background noise 10 dB below the programme.",
               filters=f"{_TV_SPEAKER},{_ROOM}", noise_snr_db=10.0),
        Preset("noisy-room-0db", "Room, plus background noise as loud as the programme.",
               filters=f"{_TV_SPEAKER},{_ROOM}", noise_snr_db=0.0),
        Preset("pal-speedup", "Played four percent fast, as on a PAL broadcast.", speed=PAL_SPEEDUP),
    )
}

DEFAULT_PRESETS = ("clean", "tv-speaker", "room", "noisy-room-10db", "noisy-room-0db")


def resolve_presets(names: Iterable[str]) -> list[Preset]:
    """Look up presets by name, explaining any that do not exist."""
    presets = []
    for name in names:
        name = name.strip()
        if not name:
            continue
        if name not in PRESETS:
            raise MediaError(f"Unknown preset {name!r}. Available: {', '.join(PRESETS)}.")
        presets.append(PRESETS[name])
    if not presets:
        raise MediaError("No presets were chosen.")
    return presets


def safe_name(text: str) -> str:
    """Make ``text`` safe to use in a file name."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-.")
    return cleaned[:60] or "clip"


class NoiseSource:
    """Background noise to mix in: pink noise, or a recording you supply.

    A real recording of a kitchen, a busy living room or a second TV is far
    more realistic than pink noise. Pass one with ``--noise-file``.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else None
        self._duration: float | None = None
        self._level: float | None = None

    @property
    def label(self) -> str:
        return f"noise:{safe_name(self.path.stem)}" if self.path else "noise:pink"

    def level_db(self) -> float:
        """The noise's own mean level, measured once."""
        if self._level is None:
            if self.path:
                level = media.mean_volume_db(["-i", str(self.path)])
            else:
                level = media.mean_volume_db(
                    ["-f", "lavfi", "-i", "anoisesrc=color=pink:amplitude=1:sample_rate=44100:duration=30:seed=1"]
                )
            if level is None:
                raise MediaError("The noise source is silent.")
            self._level = level
        return self._level

    def input_args(self, duration: float, rng: random.Random) -> list[str]:
        """ffmpeg arguments that open ``duration`` seconds of this noise."""
        if self.path:
            if self._duration is None:
                self._duration = media.probe_duration(self.path)
            start = rng.uniform(0, max(0.0, self._duration - duration))
            return ["-stream_loop", "-1", "-ss", f"{start:.3f}", "-i", str(self.path)]
        seed = rng.randrange(1, 2**31)
        return [
            "-f", "lavfi",
            "-i", f"anoisesrc=color=pink:amplitude=1:sample_rate=44100:duration={duration + 1:.3f}:seed={seed}",
        ]


def render_clip(
    reference: Path,
    out_path: Path,
    *,
    start: float,
    duration: float,
    preset: Preset,
    signal_level_db: float | None,
    noise: NoiseSource,
    rng: random.Random,
) -> Path:
    """Cut ``duration`` seconds from ``reference`` at ``start`` and degrade it.

    With a speed change, a longer stretch of the reference is cut so the
    clip still lasts ``duration`` seconds once sped up. The label is still
    ``start``: the position in the title where the clip begins.
    """
    span = duration * preset.speed
    args = ["-loglevel", "error", "-y", "-ss", f"{start:.3f}", "-t", f"{span:.3f}", "-i", str(reference)]

    chain = ["aformat=channel_layouts=mono", "aresample=44100"]
    if preset.speed != 1.0:
        chain += [f"asetrate={round(44100 * preset.speed)}", "aresample=44100"]
    if preset.filters:
        chain.append(preset.filters)

    if preset.noise_snr_db is not None and signal_level_db is not None:
        gain = signal_level_db - preset.noise_snr_db - noise.level_db()
        args += noise.input_args(duration, rng)
        graph = (
            f"[0:a]{','.join(chain)}[s];"
            f"[1:a]aformat=channel_layouts=mono,aresample=44100,volume={gain:.2f}dB[n];"
            "[s][n]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:level=disabled[out]"
        )
    else:
        graph = f"[0:a]{','.join(chain)}[out]"

    args += [
        "-filter_complex", graph,
        "-map", "[out]",
        "-t", f"{duration:.3f}",
        "-ac", "1",
        "-ar", "44100",
        "-c:a", "libmp3lame",
        "-b:a", preset.bitrate,
        str(out_path),
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    media.run_ffmpeg(args)
    return out_path


def _pick_start(
    reference: Path,
    length: float,
    needed: float,
    rng: random.Random,
    attempts: int = 10,
) -> tuple[float, float | None]:
    """Pick a random start that is not near-silence. Returns (start, level)."""
    margin = min(1.0, max(0.0, (length - needed) / 4))
    low, high = margin, length - needed - margin
    if high < low:
        raise MediaError(
            f"{reference.name} lasts {length:.1f} s, too short for a {needed:.1f} s clip."
        )
    best: tuple[float, float | None] | None = None
    for _ in range(attempts):
        start = rng.uniform(low, high)
        level = media.mean_volume_db(["-ss", f"{start:.3f}", "-t", f"{needed:.3f}", "-i", str(reference)])
        if level is not None and level > SILENCE_FLOOR_DB:
            return start, level
        if best is None or (level is not None and (best[1] is None or level > best[1])):
            best = (start, level)
    return best  # type: ignore[return-value]


def make_clip_set(
    references: Mapping[str, Path],
    out_dir: Path,
    *,
    clips_per_title: int = 10,
    duration: float = 10.0,
    presets: Sequence[Preset] = tuple(PRESETS[n] for n in DEFAULT_PRESETS),
    negatives: Sequence[Path] = (),
    seed: int = 0,
    noise: NoiseSource | None = None,
    on_progress=None,
) -> tuple[Path, list[Clip]]:
    """Generate a labelled synthetic clip set and its manifest.

    ``references`` maps a titleId to the reference audio the matcher was
    fingerprinted from. ``negatives`` are recordings of things *not* in the
    catalogue; their clips should come back as "no match".
    """
    out_dir = Path(out_dir)
    audio_dir = out_dir / "audio"
    rng = random.Random(seed)
    noise = noise or NoiseSource()
    longest = duration * max(p.speed for p in presets)

    sources: list[tuple[str | None, Path]] = [(title, Path(p)) for title, p in references.items()]
    sources += [(None, Path(p)) for p in negatives]

    clips: list[Clip] = []
    for title_id, reference in sources:
        length = media.probe_duration(reference)
        stem = safe_name(title_id or f"negative-{reference.stem}")
        for index in range(clips_per_title):
            start, level = _pick_start(reference, length, longest, rng)
            for preset in presets:
                clip_id = f"{stem}-{index:03d}-{preset.name}"
                out_path = audio_dir / f"{clip_id}.mp3"
                render_clip(
                    reference, out_path,
                    start=start, duration=duration, preset=preset,
                    signal_level_db=level, noise=noise, rng=rng,
                )
                tags = ["source:synthetic", f"preset:{preset.name}"]
                if preset.noise_snr_db is not None:
                    tags.append(noise.label)
                if title_id is None:
                    tags.append("negative")
                clips.append(
                    Clip(
                        clip_id=clip_id,
                        audio_path=out_path,
                        expected_title_id=title_id,
                        expected_offset_seconds=None if title_id is None else round(start, 3),
                        tags=tuple(tags),
                        notes=f"Cut from {reference.name}",
                    )
                )
                if on_progress:
                    on_progress(clips[-1])

    manifest_path = write_manifest(out_dir / "manifest.csv", clips)
    return manifest_path, clips
