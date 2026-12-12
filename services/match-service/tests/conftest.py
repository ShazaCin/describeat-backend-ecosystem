"""Shared fixtures for the match service tests.

The tests post real audio at the service, because the service decodes
real audio and the contract is about what the app actually sends. The
audio is synthesised rather than checked in.
"""

from __future__ import annotations

import shutil

import pytest

requires_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None,
    reason="ffmpeg is required for this test",
)
