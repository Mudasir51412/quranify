"""Fast CPU/ONNX Quran phonetic CTC verifier using Apache-2.0 HisnLabs/tajweed-v2."""
from __future__ import annotations

from dataclasses import replace
from difflib import SequenceMatcher
from functools import lru_cache
import importlib.util
import json
from pathlib import Path
import re
import threading

import Levenshtein
import numpy as np

from ..ai.live import _word_key
from ..ai.recitation_difficulty import ctc_difficulty_policy
from .fast_transcriber import _normalize_live_audio
from .transcriber import SpokenWord

LEAD_SAMPLES = int(16000 * 0.4)

_HARAKAT_NAMES = {"\u064E": "fatha", "\u064F": "damma", "\u0650": "kasra"}
_FINAL_VOWEL_ECHO = re.compile(r"(?:َا+|ُۥ+|ِۦ+)$")
_SUN_LETTERS = "تثدذرزسشصضطظلن"
_SUN_ONSET_VARIANTS = {"ص": "س", "ض": "دظ"}
_GENTLE_ONSET_ECHO = {
    "ص": re.compile(r"^(ءَ)?(?:سص|صس)"),
    "ض": re.compile(r"^(ءَ)?(?:د[دتظ]?ض|تض|ظض|ض[دظ])"),
}
_CONNECTED_RULES = {"idgham", "ikhfa", "iqlab"}
_MADD_TAGS = {
    "NORMAL_MADD": "NormalMaddRule",
    "LAZIM_MADD": "LazemMaddRule",
    "MONFASEL_MADD": "MonfaselMaddRule",
    "MOTTASEL_MADD": "MottaselMaddRule",
    "LEEN_MADD": "LeenMaddRule",
    "AARED_MADD": "AaredMaddRule",
}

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
    expected = _word_key(word_text)
    if expected.startswith("ال") and len(expected) > 2:
        initial = expected[2]
        if initial in _SUN_LETTERS and exp_clean.removeprefix("ا").startswith(initial):
            stem = got.removeprefix("ا")
            if stem and stem[0] in initial + _SUN_ONSET_VARIANTS.get(initial, ""):
                return "ال" + stem
        if not exp_clean.startswith("ا") and not got.startswith("ا"):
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


def _is_madd_rule(rule: str) -> bool:
    return rule.endswith("MaddRule") or rule in {"BadalMadd", "LeenHamzaMadd"}


def _lexical_heard_qps(ref, verdicts, boundaries, heard: str, index: int) -> str:
    """Keep supported stretching and connected-rule slips out of word identity."""
    a, z = ref.spans[index]
    start, end = boundaries[a], boundaries[z]
    raw = heard[start:end]
    adjusted = raw
    for note in verdicts[index]["notes"]:
        pos = note.get("pos")
        if (note.get("heard") == 0 and _is_madd_rule(note["rule"])
                and isinstance(pos, int) and a <= pos < z):
            unit = next((u for u in ref.units if u.s == pos and u.rule == note["rule"]), None)
            if unit is not None and boundaries[unit.s] == boundaries[unit.e]:
                offset = boundaries[unit.s] - start
                adjusted = raw[:offset] + ref.phonemes[unit.s:unit.e] + raw[offset:]
                break
    if index and adjusted.startswith("ن") and any(
            note["rule"] == "idgham" and note.get("pos") == a
            for note in verdicts[index - 1]["notes"]):
        adjusted = adjusted[1:]
    if _qps_consonants(adjusted) == _qps_consonants(ref.phonemes[a:z]):
        return adjusted
    return raw


def _pronunciation_note_level(note: dict, *, at_stop: bool) -> int:
    """First difficulty that reports a supported rule-engine observation."""
    rule = note["rule"]
    heard = note.get("heard")
    expected = note.get("expected")
    if rule == "shadda":
        return 2
    if _is_madd_rule(rule) and isinstance(heard, int):
        allowed = [expected] if isinstance(expected, int) else expected
        if allowed:
            nearest = min(allowed, key=lambda count: abs(count - heard))
            difference = abs(nearest - heard)
            if heard == 0 or (difference >= 2 and (heard * 2 <= nearest or heard >= nearest * 2)):
                return 5
            return 9 if difference >= 2 else 10
    if rule == "qalqalah" and at_stop:
        return 6
    if rule == "ghunnah":
        return 7
    if rule in _CONNECTED_RULES and (rule != "ikhfa" or heard == 0):
        return 8
    if rule in {"ikhfa", "idgham_ghunnah"}:
        return 9
    return 10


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


