"""MCP server for the Knowledge Vault — served on the app process.

Streamable HTTP at http://127.0.0.1:<port>/mcp (mounted by server.py on the
existing app: localhost-only, no extra port or process). AI clients get the
vault as tools, and the server enforces every safety rule regardless of the
model on the other end:

- The AI never writes HTML. It sends JSON; the pre-built renderers in
  knowledge.py derive the HTML deterministically.
- Categories/tags are constrained to the controlled vocabulary — unknown
  values degrade (category -> Other, junk tags dropped), never fail.
- Ids, status and origin are server-assigned; the AI cannot forge them.
- Destructive ops are reversible: delete trashes a backup first, update backs
  up the old version before overwriting, restore_card brings backups back.
"""
import time

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import db
from . import knowledge
from .activity import feed

server = MCPServer(
    name="driver-assistant-knowledge",
    description="View and manage the Driver Assistant Knowledge Vault cards.",
    instructions=(
        "Tools for the Knowledge Vault. A card is JSON: type (case|pattern|"
        "driver), title, category, driver, channel, tags, lessons, sections, "
        "links, user_notes. category/tags must come from get_vocabulary. "
        "IDs, status and origin are server-assigned — never send them. "
        "delete_card moves a card to trash (restore_card brings it back); "
        "update_card backs up the old version first. Never write HTML — "
        "sections are structured JSON (paragraph/list/table/links)."
    ),
)

# Built once at import; server.py mounts it at the root so the endpoint is
# exactly /mcp (no redirect). The session manager's task group must be active
# while requests are served — server.py enters it in startup and exits it in
# shutdown (a mounted sub-app's own lifespan never runs under Starlette).
mcp_app = server.streamable_http_app(streamable_http_path="/mcp")


def _user() -> str:
    """Settings user name — stamps every change so it is attributable."""
    try:
        return str(db.get_setting("user_name", "") or "").strip()[:80]
    except Exception:
        return ""


def _new_card_id(card_type: str, title: str, existing_ids) -> str:
    """Server-assigned id — the AI never supplies one. Mirrors the pattern-card
    convention: <type>-<slug>, de-duplicated against existing ids (-2, -3...)."""
    base = f"{card_type}-{knowledge.slugify(title)}"
    cand = base
    n = 2
    while cand in existing_ids:
        cand = f"{base}-{n}"
        n += 1
    return cand


# ---------------------------------------------------------------- read tools

@server.tool(name="get_vocabulary",
             title="Vault vocabulary",
             description="Allowed categories, tags and card types. Use these "
                         "exact values when creating or updating cards.",
             annotations={"readOnlyHint": True})
async def get_vocabulary() -> dict[str, object]:
    cats, tags = knowledge.vocabulary(knowledge.load_manifest())
    return {"ok": True, "categories": cats, "tags": tags,
            "card_types": list(knowledge.CARD_TYPES),
            "section_types": list(knowledge.SECTION_TYPES)}


@server.tool(name="list_cards",
             title="List knowledge cards",
             description="List vault cards (manifest index, newest-updated "
                         "first). Optional category/tag filters; limit 0 = all.",
             annotations={"readOnlyHint": True})
async def list_cards(limit: int = 0, category: str = "", tag: str = "") -> dict[str, object]:
    cards = knowledge.list_cards()
    if category:
        cards = [c for c in cards
                 if str(c.get("category", "")).lower() == str(category).lower()]
    if tag:
        cards = [c for c in cards if str(tag) in (c.get("tags") or [])]
    total = len(cards)
    if limit and limit > 0:
        cards = cards[:min(int(limit), 500)]
    return {"ok": True, "count": total, "returned": len(cards), "cards": cards}


@server.tool(name="read_card",
             title="Read one card",
             description="Full card JSON by id.",
             annotations={"readOnlyHint": True})
async def read_card(card_id: str) -> dict[str, object]:
    card = knowledge.read_card(str(card_id or "").strip())
    if card is None:
        raise ToolError(f"card not found: {card_id}")
    return {"ok": True, "card": card}


@server.tool(name="search_cards",
             title="Search cards",
             description="Keyword search over the vault (title x2, lessons x1, "
                         "category +3, tags +2). Pending cards are skipped.",
             annotations={"readOnlyHint": True})
async def search_cards(query: str, limit: int = 5) -> dict[str, object]:
    q = str(query or "").strip()
    if not q:
        raise ToolError("query is required")
    limit = max(1, min(int(limit or 5), 50))
    cards = knowledge.retrieve_cards(q, limit=limit)
    return {"ok": True, "count": len(cards), "cards": cards}


# ---------------------------------------------------------------- write tools

