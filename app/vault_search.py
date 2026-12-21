"""Retrieval — keyword-overlap search + bounded lesson injection.

Manifest-only retrieval (never reads HTML); `pending` cards are always
skipped (hub forward-compat). Small vaults (<= SMALL_VAULT_LIMIT approved
cards) dump ALL cards regardless of `limit` — a deliberate quirk, not a bug.
Larger vaults rank by keyword overlap (title x2, lessons x1, category +3,
tag +2). knowledge_context injects lessons into classification/reply prompts
with a hard character budget that keeps the footer intact; every failure
path returns []/"" — retrieval never affects the pipeline. `tokenize` is
hub-coupled (hub.py matching) and must stay deterministic.
"""
import re

from .vault_store import load_manifest
from .vault_validate import CATEGORIES, TAGS

# Retrieval tuning (spec section 5).
SMALL_VAULT_LIMIT = 20      # <= this many approved cards: inject ALL lessons
TOP_K = 3                   # larger vaults: top-3 keyword retrieval
MAX_INJECTION_CHARS = 600   # bounded so small local models stay happy

_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "to", "of", "in", "for",
    "on", "at", "it", "its", "and", "or", "we", "i", "you", "your", "my",
    "this", "that", "his", "her", "they", "he", "she", "not", "no", "yes",
    "do", "does", "did", "can", "could", "will", "just", "so", "but", "with",
    "from", "by", "as", "be", "been", "has", "have", "had", "what", "when",
    "where", "how", "who", "why", "any", "all", "out", "up", "if", "then",
    "than", "now", "here", "there", "some", "one", "about", "into", "like",
}


def tokenize(text: str) -> set:
    """Lowercased word tokens, stopwords removed — pure stdlib, no deps."""
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return {w for w in words if len(w) >= 2 and w not in _STOPWORDS}


def _score_card(meta: dict, tokens: set) -> int:
    """Keyword-overlap scoring (spec section 5): title overlap x2, lesson
    overlap x1, +3 for a category word in the message, +2 per matching tag."""
    score = 0
    score += 2 * len(tokens & tokenize(meta.get("title", "")))
    score += len(tokens & tokenize(" ".join(meta.get("lessons") or [])))
    cat_tokens = tokenize(meta.get("category", ""))
    if cat_tokens & tokens:
        score += 3
    for tag in meta.get("tags") or []:
        if tag in tokens:
            score += 2
    return score


def retrieve_cards(text: str, limit: int = TOP_K) -> list:
    """Manifest-only retrieval (never reads HTML). Small vaults dump ALL
    approved cards (skip scoring); larger vaults return the top-k by score.
    `pending` cards are always skipped (hub forward-compat)."""
    try:
        cards = [c for c in load_manifest().get("cards", {}).values()
                 if c.get("status") != "pending"]
        if not cards:
            return []
        if len(cards) <= SMALL_VAULT_LIMIT:
            return cards[:max(limit, len(cards))] if limit >= len(cards) else cards
        tokens = tokenize(text)
        scored = sorted(cards,
                        key=lambda c: (_score_card(c, tokens),
                                       c.get("updated") or ""),
                        reverse=True)
        return scored[:limit]
    except Exception:
        return []  # fail-safe: retrieval problems never affect the pipeline


def knowledge_context(text: str, purpose: str = "classification") -> str:
    """Bounded prompt-injection block of learned lessons. Returns "" for an
    empty vault, retrieval failure, or missing text — injection is always
    optional and never overrides the primary signal."""
    try:
        cards = retrieve_cards(text)
        if not cards:
            return ""
        lines = []
        for c in cards:
            lessons = " ".join(c.get("lessons") or [])
            if not lessons:
                continue
            lines.append(f"- [{c.get('category', 'Other')}] {lessons}")
        if not lines:
            return ""
        footer = ("Use these to inform your reply drafts. The driver's current "
                  "message is still the primary signal."
                  if purpose == "reply" else
                  "Use these to inform classification. The current message is "
                  "still the primary signal.")
        prefix = "Learned from reviewed messages:\n"
        # Budget the lesson lines so the footer ALWAYS survives truncation —
        # it's the sentence that tells the model not to override the message.
        budget = MAX_INJECTION_CHARS - len(prefix) - len(footer) - 4
        body = "\n".join(lines)
        if len(body) > budget:
            body = body[:budget].rsplit("\n", 1)[0]
        if not body:
            return ""
        return prefix + body + "\n\n" + footer
    except Exception:
        return ""  # fail-safe


def vocabulary(manifest: dict) -> tuple:
    """(categories, tags) for prompts — manifest vocabulary (which may grow)
    with the built-in defaults as the floor."""
    schema = manifest.get("schema") or {}
    cats = schema.get("categories") or CATEGORIES
    tags = schema.get("tags") or TAGS
    # floor: never lose the built-in vocabulary
    cats = list(dict.fromkeys(list(cats) + list(CATEGORIES)))
    tags = list(dict.fromkeys(list(tags) + list(TAGS)))
    return cats, tags