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
# pw-cat records a full-scale click in its first chunk; it is not the user.
STARTUP_SKIP_S = 0.2
# Total silence is flagged fast: a dead mic should show before the user has said
# much. The noise filter also outputs exact silence before the first word, so
# the warning can flash during a pause; it clears as soon as sound arrives.
SILENT_GRACE_S = 1.5
# A voice that starts soft is normal, so "too quiet" waits longer.
QUIET_GRACE_S = 4.0
SILENT_BELOW_DBFS = -70.0
# Healthy speech averages -25..-35 dBFS per 100 ms; the mis-gained FIFINE sat
# around -45..-58 with the room nearly as loud.
QUIET_BELOW_DBFS = -45.0
# A voice is this many 100 ms chunks over a threshold; a click fills only one.
VOICE_CHUNKS = 3
CLIP_SAMPLE = 32700
# One pop is nothing; this many clipped samples is a gain set too high.
CLIPPED_SAMPLES_LIMIT = 40


class MicProblem(Enum):
    SILENT = "silent"
    QUIET = "quiet"
    CLIPPING = "clipping"


def _rms_dbfs(samples: array) -> float:
    if not samples:
        return -math.inf
    mean_square = sum(s * s for s in samples) / len(samples)
    return 10 * math.log10(mean_square / FULL_SCALE**2) if mean_square else -math.inf


class MicMonitor:
    """Fed every audio chunk of one dictation; reports the problem to show, if any."""

    def __init__(self) -> None:
        self._samples = 0
        self._audible_chunks = 0
        self._loud_chunks = 0
        self._clipped = 0

    def feed(self, chunk: bytes) -> MicProblem | None:
        samples = array("h", chunk[: len(chunk) // 2 * 2])
        self._samples += len(samples)
        if self._samples > STARTUP_SKIP_S * SAMPLE_RATE:
            level = _rms_dbfs(samples)
            self._audible_chunks += level >= SILENT_BELOW_DBFS
            self._loud_chunks += level >= QUIET_BELOW_DBFS
            self._clipped += sum(1 for s in samples if s >= CLIP_SAMPLE or s <= -CLIP_SAMPLE)

        if self._clipped >= CLIPPED_SAMPLES_LIMIT:
            return MicProblem.CLIPPING
        elapsed_s = self._samples / SAMPLE_RATE
        if self._loud_chunks >= VOICE_CHUNKS or elapsed_s < SILENT_GRACE_S:
            return None
        if self._audible_chunks < VOICE_CHUNKS:
            return MicProblem.SILENT
        return MicProblem.QUIET if elapsed_s >= QUIET_GRACE_S else None
