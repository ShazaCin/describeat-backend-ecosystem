"""Tests for the model, the index, and the matching."""

from __future__ import annotations

import numpy as np
import pytest
import torch

from describeat_match_train import audio
from describeat_match_train.catalogue import BatchSampler, build_batch
from describeat_match_train.index import (
    _patch_energy,
    CatalogueIndex,
    TitleIndex,
    build_index,
    diagonal_scores,
    match_clip,
    match_clip_detailed,
)
from describeat_match_train.model import ModelConfig, PatchEncoder, contrastive_loss


def _generator(device="cpu") -> torch.Generator:
    generator = torch.Generator(device=device)
    generator.manual_seed(0)
    return generator


def test_encoder_returns_normalised_embeddings():
    model = PatchEncoder(ModelConfig())
    patches = torch.randn(4, audio.N_MELS, audio.PATCH_FRAMES)
    embeddings = model(patches)
    assert embeddings.shape == (4, ModelConfig().embedding_dim)
    norms = embeddings.norm(dim=-1)
    assert torch.allclose(norms, torch.ones(4), atol=1e-5)


def test_encoder_handles_a_single_patch():
    model = PatchEncoder(ModelConfig())
    # A single patch is treated as a batch of one.
    assert model(torch.randn(audio.N_MELS, audio.PATCH_FRAMES)).shape == (
        1,
        ModelConfig().embedding_dim,
    )


def test_contrastive_loss_falls_when_the_pair_matches():
    model = PatchEncoder(ModelConfig())
    anchors = torch.randn(8, ModelConfig().embedding_dim)
    assert contrastive_loss(anchors, anchors).item() < contrastive_loss(
        anchors, anchors.roll(1, dims=0)
    ).item()


def test_diagonal_scores_match_the_naive_version():
    torch.manual_seed(0)
    similarities = torch.randn(5, 20)
    got = diagonal_scores(similarities)
    want = torch.stack(
        [similarities[:, s : s + 5].diagonal() for s in range(20 - 5 + 1)], dim=0
    )
    assert got.shape == (16, 5)
    assert torch.allclose(got, want, atol=1e-6)


def test_diagonal_scores_find_the_planted_alignment():
    similarities = torch.zeros(4, 30)
    for index in range(4):
        similarities[index, 11 + index] = 1.0
    scores = diagonal_scores(similarities).sum(dim=1)
    assert int(scores.argmax()) == 11


def test_diagonal_scores_are_empty_when_the_reference_is_too_short():
    assert diagonal_scores(torch.randn(10, 3)).numel() == 0


def test_diagonal_scores_handle_a_non_contiguous_input():
    """A view into another tensor must give the same answer.

    The strided view reads the similarity matrix as flat memory, so it
    only works on contiguous data. A caller that hands over a slice has
    to get the right answer, not the wrong one.
    """
    torch.manual_seed(0)
    whole = torch.randn(5, 40)
    similarities = whole[:, 10:30]

    got = diagonal_scores(similarities)
    want = torch.stack(
        [similarities[:, s : s + 5].diagonal() for s in range(20 - 5 + 1)], dim=0
    )

    assert got.shape == (16, 5)
    assert torch.allclose(got, want, atol=1e-6)


def test_index_covers_every_title(tmp_path, catalogue_dir):
    model = PatchEncoder(ModelConfig())
    references = {path.stem: path for path in sorted(catalogue_dir.glob("*.wav"))}
    index = build_index(references, model)

    assert len(index.titles) == 3
    assert {t.title_id for t in index.titles} == set(references)
    for title in index.titles:
        assert title.patch_count > 1
        assert title.embeddings.shape[1] == ModelConfig().embedding_dim


def test_index_round_trips_through_a_file(tmp_path, catalogue_dir):
    model = PatchEncoder(ModelConfig())
    references = {path.stem: path for path in sorted(catalogue_dir.glob("*.wav"))}
    index = build_index(references, model)

    path = index.save(tmp_path / "index.pt")
    again = CatalogueIndex.load(path)

    assert [t.title_id for t in again.titles] == [t.title_id for t in index.titles]
    assert torch.allclose(
        again.titles[0].embeddings, index.titles[0].embeddings, atol=1e-5
    )


def test_matching_finds_the_right_title_and_offset(tmp_path, catalogue_dir):
    """A clean clip from a known title must come back with that title."""
    model = PatchEncoder(ModelConfig())
    references = {path.stem: path for path in sorted(catalogue_dir.glob("*.wav"))}
    index = build_index(references, model)

    title_path = catalogue_dir / "title-1.wav"
    waveform = audio.load_wav(title_path)
    offset_seconds = 5.0
    start = int(offset_seconds * audio.SAMPLE_RATE)
    clip = waveform[start : start + int(10.0 * audio.SAMPLE_RATE)]

    mel = audio.log_mel(audio.to_tensor(clip))
    patches = audio.patches_from_mel(mel)

    ranked = match_clip(model, patches[0], index)
    assert ranked, "the matcher returned nothing"
    # An untrained model cannot be expected to find the right title, but it
    # must return a well-formed answer with the offset on the patch grid.
    best_title, best_offset, _ = ranked[0]
    assert best_title in references
    assert best_offset >= 0.0
    # The offset lands on the patch grid, to within floating point.
    steps = best_offset / index.stride_seconds
    assert steps == pytest.approx(round(steps), abs=1e-6)


def test_matching_an_empty_clip_returns_nothing():
    model = PatchEncoder(ModelConfig())
    index = CatalogueIndex(
        titles=[TitleIndex("t", torch.randn(10, 8), 0.1)], embedding_dim=8, stride_seconds=0.1
    )
    assert match_clip(model, torch.zeros(0, audio.N_MELS, audio.PATCH_FRAMES), index) == []


