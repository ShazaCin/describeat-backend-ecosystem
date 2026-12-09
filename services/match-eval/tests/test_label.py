from __future__ import annotations

import random

import pytest

from describeat_match_eval import cli, media
from describeat_match_eval.clips import PRESETS, NoiseSource, render_clip
from describeat_match_eval.errors import LabelError
from describeat_match_eval.label import align, cut_slices, label_recording, parse_time
from describeat_match_eval.manifest import read_manifest

from .conftest import requires_ffmpeg, requires_numpy


@pytest.mark.parametrize(
    "text, seconds",
    [("754", 754.0), ("754.5", 754.5), ("12:34", 754.0), ("1:02:03.5", 3723.5)],
)
def test_parse_time(text, seconds):
    assert parse_time(text) == pytest.approx(seconds)


@pytest.mark.parametrize("text", ["", "soon", "1:2:3:4", "-5"])
def test_parse_time_rejects_nonsense(text):
    with pytest.raises(LabelError):
        parse_time(text)


TRUE_START = 17.37


@pytest.fixture
def recording(reference_wav, tmp_path):
    """A 'living room' recording: 30 s of the title from 17.37 s, through a room, with noise."""
    level = media.mean_volume_db(["-ss", str(TRUE_START), "-t", "30", "-i", str(reference_wav)])
    return render_clip(
        reference_wav, tmp_path / "living-room.mp3",
        start=TRUE_START, duration=30.0, preset=PRESETS["noisy-room-10db"],
        signal_level_db=level, noise=NoiseSource(), rng=random.Random(5),
    )


@requires_ffmpeg
@requires_numpy
@pytest.mark.ffmpeg
def test_align_finds_the_start_from_a_rough_guess(recording, reference_wav):
    alignment = align(recording, reference_wav, approx_offset=TRUE_START + 8, search_seconds=15)
    assert alignment.offset_seconds == pytest.approx(TRUE_START, abs=0.05)
    assert alignment.reliable()


@requires_ffmpeg
@requires_numpy
@pytest.mark.ffmpeg
def test_label_recording_aligns_every_slice(recording, reference_wav):
    anchor, slices = label_recording(
        recording, reference_wav, approx_offset=TRUE_START - 6, clip_seconds=10.0,
    )
    assert anchor.offset_seconds == pytest.approx(TRUE_START, abs=0.05)
    assert len(slices) == 3
    for item in slices:
        assert item.reliable
        assert item.alignment.offset_seconds == pytest.approx(TRUE_START + item.recording_start, abs=0.05)


@requires_ffmpeg
@requires_numpy
@pytest.mark.ffmpeg
def test_wrong_title_is_refused(recording, other_wav):
    with pytest.raises(LabelError, match="Could not find"):
        label_recording(recording, other_wav, approx_offset=10.0, search_seconds=10)


@requires_ffmpeg
@requires_numpy
@pytest.mark.ffmpeg
def test_cut_slices_writes_real_clips(recording, reference_wav, tmp_path):
    _, slices = label_recording(recording, reference_wav, approx_offset=TRUE_START, clip_seconds=10.0)
    clips = cut_slices(
        recording, slices, title_id="T1", out_dir=tmp_path / "real",
        clip_seconds=10.0, tags="noise:pink;device:test",
    )
    assert [c.clip_id for c in clips] == ["living-room-000", "living-room-001", "living-room-002"]
    assert clips[0].tags == ("source:real", "noise:pink", "device:test")
    assert all(c.audio_path.is_file() for c in clips)


@requires_ffmpeg
@requires_numpy
@pytest.mark.ffmpeg
def test_cli_label_appends_to_a_manifest(recording, reference_wav, tmp_path, capsys):
    manifest = tmp_path / "manifest.csv"
    args = [
        "label", str(recording), "--title-id", "T1", "--reference", str(reference_wav),
        "--approx-start", "0:20", "--out-dir", str(tmp_path / "real"), "--manifest", str(manifest),
    ]
    assert cli.main(args) == 0
    assert "Slices aligned reliably: 3 of 3." in capsys.readouterr().out
    assert len(read_manifest(manifest)) == 3

    # Running it again would duplicate the clip IDs, and is refused.
    assert cli.main(args) == 2
    assert "--id-prefix" in capsys.readouterr().err
