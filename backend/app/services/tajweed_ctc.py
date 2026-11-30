"""Fast CPU/ONNX Quran phonetic CTC verifier using Apache-2.0 HisnLabs/tajweed-v2."""
from __future__ import annotations

from difflib import SequenceMatcher
from functools import lru_cache
import importlib.util
import json
from pathlib import Path
import threading

import Levenshtein
import numpy as np

from ..ai.live import _word_key
from ..ai.recitation_difficulty import ctc_difficulty_policy
from .fast_transcriber import _normalize_live_audio
from .transcriber import SpokenWord

LEAD_SAMPLES = int(16000 * 0.4)

_HARAKAT_NAMES = {"\u064E": "fatha", "\u064F": "damma", "\u0650": "kasra"}
_SEVERE_KHAFI_RULES = {"qalqalah", "idgham", "ikhfa", "iqlab"}

_QPS_TO_ARABIC = str.maketrans({
    "ۥ": "و",
    "ۦ": "ي",
    "ٲ": "ا",
    "ء": "ا",
    "ڇ": "",
    "ں": "",
    "۾": "",
    "ۜ": "",
    "ؙ": "",
    "۪": "",
    "ـ": "",
})

_QPS_CONSONANTS = str.maketrans({
    "ۥ": "و",
    "ۦ": "ي",
    "ٲ": "ا",
    "ء": "ا",
    "ڇ": "",
    "ں": "ن",
    "۾": "ن",
    "ۜ": "",
    "ؙ": "",
    "۪": "",
    "ـ": "",
})

_CORE_MAP = str.maketrans({
    "ں": "ن",
    "۾": "ن",
    "ڇ": "",
    "ۜ": "",
    "ؙ": "",
    "۪": "",
    "ـ": "",
})

_SOFT_CONSONANT_MAP = str.maketrans({
    "ض": "د",
    "ظ": "ز",
    "ذ": "ز",
    "ص": "س",
    "ط": "ت",
    "ق": "ك",
    "ح": "ه",
    "ث": "ت",
    "ع": "ا",
    "ء": "ا",
    "ؤ": "و",
    "ئ": "ي",
    "ى": "ي",
    "ة": "ه",
})


