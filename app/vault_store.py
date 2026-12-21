"""Vault storage — paths, deterministic ids, manifest, atomic IO, card CRUD,
trash and the derived index.

This module holds the WHOLE card+manifest+index store so the write sequence
stays atomic-ish (03-knowledge H2 — do not split manifest IO away from card
IO): `_write_json` is the durability primitive (temp file + replace) for
every JSON file in the vault, and `save_card` writes card + derived HTML +
manifest + index in one place.

VAULT_DIR SEAM (03-knowledge H1, 03-TARGET-STRUCTURE §4 rule 4): the
`VAULT_DIR` below is only the import-time initial value. The single source
of truth at runtime is the facade global `knowledge.VAULT_DIR` — tests do
`knowledge.VAULT_DIR = <tmpdir>` (7 sites in 6 files), so `vault_dir()`
reads the FACADE's global at CALL TIME via a lazy import (no top-level
cycle: knowledge -> vault_store). The facade re-exports this module's
`VAULT_DIR`, so both attributes are the same object until a test repoints
`knowledge.VAULT_DIR`.
"""
import html
import json
import os
import re
import time
import uuid

from . import config
from .vault_render import render_card_document

# Vault location — DATA_DIR honours the DA_DATA_DIR override (tests, unusual
# installs). VAULT_DIR is a module global so tests can repoint it: the facade
# `knowledge.py` re-exports this name and `vault_dir()` reads the facade's
# global at call time (see the module docstring).
VAULT_DIR = os.path.join(config.DATA_DIR, "knowledge")
CARDS_DIRNAME = "cards"


# ---------------------------------------------------------------- paths

def vault_dir() -> str:
    """Single access point to the vault root.

    Reads `knowledge.VAULT_DIR` AT CALL TIME (never cached at import) so the
    test seam `knowledge.VAULT_DIR = <tmpdir>` is observed by every path
    helper. The lazy import avoids the top-level cycle knowledge -> vault_store.
    """
    from . import knowledge
    return knowledge.VAULT_DIR


def cards_dir() -> str:
    return os.path.join(vault_dir(), CARDS_DIRNAME)


def _card_path(card_id: str) -> str:
    return os.path.join(cards_dir(), f"{card_id}.json")


def _html_path(card_id: str) -> str:
    return os.path.join(cards_dir(), f"{card_id}.html")


def _manifest_path() -> str:
    return os.path.join(vault_dir(), "vault.json")


# ---------------------------------------------------------------- ids

def slugify(text: str, max_len: int = 60) -> str:
    """Deterministic slug: lowercase, alphanumerics and dashes only.
    "22933_Tymir DeWitt AU" -> "22933-tymir-dewitt-au". Empty -> "untitled"."""
    s = re.sub(r"[^a-z0-9]+", "-", str(text or "").lower())
    s = s.strip("-")
    s = re.sub(r"-{2,}", "-", s)
    if max_len and len(s) > max_len:
        s = s[:max_len].rstrip("-")
    return s or "untitled"


def case_card_id(channel_name: str, channel_id: str, ts: str) -> str:
    """Deterministic id for a reviewed message — the same message on two
    instances yields the same id, so hub sync merges naturally."""
    slug = slugify(channel_name or channel_id or "channel")
    ts_clean = re.sub(r"[^0-9.]", "", str(ts or "")) or "0"
    return f"case-{slug}--{ts_clean}"


def pattern_card_id(title: str, existing_ids) -> str:
    """Deterministic id for a pattern card, de-duplicated against existing
    ids (pattern-<slug>, pattern-<slug>-2, ...)."""
    base = f"pattern-{slugify(title)}"
    cand = base
    n = 2
    while cand in existing_ids:
        cand = f"{base}-{n}"
        n += 1
    return cand


# ---------------------------------------------------------------- manifest

def _empty_manifest() -> dict:
    # Lazy import: vault_validate imports slugify/case_card_id from this
    # module, so a top-level vault_store -> vault_validate edge would cycle.
    from .vault_validate import CATEGORIES, TAGS, SECTION_TYPES, CARD_TYPES
    return {
        "id": uuid.uuid4().hex,
        "version": 1,
        "schema": {
            "categories": list(CATEGORIES),
            "tags": list(TAGS),
            "section_types": list(SECTION_TYPES),
            "card_types": list(CARD_TYPES),
        },
        "cards": {},
    }


def load_manifest() -> dict:
    """Read vault.json; auto-create an empty manifest when missing. A corrupt
    manifest is never fatal — a fresh one is rebuilt from the card files."""
    path = _manifest_path()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                m = json.load(f)
            if isinstance(m, dict) and isinstance(m.get("cards"), dict):
                return m
        except Exception:
            pass
    m = _empty_manifest()
    _rebuild_manifest_from_files(m)
    save_manifest(m)
    return m


