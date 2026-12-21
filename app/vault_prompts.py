"""Prompts — the knowledge-librarian system prompts + user-prompt builders.

All builders share the pattern: `categories = categories or CATEGORIES`,
`tags = tags or TAGS`, and the system prompt is built with `.replace(...)`
NOT `.format` — the prompts contain literal { } from the JSON schema example.
User prompt is `"\n".join(lines)`. Split-intent detection is probe-verified:
small/quantized chat models do NOT reliably follow the system-prompt "split"
rule for every phrasing, so the server appends a late-positioned reminder
(weak models follow recency) and the update endpoint retries once when the
reply is still a single card.
"""
import re

from .vault_validate import CATEGORIES, TAGS, _clean_text, _MAX_NOTES

# Split-intent detection. Probe-verified: small/quantized chat models do NOT
# reliably follow the "split" rule in the system prompt for every phrasing
# ("can you split this card into different department cards" -> single card,
# while "split this card into a card per department" -> proper batch). The
# server detects intent from the notes, appends a late-positioned reminder
# (weak models follow recency), and the update endpoint retries once when the
# reply is still a single card.
_SPLIT_INTENT = re.compile(
    r"\b(?:split|splits|splitting|divide|divides)\b"
    r"|\bbreak\b[^.?!]{0,60}\binto\b"
    r"|\bone\s+cards?\s+per\b|\bcards?\s+per\b"
    r"|\b(?:multiple|several|different|distinct|separate)\s+cards?\b",
    re.I)


def has_split_intent(notes: str) -> bool:
    """True when update notes ask to split a card into several cards."""
    return bool(_SPLIT_INTENT.search(str(notes or "")))


SPLIT_REMINDER = (
    "REMINDER: the notes above ask to SPLIT this card into several cards. "
    'You MUST return {"cards": [card, card, ...]} with at least 2 cards — '
    "one card per distinct topic/department named in the notes. Do NOT "
    "return a single updated card, and do NOT claim the card is already "
    "split.")

# ---------------------------------------------------------------- review prompt

REVIEW_SYSTEM_PROMPT = """You are Driver Assistant's knowledge librarian. You turn ONE reviewed Slack message plus the user's notes into a single knowledge card as pure JSON.

Rules:
- Return ONLY one JSON object. No markdown fences, no commentary, no code blocks.
- The card schema (exact keys):
  {
    "title": string, SHORT — 3-7 words (max ~40 chars), specific and searchable, no filler words
    "category": exactly one of {categories}
    "tags": array of strings, each from {tags} (may be empty)
    "lessons": array of 1-3 SHORT imperative sentences - the reusable knowledge a dispatcher needs next time. Write them as commands ("Check X before Y"), never as a story.
    "sections": array of 1-6 section objects, each one of:
      {"type":"paragraph","heading":string,"content":string}
      {"type":"list","heading":string,"items":[string]}
      {"type":"table","heading":string,"rows":[[string,...]]}
      {"type":"links","heading":string,"targets":[existing card ids]}
    "links": array of existing card ids this card relates to (may be empty)
  }
- category and tags MUST come from the allowed lists above. Never invent new ones.
- links and links-section targets MUST be ids from the existing card list, or empty.
- "type" is always "case" (the server sets it).
- Keep section content concise; the lessons carry the important knowledge."""


