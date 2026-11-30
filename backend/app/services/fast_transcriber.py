"""CTranslate2 inference for the same Quran checkpoint, optimized for live use."""
import os
from pathlib import Path
import threading

import numpy as np

from .transcriber import Recognition, SpokenWord


def _normalize_live_audio(audio: np.ndarray) -> np.ndarray:
    """Boost quiet microphone recordings toward a healthy level without amplifying silence."""
    if audio.size == 0:
        return audio
    peak = float(np.max(np.abs(audio)))
    if peak < 0.015:
        return audio
    if peak < 0.45:
        gain = min(8.0, 0.65 / peak)
        return np.clip(audio * gain, -1.0, 1.0).astype(np.float32)
    if peak > 0.99:
        return (audio / peak * 0.95).astype(np.float32)
    return audio


class FasterWhisperTranscriber:
    engine = "faster-whisper"

    def __init__(self, model_dir: str, device: str = "auto",
                 compute_type: str = "auto", use_vad: bool = True):
        self.model_dir = model_dir
        self.device = device
        self.compute_type = compute_type
        self.use_vad = use_vad
        self._model = None
        self._vad_loaded = False
        self._lock = threading.RLock()
        self._dll_handles = []

    def _resolved_compute_type(self) -> str:
        if self.compute_type and self.compute_type != "auto":
            return self.compute_type
        return "float16" if self.device == "cuda" else "int8"

    def prepare_stream(self) -> str:
        with self._lock:
            if self._model is None:
                import torch
                if self.device == "auto":
                    self.device = "cuda" if torch.cuda.is_available() else "cpu"
                # CUDA PyTorch already ships the cuBLAS/cuDNN runtime. Make its
                # DLLs available to CTranslate2 as well on Windows.
                if os.name == "nt" and self.device == "cuda":
                    library = str(Path(torch.__file__).parent / "lib")
                    self._dll_handles.append(os.add_dll_directory(library))
                    os.environ["PATH"] = library + os.pathsep + os.environ.get("PATH", "")
                from faster_whisper import WhisperModel
                self._model = WhisperModel(
                    self.model_dir, device=self.device,
                    compute_type=self._resolved_compute_type(),
                    local_files_only=True)
            if self.use_vad and not self._vad_loaded:
                try:
                    from faster_whisper.vad import get_vad_model
                    get_vad_model()
                except Exception:
                    pass
                self._vad_loaded = True
            return self.device

    def speech_bounds(self, audio: np.ndarray) -> tuple[float, float] | None:
        """Return (start_s, end_s) of Silero VAD speech in audio, or None if no speech."""
        if not self.use_vad:
            return (0.0, len(audio) / 16000.0) if audio.size else None
        if audio.size < 512:
            return None
        self.prepare_stream()
        try:
            from faster_whisper.vad import VadOptions, get_speech_timestamps
            timestamps = get_speech_timestamps(
                audio.astype(np.float32, copy=False),
                VadOptions(
                    threshold=0.40,
                    min_speech_duration_ms=100,
                    min_silence_duration_ms=250,
                    speech_pad_ms=120,
                ),
            )
            if not timestamps:
                return None
            return timestamps[0]["start"] / 16000.0, timestamps[-1]["end"] / 16000.0
        except Exception:
            return (0.0, len(audio) / 16000.0)

    def has_speech(self, audio: np.ndarray) -> bool:
        """Return True if Silero VAD detects speech in the audio slice."""
        return self.speech_bounds(audio) is not None

    def _segments(self, audio: np.ndarray, word_timestamps: bool, *, review: bool = False,
                  verify: bool = False, force_no_vad: bool = False):
        self.prepare_stream()
        # Only pass vad_filter when a real WhisperModel is loaded (unit mocks
        # expect only the core transcribe arguments unless vad_filter is used).
        use_vad = (not force_no_vad and self.use_vad and word_timestamps
                   and not review and hasattr(self._model, "model"))
        kwargs = {}
        if use_vad:
            from faster_whisper.vad import VadOptions
            kwargs["vad_filter"] = True
            kwargs["vad_parameters"] = VadOptions(
                threshold=0.40,
                min_speech_duration_ms=100,
                min_silence_duration_ms=280,
                speech_pad_ms=150,
            )
        segments, _ = self._model.transcribe(
            audio, language="ar", beam_size=5 if review and not verify else 1, temperature=0.0,
            word_timestamps=word_timestamps, condition_on_previous_text=False,
            no_repeat_ngram_size=0 if review else 3,
            # Review permits repeats but bounds hallucinated tails on very
            # short phrases. Long clips retain the full segment token budget.
            max_new_tokens=(max(32, min(448, int(len(audio) / 16000 * 20) + 16)) if review else
                            max(24, min(128, int(len(audio) / 16000 * 16) + 8))
                            if word_timestamps else None),
            **kwargs,
        )
        return list(segments)

    def transcribe(self, audio: np.ndarray) -> str:
        with self._lock:
            return " ".join(s.text.strip() for s in self._segments(audio, False)).strip()

    def warmup(self) -> str:
        """Warm both plain and timestamped decoders plus Silero VAD before serving."""
        self.prepare_stream()
        blank = np.zeros(16000, dtype=np.float32)
        self.transcribe(blank)
        # Exercise word_timestamps=True with VAD bypassed so CTranslate2 compiles
        # cross-attention alignment kernels before the first live utterance.
        self._segments(blank, True, force_no_vad=True)
        return self.device

    def transcribe_for_review(self, audio: np.ndarray, *, verify: bool = False) -> Recognition:
        with self._lock:
            cleaned = _normalize_live_audio(audio)
            segments = self._segments(cleaned, True, review=True, verify=verify)
            duration = len(audio) / 16000
            words = [w for s in segments for w in s.words or []]
            def supported(w):
                return 0 <= w.start < w.end <= duration + 0.1 and w.end - w.start >= 0.04
            # The fine-tuned model can append very confident, zero-duration
            # words after a short phrase. They are not acoustic observations.
            text = " ".join(w.word.strip() for w in words if supported(w)).strip()
            low = tuple(w.word.strip() for w in words if w.probability < 0.65 or not supported(w))
            reliable = bool(text) and all(s.avg_logprob >= -0.9 and s.no_speech_prob < 0.6
                                             for s in segments)
            return Recognition(text, low, reliable)

    def transcribe_words(self, audio: np.ndarray, *, apply_vad: bool | None = None) -> list[SpokenWord]:
        with self._lock:
            cleaned = _normalize_live_audio(audio)
            duration = len(audio) / 16000
            words = []
            segments = (
                self._segments(cleaned, True)
                if apply_vad is None
                else self._segments(cleaned, True, force_no_vad=not apply_vad)
            )
            for segment in segments:
                speech_supported = segment.avg_logprob >= -0.9 and segment.no_speech_prob < 0.6
                for w in segment.words or []:
                    text = w.word.strip()
                    if (text and 0 <= w.start < w.end <= duration + 0.1
                            and w.end - w.start >= 0.04):
                        words.append(SpokenWord(
                            text, w.start, min(w.end, duration),
                            reliable=w.probability >= 0.65 and speech_supported,
                            borderline=0.30 <= w.probability < 0.65 and speech_supported,
                            probability=float(w.probability),
                        ))
            return words
