"""Vault change log — who did what, when.

`log_change` appends one entry (created | updated | deleted) to
<vault>/changelog.json (a JSON array, atomic write, capped at the newest
_MAX_LOG_ENTRIES). Best-effort: a broken or missing log must never fail a
card save. `ai_log_meta` carries the model reply shape + truncated raw
response for auditing what the AI actually returned.
"""
import json
import os
import time
import uuid

from .vault_store import _write_json, vault_dir

_MAX_LOG_ENTRIES = 500


def _changelog_path() -> str:
    return os.path.join(vault_dir(), "changelog.json")


_MAX_LOG_RESPONSE = 6000


def ai_log_meta(raw: str, shape: str, repaired: bool = False) -> dict:
    """Changelog metadata for an AI card-writing reply: the reply SHAPE
    (single | batch | raw-fallback) plus the raw response (truncated), so the
    log UI can show what the model actually returned."""
    text = str(raw or "")
    meta = {"shape": shape, "repaired": bool(repaired), "chars": len(text)}
    if text:
        meta["response"] = text[:_MAX_LOG_RESPONSE]
    return meta


def log_change(action: str, card_id: str, user_name: str = "",
               detail: str = "", title: str = "",
               ai: dict | None = None) -> dict:
    """Append one entry to the vault change log: who did what, when.

    Actions: created | updated | deleted. Best-effort — a broken or missing
    log must never fail a card save. Capped at the newest 500 entries.
    `ai` optionally carries the model reply shape + raw response (see
    ai_log_meta) for auditing what the AI actually returned.
    """
    entry = {
        "id": uuid.uuid4().hex[:12],
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": action,
        "card_id": card_id,
        "title": title,
        "user": user_name,
        "detail": detail,
    }
    if ai:
        entry["ai"] = ai
    try:
        os.makedirs(vault_dir(), exist_ok=True)
        entries: list = []
        path = _changelog_path()
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    entries = [e for e in data if isinstance(e, dict)]
            except Exception:
                entries = []
        entries.append(entry)
        if len(entries) > _MAX_LOG_ENTRIES:
            entries = entries[-_MAX_LOG_ENTRIES:]
        _write_json(path, entries)
    except Exception:
        pass  # the log is best-effort; never break a card save
    return entry


def read_changelog(limit: int = 50) -> list:
    """Change log entries, newest first. Fail-safe: [] when missing/broken."""
    try:
        path = _changelog_path()
        if not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            return []
        entries = [e for e in data if isinstance(e, dict)]
        # file order = append order (oldest first). Stable sort by ts keeps
        # ties in append order; reversing puts newest (and newest of ties)
        # first.
        entries.sort(key=lambda e: e.get("ts") or "")
        entries.reverse()
        return entries[:max(1, limit)]
    except Exception:
        return []


def find_changelog_entry(entry_id: str) -> dict | None:
    """Locate one changelog entry by id — used by the log UI to fetch the
    full model reply behind a 'show response' click."""
    try:
        path = _changelog_path()
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            return None
        for e in data:
            if isinstance(e, dict) and e.get("id") == entry_id:
                return e
    except Exception:
        pass
    return None