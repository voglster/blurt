"""Spot a mic that can't be dictated through, from the audio blurt is already streaming.

Levels were tuned on a FIFINE desk mic: healthy speech peaks around -16 dBFS; a
mis-set gain left speech peaking near -40 with the room almost as loud, which is
when the transcript fills with whatever the next room is saying; a maxed gain
clips on every loud syllable.
"""
from __future__ import annotations

import math
from array import array
from enum import Enum

SAMPLE_RATE = 16000
FULL_SCALE = 32768
# Long enough for the user to start talking; the noise filter outputs exact
# silence until it hears a voice, so a quiet start is normal.
GRACE_S = 4.0
SILENT_BELOW_DBFS = -70.0
QUIET_BELOW_DBFS = -40.0
CLIP_SAMPLE = 32700
# One pop is nothing; this many clipped samples is a gain set too high.
CLIPPED_SAMPLES_LIMIT = 40


class MicProblem(Enum):
    SILENT = "silent"
    QUIET = "quiet"
    CLIPPING = "clipping"


class MicMonitor:
    """Fed every audio chunk of one dictation; reports the problem to show, if any."""

    def __init__(self) -> None:
        self._samples = 0
        self._peak = 0
        self._clipped = 0

    def feed(self, chunk: bytes) -> MicProblem | None:
        samples = array("h", chunk[: len(chunk) // 2 * 2])
        self._samples += len(samples)
        if samples:
            self._peak = max(self._peak, max(samples), -min(samples))
        self._clipped += sum(1 for s in samples if s >= CLIP_SAMPLE or s <= -CLIP_SAMPLE)

        if self._clipped >= CLIPPED_SAMPLES_LIMIT:
            return MicProblem.CLIPPING
        if self._samples < GRACE_S * SAMPLE_RATE:
            return None
        peak_dbfs = 20 * math.log10(self._peak / FULL_SCALE) if self._peak else -math.inf
        if peak_dbfs < SILENT_BELOW_DBFS:
            return MicProblem.SILENT
        if peak_dbfs < QUIET_BELOW_DBFS:
            return MicProblem.QUIET
        return None
