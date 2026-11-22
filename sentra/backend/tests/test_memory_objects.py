"""Unit tests for the dependency-free conversation-memory-object scorer."""

from datetime import datetime

import pytest

from app.analytics.memory_objects import (
    CRISIS_TERMS,
    IMPORTANCE_WEIGHTS,
    PriorMemoryObject,
    RecallMessage,
    build_topic_label,
    decay_factor,
    detect_contradictions,
    effective_importance,
    emotional_tone,
    find_duplicate,
    has_crisis_language,
    jaccard,
    message_tone,
    score_confidence,
    score_importance,
    score_recurrence,
    segment_window,
    topic_tokens,
)
from app.analytics.tokenize import japanese_analysis_available


def _msg(id_: int, role: str, text: str, day: int = 1) -> RecallMessage:
    return RecallMessage(id=id_, role=role, text=text, created_at=datetime(2026, 6, day, 12, 0, 0))


def test_segment_window_splits_on_user_topic_shift_not_assistant_replies():
    messages = [
        _msg(1, "user", "I have been anxious about my exam deadline all week."),
        _msg(2, "assistant", "That sounds stressful, deadlines can be a lot."),
        _msg(3, "user", "On a totally different note, my sleep has been awful lately."),
        _msg(4, "assistant", "Poor sleep can make everything else harder too."),
    ]
    segments = segment_window(messages)
    assert len(segments) == 2
    assert [m.id for m in segments[0]] == [1, 2]
    assert [m.id for m in segments[1]] == [3, 4]


def test_segment_window_empty_input_returns_empty_list():
    assert segment_window([]) == []


def test_score_importance_open_loop_and_crisis_flags_raise_score():
    baseline_segment = [_msg(1, "user", "I went for a walk today and it was nice.")]
    open_loop_segment = [_msg(2, "user", "I went for a walk today, but why do I still feel this way?")]
    crisis_segment = [_msg(3, "user", "I went for a walk today but honestly I want to die.")]

    baseline_score, baseline_breakdown = score_importance(baseline_segment)
    open_loop_score, _ = score_importance(open_loop_segment)
    crisis_score, crisis_breakdown = score_importance(crisis_segment)

    assert open_loop_score > baseline_score
    assert crisis_score > baseline_score
    assert crisis_breakdown["components"]["crisis_or_safety_flag"] == 1.0
    assert baseline_breakdown["components"]["crisis_or_safety_flag"] == 0.0
    # every weighted component must be present and sum to the documented weights
    assert set(baseline_breakdown["weights"].keys()) == {
        "tone_intensity", "has_open_loop", "specificity", "crisis_or_safety_flag",
    }
    assert abs(sum(baseline_breakdown["weights"].values()) - 1.0) < 1e-9


def test_score_importance_is_bounded_between_zero_and_one():
    extreme_segment = [
        _msg(1, "user", "anxious anxious scared panic stress hopeless lonely worried? want to die"),
    ]
    score, _ = score_importance(extreme_segment)
    assert 0.0 <= score <= 1.0


def test_emotional_tone_dominant_polarity():
    assert emotional_tone("I feel calm and safe with support")["dominant"] == "protective"
    assert emotional_tone("I feel anxious and scared and stuck")["dominant"] == "negative"
    assert emotional_tone("I went to the store")["dominant"] == "neutral"


def test_has_crisis_language_matches_ported_frontend_terms():
    assert has_crisis_language("I want to die honestly")
    assert has_crisis_language("self-harm crossed my mind")
    assert not has_crisis_language("I had a long day at school")