def build_review_prompt(channel_name: str, sender: str, message_text: str,
                        result: dict, notes: str, existing_cards: list,
                        categories=None, tags=None) -> tuple:
    """(system, user) prompts for the card-writing AI call. Gives the model
    the message + classification + notes, the controlled vocabulary, and the
    existing card list (for link decisions) — spec section 3."""
    categories = categories or CATEGORIES
    tags = tags or TAGS
    # .replace, not .format — the prompt contains literal { } from the JSON
    # schema example, which str.format would try to interpret as placeholders.
    system = (REVIEW_SYSTEM_PROMPT
              .replace("{categories}", " | ".join(categories))
              .replace("{tags}", " | ".join(tags)))

    lines = ["Write the knowledge card for this reviewed message.", ""]
    lines.append(f"Channel: {channel_name or '?'}")
    if sender:
        lines.append(f"Sender: {sender}")
    lines.append(f"Driver message:\n{message_text or '(no text)'}")
    if result:
        chips = []
        for k in ("query_type", "requires_attention", "wait_10_minutes",
                  "alert_now"):
            if result.get(k):
                chips.append(f"{k}={result[k]}")
        if chips:
            lines.append(f"Classification: {'; '.join(chips)}")
        if result.get("reasoning"):
            lines.append(f"Classification reasoning: {result['reasoning']}")
    if _clean_text(notes, _MAX_NOTES):
        lines.append(f"User notes (treat as confirmed context): {notes}")
    if existing_cards:
        lines.append("\nExisting cards (ids you may link to):")
        for c in existing_cards[:40]:
            lines.append(f"- {c.get('id')}: {c.get('title')}")
    else:
        lines.append("\nExisting cards: none yet.")
    return system, "\n".join(lines)


REPAIR_PROMPT = ("Your previous reply was not valid JSON. Return ONLY one valid "
                 "JSON object matching the schema, with no markdown fences and "
                 "no commentary.")


MANUAL_SYSTEM_PROMPT = """You are Driver Assistant's knowledge librarian. You turn a user's description into knowledge card(s) as pure JSON.

Rules:
- Return ONLY one JSON object. No markdown fences, no commentary, no code blocks.
- If the description is ONE fact, rule or lesson, return a single card object (schema below).
- If the description contains SEVERAL DISTINCT facts, rules or lessons, return {"cards": [card, card, ...]} — one card per distinct fact. Never cram unrelated facts into one card, and never split one coherent rule into several cards.
- The card schema (exact keys):
  {
    "title": string, SHORT — 3-7 words (max ~40 chars), specific and searchable, no filler words
    "category": exactly one of {categories}
    "tags": array of strings, each from {tags} (may be empty)
    "lessons": array of 1-3 SHORT imperative sentences - the reusable knowledge a dispatcher needs next time. Write them as commands ("Check X before Y"), never as a story.
    "sections": array of 1-6 section objects, each one of:
      {"type":"paragraph","heading":string,"content":string}
      {"type":"list","heading":string,"items":[string]}
      {"type":"table","heading":string,"rows":[[string,...]]}
      {"type":"links","heading":string,"targets":[existing card ids]}
    "links": array of existing card ids this card relates to (may be empty)
  }
- category and tags MUST come from the allowed lists above. Never invent new ones.
- links and links-section targets MUST be ids from the existing card list, or empty.
- "type" is always "case" (the server sets it).
- Keep section content concise; the lessons carry the important knowledge."""


def build_manual_prompt(description: str, existing_cards: list,
                        categories=None, tags=None) -> tuple:
    """(system, user) prompts for manual card creation. Gives the model the
    description + controlled vocabulary + existing card list — spec section 3."""
    categories = categories or CATEGORIES
    tags = tags or TAGS
    system = (MANUAL_SYSTEM_PROMPT
              .replace("{categories}", " | ".join(categories))
              .replace("{tags}", " | ".join(tags)))

    lines = ["Write the knowledge card(s) for this description.",
             "One fact -> a single card object. Several distinct facts -> "
             '{"cards": [...]}.', ""]
    lines.append(f"Description:\n{_clean_text(description, _MAX_NOTES)}")
    if existing_cards:
        lines.append("\nExisting cards (ids you may link to):")
        for c in existing_cards[:40]:
            lines.append(f"- {c.get('id')}: {c.get('title')}")
    else:
        lines.append("\nExisting cards: none yet.")
    return system, "\n".join(lines)


