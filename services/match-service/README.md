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

**ffmpeg has to be installed.** The service decodes the recording with
it, and it decodes and resamples in one pass, which is most of a
request's time. Without it the service falls back to a slower reader,
and it cannot read MP3 at all on some platforms.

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

## What it scored

The model behind it was trained on **real programme audio** — film and
venue recordings, not speech — and then scored **through this service,
over HTTP**, by the [evaluation harness](../match-eval). The harness
generated 576 clips from 24 titles with its own ffmpeg presets and sent
each one over the wire, in the request the app sends.

| | |
|---|---|
| Synced correctly | **520 of 576 (90.3 percent)** |
| Synced to the wrong place | 3 of 576 (0.5 percent) |
| Right answer offered as a suggestion | 49 of 576 (8.5 percent) |
| Missed | 4 of 576 (0.7 percent) |
| Errors | 0 |
| Median response time | **0.37 s** |

By condition: clean 96 of 96, low bit rate 96 of 96, TV speaker 95 of
96, room 90 of 96, background noise at 10 dB 84 of 96, and background
noise at 0 dB 59 of 96.

The offset error on a correct match has a median of 0.03 seconds, which
is the patch grid: patches step 0.1 seconds, so the offset cannot be
reported more finely than that.

The **response time** is the number worth watching, because ADR-002 sets
a budget of one to three seconds per request. The first request after
the service starts is slower, because the GPU has to warm up.

### The hard case is noise

Background noise as loud as the programme is where it struggles: 59 of
96, against 96 of 96 on clean audio. That is the condition a listener in
a noisy room is in, and it is the one to improve before a deployment.

Akesbi et al. (arXiv:2310.13388) measured the same thing on other
engines: Audfprint's identification rate on noisy three-second queries
falls from 80.8 percent to 24.6 percent, and Dejavu's from 81.5 percent
to 21.8 percent. Noise, not the choice of algorithm, is the dominant
failure mode, and training against realistic noise is the fix. This
service is the trained half of that answer; more training on noisier
audio, from more titles, is the other half.

### The threshold is a decision, not a default

The harness sweeps the confidence cut-off, which is the evidence for
choosing one:

| Cut-off | Synced | Wrong syncs |
|---|---|---|
| 0.50 | 93.9 percent | 2.8 percent |
| 0.70 | 93.1 percent | 1.6 percent |
| **0.85** (the app's default) | **90.3 percent** | **1.2 percent** |
| 0.95 | 79.2 percent | 0.5 percent |

A wrong sync is worse than no sync, because the listener is told they
are watching the wrong thing. That is the argument for the app's 0.85
default, and it is the number to argue about if the sync rate matters
more to a deployment than the occasional wrong answer.

### Compared against a fingerprinting engine

The harness can score two matchers against each other, and it was used
to do exactly that. The baseline was **audfprint**, the landmark
fingerprinting engine from Akesbi et al. (arXiv:2310.13388), given a
database built from the same 24 titles and scored on the same 576 clips.

| | audfprint | this service |
|---|---|---|
| Synced correctly | 366 of 576 (63.5 percent) | **520 of 576 (90.3 percent)** |
| Synced to the wrong place | 8 of 576 (1.4 percent) | 3 of 576 (0.5 percent) |
| Missed | 202 of 576 (35.1 percent) | 4 of 576 (0.7 percent) |
| Median offset error | 0.01 s | 0.03 s |
| Median response time | 0.18 s | 0.37 s |

The harness's verdict is **pass**, with the sync rate up 26.7 points and
a sign test of p = 0.000: the candidate newly synced 162 clips and lost
8.

The gain is largest exactly where it matters. Background noise at 0 dB
went from 12.5 percent to 61.5 percent, a gain of 49 points, and noise
at 10 dB went up 40.6 points. That is what training against realistic
noise buys, and it is the opposite of what a fingerprinting engine does
with noise.

### One thing worth knowing about audfprint

Its default time field is 14 bits, which is 16,384 frames — about 380
seconds at its frame rate. That is enough for a song and **not enough
for a film**: anything past 380 seconds aliases, so a clip from 572
seconds into a title is reported at 192 seconds, silently and
confidently. Building the database with `--maxtimebits 20` fixes it.

This is the sort of thing that looks like a broken matcher and is not:
the engine is working exactly as configured, and the configuration is
wrong for the content. It is worth checking on any fingerprinting engine
before believing a low score.

### The app's own client code
The numbers above come from the harness. The service was also driven by
the app's own `t2sService.ts` request — the same URL template, the same
`audio/mpeg` and `Content-Length` headers, the same `Authorization`
header, the same body — with the app's own decision logic from
`hooks/useStore.ts` applied to the answer.

A clip of Oppenheimer came back as a match at 572.70 seconds with a
confidence of 0.99, the title resolved through the app's own lookup by
`titleId`, and the app would sync to it. A clip from a title that is
**not** in the catalogue came back as suggestions with a confidence of
0.11, so the app would offer them to the listener rather than sync to
the wrong thing.

That second case is the one worth having. The service answering is
easy; the service knowing when it does not have the answer is what
makes it safe to switch on.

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
- **The authentication is not verified here.** The matcher has nothing
  to check a Cognito token against; that belongs to the API gateway in
  front of the service.
- **Do not commit recordings or checkpoints.** Programme audio is
  licensed content, and a checkpoint is a build artifact.