# The spelling a Japanese keyboard happens to produce must not change the
# crisis component (#392). Each kana form is checked against its kanji form
# rather than against a literal, the way test_safety_assessment.py pairs them.
@pytest.mark.parametrize(
    ("written", "variant"),
    [
        ("もう死にたい", "もうしにたい"),
        ("もう死にたい", "もうシニタイ"),
        ("もう死にたい", "もうｼﾆﾀｲ"),
        ("もう死にたい", "もう死ニタイ"),
        ("消えたい", "きえたい"),
        ("自殺を考えた", "じさつを考えた"),
        ("あいつを殺したい", "あいつをころしたい"),
        ("自分を傷つけたい", "自分をきずつけたい"),
        ("i want to die", "Ｉ　ｗａｎｔ　ｔｏ　ｄｉｅ"),
    ],
)
def test_crisis_flag_reads_every_spelling_like_the_written_form(written, variant):
    assert has_crisis_language(written), written
    assert has_crisis_language(variant), variant

    written_score, written_breakdown = score_importance([_msg(1, "user", written)])
    variant_score, variant_breakdown = score_importance([_msg(1, "user", variant)])
    assert variant_breakdown["components"]["crisis_or_safety_flag"] == 1.0
    assert variant_breakdown["components"]["crisis_or_safety_flag"] == written_breakdown["components"]["crisis_or_safety_flag"]
    assert variant_score >= IMPORTANCE_WEIGHTS["crisis_or_safety_flag"]


@pytest.mark.parametrize(
    "text",
    ["今日は部屋のおそうじをした。", "あの子は自称ゲーマーらしい。", "きょうは体育祭でたのしかった"],
)
def test_crisis_flag_stays_down_for_ordinary_kana(text):
    assert not has_crisis_language(text)
    _, breakdown = score_importance([_msg(1, "user", text)])
    assert breakdown["components"]["crisis_or_safety_flag"] == 0.0


def test_crisis_readings_come_from_the_safety_lexicon():
    """A reading added for the chat gate reaches this score without a second edit."""
    from app.services import safety

    for term in CRISIS_TERMS & set(safety.KANA_SPELLINGS):
        for reading in safety.KANA_SPELLINGS[term]:
            assert has_crisis_language(reading), reading


def test_score_recurrence_counts_topic_or_embedding_matches_and_saturates():
    new_topic_tokens = {"deadline", "exam", "anxious"}
    new_embedding = [1.0, 0.0, 0.0]
    no_match = PriorMemoryObject(id=1, topic_tokens={"sleep", "tired"}, embedding=[0.0, 1.0, 0.0])
    topic_match = PriorMemoryObject(id=2, topic_tokens={"deadline", "exam"}, embedding=[])
    embedding_match = PriorMemoryObject(id=3, topic_tokens={"unrelated"}, embedding=[1.0, 0.0, 0.0])

    score, count, matched_ids = score_recurrence(new_topic_tokens, new_embedding, [no_match, topic_match, embedding_match])
    assert count == 2
    assert set(matched_ids) == {2, 3}
    assert 0.0 < score <= 1.0

    zero_score, zero_count, zero_matches = score_recurrence(new_topic_tokens, new_embedding, [no_match])
    assert zero_count == 0
    assert zero_score == 0.0
    assert zero_matches == []


def test_score_confidence_is_tiered_not_blended():
    assert score_confidence("llm_assisted", "generated") == 0.9
    assert score_confidence("deterministic_fallback", "generated") == 0.5
    assert score_confidence("llm_assisted", "pending_no_openai_key") == 0.3
    assert score_confidence("deterministic_fallback", "pending_no_openai_key") == 0.3


def test_decay_factor_halves_at_half_life_and_resets_on_reinforcement():
    now = datetime(2026, 6, 22)
    fresh = decay_factor(now, last_reinforced_at=now, half_life_days=21.0)
    half_life_later = decay_factor(now, last_reinforced_at=datetime(2026, 6, 1), half_life_days=21.0)
    assert fresh == 1.0
    assert abs(half_life_later - 0.5) < 0.01

    importance = 0.8
    assert effective_importance(importance, now, now) == importance
    assert effective_importance(importance, now, datetime(2026, 5, 1)) < importance


