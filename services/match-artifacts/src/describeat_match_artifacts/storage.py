"""Publishing the matcher's artefacts to object storage.

The matcher needs three files: a checkpoint, a catalogue index and a
catalogue file. They are large and they change, so they are not baked
into the image. They are published to a bucket, and a deployment
fetches them from there.

This module is the adapter around that. It is deliberately separate
from the matching, so the service can be installed and tested without
the AWS SDK present, and so the storage details are in one place.

``boto3`` is imported lazily, inside the functions that need it, for
the same reason the audio normaliser does it that way.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .manifest import CURRENT_KEY, Manifest, ManifestError, build_manifest

#: Environment variable naming the bucket the artefacts are published to.
BUCKET_ENV = "DESCRIBEAT_MATCH_ARTIFACT_BUCKET"

#: Environment variable naming the prefix within the bucket.
PREFIX_ENV = "DESCRIBEAT_MATCH_ARTIFACT_PREFIX"

#: Environment variable naming the S3 endpoint to talk to.
#:
#: Empty means AWS S3. Cloudflare R2 speaks the S3 API but is not
#: AWS, and it needs its own endpoint, so a deployment whose bucket is
#: in R2 sets this to its account URL.
ENDPOINT_ENV = "DESCRIBEAT_MATCH_ARTIFACT_ENDPOINT"

#: Environment variable naming the region to sign requests for.
#:
#: R2 requires ``auto``; AWS S3 uses a real region name.
REGION_ENV = "DESCRIBEAT_MATCH_ARTIFACT_REGION"


class ArtifactError(Exception):
    """Something stopped the artefacts being published or fetched."""


def load_bucket(raw: str | None = None) -> str | None:
    """The bucket to publish to, or ``None`` when none is configured."""
    if raw is None:
        raw = os.environ.get(BUCKET_ENV)
    if not raw:
        return None
    return raw.strip()


def load_prefix(raw: str | None = None) -> str:
    """The prefix within the bucket.

    Empty by default, so the artefacts sit at the top of the bucket.
    A deployment that keeps other things there can put them under a
    prefix of its own.
    """
    if raw is None:
        raw = os.environ.get(PREFIX_ENV, "")
    return str(raw or "").strip("/")


def load_endpoint(raw: str | None = None) -> str | None:
    """The S3 endpoint to talk to, or ``None`` for AWS S3.

    Cloudflare R2 is S3-compatible but is not AWS. It is reached at
    ``https://<account id>.r2.cloudflarestorage.com`` and it signs
    requests for the region ``auto``, so a deployment using it has to
    say so — a client built without an endpoint would talk to AWS and
    never to the bucket.
    """
    if raw is None:
        raw = os.environ.get(ENDPOINT_ENV)
    if not raw:
        return None
    return str(raw).strip().rstrip("/")


def load_region(raw: str | None = None) -> str | None:
    """The region to sign requests for, or ``None`` for AWS's default."""
    if raw is None:
        raw = os.environ.get(REGION_ENV)
    if not raw:
        return None
    return str(raw).strip()


def build_client(
    endpoint: str | None = None, region: str | None = None
) -> Any:
    """Build the S3 client the artefacts are published and fetched with.

    ``boto3`` is imported here rather than at the top of the module,
    so the tool is installed and tested without the AWS SDK present.
    """
    import boto3

    settings: dict[str, Any] = {}
    if endpoint:
        settings["endpoint_url"] = endpoint
    if region:
        settings["region_name"] = region
    return boto3.client("s3", **settings)


def _key(prefix: str, key: str) -> str:
    """The full key of an artefact within the bucket."""
    return f"{prefix}/{key}" if prefix else key


