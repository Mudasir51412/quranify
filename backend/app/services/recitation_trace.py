"""Opt-in local WAV and JSONL capture for live recitation debugging."""

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from uuid import uuid4
import wave

import numpy as np

logger = logging.getLogger(__name__)
TRACE_ROOT = Path(__file__).resolve().parents[3] / ".runtime" / "recitation-traces"


def _json_scalar(value):
    if isinstance(value, np.generic):
        return value.item()
    raise TypeError(f"Cannot record {type(value).__name__} in recitation trace")


class RecitationTrace:
    def __init__(self, sample_rate: int):
        self.sample_rate = sample_rate
        self.started = time.monotonic()
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        self.directory = TRACE_ROOT / f"{timestamp}-{uuid4().hex[:10]}"
        self.directory.mkdir(parents=True, exist_ok=False)
        self.events = (self.directory / "events.jsonl").open("x", encoding="utf-8", buffering=1)
        self.disabled = False
        self.segment = 0
        self.samples = 0
        self.audio: wave.Wave_write | None = None

    def event(self, kind: str, **data):
        if self.disabled or self.events.closed:
            return
        try:
            row = {"event": kind, "elapsed_ms": round((time.monotonic() - self.started) * 1000),
                   "segment": self.segment, **data}
            self.events.write(json.dumps(row, ensure_ascii=False, default=_json_scalar) + "\n")
        except (OSError, TypeError, ValueError):
            logger.exception("Could not write local recitation trace")
            self.disabled = True
            self.close()

    def start_segment(self, **data):
        self.end_segment()
        if self.disabled or self.events.closed:
            return
        self.segment += 1
        self.samples = 0
        filename = f"segment-{self.segment:03}.wav"
        try:
            self.audio = wave.open(str(self.directory / filename), "wb")
            self.audio.setparams((1, 2, self.sample_rate, 0, "NONE", "not compressed"))
        except OSError:
            logger.exception("Could not open local recitation audio")
            self.close()
            return
        self.event("segment_started", audio=filename, **data)

    def frame(self, pcm: bytes, *, accepted: bool):
        if self.audio is None or not pcm or len(pcm) % 2:
            return
        try:
            self.audio.writeframes(pcm)
        except OSError:
            logger.exception("Could not write local recitation audio")
            self.close()
            return
        start_sample = self.samples
        self.samples += len(pcm) // 2
        self.event("audio_frame", start_sample=start_sample, samples=len(pcm) // 2,
                   accepted=accepted)

    def end_segment(self):
        if self.audio is None:
            return
        audio, self.audio = self.audio, None
        try:
            audio.close()
        except OSError:
            logger.exception("Could not close local recitation audio")
        self.event("segment_ended", samples=self.samples)

    def close(self):
        self.end_segment()
        try:
            self.events.close()
        except OSError:
            logger.exception("Could not close local recitation trace")