def _collapse_runs(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if out and out[-1] == ch:
            continue
        out.append(ch)
    return "".join(out)


def _qps_to_arabic(qps: str) -> str:
    """Convert raw Tajweed QPS symbols to clean Arabic letters compatible with difficulty rules."""
    mapped = qps.translate(_QPS_TO_ARABIC)
    cleaned = "".join(ch for ch in mapped if "\u0621" <= ch <= "\u064A")
    return _collapse_runs(cleaned)


def _qps_consonants(qps: str) -> str:
    """Convert QPS to Arabic letters while preserving hidden nasal letters (ikhfa/iqlab)."""
    mapped = qps.translate(_QPS_CONSONANTS)
    cleaned = "".join(ch for ch in mapped if "\u0621" <= ch <= "\u064A")
    return _collapse_runs(cleaned)


def _arabic_for_guided(word_text: str, exp_qps: str, heard_qps: str) -> str:
    """Format heard QPS as an Arabic word aligned with GuidedRecitation's word key."""
    got = _qps_consonants(heard_qps)
    if not got:
        return ""
    exp_clean = _qps_consonants(exp_qps)
    if _word_key(word_text).startswith("ال") and not exp_clean.startswith("ا") and not got.startswith("ا"):
        return "ا" + got
    return got


def _core_phonemes(qps: str, strip_len_fn) -> str:
    """Extract collapsed consonants + short vowels, treating ikhfa/iqlab as nasal nun."""
    return strip_len_fn(qps.translate(_CORE_MAP))


def _core_mismatch_errors(exp_qps: str, heard_qps: str, strip_len_fn) -> tuple[list[dict], list[dict]]:
    """Compare core phonemes (including onset and single vowels) to catch errors imam skips."""
    exp_core = _core_phonemes(exp_qps, strip_len_fn)
    got_core = _core_phonemes(heard_qps, strip_len_fn)
    if exp_core == got_core:
        return [], []
    vowel_errors: list[dict] = []
    other_errors: list[dict] = []
    matcher = SequenceMatcher(None, exp_core, got_core, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        e, g = exp_core[i1:i2], got_core[j1:j2]
        if tag == "replace" and len(e) == 1 and len(g) == 1 and e in _HARAKAT_NAMES and g in _HARAKAT_NAMES:
            letter = exp_core[i1 - 1] if i1 > 0 else ""
            vowel_errors.append({
                "letter": letter,
                "expected_vowel": _HARAKAT_NAMES[e],
                "heard_vowel": _HARAKAT_NAMES[g],
            })
        elif set(e + g) <= set(_HARAKAT_NAMES):
            letter = exp_core[i1 - 1] if i1 > 0 else ""
            vowel_errors.append({
                "letter": letter,
                "expected_vowel": _HARAKAT_NAMES.get(e, e),
                "heard_vowel": _HARAKAT_NAMES.get(g, g),
            })
        else:
            letter = next((c for c in e if c not in _HARAKAT_NAMES), exp_core[max(0, i1 - 1)] if exp_core else "")
            other_errors.append({
                "letter": letter,
                "expected_vowel": _HARAKAT_NAMES.get(e, e),
                "heard_vowel": _HARAKAT_NAMES.get(g, g),
            })
    return vowel_errors, other_errors


def _note_to_error(note: dict, exp_qps: str) -> dict:
    """Convert an imam verdict note into the MistakeRecord/harakat_errors shape."""
    rule = note.get("rule", "")
    if rule == "vowel":
        return {
            "letter": "",
            "expected_vowel": _HARAKAT_NAMES.get(str(note.get("expected", "")), str(note.get("expected", ""))),
            "heard_vowel": _HARAKAT_NAMES.get(str(note.get("heard", "")), str(note.get("heard", ""))),
        }
    if rule == "shadda":
        return {
            "letter": str(note.get("expected", "")),
            "expected_vowel": "shadda",
            "heard_vowel": "single",
            "expected_shadda": True,
            "heard_shadda": False,
        }
    return {
        "letter": str(note.get("expected") or exp_qps[:1] or ""),
        "expected_vowel": f"{rule}:{note.get('expected', '')}",
        "heard_vowel": str(note.get("heard", "")),
    }


def _soft_phonetic_similarity(expected_qps: str, heard_qps: str, difficulty: int) -> float:
    """Compute accent-tolerant phonetic similarity between expected and heard QPS."""
    exp = _qps_to_arabic(expected_qps)
    got = _qps_to_arabic(heard_qps)
    if not exp or not got:
        return 0.0
    if difficulty <= 6:
        exp = exp.translate(_SOFT_CONSONANT_MAP)
        got = got.translate(_SOFT_CONSONANT_MAP)
    if difficulty <= 4 and exp.startswith("ال") and not got.startswith("ال"):
        if got.startswith("ل") and len(got) >= 3:
            exp = exp[1:]
        elif len(got) >= 3:
            exp = exp[2:]
    dist = Levenshtein.distance(exp, got)
    return 1.0 - (dist / max(len(exp), len(got), 1))


@lru_cache(maxsize=256)
def _cached_expected(imam_mod, words: tuple[str, ...]):
    return imam_mod.expected(list(words), riwaya="hafs")


class TajweedCTCVerifier:
    """Frame-synchronous Quran phonetic CTC verifier (~30-80ms on CPU)."""

    engine = "ctc"

    def __init__(self, model_dir: str):
        self.model_dir = Path(model_dir)
        self.device = "cpu"
        self._sess = None
        self._fe = None
        self._meta = None
        self._imam = None
        self._lock = threading.RLock()

    def prepare(self) -> str:
        with self._lock:
            if self._sess is None:
                import onnxruntime as ort
                from faster_whisper.feature_extractor import FeatureExtractor

                self._meta = json.loads((self.model_dir / "config.json").read_text(encoding="utf-8"))
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 4
                self._sess = ort.InferenceSession(
                    str(self.model_dir / "onnx" / "model-int8.onnx"),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                self._fe = FeatureExtractor(feature_size=80)
                spec = importlib.util.spec_from_file_location("tajweed_imam", self.model_dir / "imam.py")
                mod = importlib.util.module_from_spec(spec)
                assert spec and spec.loader
                spec.loader.exec_module(mod)
                self._imam = mod
            return self.device

    def warmup(self) -> str:
        self.prepare()
        self.hear(np.zeros(16000, dtype=np.float32))
        return self.device

    def hear(self, audio: np.ndarray) -> tuple[str, list[float], list[float]]:
        """Run CTC inference on 16kHz mono float32 audio and return (phonemes, probs, times)."""
        with self._lock:
            self.prepare()
            cleaned = _normalize_live_audio(audio)
            padded = np.concatenate([
                np.zeros(LEAD_SAMPLES, np.float32),
                cleaned.astype(np.float32, copy=False),
                np.zeros(LEAD_SAMPLES, np.float32),
            ])
            mel = self._fe(padded, padding=0)
            mel = mel[:, :min(3000, mel.shape[1] // 2 * 2)]
            if mel.shape[1] == 0:
                return "", [], [0.0]
            lp = self._sess.run(
                None,
                {"mel": mel[None].astype(np.float32), "riwaya": np.array([0], np.int64)},
            )[0][0]
            ids = lp.argmax(-1)
            step = len(padded) / 16000.0 / lp.shape[0]
            phonemes = self._meta["phonemes"]
            out: list[str] = []
            probs: list[float] = []
            times: list[float] = []
            prev = 0
            for t, idx in enumerate(ids):
                if idx != prev and idx != 0:
                    out.append(phonemes[idx - 1])
                    probs.append(float(np.exp(lp[t, idx])))
                    times.append(max(0.0, (t + 0.5) * step - LEAD_SAMPLES / 16000.0))
                prev = idx
            non_blank = [t for t, idx in enumerate(ids) if idx != 0]
            end_time = max(0.0, ((non_blank[-1] + 1) * step - LEAD_SAMPLES / 16000.0)) if non_blank else 0.0
            times.append(end_time)
            return "".join(out), probs, times

    def verify_phrase(self, words: list[str], audio: np.ndarray) -> list[dict] | None:
        """Score a known phrase against audio using CTC phonetic alignment.

        Returns per-word imam verdicts, or None if the audio does not match the
        expected passage closely enough (e.g. wrong ayah / random speech).
        """
        if not words:
            return []
        heard, probs, times = self.hear(audio)
        if not heard:
            return None
        ref = _cached_expected(self._imam, tuple(words))
        dist = Levenshtein.distance(ref.phonemes, heard)
        if dist / max(len(ref.phonemes), len(heard), 1) > 0.55:
            return None
        return self._imam.listen(
            ref, heard, heard_probs=probs, min_prob=0.30, min_prob_jali=0.70,
            langs=("en",), heard_times=times,
        )

    def align_guided_words(
        self,
        audio: np.ndarray,
        expected_words: list[str],
        *,
        context_before: int = 0,
        difficulty: int = 5,
        final: bool = False,
    ) -> list[SpokenWord] | None:
        """Align a live audio buffer against expected_words (with optional context_before words).

        Searching start index 0..context_before lets AudioBuffer retain ~1s of
        already-committed context without chopping words mid-phoneme. Returns
        timestamped SpokenWord items, or None if the audio diverges too far.
        """
        if not expected_words:
            return None
        heard, probs, times = self.hear(audio)
        if not heard:
            return []
        window = tuple(expected_words[:14])
        max_start = max(0, min(context_before, len(window) - 1))
        # Find the contiguous subspan (s, k) that best explains what was heard.
        best_dist, _, best_s, best_k = min(
            ((
                Levenshtein.distance(_cached_expected(self._imam, window[s:k]).phonemes, heard),
                -(k - s),
                s,
                k,
            )
             for s in range(0, max_start + 1)
             for k in range(s + 1, min(len(window), s + 10) + 1)),
        )
        span_words = window[best_s:best_k]
        ref = _cached_expected(self._imam, span_words)
        norm_dist = best_dist / max(len(ref.phonemes), len(heard), 1)
        if norm_dist > 0.45:
            return None

        policy = ctc_difficulty_policy(difficulty)
        verdicts = self._imam.listen(
            ref, heard, heard_probs=probs, min_prob=0.30, min_prob_jali=0.0,
            langs=("en",), heard_times=times,
        )
        boundaries = self._imam._boundaries(ref.phonemes, heard)
        duration = len(audio) / 16000.0
        result: list[SpokenWord] = []
        for idx, word_text in enumerate(span_words):
            a, z = ref.spans[idx]
            ha, hz = boundaries[a], boundaries[z]
            t_start = min(duration, max(0.0, float(times[min(ha, len(times) - 1)])))
            t_end = min(duration, max(t_start + 0.05, float(times[min(hz, len(times) - 1)])))
            w_probs = probs[ha:hz]
            mean_p = float(sum(w_probs) / len(w_probs)) if w_probs else 0.5
            min_p = float(min(w_probs)) if w_probs else mean_p
            notes = verdicts[idx]["notes"]
            jali = [n for n in notes if n["severity"] == "jali"]

            # Omitted word: do not emit so LiveRecitation/GuidedRecitation flags it skipped once anchored.
            if any(n["rule"] == "word" for n in jali):
                continue

            exp_qps = ref.phonemes[a:z]
            heard_qps = heard[ha:hz]
            vowel_errors, other_core_errors = _core_mismatch_errors(
                exp_qps, heard_qps, self._imam.strip_len,
            )

            # Unfinished word right at the trailing edge of a non-final streaming buffer:
            # wait for the speaker to finish the word before judging it.
            trailing_partial = (not final) and (idx == len(span_words) - 1) and (hz >= len(heard) - 1)
            if trailing_partial and (jali or vowel_errors or other_core_errors):
                continue

            exp_clean = _qps_consonants(exp_qps)
            got_clean = _qps_consonants(heard_qps)
            if exp_clean != got_clean or other_core_errors or any(
                n["rule"] in {"letter", "dropped", "added"} for n in jali
            ):
                got_arabic = _arabic_for_guided(word_text, exp_qps, heard_qps) or "؟"
                if got_arabic != _word_key(word_text):
                    result.append(SpokenWord(
                        got_arabic, t_start, t_end,
                        reliable=mean_p >= policy.error_reliable_prob,
                        borderline=0.20 <= mean_p < policy.error_reliable_prob,
                        pronunciation_evidence=False,
                        probability=mean_p,
                    ))
                    continue

            structural_jali = [
                n for n in jali
                if n["rule"] == "shadda" or n["rule"].endswith("MaddRule")
                or n["rule"] in {"BadalMadd", "LeenHamzaMadd"}
            ]
            if structural_jali or other_core_errors:
                errs = tuple(
                    [_note_to_error(n, exp_qps) for n in structural_jali] + other_core_errors
                )
                result.append(SpokenWord(
                    word_text, t_start, t_end,
                    reliable=mean_p >= policy.error_reliable_prob,
                    borderline=False,
                    pronunciation_evidence=True,
                    tajweed_errors=errs,
                    probability=mean_p,
                ))
                continue

            jali_vowels = [_note_to_error(n, exp_qps) for n in jali if n["rule"] == "vowel"]
            all_vowel_errors = vowel_errors or jali_vowels
            if all_vowel_errors:
                if policy.allow_single_vowel_slip and len(all_vowel_errors) == 1:
                    result.append(SpokenWord(
                        word_text, t_start, t_end,
                        reliable=False,
                        borderline=mean_p >= policy.borderline_prob,
                        pronunciation_evidence=False,
                        probability=mean_p,
                    ))
                else:
                    result.append(SpokenWord(
                        word_text, t_start, t_end,
                        reliable=mean_p >= policy.error_reliable_prob,
                        borderline=False,
                        pronunciation_evidence=True,
                        tajweed_errors=tuple(all_vowel_errors),
                        probability=mean_p,
                    ))
                continue

            khafi_notes = [n for n in notes if n["severity"] == "khafi"]
            if policy.check_all_khafi and khafi_notes and mean_p >= 0.55:
                result.append(SpokenWord(
                    word_text, t_start, t_end,
                    reliable=True,
                    borderline=False,
                    pronunciation_evidence=True,
                    tajweed_errors=tuple(_note_to_error(n, exp_qps) for n in khafi_notes),
                    probability=mean_p,
                ))
                continue
            if policy.check_severe_khafi and not policy.check_all_khafi and mean_p >= 0.65:
                severe = [
                    n for n in khafi_notes
                    if n["rule"] in _SEVERE_KHAFI_RULES or n["rule"].endswith("MaddRule")
                    or n["rule"] == "BadalMadd"
                ]
                if severe:
                    result.append(SpokenWord(
                        word_text, t_start, t_end,
                        reliable=True,
                        borderline=False,
                        pronunciation_evidence=True,
                        tajweed_errors=tuple(_note_to_error(n, exp_qps) for n in severe),
                        probability=mean_p,
                    ))
                    continue

            is_reliable = mean_p >= policy.reliable_prob and min_p >= policy.require_min_phoneme_prob
            is_borderline = (not is_reliable) and (policy.borderline_prob <= mean_p < policy.reliable_prob)
            result.append(SpokenWord(
                word_text, t_start, t_end,
                reliable=is_reliable,
                borderline=is_borderline,
                pronunciation_evidence=False,
                verified_pronunciation=is_reliable,
                probability=mean_p,
            ))
        return result
