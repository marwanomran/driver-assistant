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
        "spotter_* tools search the Spotter TMS site (loads, drivers, trucks, "
        "trailers, assignments, fuel, payroll, tolls, PO, history); call "
        "spotter_status first if a Spotter call fails, and spotter_switch_company "
        "to change company. To find ONE value cheaply, pass `search` (one "
        "substring) and `fields` (comma-separated columns) — a single field with "
        "a single match returns just that value instead of whole rows."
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
             description="List vault cards (newest-updated first). Optional "
                         "category/tag filters; limit 0 = all. Titles shortened.",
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
             description="Keyword search over the vault (title, lessons, "
                         "category, tags weighted). Pending cards skipped.",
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
             description="Create a vault card from JSON (type, title, category, "
                         "driver, tags, lessons, sections, links). id/status/"
                         "origin are server-assigned — do not send them.",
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
             description="Update a card by id; send only the fields to change. "
                         "The old version is backed up to trash first (reversible).",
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


def _compact_payload(entity: str, rows: list, count: int, fields: str,
                     limit: int, key: str) -> dict[str, object]:
    """Build a list-tool payload: compact-view each row for `entity`, apply the
    `fields` whitelist, and return just the requested value(s).

    - No `fields`: the entity's compact view with empty values dropped (small).
    - `fields` given: only those keys are kept. Exactly one field + exactly one
      matched row returns the bare scalar ({value, field, matched}) — a few
      tokens instead of the whole row.
    - Unknown field names raise a ToolError listing the valid ones so the model
      self-corrects. This is the single place list tools slim their output."""
    view = spotter._VIEWS.get(entity)
    if view is None:
        return {"count": count, "returned": len(rows or []), key: _clip(rows, limit)}
    wanted = [f.strip() for f in (fields or "").split(",") if f.strip()]
    allowed = set(spotter.view_fields(entity))
    if wanted:
        unknown = [f for f in wanted if f not in allowed]
        if unknown:
            raise ToolError(f"unknown field(s) for {entity}: {unknown}. "
                            f"valid fields: {', '.join(sorted(allowed))}")
    matched = len(rows or [])
    viewed = [view(r) for r in (rows or [])[:max(1, min(int(limit or 25), 100))]
              if isinstance(r, dict)]
    if wanted:
        if len(wanted) == 1 and matched == 1:
            return {"value": viewed[0].get(wanted[0]), "field": wanted[0],
                    "matched": 1}
        return {"count": count, "returned": len(viewed),
                key: [{k: v.get(k) for k in wanted} for v in viewed]}
    return {"count": count, "returned": len(viewed),
            key: [{k: v for k, v in row.items() if v is not None and v != ""}
                  for row in viewed]}


async def _call_spot(fn, *args, **kwargs):
    """Run a SpotterClient method, translating failures to ToolError."""
    try:
        return await fn(*args, **kwargs)
    except spotter.SpotterError as e:
        raise ToolError(str(e))


@server.tool(name="spotter_status",
             title="Spotter session health",
             description="Spotter TMS connection health: session, active "
                       "company, available companies, API latency. Call first "
                       "when a Spotter tool fails.",
             annotations={"readOnlyHint": True})
async def spotter_status() -> dict[str, object]:
    return await _call_spot(_spot.status)


@server.tool(name="spotter_login",
             title="Sign in to Spotter TMS",
             description="Sign in to Spotter TMS (email + password) and store "
                       "the session. If the account has 2FA the result carries "
                       "twoFactorRequired + a challengeToken — call "
                       "spotter_2fa_verify with the code to finish; a "
                       "password-change case says so.",
             annotations={"openWorldHint": True, "idempotentHint": True})
async def spotter_login(email: str, password: str) -> dict[str, object]:
    return await _call_spot(_spot.login, email, password)


@server.tool(name="spotter_2fa_verify",
             title="Finish Spotter 2FA sign-in",
             description="Verify the 2FA code from spotter_login's challenge "
                       "and store the resulting session. Returns ok=false with "
                       "a reason when the code is wrong or the challenge expired.",
             annotations={"openWorldHint": True, "idempotentHint": True})
async def spotter_2fa_verify(challenge_token: str, code: str,
                             email: str = "", remember_browser: bool = False) -> dict[str, object]:
    return await _call_spot(_spot.verify_two_factor, challenge_token, code,
                            remember_browser, email)


@server.tool(name="spotter_2fa_send",
             title="Resend the Spotter 2FA code",
             description="(Re)send the 2FA code for an open challenge over its "
                       "channel (email or SMS).",
             annotations={"openWorldHint": True, "idempotentHint": False})
async def spotter_2fa_send(challenge_token: str, channel: str = "",
                           phone: str = "") -> dict[str, object]:
    return await _call_spot(_spot.send_two_factor, challenge_token,
                            channel or None, phone or None)


@server.tool(name="spotter_list_companies",
             title="List Spotter companies",
             description="Companies on the Spotter account; data tools see the "
                       "active one.",
             annotations={"readOnlyHint": True})
async def spotter_list_companies() -> dict[str, object]:
    companies = await _call_spot(_spot.companies)
    return {"ok": True, "count": len(companies), "companies": companies}


@server.tool(name="spotter_switch_company",
             title="Switch Spotter company",
             description="Switch the active company (name substring or id). "
                       "Browser UI needs a reload to reflect the switch.",
             annotations={"openWorldHint": True, "idempotentHint": True})
async def spotter_switch_company(company: str) -> dict[str, object]:
    return await _call_spot(_spot.switch_company, company)


