"""
Conversation memory object extraction and scoring.

30-turn recall used to collapse an entire window of chat turns into one summary
blob (see the old `_conversation_summary_from_messages` in research_pipeline.py).
This module turns a window into multiple discrete, reusable memory objects, each
with its own explainable importance/recurrence/confidence score, plus the merge
and contradiction logic needed to keep memories from duplicating or going stale
across overlapping windows.

Everything here is intentionally dependency-free and deterministic by default,
following the same convention as pattern_mining.py: no numpy, no LLM-trusted
numbers. An LLM may optionally propose segment boundaries / topic / summary text
upstream (behind the caller's `_has_openai_key()` gate), but every *score* in this
module is always computed from the segmented text itself, never blended from a
model output, so every score stays inspectable via its breakdown dict.

This module has no DB/session dependency on purpose: it takes plain dataclasses
and dicts in, returns plain dicts out, so it is trivial to unit test and safe to
call from inside the request path.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..clock import utcnow
from ..services.safety import fold_writing, spellings
from .tokenize import (
    Token,
    analyze,
    contains_japanese,
    count_matches,
    japanese_analysis_available,
)

#: Bumped to v2 by #476. Every score below is computed from a token stream, and
#: this change is what a token is: rows written before it and rows written after
#: it are not comparable, so they must not be readable as the same measurement.
#: The rows themselves are deliberately *not* recomputed here — that is #452's
#: job (nothing re-scores stored rows when a detector version moves), and doing
#: it inside this change would mix a tokeniser fix with a backfill.
#:
#: One caveat for whoever reads the column: a v1 row is either "backend, old
#: tokeniser" or "written by the browser mirror", which sets no version and
#: takes the migration default. That ambiguity predates this change and belongs
#: to #517 (the browser should not be writing these rows at all).
MEMORY_OBJECT_VERSION = "conversation-memory-object-v2"

# ── thresholds ───────────────────────────────────────────────────────────────
SEGMENT_TOPIC_JACCARD_THRESHOLD = 0.25   # below this, a new turn starts a new segment
MERGE_COSINE_THRESHOLD = 0.92            # embedding similarity required to consider two objects duplicates
MERGE_TOPIC_JACCARD_THRESHOLD = 0.6      # topic overlap required (in addition to cosine) to merge
RECURRENCE_COSINE_THRESHOLD = 0.85       # embedding similarity required to count as a recurrence
# Topic-overlap fallback for recurrence/contradiction matching when no embedding is
# available: segments are short (often 1-2 turns), so only 1-2 specific words may
# overlap out of ~8-15 unique tokens once generic conversational filler is mixed in.
# A strict Jaccard ratio would miss those real recurrences, so the bar is low —
# this is intentionally a looser, "topic-adjacent" signal than the embedding path.
RECURRENCE_TOPIC_JACCARD_THRESHOLD = 0.2
RECURRENCE_TOPIC_MIN_OVERLAP = 2
RECURRENCE_CAP = 8                       # recurrence_score saturates around this many matches
DECAY_HALF_LIFE_DAYS = 21.0
CONTRADICTION_TOPIC_JACCARD_THRESHOLD = 0.2

TOPIC_STOPWORDS = {
    "about", "after", "again", "also", "and", "are", "because", "before", "but", "can", "could", "does",
    "from", "have", "how", "into", "just", "like", "maybe", "more", "not", "please", "that", "the",
    "then", "there", "this", "what", "when", "with", "would", "your", "you", "yourself", "です", "ます",
    "した", "して", "こと", "それ", "これ", "ある", "いる", "ない", "よう", "から", "ですか",
    # The same words, in the forms UniDic actually returns (#476). The entries
    # above were written for a whitespace split, so they are surfaces: した,
    # して, こと, それ, これ, ある, いる, よう. Once a morphological analyser is
    # doing the splitting, those words arrive as their dictionary forms — し →
    # 為る, こと → 事, ある → 有る — and the list stops matching them. Without
    # this block a student's topic heading reads 「為る, 友達, 相談」.
    #
    # 成る / 来る / 良い are the same case one step on: 「〜になった」「〜してきた」
    # 「よくなった」 are grammar, not topic. They are listed here rather than
    # filtered by part of speech because `tokenize.Token` carries no POS, and
    # widening its interface for one caller is a larger change than naming
    # three light verbs. No word is excluded here that the whitespace-era list
    # was not already trying to exclude.
    "為る", "成る", "来る", "言う", "有る", "居る", "事", "様", "其れ", "此れ", "良い",
}
NEGATIVE_TONE_TERMS = {
    "anxious", "anxiety", "bad", "deadline", "fear", "hard", "hopeless", "lonely", "panic", "sad",
    "scared", "stress", "stuck", "tired", "worried", "不安", "怖い", "悲しい", "孤独", "疲れ", "つらい",
    # 辛い is つらい's dictionary form, and the only entry in either vocabulary
    # whose lemma is spelled differently from the surface listed here (#476).
    # Without it 「つらかった」 matches nothing: UniDic returns surface つらかっ,
    # lemma 辛い, and neither is つらい. Every other term above matches on its
    # surface through an inflection — 疲れた gives 疲れ, 助けてほしい gives 助け.
    # It is the same word, not a new one; 辛い also reads karai, which this
    # accepts for the same reason the list already accepts "hard" and "bad".
    "辛い",
}
PROTECTIVE_TONE_TERMS = {
    "better", "calm", "friend", "help", "helped", "plan", "safe", "sleep", "support", "walk",
    "安心", "友達", "助け", "相談", "休む", "安全", "睡眠",
}
# Ported from frontend/src/app/recall/page.tsx `crisisTerms` so the same safety
# signal that gates the chat UI also feeds the importance score server-side.
CRISIS_TERMS = {
    "自殺", "死にたい", "消えたい", "殺したい", "傷つけたい",
    "suicide", "kill myself", "want to die", "self-harm", "hurt myself",
}
# The two terms above that the safety lexicons do not carry. Every other
# reading comes from `app.services.safety.KANA_SPELLINGS`, so 「しにたい」 is
# spelled out once for both the chat gate and this score (#392).
_CRISIS_READINGS = {"殺したい": ("ころしたい",), "傷つけたい": ("きずつけたい",)}
_CRISIS_SPELLINGS = spellings(tuple(sorted(CRISIS_TERMS)), _CRISIS_READINGS)

IMPORTANCE_WEIGHTS = {
    "tone_intensity": 0.35,
    "has_open_loop": 0.25,
    "specificity": 0.20,
    "crisis_or_safety_flag": 0.20,
}


@dataclass
class RecallMessage:
    """Minimal, DB-independent view of a chat turn used for segmentation/scoring."""

    id: int
    role: str
    text: str
    created_at: datetime


@dataclass
class PriorMemoryObject:
    """Minimal view of an already-persisted memory object, used for recurrence,
    duplicate-merge, and contradiction lookups against new candidates."""

    id: int
    topic_tokens: Set[str] = field(default_factory=set)
    embedding: List[float] = field(default_factory=list)
    dominant_tone: str = "neutral"
    created_at: datetime = field(default_factory=utcnow)


# ── text helpers ──────────────────────────────────────────────────────────────
# `app.analytics.tokenize` says it is "the one place that decides what a token
# is". This module used to disagree with it, with a local whitespace split
# (#476). Japanese puts no spaces between words, so every Japanese sentence
# arrived here as a single token, intersected NEGATIVE_TONE_TERMS /
# PROTECTIVE_TONE_TERMS at 0, and left `tone_intensity` — the heaviest
# component of the importance score at 0.35 — structurally zero for the
# population this pilot is for. #68 moved `cognitive_probe.py` and `scoring.py`
# onto the shared tokeniser and stopped there; this is the rest of that move.
#
# Two properties of the shared module are load-bearing here, and both are
# changes in behaviour rather than a like-for-like swap:
#
# - **Positions, not a set.** `tokens()` returns one entry per occurrence, so a
#   repeated word counts twice. `tone_intensity` and `specificity` are
#   densities over that count, and the old set made the denominator the number
#   of *distinct* words. That is what pinned `specificity` at exactly 1.0 for
#   every Japanese sentence: one token in, one distinct token out.
# - **Surface or lemma.** `count_matches` matches either form, which a
#   hand-written vocabulary needs. UniDic gives 「つらい」 the lemma 辛い and
#   「疲れてる」 the lemma 疲れる, while the vocabulary above lists つらい and
#   疲れ — the spellings a person would write. Comparing canonical forms alone
#   would match neither.

#: UniDic disambiguates some lemmas with a suffix — テスト has the lemma
#: テスト-test and 私 has 私-代名詞 (`tokenize.py` names both). `Token.canonical`
#: hands that through, which is harmless where the forms are only compared
#: against a vocabulary, but not here: this module's canonical form is shown to
#: the student as a topic heading and compared across days for recurrence.
#: Stripped locally rather than in `tokenize.py`, because `canonical` is also
#: what `benchmark_retrieval.py` ranks on, and that benchmark cannot currently
#: measure a change to its own inputs (#560, #561).
_LEMMA_DISAMBIGUATOR = re.compile(r"-.+$")


def _canonical(token: Token) -> str:
    """One form per word, without UniDic's disambiguating suffix."""
    base = _LEMMA_DISAMBIGUATOR.sub("", token.lemma) if token.lemma else ""
    return base or token.surface