UPDATE_SYSTEM_PROMPT = """You are Driver Assistant's knowledge librarian. You update an existing knowledge card with new information as pure JSON.

Rules:
- Return ONLY one JSON object. No markdown fences, no commentary, no code blocks.
- By default return ONE updated card object (schema below). If the notes ask to SPLIT the card, or the new information contains SEVERAL DISTINCT facts or lessons that each deserve their own card, return {"cards": [card, card, ...]} instead — one card per distinct fact, each following the schema. The server replaces the original card with these (the original is kept in trash, recoverable). Never split one coherent rule into several cards.
- The card schema (exact keys):
  {
    "title": string, SHORT — 3-7 words (max ~40 chars), specific and searchable, no filler words (keep or refine the existing title)
    "category": exactly one of {categories}
    "tags": array of strings, each from {tags} (may be empty)
    "lessons": array of 1-3 SHORT imperative sentences - the reusable knowledge a dispatcher needs next time. Write them as commands ("Check X before Y"), never as a story. Update if the new info changes what to do.
    "sections": array of 1-6 section objects, each one of:
      {"type":"paragraph","heading":string,"content":string}
      {"type":"list","heading":string,"items":[string]}
      {"type":"table","heading":string,"rows":[[string,...]]}
      {"type":"links","heading":string,"targets":[existing card ids]}
    "links": array of existing card ids this card relates to (may be empty)
  }
- category and tags MUST come from the allowed lists above. Never invent new ones.
- links and links-section targets MUST be ids from the existing card list, or empty.
- "type" is always "case" (the server keeps it).
- Keep section content concise; the lessons carry the important knowledge.
- Preserve the original knowledge unless the new info contradicts or extends it."""


def build_update_prompt(card: dict, notes: str, existing_cards: list,
                        categories=None, tags=None) -> tuple:
    """(system, user) prompts for card update. Gives the model the existing
    card + new notes + controlled vocabulary + existing card list."""
    categories = categories or CATEGORIES
    tags = tags or TAGS
    system = (UPDATE_SYSTEM_PROMPT
              .replace("{categories}", " | ".join(categories))
              .replace("{tags}", " | ".join(tags)))

    lines = ["Update the knowledge card with this new information.", ""]
    lines.append(f"Existing card title: {card.get('title') or '?'}")
    lines.append(f"Existing category: {card.get('category') or 'Other'}")
    lines.append(f"Existing lessons:")
    for lesson in card.get('lessons') or []:
        lines.append(f"- {lesson}")
    if card.get('sections'):
        lines.append("\nExisting sections:")
        for sec in card['sections'][:6]:
            if sec.get('type') == 'paragraph':
                lines.append(f"- [{sec.get('heading')}] {sec.get('content', '')[:200]}")
            elif sec.get('type') == 'list':
                lines.append(f"- [{sec.get('heading')}] {len(sec.get('items') or [])} items")
    lines.append(f"\nWhat's new (treat as confirmed context): {_clean_text(notes, _MAX_NOTES)}")
    if existing_cards:
        lines.append("\nExisting cards (ids you may link to):")
        for c in existing_cards[:40]:
            lines.append(f"- {c.get('id')}: {c.get('title')}")
    # Late-positioned split reminder: weak models follow recency, and the
    # system-prompt split rule alone is wording-sensitive (probe-verified).
    if has_split_intent(notes):
        lines.append("\n" + SPLIT_REMINDER)
    return system, "\n".join(lines)


