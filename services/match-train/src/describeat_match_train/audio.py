"""Turning audio into the tensors the model reads.

Everything here works on batches of waveforms shaped ``[batch, samples]``,
so the same code path serves training and matching.

The feature is a log-mel spectrogram, computed with torch rather than an
audio library, because the model has to see exactly the same numbers during
training and at match time. A mismatch there is the classic way a model
scores well in training and badly in the field.

Waveforms are mono at 16 kHz. That is the sample rate LibriSpeech is
already at, and it keeps the spectrogram wide enough to survive a phone
microphone while staying small enough to train quickly.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import torch

#: Sample rate everything is converted to.
SAMPLE_RATE = 16_000

#: Size of the FFT window. 512 samples is 32 ms at 16 kHz.
N_FFT = 512

#: Distance between spectrogram frames. 160 samples is 10 ms.
HOP = 160

#: How many mel bands the spectrogram has.
N_MELS = 64

#: Lowest and highest frequency the mel bands cover, in hertz.
FMIN = 40.0
FMAX = 7_600.0

#: Frames per patch. 128 frames of 10 ms is 1.28 seconds of audio.
PATCH_FRAMES = 128

#: How far apart patches sit, in samples. 1600 samples is 0.1 seconds,
#: which is the finest offset the matcher can report.
PATCH_STRIDE = 1_600


def load_wav(path: Path | str, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Read an audio file as mono float32 samples at ``sample_rate``.

    ffmpeg is used first, and soundfile is the fallback. That is the
    other way round from what it looks like it should be, and the reason
    is speed: ffmpeg resamples as it decodes, in one pass, whereas
    soundfile hands back the samples at their original rate and they
    then have to be resampled afterwards.

    The resampler that does that job is written in Python, because it
    has to work without scipy. On a ten-second recording at 44.1 kHz it
    takes about three and a half seconds, which is most of a sync
    request. ffmpeg does the same job in about eighty milliseconds, and
    it decodes the formats the app actually sends — MP3 — as well.
    """
    path = Path(path)

    try:
        return _load_with_ffmpeg(path, sample_rate)
    except Exception:
        pass

    import soundfile as sf

    data, rate = sf.read(str(path), dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if rate != sample_rate:
        mono = resample(mono, rate, sample_rate)
    return mono.astype(np.float32, copy=False)


def _load_with_ffmpeg(path: Path, sample_rate: int) -> np.ndarray:
    import subprocess

    command = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
        "-i", str(path), "-vn", "-ac", "1", "-ar", str(sample_rate),
        "-f", "f32le", "-",
    ]
    result = subprocess.run(command, capture_output=True, timeout=300, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg could not read {path}: {result.stderr.decode('utf-8', 'replace')[-300:]}")
    return np.frombuffer(result.stdout, dtype="<f4").astype(np.float32)


def write_wav(path: Path | str, samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> Path:
    """Write mono float32 samples to a WAV file."""
    import soundfile as sf

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.asarray(samples, dtype=np.float32), sample_rate, subtype="PCM_16")
    return path


def resample(samples: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    """Resample with a polyphase filter, without needing scipy."""
    if source_rate == target_rate:
        return samples.astype(np.float32, copy=False)

    import math

    gcd = math.gcd(int(source_rate), int(target_rate))
    up = target_rate // gcd
    down = source_rate // gcd
    return np.asarray(_resample_poly(samples, up, down), dtype=np.float32)


def _resample_poly(samples: np.ndarray, up: int, down: int) -> np.ndarray:
    """Polyphase resampling with a windowed-sinc filter."""
    if up == 1 and down == 1:
        return samples

    max_rate = max(up, down)
    half = 10 * max_rate
    taps = np.arange(-half, half + 1) * max_rate
    window = np.blackman(len(taps))
    cutoff = 0.5 * min(1.0, 1.0 / max(up, down) * 0.95)
    kernel = cutoff * np.sinc(cutoff * taps) * window
    kernel = kernel / kernel.sum()

    padded = np.concatenate([np.zeros(half, dtype=np.float64), samples.astype(np.float64), np.zeros(half, dtype=np.float64)])
    filtered = np.convolve(padded, kernel, mode="same")
    filtered = filtered[half : half + len(samples)]

    # Output sample m sits at input position m * down / up.
    length = int(np.ceil(len(samples) * up / down))
    position = np.arange(length) * (down / up)
    left = np.floor(position).astype(np.int64)
    left = np.clip(left, 0, len(filtered) - 1)
    right = np.clip(left + 1, 0, len(filtered) - 1)
    frac = position - left
    return filtered[left] * (1 - frac) + filtered[right] * frac


def _hz_to_mel(hz: np.ndarray | float) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + np.asarray(hz, dtype=np.float64) / 700.0)


def _mel_to_hz(mel: np.ndarray | float) -> np.ndarray:
    return 700.0 * (10.0 ** (np.asarray(mel, dtype=np.float64) / 2595.0) - 1.0)


def mel_filterbank(
    sample_rate: int = SAMPLE_RATE,
    n_fft: int = N_FFT,
    n_mels: int = N_MELS,
    fmin: float = FMIN,
    fmax: float = FMAX,
) -> torch.Tensor:
    """The mel filterbank, shaped ``[n_mels, n_fft // 2 + 1]``.

    Triangular filters on the mel scale, which is the standard choice and
    matches what librosa and torchaudio produce closely enough that a model
    trained here can be compared with one trained elsewhere.
    """
    n_freqs = n_fft // 2 + 1
    freqs = np.linspace(0.0, sample_rate / 2.0, n_freqs)

    mel_points = np.linspace(_hz_to_mel(fmin), _hz_to_mel(fmax), n_mels + 2)
    hz_points = _mel_to_hz(mel_points)

    filters = np.zeros((n_mels, n_freqs), dtype=np.float32)
    for index in range(n_mels):
        low, centre, high = hz_points[index], hz_points[index + 1], hz_points[index + 2]
        rising = (freqs - low) / max(centre - low, 1e-6)
        falling = (high - freqs) / max(high - centre, 1e-6)
        weights = np.minimum(rising, falling)
        filters[index] = np.clip(weights, 0.0, None)

    # Slaney-style normalisation, so each band contributes comparable energy.
    enorm = 2.0 / (hz_points[2 : n_mels + 2] - hz_points[:n_mels])
    filters *= enorm[:, None].astype(np.float32)
    return torch.from_numpy(filters)


_FILTERBANK: dict[tuple, torch.Tensor] = {}


def filterbank(device: torch.device | str = "cpu") -> torch.Tensor:
    """The mel filterbank, cached per device."""
    key = (str(device), SAMPLE_RATE, N_FFT, N_MELS, FMIN, FMAX)
    if key not in _FILTERBANK:
        _FILTERBANK[key] = mel_filterbank().to(device)
    return _FILTERBANK[key]


def log_mel(
    waveform: torch.Tensor,
    *,
    device: torch.device | str = "cpu",
    sample_rate: int = SAMPLE_RATE,
    n_fft: int = N_FFT,
    hop: int = HOP,
) -> torch.Tensor:
    """Log-mel spectrogram of a batch of waveforms.

    ``waveform`` is ``[batch, samples]``. The result is
    ``[batch, n_mels, frames]``.
    """
    if waveform.dim() == 1:
        waveform = waveform.unsqueeze(0)

    waveform = waveform.to(device=device, dtype=torch.float32)
    if waveform.shape[-1] < n_fft:
        # The window is longer than the signal. Padding it out is the
        # only way to run the transform at all, and a clip this short
        # carries no information worth keeping.
        waveform = torch.nn.functional.pad(
            waveform, (0, n_fft - waveform.shape[-1])
        )

    spectrum = torch.stft(
        waveform,
        n_fft=n_fft,
        hop_length=hop,
        win_length=n_fft,
        window=torch.hann_window(n_fft, device=waveform.device),
        center=True,
        pad_mode="reflect",
        return_complex=True,
    )
    power = spectrum.real.pow(2) + spectrum.imag.pow(2)
    # ``power`` is [batch, frequencies, frames]. The filterbank is
    # [frequencies, mel bands], so the frames have to come first for the
    # matrix multiply, and the result is put back the way the caller
    # expects it: [batch, mel bands, frames].
    mel = torch.matmul(power.transpose(1, 2), filterbank(device).transpose(0, 1))
    # The result is put back the way the caller expects it: [batch, mel
    # bands, frames]. It is made contiguous, so that the patch extraction
    # below can be a view over it rather than a copy.
    return torch.log(mel + 1e-6).transpose(1, 2).contiguous()


def frame_count(num_samples: int, hop: int = HOP) -> int:
    """How many spectrogram frames a signal of this length produces."""
    return num_samples // hop + 1


def patches_from_mel(mel: torch.Tensor, frames: int = PATCH_FRAMES, stride: int = PATCH_STRIDE) -> torch.Tensor:
    """Cut a log-mel spectrogram into overlapping patches.

    ``mel`` is ``[batch, n_mels, time]``. The result is
    ``[batch, n_patches, n_mels, frames]``.

    The result is a view over the spectrogram rather than a copy, so
    indexing it in chunks does not duplicate the whole thing in memory.
    """
    if mel.dim() == 2:
        mel = mel.unsqueeze(0)

    patch_hop = max(1, stride // HOP)
    time = mel.shape[-1]
    if time < frames:
        mel = torch.nn.functional.pad(mel, (0, frames - time))
        time = frames

    count = (time - frames) // patch_hop + 1
    # [batch, n_mels, n_patches, frames] -> [batch, n_patches, n_mels, frames]
    unfolded = mel.unfold(2, frames, patch_hop)[:, :, :count]
    return unfolded.permute(0, 2, 1, 3)


def to_tensor(samples: np.ndarray, device: torch.device | str = "cpu") -> torch.Tensor:
    """Turn numpy samples into a batched float tensor."""
    tensor = torch.from_numpy(np.ascontiguousarray(samples, dtype=np.float32))
    return tensor.to(device=device)
