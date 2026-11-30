"""Hybrid recognizer: fast CPU ONNX Quran CTC verifier + FasterWhisper fallback."""
from __future__ import annotations

import numpy as np

from .fast_transcriber import FasterWhisperTranscriber
from .tajweed_ctc import TajweedCTCVerifier
from .transcriber import Recognition, SpokenWord


class HybridTranscriber:
    """Pairs frame-synchronous Tajweed CTC (~30-80ms CPU) with Whisper fallback."""

    engine = "hybrid"

    def __init__(self, whisper: FasterWhisperTranscriber, ctc: TajweedCTCVerifier):
        self.whisper = whisper
        self.ctc = ctc

    @property
    def device(self) -> str:
        return self.whisper.device

    def prepare_stream(self) -> str:
        self.ctc.prepare()
        return self.whisper.prepare_stream()

    def warmup(self) -> str:
        self.ctc.warmup()
        return self.whisper.warmup()

    def speech_bounds(self, audio: np.ndarray) -> tuple[float, float] | None:
        return self.whisper.speech_bounds(audio)

    def has_speech(self, audio: np.ndarray) -> bool:
        return self.whisper.has_speech(audio)

    def transcribe(self, audio: np.ndarray) -> str:
        return self.whisper.transcribe(audio)

    def transcribe_for_review(self, audio: np.ndarray, *, verify: bool = False) -> Recognition:
        return self.whisper.transcribe_for_review(audio, verify=verify)

    def transcribe_words(self, audio: np.ndarray, *, apply_vad: bool | None = None) -> list[SpokenWord]:
        return self.whisper.transcribe_words(audio, apply_vad=apply_vad)

    def transcribe_guided_words(
        self,
        audio: np.ndarray,
        expected_words: list[str],
        *,
        context_before: int = 0,
        difficulty: int = 5,
        final: bool = False,
        apply_vad: bool | None = None,
    ) -> tuple[list[SpokenWord], bool]:
        """Return (words, used_ctc_alignment).

        Runs the fast CTC verifier against expected_words first; falls back to
        unprompted Whisper if the audio diverges from the expected passage.
        """
        ctc_words = self.ctc.align_guided_words(
            audio, expected_words, context_before=context_before,
            difficulty=difficulty, final=final,
        )
        if ctc_words is not None:
            return ctc_words, True
        return self.whisper.transcribe_words(audio, apply_vad=apply_vad), False

    def verify_phrase(self, words: list[str], audio: np.ndarray) -> list[dict] | None:
        return self.ctc.verify_phrase(words, audio)
