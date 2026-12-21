"""Validation — controlled vocabulary, field caps, canonical card schema.

CATEGORIES/TAGS/SECTION_TYPES/CARD_TYPES are the controlled vocabulary: the
prompts give the AI exactly these lists and validation keeps cards inside
them — consistent vocabulary is what makes keyword retrieval work.
Categories mirror the dispatch departments.

validate_card NEVER raises: bad fields degrade (category -> Other, dead links
dropped, unknown section types dropped) and its return has EXACTLY the 16
canonical keys — anything else the AI supplied is dropped. Ids/status/origin/
updated are stamped by the callers (vault_ai), never taken from the AI.
fallback_card keeps the knowledge from non-JSON AI output instead of losing
it (a minimal card with the raw message and user notes as paragraphs).
"""
import re
import time

from .vault_store import case_card_id, slugify

# Controlled vocabulary. The prompt gives the AI exactly these lists, and
# validation keeps cards inside them — consistent vocabulary is what makes
# keyword retrieval work. Categories mirror the dispatch departments.
CATEGORIES = ["Dispatch", "Maintenance", "ELD", "Driver Rep", "Safety",
              "Onboarding Team", "Afterhours", "Payment", "Onboarding", "Other"]
TAGS = ["load", "unload", "lumper", "payment", "detention", "tarp", "reefer",
        "breakdown", "maintenance", "paperwork", "scheduling", "dispatch",
        "driver", "customer", "safety", "hazmat", "route", "etdr", "hrs",
        "fuel", "tires", "permit", "insurance", "tracking", "etc"]

SECTION_TYPES = ("paragraph", "list", "table", "links")
CARD_TYPES = ("case", "pattern", "driver")

# Field caps — generous but bounded, keeps prompt injection predictable.
_MAX_TITLE = 120
_MAX_LESSON = 200
_MAX_NOTES = 2000
_MAX_CONTENT = 2000
_MAX_ITEMS = 8
_MAX_ROWS = 8
_MAX_CELLS = 8
_MAX_CELL = 200
_MAX_SECTIONS = 8
_MAX_TAGS = 6


def _clean_text(value, max_len: int) -> str:
    s = re.sub(r"\s+", " ", str(value or "")).strip()
    return s[:max_len]


def _clean_tags(value, allowed) -> list:
    """Keep only known vocabulary tags, lowercased, de-duplicated, capped."""
    out: list = []
    if not isinstance(value, list):
        return out
    for t in value:
        s = slugify(str(t or ""), 30)
        if s and s != "untitled" and s in allowed and s not in out:
            out.append(s)
        if len(out) >= _MAX_TAGS:
            break
    return out


def _clean_lessons(value) -> list:
    out: list = []
    if not isinstance(value, list):
        return out
    for item in value:
        s = _clean_text(item, _MAX_LESSON)
        if s:
            out.append(s)
        if len(out) >= 3:  # lessons are the injection unit — hard cap of 3
            break
    return out


def _clean_sections(value, existing_ids) -> list:
    """Validate sections per type; unknown section types are dropped, link
    targets restricted to existing card ids (dead links dropped)."""
    out: list = []
    if not isinstance(value, list):
        return out
    for sec in value:
        if not isinstance(sec, dict):
            continue
        kind = str(sec.get("type") or "").lower()
        if kind not in SECTION_TYPES:
            continue
        heading = _clean_text(sec.get("heading"), 100)
        if kind == "paragraph":
            content = _clean_text(sec.get("content"), _MAX_CONTENT)
            if content:
                out.append({"type": "paragraph", "heading": heading,
                            "content": content})
        elif kind == "list":
            items = [_clean_text(i, _MAX_CELL)
                     for i in (sec.get("items") or [])[:_MAX_ITEMS]
                     if isinstance(i, (str, int, float))]
            items = [i for i in items if i]
            if items:
                out.append({"type": "list", "heading": heading, "items": items})
        elif kind == "table":
            rows = []
            for row in (sec.get("rows") or [])[:_MAX_ROWS]:
                if not isinstance(row, list):
                    continue
                cells = [_clean_text(c, _MAX_CELL) for c in row[:_MAX_CELLS]]
                cells = [c for c in cells if c]
                if cells:
                    rows.append(cells)
            if rows:
                out.append({"type": "table", "heading": heading, "rows": rows})
        elif kind == "links":
            targets = []
            for t in (sec.get("targets") or [])[:_MAX_ITEMS]:
                t = str(t or "").strip()
                if t in existing_ids and t not in targets:
                    targets.append(t)
            if targets:
                out.append({"type": "links", "heading": heading,
                            "targets": targets})
        if len(out) >= _MAX_SECTIONS:
            break
    return out


