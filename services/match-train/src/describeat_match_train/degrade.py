"""Damaging audio the way a living room does.

The evaluation harness already knows how to degrade a clip: a thin TV
speaker, a telephone-band microphone, room reflections, background noise
at 10 dB and at 0 dB, a low bit rate, and a PAL speed-up. It does that by
shelling out to ffmpeg and writing an MP3 to disk, which is exactly right
for building an evaluation set and hopeless for training, where a few
hundred thousand degraded windows are needed.

So the degradations are reimplemented here, in torch, on the waveform.
They follow the same recipe the harness uses, so what the model is trained
against and what it is tested on are the same family of damage:

* a band-pass filter, for a TV speaker or a phone microphone
* early reflections, for a room
* background noise mixed at a signal-to-noise ratio
* a level change
* a lossy-looking spectral quantisation, for a low bit rate

Everything is applied to a batch on the GPU, which is what makes the
training set affordable. A degradation is a stochastic choice of
parameters, so the same clip never comes out the same way twice.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import torch

#: Band-pass ranges, in hertz, for the microphone and speaker presets.
#: These match the harness's ``tv-speaker`` and ``phone-mic`` filters.
TV_SPEAKER_BAND = (180.0, 7_000.0)
PHONE_MIC_BAND = (300.0, 3_400.0)

#: The sample rate the waveforms are at.
SAMPLE_RATE = 16_000

#: The input and output gains of the harness's reverberation filter,
#: ``aecho=0.8:0.6``. Together they take 6.4 dB off the direct sound.
ROOM_INPUT_GAIN = 0.8
ROOM_OUTPUT_GAIN = 0.6

#: Signal-to-noise ratios, in decibels, for the noise presets. These match
#: the harness's ``noisy-room-10db`` and ``noisy-room-0db``.
NOISE_SNRS_DB = (10.0, 0.0)


@dataclass(frozen=True)
class Degradation:
    """One way of damaging a batch of waveforms."""

    name: str
    #: Band-pass limits in hertz, or ``None`` for no band-pass.
    band: tuple[float, float] | None = None
    #: Whether to add early reflections.
    room: bool = False
    #: Noise level relative to the signal, in decibels, or ``None``.
    noise_snr_db: float | None = None
    #: Whether to quantise the spectrum, standing in for a low bit rate.
    lossy: bool = False
    #: How much the level may change, in decibels.
    gain_db_range: tuple[float, float] = (-6.0, 6.0)


#: The degradations the model is trained against. The first is the clean
#: signal, kept in the list so a training batch can mix clean and damaged
#: audio, which is what the matcher sees in the field.
#:
#: The ``clean`` preset leaves the level alone, which is what the
#: evaluation harness's clean preset does. A random level change on
#: undamaged audio would teach the model to ignore loudness, which is
#: not a thing that needs teaching.
DEGRADATIONS: tuple[Degradation, ...] = (
    Degradation("clean", gain_db_range=(0.0, 0.0)),
    Degradation("tv-speaker", band=TV_SPEAKER_BAND),
    Degradation("phone-mic", band=PHONE_MIC_BAND),
    Degradation("room", band=TV_SPEAKER_BAND, room=True),
    Degradation("noisy-room-10db", band=TV_SPEAKER_BAND, room=True, noise_snr_db=10.0),
    Degradation("noisy-room-0db", band=TV_SPEAKER_BAND, room=True, noise_snr_db=0.0),
    Degradation("low-bitrate", lossy=True),
)


def degradation_by_name(name: str) -> Degradation:
    for degradation in DEGRADATIONS:
        if degradation.name == name:
            return degradation
    available = ", ".join(d.name for d in DEGRADATIONS)
    raise KeyError(f"Unknown degradation {name!r}. Available: {available}.")


def _band_pass(waveform: torch.Tensor, low: float, high: float, sample_rate: int) -> torch.Tensor:
    """Band-pass in the frequency domain, with smooth edges.

    A hard cut leaves ringing that no real speaker produces, so the edges
    are tapered over a fraction of an octave.
    """
    spectrum = torch.fft.rfft(waveform, dim=-1)
    freqs = torch.fft.rfftfreq(waveform.shape[-1], 1.0 / sample_rate).to(waveform.device)

    gain = torch.zeros_like(freqs)
    inside = (freqs >= low) & (freqs <= high)
    gain[inside] = 1.0

    # Taper the edges over a twelfth of an octave either side.
    edge = max(low * 0.08, 20.0)
    rising = (freqs >= low - edge) & (freqs < low)
    gain[rising] = 0.5 * (1.0 - torch.cos(math.pi * (freqs[rising] - (low - edge)) / edge))
    falling = (freqs > high) & (freqs <= high + edge)
    gain[falling] = 0.5 * (1.0 + torch.cos(math.pi * (freqs[falling] - high) / edge))

    return torch.fft.irfft(spectrum * gain, n=waveform.shape[-1], dim=-1)


def _room(waveform: torch.Tensor, generator: torch.Generator) -> torch.Tensor:
    """Add early reflections, standing in for a room.

    This reproduces the harness's reverberation model, ``aecho=0.8:0.6:
    35|80:0.3|0.15``, which is a pair of delayed taps with their own
    levels, and an overall gain that makes the room quieter than the room
    it is modelling.

    The overall gain matters as much as the echoes do. The harness
    measures the programme's level *before* its filters run and mixes the
    noise in *after* them, so a filter that quietly reduces the signal
    leaves the noise louder relative to it than the stated ratio. A room
    model that does not attenuate the direct sound the same way therefore
    trains the model against noise that is several decibels quieter than
    the noise it will meet.
    """
    batch, samples = waveform.shape

    # The direct sound, and the two reflections behind it.
    direct = waveform
    taps = ((0.035, 0.3), (0.080, 0.15))

    result = direct.clone()
    for delay_seconds, level in taps:
        delay = int(SAMPLE_RATE * delay_seconds)
        if delay >= samples:
            continue
        result[..., delay:] = result[..., delay:] + direct[..., : samples - delay] * level

    # The harness's room filter scales the whole thing down.
    result = result * (ROOM_INPUT_GAIN * ROOM_OUTPUT_GAIN)

    return result


def sample_rate_of(waveform: torch.Tensor) -> int:
    """The sample rate a waveform tensor was made at.

    The tensors here are always 16 kHz, so this is a constant with a name
    that says so at the call site.
    """
    return 16_000


def _noise(
    waveform: torch.Tensor,
    snr_db: float,
    generator: torch.Generator,
    reference_power: torch.Tensor | None = None,
) -> torch.Tensor:
    """Mix in noise at a given signal-to-noise ratio.

    ``reference_power`` is the power of the signal *before* it was
    filtered, which is what the ratio is measured against. The evaluation
    harness measures the programme's level before its filters are applied
    too, so measuring it after would make the noise louder than the
    harness's own noise at the same nominal ratio.

    The noise is pink, not white. The harness's noise comes from
    ``anoisesrc=color=pink``, and pink noise carries far more energy at
    the low end than white noise does. That matters here because the
    signal has been band-limited by the time the noise is mixed in, so the
    noise lands in a band where the signal is much quieter than it was,
    and white noise does not reproduce the effect.
    """
    samples = waveform.shape[-1]
    noise = _pink_noise(waveform.shape[:-1] + (samples,), generator, waveform.device, waveform.dtype)

    if reference_power is None:
        reference_power = waveform.pow(2).mean(dim=-1, keepdim=True)
    signal_power = reference_power.clamp_min(1e-10)
    noise_power = noise.pow(2).mean(dim=-1, keepdim=True).clamp_min(1e-10)
    scale = torch.sqrt(signal_power / (noise_power * (10.0 ** (snr_db / 10.0))))
    return waveform + noise * scale


def _pink_noise(
    shape: torch.Size,
    generator: torch.Generator,
    device: torch.device,
    dtype: torch.dtype,
) -> torch.Tensor:
    """Noise with a 1/f spectrum, shaped like the harness's pink noise.

    White noise is generated and then given the shape of a 1/f spectrum
    in the frequency domain, which is what makes it pink. The result is
    scaled back to the same overall level as the white noise it started
    as, so the amount of noise is set by the signal-to-noise ratio and
    not by the colouring.
    """
    white = torch.randn(shape, generator=generator, device=device, dtype=dtype)

    spectrum = torch.fft.rfft(white, dim=-1)
    frequencies = torch.fft.rfftfreq(white.shape[-1], device=device, dtype=dtype)

    shape_factor = torch.ones_like(frequencies)
    shape_factor[1:] = 1.0 / torch.sqrt(frequencies[1:])
    shape_factor[0] = 0.0

    coloured = torch.fft.irfft(spectrum * shape_factor, n=white.shape[-1], dim=-1)
    # Match the original level, so the colour changes the shape of the
    # noise and not how much of it there is.
    coloured = coloured * (white.std(dim=-1, keepdim=True) / (coloured.std(dim=-1, keepdim=True) + 1e-8))
    return coloured.to(dtype)


def _lossy(waveform: torch.Tensor, generator: torch.Generator) -> torch.Tensor:
    """Quantise the spectrum, standing in for a low bit rate.

    A real low bit rate encoder throws away fine detail and quantises what
    is left. Quantising the spectrum does both, in one step, and it is
    enough to make an embedding model brittle if it is not trained against.
    """
    spectrum = torch.fft.rfft(waveform, dim=-1)
    magnitude = spectrum.abs()
    phase = spectrum.angle()

    # Keep only the lower two thirds of the spectrum.
    keep = int(magnitude.shape[-1] * 0.66)
    coarse = torch.zeros_like(magnitude)
    coarse[..., :keep] = magnitude[..., :keep]

    # Quantise the magnitude into a small number of levels.
    levels = 24
    peak = coarse.amax(dim=-1, keepdim=True).clamp_min(1e-6)
    quantised = torch.round(coarse / peak * levels) / levels * peak

    return torch.fft.irfft(quantised * torch.exp(1j * phase), n=waveform.shape[-1], dim=-1)


def apply_degradation(
    waveform: torch.Tensor,
    degradation: Degradation,
    *,
    generator: torch.Generator,
    sample_rate: int = 16_000,
) -> torch.Tensor:
    """Damage a batch of waveforms in place of the real world.

    ``waveform`` is ``[batch, samples]``.
    """
    result = waveform

    # The level the noise is measured against is the level of the
    # programme as it was, before any filtering.
    reference_power = result.pow(2).mean(dim=-1, keepdim=True)

    if degradation.band is not None:
        low, high = degradation.band
        result = _band_pass(result, low, high, sample_rate)

    if degradation.room:
        result = _room(result, generator)

    if degradation.noise_snr_db is not None:
        result = _noise(result, degradation.noise_snr_db, generator, reference_power)

    if degradation.lossy:
        result = _lossy(result, generator)

    # The harness limits the mixed signal to 0.95 before encoding, so the
    # noise cannot push the signal into clipping. Without this the noise
    # would be the loudest thing in the file, which is not what happens
    # in the harness.
    result = _limit(result, 0.95)

    # A level change, drawn per item in the batch.
    low, high = degradation.gain_db_range
    if high > low:
        gains = torch.empty(
            result.shape[0], 1, device=result.device, dtype=result.dtype
        ).uniform_(low, high, generator=generator)
        result = result * torch.pow(10.0, gains / 20.0)

    return result


def _limit(waveform: torch.Tensor, ceiling: float) -> torch.Tensor:
    """Hold the peak of a waveform below a ceiling.

    A hard clip, rather than a soft limiter: the point is only to stop
    the noise pushing the signal into clipping, and a hard clip is what
    the harness's limiter amounts to for this purpose.
    """
    peak = waveform.abs().amax(dim=-1, keepdim=True).clamp_min(1e-8)
    scale = torch.clamp(ceiling / peak, max=1.0)
    return waveform * scale


def apply_random_degradation(
    waveform: torch.Tensor,
    *,
    generator: torch.Generator,
    degradations: tuple[Degradation, ...] = DEGRADATIONS,
    weights: tuple[float, ...] | None = None,
) -> tuple[torch.Tensor, list[str]]:
    """Damage each item in a batch with a randomly chosen degradation.

    Returns the damaged batch and the names of the degradations used, so a
    training log can show which kind of damage the model is worst at.

    Items that drew the same degradation are damaged together in one
    call. Running the degradation per item instead would mean hundreds of
    tiny GPU calls per training step, and the launch overhead would cost
    more than the arithmetic.
    """
    choices = torch.multinomial(
        torch.tensor(
            weights if weights is not None else [1.0] * len(degradations),
            device=waveform.device,
            dtype=torch.float32,
        ),
        num_samples=waveform.shape[0],
        replacement=True,
        generator=generator,
    )

    names: list[str] = [""] * waveform.shape[0]
    damaged = torch.empty_like(waveform)

    for choice in sorted(set(choices.tolist())):
        indices = [index for index, value in enumerate(choices.tolist()) if value == choice]
        degradation = degradations[choice]
        group = waveform[indices]
        damaged[indices] = apply_degradation(group, degradation, generator=generator)
        for index in indices:
            names[index] = degradation.name

    return damaged, names
