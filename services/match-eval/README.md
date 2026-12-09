# DescribeAT match evaluation harness

> Measures, with evidence, how often a matcher finds the right title at the right moment, and how often it puts the wrong audio in a listener's ears instead.

---

## Why this exists

Match and sync is the heart of DescribeAT, and it has never been reliable enough. Before anyone replaces or retunes the matching engine (with a tuned Dejavu, Audfprint, or a trained model), there has to be a way to tell whether the change actually helped. Today there is not. A matcher can look better on the five recordings someone tried by hand and still be worse in a real living room.

This harness is that way. It puts the same set of labelled recordings to any matcher, scores every answer from the listener's point of view, and compares two matchers with a pass or fail verdict. It changes nothing in the app and needs nothing from the matcher except the `/t2s/sync` contract the app already speaks.

It is the first step of the proposal in [issue 44 on the app repository](https://github.com/ShazaCin/describeat-app-public/issues/44): measure the current engine before building a replacement.

---

## What counts as right

Every clip gets exactly one outcome, judged by what the app would actually do with the answer. The app syncs automatically when the engine returns a `match`, offers `closest_matches` as suggestions, and otherwise reports no match.

For a recording of a title in the catalogue:

| Outcome | Meaning |
|---|---|
| `synced` | Matched automatically, to the right title, within the offset tolerance (one second by default). |
| `wrong_offset` | Matched automatically to the right title, but too far from the right position. The narration plays out of step. |
| `wrong_title` | Matched automatically to a different title. The worst outcome. |
| `suggested` | No automatic match, but the right title at the right position is among the suggestions. |
| `missed` | No automatic match and no usable suggestion. |
| `error` | The matcher failed. Counted as a failure, so a flaky matcher cannot look better by erroring on hard clips. |

For a recording of something not in the catalogue (a negative), the right answer is no match. An automatic match is a `false_match`.

Wrong syncs and false matches are reported separately from misses. A matcher that syncs more often, but also plays the wrong description more often, is not an improvement for the people using it.

---

## Installing

```bash
cd services/match-eval
python -m pip install -e ".[label]"
```

It needs Python 3.10 or later and ffmpeg on `PATH`, the same as the audio normaliser. Running and scoring have no Python dependencies. Only the `label` command needs numpy, which the `label` extra installs.

---

## The workflow

### 1. Build a clip set

There are two kinds of clip, and you want both.

**Real recordings** are the ones that matter. Play a title on a TV, record it on a phone from where a listener would sit, and note roughly where in the title you started. The `label` command finds the exact position and cuts the recording into ten-second clips, the length the app records:

```bash
describeat-match-eval label kitchen-take-1.m4a \
  --title-id 2b237778-288a-4b05-b075-798804d26537 \
  --reference reference/2b237778.wav \
  --approx-start 53:10 \
  --out-dir eval/real --manifest eval/real/manifest.csv \
  --tags "noise:kitchen;device:pixel-7;room:open-plan"
```

The labeller is allowed to cheat in a way a matcher is not. It already knows the title and only searches near your guess, so it stays reliable on audio a matcher would find hard. Its labels do not come from any matcher under test. Each clip is aligned on its own, which copes with pauses and drift. Any clip whose alignment is not clear-cut is left out and listed, rather than labelled wrongly.

Tag every recording with what made it hard: the noise, the device, the room. The report breaks every metric down by tag, so you learn *where* a matcher fails, not just how often.

Record some negatives too: a few minutes of a programme that is not in the catalogue. Add them to the manifest by hand with the title and offset left empty.

**Synthetic clips** are quick, perfectly labelled, and good for finding out which kind of damage a matcher cannot cope with:

```bash
describeat-match-eval make-clips \
  --reference 2b237778-288a-4b05-b075-798804d26537=reference/2b237778.wav \
  --reference 90b0de82-0000-0000-0000-000000000000=reference/90b0de82.wav \
  --negative not-in-catalogue/some-other-show.wav \
  --noise-file noise/busy-kitchen.wav \
  -n 20 -o eval/synthetic
```

Each chosen position is rendered once per preset, so differences between presets are not muddied by differences in the underlying audio. Run `describeat-match-eval presets` for the list. It includes TV speaker, phone microphone, room reflections, background noise at 10 dB and 0 dB, low bit rate, and PAL speed-up. A real background recording passed with `--noise-file` is far more realistic than the default pink noise.

Synthetic clips are tagged `source:synthetic` and real ones `source:real`, and the report keeps them apart. Do not judge a matcher on synthetic clips alone.

### 2. Run a matcher

Against a running engine:

```bash
export T2S_AUTH_TOKEN=...   # optional: sent as a bearer token
describeat-match-eval run \
  --manifest eval/real/manifest.csv \
  --matcher https://t2s.example.org/t2s/sync \
  -o runs/current-engine.jsonl --report runs/current-engine.json
```

The request is the one the app sends: the clip as MP3 with `Content-Type: audio/mpeg`. Clips in other formats are converted on the way out. Use `--limit 5` for a smoke test, or `--tag noise:kitchen` to run one condition.

Answers are written as they arrive. If a long run is interrupted, everything up to that point is kept and can still be scored.

### 3. Read the score

`run` prints the score when it finishes. It reads like this:

```
Matcher: https://t2s.example.org/t2s/sync
Clip set: manifest.csv (digest 9c1e4b0a7d22f310)
Clips scored: 220: 200 in the catalogue, 20 not in the catalogue.

Synced correctly: 131 of 200 (65.5 percent, plausible range 59 to 72 percent).
Synced to the wrong place: 6 of 200 (3.0 percent).
  Wrong title: 2.
  Right title, more than 1 s out: 4.
Right answer offered as a suggestion: 21 of 200 (10.5 percent).
Missed: 42 of 200 (21.0 percent).
False matches on audio not in the catalogue: 1 of 20 (5.0 percent).
Errors: 0 (0.0 percent).
```

It goes on to cover offset error, response time, a breakdown by tag, and a **confidence threshold sweep**. The sweep shows what the sync and wrong-sync rates would be if the engine accepted its top candidate at each threshold. It is the evidence for tuning the `0.85` cut-off instead of guessing.

The plausible range is a 95 percent confidence interval. Evaluation sets are small, and the report says how much the headline number could move by chance.

Re-score a run at any time without asking the matcher again. For example, with a tighter tolerance:

```bash
describeat-match-eval score runs/current-engine.jsonl --tolerance 0.5
```

### 4. Compare a candidate against the baseline

```bash
describeat-match-eval compare runs/current-engine.json runs/neural-v3.json --min-gain 5
```

The verdict is **pass** only if the candidate syncs at least as many clips (plus `--min-gain` percentage points), and does not raise the wrong-sync, false-match or error rates by more than `--max-harm-increase` points (zero by default).

The comparison refuses runs over different clip sets, or runs scored with different tolerances. Because both runs answered the same clips, it also lists the clips each one got right that the other did not, with an exact sign test. When that test says the difference could well be chance, add more clips before deciding anything.

Exit codes: `0` the candidate passed, `1` it failed, `2` the runs could not be compared or something went wrong.

---

## Evaluating a model that is not deployed yet

A matcher does not have to be an HTTP service. Any Python object with a `name` and a `match(path)` method works, loaded with `python:package.module:factory`:

```bash
MODEL_CHECKPOINT=checkpoints/epoch-12.pt \
describeat-match-eval run --manifest eval/real/manifest.csv \
  --matcher python:my_model.eval_adapter:load -o runs/epoch-12.jsonl --report runs/epoch-12.json
```

See [`examples/python_matcher.py`](examples/python_matcher.py) for the shape. The factory takes no arguments, so read configuration such as a checkpoint path from environment variables.

This is the hook for model training. Score each checkpoint on the same clip set and compare it with the current engine. Stop when a checkpoint passes the gate, or when several in a row stop improving. Every reporting command takes `--json`, and `compare` signals its verdict in the exit code, so a training script, or an agent supervising one, can act on the result without parsing text.

Keep one clip set as a held-out test set that is never used for training or for choosing between checkpoints. Report the final result on that set only.

---

## The manifest format

A manifest is a CSV file. Paths are relative to the manifest itself, so a manifest and its clips can be moved together. See [`examples/manifest.example.csv`](examples/manifest.example.csv).

| Column | Meaning |
|---|---|
| `clip_id` | Unique name for the clip. |
| `audio_path` | The recording. Any format ffmpeg reads; it is sent as MP3. |
| `expected_title_id` | The titleId that is playing. Empty for audio not in the catalogue. |
| `expected_offset_seconds` | The position in the title when the clip **starts**. This is the meaning the app gives `offset_seconds`. Empty for audio not in the catalogue. |
| `tags` | Semicolon-separated labels, such as `noise:kitchen;device:pixel-7`. |
| `notes` | Free text. |

Comparisons identify a clip set by a digest of its clip IDs and expected answers, not its file paths, so the same set can be run from different machines.

---

## Known limits

- **Labels are only as good as the alignment.** The labeller is accurate to about 20 milliseconds in testing, well inside the one-second tolerance. It cannot label a recording that is mostly silence or music identical to another part of the title. Those clips are left out and listed.
- **Synthetic degradation is an approximation.** The room preset is an echo, not a measured room. Use real recordings and a real `--noise-file` for decisions.
- **PAL speed-up is a known gap in the app, not only the matcher.** The app adds wall-clock time to the matched offset. On a sped-up broadcast the narration will drift even after a perfect match. The `pal-speedup` preset only tests the match itself.
- **Do not commit recordings.** Programme audio is licensed content. Keep clip sets outside the repository, or in a private store.

---

## Development

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

The tests synthesise their own audio, so no recordings are checked in. Tests that need ffmpeg or numpy are skipped when those are missing. In CI, ffmpeg is installed so that they always run.
