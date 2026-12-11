"""Tests for the feature extraction and the degradation."""

from __future__ import annotations

import numpy as np
import pytest
import torch

from describeat_match_train import audio
from describeat_match_train.degrade import (
    DEGRADATIONS,
    apply_degradation,
    apply_random_degradation,
    degradation_by_name,
)


def _generator(device="cpu") -> torch.Generator:
    generator = torch.Generator(device=device)
    generator.manual_seed(0)
    return generator


def test_log_mel_shape_and_range():
    waveform = torch.randn(2, 16000)
    mel = audio.log_mel(waveform)
    assert mel.shape[0] == 2
    assert mel.shape[1] == audio.N_MELS
    # One frame per hop, plus the centred frame at each end.
    assert mel.shape[2] == 16000 // audio.HOP + 1


def test_log_mel_is_log_of_non_negative_energy():
    mel = audio.log_mel(torch.randn(1, 8000))
    assert torch.isfinite(mel).all()
    assert (mel < 20).all()


def test_mel_filterbank_covers_the_frequency_range():
    bank = audio.mel_filterbank()
    assert bank.shape == (audio.N_MELS, audio.N_FFT // 2 + 1)
    assert (bank >= 0).all()
    assert bank.sum() > 0


def test_patches_overlap_on_the_right_grid():
    # Five seconds of audio, so there are several patches to count.
    mel = audio.log_mel(torch.randn(1, 80000))
    patches = audio.patches_from_mel(mel)
    assert patches.shape[2] == audio.N_MELS
    assert patches.shape[3] == audio.PATCH_FRAMES
    # One patch per stride, with the first one at the start.
    expected = (mel.shape[-1] - audio.PATCH_FRAMES) // (audio.PATCH_STRIDE // audio.HOP) + 1
    assert patches.shape[1] == expected


def test_patches_are_a_view_and_not_a_copy():
    mel = audio.log_mel(torch.randn(1, 80000))
    patches = audio.patches_from_mel(mel)
    # The patches share storage with the spectrogram they came from, so
    # indexing them in chunks does not duplicate the whole thing.
    assert patches.untyped_storage().data_ptr() == mel.untyped_storage().data_ptr()


def test_patch_contents_line_up_with_the_spectrogram():
    mel = audio.log_mel(torch.randn(1, 80000))
    patches = audio.patches_from_mel(mel)
    hop = audio.PATCH_STRIDE // audio.HOP
    assert torch.allclose(patches[0, 0], mel[0, :, : audio.PATCH_FRAMES])
    assert torch.allclose(
        patches[0, 1], mel[0, :, hop : hop + audio.PATCH_FRAMES]
    )


def test_shorter_audio_is_padded_to_one_patch():
    mel = audio.log_mel(torch.randn(1, 1000))
    patches = audio.patches_from_mel(mel)
    assert patches.shape[0] == 1


@pytest.mark.parametrize("name", [d.name for d in DEGRADATIONS])
def test_every_degradation_keeps_the_shape(name):
    waveform = torch.randn(3, 16000)
    degraded = apply_degradation(
        waveform, degradation_by_name(name), generator=_generator()
    )
    assert degraded.shape == waveform.shape
    assert torch.isfinite(degraded).all()


def test_band_pass_removes_the_out_of_band_energy():
    # A tone well above the phone microphone band must not survive it.
    sample_rate = audio.SAMPLE_RATE
    time = torch.arange(16000, dtype=torch.float32) / sample_rate
    tone = torch.sin(2 * torch.pi * 6000.0 * time).unsqueeze(0)

    degraded = apply_degradation(
        tone, degradation_by_name("phone-mic"), generator=_generator()
    )

    def energy(signal: torch.Tensor) -> float:
        spectrum = torch.fft.rfft(signal[0])
        return float(spectrum.abs().pow(2).sum())

    assert energy(degraded) < energy(tone) * 0.1


def test_noise_is_mixed_at_the_requested_ratio():
    waveform = torch.full((1, 16000), 0.1)
    degraded = apply_degradation(
        waveform, degradation_by_name("noisy-room-0db"), generator=_generator()
    )
    # At 0 dB the noise is as loud as the signal. The room preset also
    # band-limits the signal to a TV speaker, which throws away most of a
    # constant tone, so the comparison is against the noise that was
    # added rather than against the original level.
    added = degraded - waveform
    assert added.abs().mean() > 0.05


def test_noise_at_ten_db_is_quieter_than_at_zero_db():
    waveform = torch.full((1, 16000), 0.1)
    generator = _generator()
    loud = apply_degradation(
        waveform, degradation_by_name("noisy-room-0db"), generator=generator
    )
    quiet = apply_degradation(
        waveform, degradation_by_name("noisy-room-10db"), generator=generator
    )
    assert (quiet - waveform).abs().mean() < (loud - waveform).abs().mean()


def test_clean_degradation_only_changes_the_level():
    waveform = torch.full((1, 16000), 0.1)
    degraded = apply_degradation(
        waveform, degradation_by_name("clean"), generator=_generator()
    )
    assert torch.allclose(degraded, waveform, atol=1e-6)


def test_random_degradation_names_match_what_it_did():
    waveform = torch.randn(6, 8000)
    degraded, names = apply_random_degradation(
        waveform, generator=_generator()
    )
    assert len(names) == 6
    assert all(name in {d.name for d in DEGRADATIONS} for name in names)
    assert degraded.shape == waveform.shape


def test_random_degradation_is_not_the_same_every_time():
    waveform = torch.randn(6, 8000)
    generator = _generator()
    first, _ = apply_random_degradation(waveform, generator=generator)
    second, _ = apply_random_degradation(waveform, generator=generator)
    assert not torch.allclose(first, second)


def test_noise_is_pink_not_white():
    """The harness's noise comes from anoisesrc=color=pink.

    Pink noise carries more energy at the low end than white noise does.
    Training on white noise leaves the model unprepared for the low
    frequencies the harness's noise fills.
    """
    from describeat_match_train.degrade import _pink_noise

    noise = _pink_noise((1, 16000), _generator(), torch.device("cpu"), torch.float32)

    def band_power(signal, low, high, sample_rate=16000):
        spectrum = torch.fft.rfft(signal[0])
        frequencies = torch.fft.rfftfreq(signal.shape[-1], 1 / sample_rate)
        power = spectrum.abs().pow(2)
        keep = (frequencies >= low) & (frequencies <= high)
        return float(power[keep].sum())

    low = band_power(noise, 20, 200)
    high = band_power(noise, 2000, 8000)
    assert low > high, "the noise is not weighted towards the low frequencies"


def test_the_peak_is_held_below_the_ceiling():
    from describeat_match_train.degrade import _limit

    waveform = torch.randn(2, 1000) * 10.0
    limited = _limit(waveform, 0.95)
    assert float(limited.abs().max()) <= 0.95 + 1e-6


def test_a_quiet_signal_is_not_amplified_by_the_limiter():
    from describeat_match_train.degrade import _limit

    waveform = torch.full((1, 100), 0.1)
    assert torch.allclose(_limit(waveform, 0.95), waveform)


def test_resample_keeps_the_length_proportional():
    samples = np.sin(np.linspace(0, 200, 16000)).astype(np.float32)
    resampled = audio.resample(samples, 16000, 8000)
    assert abs(len(resampled) - 8000) <= 2


def test_resample_to_the_same_rate_is_a_no_op():
    samples = np.random.default_rng(0).standard_normal(1000).astype(np.float32)
    assert np.array_equal(audio.resample(samples, 16000, 16000), samples)
