# The match service

The service that answers the app's sync request.

The app already speaks the `/t2s/sync` contract. It records ten seconds
of what it can hear, posts it, and expects back the title that is playing
and the position in it — the same shape the closed-source engine has
always returned. **Nothing in the app changes to use this service.** Set
`VITE_T2S_URL` to point at it.

## What it is

Thin on purpose. It decodes the recording, asks the trained model what
is playing, and answers in the shape the app parses. Everything it knows
comes from three files:

| File | What it is | Built by |
|---|---|---|
| the checkpoint | the trained encoder | [the training service](../match-train) |
| the catalogue index | the embedded reference audio | `describeat-match-train index` |
| the catalogue file | which title id goes with which index key | you |

The third one is the only piece that cannot be derived from the audio,
and it is small.

## Running it

```bash
export DESCRIBEAT_MATCH_MODEL=checkpoints/epoch-12.pt
export DESCRIBEAT_MATCH_INDEX=checkpoints/index.pt
export DESCRIBEAT_MATCH_CATALOGUE=catalogue.json

describeat-match serve --port 5000
```

Under gunicorn, which is what a deployment should use:

```bash
gunicorn --bind 0.0.0.0:5000 --workers 2 \
  "describeat_match_service.app:build_from_environment()"
```

The application is a plain WSGI callable, so it also runs under a Lambda
adapter or any other WSGI host without changing.

## The contract

The request is the one the app sends, byte for byte:

```
POST /t2s/sync?filename={userId}_{timestamp}.mp3
Content-Type: audio/mpeg
Content-Length: <exact>
Authorization: Bearer <token>
Body: <MP3 audio bytes>
```

**The content type has to be `audio/mpeg`.** `audio/mp3` looks right and
is not a registered type, and the engine answers it with a 415. This
service does the same.

**The filename is a correlation id, not a path.** It carries the user id
and the timestamp, which is what makes a request findable in the logs an
hour later. It is logged, never used as a path.

**The `Authorization` header is not verified here.** The matcher has
nothing to check the token against; authentication belongs to the API
gateway in front of the service. The header's presence is logged and its
value never is.

The response is one of three things, and the app treats them differently:

```json
{"status": "SUCCESS",
 "message": {"match": {"song_id": 42,
                       "song_name": "2b237778-288a-4b05-b075-798804d26537",
                       "input_confidence": 0.86,
                       "offset": 3227730,
                       "offset_seconds": 3227.73,
                       "input_total_hashes": 0,
                       "fingerprinted_hashes_in_db": 0,
                       "hashes_matched_in_input": 0,
                       "fingerprinted_confidence": 0.86,
                       "file_sha1": null},
              "confidence_check_value": 0.85}}
```

* `song_name` **is** the `titleId`, and it is what the app looks the
  title up by.
* `song_id` is an internal integer. The app barely uses it.
* `offset_seconds` is the seek position in the AD track. `offset` is the
  same number in milliseconds, for the older field.
* The hash counts are zero, because this matcher does not use hashes.
  They are in the shape because the app's type declares them.

When nothing clears the cut-off, the answer carries `closest_matches`
instead of `match`, and the app offers those to the listener to choose
from. When nothing matches at all, the answer is `FAILED` with a plain
message, and the app says so.

## The catalogue file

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

The keys are the index's title ids — the names of the reference audio
files, without the extension. A title that is in the index but not in
this file is still matchable, but it is answered with its index key as
the title id, which the app will not resolve. The service says so when
it starts, because a missing title is otherwise a silent failure.

## Checking a deployment

```bash
describeat-match check --clip recording.mp3
```

This reports how many titles the index and the catalogue each hold, which
of the index's titles the catalogue does not describe, and what the
service answers for a clip. Add `--json` for machine-readable output.

## Known limits

- **The model has to be trained on your content.** A checkpoint trained
  on speech does not transfer to film and television. Train it on your
  own reference audio with [the training service](../match-train), or
  it will not work.
- **The cut-off is a guess until it is measured.** 0.85 is what the app
  assumes, and it is the right default, but the honest number comes from
  the [evaluation harness](../match-eval) on real recordings. Run
  `describeat-match-eval compare` against your current engine and let
  the numbers decide.
- **The index is loaded into memory.** The cost grows with the
  catalogue. It is small compared to a hash database, because each title
  is stored once as a sequence of vectors rather than as fifty thousand
  hashes, but it is not free.
- **There is no fingerprinter yet.** The index is built by a command, by
  hand. ADR-002 wants a fingerprinter as a separate, on-demand service,
  and that is not built.
- **Do not commit recordings or checkpoints.** Programme audio is
  licensed content, and a checkpoint is a build artifact.