def _rebuild_manifest_from_files(m: dict) -> None:
    """Recover the manifest index from the card files on disk."""
    d = cards_dir()
    if not os.path.isdir(d):
        return
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(d, name), "r", encoding="utf-8") as f:
                card = json.load(f)
            if isinstance(card, dict) and card.get("id"):
                m["cards"][card["id"]] = _manifest_entry(card)
        except Exception:
            continue


def _manifest_entry(card: dict) -> dict:
    """The light index kept in vault.json per card (spec section 1):
    {id, title, category, tags, lessons, links, status, updated} + type."""
    return {
        "id": card.get("id", ""),
        "type": card.get("type", "case"),
        "title": card.get("title", ""),
        "category": card.get("category", "Other"),
        "tags": list(card.get("tags") or []),
        "lessons": list(card.get("lessons") or []),
        "links": list(card.get("links") or []),
        "status": card.get("status", "approved"),
        "updated": card.get("updated", ""),
    }


def save_manifest(m: dict) -> None:
    """Atomic write (temp + replace) so a crash never leaves a half file."""
    _write_json(_manifest_path(), m)


def _write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, path)


def ensure_vault() -> dict:
    """Create the vault folders if missing; return the manifest."""
    os.makedirs(cards_dir(), exist_ok=True)
    return load_manifest()


# ---------------------------------------------------------------- cards

def list_cards() -> list:
    """All cards (manifest index, newest-updated first)."""
    m = load_manifest()
    cards = list(m.get("cards", {}).values())
    cards.sort(key=lambda c: (c.get("updated") or "", c.get("title") or ""),
                reverse=True)
    return cards


# Shared-tag edges: a tag held by too many cards would turn into a hairball
# instead of a cluster, so such hubs are skipped.
_MAX_TAG_HUB = 12


def graph_data(m: dict) -> dict:
    """Nodes + edges for the graph view, derived from the manifest only
    (never from HTML — the AI path keeps links as card ids): explicit link
    edges (kind 'link') plus faint shared-tag associations (kind 'tag').
    Each node carries its degree so the view can size it."""
    cards = [c for c in m.get("cards", {}).values() if c.get("id")]
    ids = {c.get("id", "") for c in cards}
    degree = {c.get("id", ""): 0 for c in cards}
    edges: list = []
    seen: set = set()

    def add_edge(a: str, b: str, kind: str) -> None:
        key = tuple(sorted((a, b)))
        if key in seen or a == b:
            return
        seen.add(key)
        edges.append({"source": a, "target": b, "kind": kind})
        degree[a] += 1
        degree[b] += 1

    for c in cards:
        cid = c.get("id", "")
        for t in c.get("links") or []:
            if t in ids:
                add_edge(cid, t, "link")

    by_tag: dict = {}
    for c in cards:
        for tag in c.get("tags") or []:
            by_tag.setdefault(tag, []).append(c.get("id", ""))
    for group in by_tag.values():
        group = [i for i in group if i in ids]
        if len(group) < 2 or len(group) > _MAX_TAG_HUB:
            continue
        for a in range(len(group)):
            for b in range(a + 1, len(group)):
                add_edge(group[a], group[b], "tag")

    nodes = [{"id": c.get("id", ""), "title": c.get("title", ""),
              "category": c.get("category", "Other"),
              "tags": c.get("tags") or [],
              "status": c.get("status", "approved"),
              "degree": degree.get(c.get("id", ""), 0)} for c in cards]
    return {"ok": True, "nodes": nodes, "edges": edges}


def short_title(title: str, limit: int = 48) -> str:
    """Title trimmed for display (graph labels, MCP listings) — keeps tiles
    short and tidy. The full title stays available via read_card."""
    t = " ".join(str(title or "").split())
    return t if len(t) <= limit else t[:limit - 1].rstrip() + "…"


def read_card(card_id: str):
    """Full card from its JSON file, or None."""
    path = _card_path(card_id)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            card = json.load(f)
        return card if isinstance(card, dict) else None
    except Exception:
        return None


def save_card(card: dict) -> dict:
    """Write the canonical JSON, the derived HTML view, update the manifest
    and regenerate the vault index. Returns the saved card."""
    card_id = card.get("id") or ""
    if not card_id:
        raise ValueError("card id is required")
    os.makedirs(cards_dir(), exist_ok=True)
    # Full-precision timestamp for hub sync: `updated` is a day, but pull
    # needs to know which version is newer when two machines touched a card.
    card["updated_ts"] = time.time()
    _write_json(_card_path(card_id), card)
    try:
        with open(_html_path(card_id), "w", encoding="utf-8") as f:
            f.write(render_card_document(card, _id_title_map()))
    except Exception:
        pass  # derived view is best-effort; JSON is the source of truth
    m = load_manifest()
    m.setdefault("cards", {})[card_id] = _manifest_entry(card)
    save_manifest(m)
    regenerate_index()
    return card