def _is_content(word: str) -> bool:
    """The length floor the whitespace version applied, kept for ASCII.

    The old `tokenize()` dropped ASCII runs shorter than three characters and
    kept every Japanese one. That rule is what stopped "me", "it" and "ok" from
    reaching a topic heading, and the acceptance criteria for #476 are to add
    Japanese without changing English, so it stays exactly as it was.
    """
    return len(word) >= 3 or contains_japanese(word)


def content_tokens(value: Any) -> List[str]:
    """Content words, one entry per occurrence, in text order."""
    return [
        word
        for word in (_canonical(token) for token in analyze(str(value or "")))
        if _is_content(word)
    ]


def topic_tokens(text: str) -> List[str]:
    """`content_tokens` minus conversational filler. One entry per occurrence.

    A word is filler when *either* of its forms is in `TOPIC_STOPWORDS` — the
    same surface-or-lemma rule `count_matches` applies to the tone vocabularies,
    so the module has one matching rule rather than two.

    Callers that need set semantics wrap this in `set(...)`, and all of them do.
    Keeping the occurrences is what lets `build_topic_label` rank by frequency
    instead of by whatever order a set happened to iterate in.
    """
    out: List[str] = []
    for token in analyze(str(text or "")):
        word = _canonical(token)
        if not _is_content(word) or word.isdigit():
            continue
        if word in TOPIC_STOPWORDS or any(form in TOPIC_STOPWORDS for form in token.forms):
            continue
        out.append(word)
    return out


