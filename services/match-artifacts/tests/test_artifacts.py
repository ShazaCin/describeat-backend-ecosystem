"""Tests for publishing and fetching the matcher's artefacts.

These use a fake S3 client rather than a real one, so the tests need
no network access and no AWS credentials.
"""

from __future__ import annotations

import json
import sys
import types

import pytest

from describeat_match_artifacts.manifest import (
    CURRENT_KEY,
    Manifest,
    ManifestError,
    build_manifest,
    file_digest,
)
from describeat_match_artifacts.storage import (
    ArtifactError,
    build_client,
    fetch,
    fetch_manifest,
    load_bucket,
    load_endpoint,
    load_prefix,
    load_region,
    publish,
    watch,
)


class FakeS3Client:
    """A stand-in for a boto3 S3 client that keeps objects in a dict."""

    def __init__(self):
        self.objects: dict[tuple[str, str], bytes] = {}
        self.uploads: list[tuple[str, str]] = []
        self.downloads: list[tuple[str, str]] = []

    def upload_file(self, source: str, bucket: str, key: str, ExtraArgs=None):
        with open(source, "rb") as handle:
            payload = handle.read()
        self.uploads.append((bucket, key))
        self.objects[(bucket, key)] = payload

    def download_file(self, bucket: str, key: str, destination: str) -> None:
        self.downloads.append((bucket, key))
        with open(destination, "wb") as handle:
            handle.write(self.objects[(bucket, key)])


@pytest.fixture
def artefacts(tmp_path):
    """Three artefact files, and the paths to them."""
    model = tmp_path / "model.pt"
    index = tmp_path / "index.pt"
    catalogue = tmp_path / "catalogue.json"
    model.write_bytes(b"a checkpoint")
    index.write_bytes(b"an index")
    catalogue.write_text('{"titles": {}}', encoding="utf-8")
    return model, index, catalogue


# --- The manifest ----------------------------------------------------------


def test_the_manifest_names_each_artefact_after_its_contents(artefacts):
    model, index, catalogue = artefacts
    manifest = build_manifest(model, index, catalogue)

    assert file_digest(model) in manifest.model
    assert file_digest(index) in manifest.index
    assert file_digest(catalogue) in manifest.catalogue


def test_the_version_changes_when_an_artefact_changes(artefacts, tmp_path):
    model, index, catalogue = artefacts
    before = build_manifest(model, index, catalogue)

    catalogue.write_text('{"titles": {"a": {}}}', encoding="utf-8")
    after = build_manifest(model, index, catalogue)

    assert before.version != after.version


def test_the_version_does_not_change_when_nothing_changes(artefacts):
    model, index, catalogue = artefacts
    assert (
        build_manifest(model, index, catalogue).version
        == build_manifest(model, index, catalogue).version
    )


def test_a_manifest_missing_a_key_is_refused():
    with pytest.raises(ManifestError) as excinfo:
        Manifest.from_dict({"version": "v", "model": "m", "index": "i"})

    assert "catalogue" in str(excinfo.value)


def test_a_manifest_that_is_not_json_is_refused():
    with pytest.raises(ManifestError):
        Manifest.from_json("not json at all")


# --- Publishing ------------------------------------------------------------


def test_publishing_writes_the_manifest_last(artefacts):
    model, index, catalogue = artefacts
    client = FakeS3Client()

    publish(model, index, catalogue, "a-bucket", client=client)

    # The manifest is the pointer that says the three belong together,
    # so it must be written after them.
    assert client.uploads[-1] == ("a-bucket", CURRENT_KEY)


def test_publishing_writes_all_three(artefacts):
    model, index, catalogue = artefacts
    client = FakeS3Client()

    report = publish(model, index, catalogue, "a-bucket", client=client)

    assert len(client.uploads) == 4, "three artefacts and the manifest"
    assert report["bucket"] == "a-bucket"
    assert report["version"]


def test_publishing_under_a_prefix(artefacts):
    model, index, catalogue = artefacts
    client = FakeS3Client()

    publish(model, index, catalogue, "a-bucket", prefix="catalogue", client=client)

    for _, key in client.uploads:
        assert key.startswith("catalogue/")


def test_publishing_an_artefact_that_is_not_there_is_refused(tmp_path):
    client = FakeS3Client()

    with pytest.raises(ArtifactError) as excinfo:
        publish(
            tmp_path / "nope.pt",
            tmp_path / "nope.pt",
            tmp_path / "nope.pt",
            "a-bucket",
            client=client,
        )

    assert "does not exist" in str(excinfo.value)
    assert client.uploads == [], "nothing was published"


# --- Fetching --------------------------------------------------------------


def test_fetching_writes_the_catalogue_file_before_the_index(artefacts, tmp_path):
    """The catalogue file must never be behind the index.

    The catalogue file is what turns an index key into the title id the
    app looks a title up by. The index going first leaves a title that
    cannot be resolved briefly, which is harmless; the other way round
    answers a title with the wrong id, and the sync lands nowhere.
    """
    model, index, catalogue = artefacts
    client = FakeS3Client()
    publish(model, index, catalogue, "a-bucket", client=client)

    destination = tmp_path / "fetched"
    fetch("a-bucket", destination, client=client)

    fetched = [key for _, key in client.downloads]
    catalogue_key = next(k for k in fetched if k.startswith("catalogue/"))
    index_key = next(k for k in fetched if k.startswith("index/"))

    assert fetched.index(catalogue_key) < fetched.index(index_key)


