# DescribeAT match training

> Trains the model that finds which title is playing, and where in it the recording started, from ten seconds of noisy audio.

---

## Why this exists

Noise, not the choice of fingerprinting algorithm, is the dominant failure
mode when matching real recordings. Akesbi et al. (arXiv:2310.13388) measured
identification rates on noisy three-second queries: Audfprint fell from 80.8
percent to 24.6 percent, and Dejavu from 81.5 percent to 21.8 percent. A
purpose-built denoiser barely helped (24.6 to 25.5 percent), but **adding
noisy examples to the training data** lifted Dejavu to 26.0 percent and
Audfprint to 31.9 percent.

So the lever is training against realistic noise. That is what this service
does, and the [match evaluation harness](../match-eval) is what measures
whether it worked.

## What the model is, and what it is not

The model is an **encoder**, not a classifier. It maps a patch of log-mel
spectrogram to a 128-dimensional vector, and matching is a similarity search
against an index of the catalogue.

That choice is deliberate. A spectrogram classifier has to name one title
out of the catalogue, and it gets worse as the catalogue grows: GPT-4o
reached 59 percent on ten broad classes and fell to 14 percent on fifty
(arXiv:2411.12058). Retrieval does not have that problem. The catalogue can
be indexed once and searched, and growing it costs nothing but storage.

Issue 44 in the app repository sets out the reasoning in full.

## How it works

**Features.** A log-mel spectrogram, 64 mel bands, 10 millisecond frames,
computed with torch rather than an audio library, so that the model sees
exactly the same numbers in training and at match time.

**Patches.** The spectrogram is cut into 1.28-second patches that step 0.1
seconds at a time. The step is what sets the finest offset the matcher can
report: a tenth of a second, well inside the one-second tolerance the
harness uses.

**Training.** Each step takes a batch of positions in the catalogue, damages
the audio the way a living room does, and asks the model to pull the damaged
patch towards the clean patch from the same position, while pushing it away
from the other patches in the batch. The same title appears at several
positions in every batch, so the model always has to tell one moment of a
programme from another, not just one title from another. Without that, every
match would come back at the wrong offset.

**Degradation.** The damage is the same family the evaluation harness
applies: a TV speaker's band-pass, a telephone-band microphone, early
reflections for a room, background noise at 10 dB and at 0 dB, and a lossy
spectral quantisation for a low bit rate. The harness does this by shelling
out to ffmpeg and writing an MP3 to disk, which is right for building an
evaluation set and hopeless for training, where a few hundred thousand
damaged windows are needed. Here it is done in torch, on the GPU, on
batches.

**Matching.** The catalogue is indexed once. A query clip is cut into
patches on the same grid, and for each title the model looks for the best
**alignment**: the position where the query's patches line up with that
title's patches. The position that wins is the offset. This is the same
shape as the classic fingerprinting approaches, with a learned embedding in
place of a hash table.

**Confidence.** The score of the best alignment cannot decide whether a
clip is in the catalogue. The catalogue holds thousands of titles, and each
holds thousands of positions, so the best of millions of alignments is high
by chance: a clip that is not in the catalogue at all still scores 0.875,
against 0.922 for a real match. What tells them apart is the **margin**,
the gap between the winning title's best alignment and the best alignment
everywhere else. A real match clears the field by a median of 0.39; the
best of a large catalogue of near-misses, by a median of 0.02. The
confidence curve is calibrated on that gap.

## What it scored

Trained on 72 LibriSpeech chapters, scored on 25 it had never seen, and
then scored again through the [evaluation harness](../match-eval) on 240
clips the harness generated with its own ffmpeg presets:

| | |
|---|---|
| Synced correctly | **176 of 180 (97.8 percent)** |
| Synced to the wrong place | **0** |
| Right answer offered as a suggestion | 2 of 180 |
| Missed | 2 of 180 |
| **False matches on audio not in the catalogue** | **0 of 60** |

The offset error on a correct match has a median of 0.03 seconds, which is
the patch grid: patches step 0.1 seconds, so the offset cannot be reported
more finely than that.

