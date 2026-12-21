"""Server-side AI card writes + model-output JSON parsing.

The write helpers are shared by the MCP server and the in-app knowledge
agent, so BOTH entry points enforce identical safety: JSON-only input,
controlled vocabulary, server-assigned ids/status/origin, reversible updates
(old version -> trash first). `parse_ai_json` extracts the first {...} block
from model output (markdown fences stripped); its error strings are a rebuild
contract — the log/UI display them verbatim. `manual_cards` normalizes batch
creation output (single object or {"cards": [...]}) and caps the batch.
"""
import json
import re
import time

from .vault_store import (backup_card, load_manifest, read_card, save_card,
                          slugify)
from .vault_validate import validate_card

# ---------------------------------------------------------------- AI card writes
# Shared by the MCP server and the in-app knowledge agent, so BOTH entry
# points enforce identical safety: JSON-only input, controlled vocabulary,
# server-assigned ids/status/origin, reversible updates (old version -> trash).

_RESERVED_CARD_FIELDS = {"id", "status", "origin", "created_by", "updated_by",
                         "updated", "updated_ts"}


def new_card_id(card_type: str, title: str, existing_ids) -> str:
    """Server-assigned card id: <type>-<slug>, de-duplicated (-2, -3...)."""
    base = f"{card_type}-{slugify(title)}"
    cand = base
    n = 2
    while cand in existing_ids:
        cand = f"{base}-{n}"
        n += 1
    return cand


def create_card_from_ai(raw: dict, user_name: str = "") -> dict:
    """Validate + stamp + save a card produced by an AI (JSON dict).

    Ids, status and origin are SERVER-ASSIGNED — the AI never supplies them.
    Raises ValueError with a clear reason when the card is unusable.
    """
    if not isinstance(raw, dict):
        raise ValueError("card must be a JSON object")
    existing = set(load_manifest().get("cards", {}).keys())
    clean = validate_card(raw, existing_ids=existing)
    if not clean.get("title"):
        raise ValueError("title is required")
    clean["id"] = new_card_id(clean.get("type") or "case",
                              clean.get("title", ""), existing)
    clean["updated"] = time.strftime("%Y-%m-%d")
    clean["created_by"] = user_name
    clean["updated_by"] = user_name
    clean["status"] = "approved"  # server owns status; never from the AI
    return save_card(clean)


def update_card_from_ai(card_id: str, raw: dict, user_name: str = "") -> dict:
    """Merge AI-provided fields onto an existing card and save.

    Untouched fields keep their values; reserved fields stay server-owned.
    The old version is backed up to trash FIRST, so the change is reversible.
    Raises ValueError when the card or payload is unusable.
    """
    cid = str(card_id or "").strip()
    existing = read_card(cid)
    if existing is None:
        raise ValueError(f"card not found: {card_id}")
    if not isinstance(raw, dict):
        raise ValueError("card must be a JSON object")
    backup_card(existing)  # reversible: keep the old version
    merged = dict(existing)
    for k, v in raw.items():
        if k not in _RESERVED_CARD_FIELDS:
            merged[k] = v
    existing_ids = set(load_manifest().get("cards", {}).keys())
    clean = validate_card(merged, existing_ids=existing_ids)
    clean["id"] = cid
    clean["updated"] = time.strftime("%Y-%m-%d")
    clean["created_by"] = existing.get("created_by") or user_name
    clean["updated_by"] = user_name
    clean["status"] = existing.get("status") or "approved"
    return save_card(clean)


# ---------------------------------------------------------------- AI parsing

_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def parse_ai_json(raw: str):
    """Extract a JSON object from model output: strip markdown fences, take
    the first {...} block. Returns (obj, error) — error is None on success."""
    text = str(raw or "").strip()
    m = _JSON_FENCE.search(text)
    if m:
        text = m.group(1).strip()
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            return None, "no JSON object found in the model output"
        text = text[start:end + 1]
    try:
        obj = json.loads(text)
    except Exception as e:
        return None, f"invalid JSON: {e}"
    if not isinstance(obj, dict):
        return None, "model output was not a JSON object"
    return obj, None


_MAX_MANUAL_CARDS = 6


def manual_cards(obj) -> list:
    """Normalize manual-creation AI output into a list of raw card dicts.

    Accepts a single card object or {"cards": [...]}; caps the batch so a
    rambling description can't spawn dozens of cards. Garbage in -> []."""
    if not isinstance(obj, dict):
        return []
    cards = obj.get("cards")
    if isinstance(cards, list):
        raws = [c for c in cards if isinstance(c, dict)]
    else:
        raws = [obj]
    return raws[:_MAX_MANUAL_CARDS]