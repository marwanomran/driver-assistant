"""Knowledge Vault — a case-by-case knowledge base built from reviewed messages.

Design (locked in specs/knowledge-vault.md):
  * JSON is the source of truth. The AI reads/writes pure JSON; HTML is a
    derived view rendered deterministically by the functions below.
  * The AI NEVER writes markup. It fills a card schema; render_paragraph /
    render_list / render_table / render_links turn it into HTML.
  * `lessons` (1-3 short imperatives) is the unit of injection into
    classification and reply suggestions.
  * Local-first: the vault lives in DATA_DIR/knowledge next to app.db.
    Updates never touch it; every write is atomic (temp file + replace).
  * Forward-compatible with a future centralized hub: deterministic card
    ids (same message on two instances -> same id), plain JSON files, and
    `origin` + `status` fields on every card. Retrieval is local and
    fail-safe — the vault being missing/broken must never affect the
    pipeline.
"""
import html
import json
import os
import re
import time
import uuid

from . import config

# Vault location — DATA_DIR honours the DA_DATA_DIR override (tests, unusual
# installs). VAULT_DIR is a module global so tests can repoint it.
VAULT_DIR = os.path.join(config.DATA_DIR, "knowledge")
CARDS_DIRNAME = "cards"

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

# Retrieval tuning (spec section 5).
SMALL_VAULT_LIMIT = 20      # <= this many approved cards: inject ALL lessons
TOP_K = 3                   # larger vaults: top-3 keyword retrieval
MAX_INJECTION_CHARS = 600   # bounded so small local models stay happy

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

_STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "to", "of", "in", "for",
    "on", "at", "it", "its", "and", "or", "we", "i", "you", "your", "my",
    "this", "that", "his", "her", "they", "he", "she", "not", "no", "yes",
    "do", "does", "did", "can", "could", "will", "just", "so", "but", "with",
    "from", "by", "as", "be", "been", "has", "have", "had", "what", "when",
    "where", "how", "who", "why", "any", "all", "out", "up", "if", "then",
    "than", "now", "here", "there", "some", "one", "about", "into", "like",
}


# ---------------------------------------------------------------- paths

def vault_dir() -> str:
    return VAULT_DIR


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


def _read_card_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            card = json.load(f)
        return card if isinstance(card, dict) else None
    except Exception:
        return None


# ---------------------------------------------------------------- change log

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


# ---------------------------------------------------------------- validation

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


# ---------------------------------------------------------------- renderers
# The AI never writes markup — these functions deterministically produce it.

def render_paragraph(heading: str, content: str) -> str:
    h = f"<h3>{html.escape(heading)}</h3>" if heading else ""
    return f"{h}<p>{html.escape(content)}</p>"


def render_list(heading: str, items, ordered: bool = False) -> str:
    h = f"<h3>{html.escape(heading)}</h3>" if heading else ""
    tag = "ol" if ordered else "ul"
    body = "".join(f"<li>{html.escape(str(i))}</li>" for i in (items or []))
    return f"{h}<{tag}>{body}</{tag}>"


def render_table(heading: str, rows) -> str:
    h = f"<h3>{html.escape(heading)}</h3>" if heading else ""
    trs = []
    for row in (rows or []):
        tds = "".join(f"<td>{html.escape(str(c))}</td>" for c in (row or []))
        trs.append(f"<tr>{tds}</tr>")
    return f"{h}<table>{''.join(trs)}</table>"


def render_links(heading: str, targets, title_of=None, link_prefix: str = "") -> str:
    """Card-id links. `link_prefix` is "" for standalone HTML documents
    (links to sibling .html files) or "#" for in-app fragments (the UI
    intercepts clicks on [data-card] and opens the card panel)."""
    h = f"<h3>{html.escape(heading)}</h3>" if heading else ""
    title_of = title_of or {}
    items = []
    for t in (targets or []):
        label = title_of.get(t, t)
        items.append(
            f"<li><a data-card=\"{html.escape(t)}\" "
            f"href=\"{html.escape(link_prefix + t + '.html')}\">{html.escape(label)}</a></li>")
    return f"{h}<ul class=\"kv-links\">{''.join(items)}</ul>"