def test_fetching_gives_back_the_same_three(artefacts, tmp_path):
    model, index, catalogue = artefacts
    client = FakeS3Client()
    publish(model, index, catalogue, "a-bucket", client=client)

    destination = tmp_path / "fetched"
    report = fetch("a-bucket", destination, client=client)

    assert (destination / "model.pt").read_bytes() == b"a checkpoint"
    assert (destination / "index.pt").read_bytes() == b"an index"
    assert json.loads((destination / "catalogue.json").read_text()) == {"titles": {}}
    assert report["version"]


def test_fetching_a_set_that_was_published_twice_is_matched(artefacts, tmp_path):
    """A fetcher gets the three from the same publish, not mixed ones.

    The index is newer than the catalogue file describes would give
    answers the app cannot resolve, so the manifest has to point at
    one matched set.
    """
    model, index, catalogue = artefacts
    client = FakeS3Client()
    publish(model, index, catalogue, "a-bucket", client=client)

    # A second publish, with a different catalogue file.
    catalogue.write_text('{"titles": {"new": {}}}', encoding="utf-8")
    publish(model, index, catalogue, "a-bucket", client=client)

    destination = tmp_path / "fetched"
    fetch("a-bucket", destination, client=client)

    # The catalogue file fetched is the one the manifest points at,
    # which is the newest set.
    assert json.loads((destination / "catalogue.json").read_text()) == {
        "titles": {"new": {}}
    }


def test_fetching_from_a_bucket_with_nothing_in_it_is_refused(tmp_path):
    client = FakeS3Client()

    with pytest.raises(ArtifactError) as excinfo:
        fetch("an-empty-bucket", tmp_path / "fetched", client=client)

    assert "no published manifest" in str(excinfo.value)


def test_reading_the_manifest_of_a_bucket_with_nothing_in_it_is_refused():
    client = FakeS3Client()

    with pytest.raises(ArtifactError):
        fetch_manifest("an-empty-bucket", client=client)


def test_watching_fetches_again_when_the_set_changes(artefacts, tmp_path):
    """A new title has to reach a running deployment without a restart."""
    model, index, catalogue = artefacts
    client = FakeS3Client()
    publish(model, index, catalogue, "a-bucket", client=client)

    destination = tmp_path / "fetched"
    fetched: list[str] = []

    # Stop after the second pass.
    passes = {"count": 0}

    def stop() -> bool:
        passes["count"] += 1
        return passes["count"] > 2

    def sleep(_seconds: float) -> None:
        # A second publish, so the second pass has something new.
        catalogue.write_text('{"titles": {"new": {}}}', encoding="utf-8")
        publish(model, index, catalogue, "a-bucket", client=client)

    watch(
        "a-bucket",
        destination,
        client=client,
        sleep=sleep,
        on_fetch=lambda report: fetched.append(report["version"]),
        stop=stop,
    )

    assert len(fetched) == 2, "the first fetch, and the one after the change"
    assert fetched[0] != fetched[1]


def test_watching_does_not_fetch_again_when_nothing_changed(artefacts, tmp_path):
    model, index, catalogue = artefacts
    client = FakeS3Client()
    publish(model, index, catalogue, "a-bucket", client=client)

    destination = tmp_path / "fetched"
    fetched: list[str] = []
    passes = {"count": 0}

    def stop() -> bool:
        passes["count"] += 1
        return passes["count"] > 3

    watch(
        "a-bucket",
        destination,
        client=client,
        sleep=lambda _seconds: None,
        on_fetch=lambda report: fetched.append(report["version"]),
        stop=stop,
    )

    assert len(fetched) == 1, "the set did not change, so nothing was refetched"


def test_watching_survives_a_bucket_that_is_not_there(tmp_path):
    """A bucket that is briefly unavailable is not a reason to stop."""
    client = FakeS3Client()
    fetched: list[str] = []
    passes = {"count": 0}

    def stop() -> bool:
        passes["count"] += 1
        return passes["count"] > 2

    watch(
        "an-empty-bucket",
        tmp_path / "fetched",
        client=client,
        sleep=lambda _seconds: None,
        on_fetch=lambda report: fetched.append(report["version"]),
        stop=stop,
    )

    assert fetched == []