def _download_atomically(
    client: Any, bucket: str, key: str, destination: Path
) -> None:
    """Download one artefact so a reader never sees half of it.

    The matcher reads these files while it is running, and it reads
    them when it notices they have changed — which is exactly while a
    download is in progress. A file written in place would be read
    half-written, and the matcher would log a corrupt file and carry
    on with the old one.

    So the file is downloaded to a temporary name in the same
    directory and then moved over the target, the same way the
    fingerprinter writes the index. ``os.replace`` is atomic on both
    Linux and Windows, so a reader gets either the old file or the new
    one.

    The temporary name has to be in the same directory as the target,
    because a move across filesystems is a copy, and a copy is not
    atomic.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f"{destination.name}.download-{os.getpid()}")

    try:
        client.download_file(bucket, key, str(temporary))
        os.replace(temporary, destination)
    except Exception as exc:
        temporary.unlink(missing_ok=True)
        raise ArtifactError(f"Could not fetch {key}: {exc}") from exc


def publish(
    model: Path | str,
    index: Path | str,
    catalogue: Path | str,
    bucket: str,
    *,
    prefix: str = "",
    client: Any = None,
) -> dict[str, Any]:
    """Publish the three artefacts, and point at them.

    The three are written first and the manifest is written **last**.
    The manifest is the pointer that says which three belong together,
    so a deployment that reads it always gets a matched set. Writing
    it first would advertise a set that is not there yet.

    Args:
        model: The checkpoint to publish.
        index: The catalogue index to publish.
        catalogue: The catalogue file to publish.
        bucket: The bucket to publish to.
        prefix: The prefix within the bucket.
        client: An S3 client. One is created from the default session
            when omitted.

    Returns:
        The manifest as published, with the keys it was written to.

    Raises:
        ArtifactError: If an artefact could not be published.
    """
    model = Path(model)
    index = Path(index)
    catalogue = Path(catalogue)

    for path, what in (
        (model, "checkpoint"),
        (index, "index"),
        (catalogue, "catalogue file"),
    ):
        if not path.is_file():
            raise ArtifactError(f"The {what} {path} does not exist.")

    if client is None:
        client = build_client(load_endpoint(), load_region())

    manifest = build_manifest(model, index, catalogue)

    try:
        client.upload_file(str(model), bucket, _key(prefix, manifest.model))
        client.upload_file(str(index), bucket, _key(prefix, manifest.index))
        client.upload_file(str(catalogue), bucket, _key(prefix, manifest.catalogue))
    except Exception as exc:
        raise ArtifactError(f"Could not publish the artefacts: {exc}") from exc

    # The manifest goes last, and it is what says the three belong
    # together.
    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    ) as handle:
        json.dump(manifest.as_dict(), handle, indent=2)
        manifest_path = Path(handle.name)

    try:
        client.upload_file(
            str(manifest_path), bucket, _key(prefix, CURRENT_KEY)
        )
    except Exception as exc:
        raise ArtifactError(f"Could not publish the manifest: {exc}") from exc
    finally:
        manifest_path.unlink(missing_ok=True)

    return {
        "bucket": bucket,
        "prefix": prefix,
        "version": manifest.version,
        "model": manifest.model,
        "index": manifest.index,
        "catalogue": manifest.catalogue,
        "manifest": CURRENT_KEY,
    }


def fetch_manifest(
    bucket: str,
    *,
    prefix: str = "",
    client: Any = None,
) -> Manifest:
    """Read the manifest, which says which three belong together.

    Raises:
        ArtifactError: If there is no manifest, or it cannot be read.
    """
    if client is None:
        client = build_client(load_endpoint(), load_region())

    with tempfile.TemporaryDirectory(prefix="describeat-manifest-") as workdir:
        path = Path(workdir) / CURRENT_KEY
        try:
            client.download_file(bucket, _key(prefix, CURRENT_KEY), str(path))
        except Exception as exc:
            raise ArtifactError(
                f"There is no published manifest in {bucket}: {exc}"
            ) from exc

        try:
            return Manifest.from_json(path.read_text(encoding="utf-8"))
        except ManifestError as exc:
            raise ArtifactError(f"The published manifest is not usable: {exc}") from exc


def fetch(
    bucket: str,
    destination: Path | str,
    *,
    prefix: str = "",
    client: Any = None,
    manifest: Manifest | None = None,
) -> dict[str, Any]:
    """Fetch the three artefacts into a directory.

    The files are written the way the matcher reads them: the
    **catalogue file first, then the index**. The catalogue file is
    what turns an index key into the title id the app looks a title up
    by, so the catalogue file must never be behind the index. Writing
    it first leaves a title in the index that cannot be resolved
    briefly, which is harmless; the other way round is not.

    Args:
        bucket: The bucket to fetch from.
        destination: The directory to write the artefacts into.
        prefix: The prefix within the bucket.
        client: An S3 client. One is created from the default session
            when omitted.
        manifest: The manifest to fetch. Read from the bucket when
            omitted.

    Returns:
        The manifest that was fetched, and the paths written.

    Raises:
        ArtifactError: If an artefact could not be fetched.
    """
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)

    if client is None:
        client = build_client(load_endpoint(), load_region())

    if manifest is None:
        manifest = fetch_manifest(bucket, prefix=prefix, client=client)

    model_path = destination / "model.pt"
    index_path = destination / "index.pt"
    catalogue_path = destination / "catalogue.json"

    # The catalogue file first, then the index. See the docstring.
    for key, path in (
        (manifest.catalogue, catalogue_path),
        (manifest.index, index_path),
        (manifest.model, model_path),
    ):
        _download_atomically(client, bucket, _key(prefix, key), path)

    return {
        "bucket": bucket,
        "prefix": prefix,
        "version": manifest.version,
        "model": str(model_path),
        "index": str(index_path),
        "catalogue": str(catalogue_path),
    }


def watch(
    bucket: str,
    destination: Path | str,
    *,
    prefix: str = "",
    client: Any = None,
    interval: float = 60.0,
    sleep: Callable[[float], None] = time.sleep,
    on_fetch: Callable[[dict[str, Any]], None] | None = None,
    stop: Callable[[], bool] | None = None,
) -> None:
    """Keep the artefacts up to date, fetching again when they change.

    The matcher reloads the index when the file changes, so a fetcher
    that keeps the directory current is enough for a new title to
    reach a running deployment. Nothing has to be restarted.

    The manifest is read on every pass, and it is small, so the check
    costs one request rather than a download of the index. The
    artefacts are only fetched when the version has changed.

    Args:
        bucket: The bucket to fetch from.
        destination: The directory to write the artefacts into.
        prefix: The prefix within the bucket.
        client: An S3 client. One is created from the default session
            when omitted.
        interval: How long to wait between passes, in seconds.
        sleep: How to wait. Replaced in the tests.
        on_fetch: Called with the report after each fetch. Used to
            report progress.
        stop: Whether to stop. Checked before each pass.
    """
    if client is None:
        client = build_client(load_endpoint(), load_region())

    current: str | None = None

    while stop is None or not stop():
        try:
            manifest = fetch_manifest(bucket, prefix=prefix, client=client)
        except ArtifactError:
            # The bucket may be briefly unavailable, or the manifest
            # may not be there yet. Neither is a reason to stop
            # watching.
            manifest = None

        if manifest is not None and manifest.version != current:
            try:
                report = fetch(
                    bucket,
                    destination,
                    prefix=prefix,
                    client=client,
                    manifest=manifest,
                )
            except ArtifactError:
                report = None

            if report is not None:
                current = manifest.version
                if on_fetch is not None:
                    on_fetch(report)

        sleep(interval)
