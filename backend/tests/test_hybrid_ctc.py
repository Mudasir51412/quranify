from types import SimpleNamespace
import numpy as np

from app.ai.guided import GuidedRecitation
from app.routers.live import _expected_window, transcribe_voiced_window
from app.services.hybrid_transcriber import HybridTranscriber
from app.services.tajweed_ctc import _qps_to_arabic, _soft_phonetic_similarity
from app.services.transcriber import SpokenWord


def test_hybrid_transcriber_prefers_ctc_when_aligned_and_falls_back_to_whisper():
    class FakeWhisper:
        device = "cpu"

        def __init__(self):
            self.calls = []

        def prepare_stream(self):
            return "cpu"

        def warmup(self):
            return "cpu"

        def speech_bounds(self, audio):
            return 0.0, len(audio) / 16000.0

        def has_speech(self, audio):
            return True

        def transcribe(self, audio):
            return "قُلْ"

        def transcribe_words(self, audio, *, apply_vad=None):
            self.calls.append((len(audio), apply_vad))
            return [SpokenWord("كِتَابٌ", 0.05, 0.35, reliable=True)]

    class FakeCTC:
        def __init__(self, output):
            self.output = output
            self.calls = []

        def prepare(self):
            return "cpu"

        def warmup(self):
            return "cpu"

        def align_guided_words(self, audio, expected_words, *, context_before=0, difficulty=5, final=False):
            self.calls.append((len(audio), list(expected_words), context_before, difficulty, final))
            return self.output

    expected_words = ["قُلْ", "هُوَ"]
    ctc_hit = [SpokenWord("قُلْ", 0.05, 0.30, reliable=True)]
    whisper = FakeWhisper()
    ctc = FakeCTC(ctc_hit)
    hybrid = HybridTranscriber(whisper, ctc)

    words, used_ctc = hybrid.transcribe_guided_words(
        np.zeros(8000, dtype=np.float32),
        expected_words,
        context_before=0,
        final=False,
    )
    assert used_ctc is True
    assert words == ctc_hit
    assert whisper.calls == []

    # When CTC diverges (returns None), Hybrid falls back to Whisper on the buffer.
    ctc.output = None
    words, used_ctc = hybrid.transcribe_guided_words(
        np.zeros(16000, dtype=np.float32),
        expected_words,
        context_before=1,
        final=True,
        apply_vad=False,
    )
    assert used_ctc is False
    assert [w.text for w in words] == ["كِتَابٌ"]
    assert whisper.calls == [(16000, False)]


def test_transcribe_voiced_window_includes_context_before_for_ctc_anchor_alignment():
    tracker = GuidedRecitation({1: "قُلْ هُوَ ٱللَّهُ أَحَدٌ"})
    tracker.accept(["قُلْ", "هُوَ"])
    expected, context_before = _expected_window(tracker)
    assert expected == ["قُلْ", "هُوَ", "ٱللَّهُ", "أَحَدٌ"]
    assert context_before == 2

    seen = {}

    class FakeHybrid:
        def transcribe_guided_words(self, audio, expected_words, *, context_before=0, difficulty=5, final=False, apply_vad=None):
            seen["len"] = len(audio)
            seen["expected"] = expected_words
            seen["context_before"] = context_before
            seen["difficulty"] = difficulty
            return [SpokenWord("ٱللَّهُ", 1.6, 1.9, reliable=True)], True

    audio = np.zeros(16000 * 3, dtype=np.float32)
    words = transcribe_voiced_window(
        FakeHybrid(),
        audio,
        offset=0.5,
        voice_end=3.5,
        vad_checked=True,
        tracker=tracker,
        stable_end=1.5,
        final=False,
    )
    assert seen["len"] == 48000
    assert seen["context_before"] == 2
    assert seen["expected"] == ["قُلْ", "هُوَ", "ٱللَّهُ", "أَحَدٌ"]
    assert len(words) == 1
    assert words[0].start == 2.1


def test_qps_to_arabic_and_soft_similarity_handle_non_native_pronunciation():
    assert _qps_to_arabic("لمَغدُۥۥبِۦ") == "لمغدوبي"
    assert _soft_phonetic_similarity("ٱلمَغضُۥۥبِ", "لمَغدُۥۥبِۦ", difficulty=1) >= 0.70
    assert _soft_phonetic_similarity("ٱلمَغضُۥۥبِ", "كِتَاابُن", difficulty=1) < 0.45


