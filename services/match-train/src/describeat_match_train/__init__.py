"""Training a noise-robust audio matcher for DescribeAT.

This service trains the embedding model that the match evaluation harness
scores. It exists because of what the evidence says: noise, not the choice
of fingerprinting algorithm, is the dominant failure mode when matching
real recordings (Akesbi et al., arXiv:2310.13388). Training against
realistic noise is the lever.

The model is an encoder, not a classifier. It maps a patch of log-mel
spectrogram to a vector, and matching is a similarity search against an
index of the catalogue. That matters because a classifier has to be
retrained when the catalogue changes, and the accuracy of spectrogram
classifiers falls off sharply as the number of classes grows.

Commands:

``train``       train the encoder and write a checkpoint
``index``       index a catalogue's reference audio
``evaluate``    score a checkpoint against a labelled clip set
``validate``    report how a checkpoint does on held-out damaged audio

Every command takes ``--json`` and writes plain text as sentences, so the
output reads properly through a screen reader.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