SANITIZE_SYSTEM_PROMPT = """You are Driver Assistant's knowledge librarian. You merge or clean up knowledge cards that teach substantially the same thing, and return ONE merged card as pure JSON.

Rules:
- Return ONLY one JSON object. No markdown fences, no commentary, no code blocks.
- The card schema (exact keys):
  {
    "title": string, SHORT — 3-7 words (max ~40 chars), specific and searchable, no filler words (keep or refine the best existing title)
    "category": exactly one of {categories}
    "tags": array of strings, each from {tags} (may be empty)
    "lessons": array of 1-3 SHORT imperative sentences - the reusable knowledge a dispatcher needs next time. Write them as commands ("Check X before Y"), never as a story.
    "sections": array of 1-6 section objects, each one of:
      {"type":"paragraph","heading":string,"content":string}
      {"type":"list","heading":string,"items":[string]}
      {"type":"table","heading":string,"rows":[[string,...]]}
      {"type":"links","heading":string,"targets":[existing card ids]}
    "links": array of existing card ids this card relates to (may be empty)
  }
- category and tags MUST come from the allowed lists above. Never invent new ones.
- links and links-section targets MUST be ids from the existing card list, or empty.
- "type" is always "case" (the server keeps it).
- Keep section content concise; the lessons carry the important knowledge.
- NEVER lose information: every distinct fact from the input cards must survive in the merged card. Drop only pure repetition.
- If two cards contradict, prefer the more specific/recent one and say so in a paragraph section."""


def build_sanitize_prompt(cards: list, existing_cards: list = None,
                          categories=None, tags=None,
                          pending_updates: list = None) -> tuple:
    """(system, user) prompts for sanitize/merge: fold 2+ cards that teach the
    same thing into one clean card. The server previews the proposal before
    saving — nothing here is applied automatically. `pending_updates` (list
    of {card_id, machine, user, card} from hub.pending_updates) are inbox
    revisions that were never approved; they are listed as content to fold in
    so sanitizing a stale vault card cannot silently drop them."""
    categories = categories or CATEGORIES
    tags = tags or TAGS
    system = (SANITIZE_SYSTEM_PROMPT
              .replace("{categories}", " | ".join(categories))
              .replace("{tags}", " | ".join(tags)))

    def card_lines(c: dict) -> list:
        lines = []
        if c.get("lessons"):
            lines.append("Lessons:")
            for lesson in c.get("lessons") or []:
                lines.append(f"- {lesson}")
        if c.get("user_notes"):
            lines.append(f"Notes: {_clean_text(c.get('user_notes'), 400)}")
        for sec in (c.get("sections") or [])[:6]:
            if sec.get("type") == "paragraph":
                lines.append(f"- [{sec.get('heading')}] "
                             f"{_clean_text(sec.get('content'), 300)}")
            elif sec.get("type") == "list":
                lines.append(f"- [{sec.get('heading')}] "
                             + "; ".join(_clean_text(x, 100)
                                         for x in (sec.get("items") or [])[:8]))
            elif sec.get("type") == "table":
                lines.append(f"- [{sec.get('heading')}] table "
                             f"({len(sec.get('rows') or [])} rows)")
            elif sec.get("type") == "links":
                lines.append(f"- [{sec.get('heading')}] links")
        return lines

    lines = ["Merge these knowledge cards into ONE clean card.", ""]
    for i, c in enumerate(cards or [], 1):
        lines.append(f"--- Card {i}: {c.get('title') or '(untitled)'} "
                     f"[{c.get('category') or 'Other'}] ---")
        lines.extend(card_lines(c))
    pending = pending_updates or []
    if pending:
        lines.append("\nPending updates (pushed but NOT yet approved — fold "
                     "their content into the merged card so it is not lost):")
        for i, p in enumerate(pending, 1):
            c = p.get("card") or {}
            who = p.get("user") or p.get("machine") or "unknown"
            lines.append(f"--- Pending update {i} for card "
                         f"{p.get('card_id') or '(unknown)'} (by {who}) ---")
            lines.append(f"Title: {c.get('title') or '(untitled)'}")
            lines.extend(card_lines(c))
    pool = existing_cards or []
    if pool:
        lines.append("\nExisting cards (ids you may link to):")
        for c in pool[:40]:
            lines.append(f"- {c.get('id')}: {c.get('title')}")
    return system, "\n".join(lines)