def message_tone(text: str) -> Dict[str, int]:
    analyzed = analyze(str(text or ""))
    return {
        "negative": count_matches(analyzed, NEGATIVE_TONE_TERMS),
        "protective": count_matches(analyzed, PROTECTIVE_TONE_TERMS),
    }


def emotional_tone(text: str) -> Dict[str, Any]:
    tone = message_tone(text)
    negative, protective = tone["negative"], tone["protective"]
    if negative > protective:
        dominant = "negative"
    elif protective > negative:
        dominant = "protective"
    else:
        dominant = "neutral"
    return {"negative": negative, "protective": protective, "valence": protective - negative, "dominant": dominant}


def has_crisis_language(text: str) -> bool:
    # Folded the way the safety assessment folds, and compared against folded
    # spellings: 「しにたい」「シニタイ」「ｼﾆﾀｲ」 are the same disclosure as 「死にたい」.
    folded = fold_writing(str(text or ""))
    return any(term in folded for term in _CRISIS_SPELLINGS)


def jaccard(left: Set[str], right: Set[str]) -> float:
    if not left or not right:
        return 0.0
    intersection = len(left & right)
    if intersection == 0:
        return 0.0
    return intersection / len(left | right)


def cosine_similarity(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


# ── segmentation ──────────────────────────────────────────────────────────────
def segment_window(
    messages: Sequence[RecallMessage],
    jaccard_threshold: float = SEGMENT_TOPIC_JACCARD_THRESHOLD,
) -> List[List[RecallMessage]]:
    """
    Greedily group consecutive turns into coherent segments.

    A new segment starts on a ``user`` turn whose topic-token overlap with the
    running segment drops below ``jaccard_threshold`` (a new disclosure topic).
    Non-user turns (assistant replies) and turns with no topic tokens always
    attach to the current segment — a reply belongs with the user turn it
    responds to, it shouldn't fragment the window into its own memory object.
    """
    if not messages:
        return []
    segments: List[List[RecallMessage]] = [[messages[0]]]
    current_tokens: Set[str] = set(topic_tokens(messages[0].text))
    for message in messages[1:]:
        message_tokens = set(topic_tokens(message.text))
        overlap = jaccard(current_tokens, message_tokens)
        if message.role != "user" or not message_tokens or overlap >= jaccard_threshold:
            segments[-1].append(message)
            current_tokens |= message_tokens
        else:
            segments.append([message])
            current_tokens = message_tokens
    return segments


def build_topic_label(segment: Sequence[RecallMessage], max_terms: int = 3) -> str:
    """The segment's most frequent content words. Shown to the student.

    This is what `MemoryObjectCard.tsx` prints as the heading. Before #476 the
    Japanese heading was the whole sentence, because the whole sentence was one
    token; the English heading was up to three words in an arbitrary order,
    because `topic_tokens` returned a set, every count was 1, and
    `Counter.most_common` fell back to the set's iteration order — which varies
    between processes under Python's randomised string hashing. Counting
    occurrences makes the ranking real and the tie-break (text order) stable.
    """
    combined = " ".join(message.text for message in segment)
    counts = Counter(topic_tokens(combined))
    top_terms = [term for term, _ in counts.most_common(max_terms)]
    return ", ".join(top_terms) if top_terms else "general reflection"


def build_summary(segment: Sequence[RecallMessage], limit: int = 240) -> str:
    user_texts = [message.text for message in segment if message.role == "user"]
    combined = " ".join(user_texts) if user_texts else " ".join(message.text for message in segment)
    combined = re.sub(r"\s+", " ", combined).strip()
    return combined[:limit]


# ── scoring ───────────────────────────────────────────────────────────────────
def score_importance(segment: Sequence[RecallMessage]) -> Tuple[float, Dict[str, Any]]:
    """
    Explainable importance score in [0, 1]. Every weighted component is returned
    in the breakdown dict alongside the weights, so the stored score is always
    traceable to *why* — no blended/opaque number.
    """
    combined_text = " ".join(message.text for message in segment)
    # Analysed once and reused: `message_tone` and the token count are the same
    # pass over the same text, and the tagger is the expensive part.
    analyzed = analyze(combined_text)
    # The same length floor `content_tokens` applies, so the density
    # denominator counts what it counted before for English.
    token_count = sum(1 for token in analyzed if _is_content(_canonical(token)))
    tone = {
        "negative": count_matches(analyzed, NEGATIVE_TONE_TERMS),
        "protective": count_matches(analyzed, PROTECTIVE_TONE_TERMS),
    }
    tone_hits = tone["negative"] + tone["protective"]
    tone_intensity = min(1.0, (tone_hits / max(1, token_count)) * 5.0)

    has_open_loop = 1.0 if any(
        message.role == "user" and ("?" in message.text or "？" in message.text)
        for message in segment
    ) else 0.0

    topic_toks = topic_tokens(combined_text)
    specificity = (len(set(topic_toks)) / token_count) if token_count else 0.0
    crisis_flag = 1.0 if any(has_crisis_language(message.text) for message in segment) else 0.0

    components = {
        "tone_intensity": round(tone_intensity, 4),
        "has_open_loop": has_open_loop,
        "specificity": round(min(1.0, specificity), 4),
        "crisis_or_safety_flag": crisis_flag,
    }
    score = sum(IMPORTANCE_WEIGHTS[key] * value for key, value in components.items())
    breakdown = {
        "components": components,
        "weights": dict(IMPORTANCE_WEIGHTS),
        # `tokenize.py` asks callers to "record the degradation alongside the
        # metrics": without fugashi/unidic-lite, Japanese falls back to the
        # whitespace split this change exists to remove, and every count here
        # silently under-reads again. Stored with the score rather than only
        # logged, so a degraded run is visible in the row — the same thing
        # `cognitive_probe.py` puts in its feature dict.
        "japanese_analysis_available": japanese_analysis_available(),
        "contains_japanese": contains_japanese(combined_text),
    }
    return round(min(1.0, score), 4), breakdown


def score_recurrence(
    new_topic_tokens: Set[str],
    new_embedding: Optional[Sequence[float]],
    prior_objects: Sequence[PriorMemoryObject],
    cap: int = RECURRENCE_CAP,
) -> Tuple[float, int, List[int]]:
    """
    Count prior memory objects that recur with this one (topic overlap OR
    embedding similarity above threshold), then log-normalize the count into a
    bounded [0, 1] score so frequent topics saturate instead of growing unbounded.
    """
    matched_ids: List[int] = []
    for prior in prior_objects:
        topic_overlap = len(new_topic_tokens & prior.topic_tokens)
        topic_match = (
            topic_overlap >= RECURRENCE_TOPIC_MIN_OVERLAP
            or jaccard(new_topic_tokens, prior.topic_tokens) >= RECURRENCE_TOPIC_JACCARD_THRESHOLD
        )
        embedding_match = (
            bool(new_embedding) and bool(prior.embedding)
            and cosine_similarity(new_embedding, prior.embedding) >= RECURRENCE_COSINE_THRESHOLD
        )
        if topic_match or embedding_match:
            matched_ids.append(prior.id)
    count = len(matched_ids)
    score = (math.log(1 + count) / math.log(1 + cap)) if count else 0.0
    return round(min(1.0, score), 4), count, matched_ids


def score_confidence(extraction_mode: str, embedding_status: str) -> float:
    """
    Tiered, not blended: the number is always traceable to which pipeline path
    actually ran, recorded alongside it in `extraction_mode`/`embedding_status`.
    """
    if extraction_mode == "llm_assisted" and embedding_status == "generated":
        return 0.9
    if embedding_status == "generated":
        return 0.5
    return 0.3


def decay_factor(now: datetime, last_reinforced_at: datetime, half_life_days: float = DECAY_HALF_LIFE_DAYS) -> float:
    if half_life_days <= 0:
        return 1.0
    age_days = max(0.0, (now - last_reinforced_at).total_seconds() / 86400.0)
    return 0.5 ** (age_days / half_life_days)


def effective_importance(
    importance_score: float,
    now: datetime,
    last_reinforced_at: datetime,
    half_life_days: float = DECAY_HALF_LIFE_DAYS,
) -> float:
    """
    Computed at read time, never mutated in storage: decay is fully reproducible
    from `importance_score` + `last_reinforced_at`, and reinforcement (a
    duplicate/recurrence match) resets the clock without overwriting the
    original explainable score.
    """
    return round(importance_score * decay_factor(now, last_reinforced_at, half_life_days), 4)


# ── duplicate merging ─────────────────────────────────────────────────────────
def find_duplicate(
    new_topic_tokens: Set[str],
    new_embedding: Optional[Sequence[float]],
    candidates: Sequence[PriorMemoryObject],
) -> Optional[Tuple[int, str]]:
    """
    Returns ``(existing_id, merge_reason)`` for the closest duplicate above both
    the cosine and topic-overlap thresholds, or ``None`` if no candidate qualifies.
    """
    if not new_embedding:
        return None
    best: Optional[Tuple[int, str, float]] = None
    for candidate in candidates:
        if not candidate.embedding:
            continue
        cosine = cosine_similarity(new_embedding, candidate.embedding)
        topic_overlap = jaccard(new_topic_tokens, candidate.topic_tokens)
        if cosine >= MERGE_COSINE_THRESHOLD and topic_overlap >= MERGE_TOPIC_JACCARD_THRESHOLD:
            if best is None or cosine > best[2]:
                best = (candidate.id, f"cosine={cosine:.2f},topic_jaccard={topic_overlap:.2f}", cosine)
    return (best[0], best[1]) if best else None


# ── contradiction detection ────────────────────────────────────────────────────
def detect_contradictions(
    new_topic_tokens: Set[str],
    new_dominant_tone: str,
    new_created_at: datetime,
    candidates: Sequence[PriorMemoryObject],
) -> List[Dict[str, Any]]:
    """
    Deterministic tone-polarity-flip heuristic: for prior objects sharing a topic
    signature whose dominant tone is the opposite polarity, mark the
    chronologically older one as superseded (the newer statement is taken as
    more current) when ordering is unambiguous, otherwise flag both without
    auto-superseding. Never auto-resolves "neutral" tone objects.
    """
    if new_dominant_tone == "neutral":
        return []
    results: List[Dict[str, Any]] = []
    for candidate in candidates:
        if jaccard(new_topic_tokens, candidate.topic_tokens) < CONTRADICTION_TOPIC_JACCARD_THRESHOLD:
            continue
        if candidate.dominant_tone in ("neutral", new_dominant_tone):
            continue
        detail = {"previous_tone": candidate.dominant_tone, "new_tone": new_dominant_tone}
        if new_created_at >= candidate.created_at:
            results.append({"id": candidate.id, "status": "superseded", "detail": detail})
        else:
            results.append({"id": candidate.id, "status": "flagged", "detail": detail})
    return results