Read [the limitations](#known-limits) before trusting any of it. The
catalogue was 25 titles of speech, not thousands of titles of film, and the
clips were synthetic.

### At catalogue scale

The numbers above are from a catalogue of 25 titles of speech. A
deployment's catalogue is far larger and is film and venue recordings,
so the model was retrained on **173 titles of real programme audio** and
scored again, through the [match service](../match-service), over
3,740 clips the harness generated from them.

| | |
|---|---|
| Synced correctly | **3,115 of 3,493 (89.2 percent)** |
| Synced to the wrong title | **0** |
| Missed | 29 (0.8 percent) |
| Median response time | **0.73 s** |

Against **audfprint** on the same clips and the same labels, the sync
rate is up **22.8 points**, and under background noise at 0 dB it is
71.7 percent against 7.2 percent. The full comparison, including the
five false matches and what they turned out to be, is in
[the match service's README](../match-service/README.md).

### Searching a large catalogue is fast

A search over the 173-title catalogue holds 484,781 patches. Two things
keep it quick, and both were bugs first:

- **The scores stay on the GPU.** Reading a value off the device waits
  for the whole queue to drain, so reading one value per title made a
  search cost the sum of the waits: 12,499 ms. Reading them all back at
  once is 216 ms.
- **The diagonals are a view, not a gather.** Scoring every alignment
  of two patch sequences used an index tensor built for the occasion.
  Across hundreds of titles that index arithmetic cost more than the
  similarity matrix it was indexing. The strided view gives the same
  answer four times quicker.

Together: **12.5 seconds to about 0.8** for a request against the
173-title catalogue, and the cost no longer grows with the number of
titles the way it did.

## Using it

### Training

```bash
pip install -e ".[dev]"
describeat-match-train train \
  --catalogue eval/catalogue/train \
  --validation-catalogue eval/catalogue/val \
  --out checkpoints/epoch-12.pt \
  --steps 2000
```

A checkpoint is written whenever validation improves, so the file that ends
up on disk is the one that matches best rather than the one that happened to
be saved last. Validation reports the two numbers that matter: whether the
model found the right **title**, and whether it found the right title **and
the right position**.

```
step 500/2000 loss 0.7055 | VAL title 62.5 percent title+pos 41.7 percent
```

### Indexing a catalogue

```bash
describeat-match-train index \
  --catalogue eval/catalogue/train \
  --model checkpoints/epoch-12.pt \
  --out checkpoints/index.pt
```

### Evaluating a checkpoint

```bash
describeat-match-train validate \
  --catalogue eval/catalogue/val \
  --model checkpoints/epoch-12.pt \
  --clips 64
```

## Evaluating it with the match harness

The harness in `services/match-eval` scores a model the way it scores any
other matcher, from the listener's point of view. The model is loaded
through the harness's `python:` hook, so it is scored in-process, before it
is deployed anywhere:

```bash
export MATCH_MODEL=checkpoints/epoch-12.pt
export MATCH_INDEX=checkpoints/index.pt

describeat-match-eval run \
  --manifest eval/real/manifest.csv \
  --matcher python:describeat_match_train.matcher:load \
  -o runs/epoch-12.jsonl \
  --report runs/epoch-12.json
```

Then compare it against the baseline, and against the previous checkpoint:

```bash
describeat-match-eval compare runs/current-engine.json runs/epoch-12.json --min-gain 5
```

`compare` exits 0 when the candidate passes, 1 when it fails and 2 when the
runs cannot be compared, so a training script can act on the result without
parsing text.

## Building a catalogue

A title in the catalogue is a piece of reference audio, and the file name is
the title id:

```
eval/catalogue/train/2b237778-288a-4b05-b075-798804d26537.wav
```

The `catalogue` command cuts a folder of recordings into one reference file
per title:

```bash
describeat-match-train catalogue \
  --source recordings/kitchen-take-1.m4a \
  --title-id 2b237778-288a-4b05-b075-798804d26537 \
  --out-dir eval/catalogue/train \
  --seconds 600
```

## Development

```bash
python -m pip install -e ".[dev]"
python -m pytest
```

The tests synthesise their own audio, so no recordings are checked in.

## Known limits

- **The model is trained on speech, and DescribeAT matches programmes.**
  LibriSpeech is what was used to develop this, because it is openly
  licensed and has enough distinct content to be a real test. A catalogue of
  film and television will behave differently, and the degradation has to be
  re-tuned for it.
- **The numbers above came from a 25-title catalogue.** A real one is
  thousands of titles, and a bigger catalogue means more chances for a
  coincidence. The confidence is calibrated on the margin over the
  runner-up, so it should survive, but the calibration needs redoing on a
  real catalogue.
- **The clips were synthetic.** The harness can cut labelled clips out of
  real recordings with its `label` command, and a checkpoint should be
  scored that way before anyone relies on it.
- **Real room noise is better than synthetic noise.** The degradation here
  mixes in Gaussian-shaped pink noise and modelled reflections. A recording
  of an actual kitchen, an actual living room, an actual second television,
  is better, and the harness already accepts one through `--noise-file`.
- **The model needs a GPU to train quickly.** On CPU it works, but slowly.
  Training on a laptop GPU takes a few minutes per thousand steps.
- **Do not commit recordings.** Programme audio is licensed content. Keep
  catalogues, clip sets and checkpoints outside the repository.
