"""Bounded 1-10 transcript tolerances for guided recitation."""
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import StrEnum

VOWEL_LETTERS = "اوي"
MIN_DIFFICULTY = 1
MAX_DIFFICULTY = 10
DEFAULT_DIFFICULTY = 5


class RecognitionVariant(StrEnum):
    VOWEL = "vowel"
    VOWEL_ECHO = "vowel_echo"
    SOUND = "sound"
    WEAK_AYN = "weak_ayn"
    CONTEXTUAL_SOUND = "contextual_sound"
    ECHO = "echo"
    DOUBLE_VOWEL_ECHO = "double_vowel_echo"
    EDGE_OR_SHORT_ECHO = "edge_or_short_echo"
    OTHER_ECHO = "other_echo"
    FUZZY = "fuzzy"


# Only these substitutions are candidates. The tracker still needs timed
# contextual evidence and rejects a candidate that is another Quran word.
_SOUND_PAIRS = {frozenset(pair) for pair in ("صس", "ضظ", "طت", "ذز", "ثت", "قك", "حه")}
_EXTENDED_SOUND_PAIRS = _SOUND_PAIRS | {
    frozenset(pair) for pair in ("ضد", "ذد", "ظز", "غخ", "ةه", "شس")
}
_SPELLING_PAIRS = {frozenset(pair) for pair in ("ىي", "ؤو", "ئي")}
_GENTLE_SOUND_PAIRS = _EXTENDED_SOUND_PAIRS | {
    frozenset(pair) for pair in ("ضز", "ضذ")
}


@dataclass(frozen=True)
class DifficultyProfile:
    """Monotonic per-level scoring parameters from 1 (most forgiving) to 10 (strictest)."""

    level: int
    allow_soft_match: bool
    allow_borderline_exact: bool
    single_anchor_unique_exact: bool
    allow_isolated_unique_ayah_exact: bool
    allow_borderline_variant: bool
    allow_borderline_single_anchor: bool
    allow_echo: bool
    allow_edge_echo: bool
    allow_other_echo: bool
    allow_extended_sounds: bool
    allow_sound_variation: bool
    min_sound_length: int
    fuzzy_ratio: float | None
    allow_short_vowel_split: bool
    allow_handoff: bool
    split_both_weak: bool
    single_anchor_join: bool
    single_anchor_split: bool
    immediate_retry: bool
    allow_variation_retry: bool
    min_borderline_prob: float
    max_adjacent_gap: float
    min_word_duration: float


@dataclass(frozen=True)
class CTCDifficultyPolicy:
    """Per-level phonetic verification thresholds for the Tajweed CTC verifier (1..10)."""

    level: int
    reliable_prob: float
    borderline_prob: float
    error_reliable_prob: float
    allowed_vowel_slips: int | None
    require_min_phoneme_prob: float


def normalize_difficulty(value: int) -> int:
    """Validate an integer difficulty level in 1..10."""
    if isinstance(value, bool) or not isinstance(value, int) or not MIN_DIFFICULTY <= value <= MAX_DIFFICULTY:
        raise ValueError(f"Difficulty must be an integer between {MIN_DIFFICULTY} and {MAX_DIFFICULTY}.")
    return value


_BORDERLINE_PROBS = {
    1: 0.40, 2: 0.43, 3: 0.46, 4: 0.49, 5: 0.52,
    6: 0.56, 7: 0.60, 8: 0.64, 9: 0.68, 10: 1.0,
}
_ADJACENT_GAPS = {
    1: 2.00, 2: 1.85, 3: 1.70, 4: 1.55, 5: 1.40,
    6: 1.25, 7: 1.10, 8: 1.00, 9: 0.90, 10: 0.80,
}
_WORD_DURATIONS = {
    1: 0.05, 2: 0.05, 3: 0.06, 4: 0.06, 5: 0.07,
    6: 0.08, 7: 0.08, 8: 0.09, 9: 0.10, 10: 0.10,
}


def ctc_difficulty_policy(level: int = DEFAULT_DIFFICULTY) -> CTCDifficultyPolicy:
    """Build monotonic per-level phonetic tolerances interpolated from old 4..10."""
    lvl = normalize_difficulty(level)
    reliable_prob = round(0.50 + 0.30 * (lvl - 1) / 9, 2)
    borderline_prob = reliable_prob if lvl == MAX_DIFFICULTY else round(0.30 + 0.30 * (lvl - 1) / 8, 2)
    return CTCDifficultyPolicy(
        level=lvl,
        reliable_prob=reliable_prob,
        borderline_prob=borderline_prob,
        error_reliable_prob=0.38,
        allowed_vowel_slips=None if lvl <= 2 else int(lvl == 3),
        require_min_phoneme_prob=0.35 if lvl >= 8 else (0.25 if lvl >= 6 else 0.0),
    )


