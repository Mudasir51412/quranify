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


def normalize_difficulty(value: int) -> int:
    """Validate an integer difficulty level in 1..10."""
    if isinstance(value, bool) or not isinstance(value, int) or not MIN_DIFFICULTY <= value <= MAX_DIFFICULTY:
        raise ValueError(f"Difficulty must be an integer between {MIN_DIFFICULTY} and {MAX_DIFFICULTY}.")
    return value


def difficulty_profile(level: int = DEFAULT_DIFFICULTY) -> DifficultyProfile:
    """Build the monotonic tolerance profile for a 1..10 difficulty level."""
    lvl = normalize_difficulty(level)
    if lvl <= 2:
        min_prob, gap = 0.30, 3.0
    elif lvl <= 4:
        min_prob, gap = 0.38, 2.2
    elif lvl <= 6:
        min_prob, gap = 0.45, 1.6
    elif lvl <= 9:
        min_prob, gap = 0.50, 1.2
    else:
        min_prob, gap = 1.0, 1.2

    fuzzy_ratio = {1: 0.62, 2: 0.68, 3: 0.74}.get(lvl)
    return DifficultyProfile(
        level=lvl,
        allow_soft_match=lvl <= 9,
        allow_borderline_exact=lvl <= 9,
        single_anchor_unique_exact=lvl <= 5,
        allow_isolated_unique_ayah_exact=lvl <= 4,
        allow_borderline_variant=lvl <= 5,
        allow_borderline_single_anchor=lvl <= 3,
        allow_echo=lvl <= 5,
        allow_edge_echo=lvl <= 4,
        allow_other_echo=lvl <= 2,
        allow_extended_sounds=lvl <= 4,
        min_sound_length=3 if lvl <= 5 else 4,
        fuzzy_ratio=fuzzy_ratio,
        allow_short_vowel_split=lvl <= 4,
        allow_handoff=lvl <= 4,
        split_both_weak=lvl <= 4,
        single_anchor_join=lvl <= 5,
        single_anchor_split=lvl <= 4,
        immediate_retry=lvl <= 5,
        allow_variation_retry=lvl <= 8,
        min_borderline_prob=min_prob,
        max_adjacent_gap=gap,
        min_word_duration=0.05 if lvl <= 4 else 0.08,
    )


def recognition_variant(
    expected: str,
    heard: str,
    *,
    short_split: bool = False,
    extended_sounds: bool = False,
    fuzzy_ratio: float | None = None,
) -> RecognitionVariant | None:
    """Classify a sound, vowel, repeated letter, or bounded fuzzy near-match."""
    if expected == heard or not all("ء" <= c <= "ي" for c in expected + heard):
        return None
    copies = len(heard) - len(expected)
    i = next((idx for idx, (a, b) in enumerate(zip(expected, heard)) if a != b),
             min(len(expected), len(heard)))
    sound_pairs = _EXTENDED_SOUND_PAIRS if extended_sounds else _SOUND_PAIRS
    if copies == 0 and len(expected) >= 3 and expected[i + 1:] == heard[i + 1:]:
        pair = frozenset((expected[i], heard[i]))
        if pair in sound_pairs:
            return RecognitionVariant.SOUND
        if pair in _SPELLING_PAIRS:
            return RecognitionVariant.VOWEL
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