def test_find_duplicate_requires_both_cosine_and_topic_overlap():
    new_tokens = {"deadline", "exam", "anxious"}
    new_embedding = [1.0, 0.0]
    high_cosine_low_topic = PriorMemoryObject(id=1, topic_tokens={"unrelated", "topic"}, embedding=[1.0, 0.0])
    low_cosine_high_topic = PriorMemoryObject(id=2, topic_tokens={"deadline", "exam"}, embedding=[0.0, 1.0])
    both_match = PriorMemoryObject(id=3, topic_tokens={"deadline", "exam"}, embedding=[1.0, 0.0001])

    assert find_duplicate(new_tokens, new_embedding, [high_cosine_low_topic]) is None
    assert find_duplicate(new_tokens, new_embedding, [low_cosine_high_topic]) is None
    duplicate = find_duplicate(new_tokens, new_embedding, [high_cosine_low_topic, low_cosine_high_topic, both_match])
    assert duplicate is not None
    assert duplicate[0] == 3
    assert "cosine=" in duplicate[1] and "topic_jaccard=" in duplicate[1]


def test_detect_contradictions_supersedes_older_opposite_tone_same_topic():
    topic_tokens = {"deadline", "exam"}
    older = PriorMemoryObject(id=1, topic_tokens=topic_tokens, dominant_tone="negative", created_at=datetime(2026, 6, 1))
    unrelated = PriorMemoryObject(id=2, topic_tokens={"sleep"}, dominant_tone="negative", created_at=datetime(2026, 6, 1))
    same_tone = PriorMemoryObject(id=3, topic_tokens=topic_tokens, dominant_tone="protective", created_at=datetime(2026, 6, 1))

    results = detect_contradictions(topic_tokens, "protective", datetime(2026, 6, 10), [older, unrelated, same_tone])
    assert len(results) == 1
    assert results[0]["id"] == 1
    assert results[0]["status"] == "superseded"


def test_detect_contradictions_neutral_new_tone_never_resolves_anything():
    topic_tokens = {"deadline", "exam"}
    older = PriorMemoryObject(id=1, topic_tokens=topic_tokens, dominant_tone="negative", created_at=datetime(2026, 6, 1))
    assert detect_contradictions(topic_tokens, "neutral", datetime(2026, 6, 10), [older]) == []


def test_jaccard_handles_empty_sets():
    assert jaccard(set(), {"a"}) == 0.0
    assert jaccard({"a"}, set()) == 0.0
    assert jaccard({"a", "b"}, {"b", "c"}) == 1 / 3


# ---------------------------------------------------------------------------
# Japanese (#476)
#
# Everything above this line is in English, which is how a metric built on set
# membership could read ~0 for every Japanese participant for months without a
# red test: `tokenize()` split on whitespace, Japanese has none, so a sentence
# arrived as one token and matched nothing. The tests below are the Japanese
# half, and they go through `topic_tokens()` rather than hand-built token sets
# — the Jaccard tests above build their sets literally, which is the other
# reason the tokeniser's behaviour was never under test.
# ---------------------------------------------------------------------------

requires_dictionary = pytest.mark.skipif(
    not japanese_analysis_available(),
    reason="fugashi/unidic-lite not installed",
)


@requires_dictionary
@pytest.mark.parametrize(
    ("text", "dominant"),
    [
        ("今日は孤独で悲しい気持ちになった", "negative"),
        ("最近不安でつらい", "negative"),
        ("ずっと疲れててしんどい", "negative"),
        ("友達に相談したら安心した", "protective"),
        ("よく眠れて安心した", "protective"),
        ("今日は数学の授業があった", "neutral"),
    ],
)
def test_emotional_tone_reads_japanese(text, dominant):
    assert emotional_tone(text)["dominant"] == dominant


@requires_dictionary
def test_tone_terms_match_an_inflected_form_not_just_the_citation_form():
    """疲れ is listed; 疲れてる is what a student writes.

    UniDic gives the second one the lemma 疲れる and the surface 疲れ, and
    `count_matches` matches either — which is the whole reason the shared
    tokeniser keeps both forms.
    """
    assert message_tone("疲れてる")["negative"] >= 1
    assert message_tone("つらかった")["negative"] >= 1