# Machine provenance sections (source file names, evidence timestamps) are
# kept in the card JSON — the MCP/AI reads them via read_card — but skipped
# in the human HTML view so people don't see the raw internals.
HIDDEN_SECTION_HEADINGS = {"source"}


def render_sections(sections, title_of=None, link_prefix: str = "") -> str:
    out = []
    for sec in sections or []:
        kind = sec.get("type")
        if str(sec.get("heading", "")).strip().lower() in HIDDEN_SECTION_HEADINGS:
            continue  # provenance: JSON keeps it for AI/MCP, HTML hides it
        if kind == "paragraph":
            out.append(render_paragraph(sec.get("heading", ""),
                                        sec.get("content", "")))
        elif kind == "list":
            out.append(render_list(sec.get("heading", ""), sec.get("items", "")))
        elif kind == "table":
            out.append(render_table(sec.get("heading", ""), sec.get("rows", "")))
        elif kind == "links":
            out.append(render_links(sec.get("heading", ""), sec.get("targets", ""),
                                    title_of, link_prefix))
    return "\n".join(out)


def reference_context(card_id: str, links=None) -> tuple:
    """Build (cards_of, backlinks) for the rich Reference section.

    cards_of: id -> full card dict, for the outgoing targets whose content is
    shown inline. backlinks: ids of cards whose `links` include card_id."""
    cards_of = {}
    for t in (links or []):
        tgt = read_card(t)
        if isinstance(tgt, dict):
            cards_of[t] = tgt
    backlinks = []
    try:
        mcards = load_manifest().get("cards", {})
        for cid, c in mcards.items():
            if cid != card_id and card_id in (c.get("links") or []):
                backlinks.append(cid)
    except Exception:
        pass
    return cards_of, backlinks


def _ref_anchor(tid, label, link_prefix, cat="", kind=""):
    chips = ""
    if cat:
        chips += f" <span class=\"kv-cat\">{html.escape(cat)}</span>"
    if kind:
        chips += f" <span class=\"kv-meta\">{html.escape(kind)}</span>"
    return (f"<a data-card=\"{html.escape(tid)}\" "
            f"href=\"{html.escape(link_prefix + tid + '.html')}\">"
            f"{html.escape(label)}</a>{chips}")


def _render_reference_section(card, title_of, link_prefix, cards_of):
    """Outgoing links as a rich "Reference" list: each target shows its title
    (clickable), category/kind chips, lessons and detail content inline."""
    targets = card.get("links") or []
    if not targets:
        return ""
    title_of = title_of or {}
    items = []
    for t in targets:
        tgt = (cards_of or {}).get(t)
        label = title_of.get(t) or (tgt.get("title") if tgt else "") or t
        cat = tgt.get("category", "") if tgt else ""
        kind = tgt.get("kind", "") if tgt else ""
        content = ""
        if tgt:
            lessons = tgt.get("lessons") or []
            if lessons:
                content += ("<ul>" + "".join(
                    f"<li>{html.escape(str(x))}</li>" for x in lessons)
                    + "</ul>")
            content += render_sections(tgt.get("sections"), title_of,
                                       link_prefix=link_prefix)
        items.append(
            f"<li>{_ref_anchor(t, label, link_prefix, cat, kind)}{content}</li>")
    return f"<h3>Reference</h3><ul class=\"kv-links\">{''.join(items)}</ul>"


def _render_backlinks_section(card, title_of, link_prefix, backlinks):
    """Incoming links ("Linked from") as a compact clickable list. Hub cards
    can have many backlinks, so titles only — no inline content."""
    if not backlinks:
        return ""
    title_of = title_of or {}
    items = []
    for cid in backlinks:
        label = title_of.get(cid) or cid
        items.append(
            f"<li><a data-card=\"{html.escape(cid)}\" "
            f"href=\"{html.escape(link_prefix + cid + '.html')}\">"
            f"{html.escape(label)}</a></li>")
    return f"<h3>Linked from</h3><ul class=\"kv-links\">{''.join(items)}</ul>"