def validate_card(raw: dict, existing_ids=None, categories=None,
                  tags=None) -> dict:
    """Normalize an AI/user-supplied card into the canonical schema.
    Never raises — bad fields degrade (category -> Other, dead links dropped,
    unknown section types dropped). Ids/status/origin/updated are set by the
    caller, not the AI."""
    raw = raw if isinstance(raw, dict) else {}
    existing_ids = set(existing_ids or [])
    categories = categories or CATEGORIES
    tags = set(tags or TAGS)

    card_type = str(raw.get("type") or "case").lower()
    if card_type not in CARD_TYPES:
        card_type = "case"
    category = _clean_text(raw.get("category"), 40)
    # case-insensitive match onto the canonical vocabulary
    canonical = next((c for c in categories if c.lower() == category.lower()),
                     "Other")
    links = [str(t).strip() for t in (raw.get("links") or [])
             if isinstance(t, (str, int)) and str(t).strip() in existing_ids]
    # de-duplicate, keep order
    seen = set()
    links = [x for x in links if not (x in seen or seen.add(x))]

    return {
        "id": str(raw.get("id") or ""),
        "type": card_type,
        "title": _clean_text(raw.get("title"), _MAX_TITLE),
        "category": canonical,
        "driver": _clean_text(raw.get("driver"), 80),
        "channel": _clean_text(raw.get("channel"), 120),
        "tags": _clean_tags(raw.get("tags"), tags),
        "lessons": _clean_lessons(raw.get("lessons")),
        "sections": _clean_sections(raw.get("sections"), existing_ids),
        "links": links,
        "user_notes": _clean_text(raw.get("user_notes"), _MAX_NOTES),
        "origin": _clean_text(raw.get("origin"), 40) or "local",
        "status": ("pending" if str(raw.get("status") or "").lower() == "pending"
                   else "approved"),
        "updated": _clean_text(raw.get("updated"), 10) or time.strftime("%Y-%m-%d"),
        # Who stamped the card — set by the server from the Settings user name
        # (forward-compatible with a centralized hub: every change is attributable).
        "created_by": _clean_text(raw.get("created_by"), 80),
        "updated_by": _clean_text(raw.get("updated_by"), 80),
    }


def fallback_card(message_text: str, user_notes: str, channel_name: str,
                  channel_id: str, ts: str) -> dict:
    """Non-JSON AI output: keep the knowledge rather than lose it — a minimal
    card with the raw message (and the user's notes) as one paragraph."""
    return {
        "id": case_card_id(channel_name, channel_id, ts),
        "type": "case",
        "title": _clean_text(message_text, _MAX_TITLE) or "Reviewed message",
        "category": "Other",
        "driver": "",
        "channel": _clean_text(channel_name or channel_id, 120),
        "tags": [],
        "lessons": [],
        "sections": (
            [{"type": "paragraph", "heading": "Message",
              "content": _clean_text(message_text, _MAX_CONTENT)}]
            if _clean_text(message_text, _MAX_CONTENT) else [])
            + ([{"type": "paragraph", "heading": "User notes",
                 "content": _clean_text(user_notes, _MAX_CONTENT)}]
               if _clean_text(user_notes, _MAX_CONTENT) else []),
        "links": [],
        "user_notes": _clean_text(user_notes, _MAX_NOTES),
        "origin": "local",
        "status": "approved",
        "updated": time.strftime("%Y-%m-%d"),
    }