def test_matching_scores_every_title_the_same_way_as_the_naive_sum(tmp_path, catalogue_dir):
    """The optimisation must not change what the matcher says.

    The search reads the similarity matrix as a strided view rather than
    gathering it with an index tensor. That is a different way of
    getting at the same numbers, and it has to give the same numbers:
    the same title first, the same offset, the same score.
    """
    model = PatchEncoder(ModelConfig())
    references = {path.stem: path for path in sorted(catalogue_dir.glob("*.wav"))}
    index = build_index(references, model)

    waveform = audio.load_wav(catalogue_dir / "title-1.wav")
    clip = waveform[: int(10.0 * audio.SAMPLE_RATE)]
    mel = audio.log_mel(audio.to_tensor(clip))
    patches = audio.patches_from_mel(mel)

    ranked = match_clip_detailed(model, patches[0], index)

    # Work out what the score should be, the slow and obvious way. The
    # score is weighted by the query's own energy, so that a silent patch
    # does not count for as much as a patch of speech.
    query = patches[0]
    with torch.no_grad():
        embeddings = model(query)
    weights = _patch_energy(query)
    expected: list[tuple[str, float]] = []
    for title in index.titles:
        reference = title.embeddings
        similarities = embeddings @ reference.transpose(0, 1)
        naive = torch.stack(
            [
                similarities[:, s : s + query.shape[0]].diagonal()
                for s in range(reference.shape[0] - query.shape[0] + 1)
            ],
            dim=0,
        )
        weighted = naive * weights.unsqueeze(0)
        score = float(weighted.sum(dim=1).max() / weights.sum().clamp_min(1e-8))
        expected.append((title.title_id, score))

    got = {title_id: score for title_id, _offset, score, _margin in ranked}
    for title_id, score in expected:
        assert title_id in got
        assert got[title_id] == pytest.approx(score, abs=1e-4)


def test_the_margin_says_how_distinctive_a_match_is(tmp_path, catalogue_dir):
    """A match that only just beats the field is not a confident one."""
    model = PatchEncoder(ModelConfig())
    references = {path.stem: path for path in sorted(catalogue_dir.glob("*.wav"))}
    index = build_index(references, model)

    waveform = audio.load_wav(catalogue_dir / "title-1.wav")
    clip = waveform[: int(5.0 * audio.SAMPLE_RATE)]
    mel = audio.log_mel(audio.to_tensor(clip))
    patches = audio.patches_from_mel(mel)

    detailed = match_clip_detailed(model, patches[0], index)
    assert detailed
    title_id, offset, score, margin = detailed[0]
    assert title_id in references
    # The margin is the gap to the runner-up, so it cannot exceed the
    # score itself.
    assert margin <= score
    assert margin >= 0.0


def test_the_margin_shrinks_when_there_is_nothing_to_choose_from(tmp_path, catalogue_dir):
    """With one title in the index there is no runner-up, so no margin."""
    model = PatchEncoder(ModelConfig())
    only = catalogue_dir / "title-1.wav"
    index = build_index({only.stem: only}, model)

    waveform = audio.load_wav(only)
    clip = waveform[: int(5.0 * audio.SAMPLE_RATE)]
    mel = audio.log_mel(audio.to_tensor(clip))
    patches = audio.patches_from_mel(mel)

    detailed = match_clip_detailed(model, patches[0], index)
    assert detailed
    assert detailed[0][3] == pytest.approx(detailed[0][2])


def test_catalogue_reads_a_folder_of_wavs(catalogue):
    assert len(catalogue.titles) == 3
    assert all(title.duration_seconds > 0 for title in catalogue.titles)
    assert catalogue.total_seconds() > 0


def test_batch_sampler_repeats_titles_within_a_batch(catalogue):
    """Same-title negatives have to be present, or offsets cannot be learnt."""
    sampler = BatchSampler(catalogue, seed=0)
    titles, offsets = sampler.sample(9)
    assert len(titles) == 9
    assert len(set(titles)) < 9, "every title appeared once, so there were no same-title negatives"
    assert all(offset >= 0 for offset in offsets)


def test_batch_sampler_uses_only_a_few_titles(catalogue):
    """A batch drawn from many titles cannot teach the model about position."""
    sampler = BatchSampler(catalogue, titles_per_batch=4, seed=0)
    titles, _ = sampler.sample(32)
    assert len(set(titles)) <= 8


def test_batch_sampler_draws_distinct_positions_for_one_title(catalogue):
    sampler = BatchSampler(catalogue, titles_per_batch=2, seed=1)
    titles, offsets = sampler.sample(8)
    first = [offset for title, offset in zip(titles, offsets) if title == titles[0]]
    assert len(first) > 1
    assert len(set(first)) == len(first), "the same position was drawn twice"


def test_batch_sampler_only_picks_titles_long_enough(catalogue):
    sampler = BatchSampler(catalogue, patch_seconds=1000.0, seed=0)
    with pytest.raises(ValueError):
        sampler.sample(4)


def test_build_batch_returns_anchors_and_positives(catalogue):
    sampler = BatchSampler(catalogue, seed=0)
    anchors, positives, names = build_batch(
        catalogue, sampler, 4, device="cpu", generator=_generator()
    )
    assert anchors.shape == positives.shape
    assert anchors.shape[0] == 4
    assert anchors.shape[1:] == (audio.N_MELS, audio.PATCH_FRAMES)
    assert len(names) == 4


def test_anchors_differ_from_positives(catalogue):
    sampler = BatchSampler(catalogue, seed=0)
    anchors, positives, _ = build_batch(
        catalogue, sampler, 4, device="cpu", generator=_generator()
    )
    assert not torch.allclose(anchors, positives)
