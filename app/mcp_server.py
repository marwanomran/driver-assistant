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
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import db
from . import knowledge
from . import spotter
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
        "sections are structured JSON (paragraph/list/table/links). "
        "spotter_* tools search the Spotter TMS site (loads, drivers, fuel, "
        "payroll, tolls, PO, history); call spotter_status first if a "
        "Spotter call fails, and spotter_switch_company to change company."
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


def _short_title(card: dict) -> dict:
    """List/search output only: keep titles short (small tiles, no fillers).
    read_card still returns the full title."""
    out = dict(card)
    out["title"] = knowledge.short_title(out.get("title", ""))
    return out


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
                         "first). Optional category/tag filters; limit 0 = all. "
                         "Titles are shortened for compactness — read_card "
                         "returns the full title.",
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
    return {"ok": True, "count": total, "returned": len(cards),
            "cards": [_short_title(c) for c in cards]}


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
                         "category +3, tags +2). Pending cards are skipped. "
                         "Titles are shortened — read_card returns the full title.",
             annotations={"readOnlyHint": True})
async def search_cards(query: str, limit: int = 5) -> dict[str, object]:
    q = str(query or "").strip()
    if not q:
        raise ToolError("query is required")
    limit = max(1, min(int(limit or 5), 50))
    cards = knowledge.retrieve_cards(q, limit=limit)
    return {"ok": True, "count": len(cards),
            "cards": [_short_title(c) for c in cards]}


# ---------------------------------------------------------------- write tools

@server.tool(name="create_card",
             title="Create a card",
             description="Create a new vault card from JSON: type, title, "
                         "category, driver, channel, tags, lessons, sections, "
                         "links, user_notes. The id/status/origin are "
                         "server-assigned — do not send them.",
             annotations={"openWorldHint": False})
async def create_card(card: dict) -> dict[str, object]:
    user = _user()
    try:
        saved = knowledge.create_card_from_ai(card, user)
    except ValueError as e:
        raise ToolError(str(e))
    knowledge.log_change("created", saved["id"], user,
                         detail="created via MCP", title=saved.get("title", ""))
    await feed.publish("knowledge",
                       f"Knowledge created via MCP: {saved.get('title') or saved['id']}")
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
    if knowledge.read_card(cid) is None:
        raise ToolError(f"card not found: {card_id}")
    user = _user()
    try:
        saved = knowledge.update_card_from_ai(cid, card, user)
    except ValueError as e:
        raise ToolError(str(e))
    knowledge.log_change("updated", cid, user,
                         detail="updated via MCP", title=saved.get("title", ""))
    await feed.publish("knowledge",
                       f"Knowledge updated via MCP: {saved.get('title') or cid}")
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


# ---------------------------------------------------------------- Spotter TMS
#
# The AI can search the Spotter TMS site (tms.spotter.ai) through these tools.
# They talk to the site's own REST API (fleetmanager.spotter.ai) with the
# stored session — see app/spotter.py for the site map, auth flow, company
# switching and load-wait strategy. Sessions live in SQLite settings only.

_spot = spotter.SpotterClient()


def _scalar_view(obj: Any, max_str: int = 160) -> Any:
    """Compact view for list output: keep scalars, drop nested structures,
    truncate long strings. Full records come from the detail tools."""
    if isinstance(obj, dict):
        return {k: _scalar_view(v, max_str) for k, v in obj.items()
                if isinstance(v, (str, int, float, bool, type(None)))}
    if isinstance(obj, list):
        return [_scalar_view(v, max_str) for v in obj[:5]]
    if isinstance(obj, str) and len(obj) > max_str:
        return obj[:max_str] + "…"
    return obj


def _clip(rows: list, limit: int) -> list:
    return [_scalar_view(r) for r in (rows or [])[:max(1, min(int(limit or 25), 100))]]


async def _spot(fn, *args, **kwargs):
    """Run a SpotterClient method, translating failures to ToolError."""
    try:
        return await fn(*args, **kwargs)
    except spotter.SpotterError as e:
        raise ToolError(str(e))


@server.tool(name="spotter_status",
             title="Spotter session health",
             description="Check the Spotter TMS connection: stored session, "
                       "current company, available companies and API latency. "
                       "Call this first when a Spotter tool fails or when you "
                       "are unsure the site is reachable.",
             annotations={"readOnlyHint": True})
async def spotter_status() -> dict[str, object]:
    return await _spot(_spot.status)


@server.tool(name="spotter_login",
             title="Sign in to Spotter TMS",
             description="Sign in to Spotter TMS with email + password and store "
                       "the session. If the account requires a 2FA code or a "
                       "password change, the tool says so — complete sign-in in "
                       "the browser, then re-seed the token from there.",
             annotations={"openWorldHint": True, "idempotentHint": True})
async def spotter_login(email: str, password: str) -> dict[str, object]:
    return await _spot(_spot.login, email, password)


@server.tool(name="spotter_list_companies",
             title="List Spotter companies",
             description="Companies on the Spotter account (multi-company "
                       "accounts have several; data tools see the active one).",
             annotations={"readOnlyHint": True})
async def spotter_list_companies() -> dict[str, object]:
    companies = await _spot(_spot.companies)
    return {"ok": True, "count": len(companies), "companies": companies}


@server.tool(name="spotter_switch_company",
             title="Switch Spotter company",
             description="Switch the active company by name (case-insensitive, "
                       "substring ok) or numeric id. Other Spotter tools then "
                       "see that company's data. The browser UI needs a page "
                       "reload to reflect the switch.",
             annotations={"openWorldHint": True, "idempotentHint": True})
