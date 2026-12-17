"""Publishing the matcher's artefacts to object storage.

The matcher needs three files: a checkpoint, a catalogue index and a
catalogue file. They are large and they change, so they are not baked
into the image. They are published to a bucket, and a deployment
fetches them from there.

The three belong together, and this package is what keeps them
together: a manifest names the set, and it is written last, so a
deployment that reads it always gets a matched set.
"""

from .manifest import CURRENT_KEY, Manifest, ManifestError, build_manifest, file_digest
from .storage import (
    BUCKET_ENV,
    PREFIX_ENV,
    ArtifactError,
    fetch,
    fetch_manifest,
    load_bucket,
    load_prefix,
    publish,
    watch,
)

__version__ = "0.1.0"

__all__ = [
    "ArtifactError",
    "BUCKET_ENV",
    "CURRENT_KEY",
    "Manifest",
    "ManifestError",
    "PREFIX_ENV",
    "build_manifest",
    "fetch",
    "fetch_manifest",
    "file_digest",
    "load_bucket",
    "load_prefix",
    "publish",
    "watch",
]
