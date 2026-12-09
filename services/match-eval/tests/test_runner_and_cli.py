from __future__ import annotations

import json
from pathlib import Path

import pytest

from describeat_match_eval import cli
from describeat_match_eval.errors import ResultsError
from describeat_match_eval.manifest import Clip, read_manifest, write_manifest
from describeat_match_eval.runner import load_results, run_evaluation

from .fake_matchers import ANSWERS_ENV, TableMatcher


@pytest.fixture
def clip_set(tmp_path):
    """Four clips on disk and a manifest describing them."""
    audio = tmp_path / "audio"
    audio.mkdir()
    clips = []
    rows = [
        ("good", "T1", 100.0, "preset:clean"),
        ("off", "T1", 200.0, "preset:noisy"),
        ("crash", "T2", 50.0, "preset:noisy"),
        ("stranger", None, None, "negative"),
    ]
    for clip_id, title, offset, tag in rows:
        path = audio / f"{clip_id}.mp3"
        path.write_bytes(b"not really audio")
        clips.append(Clip(clip_id, path, title, offset, (tag,)))
    manifest = write_manifest(tmp_path / "manifest.csv", clips)
    return manifest, read_manifest(manifest)


ANSWERS = {
    "good.mp3": {"title": "T1", "offset": 100.2, "confidence": 0.9},
    "off.mp3": {"title": "T1", "offset": 230.0, "confidence": 0.86},
    "crash.mp3": {"raise": "model exploded"},
    "stranger.mp3": {},
}

BETTER = {
    **ANSWERS,
    "off.mp3": {"title": "T1", "offset": 200.1, "confidence": 0.9},
    "crash.mp3": {"title": "T2", "offset": 50.0, "confidence": 0.9},
}


def test_run_records_answers_and_survives_a_crash(clip_set, tmp_path):
    manifest, clips = clip_set
    out = tmp_path / "results.jsonl"
    seen = []
    info, results = run_evaluation(
        clips, TableMatcher(ANSWERS), out, manifest_label="manifest.csv",
        on_progress=lambda i, n, r: seen.append((i, n)),
    )

    assert seen == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert results[2].error == "RuntimeError: model exploded"
    assert results[0].response.accepted.offset_seconds == 100.2

    info_again, results_again = load_results(out)
    assert info_again.manifest_digest == info.manifest_digest
    assert [r.clip.clip_id for r in results_again] == ["good", "off", "crash", "stranger"]
    assert results_again[0].response == results[0].response


def test_missing_audio_is_an_error_not_a_crash(tmp_path):
    clip = Clip("ghost", tmp_path / "ghost.mp3", "T1", 1.0)
    _, results = run_evaluation([clip], TableMatcher({}), tmp_path / "r.jsonl")
    assert "not found" in results[0].error


def test_partial_last_line_is_tolerated(clip_set, tmp_path):
    _, clips = clip_set
    out = tmp_path / "results.jsonl"
    run_evaluation(clips, TableMatcher(ANSWERS), out)
    with out.open("a", encoding="utf-8") as handle:
        handle.write('{"type": "clip", "clip": {"clip_')
    _, results = load_results(out)
    assert len(results) == 4


def test_results_without_header_are_rejected(tmp_path):
    out = tmp_path / "r.jsonl"
    out.write_text('{"type": "clip"}\n', encoding="utf-8")
    with pytest.raises(ResultsError):
        load_results(out)


# ---------------------------------------------------------------------------
# End to end through the command line


def _answers_file(tmp_path, name, answers):
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(answers), encoding="utf-8")
    return path


def test_cli_run_score_compare(clip_set, tmp_path, monkeypatch, capsys):
    manifest, _ = clip_set
    matcher = "python:tests.fake_matchers:table"

    monkeypatch.setenv(ANSWERS_ENV, str(_answers_file(tmp_path, "baseline", ANSWERS)))
    code = cli.main([
        "run", "--manifest", str(manifest), "--matcher", matcher,
        "-o", str(tmp_path / "baseline.jsonl"), "--report", str(tmp_path / "baseline.json"),
    ])
    output = capsys.readouterr().out
    assert code == 0
    assert "Clip 3 of 4, crash: error: RuntimeError: model exploded" in output
    assert "Synced correctly: 1 of 3" in output

    monkeypatch.setenv(ANSWERS_ENV, str(_answers_file(tmp_path, "candidate", BETTER)))
    assert cli.main([
        "run", "--manifest", str(manifest), "--matcher", matcher,
        "-o", str(tmp_path / "candidate.jsonl"), "--quiet",
    ]) == 0
    capsys.readouterr()

    # Re-scoring with a looser tolerance changes nothing about the run itself.
    assert cli.main(["score", str(tmp_path / "baseline.jsonl"), "--tolerance", "60", "--json"]) == 0
    loose = json.loads(capsys.readouterr().out)
    assert loose["synced"] == 2

    code = cli.main(["compare", str(tmp_path / "baseline.json"), str(tmp_path / "candidate.jsonl")])
    text = capsys.readouterr().out
    assert code == 0, text
    assert "Verdict: pass." in text

    code = cli.main(["compare", str(tmp_path / "candidate.jsonl"), str(tmp_path / "baseline.jsonl"), "--json"])
    assert code == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "fail"


def test_cli_filters_by_tag_and_limit(clip_set, tmp_path, monkeypatch, capsys):
    manifest, _ = clip_set
    monkeypatch.setenv(ANSWERS_ENV, str(_answers_file(tmp_path, "a", ANSWERS)))
    code = cli.main([
        "run", "--manifest", str(manifest), "--matcher", "python:tests.fake_matchers:table",
        "-o", str(tmp_path / "r.jsonl"), "--tag", "preset:noisy", "--limit", "1", "--json",
    ])
    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert report["scored_clips"] == 1
    assert report["run"]["manifest"].endswith("(filtered)")


def test_cli_reports_errors_plainly(tmp_path, capsys):
    code = cli.main(["run", "--manifest", str(tmp_path / "nope.csv"), "--matcher", "http://x", "-o", "r.jsonl"])
    assert code == 2
    assert capsys.readouterr().err.startswith("Error: The manifest")


def test_cli_token_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv(cli.TOKEN_ENV, "abc")
    assert cli._parse_headers([]) == {"Authorization": "Bearer abc"}
    assert cli._parse_headers(["Authorization: Basic x"]) == {"Authorization": "Basic x"}
    monkeypatch.delenv(cli.TOKEN_ENV)
    assert cli._parse_headers(["X-Api-Key: k"]) == {"X-Api-Key": "k"}


def test_cli_presets(capsys):
    assert cli.main(["presets"]) == 0
    assert "noisy-room-0db:" in capsys.readouterr().out
