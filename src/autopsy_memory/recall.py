"""How recall decides what is worth an agent's attention, and how it says it.

Pure functions: ``cli.build_remember_payload`` finds the candidates in the graph, this
module scores them, picks a few and words them.

Every candidate gets a *usefulness*: an estimate, from 0 to 1, that an agent asking this
would rate the memory useful. The weights come from about 1,100 rated recalls (agents'
own ratings and blind judgments, December 2026), checked on days they were not fitted on:

- what an agent wrote down helps far more often than a piece of an old conversation;
- a memory of the same project helps; one from another project rarely does;
- it fades: a conversation within weeks, a note more slowly in practice, because it starts
  much higher;
- meaning (vector similarity, cross-encoder) and the share of the question's own words
  found in the memory both count, neither decides.

The estimate is calibrated, so a floor on it means the same thing for every question:
below ``SEARCH_FLOOR`` a result is noise even to an agent that asked, and something put
in front of an agent unasked must clear ``UNASKED_FLOOR``.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Iterable

from . import claude_code

NOTE_KINDS = ("decision", "observation", "procedure", "attempt", "preference", "plan", "open_question", "memory_note", "summary")
CONVERSATION_KINDS = frozenset({"passage", "timeline_event"})

SEARCH_FLOOR = 0.4
UNASKED_FLOOR = 0.6

# Candidates of each sort that reach the cross-encoder.
NOTE_CANDIDATES = 10
CONVERSATION_CANDIDATES = 10
# At most this many moments of one conversation in an answer.
PER_SESSION = 2

NOTE_EXCERPT = 700
CONVERSATION_EXCERPT = 500
RERANK_CHARS = 1200

# Weights of the usefulness estimate (log-odds).
_BIAS = -0.3
_RELEVANCE = 0.1           # per logit of the cross-encoder
_SIMILARITY = 3.0          # per 1.0 of cosine similarity above 0.75
_NOTE = 1.4
_OTHER_PROJECT = -0.8
_CONVERSATION_AGE = -0.6   # per tenfold age, 1 day = 0
_NOTE_AGE = -0.7
_COVERAGE = 0.9            # all of the question's words found
_RATING = 0.2              # per net useful rating
_RATING_LIMITS = (-0.6, 0.4)
# What the cross-encoder says on average at a given similarity, for when there is none.
_LOGIT_PER_SIMILARITY, _LOGIT_AT_ZERO = 25.3, -19.7

STOPWORDS = {
    "the", "and", "for", "that", "this", "with", "what", "when", "where", "which", "who", "why", "how",
    "did", "does", "was", "were", "are", "you", "your", "our", "about", "from", "into", "have", "had",
    "has", "can", "could", "would", "should", "will", "there", "their", "they", "them", "then", "than",
    "been", "being", "its", "it's", "not", "but", "all", "any", "some", "just", "like", "also", "said",
    "say", "tell", "me", "we", "us", "i", "my", "remember", "recall", "talked", "spoke", "discussed",
}

_TAG = re.compile(r"</?[A-Za-z][\w-]*(?:\s[^<>]*)?>")
_WORD = re.compile(r"[a-z0-9_]{3,}")
_TERM = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{2,}")


def clean_query(text: str) -> str:
    """The question without what a host wraps around it (context blocks, tags and their ids)."""
    text = str(text or "").strip()
    words, _context = claude_code._split_context(claude_code._drop_recall(text))
    cleaned = _TAG.sub(" ", words).strip()
    return cleaned or text


def fulltext_query(query: str, limit: int = 12) -> str:
    """The question's telling words as an OR query for the full-text index."""
    tokens = [token.lower().strip(".-") for token in _TERM.findall(query) if token.lower() not in STOPWORDS]
    return "|".join(list(dict.fromkeys(token for token in tokens if len(token) >= 3))[:limit])


def words_of(text: str) -> set[str]:
    return set(_WORD.findall(str(text or "").lower()))


def coverage(query: str, text: str) -> float:
    """The share of the question's own words found in ``text``."""
    asked = words_of(query[:600]) - STOPWORDS
    return len(asked & words_of(text)) / len(asked) if asked else 0.0


def relevance_logits(scores: Iterable[float], model_name: str = "") -> list[float]:
    """Cross-encoder scores on one scale: ms-marco models give logits, most others a 0-1 probability."""
    values = [float(score) for score in scores]
    if "ms-marco" in str(model_name) or any(value < 0 or value > 1 for value in values):
        return values
    return [math.log(max(value, 1e-5) / max(1 - value, 1e-5)) for value in values]


def logit_from_similarity(similarity: float) -> float:
    return _LOGIT_PER_SIMILARITY * float(similarity) + _LOGIT_AT_ZERO


def same_project(memory: dict[str, Any], caller: dict[str, Any]) -> bool | None:
    """Whether a memory is of the caller's project; ``None`` when either side doesn't say.

    A host's ``area`` (several folders of one undertaking) says more than a folder name.
    """
    for field in ("area", "project"):
        theirs, ours = str(memory.get(field) or "").strip().lower(), str(caller.get(field) or "").strip().lower()
        if theirs and ours:
            return theirs == ours
    return None