@lru_cache(maxsize=256)
def _tagged_expected(imam_mod, words: tuple[str, ...]):
    ref = _cached_expected(imam_mod, words)
    # quran-transcript 0.7 stores these rules on phonetic spans. The bundled
    # imam reads older per-letter tags, so carry over the missing units.
    script = imam_mod.quran_phonetizer(" ".join(words), imam_mod.default_moshaf(), remove_spaces=True)
    tags = getattr(script.mappings, "ph_to_taj_rule_metas", ())
    for spans in tags:
        for tag in spans:
            start, end = tag.pivot
            if not (0 <= start < end <= len(ref.phonemes)):
                continue
            name = tag.rule_type.name
            sounds = ref.phonemes[start:end]
            if name == "QALQALAH" and "ڇ" in sounds:
                start += sounds.index("ڇ")
                unit = imam_mod.Unit(start, start + 1, "qalqalah", 0, char="ڇ")
            elif name in _MADD_TAGS:
                rule = _MADD_TAGS[name]
                char = next((c for c in sounds if c in imam_mod.LONG), None)
                if char is None and name != "LEEN_MADD":
                    continue
                char = char or sounds[0]
                start += sounds.index(char)
                end = start + len(ref.phonemes[start:end]) - len(ref.phonemes[start:end].lstrip(char))
                unit = imam_mod.Unit(
                    start, end, "madd", 0, golden=end - start + (name == "LEEN_MADD"),
                    allowed=imam_mod.MADD[rule][0], rule=rule, char=char,
                )
            else:
                continue
            for index, (start, end) in enumerate(ref.spans):
                if start <= unit.s < end:
                    unit.word = index
                    if unit not in ref.units:
                        ref.units.append(unit)
                    break
    ref.units.sort(key=lambda unit: unit.s)
    return ref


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
        diagnostics: dict | None = None,
        retry_target: int | None = None,
    ) -> list[SpokenWord] | None:
        """Align a live audio buffer against expected_words (with optional context_before words).

        Searching start index 0..context_before lets AudioBuffer retain ~1s of
        already-committed context without chopping words mid-phoneme. Returns
        timestamped SpokenWord items, or None if the audio diverges too far.
        """
        if not expected_words:
            return None
        heard, probs, times = self.hear(audio)
        if diagnostics is not None:
            diagnostics.update(heard_phonemes=heard, phoneme_scores=probs, phoneme_times=times)
        if not heard:
            return []
        window = tuple(expected_words[:14])
        max_start = max(0, min(context_before, len(window) - 1))
        # Find the contiguous subspan (s, k) that best explains what was heard.
        spans = [
            (s, k, _cached_expected(self._imam, window[s:k]).phonemes)
            for s in range(max_start + 1)
            for k in range(s + 1, min(len(window), s + 10) + 1)
            if retry_target is None or not final or s <= retry_target < k
        ]
        if not spans:
            return None
        best_s, best_k, expected = min(
            spans, key=lambda span: (Levenshtein.distance(span[2], heard), span[0] - span[1], span[0]),
        )
        norm_dist = Levenshtein.distance(expected, heard) / max(len(expected), len(heard), 1)
        if difficulty <= 2 and norm_dist > 0.45:
            # Length and gemination can account for many raw edits. Retry the
            # alignment on the letter sequence while still grading each word.
            heard_letters = _qps_consonants(heard)
            best_s, best_k, expected = min(
                spans, key=lambda span: (
                    Levenshtein.distance(_qps_consonants(span[2]), heard_letters),
                    Levenshtein.distance(span[2], heard), span[0] - span[1], span[0],
                ),
            )
            expected_letters = _qps_consonants(expected)
            if Levenshtein.distance(expected_letters, heard_letters) / max(
                    len(expected_letters), len(heard_letters), 1) <= 0.25:
                norm_dist = Levenshtein.distance(expected, heard) / max(len(expected), len(heard), 1)
                if diagnostics is not None:
                    diagnostics["alignment"] = "length_insensitive"
            else:
                best_s = best_k = 0
        span_words = window[best_s:best_k]
        if diagnostics is not None:
            diagnostics.update(expected_phonemes=expected, aligned_words=list(span_words),
                               normalized_distance=norm_dist)
        if not span_words or (difficulty > 2 and norm_dist > 0.45):
            return None
        ref = _tagged_expected(self._imam, span_words)
        policy = ctc_difficulty_policy(difficulty)
        verdicts = self._imam.listen(
            ref, heard, heard_probs=probs, min_prob=0.30, min_prob_jali=0.0,
            langs=("en",), heard_times=times,
        )
        boundaries = self._imam._boundaries(ref.phonemes, heard)
        duration = len(audio) / 16000.0
        result: list[SpokenWord] = []
        lexical_positions: list[tuple[int, int]] = []
        verified_positions: set[int] = set()
        for idx, word_text in enumerate(span_words):
            a, z = ref.spans[idx]
            ha, hz = boundaries[a], boundaries[z]
            t_start = min(duration, max(0.0, float(times[min(ha, len(times) - 1)])))
            t_end = min(duration, max(t_start + 0.05, float(times[min(hz, len(times) - 1)])))
            w_probs = probs[ha:hz]
            mean_p = float(sum(w_probs) / len(w_probs)) if w_probs else 0.5
            min_p = float(min(w_probs)) if w_probs else mean_p
            verdict = verdicts[idx]
            notes = verdict["notes"]
            jali = [n for n in notes if n["severity"] == "jali"]

            # Omitted word: do not emit so LiveRecitation/GuidedRecitation flags it skipped once anchored.
            if any(n["rule"] == "word" for n in jali):
                continue

            exp_qps = ref.phonemes[a:z]
            heard_qps = _lexical_heard_qps(ref, verdicts, boundaries, heard, idx)
            if policy.level == 1:
                onset = exp_qps.removeprefix("ءَ")
                if len(onset) >= 2 and onset[0] == onset[1] and onset[0] in _GENTLE_ONSET_ECHO:
                    heard_qps = _GENTLE_ONSET_ECHO[onset[0]].sub(r"\1" + onset[:2], heard_qps, count=1)
            at_stop = verdict.get("stop", False) or idx == len(span_words) - 1
            final_vowel_echo = _FINAL_VOWEL_ECHO.search(heard_qps) if at_stop else None
            if final_vowel_echo:
                short_ending = heard_qps[:final_vowel_echo.start() + 1]
                if _qps_consonants(short_ending) == _qps_consonants(exp_qps):
                    heard_qps = short_ending
                else:
                    final_vowel_echo = None
            vowel_errors, other_core_errors = _core_mismatch_errors(
                exp_qps, heard_qps, self._imam.strip_len,
            )

            # Unfinished word right at the trailing edge of a non-final streaming buffer:
            # wait for the speaker to finish the word before judging it.
            trailing_partial = (not final) and (idx == len(span_words) - 1) and (hz >= len(heard) - 1)
            exp_clean = _qps_consonants(exp_qps)
            got_clean = _qps_consonants(heard_qps)
            if exp_clean != got_clean or other_core_errors:
                got_arabic = _arabic_for_guided(word_text, exp_qps, heard_qps) or "؟"
                if got_arabic != _word_key(word_text):
                    if trailing_partial:
                        continue
                    lexical_positions.append((idx, len(result)))
                    result.append(SpokenWord(
                        got_arabic, t_start, t_end,
                        reliable=mean_p >= policy.error_reliable_prob,
                        borderline=0.20 <= mean_p < policy.error_reliable_prob,
                        pronunciation_evidence=False,
                        probability=mean_p,
                        aligned_reference=word_text,
                    ))
                    continue

            jali_vowels = [_note_to_error(n, exp_qps) for n in jali if n["rule"] == "vowel"]
            vowels = vowel_errors or jali_vowels
            rule_notes = [
                note for note in notes
                if (note["severity"] == "khafi" or note["rule"] == "shadda"
                    or _is_madd_rule(note["rule"]))
                and policy.level >= _pronunciation_note_level(note, at_stop=at_stop)
            ]
            errors = other_core_errors + [_note_to_error(n, exp_qps) for n in rule_notes]
            if final_vowel_echo and policy.level >= 5:
                errors.append({"letter": _qps_consonants(exp_qps)[-1:],
                               "expected_vowel": "madd_added:short ending",
                               "heard_vowel": final_vowel_echo[0][0]})
            if policy.allowed_vowel_slips is not None and len(vowels) > policy.allowed_vowel_slips:
                errors += vowels
            if errors:
                if trailing_partial:
                    continue
                result.append(SpokenWord(
                    word_text, t_start, t_end,
                    reliable=mean_p >= (0.55 if rule_notes else policy.error_reliable_prob),
                    pronunciation_evidence=True,
                    tajweed_errors=tuple(errors),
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
            if is_reliable:
                verified_positions.add(idx)
        if policy.level <= 2:
            for position, index in lexical_positions:
                if position - 1 in verified_positions or position + 1 in verified_positions:
                    result[index] = replace(result[index], aligned_context=True)
        return result