def test_guided_ayah_and_continuous_gates_and_natural_retry():
    # Ayah gate finishes the full ayah before blocking, and self-correction inline clears it.
    ayah_gated = GuidedRecitation({1: "إِيَّاكَ نَعْبُدُ وَإِيَّاكَ نَسْتَعِينُ", 2: "ٱهْدِنَا ٱلصِّرَٰطَ"},
                                gate_mode="ayah", difficulty=1)
    ayah_gated.accept(["كتاب", "نعبد"])
    assert ayah_gated.mistakes[0]["type"] == "incorrect"
    assert not ayah_gated.segment_done  # Does not freeze mid-ayah.
    assert ayah_gated.cursor == 2  # "نعبد" was consumed right after "كتاب"!
    ayah_gated.accept(["إياك", "وإياك", "نستعين"])
    assert ayah_gated.mistakes[0]["corrected"] is True
    assert ayah_gated.active_ayah == 2

    # Continuous gate never blocks across ayahs.
    cont = GuidedRecitation({1: "إِيَّاكَ نَعْبُدُ", 2: "ٱهْدِنَا ٱلصِّرَٰطَ"},
                          gate_mode="continuous", difficulty=1)
    cont.accept(["كتاب", "نعبد", "اهدنا", "الصراط"], final=True)
    assert cont.completed
    assert not cont.blocked
    assert cont.mistakes[0]["type"] == "incorrect"

    # Single-word retry accepts natural same-ayah continuation and isolated stem at level 1.
    word_gated = GuidedRecitation({1: "إِيَّاكَ نَعْبُدُ ٱلْمَغْضُوبِ"}, difficulty=1)
    word_gated.accept(["كتاب", "نعبد", "المغضوب"])
    word_gated.begin_segment(ayah=1, word_index=0)
    word_gated.accept(["إياك", "نعبد"], final=True)
    assert word_gated.retry_result == "correct"
    assert word_gated.mistakes[0]["corrected"] is True

    word_gated2 = GuidedRecitation({1: "غَيْرِ ٱلْمَغْضُوبِ عَلَيْهِمْ"}, difficulty=1)
    word_gated2.accept(["غير", "كتاب", "عليهم"])
    word_gated2.begin_segment(ayah=1, word_index=1)
    word_gated2.accept([SpokenWord("مغدوب", 0.0, 0.4)], final=True)
    assert word_gated2.retry_result == "correct"
    assert word_gated2.mistakes[1]["corrected"] is True


def test_expected_window_during_retry_includes_preceding_ayah_context():
    tracker = GuidedRecitation({1: "قُلْ هُوَ ٱللَّهُ أَحَدٌ", 2: "ٱللَّهُ ٱلصَّمَدُ"})
    tracker.accept([SpokenWord("قُلْ", 0.0, 0.2), SpokenWord("هُوَ", 0.25, 0.45),
                    SpokenWord("ٱللَّهُ", 0.5, 0.7), SpokenWord("كُلْ", 0.75, 1.0)], final=True)
    assert tracker.mistakes[3]["type"] == "incorrect"
    tracker.begin_segment(ayah=1, word_index=3)
    expected, context_before = _expected_window(tracker)
    assert expected == ["قُلْ", "هُوَ", "ٱللَّهُ", "أَحَدٌ"]
    assert context_before == 3


def _fake_ctc_with_heard(heard_phonemes: str, probs: list[float]):
    from pathlib import Path
    from app.services.tajweed_ctc import TajweedCTCVerifier

    model_dir = Path(__file__).resolve().parents[2] / "models" / "tajweed-v2-onnx"
    ctc = TajweedCTCVerifier(str(model_dir))
    ctc.prepare()
    times = [i * 0.06 for i in range(len(heard_phonemes) + 1)]
    ctc.hear = lambda _audio: (heard_phonemes, probs, times)
    return ctc