@server.tool(name="spotter_search_loads",
             title="Search Spotter loads",
             description="Search loads (default last 14 days). `search` matches "
                        "any field server-side; `fields` picks columns. One "
                        "field + one match returns just the value. "
                        "spotter_get_load reads one full record.",
             annotations={"readOnlyHint": True})
async def spotter_search_loads(start_date: str = "", end_date: str = "",
                               status: str = "", driver: str = "",
                               search: str = "", fields: str = "",
                               limit: int = 25) -> dict[str, object]:
    data = await _call_spot(_spot.search_loads, start_date, end_date, status, driver,
                       page=1, page_size=min(int(limit or 25), 100), search=search)
    return {"ok": True, **_compact_payload("loads", data["loads"], data["count"],
                                           fields, limit, "loads")}


@server.tool(name="spotter_get_load",
             title="Read one Spotter load",
             description="Full record of a single load by numeric id "
                        "(spotter_search_loads returns ids).",
             annotations={"readOnlyHint": True})
async def spotter_get_load(load_id: str) -> dict[str, object]:
    load = await _call_spot(_spot.get_load, load_id)
    return {"ok": True, "load": _scalar_view(load, max_str=400)}


@server.tool(name="spotter_list_profiles",
             title="List Spotter drivers/trucks/trailers",
             description="Profiles: kind = drivers | trucks | trailers. `search` "
                        "filters server-side (name, unit number, etc.); `fields` "
                        "picks columns. One field + one match returns just the "
                        "value (e.g. truck unitId).",
             annotations={"readOnlyHint": True})
async def spotter_list_profiles(kind: str = "drivers", status: str = "",
                                search: str = "", fields: str = "",
                                limit: int = 25) -> dict[str, object]:
    data = await _call_spot(_spot.list_profiles, kind, status,
                       page_size=min(int(limit or 25), 100), search=search)
    entity = str(kind or "").strip().lower()
    return {"ok": True, **_compact_payload(entity, data["profiles"], data["count"],
                                           fields, limit, "profiles")}


@server.tool(name="spotter_assignments",
             title="Spotter equipment assignments",
             description="Who is on which truck/trailer right now. `search` "
                        "matches driver name, unit number, location; `fields` "
                        "picks columns. One field + one match returns just the "
                        "value.",
             annotations={"readOnlyHint": True})
async def spotter_assignments(search: str = "", fields: str = "",
                              limit: int = 25) -> dict[str, object]:
    data = await _call_spot(_spot.assignments, search, limit)
    return {"ok": True, **_compact_payload("assignments", data["assignments"],
                                           data["count"], fields, limit,
                                           "assignments")}


@server.tool(name="spotter_fuel_summary",
             title="Spotter fuel totals",
             description="Fuel totals for a date range (default last 30 days): "
                        "spend, miles, grouped by fuel item.",
             annotations={"readOnlyHint": True})
async def spotter_fuel_summary(start_date: str = "", end_date: str = "") -> dict[str, object]:
    return {"ok": True, **await _call_spot(_spot.fuel_summary, start_date, end_date)}


@server.tool(name="spotter_payroll_adjustments",
             title="Spotter payroll adjustments",
             description="Payroll adjustments for a date range (default last 30 "
                        "days). `fields` picks columns; one field + one match "
                        "returns just the value.",
             annotations={"readOnlyHint": True})
async def spotter_payroll_adjustments(start_date: str = "", end_date: str = "",
                                      fields: str = "") -> dict[str, object]:
    data = await _call_spot(_spot.payroll_adjustments, start_date, end_date)
    base = {k: v for k, v in data.items() if k != "adjustments"}
    return {"ok": True, **base,
            **_compact_payload("adjustments", data["adjustments"], data["count"],
                               fields, 50, "adjustments")}


@server.tool(name="spotter_tolls",
             title="Spotter toll transactions",
             description="Toll transactions for a date range (default last 30 "
                        "days). `fields` picks columns; one field + one match "
                        "returns just the value.",
             annotations={"readOnlyHint": True})
async def spotter_tolls(start_date: str = "", end_date: str = "",
                        fields: str = "") -> dict[str, object]:
    data = await _call_spot(_spot.tolls, start_date, end_date)
    return {"ok": True, "start_date": data["start_date"], "end_date": data["end_date"],
            "total_amount": data["total_amount"],
            **_compact_payload("tolls", data["tolls"], data["count"], fields, 50, "tolls")}


@server.tool(name="spotter_po_items",
             title="Spotter PO items",
             description="PO items for a date range (default last 7 days). "
                        "`search` filters client-side; `fields` picks columns. "
                        "One field + one match returns just the value.",
             annotations={"readOnlyHint": True})
async def spotter_po_items(start_date: str = "", end_date: str = "",
                           search: str = "", fields: str = "",
                           limit: int = 25) -> dict[str, object]:
    data = await _call_spot(_spot.po_items, start_date, end_date,
                       page_size=min(int(limit or 25), 100), search=search)
    return {"ok": True, **_compact_payload("po", data["items"], data["count"],
                                           fields, limit, "items")}


@server.tool(name="spotter_history",
             title="Search Spotter change history",
             description="Audit trail: who changed what. Optional `search`; "
                        "default window last 90 days. Each entry carries a "
                        "compact {field: prev/new} diff.",
             annotations={"readOnlyHint": True})
async def spotter_history(search: str = "", start_date: str = "",
                          end_date: str = "", limit: int = 25) -> dict[str, object]:
    data = await _call_spot(_spot.change_logs, search, start_date, end_date,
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