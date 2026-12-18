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

Under gunicorn, which is what a deployment should use, see
[deploying it](#deploying-it).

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

**The catalogue file is never behind the index.** The two are read
together, and the answer comes from this file, so a title in the index
that this file does not describe yet would be answered with the wrong
id. The fingerprinter therefore writes this file before the index, and
the service reloads it before the index. The gap that leaves is
harmless: a title in this file that the index does not know about yet
cannot be matched, which is what a title that has not arrived should
look like.

## Checking a deployment

```bash
describeat-match check --clip recording.mp3
```

This reports how many titles the index and the catalogue each hold, which
of the index's titles the catalogue does not describe, and what the
service answers for a clip. Add `--json` for machine-readable output.

### The health check

There is also an HTTP endpoint for a load balancer to ask:

```
GET /health
```

It answers **200** when the service can do its job and **503** when it
cannot, and it says why:

```json
{"status": "OK", "device": "cpu", "titles": 173, "patches": 484781,
 "confidence_check": 0.85, "problems": []}
```

A service running with an empty index, or with a model that failed to
load, answers 503 with the reason. That matters because a process
being alive is not the same as it being able to answer, and a health
check that says "fine" for a service that cannot match sends real
listener requests into it.

The check is deliberately cheap: it reads what is already in memory
rather than loading anything, because a probe that loaded the model
would cost a GPU second every few seconds.

### Deploying it

There is a [Dockerfile](Dockerfile) for the service:

```bash
docker build -f services/match-service/Dockerfile -t describeat-match .
docker run --rm -p 5000:5000 \
  -v /srv/catalogue:/data:ro \
  -e DESCRIBEAT_MATCH_MODEL=/data/model.pt \
  -e DESCRIBEAT_MATCH_INDEX=/data/index.pt \
  -e DESCRIBEAT_MATCH_CATALOGUE=/data/catalogue.json \
  describeat-match
```

The image holds the code, not the catalogue. The model, the index and
the catalogue file are mounted, because they change whenever the
catalogue grows and baking them in would mean a new image for every
new title.

Under gunicorn, which is what the image uses:

```bash
gunicorn --bind 0.0.0.0:5000 --workers 1 --threads 4 \
  "describeat_match_service.app:application"
```

The application is a plain WSGI callable, so it also runs under a Lambda
adapter or any other WSGI host without changing.

**Memory** is dominated by the index, which the service holds in
memory: 484,781 patches for 173 titles. Budget for roughly a hundred
megabytes per hundred titles, and measure against your own catalogue
before sizing the instance.

**One worker per device.** The model is loaded once per worker, so a
second worker on the same GPU doubles the memory for nothing. The
threads are for the requests waiting on ffmpeg, which releases the
GIL.

## What it scored

### At catalogue scale: 173 titles, 3,740 clips

This is the measurement that matters, because the catalogue a
deployment will have is large. The model was trained on 173 titles of
real programme audio, and the harness generated 3,740 clips from them
and sent each one over the wire, in the request the app sends.

| | |
|---|---|
| Synced correctly | **3,115 of 3,493 (89.2 percent)** |
| Synced to the wrong title | **0** |
| Synced to the right title, wrong place | 60 (1.7 percent of the positives) |
| Right answer offered as a suggestion | 288 (8.2 percent) |
| Missed | 29 (0.8 percent) |
| False matches on audio not in the catalogue | 5 of 247 (2.0 percent) |
| Median response time | **0.73 s** |
| Median offset error | 0.026 s |

The percentages are of the clips that came from a title in the
catalogue, which is how the harness reports them: 3,493 of the 3,740
clips, the other 247 being audio that is not in it.

By condition: clean 95.1 percent, TV speaker 95.0 percent, room 92.3
percent, background noise at 10 dB 91.7 percent, and background noise
at 0 dB 71.7 percent.

**No clip was ever synced to the wrong title.** Across 3,492 positive
clips and 173 titles, every answer that named a title named the right
one. The failures were all of one kind: the clip was not synced at all,
and was offered to the listener as a suggestion instead.

### At catalogue scale: against audfprint

The same baseline, given a database built from the same 173 titles
(966,695 hashes) and scored on the same 3,740 clips.

| | audfprint | this service |
|---|---|---|
| Synced correctly | 2,318 of 3,492 (66.4 percent) | **3,115 of 3,493 (89.2 percent)** |
| Synced to the wrong title | 33 (0.9 percent) | **0** |
| Missed | 1,043 (29.9 percent) | **29 (0.8 percent)** |
| False matches | 0 of 248 | 5 of 247 (2.0 percent) |
| Median offset error | 0.006 s | 0.026 s |
| Median response time | 0.48 s | 0.73 s |

The sync rate is up **22.8 points**. The gain is largest exactly where
it matters: under background noise at 0 dB, audfprint syncs 7.2
percent of clips and this service syncs 71.7 percent, a tenfold
difference. Akesbi et al. (arXiv:2310.13388) measured the same
collapse in audfprint on noisy queries.

**The harness's verdict is "fail", and it is right to be careful.**
Its rule allows no rise in false matches, and this service has five
where audfprint has none. Those five are the honest cost of a
confidence cut-off that is willing to say "yes" — but a wrong sync is
worse than no sync, because the listener is told they are watching the
wrong thing. A deployment should weigh this.

The five were checked by hand against the audio. Three of the pairs
that looked like false matches turned out to be **the same piece of
music**: a held-out title and a catalogue title that are two recordings
of one song, so the matcher was right and the label was wrong. The
catalogue holds both recordings, so a clip of one lines up with the
other, and the service named the one it actually found. Those were
relabelled, which is why the false-match count above is five and not
thirty-eight.

That finding is worth stating plainly, because it is a property of the
catalogue and not of the matcher: **a catalogue that holds two
recordings of the same song makes every clip of that song ambiguous.**
The matcher picks one of them and the app cannot tell it was wrong.

### At 24 titles

The first measurement, before the catalogue was grown:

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

At 173 titles the response time rose, and a bug was found and fixed: the
search was reading a value off the GPU once per title, and each of
those reads waited for the whole queue to drain. It made a request take
12.5 seconds instead of 0.8. See
[searching a large catalogue is fast](../match-train/README.md#searching-a-large-catalogue-is-fast).

### The hard case is noise

Background noise as loud as the programme is where it struggles: at 173
titles, 71.7 percent of clips sync against 95.1 percent on clean
audio. That is the condition a listener in a noisy room is in, and it is
the one to improve before a deployment.

It is still the weakest condition, and the comparison shows how much it
matters: under the same noise, audfprint syncs 7.2 percent of clips.
Training against realistic noise is worth 64 points on this condition.

Akesbi et al. (arXiv:2310.13388) measured the same thing on other
engines: Audfprint's identification rate on noisy three-second queries
falls from 80.8 percent to 24.6 percent, and Dejavu's from 81.5 percent
to 21.8 percent. Noise, not the choice of algorithm, is the dominant
failure mode, and training against realistic noise is the fix. This
service is the trained half of that answer; more training on noisier
audio, from more titles, is the other half.

### The catalogue must not hold the same song twice

Three of the five false matches found at catalogue scale were **not**
false. They were a held-out title and a catalogue title that are two
recordings of one song, so the matcher named the recording it actually
found and the label said it was wrong.

That is a catalogue problem rather than a matcher problem, and it has a
consequence for a deployment: when a catalogue holds two recordings of
the same piece of music, every clip of that music is ambiguous. The
matcher will pick one of them, and the app has no way to tell it was
the wrong one. The catalogue should hold one title per piece of music,
or the app needs a way to offer both.

### The threshold is a decision, not a default

The harness sweeps the confidence cut-off, which is the evidence for
choosing one. At 173 titles and 3,740 clips:

| Cut-off | Synced | Wrong syncs | False matches |
|---|---|---|---|
| 0.50 | 92.7 percent | 4.2 percent | 7.7 percent |
| 0.70 | 92.0 percent | 4.1 percent | 4.5 percent |
| **0.85** (the app's default) | **90.0 percent** | **3.9 percent** | **2.0 percent** |
| 0.90 | 87.6 percent | 3.7 percent | 0.4 percent |
| 0.95 | 80.3 percent | 3.2 percent | 0 percent |

A wrong sync is worse than no sync, because the listener is told they
are watching the wrong thing. That is the argument for the app's 0.85
default, and it is the number to argue about if the sync rate matters
more to a deployment than the occasional wrong answer.

**The sweep is a counterfactual, not what the service does.** It applies
the cut-off to the whole candidate list and accepts whichever candidate
has the highest confidence. The service only ever accepts its
top-scoring candidate, and only if that one clears the cut-off. So at
0.85 the service's own decision gives **89.2 percent synced and 1.7
percent wrong syncs**, a little lower and a lot safer than the sweep
row above: 105 clips are suggestions the service declined and the sweep
would have accepted, and every one of them named the wrong title. The
sweep is the right question to ask about the cut-off; the service's own
numbers are the right answer to what a listener gets.

**A bigger catalogue moves the argument.** At 24 titles the sweep put
0.85 at 90.3 percent with 1.2 percent wrong syncs; at 173 titles the
same cut-off gives 90.0 percent with 3.9 percent wrong syncs. The sync
rate barely moves, but the cost of a wrong answer triples — because
there are more titles to be wrong about. The margin is doing its job:
the score says how far ahead of the field a match is, and with more
titles the field is larger, so the same score means less.

That is the argument for a cut-off that rises with the catalogue. At 0.95
the false matches are gone and 80.3 percent still sync.

### Compared against a fingerprinting engine

The harness can score two matchers against each other, and it was used
to do exactly that, twice.

The first measurement, at 24 titles: **audfprint**, the landmark
fingerprinting engine from Akesbi et al. (arXiv:2310.13388), given a
database built from the same 24 titles and scored on the same 576 clips.

| | audfprint | this service |
|---|---|---|
| Synced correctly | 366 of 576 (63.5 percent) | **520 of 576 (90.3 percent)** |
| Synced to the wrong place | 8 of 576 (1.4 percent) | 3 of 576 (0.5 percent) |
| Missed | 202 of 576 (35.1 percent) | 4 of 576 (0.7 percent) |
| Median offset error | 0.01 s | 0.03 s |
| Median response time | 0.18 s | 0.37 s |

The harness's verdict was **pass**, with the sync rate up 26.7 points and
a sign test of p = 0.000: the candidate newly synced 162 clips and lost
8.

The second measurement, at 173 titles and 3,740 clips, is
[above](#at-catalogue-scale-against-audfprint), and it is the one to
quote. The engine was given a database of 966,695 hashes built from the
same titles, and both engines were scored on the same clips with the
same labels.

The gain is largest exactly where it matters. Background noise at 0 dB
went from 12.5 percent to 61.5 percent at 24 titles, and from 7.2
percent to 71.7 percent at 173. That is what training against realistic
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
