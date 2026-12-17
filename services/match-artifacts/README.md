# Match artefacts

Publishing the DescribeAT matcher's artefacts, and fetching them back.

The matcher needs three files:

| File | What it is | Made by |
|---|---|---|
| `model.pt` | The trained encoder | `describeat-match-train train` |
| `index.pt` | The catalogue, searchable | `describeat-match-train index` |
| `catalogue.json` | Which title id each title has | `describeat-match-fingerprint add` |

They are large and they change whenever the catalogue grows, so they
are not baked into the image. A deployment mounts them, or fetches them
from object storage.

This tool is the object-storage path. It publishes the three to a
bucket and fetches them back into a directory a deployment can mount.

## The three belong together

An index that is newer than the catalogue file describes titles the
app cannot resolve: the matcher answers with the index key as the
title id, and the app looks titles up by their own UUID. The sync
lands nowhere, and nothing fails.

So the three are published as a **set**. A manifest names the set, and
it is written **last** — it is the pointer that says which three go
together, so a fetcher that reads it always gets a matched set. Each
artefact is named after its own contents, so publishing the same
catalogue twice does not write two copies.

```
current.json          the manifest: which three belong together
model/<digest>.pt     the checkpoint
index/<digest>.pt     the catalogue index
catalogue/<digest>.json   the catalogue file
```

## Publishing

```bash
describeat-match-artifacts publish \
  --model /srv/catalogue/model.pt \
  --index /srv/catalogue/index.pt \
  --catalogue /srv/catalogue/catalogue.json \
  --bucket my-describeat-catalogue
```

The bucket comes from `DESCRIBEAT_MATCH_ARTIFACT_BUCKET` and the
prefix from `DESCRIBEAT_MATCH_ARTIFACT_PREFIX`, so the flags are only
needed when they differ from the environment.

## Fetching

```bash
describeat-match-artifacts fetch \
  --destination /data \
  --bucket my-describeat-catalogue
```

That writes `model.pt`, `index.pt` and `catalogue.json` into the
directory, which is the one the matcher mounts:

```bash
docker run --rm -p 5000:5000 \
  -v /data:/data:ro \
  -e DESCRIBEAT_MATCH_MODEL=/data/model.pt \
  -e DESCRIBEAT_MATCH_INDEX=/data/index.pt \
  -e DESCRIBEAT_MATCH_CATALOGUE=/data/catalogue.json \
  describeat-match
```

**The catalogue file is fetched before the index.** The catalogue file
is what turns an index key into the title id, so it must never be
behind the index. The index going first leaves a title that cannot be
resolved briefly, which is harmless; the other way round answers a
title with the wrong id.

## In a deployment

Fetch the artefacts before the service starts, or as a sidecar that
watches the bucket. A deployment that has to pick up a new title
without restarting the instances wants the sidecar: the matcher
reloads the index when the file changes, so a sidecar that writes the
new set is enough.

```bash
# Once, at start-up.
describeat-match-artifacts fetch --destination /data --bucket my-describeat-catalogue

# Or continuously, so a new title arrives without a restart.
describeat-match-artifacts watch --destination /data --bucket my-describeat-catalogue
```

## AWS

`boto3` is only needed for the object-storage path, and it is imported
lazily, so the tool is installed and tested without it:

```bash
pip install "describeat-match-artifacts[aws]"
```

The credentials come from the usual places — the environment, the
instance role, or `~/.aws/credentials`. The bucket needs
`s3:PutObject` to publish and `s3:GetObject` to fetch.

The `aws` extra is not needed at all if the deployment mounts a shared
volume instead. That path needs no tool.