def test_ctc_never_marks_low_prob_wrong_consonant_or_onset_vowel_green():
    import pytest
    from pathlib import Path

    if not (Path(__file__).resolve().parents[2] / "models" / "tajweed-v2-onnx" / ".ready").is_file():
        pytest.skip("CTC model not present")

    # 1. Wrong consonant "يَتُن" vs "يَكُن" with prob=0.55 (< 0.70 old min_prob_jali)
    expected = ["وَلَمْ", "يَتُن", "لَّهُۥ", "كُفُوًا"]
    # Real audio phonemes for "وَلَمْ يَكُن لَّهُۥ كُفُوًا" (waqf on final word)
    heard = "وَلَميَكُللَهُۥۥكُفُوَا"
    # Word 1 ("يَكُ" at indices 4..8) has prob=0.55; surrounding anchors have 0.90.
    probs = [0.90 if not (4 <= i < 8) else 0.55 for i in range(len(heard))]
    ctc = _fake_ctc_with_heard(heard, probs)
    for lvl in (1, 5, 10):
        words = ctc.align_guided_words(np.zeros(16000, dtype=np.float32), expected, difficulty=lvl, final=True)
        g = GuidedRecitation({1: " ".join(expected)}, difficulty=lvl)
        g.accept(words, final=True)
        assert g.mistakes[1]["type"] == "incorrect", (lvl, g.states, g.mistakes)

    # 2. Onset vowel error ("قِلْ" vs "قُلْ"): RED (harakat) at all levels 1..10
    expected_v = ["قِلْ", "هُوَ", "ٱللَّهُ", "أَحَدٌ"]
    heard_v = "قُلهُوَللَااهُءَحَدڇ"
    ctc_v = _fake_ctc_with_heard(heard_v, [0.90] * len(heard_v))
    for lvl in (1, 3, 5, 10):
        words = ctc_v.align_guided_words(np.zeros(16000, dtype=np.float32), expected_v, difficulty=lvl, final=True)
        g = GuidedRecitation({1: " ".join(expected_v)}, difficulty=lvl)
        g.accept(words, final=True)
        assert g.mistakes[0] == {
            "ayah": 1, "word_index": 0, "word": "قِلْ",
            "type": "incorrect", "reason": "harakat", "corrected": False,
            "pronunciation_evidence": True,
            "harakat_errors": [{"letter": "ق", "expected_vowel": "kasra", "heard_vowel": "damma"}],
        }, (lvl, g.mistakes)

    # 3. Wrong consonant in 7-letter word ("نَسْتَغِينُ" vs "نَسْتَعِينُ"): RED at all levels 1..10
    expected_l = ["إِيَّاكَ", "نَعْبُدُ", "وَإِيَّاكَ", "نَسْتَغِينُ"]
    heard_l = "ءِييَااكَنَعبُدُوَءِييَااكَنَستَعِۦۦۦۦن"
    ctc_l = _fake_ctc_with_heard(heard_l, [0.90] * len(heard_l))
    for lvl in (1, 5, 10):
        words = ctc_l.align_guided_words(np.zeros(16000 * 3, dtype=np.float32), expected_l, difficulty=lvl, final=True)
        g = GuidedRecitation({1: " ".join(expected_l)}, difficulty=lvl)
        g.accept(words, final=True)
        assert g.mistakes[3]["type"] == "incorrect", (lvl, g.states, g.mistakes)


def test_ctc_confidence_graduation_and_harakat_retry():
    import pytest
    from pathlib import Path

    if not (Path(__file__).resolve().parents[2] / "models" / "tajweed-v2-onnx" / ".ready").is_file():
        pytest.skip("CTC model not present")

    expected = ["قُلْ", "هُوَ", "ٱللَّهُ", "أَحَدٌ"]
    heard = "قُلهُوَللَااهُءَحَدڇ"
    # Moderate confidence (0.50): reliable at lvl 1, borderline at lvl 5, unconfirmed at lvl 10
    ctc_mid = _fake_ctc_with_heard(heard, [0.50] * len(heard))
    w_lvl1 = ctc_mid.align_guided_words(np.zeros(16000 * 2, dtype=np.float32), expected, difficulty=1, final=True)
    assert all(w.reliable for w in w_lvl1)
    w_lvl5 = ctc_mid.align_guided_words(np.zeros(16000 * 2, dtype=np.float32), expected, difficulty=5, final=True)
    assert all(w.borderline and not w.reliable for w in w_lvl5)
    w_lvl10 = ctc_mid.align_guided_words(np.zeros(16000 * 2, dtype=np.float32), expected, difficulty=10, final=True)
    assert all(not w.reliable and not w.borderline for w in w_lvl10)

    # Harakat mistake + retry: failed retry stays incorrect, clean CTC retry corrects it
    fatiha = ["إِيَّاكَ", "نَعْبُدُ", "وَإِيَّاكَ", "نَسْتَعِينُ"]
    ctc_err = _fake_ctc_with_heard("ءِييَااكَنَعبِدُوَءِييَااكَنَستَعِۦۦۦۦن", [0.92] * 39)
    bad_words = ctc_err.align_guided_words(np.zeros(16000 * 3, dtype=np.float32), fatiha, difficulty=5, final=True)
    g = GuidedRecitation({1: " ".join(fatiha)}, difficulty=5)
    g.accept(bad_words, final=True)
    assert g.mistakes[1]["reason"] == "harakat"
    assert g.blocked

    g.begin_segment(ayah=1, word_index=1)
    ctc_retry_bad = _fake_ctc_with_heard("نَعبِدڇ", [0.92] * 6)
    still_bad = ctc_retry_bad.align_guided_words(np.zeros(16000, dtype=np.float32), ["نَعْبُدُ"], difficulty=5, final=True)
    g.accept(still_bad, final=True)
    assert g.retry_result == "incorrect"
    assert not g.mistakes[1]["corrected"]

    g.begin_segment(ayah=1, word_index=1)
    ctc_ok = _fake_ctc_with_heard("نَعبُدڇ", [0.92] * 6)
    good_word = ctc_ok.align_guided_words(np.zeros(16000, dtype=np.float32), ["نَعْبُدُ"], difficulty=5, final=True)
    g.accept(good_word, final=True)
    assert g.retry_result == "correct"
    assert g.mistakes[1]["corrected"] is True