def test_fetching_writes_the_file_atomically(artefacts, tmp_path):
    """A reader must never see half a file.

    The matcher reads these files while it is running, and it reads
    them when it notices they have changed -- which is exactly while
    a download is in progress.
    """
    model, index, catalogue = artefacts
    client = FakeS3Client()
    publish(model, index, catalogue, "a-bucket", client=client)

    target_dir = tmp_path / "fetched"

    # The name each artefact ends up with, so the check knows which
    # final file to look for.
    finals = {
        "model/": "model.pt",
        "index/": "index.pt",
        "catalogue/": "catalogue.json",
    }

    # What was already in the directory when each download started.
    seen: list[tuple[str, list[str]]] = []

    original = client.download_file

    def watched(bucket: str, key: str, destination: str) -> None:
        final = next(
            (name for prefix, name in finals.items() if key.startswith(prefix)),
            "",
        )
        names = sorted(p.name for p in target_dir.iterdir())
        seen.append((final, names))
        original(bucket, key, destination)

    client.download_file = watched
    fetch("a-bucket", target_dir, client=client)

    assert seen, "nothing was downloaded"
    for final, names in seen:
        if final == "":
            # The manifest, which is not one of the three artefacts.
            continue
        # The file being downloaded was not yet at its final name, so
        # a reader could not have seen it half-written.
        assert final not in names, f"{final} was written in place"


def test_a_failed_download_leaves_no_temporary_file(artefacts, tmp_path):
    """A failed download must not leave rubbish in the directory."""
    model, index, catalogue = artefacts
    client = FakeS3Client()
    publish(model, index, catalogue, "a-bucket", client=client)

    destination = tmp_path / "fetched"

    def failing(bucket: str, key: str, destination: str) -> None:
        raise OSError("the connection dropped")

    client.download_file = failing

    with pytest.raises(ArtifactError):
        fetch("a-bucket", destination, client=client)

    leftovers = [p.name for p in destination.iterdir() if ".download-" in p.name]
    assert leftovers == [], f"a temporary file was left behind: {leftovers}"


# --- Configuration ---------------------------------------------------------


def test_the_bucket_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("DESCRIBEAT_MATCH_ARTIFACT_BUCKET", "from-the-environment")
    assert load_bucket() == "from-the-environment"


def test_no_bucket_configured_is_not_an_error(monkeypatch):
    monkeypatch.delenv("DESCRIBEAT_MATCH_ARTIFACT_BUCKET", raising=False)
    assert load_bucket() is None


def test_the_endpoint_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv(
        "DESCRIBEAT_MATCH_ARTIFACT_ENDPOINT",
        "https://account.r2.cloudflarestorage.com",
    )
    assert load_endpoint() == "https://account.r2.cloudflarestorage.com"


def test_the_endpoint_comes_from_the_command_line_first(monkeypatch):
    monkeypatch.setenv(
        "DESCRIBEAT_MATCH_ARTIFACT_ENDPOINT", "https://from-the-environment"
    )
    assert load_endpoint("https://from-the-command-line") == (
        "https://from-the-command-line"
    )


def test_no_endpoint_configured_means_aws(monkeypatch):
    """An unset endpoint is AWS S3, which is what the tool always did."""
    monkeypatch.delenv("DESCRIBEAT_MATCH_ARTIFACT_ENDPOINT", raising=False)
    assert load_endpoint() is None


def test_a_trailing_slash_is_trimmed_from_the_endpoint(monkeypatch):
    """A trailing slash on an endpoint URL confuses the S3 signer."""
    monkeypatch.setenv(
        "DESCRIBEAT_MATCH_ARTIFACT_ENDPOINT",
        "https://account.r2.cloudflarestorage.com/",
    )
    assert load_endpoint() == "https://account.r2.cloudflarestorage.com"


def test_the_region_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("DESCRIBEAT_MATCH_ARTIFACT_REGION", "auto")
    assert load_region() == "auto"


def test_no_region_configured_is_not_an_error(monkeypatch):
    monkeypatch.delenv("DESCRIBEAT_MATCH_ARTIFACT_REGION", raising=False)
    assert load_region() is None


def test_the_client_is_built_with_the_endpoint(monkeypatch):
    """The whole point: a bucket in R2 is not reachable without one.

    A client built with no endpoint resolves against AWS, so it would
    look for the bucket in the wrong place and report it as missing.
    """
    captured = {}

    def fake_client(service, **settings):
        captured["service"] = service
        captured.update(settings)
        return object()

    # The AWS SDK is an optional extra, so it may not be installed.
    # Patch the name the module imports it under rather than importing
    # it here, or this test fails on a machine without the SDK.
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(
        client=fake_client))

    build_client("https://account.r2.cloudflarestorage.com", "auto")

    assert captured["service"] == "s3"
    assert captured["endpoint_url"] == (
        "https://account.r2.cloudflarestorage.com"
    )
    assert captured["region_name"] == "auto"


def test_the_client_without_an_endpoint_is_an_aws_one(monkeypatch):
    """With no endpoint configured the client is an ordinary AWS one."""
    captured = {}

    def fake_client(service, **settings):
        captured["service"] = service
        captured.update(settings)
        return object()

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(
        client=fake_client))

    build_client(None, None)

    assert captured["service"] == "s3"
    assert "endpoint_url" not in captured
    assert "region_name" not in captured


def test_the_prefix_is_normalised(monkeypatch):
    monkeypatch.setenv("DESCRIBEAT_MATCH_ARTIFACT_PREFIX", "/catalogue/")
    assert load_prefix() == "catalogue"