def difficulty_profile(level: int = DEFAULT_DIFFICULTY) -> DifficultyProfile:
    """Build the monotonic tolerance profile for 1..10 (old 4 as baseline 1, 10 as max)."""
    lvl = normalize_difficulty(level)
    return DifficultyProfile(
        level=lvl,
        allow_soft_match=lvl <= 9,
        allow_borderline_exact=lvl <= 9,
        single_anchor_unique_exact=lvl <= 3,
        allow_isolated_unique_ayah_exact=lvl <= 1,
        allow_borderline_variant=lvl <= 3,
        allow_borderline_single_anchor=False,
        allow_echo=lvl <= 3,
        allow_edge_echo=lvl <= 2,
        allow_other_echo=False,
        allow_extended_sounds=lvl <= 2,
        allow_sound_variation=lvl <= 6,
        min_sound_length=3 if lvl <= 3 else 4,
        fuzzy_ratio=None,
        allow_short_vowel_split=lvl <= 1,
        allow_handoff=lvl <= 2,
        split_both_weak=lvl <= 1,
        single_anchor_join=lvl <= 3,
        single_anchor_split=lvl <= 1,
        immediate_retry=lvl <= 3,
        allow_variation_retry=lvl <= 8,
        min_borderline_prob=_BORDERLINE_PROBS[lvl],
        max_adjacent_gap=_ADJACENT_GAPS[lvl],
        min_word_duration=_WORD_DURATIONS[lvl],
    )


def recognition_variant(
    expected: str,
    heard: str,
    *,
    short_split: bool = False,
    extended_sounds: bool = False,
    weak_ayn: bool = False,
    gentle_level: int | None = None,
    fuzzy_ratio: float | None = None,
) -> RecognitionVariant | None:
    """Classify a sound, vowel, repeated letter, or bounded fuzzy near-match."""
    if expected == heard or not all("ء" <= c <= "ي" for c in expected + heard):
        return None
    copies = len(heard) - len(expected)
    i = next((idx for idx, (a, b) in enumerate(zip(expected, heard)) if a != b),
             min(len(expected), len(heard)))
    if weak_ayn and len(expected) >= 4 and 0 < i < len(expected) - 1 and expected[i] == "ع":
        if heard[i:] == expected[i + 1:] or heard[i:] == "ا" + expected[i + 1:]:
            return RecognitionVariant.WEAK_AYN
    sound_pairs = _EXTENDED_SOUND_PAIRS if extended_sounds else _SOUND_PAIRS
    if copies == 0 and len(expected) >= 3 and expected[i + 1:] == heard[i + 1:]:
        pair = frozenset((expected[i], heard[i]))
        if pair in sound_pairs:
            return RecognitionVariant.SOUND
        if pair in _SPELLING_PAIRS:
            return RecognitionVariant.VOWEL
    if gentle_level in (1, 2):
        ref_stem, heard_stem = expected, heard
        if expected.startswith("ال") and len(expected) >= 5:
            ref_stem = expected[2:]
            heard_stem = heard.removeprefix("ال")
        if (len(heard_stem) == len(ref_stem) + 1
                and heard_stem[-1] in VOWEL_LETTERS and ref_stem[-1] not in VOWEL_LETTERS):
            heard_stem = heard_stem[:-1]
        if len(ref_stem) == len(heard_stem) and len(ref_stem) >= 3:
            changes = [frozenset((a, b)) for a, b in zip(ref_stem, heard_stem) if a != b]
            limit = 2 if gentle_level == 1 and len(ref_stem) >= 4 else 1
            if 0 < len(changes) <= limit and all(change in _GENTLE_SOUND_PAIRS for change in changes):
                return RecognitionVariant.CONTEXTUAL_SOUND
    if (len(expected) >= 2 and copies in (1, 2) and i >= 1
            and heard[i:i + copies] == expected[i - 1] * copies
            and heard[i + copies:] == expected[i:]):
        internal = len(expected) >= 5 and 2 <= i < len(expected)
        if i >= 2 and expected[i - 2] == heard[i]:
            return RecognitionVariant.OTHER_ECHO
        if copies == 2:
            if internal and heard[i] in VOWEL_LETTERS:
                return RecognitionVariant.DOUBLE_VOWEL_ECHO
            return RecognitionVariant.OTHER_ECHO
        if not internal:
            return RecognitionVariant.EDGE_OR_SHORT_ECHO
        return RecognitionVariant.VOWEL_ECHO if heard[i] in VOWEL_LETTERS else RecognitionVariant.ECHO
    # An internal long-vowel spelling can appear or disappear in the decoder.
    # Keep all consonants and the first/last letters, including any particles.
    if abs(copies) == 1 and len(expected) >= (3 if short_split else 4):
        longer, shorter = (heard, expected) if copies > 0 else (expected, heard)
        if 0 < i < len(longer) - 1 and longer[i] in VOWEL_LETTERS and longer[i + 1:] == shorter[i:]:
            return RecognitionVariant.VOWEL
    if fuzzy_ratio is not None and len(expected) >= 3 and len(heard) >= 3:
        first_pair = frozenset((expected[0], heard[0]))
        if expected[0] == heard[0] or first_pair in sound_pairs:
            ratio = SequenceMatcher(None, expected, heard).ratio()
            if ratio >= fuzzy_ratio:
                return RecognitionVariant.FUZZY
    return None
