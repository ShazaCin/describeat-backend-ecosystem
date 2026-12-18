"""The whole stack, against real artifacts on disk.

The other tests use a stand-in for the matcher, because they are about
the protocol. This one is about the plumbing: a real checkpoint, a real
index and a real catalogue file, written to disk and read back through
the same paths a deployment uses.

It is the test that would catch a change in the match-service's
interfaces — a renamed method, a changed argument — before a
deployment found it.
"""

from __future__ import annotations

import json

import numpy as np
import pytest
import torch

from describeat_match_mcp.server import LazyMatcher, build_server

from describeat_match_train.index import CatalogueIndex, TitleIndex
from describeat_match_train.model import ModelConfig, PatchEncoder, save_checkpoint


DIM = 16

TITLE_ID = "2b237778-0000-4000-8000-000000000001"
OTHER_TITLE_ID = "2b237778-0000-4000-8000-000000000002"


@pytest.fixture(scope="module")
def artifacts(tmp_path_factory):
    """A checkpoint, an index and a catalogue, on disk."""
    directory = tmp_path_factory.mktemp("artifacts")

    torch.manual_seed(0)
    model = PatchEncoder(ModelConfig(embedding_dim=DIM))
    model_path = directory / "model.pt"
    save_checkpoint(model_path, model, ModelConfig(embedding_dim=DIM))

    torch.manual_seed(1)
    titles = ["the-kitchen", "other-show"]
    embeddings = torch.randn(len(titles), 2, DIM)
    index_path = directory / "index.pt"
    CatalogueIndex(
        titles=[
            TitleIndex(title_id, embeddings[index], 0.1)
            for index, title_id in enumerate(titles)
        ],
        embedding_dim=DIM,
        stride_seconds=0.1,
    ).save(index_path)

    catalogue_path = directory / "catalogue.json"
    catalogue_path.write_text(
        json.dumps(
            {
                "titles": {
                    "the-kitchen": {
                        "title_id": TITLE_ID,
                        "song_id": 11,
                        "name": "The Kitchen",
                    },
                    "other-show": {
                        "title_id": OTHER_TITLE_ID,
                        "song_id": 12,
                        "name": "Other Show",
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    return {
        "model": str(model_path),
        "index": str(index_path),
        "catalogue": str(catalogue_path),
    }


async def test_the_real_catalogue_is_searchable(artifacts):
    """The names in the catalogue file come back through the tool."""
    matcher = LazyMatcher(
        artifacts["model"],
        artifacts["index"],
        artifacts["catalogue"],
        device="cpu",
    )

    result = await _call(build_server(matcher), "search_catalogue", {"query": "kitchen"})

    assert result["status"] == "SUCCESS"
    assert result["titles"] == [
        {
            "title_id": TITLE_ID,
            "song_id": 11,
            "name": "The Kitchen",
            "key": "the-kitchen",
        }
    ]
    assert result["total_in_catalogue"] == 2


async def test_the_whole_catalogue_can_be_listed(artifacts):
    matcher = LazyMatcher(
        artifacts["model"],
        artifacts["index"],
        artifacts["catalogue"],
        device="cpu",
    )

    result = await _call(build_server(matcher), "search_catalogue", {})

    assert result["returned"] == 2
    assert [title["name"] for title in result["titles"]] == ["Other Show", "The Kitchen"]


async def test_the_real_matcher_reports_its_own_health(artifacts):
    """The health figures come from the real index, not a stand-in."""
    matcher = LazyMatcher(
        artifacts["model"],
        artifacts["index"],
        artifacts["catalogue"],
        device="cpu",
    )

    result = await _call(build_server(matcher), "catalogue_status", {})

    assert result["status"] == "OK"
    assert result["titles"] == 2
    # Two patches per title: the index was built with two rows each.
    assert result["patches"] == 4
    assert result["device"] == "cpu"
    assert result["confidence_check"] == 0.85
    assert result["problems"] == []


async def test_a_recording_is_matched_against_the_real_index(artifacts, tmp_path):
    """The whole path: a file on disk, through the matcher, to a title.

    The recording is noise, so the match will not be confident. What
    matters is that the answer comes back in the app's shape and names a
    title from the real catalogue.
    """
    recording = tmp_path / "recording.mp3"
    _write_silence(recording)

    matcher = LazyMatcher(
        artifacts["model"],
        artifacts["index"],
        artifacts["catalogue"],
        device="cpu",
    )

    result = await _call(
        build_server(matcher), "match_audio", {"audio_path": str(recording)}
    )

    assert result["status"] in {"SUCCESS", "FAILED"}
    if result["status"] == "SUCCESS":
        assert "match" in result or "closest_matches" in result
        assert result["confidence_check_value"] == 0.85


# -- helpers -----------------------------------------------------------


async def _call(server, name: str, arguments: dict) -> dict:
    from mcp import Client

    async with Client(server) as client:
        result = await client.call_tool(name, arguments)

    value = getattr(result, "structured_content", None)
    if value is None:
        value = getattr(result, "structuredContent")
    return value


def _write_silence(path) -> None:
    """A short, decodable recording.

    Silence is enough: the point is that the file reaches the decoder
    and comes back, not that it matches anything.
    """
    import subprocess

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-ar",
            "16000",
            "-ac",
            "1",
            str(path),
        ],
        capture_output=True,
        check=True,
    )