def delete_card(card_id: str) -> bool:
    """Remove card JSON + derived HTML + manifest entry. True if removed."""
    removed = False
    for path in (_card_path(card_id), _html_path(card_id)):
        try:
            if os.path.exists(path):
                os.remove(path)
                removed = True
        except Exception:
            pass
    m = load_manifest()
    if m.get("cards", {}).pop(card_id, None) is not None:
        removed = True
        save_manifest(m)
        regenerate_index()
    return removed


# ---------------------------------------------------------------- trash

def trash_dir() -> str:
    return os.path.join(vault_dir(), "trash")


def backup_card(card: dict) -> bool:
    """Keep a copy of a card in <vault>/trash before it is removed by a
    sanitize merge — merged-away originals stay reversible. Best-effort."""
    if not isinstance(card, dict) or not card.get("id"):
        return False
    try:
        d = trash_dir()
        os.makedirs(d, exist_ok=True)
        safe = "".join(c for c in str(card["id"]) if c.isalnum() or c in "-_.")[:120]
        _write_json(os.path.join(d, f"{safe}.json"), card)
        return True
    except Exception:
        return False


def list_trash() -> list:
    """Ids + titles of trashed card backups, newest first (best-effort)."""
    d = trash_dir()
    out = []
    if not os.path.isdir(d):
        return out
    for name in os.listdir(d):
        if not name.endswith(".json"):
            continue
        card = _read_card_json(os.path.join(d, name))
        if card:
            out.append({"id": card.get("id", ""), "title": card.get("title", "")})
    out.sort(key=lambda c: c.get("id") or "")
    return out


def restore_card(card_id: str):
    """Bring a trashed card backup back into the vault. Returns the restored
    card, or None when nothing in the trash matches `card_id`."""
    d = trash_dir()
    if not os.path.isdir(d):
        return None
    wanted = str(card_id or "").strip()
    safe = "".join(c for c in wanted if c.isalnum() or c in "-_.")[:120]
    path = os.path.join(d, f"{safe}.json")
    card = _read_card_json(path)
    if card is None or card.get("id") != wanted:
        # fall back: scan the trash for a backup with the matching id
        card = None
        for name in os.listdir(d):
            if not name.endswith(".json"):
                continue
            cand = _read_card_json(os.path.join(d, name))
            if cand and cand.get("id") == wanted:
                card, path = cand, os.path.join(d, name)
                break
    if not card:
        return None
    saved = save_card(card)
    try:
        os.remove(path)
    except Exception:
        pass  # the card is back; a leftover backup copy is harmless
    return saved


def _read_card_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            card = json.load(f)
        return card if isinstance(card, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------- index

def _id_title_map() -> dict:
    """card id -> title (for rendering link sections)."""
    return {c.get("id", ""): c.get("title", "")
            for c in load_manifest().get("cards", {}).values()}


def regenerate_index() -> None:
    """Derived list view (vault index.html), regenerated on every change."""
    try:
        rows = []
        for c in list_cards():
            tags = " ".join(c.get("tags") or [])
            lessons = " ".join(c.get("lessons") or [])[:200]
            rows.append(
                f"<li><a href=\"cards/{html.escape(c.get('id', ''))}.html\">"
                f"{html.escape(c.get('title', ''))}</a> "
                f"<span class='cat'>{html.escape(c.get('category', ''))}</span> "
                f"<span class='tags'>{html.escape(tags)}</span> "
                f"<span class='date'>{html.escape(c.get('updated', ''))}</span>"
                f"<div class='lessons'>{html.escape(lessons)}</div></li>")
        doc = ("<!DOCTYPE html><html><head><meta charset='utf-8'>"
               "<title>Driver Assistant — Knowledge Vault</title><style>"
               "body{font:14px/1.5 'Segoe UI',sans-serif;margin:24px;}"
               "li{margin-bottom:10px}.cat{color:#4f8cff;font-size:12px}"
               ".tags{color:#8b98b3;font-size:12px}.date{color:#8b98b3;"
               "font-size:12px}.lessons{color:#555;font-size:13px}"
               "</style></head><body><h1>Knowledge Vault</h1><ul>"
               + "\n".join(rows) + "</ul></body></html>")
        with open(os.path.join(vault_dir(), "index.html"), "w",
                  encoding="utf-8") as f:
            f.write(doc)
    except Exception:
        pass  # derived view is best-effort