async def spotter_switch_company(company: str) -> dict[str, object]:
    return await _spot(_spot.switch_company, company)


@server.tool(name="spotter_search_loads",
             title="Search Spotter loads",
             description="Search loads (Loads page). Date window defaults to the "
                       "last 14 days. Optional status filter, driver-name "
                       "substring filter. Returns compact rows — use "
                       "spotter_get_load for one load's full record.",
             annotations={"readOnlyHint": True})
async def spotter_search_loads(start_date: str = "", end_date: str = "",
                               status: str = "", driver: str = "",
                               limit: int = 25) -> dict[str, object]:
    data = await _spot(_spot.search_loads, start_date, end_date, status, driver,
                       page=1, page_size=min(int(limit or 25), 100))
    return {"ok": True, "count": data["count"], "returned": data["returned"],
            "loads": _clip(data["loads"], limit)}


@server.tool(name="spotter_get_load",
             title="Read one Spotter load",
             description="Full record of a single load by numeric id "
                       "(spotter_search_loads returns ids).",
             annotations={"readOnlyHint": True})
async def spotter_get_load(load_id: str) -> dict[str, object]:
    load = await _spot(_spot.get_load, load_id)
    return {"ok": True, "load": _scalar_view(load, max_str=400)}


@server.tool(name="spotter_list_profiles",
             title="List Spotter drivers/trucks/trailers",
             description="Profiles page data: kind = drivers | trucks | "
                       "trailers. Default statuses mirror the site (drivers "
                       "ACTIVE+PRE-HIRE, trucks ACTIVE). Compact rows.",
             annotations={"readOnlyHint": True})
async def spotter_list_profiles(kind: str = "drivers", status: str = "",
                                limit: int = 25) -> dict[str, object]:
    data = await _spot(_spot.list_profiles, kind, status,
                       page_size=min(int(limit or 25), 100))
    return {"ok": True, "count": data["count"], "returned": data["returned"],
            "profiles": _clip(data["profiles"], limit)}


@server.tool(name="spotter_fuel_summary",
             title="Spotter fuel totals",
             description="Fuel page numbers for a date range (default last 30 "
                       "days): total spend, miles, and spend/quantity grouped "
                       "by fuel item (FUEL, DEF, ...).",
             annotations={"readOnlyHint": True})
async def spotter_fuel_summary(start_date: str = "", end_date: str = "") -> dict[str, object]:
    return {"ok": True, **await _spot(_spot.fuel_summary, start_date, end_date)}


@server.tool(name="spotter_payroll_adjustments",
             title="Spotter payroll adjustments",
             description="Payroll page adjustments for a date range (default "
                       "last 30 days): amount, concept, driver, pay date, "
                       "franchise, who added it.",
             annotations={"readOnlyHint": True})
async def spotter_payroll_adjustments(start_date: str = "", end_date: str = "") -> dict[str, object]:
    data = await _spot(_spot.payroll_adjustments, start_date, end_date)
    return {"ok": True, **{k: v for k, v in data.items() if k != "adjustments"},
            "adjustments": _clip(data["adjustments"], 50)}


@server.tool(name="spotter_tolls",
             title="Spotter toll transactions",
             description="Tolls page data for a date range (default last 30 "
                       "days): amount, plaza, state, posting date, attribution.",
             annotations={"readOnlyHint": True})
async def spotter_tolls(start_date: str = "", end_date: str = "") -> dict[str, object]:
    data = await _spot(_spot.tolls, start_date, end_date)
    return {"ok": True, "start_date": data["start_date"], "end_date": data["end_date"],
            "count": data["count"], "total_amount": data["total_amount"],
            "tolls": _clip(data["tolls"], 50)}


@server.tool(name="spotter_po_items",
             title="Spotter PO items",
             description="PO page items for a date range (default last 7 days). "
                       "Compact rows; nested children are dropped.",
             annotations={"readOnlyHint": True})
async def spotter_po_items(start_date: str = "", end_date: str = "",
                           limit: int = 25) -> dict[str, object]:
    data = await _spot(_spot.po_items, start_date, end_date,
                       page_size=min(int(limit or 25), 100))
    return {"ok": True, "count": data["count"], "returned": data["returned"],
            "items": _clip(data["items"], limit)}


@server.tool(name="spotter_history",
             title="Search Spotter change history",
             description="History page audit trail: who changed what. Optional "
                       "search substring; default window last 90 days. Each "
                       "entry carries a compact {field: prev/new} diff.",
             annotations={"readOnlyHint": True})
async def spotter_history(search: str = "", start_date: str = "",
                          end_date: str = "", limit: int = 25) -> dict[str, object]:
    data = await _spot(_spot.change_logs, search, start_date, end_date,
                       page_size=min(int(limit or 25), 100))
    entries = []
    for e in (data["entries"] or [])[:max(1, min(int(limit or 25), 100))]:
        row = _scalar_view(e)
        diff = e.get("diff") if isinstance(e, dict) else None
        if isinstance(diff, dict):
            row["diff"] = {k: {"prev": _scalar_view(v.get("prev")),
                               "new": _scalar_view(v.get("new"))}
                           for k, v in list(diff.items())[:12]
                           if isinstance(v, dict)}
        entries.append(row)
    return {"ok": True, "count": data["count"], "returned": len(entries),
            "entries": entries}