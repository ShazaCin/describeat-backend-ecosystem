"""Thin wrappers around ffmpeg and ffprobe.

The harness shells out to the same binaries as the audio normaliser rather
than pulling in an audio library, so there is one media toolchain to install
and its behaviour is the same on a laptop, in CI, and in a training job.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

from .errors import MediaError, ToolNotFoundError

#: How long one ffmpeg call may run. Clip work touches seconds of audio, so
#: this only matters when something has hung.
DEFAULT_TIMEOUT_SECONDS = 300

_MEAN_VOLUME = re.compile(r"mean_volume:\s*(-?inf|-?[\d.]+)\s*dB")


def _require(tool: str) -> str:
    """Return the absolute path to ``tool``, or explain that it is missing."""
    path = shutil.which(tool)
    if path is None:
        raise ToolNotFoundError(
            f"{tool} was not found on PATH. Install ffmpeg (which provides both "
            f"ffmpeg and ffprobe) and make sure it is on PATH."
        )
    return path


def ffmpeg_path() -> str:
    """Return the path to the ffmpeg binary."""
    return _require("ffmpeg")


def ffprobe_path() -> str:
    """Return the path to the ffprobe binary."""
    return _require("ffprobe")


def run_ffmpeg(args: Sequence[str], *, binary_output: bool = False) -> subprocess.CompletedProcess:
    """Run ffmpeg with ``args`` and raise :class:`MediaError` if it fails.

    ``args`` excludes the binary itself. With ``binary_output`` the
    standard output is returned as bytes (for piped audio); otherwise both
    streams are text.
    """
    command = [ffmpeg_path(), "-hide_banner", "-nostdin", *args]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=not binary_output,
            timeout=DEFAULT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"ffmpeg did not finish within {DEFAULT_TIMEOUT_SECONDS} seconds.") from exc

    if result.returncode != 0:
        stderr = result.stderr if isinstance(result.stderr, str) else result.stderr.decode("utf-8", "replace")
        tail = "\n".join(stderr.strip().splitlines()[-5:])
        raise MediaError(f"ffmpeg failed: {tail or 'no error output'}")
    return result


def probe_duration(path: Path) -> float:
    """Return the duration of an audio file in seconds."""
    command = [
        ffprobe_path(),
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=DEFAULT_TIMEOUT_SECONDS, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaError(f"ffprobe did not finish reading {path}.") from exc

    if result.returncode != 0:
        raise MediaError(f"ffprobe could not read {path}: {result.stderr.strip()}")
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise MediaError(f"ffprobe reported no duration for {path}.") from exc
    if duration <= 0:
        raise MediaError(f"{path} has no audio duration.")
    return duration


def mean_volume_db(input_args: Sequence[str]) -> float | None:
    """Measure the mean volume of an ffmpeg input, in dBFS.

    ``input_args`` are the ffmpeg arguments that open the input, for example
    ``["-ss", "12", "-t", "10", "-i", "film.wav"]``. Returns ``None`` when
    the input is digital silence.
    """
    result = run_ffmpeg([*input_args, "-af", "volumedetect", "-f", "null", "-"])
    match = _MEAN_VOLUME.search(result.stderr)
    if match is None:
        raise MediaError("ffmpeg did not report a mean volume.")
    value = match.group(1)
    if value.endswith("inf"):
        return None
    return float(value)


def to_mp3_bytes(path: Path) -> bytes:
    """Transcode an audio file to the MP3 shape the app uploads.

    The app records mono MP3 and sends it as ``audio/mpeg``. The matcher
    contract accepts nothing else, so clips in other formats are converted
    on the way out rather than rejected.
    """
    result = run_ffmpeg(
        [
            "-loglevel", "error",
            "-i", str(path),
            "-vn",
            "-ac", "1",
            "-ar", "44100",
            "-c:a", "libmp3lame",
            "-b:a", "128k",
            "-f", "mp3",
            "-",
        ],
        binary_output=True,
    )
    return result.stdout


def decode_pcm(path: Path, *, start: float = 0.0, duration: float | None = None, sample_rate: int = 8000) -> bytes:
    """Decode part of a file to mono 32-bit float PCM at ``sample_rate``.

    Returns raw little-endian bytes; callers that need samples convert them
    with ``numpy.frombuffer(data, dtype="<f4")``.
    """
    args = ["-loglevel", "error"]
    if start > 0:
        args += ["-ss", f"{start:.3f}"]
    if duration is not None:
        args += ["-t", f"{duration:.3f}"]
    args += ["-i", str(path), "-vn", "-ac", "1", "-ar", str(sample_rate), "-f", "f32le", "-"]
    return run_ffmpeg(args, binary_output=True).stdout
