from __future__ import annotations

import random

import pytest

from describeat_match_eval import cli, media
from describeat_match_eval.clips import PRESETS, NoiseSource, make_clip_set, render_clip, resolve_presets
from describeat_match_eval.errors import MediaError
from describeat_match_eval.manifest import read_manifest

from .conftest import requires_ffmpeg, write_reference

pytestmark = [requires_ffmpeg, pytest.mark.ffmpeg]


def test_probe_and_level(reference_wav):
    assert media.probe_duration(reference_wav) == pytest.approx(60.0, abs=0.05)
    level = media.mean_volume_db(["-i", str(reference_wav)])
    assert -40 < level < 0


def test_to_mp3_bytes(reference_wav):
    data = media.to_mp3_bytes(reference_wav)
    assert len(data) > 1000
    assert data[:3] == b"ID3" or data[0] == 0xFF


def test_render_noisy_clip_keeps_the_length(reference_wav, tmp_path):
    out = render_clip(
        reference_wav, tmp_path / "clip.mp3",
        start=12.0, duration=10.0, preset=PRESETS["noisy-room-0db"],
        signal_level_db=media.mean_volume_db(["-ss", "12", "-t", "10", "-i", str(reference_wav)]),
        noise=NoiseSource(), rng=random.Random(1),
    )
    assert media.probe_duration(out) == pytest.approx(10.0, abs=0.1)


def test_render_with_a_noise_file_and_speedup(reference_wav, other_wav, tmp_path):
    for preset in ("noisy-room-10db", "pal-speedup"):
        out = render_clip(
            reference_wav, tmp_path / f"{preset}.mp3",
            start=5.0, duration=8.0, preset=PRESETS[preset], signal_level_db=-20.0,
            noise=NoiseSource(other_wav), rng=random.Random(2),
        )
        assert media.probe_duration(out) == pytest.approx(8.0, abs=0.1)


def test_make_clip_set_labels_every_clip(reference_wav, other_wav, tmp_path):
    manifest_path, clips = make_clip_set(
        {"T1": reference_wav}, tmp_path / "set",
        clips_per_title=2, duration=5.0,
        presets=resolve_presets(["clean", "noisy-room-10db"]),
        negatives=[other_wav], seed=3,
    )
    assert len(clips) == 8
    rows = read_manifest(manifest_path)
    positives = [c for c in rows if not c.is_negative]
    negatives = [c for c in rows if c.is_negative]
    assert len(positives) == 4 and len(negatives) == 4
    assert all(c.audio_path.is_file() for c in rows)
    assert all("source:synthetic" in c.tags for c in rows)
    assert all("negative" in c.tags for c in negatives)
    assert "noise:pink" in rows[1].tags

    # Both presets of one position share the same label, so they are paired.
    assert positives[0].expected_offset_seconds == positives[1].expected_offset_seconds
    assert all(0 <= c.expected_offset_seconds <= 55 for c in positives)


def test_same_seed_same_positions(reference_wav, tmp_path):
    kwargs = dict(clips_per_title=3, duration=5.0, presets=resolve_presets(["clean"]), seed=11)
    _, first = make_clip_set({"T1": reference_wav}, tmp_path / "a", **kwargs)
    _, second = make_clip_set({"T1": reference_wav}, tmp_path / "b", **kwargs)
    assert [c.expected_offset_seconds for c in first] == [c.expected_offset_seconds for c in second]


def test_too_short_reference_is_explained(tmp_path):
    short = write_reference(tmp_path / "short.wav", seconds=3.0)
    with pytest.raises(MediaError, match="too short"):
        make_clip_set({"T1": short}, tmp_path / "set", clips_per_title=1, duration=10.0,
                      presets=resolve_presets(["clean"]))


def test_unknown_preset_is_explained():
    with pytest.raises(MediaError, match="Unknown preset"):
        resolve_presets(["clean", "underwater"])


def test_cli_make_clips(reference_wav, tmp_path, capsys):
    code = cli.main([
        "make-clips", "--reference", f"T1={reference_wav}", "-o", str(tmp_path / "set"),
        "-n", "1", "--duration", "4", "--presets", "clean,tv-speaker", "--quiet",
    ])
    assert code == 0
    assert "Wrote 2 clips" in capsys.readouterr().out
    assert (tmp_path / "set" / "manifest.csv").is_file()
