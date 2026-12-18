# Match fingerprinter

The on-demand fingerprinter for DescribeAT's catalogue.

When a title is uploaded, something has to turn its reference audio into
something a sync request can be searched against. That something is the
fingerprinter, and this service is it.

The important word is **on demand**. It runs when there is a title to
add, does that title's work, and goes away. It does not run forever
holding a catalogue in memory waiting to be asked, which is what makes
the deployment cheap: you pay for the minutes a title is being
fingerprinted, not for the days the catalogue is idle.

## What it does

The catalogue index is what the matcher service searches. Today it is
built by hand: point `describeat-match-train index` at a folder of
reference audio and it embeds every title in it. That is fine for a
finished catalogue and useless for a growing one, because adding the
hundredth title would mean re-embedding the other ninety-nine.

This service does the opposite. It takes the reference audio of **one**
title, embeds it with the same checkpoint, and adds it to the index that
already exists. The titles that were there are not touched and not
re-embedded.

## Commands

```bash
# Fingerprint a title and add it to the index.
describeat-match-fingerprint add \
    --title-id oppenheimer \
    --reference /audio/oppenheimer.wav \
    --model /models/checkpoint.pt \
    --index /data/index.pt \
    --catalogue /data/catalogue.json \
    --title-uuid 2b237778-288a-4b05-b075-798804d26537 \
    --song-id 42 \
    --title-name "Oppenheimer"

# Take a title out, for when it is withdrawn or being re-uploaded.
describeat-match-fingerprint remove --title-id oppenheimer --index /data/index.pt

# Take it out of the catalogue file as well, so the two agree.
describeat-match-fingerprint remove --title-id oppenheimer \
  --index /data/index.pt --catalogue /data/catalogue.json

# Report what the index holds.
describeat-match-fingerprint status --index /data/index.pt
```

Every command takes `--json`, for scripts and for an agent supervising an
upload. The plain-text output is written as sentences, so it reads
properly through a screen reader.

## Three things that matter

**The write is atomic.** The index file is written to a temporary name
and then moved over the target. A matcher reading the index at that
moment gets either the old index or the new one, never half of each.
The same is true of the catalogue file.

**The catalogue file is written before the index.** The matcher answers
with the title id from the catalogue file, and the app looks a title up
by that id. If the index were written first there would be a moment
when the matcher knew a title that the catalogue file did not describe
yet, and it would answer with the index key as the title id — which
the app cannot resolve, so the sync would land nowhere without
anything having failed.

Writing the catalogue file first leaves a harmless gap instead: a
title in the catalogue file that the index does not know about yet
cannot be matched, which is what a title that has not arrived should
look like. If the index cannot be written, the catalogue file is put
back the way it was, so the two always agree on which titles exist.

**A removal writes the index first.** It is the same rule pointed the
other way, because the danger is the opposite one. If the catalogue
file were written first there would be a moment when the index still
held the title and the catalogue file did not, and the matcher would
answer it with the wrong id. The index going first leaves a title in
the catalogue file that cannot be matched, which is harmless. Give
`remove` the `--catalogue` option so the withdrawn title is taken out
of both.

**A different model is refused.** An index holds embeddings from one
model's space, and a matcher running a different checkpoint would find
nothing in it — silently, because the search would still run. So if the
checkpoint's embedding dimension does not match the index, the title is
refused with an explanation rather than merged in.

## The catalogue file

The index is keyed by whatever string the reference audio was filed
under. The app, though, speaks in two identifiers: `song_name` is the
`titleId` UUID and it is the one the app looks the title up by, and
`song_id` is an integer it barely uses. So the operator has to supply
the mapping, in a small JSON file:

```json
{
  "titles": {
    "oppenheimer": {
      "title_id": "2b237778-288a-4b05-b075-798804d26537",
      "song_id": 42,
      "name": "Oppenheimer"
    }
  }
}
```

A title that is in the index but has no entry here is still matchable,
but the app cannot find it, so the service says so rather than letting
it fail silently. A **new** title needs `--title-uuid`; a title that is
already in the catalogue keeps the UUID it had, because the app's
database already knows it by that id.

## How it fits with the rest

```
describeat-match-train     trains the model, builds an index
describeat-match-fingerprint   adds one title to an index  (this service)
describeat-match-service   serves POST /t2s/sync
```

Adding a title does **not** require restarting the matcher. The matcher
service reloads the index when the file changes, so the title becomes
matchable within a request or two of the fingerprinter finishing.

## Running it

```bash
pip install -e "../match-train[dev]"
pip install -e ".[dev]"
pytest tests/ -v
```

The tests run on the CPU: they check the bookkeeping and the safety of
the write, not the speed of the matching.

## Reference

- [ADR-002 and the architecture](../docs/01-architecture.md) — the
  on-demand fingerprinter this implements.
- [The sync engine](../docs/04-t2s-sync-engine.md) — the pipeline and
  the hash database.
- [The training service](../services/match-train) — the model and the
  index format.
- [The matcher service](../services/match-service) — what serves the
  requests this catalogue answers.