def render_card_fragment(card: dict, title_of=None, link_prefix: str = "#",
                         cards_of=None, backlinks=None) -> str:
    """In-app HTML panel content for one card (no <html> wrapper).

    `link_prefix` is "#" for the in-app panel (the UI intercepts
    `a[data-card]` clicks) or "" for standalone HTML documents (links point
    at sibling .html files). `cards_of`/`backlinks` come from reference_context
    and power the rich Reference + Linked-from sections."""
    badges = [f"<span class=\"kv-cat\">{html.escape(card.get('category', ''))}</span>"]
    if card.get("driver"):
        badges.append(f"<span class=\"kv-meta\">driver: {html.escape(card['driver'])}</span>")
    if card.get("channel"):
        badges.append(f"<span class=\"kv-meta\">#{html.escape(card['channel'])}</span>")
    badges.append(f"<span class=\"kv-meta\">{html.escape(card.get('updated', ''))}</span>")
    tags = " ".join(f"<span class=\"kv-tag\">{html.escape(t)}</span>"
                    for t in (card.get("tags") or []))
    lessons = render_list("Lessons", card.get("lessons", "")) if card.get("lessons") else ""
    body = render_sections(card.get("sections"), title_of, link_prefix=link_prefix)
    refs = _render_reference_section(card, title_of, link_prefix, cards_of)
    from_links = _render_backlinks_section(card, title_of, link_prefix, backlinks)
    notes = ""
    if card.get("user_notes"):
        notes = ("<h3>User notes</h3><p class=\"kv-notes\">"
                 + html.escape(card["user_notes"]) + "</p>")
    origin = f"<div class=\"kv-origin\">origin: {html.escape(card.get('origin', 'local'))}" \
             f" &middot; status: {html.escape(card.get('status', 'approved'))}</div>"
    return (f"<div class=\"kv-badges\">{''.join(badges)}</div>"
            f"<div class=\"kv-tags\">{tags}</div>"
            f"<h2>{html.escape(card.get('title', ''))}</h2>"
            f"{lessons}{body}{refs}{from_links}{notes}{origin}")


def render_card_document(card: dict, title_of=None) -> str:
    """Standalone HTML document for one card (derived view, best-effort)."""
    if title_of is None:
        title_of = _id_title_map()
    cards_of, backlinks = reference_context(card.get("id", ""), card.get("links"))
    frag = render_card_fragment(card, title_of, link_prefix="",
                                cards_of=cards_of, backlinks=backlinks)
    return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(card.get('title', 'Knowledge card'))}</title>"
            "<style>body{font:14px/1.6 'Segoe UI',sans-serif;margin:28px;"
            "max-width:760px;color:#222}h2{margin-bottom:4px}h3{color:#4f8cff;"
            "font-size:14px;margin:14px 0 6px}table{border-collapse:collapse}"
            "td,th{border:1px solid #ccc;padding:5px 9px;font-size:13px}"
            ".kv-cat{background:#4f8cff;color:#fff;border-radius:10px;"
            "padding:2px 9px;font-size:12px;margin-right:6px}"
            ".kv-meta{color:#777;font-size:12px;margin-right:8px}"
            ".kv-tag{background:#eef2f8;border:1px solid #d5ddda;border-radius:10px;"
            "padding:1px 8px;font-size:11.5px;margin-right:4px}"
            ".kv-notes{background:#fff8e6;border-left:3px solid #f5b942;"
            "padding:6px 10px}.kv-origin{color:#999;font-size:12px;margin-top:18px}"
            "a{color:#4f8cff}</style></head><body>"
            + frag + "</body></html>")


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


# ---------------------------------------------------------------- retrieval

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