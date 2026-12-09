"""Ayah-scoped live recognition and explicitly selected word retries."""
from dataclasses import dataclass, replace
from typing import Callable

from .harakat import compare_word_harakat
from .live import LiveRecitation, _OPENING, _extra_repeated_letters, _joined_negation, _word_key
from .recitation_difficulty import (
    DEFAULT_DIFFICULTY,
    RecognitionVariant,
    difficulty_profile,
    normalize_difficulty,
    recognition_variant,
)
from ..services.transcriber import SpokenWord


@dataclass(frozen=True)
class _Variation:
    index: int
    key: str
    anchored: bool
    segment: int
    end: float


class GuidedRecitation(LiveRecitation):
    def __init__(self, window: dict[int, str], *,
                 difficulty: int = DEFAULT_DIFFICULTY,
                 vocabulary: set[str] | None = None,
                 gate_mode: str = "word",
                 trace_event: Callable[..., None] | None = None):
        super().__init__(window)
        if gate_mode not in {"word", "ayah", "continuous"}:
            raise ValueError("Unknown gate mode")
        self.gate_mode = gate_mode
        self.active_ayah = self.words[0].ayah
        self.ayah_start = 0
        self.retry_index: int | None = None
        self.retry_result: str | None = None
        self.completed = False
        self.preceding_word: SpokenWord | None = None
        self.earlier_word: SpokenWord | None = None
        self.word_positions: dict[str, list[int]] = {}
        for i, word in enumerate(self.words):
            self.word_positions.setdefault(word.normalized, []).append(i)
        self.difficulty = normalize_difficulty(difficulty)
        self.profile = difficulty_profile(self.difficulty)
        self.vocabulary = (self.word_positions.keys() if vocabulary is None
                           else vocabulary.union(self.word_positions))
        self.repeat_index: int | None = None
        self._segment = 0
        self._variation: _Variation | None = None
        self._target_variation: tuple[int, str] | None = None
        self._trace_event = trace_event

    @property
    def ayah_end(self) -> int:
        return self.ayah_ends[self.active_ayah]

    @property
    def blocked(self) -> bool:
        if self.gate_mode == "continuous":
            return False
        if self.gate_mode == "ayah" and self.cursor < self.ayah_end:
            return False
        return any(not self.mistakes[i]["corrected"]
                   for i in range(self.ayah_start, self.cursor) if i in self.mistakes)

    @property
    def segment_done(self) -> bool:
        return self.completed or self.retry_result is not None or (
            self.blocked and self.retry_index is None)

    def begin_segment(self, *, ayah: int | None = None, word_index: int | None = None,
                      replay_ayah: bool = False):
        if ayah is not None and ayah != self.active_ayah:
            raise ValueError("This ayah is no longer active.")
        if word_index is not None:
            index = next((i for i in range(self.ayah_start, self.ayah_end)
                          if self.words[i].index == word_index), None)
            if not (index is not None and index in self.mistakes
                    and not self.mistakes[index]["corrected"]):
                raise ValueError("Choose a flagged word in the current ayah.")
            self.retry_index = index
        if replay_ayah and self.blocked:
            raise ValueError("Retry the flagged words first.")
        # A fresh window lets the user reread without losing verified words.
        self.retry_result = None
        self.repeat_index = None
        self._segment += 1
        self.end_segment()

    def end_segment(self):
        self.pending.clear()
        self.preceding_word = None
        self.earlier_word = None

    def _advance_ayah(self):
        if self.cursor != self.ayah_end or self.blocked:
            return
        if self.cursor == len(self.words):
            self.completed = True
            self.pending.clear()
            return
        self.active_ayah = self.words[self.cursor].ayah
        self.ayah_start = self.cursor
        self.preceding_word = None
        self.earlier_word = None

    def _retry(self, final: bool):
        ayah_len = self.ayah_end - self.ayah_start
        # Wait for a breath/explicit pause so a following phrase cannot
        # accidentally satisfy the selected target, while allowing the reciter
        # to read preceding words (or the whole ayah) up to the target.
        if not final and len(self.pending) <= max(3, ayah_len + 2):
            return
        if not self.pending:
            if self._trace_event is not None:
                target = self.words[self.retry_index]
                self._trace_event("retry_waiting_for_speech", ayah=target.ayah,
                                  word_index=target.index, expected_word=target.text)
            return
        index = self.retry_index
        expected = self.words[index].normalized
        steps = self._align_retry_phrase(index)
        if self.difficulty <= 2 and steps is None:
            steps = self._align_gentle_retry(index, expected)
        target_step = next((s for s in steps if s[0] == index), None) if steps else None
        if target_step is not None:
            _, p_start, p_end, kind = target_step
            target_tokens = self.pending[p_start:p_end]
            heard = target_tokens[0]
            key = _word_key("".join(w.text for w in target_tokens))
            target_only = len(steps) == 1
            allow_pause = (index + 1 == self.ayah_end) or (p_end == len(self.pending))
        else:
            p_start, p_end, kind = 0, len(self.pending), None
            target_tokens = self.pending
            heard = self.pending[0]
            key = _word_key("".join(w.text for w in self.pending))
            target_only = True
            allow_pause = True
        pausal = index + 1 == self.ayah_end and expected.endswith("ة") and key == expected[:-1] + "ه"
        # Isolated single-word retries frequently drop silent hamzat-wasl prefixes (ٱل / ا).
        isolated_stem = (
            target_only
            and len(target_tokens) == 1
            and self.profile.allow_borderline_variant
            and expected.startswith("ال")
            and len(expected) >= 5
            and (
                key == expected[2:]
                or key == expected[1:]
                or self._variant(expected[2:], key) is not None
                or self._variant(expected[1:], key) is not None
            )
        )
        variant = self._variant(expected, key) if len(target_tokens) == 1 else None
        weak_exact = (len(target_tokens) == 1 and key == expected and heard.borderline)
        uncertain_pronunciation = key == expected and self._uncertain_pronunciation(heard)
        split = (self.profile.allow_soft_match and key == expected
                 and self._split_evidence(target_tokens))
        retry_again = self.profile.allow_soft_match and bool(
            (variant and self.profile.allow_variation_retry) or weak_exact or split
        )
        matched_retry = isolated_stem and self._supported(heard) and (
            heard.reliable or (self.profile.allow_borderline_exact and self._supported_borderline(heard))
        )
        gentle_context = (
            self.difficulty <= 2 and target_step is not None and kind == "soft"
            and not target_only and variant in (
                RecognitionVariant.SOUND, RecognitionVariant.WEAK_AYN, RecognitionVariant.CONTEXTUAL_SOUND,
            )
            and heard.reliable
            and (heard.probability or 0.0) >= 0.8
            and _word_key(heard.aligned_reference or "") == expected
        )
        if (not matched_retry and retry_again and self.mistakes[index]["reason"] != "harakat"
                and self._retry_supported(target_tokens, heard, expected, variant, weak_exact, split,
                                          gentle_context=gentle_context)):
            observation = (index, key)
            matched_retry = self.profile.immediate_retry or self._target_variation == observation
            self._target_variation = None if matched_retry else observation
        elif not matched_retry:
            self._target_variation = None
        exact_target = (
            (target_step is not None and kind in ("exact", "pausal", "exact_split", "joined"))
            or (len(target_tokens) <= 3 and (key == expected or pausal)
                and all(w.reliable for w in target_tokens))
        )
        if (matched_retry or exact_target) and not uncertain_pronunciation:
            if len(target_tokens) != 1 or pausal or matched_retry or kind == "joined":
                heard = replace(heard, text=expected, reliable=True,
                                pronunciation_evidence=False, tajweed_errors=(),
                                verified_pronunciation=False)
            if heard.tajweed_errors:
                if self.mistakes[index]["reason"] == "harakat":
                    self.mistakes[index]["harakat_errors"] = [dict(e) for e in heard.tajweed_errors]
            else:
                errors = compare_word_harakat(
                    self.words[index].text, heard.text, allow_pause=allow_pause)[0] if heard.pronunciation_evidence else []
                if not errors:
                    self._match(index, heard)
        self.retry_result = ("correct" if self.mistakes[index]["corrected"]
                             else "repeat" if retry_again or uncertain_pronunciation else "incorrect")
        if self._trace_event is not None:
            self._trace_event(
                "retry_evaluated", ayah=self.words[index].ayah, word_index=self.words[index].index,
                expected_word=self.words[index].text, heard_key=key,
                heard_phrase=[word.text for word in self.pending], aligned_steps=steps,
                exact_target=exact_target, accepted_variant=matched_retry,
                supported_word=heard.reliable, stable_word=heard.stable,
                uncertain_pronunciation=uncertain_pronunciation,
                previously_flagged_for=self.mistakes[index]["reason"],
                verified_pronunciation=heard.verified_pronunciation,
                pronunciation_errors=heard.tajweed_errors, result=self.retry_result,
            )
        if self.mistakes[index]["corrected"] and steps:
            for abs_w, ps, pe, step_kind in steps:
                if abs_w < self.cursor or abs_w != self.cursor:
                    continue
                if step_kind not in ("exact", "pausal", "exact_split", "joined"):
                    break
                tok = self.pending[ps]
                if step_kind != "exact":
                    tok = replace(tok, text=self.words[abs_w].text, reliable=True, pronunciation_evidence=False)
                self._record_match(tok, self.pending[pe - 1])
                if self.states.get(abs_w) != "matched":
                    break
        self.retry_index = None
        self.pending.clear()
        self._advance_ayah()

    def _align_gentle_retry(self, index: int, expected: str) -> list[tuple[int, int, int, str]] | None:
        """Rescue a unique target when unrelated neighboring tokens failed."""
        if sum(self.ayah_start <= i < self.ayah_end for i in self.word_positions[expected]) != 1:
            return None
        verified = [
            pos for pos, word in enumerate(self.pending)
            if word.reliable and word.verified_pronunciation and _word_key(word.text) == expected
        ]
        if len(verified) == 1:
            pos = verified[0]
            return [(index, pos, pos + 1, "exact")]
        if verified:
            return None

        contextual = []
        for pos, word in enumerate(self.pending):
            if (not word.reliable or not word.aligned_context or (word.probability or 0.0) < 0.8
                    or _word_key(word.aligned_reference or "") != expected
                    or self._variant(expected, _word_key(word.text)) != RecognitionVariant.CONTEXTUAL_SOUND):
                continue
            for delta in (-1, 1):
                neighbor_index, neighbor_pos = index + delta, pos + delta
                if not (self.ayah_start <= neighbor_index < self.ayah_end and 0 <= neighbor_pos < len(self.pending)):
                    continue
                neighbor = self.pending[neighbor_pos]
                left, right = (neighbor, word) if delta < 0 else (word, neighbor)
                if (neighbor.reliable and neighbor.verified_pronunciation and self._adjacent(left, right)
                        and _word_key(neighbor.text) == self.words[neighbor_index].normalized):
                    contextual.append(sorted([
                        (index, pos, pos + 1, "soft"),
                        (neighbor_index, neighbor_pos, neighbor_pos + 1, "exact"),
                    ]))
                    break
        return contextual[0] if len(contextual) == 1 else None

    def _align_retry_phrase(self, index: int) -> list[tuple[int, int, int, str]] | None:
        ayah_len = self.ayah_end - self.ayah_start
        target_rel = index - self.ayah_start
        total = len(self.pending)

        def match_span(require_target: bool, max_skips: int) -> list[tuple[int, int, int, str]] | None:
            memo: dict[tuple[int, int, int], list[tuple[int, int, int, str]] | None] = {}

            def solve(pos_p: int, pos_w: int, skips: int) -> list[tuple[int, int, int, str]] | None:
                state = (pos_p, pos_w, skips)
                if state in memo:
                    return memo[state]
                if pos_p == total:
                    res = [] if (not require_target or pos_w > target_rel) else None
                    memo[state] = res
                    return res
                if pos_w >= ayah_len:
                    memo[state] = None
                    return None
                abs_w = self.ayah_start + pos_w
                exp = self.words[abs_w].normalized
                is_target = pos_w == target_rel
                already_matched = pos_w < target_rel and self.states.get(abs_w) == "matched"
                p = self.pending[pos_p]
                k = _word_key(p.text)
                pausal_ok = abs_w + 1 == self.ayah_end and exp.endswith("ة") and k == exp[:-1] + "ه"
                ctx_ok = p.reliable or (already_matched and p.borderline)

                # 1. Single-token match
                kind: str | None = None
                if is_target:
                    if pausal_ok and p.reliable:
                        kind = "pausal"
                    elif k == exp and p.reliable:
                        kind = "exact"
                    elif k == exp and p.borderline and self.profile.allow_soft_match:
                        kind = "weak_exact"
                    elif self.profile.allow_soft_match and self._variant(exp, k) is not None:
                        kind = "soft"
                else:
                    if (k == exp or pausal_ok) and ctx_ok:
                        kind = "pausal" if pausal_ok else "exact"
                    elif already_matched and p.reliable and self._variant(exp, k) is not None:
                        kind = "soft"
                if kind is not None:
                    tail = solve(pos_p + 1, pos_w + 1, skips)
                    if tail is not None:
                        res = [(abs_w, pos_p, pos_p + 1, kind), *tail]
                        memo[state] = res
                        return res

                # 2. Split word across 2 or 3 tokens
                for n in (2, 3):
                    if pos_p + n > total:
                        break
                    pieces = self.pending[pos_p:pos_p + n]
                    if _word_key("".join(w.text for w in pieces)) != exp:
                        continue
                    split_kind: str | None = None
                    if all(w.reliable for w in pieces):
                        split_kind = "exact_split"
                    elif is_target and self.profile.allow_soft_match and self._split_evidence(pieces):
                        split_kind = "soft_split"
                    elif already_matched and (all(w.reliable or w.borderline for w in pieces)
                                              or self._split_evidence(pieces)):
                        split_kind = "exact_split"
                    if split_kind is not None:
                        tail = solve(pos_p + n, pos_w + 1, skips)
                        if tail is not None:
                            res = [(abs_w, pos_p, pos_p + n, split_kind), *tail]
                            memo[state] = res
                            return res

                # 3. Joined negation (e.g. "ولا الضالين" -> "وللضالين")
                if pos_w + 1 < ayah_len and p.reliable:
                    joined = _joined_negation(exp, self.words[abs_w + 1].normalized)
                    if joined and k == joined:
                        tail = solve(pos_p + 1, pos_w + 2, skips)
                        if tail is not None:
                            res = [
                                (abs_w, pos_p, pos_p + 1, "joined"),
                                (abs_w + 1, pos_p, pos_p + 1, "joined"),
                                *tail,
                            ]
                            memo[state] = res
                            return res

                # 4. Elided already-matched prefix word (not immediately before target)
                if pos_p > 0 and skips < max_skips and already_matched and pos_w != target_rel - 1:
                    tail = solve(pos_p, pos_w + 1, skips + 1)
                    if tail is not None:
                        memo[state] = tail
                        return tail

                memo[state] = None
                return None

            start_limit = target_rel if require_target else ayah_len - 1
            for start_rel in range(start_limit, -1, -1):
                matched = solve(0, start_rel, 0)
                if matched is not None:
                    return matched
            return None

        contiguous = match_span(require_target=True, max_skips=0)
        if contiguous is not None:
            return contiguous
        if match_span(require_target=False, max_skips=0) is not None:
            return None
        return match_span(require_target=True, max_skips=1)

    def _retry_supported(self, tokens, heard, expected, variant, weak_exact, split, *, gentle_context: bool) -> bool:
        if weak_exact:
            return self.profile.allow_borderline_exact and self._supported_borderline(heard)
        if split:
            return self.profile.split_both_weak or sum(not w.reliable for w in tokens) == 1
        if variant in (RecognitionVariant.WEAK_AYN, RecognitionVariant.CONTEXTUAL_SOUND):
            return gentle_context
        if (not self.profile.allow_variation_retry
                or not self._supported(replace(heard, stable=True) if gentle_context else heard)
                or not (heard.reliable or (self.profile.allow_borderline_single_anchor and self._supported_borderline(heard)))
                or len(expected) < self.profile.min_sound_length):
            return False
        return variant is not None and self._allows_variation(variant)

    def accept(self, texts: list[str | SpokenWord], *, final: bool = False):
        if self.segment_done:
            return
        incoming = [SpokenWord(w, 0, 0) if isinstance(w, str) else w for w in texts]
        new_words = [w for w in incoming if _word_key(w.text)]
        self.pending.extend(new_words)
        self.transcript.extend(w.text for w in new_words)
        if self.retry_index is not None:
            self._retry(final)
            return
        while self.pending and not self.segment_done:
            heard = self.pending[0]
            key = _word_key(heard.text)
            expected = self.words[self.cursor].normalized
            if self.cursor == 0 and expected != _OPENING[0] and key == _OPENING[0]:
                prefix = tuple(_word_key(w.text) for w in self.pending[:len(_OPENING)])
                if prefix == _OPENING:
                    del self.pending[:len(_OPENING)]
                    continue
                if prefix == _OPENING[:len(prefix)]:
                    if final:
                        self.pending.clear()
                    break
            size = next((n for n in range(1, min(3, len(self.pending)) + 1)
                         if _word_key("".join(w.text for w in self.pending[:n])) == expected
                         and all(w.reliable for w in self.pending[:n])), None)
            if key == expected and self._uncertain_pronunciation(heard):
                self._record_match(heard, heard)
                return
            pausal = (final or self.cursor + 1 == self.ayah_end or
                      (len(self.pending) > 1 and self.pending[1].start - heard.end >= 0.3))
            if (size is None and heard.reliable and pausal and expected.endswith("ة")
                    and key == expected[:-1] + "ه"):
                size = 1
                heard = replace(heard, pronunciation_evidence=False)
            # A decoder can join a particle already verified with its noun.
            if (size is None and heard.reliable and self.cursor > self.ayah_start
                    and self.states.get(self.cursor - 1) == "matched"
                    and key == _joined_negation(self.words[self.cursor - 1].normalized, expected)):
                size = 1
                heard = replace(heard, text=expected, pronunciation_evidence=False)
            if size is not None:
                if (size == 1 and self.profile.allow_soft_match
                        and self._shared_next_opening()):
                    if len(self.pending) == 1 and not final:
                        break
                    if self._next_opening_size(0) == 2:
                        self._request_repeat()
                        self.pending.clear()
                        break
                if size > 1:
                    heard = replace(heard, text=expected, pronunciation_evidence=False)
                anchor = self.pending[size - 1]
                del self.pending[:size]
                self._record_match(heard, anchor)
                continue
            borderline_expected = (self.profile.allow_borderline_exact
                                   and key == expected and heard.borderline)
            if self.gate_mode != "word" and heard.reliable:
                search_start = 0 if self.gate_mode == "continuous" else self.ayah_start
                fixable = [
                    i for i in range(search_start, self.cursor)
                    if (i in self.uncertain or (i in self.mistakes and not self.mistakes[i]["corrected"]))
                    and self.words[i].normalized == key
                ]
                if fixable:
                    self._match(fixable[-1], heard)
                    self.pending.pop(0)
                    continue
            if not borderline_expected and any(w.normalized == key for w in self.words[self.ayah_start:self.cursor]):
                if heard.reliable and self.words[self.cursor - 1].normalized == key:
                    self.preceding_word = heard
                self.pending.pop(0)
                continue
            following = self.pending[1] if len(self.pending) > 1 else None
            if following and _word_key(following.text) == expected:
                self.pending.pop(0)
                continue
            if self.profile.allow_soft_match:
                soft = self._soft_match(heard, key, expected, final)
                if soft is not None:
                    consumed, targets = soft
                    if not consumed:
                        break
                    anchor = self.pending[consumed - 1]
                    del self.pending[:consumed]
                    for _ in range(targets):
                        self._record_match(replace(heard, text=self.words[self.cursor].text,
                                                   reliable=True, pronunciation_evidence=False), anchor)
                    continue
            at_end = self.cursor + 1 == self.ayah_end
            prev_cursor = self.cursor
            flagged = (self._flag_final_error(heard, key, expected, final) if at_end
                       else self._flag_local_error(heard, key, expected, following))
            if flagged:
                self.repeat_index = None
                self._variation = None
                if self.gate_mode == "word":
                    # The anchor verifies the position of the error. User audio
                    # collected after that error belongs to the old segment.
                    self.pending.clear()
                    return
                # In ayah/continuous flow, consume only a substituted word and keep
                # trailing anchor words so recitation continues uninterrupted.
                if (self.cursor == prev_cursor + 1
                        and self.mistakes.get(prev_cursor, {}).get("type") == "incorrect"):
                    self.pending.pop(0)
                self._advance_ayah()
                continue
            if (following and self.cursor + 1 < self.ayah_end
                    and _word_key(following.text) == self.words[self.cursor + 1].normalized):
                # The audio at the expected position was inconclusive.
                # Dropping it alone would relabel the same event as a miss.
                del self.pending[:2]
                self._request_repeat()
                continue
            if final or len(self.pending) > 3:
                # Unclear speech leaves the same expected word available.
                self._request_repeat()
                self.pending.pop(0)
                continue
            break

    @staticmethod
    def _uncertain_pronunciation(heard: SpokenWord) -> bool:
        return bool(heard.tajweed_errors) and not (heard.stable and heard.reliable)

    def _record_match(self, heard: SpokenWord, anchor: SpokenWord):
        if self.states.get(self.cursor) != "matched":
            if self._uncertain_pronunciation(heard):
                self.repeat_index = self.cursor
                self.pending.clear()
                return
            self._match(self.cursor, heard)
        self.earlier_word = self.preceding_word
        self.preceding_word = anchor
        self.repeat_index = None
        self._variation = None
        self.cursor += 1
        self._advance_ayah()

    def _request_repeat(self):
        if self.profile.allow_soft_match:
            self.repeat_index = self.cursor

    def _variant(self, expected: str, key: str) -> RecognitionVariant | None:
        if not self.profile.allow_soft_match or key in self.vocabulary:
            return None
        return recognition_variant(
            expected,
            key,
            extended_sounds=self.profile.allow_extended_sounds,
            weak_ayn=self.difficulty <= 2,
            gentle_level=self.difficulty,
            fuzzy_ratio=self.profile.fuzzy_ratio,
        )

    def _soft_match(self, heard, key, expected, final) -> tuple[int, int] | None:
        # Return (raw tokens consumed, reference words verified). A zero count
        # keeps the cursor in place while awaiting speech or a fresh reading.
        variant = self._variant(expected, key)
        if key == expected and heard.borderline:
            if self._recognize_borderline_exact(heard):
                return 1, 1
            if self._supported_borderline(heard) and self._awaiting_anchor(heard, final, handoff=True):
                return 0, 0
            self._request_repeat()
            return None
        if self.cursor + 1 < len(self.words):
            next_word = self.words[self.cursor + 1].normalized
            if key == expected + next_word and key not in self.vocabulary:
                return self._consider_join(heard, final)
        if self.profile.allow_short_vowel_split and self._is_short_vowel_split(expected):
            right_edge = self.pending[1]
            combined = replace(heard, end=right_edge.end)
            before, after = self._neighbors(combined, size=2)
            if before and after:
                return 2, 1
            if before and self._awaiting_anchor(combined, final, size=2):
                return 0, 0
            return self._repeat_candidate(final)
        if key and len(key) < len(expected) and expected.startswith(key):
            split = self._consider_split(heard, expected, final)
            if split is not None:
                return split
        if variant is None:
            return None
        if self._recognize_variation(heard, key, variant, final):
            return 1, 1
        if (self._supported(heard) and self._allows_variation(variant)
                and self._awaiting_anchor(heard, final,
                                          handoff=self.profile.allow_handoff or variant == RecognitionVariant.SOUND)):
            return 0, 0
        return self._repeat_candidate(final)

    def _is_short_vowel_split(self, expected: str) -> bool:
        # The live decoder can produce e.g. ولا + م for ولم. Preserve all
        # consonants and require the second token to be an attached fragment,
        # never strip a vowel from the same valid word when spoken on its own.
        if len(expected) != 3 or len(self.pending) < 2:
            return False
        left, right = self.pending[:2]
        tail = _word_key(right.text)
        if (not left.reliable or not self._supported(left)
                or len(tail) != 1 or tail in self.vocabulary or not (right.reliable or right.borderline)
                or not self._supported(right, minimum=0.04) or right.end - right.start > 0.16
                or not -0.02 <= right.start - left.end <= 0.08):
            return False
        joined = _word_key(left.text) + tail
        return (len(joined) == len(expected) + 1 and joined not in self.vocabulary
                and recognition_variant(expected, joined, short_split=True) == RecognitionVariant.VOWEL)

    def _repeat_candidate(self, final: bool) -> tuple[int, int]:
        self._request_repeat()
        if final or len(self.pending) > 1:
            self.pending.clear()
        return 0, 0

    def _consider_join(self, heard: SpokenWord, final: bool) -> tuple[int, int]:
        crossing = self.cursor + 1 == self.ayah_end
        if not (self._supported(heard, minimum=0.14) and heard.reliable):
            return self._repeat_candidate(final)
        before, after = self._neighbors(heard, targets=2, handoff=crossing)
        if crossing:
            # Both sides of the join must be tied to real, distinct speech.
            # A complete earlier ayah cannot be reconstructed from future audio.
            enough = before and after and (self.profile.single_anchor_join or before + after >= 3)
        else:
            enough = before + after >= (1 if self.profile.single_anchor_join else 2)
            if enough and before + after == 1:
                enough = self._unique_span(self.cursor - before, 3)
        if enough:
            return 1, 2
        if self._awaiting_anchor(heard, final, targets=2, handoff=crossing):
            return 0, 0
        return self._repeat_candidate(final)

    def _consider_split(self, heard: SpokenWord, expected: str, final: bool) -> tuple[int, int] | None:
        if len(self.pending) == 1:
            if not final and self._supported(heard, minimum=0.04) and (heard.reliable or heard.borderline):
                return 0, 0
            return None
        pieces = self.pending[:2]
        if _word_key("".join(w.text for w in pieces)) != expected:
            return None
        if not self._split_evidence(pieces):
            return self._repeat_candidate(final)
        right_edge = pieces[-1]
        combined = replace(heard, end=right_edge.end)
        before, after = self._neighbors(combined, size=2, handoff=self.profile.allow_handoff)
        weak_pieces = sum(not word.reliable for word in pieces)
        enough = (before + after >= 2 and (self.profile.split_both_weak or weak_pieces == 1))
        if self.profile.single_anchor_split and weak_pieces == 1 and before + after == 1:
            enough = self._unique_span(self.cursor - before, 2)
        if enough:
            return 2, 1
        if self._awaiting_anchor(combined, final, size=2, handoff=self.profile.allow_handoff):
            return 0, 0
        return self._repeat_candidate(final)

    def _split_evidence(self, pieces: list[SpokenWord]) -> bool:
        if (len(pieces) != 2 or all(w.reliable for w in pieces)
                or any(not self._supported(w, minimum=0.04) or not (w.reliable or w.borderline)
                       for w in pieces)
                or all(_word_key(w.text) in self.vocabulary for w in pieces)):
            return False
        left, right = pieces
        return self._adjacent(left, right) and right.start - left.end <= 0.18

    def _supported(self, heard: SpokenWord, *, minimum: float | None = None) -> bool:
        floor = self.profile.min_word_duration if minimum is None else minimum
        return heard.stable and not heard.pronunciation_evidence and heard.end - heard.start >= floor

    def _supported_borderline(self, heard: SpokenWord) -> bool:
        return (heard.borderline
                and (heard.probability is None or heard.probability >= self.profile.min_borderline_prob)
                and self._supported(heard))

    def _anchor(self, heard: SpokenWord | None, index: int, end: int) -> bool:
        return (heard is not None and self.ayah_start <= index < end
                and heard.reliable and heard.stable
                and _word_key(heard.text) == self.words[index].normalized)

    def _adjacent(self, left: SpokenWord, right: SpokenWord) -> bool:
        return left.end < right.end and -0.12 <= right.start - left.end <= self.profile.max_adjacent_gap

    def _anchor_extent(self, targets: int, handoff: bool) -> int:
        end = self.ayah_end
        if not handoff or end == len(self.words) or self.cursor + targets < end:
            return end
        next_end = self.ayah_ends[self.words[end].ayah]
        if targets == 1 and any(end <= i < next_end for i in self.word_positions[self.words[self.cursor].normalized]):
            return end
        return next_end

    def _neighbors(self, heard: SpokenWord, *, size: int = 1, targets: int = 1,
                   handoff: bool = False) -> tuple[int, int]:
        before, after = 0, 0
        end = self._anchor_extent(targets, handoff)
        left = self.preceding_word
        if self._anchor(left, self.cursor - 1, end) and self._adjacent(left, heard):
            before = 1
            earlier = self.earlier_word
            if self._anchor(earlier, self.cursor - 2, end) and self._adjacent(earlier, left):
                before = 2
        right = heard
        for offset, word in enumerate(self.pending[size:size + 2], start=targets):
            if not self._anchor(word, self.cursor + offset, end) or not self._adjacent(right, word):
                break
            after += 1
            right = word
        return before, after

    def _awaiting_anchor(self, heard: SpokenWord, final: bool, *, size: int = 1,
                         targets: int = 1, handoff: bool = False) -> bool:
        right = len(self.pending) - size
        if final or right >= 2 or self.cursor + targets + right >= self._anchor_extent(targets, handoff):
            return False
        _, after = self._neighbors(heard, size=size, targets=targets, handoff=handoff)
        return after == right

    def _unique_span(self, start: int, size: int) -> bool:
        keys = tuple(w.normalized for w in self.words[start:start + size])
        return not any(pos != start and keys == tuple(w.normalized for w in self.words[pos:pos + size])
                       for pos in self.word_positions[keys[0]])

    def _recognize_borderline_exact(self, heard: SpokenWord) -> bool:
        if not self.profile.allow_borderline_exact or not self._supported_borderline(heard):
            return False
        # A shared word opening the next ayah cannot establish that the old
        # ayah's last word was read.
        if (self.cursor + 1 == self.ayah_end < len(self.words)
                and self.words[self.ayah_end].normalized == self.words[self.cursor].normalized):
            return False
        before, after = self._neighbors(heard)
        if before + after >= 2:
            return True
        if self.profile.single_anchor_unique_exact and before + after == 1 and self._unique_span(self.cursor - before, 2):
            return True
        if self.cursor + 1 != self.ayah_end:
            return False
        before, after = self._neighbors(heard, handoff=True)
        # Without a verified prefix, even two anchors are usable only for a
        # unique one-word ayah at gentle levels. Future audio by itself earns no credit.
        if (self.profile.allow_isolated_unique_ayah_exact and after == 2
                and len(self.word_positions[self.words[self.cursor].normalized]) == 1):
            return True
        return bool(before and after and (self.profile.single_anchor_unique_exact or after == 2))

    def _allows_variation(self, variant: RecognitionVariant) -> bool:
        if not self.profile.allow_variation_retry:
            return False
        if variant in (RecognitionVariant.VOWEL, RecognitionVariant.VOWEL_ECHO):
            return True
        if variant in (RecognitionVariant.WEAK_AYN, RecognitionVariant.CONTEXTUAL_SOUND):
            return self.difficulty <= 2
        if variant == RecognitionVariant.SOUND:
            return self.profile.allow_sound_variation
        if variant in (RecognitionVariant.ECHO, RecognitionVariant.DOUBLE_VOWEL_ECHO):
            return self.profile.allow_echo
        if variant == RecognitionVariant.EDGE_OR_SHORT_ECHO:
            return self.profile.allow_edge_echo
        if variant == RecognitionVariant.OTHER_ECHO:
            return self.profile.allow_other_echo
        if variant == RecognitionVariant.FUZZY:
            return self.profile.fuzzy_ratio is not None
        return False

    def _recognize_variation(self, heard: SpokenWord, key: str, variant: RecognitionVariant,
                             final: bool) -> bool:
        if variant in (RecognitionVariant.WEAK_AYN, RecognitionVariant.CONTEXTUAL_SOUND):
            return (heard.reliable and heard.aligned_context and (heard.probability or 0.0) >= 0.8
                    and self._supported(replace(heard, stable=True) if final else heard)
                    and _word_key(heard.aligned_reference or "") == self.words[self.cursor].normalized)
        if not (self._supported(heard) and self._allows_variation(variant)):
            return False
        before, after = self._neighbors(heard, handoff=self.profile.allow_handoff)
        both_sides = bool(before and after)
        if not heard.reliable:
            allowed_borderline = (
                RecognitionVariant.SOUND, RecognitionVariant.VOWEL, RecognitionVariant.VOWEL_ECHO,
            ) + ((RecognitionVariant.ECHO, RecognitionVariant.EDGE_OR_SHORT_ECHO, RecognitionVariant.FUZZY)
                 if self.profile.allow_borderline_single_anchor else ())
            if not (self.profile.allow_borderline_variant and self._supported_borderline(heard)
                    and variant in allowed_borderline):
                return False
            left, right = self._neighbors(heard)
            if left and right:
                return True
            return bool(self.profile.allow_borderline_single_anchor and before + after >= 1
                        and self._unique_span(self.cursor - before, 2))
        if (self.profile.allow_echo
                and (variant != RecognitionVariant.DOUBLE_VOWEL_ECHO or self.profile.allow_borderline_single_anchor)
                and (before + after >= 2 or (
                    self.profile.single_anchor_join and before + after == 1
                    and self._unique_span(self.cursor - before, 2)
                ))):
            return True
        if variant == RecognitionVariant.SOUND and not self.profile.allow_echo:
            if len(self.words[self.cursor].normalized) < self.profile.min_sound_length:
                return False
            if both_sides:
                return True
            left, right = self._neighbors(heard, handoff=True)
            if left and right and left + right >= 3:
                return True
        elif both_sides or (variant in (RecognitionVariant.VOWEL, RecognitionVariant.VOWEL_ECHO)
                            and before + after >= 2):
            return True
        previous = self._variation
        if previous is not None and (previous.index, previous.key) == (self.cursor, key):
            if previous.segment == self._segment and heard.start < previous.end + 0.05:
                return False
            if before or after or previous.anchored:
                return True
        if final or after:
            self._variation = _Variation(self.cursor, key, bool(before or after), self._segment, heard.end)
        return False

    def _next_opening_size(self, offset: int) -> int:
        if self.ayah_end == len(self.words):
            return 0
        start = self.ayah_end
        next_end = self.ayah_ends[self.words[start].ayah]
        size = min(2, next_end - start)
        spoken = self.pending[offset:offset + size]
        if len(spoken) == size and all(
            w.reliable and w.stable and _word_key(w.text) == self.words[start + i].normalized
            for i, w in enumerate(spoken)
        ):
            return size
        return 0

    def _shared_next_opening(self) -> bool:
        end = self.ayah_end
        if end + 1 >= len(self.words) or self.words[end].ayah != self.words[end + 1].ayah:
            return False
        return (self.words[self.cursor].normalized == self.words[end].normalized
                and (self.cursor + 1 == end
                     or self.words[self.cursor + 1].normalized != self.words[end + 1].normalized))

    def _flag_final_error(self, heard: SpokenWord, key: str, expected: str, final: bool) -> bool:
        if key == expected or not (heard.reliable and heard.stable):
            return False
        has_prefix = self.cursor > self.ayah_start
        if has_prefix and self._next_opening_size(0) == 2:
            if self.repeat_index == self.cursor:
                return False
            self._mistake(self.cursor, "skipped")
        else:
            if key in self.word_positions or _extra_repeated_letters(key, expected):
                return False
            prefix = self.preceding_word
            continued = (final and len(self.pending) == 1 and prefix is not None
                         and heard.end - heard.start >= 0.08
                         and -0.12 <= heard.start - prefix.end <= 1.2)
            opening = self._next_opening_size(1)
            anchored = ((opening == 2 or (opening == 1 and has_prefix))
                        and self.pending[1].start >= heard.end - 0.12)
            if not (continued or anchored):
                return False
            self._mistake(self.cursor, "incorrect")
        self.cursor += 1
        return True

    def _flag_local_error(self, heard, key, expected, following) -> bool:
        if key == expected or not (heard.reliable and heard.stable):
            return False
        limit = min(self.ayah_end, self.cursor + 4)
        target = next((i for i in range(self.cursor + 1, limit)
                       if self.words[i].normalized == key), None)
        # An omission requires context already established in this ayah or
        # two adjacent words belonging to this ayah, never the next ayah.
        paired = (target is not None and target + 1 < self.ayah_end and following
                  and following.reliable and following.stable
                  and _word_key(following.text) == self.words[target + 1].normalized)
        if target is not None and (self.cursor > self.ayah_start or paired):
            if self.repeat_index == self.cursor:
                return False
            self._advance_to(target, omission=True)
            return True
        if (not following or not (following.reliable and following.stable)
                or self.cursor + 1 >= self.ayah_end
                or _word_key(following.text) != self.words[self.cursor + 1].normalized):
            return False
        if _extra_repeated_letters(key, expected):
            return False
        overlap = min(heard.end, following.end) - max(heard.start, following.start)
        joined = _joined_negation(expected, self.words[self.cursor + 1].normalized)
        if overlap > 0.12 or (joined and key.startswith(joined[:len(expected) + 1])):
            return False
        self._mistake(self.cursor, "incorrect")
        self.cursor += 1
        return True

    def snapshot(self) -> dict:
        review = super().snapshot()
        required = [i for i in range(self.ayah_start, self.cursor)
                    if i in self.mistakes and not self.mistakes[i]["corrected"]]
        index = self.retry_index if self.retry_index is not None else (
            required[0] if required else min(self.cursor, self.ayah_end - 1))
        review.update(
            current_ayah=self.active_ayah,
            current_word=self.words[index].index,
            completed=self.completed,
            scored_words=len(self.states),
            needs_retry=bool(required),
            retry_word=(self.words[self.retry_index].index if self.retry_index is not None else None),
            retry_result=self.retry_result,
            repeat_word=(self.words[self.repeat_index].index if self.repeat_index is not None else None),
        )
        return review