@server.tool(name="create_card",
             title="Create a card",
             description="Create a new vault card from JSON: type, title, "
                         "category, driver, channel, tags, lessons, sections, "
                         "links, user_notes. The id/status/origin are "
                         "server-assigned — do not send them.",
             annotations={"openWorldHint": False})
async def create_card(card: dict) -> dict[str, object]:
    if not isinstance(card, dict):
        raise ToolError("card must be a JSON object")
    m = knowledge.load_manifest()
    existing = set(m.get("cards", {}).keys())
    clean = knowledge.validate_card(card, existing_ids=existing)
    if not clean.get("title"):
        raise ToolError("title is required")
    clean["id"] = _new_card_id(clean.get("type") or "case",
                               clean.get("title", ""), existing)
    clean["updated"] = time.strftime("%Y-%m-%d")
    user = _user()
    clean["created_by"] = user
    clean["updated_by"] = user
    clean["status"] = "approved"  # server owns status; never from the AI
    saved = knowledge.save_card(clean)
    knowledge.log_change("created", clean["id"], user,
                         detail="created via MCP", title=clean.get("title", ""))
    await feed.publish("knowledge",
                       f"Knowledge created via MCP: {clean.get('title') or clean['id']}")
    return {"ok": True, "card": saved}


@server.tool(name="update_card",
             title="Update a card",
             description="Update an existing card by id. Send the fields you "
                         "want to change (or the full card); untouched fields "
                         "keep their values. The old version is backed up to "
                         "trash first, so the change is reversible.",
             annotations={"idempotentHint": True})
async def update_card(card_id: str, card: dict) -> dict[str, object]:
    cid = str(card_id or "").strip()
    existing = knowledge.read_card(cid)
    if existing is None:
        raise ToolError(f"card not found: {card_id}")
    if not isinstance(card, dict):
        raise ToolError("card must be a JSON object")
    knowledge.backup_card(existing)  # reversible: keep the old version
    # Merge: provided fields win; reserved fields stay server-owned.
    raw = dict(existing)
    reserved = {"id", "status", "origin", "created_by", "updated_by",
                "updated", "updated_ts"}
    for k, v in card.items():
        if k not in reserved:
            raw[k] = v
    m = knowledge.load_manifest()
    clean = knowledge.validate_card(raw, existing_ids=set(m.get("cards", {}).keys()))
    clean["id"] = cid
    clean["updated"] = time.strftime("%Y-%m-%d")
    user = _user()
    clean["created_by"] = existing.get("created_by") or user
    clean["updated_by"] = user
    clean["status"] = existing.get("status") or "approved"
    saved = knowledge.save_card(clean)
    knowledge.log_change("updated", cid, user,
                         detail="updated via MCP", title=clean.get("title", ""))
    await feed.publish("knowledge",
                       f"Knowledge updated via MCP: {clean.get('title') or cid}")
    return {"ok": True, "card": saved,
            "note": "old version backed up in trash (restore_card)"}


@server.tool(name="delete_card",
             title="Delete a card (to trash)",
             description="Delete a card by id. A backup is kept in the trash "
                         "first — restore_card brings it back.",
             annotations={"destructiveHint": True, "idempotentHint": False})
async def delete_card(card_id: str) -> dict[str, object]:
    cid = str(card_id or "").strip()
    existing = knowledge.read_card(cid)
    if existing is None:
        raise ToolError(f"card not found: {card_id}")
    knowledge.backup_card(existing)  # reversible: never lose a card outright
    removed = knowledge.delete_card(cid)
    if not removed:
        raise ToolError(f"could not remove card: {cid}")
    user = _user()
    knowledge.log_change("deleted", cid, user,
                         detail="deleted via MCP", title=existing.get("title", ""))
    await feed.publish("knowledge", f"Knowledge removed via MCP: {cid}")
    return {"ok": True, "removed": True, "card_id": cid,
            "note": "backup kept in trash — restore_card brings it back"}


@server.tool(name="restore_card",
             title="Restore a trashed card",
             description="Bring a trashed card backup back into the vault.",
             annotations={"idempotentHint": True})
async def restore_card(card_id: str) -> dict[str, object]:
    cid = str(card_id or "").strip()
    card = knowledge.restore_card(cid)
    if card is None:
        raise ToolError(f"nothing in trash for: {card_id}")
    user = _user()
    knowledge.log_change("created", cid, user,
                         detail="restored from trash via MCP",
                         title=card.get("title", ""))
    await feed.publish("knowledge",
                       f"Knowledge restored via MCP: {card.get('title') or cid}")
    return {"ok": True, "card": card}


@server.tool(name="list_trash",
             title="List trashed cards",
             description="Ids and titles of card backups kept in the trash, "
                         "ready for restore_card.",
             annotations={"readOnlyHint": True})
async def list_trash() -> dict[str, object]:
    items = knowledge.list_trash()
    return {"ok": True, "count": len(items), "items": items}