def age_days(when: str, now: datetime | None = None) -> float | None:
    try:
        at = datetime.fromisoformat(str(when or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return max(0.0, ((now or datetime.now(timezone.utc)) - at).total_seconds() / 86400)


def usefulness(
    *,
    note: bool,
    similarity: float,
    relevance: float,
    covered: float,
    days: float | None,
    same: bool | None,
    rating: float = 0.0,
) -> float:
    odds = _BIAS + _RELEVANCE * relevance + _SIMILARITY * (similarity - 0.75) + _COVERAGE * covered
    odds += _NOTE if note else 0.0
    odds += _OTHER_PROJECT if same is False else 0.0
    odds += (_NOTE_AGE if note else _CONVERSATION_AGE) * math.log10((30.0 if days is None else days) + 0.04)
    odds += max(_RATING_LIMITS[0], min(_RATING_LIMITS[1], _RATING * float(rating or 0.0)))
    return 1 / (1 + math.exp(-odds))


def shortlist(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The notes and the conversation moments worth a cross-encoder's time."""
    ranked = sorted(candidates, key=lambda item: -(item["similarity"] + 0.1 * item["covered"]))
    notes = [item for item in ranked if item["note"]][:NOTE_CANDIDATES]
    return notes + [item for item in ranked if not item["note"]][:CONVERSATION_CANDIDATES]


def select(candidates: list[dict[str, Any]], *, limit: int, floor: float) -> list[dict[str, Any]]:
    """The best few, above the floor, without one conversation or one text filling the answer."""
    chosen: list[dict[str, Any]] = []
    sessions: Counter[str] = Counter()
    texts: set[str] = set()
    for item in sorted(candidates, key=lambda item: -item["usefulness"]):
        if item["usefulness"] < floor or len(chosen) >= limit:
            break
        session = str(item.get("session") or "")
        if session and sessions[session] >= PER_SESSION:
            continue
        text = " ".join(str(item.get("excerpt") or "").split())[:300]
        if text and text in texts:
            continue
        sessions[session] += 1
        texts.add(text)
        chosen.append(item)
    return chosen


def clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text.rfind(" ", int(limit * 0.8), limit - 1)
    return text[: cut if cut > 0 else limit - 1].rstrip(" ,;:") + "…"


_ANSWER = re.compile(r"(?:^|\n\n)(?:Claude|Codex): ")


def conversation_excerpt(text: str, passages: list[str]) -> str:
    """What came of a moment, in a few sentences: the matching part of the answer, or its
    start when it was the question that matched."""
    match = _ANSWER.search(text)
    if not match:
        return clip(passages[0] if passages else text, NOTE_EXCERPT)
    answer = text[match.end():]
    for passage in passages:
        found = _ANSWER.search(passage)
        part = passage[found.end():] if found else passage
        if part.strip() and part.strip()[:80] in answer:
            return clip(part, CONVERSATION_EXCERPT)
    return clip(answer, CONVERSATION_EXCERPT)


def _when(iso: str, now: datetime | None = None) -> str:
    days = age_days(iso, now)
    if days is None:
        return ""
    if days < 1:
        return "today" if days * 24 >= 1 else "just now"
    if days < 14:
        return f"{int(days)} day{'s' if int(days) != 1 else ''} ago"
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).strftime("%-d %b %Y")


def describe(result: dict[str, Any], now: datetime | None = None) -> str:
    """One recalled memory's origin: what it is, whose work, when."""
    kind = str(result.get("kind") or "memory").replace("_", " ")
    what = {"timeline event": "conversation", "timeline": "conversation", "passage": "conversation",
            "memory note": "note"}.get(kind, kind)
    where = str(result.get("session_title") or "") or str(result.get("project") or "")
    return " · ".join(part for part in (what, where, _when(str(result.get("when") or ""), now)) if part)


def render_text(payload: dict[str, Any], *, item_command: str = "autopsy item KEY",
                feedback_command: str = "autopsy feedback KEY useful|not-useful \"why\"") -> str:
    """A recall as an agent reads it: a few lines per memory instead of a JSON document."""
    results = payload.get("results") or []
    if not results:
        return "Nothing relevant is remembered for this. Try other words, or name the thing, file or project."
    lines = []
    for number, result in enumerate(results, start=1):
        lines.append(f"{number}. {clip(result.get('title') or '', 140)}")
        lines.append(f"   {describe(result)} [{result.get('stable_key')}]")
        lines += [f"   {passage}" for passage in result.get("passages") or []]
        files = result.get("files") or []
        if files:
            lines.append("   Files: " + ", ".join(files[:4]) + (f" (+{len(files) - 4})" if len(files) > 4 else ""))
    lines.append(f"In full: {item_command}. When done, rate them: {feedback_command}.")
    return "\n".join(lines)
