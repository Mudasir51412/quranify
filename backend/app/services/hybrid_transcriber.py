"""Hybrid recognizer: fast CPU ONNX Quran CTC verifier + FasterWhisper fallback."""
from __future__ import annotations

from dataclasses import replace
from functools import lru_cache

import Levenshtein
import numpy as np

from ..ai.live import _word_key
from ..ai.recitation_difficulty import RecognitionVariant, recognition_variant
from ..ai.reference import load_reference
from .fast_transcriber import FasterWhisperTranscriber
from .tajweed_ctc import TajweedCTCVerifier
from .transcriber import Recognition, SpokenWord


@lru_cache(maxsize=1)
def _quran_vocabulary() -> frozenset[str]:
    return frozenset(_word_key(word) for verses in load_reference().values()
                     for verse in verses.values() for word in verse["words"])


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
        diagnostics: dict | None = None,
        retry_target: int | None = None,
    ) -> tuple[list[SpokenWord], bool]:
        """Return (words, used_ctc_alignment).

        Runs the fast CTC verifier against expected_words first; falls back to
        unprompted Whisper if the audio diverges from the expected passage.
        """
        ctc_details = {}
        if diagnostics is not None:
            diagnostics["ctc"] = ctc_details
        ctc_words = self.ctc.align_guided_words(
            audio, expected_words, context_before=context_before,
            difficulty=difficulty, final=final,
            **({"diagnostics": ctc_details} if diagnostics is not None else {}),
            **({"retry_target": retry_target} if retry_target is not None else {}),
        )
        if ctc_words is not None:
            if difficulty <= 2:
                ctc_words = self._review_gentle_mismatches(ctc_words, audio, apply_vad, diagnostics, difficulty)
            return ctc_words, True
        return self.whisper.transcribe_words(audio, apply_vad=apply_vad), False

    def _review_gentle_mismatches(self, words, audio, apply_vad, diagnostics, difficulty):
        """Check a close, unattested CTC replacement against the same audio."""
        alternatives = None
        result = []
        for word in words:
            expected = _word_key(word.aligned_reference or "")
            key = _word_key(word.text)
            distance = Levenshtein.distance(expected, key)
            if (word.reliable and len(expected) >= 4 and 0 < distance <= 2
                    and key not in _quran_vocabulary()):
                variant = recognition_variant(expected, key, extended_sounds=True,
                                              weak_ayn=word.aligned_context,
                                              gentle_level=difficulty if word.aligned_context else None)
                if variant not in (None, RecognitionVariant.CONTEXTUAL_SOUND):
                    result.append(word)
                    continue
                if alternatives is None:
                    alternatives = self.whisper.transcribe_words(audio, apply_vad=apply_vad)
                supported = [
                    alternate for alternate in alternatives
                    if alternate.reliable and _word_key(alternate.text)
                    and min(word.end, alternate.end) - max(word.start, alternate.start)
                    >= 0.55 * min(word.end - word.start, alternate.end - alternate.start) > 0
                ]
                if supported:
                    alternate = min(supported, key=lambda w: Levenshtein.distance(expected, _word_key(w.text)))
                    alternate_distance = Levenshtein.distance(expected, _word_key(alternate.text))
                    if alternate_distance < distance:
                        verified = alternate_distance == 0 and (distance == 1 or word.aligned_context)
                        if not verified and variant is not None:
                            result.append(word)
                            continue
                        if diagnostics is not None:
                            diagnostics.setdefault("word_rechecks", []).append({
                                "ctc": word.text, "whisper": alternate.text,
                                "outcome": "word_verified" if verified else "repeat",
                            })
                        word = (replace(word, text=word.aligned_reference) if verified
                                else replace(word, reliable=False, borderline=False))
            result.append(word)
        return result

    def verify_phrase(self, words: list[str], audio: np.ndarray) -> list[dict] | None:
        return self.ctc.verify_phrase(words, audio)