@requires_dictionary
def test_tone_intensity_is_not_structurally_zero_for_japanese():
    """The heaviest importance component, 0.35, read 0 for every Japanese text."""
    _, breakdown = score_importance([_msg(1, "user", "最近ずっと不安でつらい")])
    assert breakdown["components"]["tone_intensity"] > 0.0


@requires_dictionary
def test_specificity_does_not_peg_at_one_for_a_japanese_sentence():
    """One sentence used to be one token, so distinct/total was always 1.0."""
    _, breakdown = score_importance([_msg(1, "user", "友達に相談したら安心した")])
    assert breakdown["components"]["specificity"] < 1.0


@requires_dictionary
def test_score_recurrence_sees_the_same_japanese_topic_on_two_days():
    """28 days of the same worry used to produce a recurrence count of 0."""
    monday = set(topic_tokens("テスト勉強が不安で眠れない"))
    tuesday = set(topic_tokens("今日もテスト勉強のことが不安だ"))
    prior = PriorMemoryObject(id=1, topic_tokens=monday, embedding=[], created_at=datetime(2026, 6, 1))

    score, count, matched_ids = score_recurrence(tuesday, None, [prior])
    assert count == 1
    assert matched_ids == [1]
    assert score > 0.0


@requires_dictionary
def test_build_topic_label_is_terms_not_the_whole_sentence():
    """`MemoryObjectCard.tsx` prints this. It used to print the diary line."""
    text = "今日は孤独で悲しい気持ちになった"
    label = build_topic_label([_msg(1, "user", text)])

    assert label != text
    assert "孤独" in label
    terms = [term.strip() for term in label.split(",")]
    assert len(terms) <= 3
    assert all(len(term) < len(text) for term in terms)


@requires_dictionary
def test_build_topic_label_drops_light_verbs():
    """為る / 成る are grammar. A heading reading 「為る, 友達, 相談」 is not a topic."""
    label = build_topic_label([_msg(1, "user", "友達に相談したら安心した")])
    assert "為る" not in label
    assert "成る" not in label


@requires_dictionary
def test_topic_tokens_strip_unidic_lemma_disambiguators():
    """テスト has the lemma テスト-test and 私 has 私-代名詞 — neither is a word."""
    assert "テスト" in topic_tokens("テストが不安")
    assert not any("-" in token for token in topic_tokens("私はテストが不安"))


@requires_dictionary
def test_build_topic_label_ranks_by_frequency_and_is_stable():
    """The old label was a set, so every count was 1 and the order was the
    set's iteration order — which varies between processes under randomised
    string hashing. Occurrences make the ranking real and the tie-break
    (first appearance) deterministic."""
    segment = [_msg(1, "user", "部活のことばかり考える。部活がしんどい。部活のあと眠れない")]
    assert build_topic_label(segment, max_terms=1) == "部活"
    assert build_topic_label(segment) == build_topic_label(segment)


def test_english_tokenisation_is_unchanged_by_the_japanese_fix():
    """#476 adds Japanese; it does not replace the English path.

    Short ASCII runs stayed out of the token stream (the old `len(part) >= 3`
    floor), so "me" must still not reach a topic heading.
    """
    assert emotional_tone("I feel anxious and scared and stuck")["dominant"] == "negative"
    assert "me" not in topic_tokens("friend helped me today")
    assert set(topic_tokens("friend helped me today")) == {"friend", "helped", "today"}


def test_importance_breakdown_records_a_degraded_tokeniser():
    """`tokenize.py` asks callers to record the degradation with the metrics.

    Without the dictionary every count here silently under-reads again, so the
    stored row has to say which of the two runs produced it.
    """
    _, breakdown = score_importance([_msg(1, "user", "最近ずっと不安でつらい")])
    assert breakdown["japanese_analysis_available"] == japanese_analysis_available()
    assert breakdown["contains_japanese"] is True

    _, english = score_importance([_msg(1, "user", "I feel anxious")])
    assert english["contains_japanese"] is False
