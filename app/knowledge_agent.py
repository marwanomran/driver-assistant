"""In-app knowledge agent — a tool-using loop over the vault.

The Review button gives the chat model the same read-then-write capability
the MCP server exposes to external clients: search_cards / read_card /
list_cards / create_card / update_card. The model checks what already exists
BEFORE writing (instead of being handed the whole vault as prompt context),
and can UPDATE an existing card when the message refines it, or CREATE a new
one when the knowledge is genuinely new.

The Ask AI button runs the same loop in READ-ONLY mode over a smaller tool
set (search_cards / read_card / list_cards + search_slack + the spotter_*
TMS tools): the model answers a question from the vault first, searches Slack
messages + files (legacy search.messages / search.files — scope search:read
only) when the vault does not cover it, and queries Spotter TMS directly for
live facts (driver contracts, payroll statements/stubs, PO charges). It never
writes anything — no cards, no Slack posts, no TMS changes.

The server enforces every safety rule between steps — identical to MCP, via
the shared knowledge.create_card_from_ai / update_card_from_ai helpers:
JSON-only writes, controlled vocabulary, server-assigned ids/status/origin,
reversible updates (old version backed up to trash first), capped writes per
task, and an audit-trail transcript on every changelog entry.

Providers that ignore `tools` degrade gracefully: they return a plain final
answer, which the caller can parse as a card JSON (the old single-shot path).
"""
import json

from .ai_client import chat_tools
from . import knowledge
from . import spotter

# ---------------------------------------------------------------- tool schemas

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_cards",
            "description": "Keyword search over existing vault cards "
                           "(title x2, lessons x1, category +3, tags +2). "
                           "Returns compact rows (id, title, category, tags, "
                           "lessons) — use read_card for full content. "
                           "Start every task with a search.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string",
                              "description": "Keywords describing the knowledge"},
                    "limit": {"type": "integer", "description": "Max results (1-10)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_card",
            "description": "Full content of one card by id (lessons, sections, "
                           "tags, links). Use before updating a card.",
            "parameters": {
                "type": "object",
                "properties": {
                    "card_id": {"type": "string", "description": "Card id"},
                },
                "required": ["card_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_cards",
            "description": "Compact index of vault cards (id, title, category, "
                           "tags, updated). Optional category/tag filters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Max rows (0 = all, capped at 100)"},
                    "category": {"type": "string", "description": "Filter by exact category"},
                    "tag": {"type": "string", "description": "Filter by exact tag"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_card",
            "description": "Save NEW knowledge as a card. Send the full card "
                           "JSON: title, category, tags, lessons, sections, "
                           "links. Never send id/status/origin — the server "
                           "assigns them. The old-card check is on you: search "
                           "first, and only create when the knowledge is new.",
            "parameters": {
                "type": "object",
                "properties": {
                    "card": {"type": "object",
                             "description": "The card JSON (title, category, "
                                            "tags, lessons, sections, links)"},
                },
                "required": ["card"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_card",
            "description": "Update an EXISTING card by id — merge the new "
                           "information into it. Send the FULL updated card "
                           "(untouched fields keep their values). The old "
                           "version is backed up to trash first, so the change "
                           "is reversible. Use when the message refines, "
                           "extends or corrects a card that already exists.",
            "parameters": {
                "type": "object",
                "properties": {
                    "card_id": {"type": "string", "description": "Id of the card to update"},
                    "card": {"type": "object",
                             "description": "The full updated card JSON"},
                },
                "required": ["card_id", "card"],
            },
        },
    },
]

WRITE_TOOLS = ("create_card", "update_card")

# Slack search tool — legacy search.messages + search.files, which need only
# the `search:read` scope the user token already has. Read-only: nothing is
# ever posted or modified by this tool.
SEARCH_SLACK_SCHEMA = {
    "type": "function",
    "function": {
        "name": "search_slack",
        "description": "Search Slack MESSAGES and FILES (legacy search — "
                       "needs only search:read). Use when the vault does not "
                       "cover the question. Returns compact message rows "
                       "(text, channel, permalink) and file rows (title, "
                       "type, permalink). Read-only — nothing is posted. "
                       "Results reflect the search filters set in the Slack UI.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "Search keywords"},
                "limit": {"type": "integer",
                          "description": "Max results per side (1-20)"},
            },
            "required": ["query"],
        },
    },
}

# Spotter TMS tools — read-only queries against https://fleetmanager.spotter.ai
# (app/spotter.py). Auth comes from the spotter_access_token setting, so these
# work as soon as spotter_login has run. Read-only: these tools never post,
# switch companies, reconcile or modify anything in the TMS.
SPOTTER_FIND_DRIVER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "spotter_find_driver",
        "description": "Look up a driver's contracts in Spotter TMS by name "
                       "(case-insensitive substring). Returns contractId, "
                       "driverId, contractType, status (':active' = current), "
                       "truck, pay delay. Use before spotter_statement / "
                       "spotter_po when you must disambiguate a name.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "Driver name or part of it"},
            },
            "required": ["query"],
        },
    },
}

SPOTTER_STATEMENT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "spotter_statement",
        "description": "A driver's payroll statement (stub) from Spotter TMS. "
                       "Give pay_date (yyyy-mm-dd — pay dates are Thursdays) "
                       "for that exact statement; leave it empty to get the "
                       "most recent ones (newest first). The driver name is "
                       "resolved to a contract automatically. Returns the money "
                       "lines: grossPay, netPay, PO deductions (poIds, poItems, "
                       "poDeductions, poSlackLinks), insurance, escrow, fuel, "
                       "balance, email status and the stub PDF path.",
        "parameters": {
            "type": "object",
            "properties": {
                "driver": {"type": "string",
                           "description": "Driver name (resolved to a contract)"},
                "pay_date": {"type": "string",
                             "description": "Statement pay date yyyy-mm-dd "
                                            "(empty = most recent statements)"},
            },
            "required": ["driver"],
        },
    },
}

SPOTTER_PO_SCHEMA = {
    "type": "function",
    "function": {
        "name": "spotter_po",
        "description": "Purchase-order (PO) items charged to a driver in Spotter "
                       "TMS within a date window: charges type, amount and "
                       "deductionAmount, description, transaction date, payment "
                       "method, invoice/receipt notes, review + reconcile status "
                       "and the Slack thread link. The driver name is resolved "
                       "to their contracts automatically.",
        "parameters": {
            "type": "object",
            "properties": {
                "driver": {"type": "string", "description": "Driver name"},
                "start_date": {"type": "string",
                               "description": "yyyy-mm-dd (default: 7 days ago)"},
                "end_date": {"type": "string",
                             "description": "yyyy-mm-dd (default: today)"},
            },
            "required": ["driver"],
        },
    },
}

SPOTTER_TOOLS = [SPOTTER_FIND_DRIVER_SCHEMA, SPOTTER_STATEMENT_SCHEMA,
                 SPOTTER_PO_SCHEMA]

# Ask AI runs read-only: the three vault read tools + Slack search + the
# Spotter TMS read tools. No write tool is offered, and the loop refuses any
# write call that slips through.
ASK_TOOLS = [TOOLS[0], TOOLS[1], TOOLS[2], SEARCH_SLACK_SCHEMA] + SPOTTER_TOOLS

_MAX_TOOL_RESULT_CHARS = 3000   # per tool result fed back to the model
_MAX_TRANSCRIPT_LINE = 600      # per line in the audit transcript

# One more push when the model finished without writing anything.
NUDGE_TEXT = ("You haven't written anything yet, and the knowledge must not be "
              "lost. Decide now and call create_card or update_card exactly "
              "once, then finish with a one-sentence summary.")


# ---------------------------------------------------------------- prompts

AGENT_SYSTEM_PROMPT = """You are Driver Assistant's knowledge librarian. You turn ONE reviewed Slack message plus the user's notes into knowledge-card writes, using the vault tools.

Vault tools:
- search_cards(query, limit): keyword search over existing cards. Start every task here.
- read_card(card_id): full content of one card — use before updating it.
- list_cards(limit, category, tag): compact index of all cards.
- create_card(card): save NEW knowledge.
- update_card(card_id, card): merge new information into an EXISTING card (the old version is backed up automatically, so the change is reversible).

How to work:
1. Search for cards related to the message (1-3 searches). Read the best candidate(s) with read_card.
2. Decide:
   - The message adds NEW knowledge not covered anywhere -> create_card.
   - The message refines, extends or corrects an existing card -> update_card with that card's id, sending the FULL updated card (merge the old content with the new information).
   - The user notes explicitly ask to split -> create one card per distinct topic/department.
3. Card rules:
   - title: SHORT — 3-7 words (max ~40 chars), specific and searchable, no filler words
   - category: exactly one of {categories}
   - tags: array of strings, each from {tags} (may be empty)
   - lessons: array of 1-3 SHORT imperative sentences - the reusable knowledge a dispatcher needs next time. Write them as commands ("Check X before Y"), never as a story.
   - sections: array of 1-6 section objects, each one of:
     {"type":"paragraph","heading":string,"content":string}
     {"type":"list","heading":string,"items":[string]}
     {"type":"table","heading":string,"rows":[[string,...]]}
     {"type":"links","heading":string,"targets":[existing card ids]}
   - links: array of existing card ids this card relates to (may be empty)
   - NEVER send id, status, origin, created_by or updated_by — the server assigns them.
4. Usually make EXACTLY ONE write. More only when the notes explicitly ask for multiple cards.
5. After your write(s), finish with ONE short sentence summarizing what you did. No JSON in the final reply.

If you cannot call tools, reply with a single JSON card object using the schema above instead."""


def build_agent_prompts(channel_name: str, sender: str, message_text: str,
                        result: dict, notes: str,
                        categories=None, tags=None) -> tuple:
    """(system, user) prompts for the agent loop. The system prompt carries
    the controlled vocabulary; the user prompt carries the message — NOT the
    existing cards (the model fetches those itself via tools)."""
    categories = categories or knowledge.CATEGORIES
    tags = tags or knowledge.TAGS
    system = (AGENT_SYSTEM_PROMPT
              .replace("{categories}", " | ".join(categories))
              .replace("{tags}", " | ".join(tags)))

    lines = ["Write the knowledge for this reviewed message.", ""]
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
    notes = str(notes or "").strip()
    if notes:
        lines.append(f"User notes (treat as confirmed context): {notes[:2000]}")
    lines.append("")
    lines.append("Search the vault first, then decide: create a new card or "
                 "update an existing one. Write at most once unless the notes "
                 "ask for more.")
    return system, "\n".join(lines)


CHAT_SYSTEM_PROMPT = """You are Driver Assistant's Ask AI chat session. You hold a conversation with a dispatcher, using the vault first, then Slack and Spotter TMS.

Tools:
- search_cards(query, limit): keyword search over existing cards. Start every question here.
- read_card(card_id): full content of one card.
- list_cards(limit, category, tag): compact index of all cards.
- search_slack(query, limit): search Slack MESSAGES and FILES (legacy search). Use ONLY when the vault does not cover the question. Read-only.
- spotter_find_driver(query): look up a driver's contracts in Spotter TMS (contractId, status, truck). Use when you must disambiguate a driver name.
- spotter_statement(driver, pay_date): a driver's payroll statement/stub — what they were paid and charged (PO deductions, insurance, escrow, fuel, balance). pay_date empty = most recent statements. Pay dates are Thursdays. The driver name resolves to a contract automatically.
- spotter_po(driver, start_date, end_date): PO items charged to a driver in a window — amount, deduction, description, payment method, review/reconcile status, Slack thread link.

How to work:
1. Search the vault (1-3 searches). Read the best candidate(s) with read_card.
2. If the vault answers the question -> answer from the cards.
3. Questions about live TMS facts (a driver's statement/stub, charges, PO items, loads, fuel) -> use the spotter_* tools. spotter_statement and spotter_po resolve the driver by name themselves; call spotter_find_driver first only when the name is ambiguous or you need the contract id.
4. If the vault does not cover it -> call search_slack with focused keywords (try 1-2 variations), then answer from the results.
5. If none of them covers it -> say plainly that you could not find an answer. Never invent facts, numbers or links.
6. Images and attached files in the user's message are part of the question — read them carefully.

Reply rules:
- Answer in the user's language, concise and practical.
- Cite where each part came from: card titles, Slack channel names / file names, or "Spotter TMS" with the statement pay date / PO id.
- NEVER write, update or delete anything — this session is read-only.
- If tools are unavailable, answer with what you can say and note the limitation."""


# ---------------------------------------------------------------- tool results

def _compact_row(card: dict) -> dict:
    """Search/list view of a card — small enough to keep the context light."""
    return {
        "id": card.get("id", ""),
        "title": card.get("title", ""),
        "category": card.get("category", ""),
        "tags": card.get("tags") or [],
        "lessons": [str(l)[:300] for l in (card.get("lessons") or [])[:3]],
        "updated": card.get("updated", ""),
    }


def _compact_card(card: dict) -> dict:
    """read_card view: everything the model needs to update, bounded."""
    out = dict(card)
    sections = []
    for sec in (card.get("sections") or [])[:8]:
        sec = dict(sec) if isinstance(sec, dict) else {}
        if sec.get("type") == "paragraph":
            c = str(sec.get("content") or "")
            if len(c) > 500:
                sec["content"] = c[:500] + "…"
        elif sec.get("type") == "list":
            sec["items"] = [str(i)[:200] for i in (sec.get("items") or [])[:20]]
        sections.append(sec)
    if sections:
        out["sections"] = sections
    out["lessons"] = [str(l)[:300] for l in (card.get("lessons") or [])[:6]]
    return out


def _tool_search(args: dict) -> dict:
    q = str(args.get("query") or "").strip()
    if not q:
        return {"ok": False, "error": "query is required"}
    limit = max(1, min(int(args.get("limit") or 5), 10))
    cards = knowledge.retrieve_cards(q, limit=limit)
    return {"ok": True, "count": len(cards),
            "cards": [_compact_row(c) for c in cards],
            "note": "use read_card for full content"}


def _tool_read(args: dict) -> dict:
    cid = str(args.get("card_id") or "").strip()
    if not cid:
        return {"ok": False, "error": "card_id is required"}
    card = knowledge.read_card(cid)
    if card is None:
        return {"ok": False, "error": f"card not found: {cid}"}
    return {"ok": True, "card": _compact_card(card)}


def _tool_list(args: dict) -> dict:
    category = str(args.get("category") or "").strip().lower()
    tag = str(args.get("tag") or "").strip()
    limit = int(args.get("limit") or 0)
    cards = knowledge.list_cards()
    if category:
        cards = [c for c in cards
                 if str(c.get("category", "")).lower() == category]
    if tag:
        cards = [c for c in cards if tag in (c.get("tags") or [])]
    total = len(cards)
    if limit and limit > 0:
        cards = cards[:min(limit, 100)]
    return {"ok": True, "count": total, "returned": len(cards),
            "cards": [_compact_row(c) for c in cards]}


async def _tool_search_slack(args: dict) -> dict:
    """search_slack execution — legacy Slack search (messages + files).

    Needs the configured token (or a captured browser session) only; the
    legacy endpoints require just `search:read`. Errors are fed back to the
    model so it can answer from the vault instead.
    """
    from . import slack_client
    from .pipeline import pipeline
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        return {"ok": False,
                "error": "Slack is not configured — add the token in Settings"}
    q = str(args.get("query") or "").strip()
    if not q:
        return {"ok": False, "error": "query is required"}
    limit = max(1, min(int(args.get("limit") or 8), 20))
    client = slack_client.SlackReadOnlyClient(token)
    # Permalinks need the workspace domain (auth.test, cached); "" is fine —
    # rows then simply carry no link.
    try:
        domain = (await pipeline._workspace_info(client)).get("domain", "")
    except Exception:
        domain = ""
    try:
        data = await client.search(q, count=limit, domain=domain)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    n_m, n_f = len(data["messages"]), len(data["files"])
    return {"ok": True, "messages": data["messages"], "files": data["files"],
            "errors": data["errors"],
            "note": (f"{n_m} message(s), {n_f} file(s) — legacy search "
                     "respects the filters set in the Slack UI")}


# Ask AI collects citation candidates from read tool results so the answer
# can show WHERE it came from (cards, Slack messages, files). Deduped + capped.
_SOURCE_CAP = 12


def _source_key(s: dict) -> str:
    ident = s.get("id") or s.get("permalink") or s.get("title") or "?"
    return f"{s.get('type')}:{ident}"


def _collect_sources(name: str, result: dict, sources: list) -> None:
    """Record citation candidates from one read tool result (dedup, capped)."""
    if not isinstance(result, dict) or not result.get("ok"):
        return
    if len(sources) >= _SOURCE_CAP:
        return
    seen = {_source_key(s) for s in sources}

    def add(entry: dict) -> None:
        key = _source_key(entry)
        if key not in seen and len(sources) < _SOURCE_CAP:
            seen.add(key)
            sources.append(entry)

    if name == "search_cards":
        for c in result.get("cards") or []:
            add({"type": "card", "id": str(c.get("id") or ""),
                 "title": str(c.get("title") or "")})
    elif name == "read_card":
        card = result.get("card") or {}
        add({"type": "card", "id": str(card.get("id") or ""),
             "title": str(card.get("title") or "")})
    elif name == "search_slack":
        for m in result.get("messages") or []:
            add({"type": "slack_message",
                 "channel_id": str(m.get("channel_id") or ""),
                 "channel_name": str(m.get("channel_name") or ""),
                 "ts": str(m.get("ts") or ""),
                 "permalink": str(m.get("permalink") or ""),
                 "preview": _short(str(m.get("text") or ""), 120)})
        for f in result.get("files") or []:
            add({"type": "slack_file",
                 "title": str(f.get("title") or f.get("name") or ""),
                 "permalink": str(f.get("permalink") or "")})


def _tool_write(name: str, args: dict, user_name: str,
                writes: list, max_writes: int) -> dict:
    """create_card / update_card execution — the SAME validated helpers the
    MCP server uses. Write-capped per task; errors are fed back to the model."""
    if len(writes) >= max_writes:
        return {"ok": False,
                "error": (f"write limit reached ({max_writes} writes per task) "
                          f"— finish with a summary")}
    try:
        if name == "create_card":
            saved = knowledge.create_card_from_ai(args.get("card"), user_name)
            action = "created"
        else:
            saved = knowledge.update_card_from_ai(
                args.get("card_id"), args.get("card"), user_name)
            action = "updated"
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    writes.append({"action": action, "id": saved.get("id", ""),
                   "card": saved})
    return {"ok": True, "id": saved.get("id", ""),
            "title": saved.get("title", ""),
            "note": ("saved as a new card" if action == "created"
                     else "updated — old version backed up in trash")}


# ---------------------------------------------------------- Spotter tools

async def _tool_spotter_find_driver(args: dict) -> dict:
    """spotter_find_driver — a driver's contracts in Spotter TMS."""
    query = str(args.get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query (driver name) is required"}
    try:
        client = spotter.SpotterClient()
        contracts = await client.find_driver(query)
    except spotter.SpotterError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "count": len(contracts), "contracts": contracts[:10],
            "note": "status ':active' = current contract"}


async def _tool_spotter_statement(args: dict) -> dict:
    """spotter_statement — one statement (pay_date given) or the recent ones."""
    driver = str(args.get("driver") or "").strip()
    pay_date = str(args.get("pay_date") or "").strip()
    if not driver:
        return {"ok": False, "error": "driver name is required"}
    try:
        client = spotter.SpotterClient()
        contracts = await client.find_driver(driver)
        active = [c for c in contracts if str(c.get("status")) == ":active"]
        pool = active or contracts
        if not pool:
            return {"ok": False,
                    "error": f"no Spotter contract found for driver {driver!r}"}
        contract = pool[0]
        if pay_date:
            rec = await client.statement_for_contract(contract["contractId"],
                                                      pay_date)
            if rec is None:
                return {"ok": False,
                        "error": (f"no statement for {driver} on pay date "
                                  f"{pay_date} — pay dates are Thursdays")}
            return {"ok": True, "driver": driver, "contract": contract,
                    "statement": rec}
        stmts = await client.recent_statements(contract["contractId"], limit=4)
        return {"ok": True, "driver": driver, "contract": contract,
                "count": len(stmts), "statements": stmts,
                "note": "most recent statements, newest first"}
    except spotter.SpotterError as e:
        return {"ok": False, "error": str(e)}


async def _tool_spotter_po(args: dict) -> dict:
    """spotter_po — PO items charged to a driver in a date window."""
    driver = str(args.get("driver") or "").strip()
    if not driver:
        return {"ok": False, "error": "driver name is required"}
    try:
        client = spotter.SpotterClient()
        out = await client.po_for_driver(driver,
                                         str(args.get("start_date") or ""),
                                         str(args.get("end_date") or ""))
    except spotter.SpotterError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "driver": driver, "count": out["count"],
            "items": out["items"]}


async def _run_tool(name: str, args, user_name: str,
                    writes: list, max_writes: int,
                    read_only: bool = False) -> dict:
    """Dispatch one tool call. `args` is None when the arguments were not
    valid JSON — that is fed back as an error so the model can retry.

    `read_only` (Ask AI mode) refuses any write tool the model calls anyway,
    so the loop can never touch the vault even if the model ignores the
    offered tool list. Slack search and the Spotter tools are async (httpx);
    everything else is not.
    """
    if args is None:
        return {"ok": False, "error": "arguments were not valid JSON"}
    if name == "search_cards":
        return _tool_search(args)
    if name == "read_card":
        return _tool_read(args)
    if name == "list_cards":
        return _tool_list(args)
    if name == "search_slack":
        return await _tool_search_slack(args)
    if name == "spotter_find_driver":
        return await _tool_spotter_find_driver(args)
    if name == "spotter_statement":
        return await _tool_spotter_statement(args)
    if name == "spotter_po":
        return await _tool_spotter_po(args)
    if read_only and name in WRITE_TOOLS:
        return {"ok": False,
                "error": ("read-only mode — create_card/update_card are not "
                          "available here; answer the question instead")}
    if name in WRITE_TOOLS:
        return _tool_write(name, args, user_name, writes, max_writes)
    return {"ok": False, "error": f"unknown tool: {name}"}


def _parse_tool_call(tc: dict) -> tuple:
    """(name, args|None) from one OpenAI tool_call. args is None when the
    arguments string was not valid JSON."""
    fn = tc.get("function") or {}
    name = str(fn.get("name") or "").strip()
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return name, raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return name, None
        return name, parsed if isinstance(parsed, dict) else None
    return name, {}


def _short(text: str, cap: int) -> str:
    text = str(text or "")
    return text if len(text) <= cap else text[:cap] + "…"


_STEP_DETAIL_CAP = 160      # per-step detail text shown in the live log
_THINKING_CAP = 300         # reasoning excerpt shown in the live log


def _step_detail(name: str, args) -> str:
    """One-line, human-readable summary of a tool call's arguments."""
    args = args if isinstance(args, dict) else {}
    try:
        if name == "search_cards":
            return f'"{_short(str(args.get("query") or ""), 80)}"'
        if name == "read_card":
            return str(args.get("card_id") or "?")
        if name == "list_cards":
            bits = [str(args[k]) for k in ("category", "tag") if args.get(k)]
            return ", ".join(bits) or "all cards"
        if name == "search_slack":
            return f'Slack: "{_short(str(args.get("query") or ""), 80)}"'
        if name == "spotter_find_driver":
            return f'Spotter: "{_short(str(args.get("query") or ""), 80)}"'
        if name in ("spotter_statement", "spotter_po"):
            bits = [str(args.get("driver") or "?")]
            if args.get("pay_date"):
                bits.append(str(args["pay_date"]))
            return ", ".join(bits)
        if name in WRITE_TOOLS:
            card = args.get("card") or {}
            title = _short(str(card.get("title") or ""), 60)
            cid = str(args.get("card_id") or "")
            return f"{title} ({cid})" if cid else title
    except Exception:
        pass
    return ""


def _result_detail(name: str, result: dict) -> str:
    """One-line summary of a tool RESULT for the live log."""
    if not isinstance(result, dict):
        return ""
    if not result.get("ok"):
        return _short(str(result.get("error") or "failed"), _STEP_DETAIL_CAP)
    try:
        if name == "search_cards":
            n = int(result.get("count") or 0)
            return f"{n} match{'es' if n != 1 else ''}"
        if name == "read_card":
            return f"card {_short(str((result.get('card') or {}).get('title') or ''), 60)}"
        if name == "list_cards":
            return f"{result.get('returned', 0)} of {result.get('count', 0)} cards"
        if name == "search_slack":
            return (f"{len(result.get('messages') or [])} message(s), "
                    f"{len(result.get('files') or [])} file(s)")
        if name == "spotter_find_driver":
            return f"{result.get('count', 0)} contract(s)"
        if name == "spotter_statement":
            s = result.get("statement") or {}
            if s:
                return (f"statement {s.get('payDate')}: net "
                        f"{s.get('netPay')}")
            return f"{result.get('count', 0)} statement(s)"
        if name == "spotter_po":
            return f"{result.get('count', 0)} PO item(s)"
        if name in WRITE_TOOLS:
            return _short(str(result.get("note") or result.get("id") or "saved"),
                          _STEP_DETAIL_CAP)
    except Exception:
        pass
    return ""


async def _emit_step(on_step, step: dict) -> None:
    """Fire one step to the live listener. A broken/slow listener must never
    break (or stall) the review — all exceptions are swallowed."""
    if on_step is None:
        return
    try:
        await on_step(step)
    except Exception:
        pass


# The loop can end WITHOUT usable text two ways: the round cap is hit while
# the model still wants tools (the last message is a tool-call turn with empty
# content), or the model's final turn comes back thinking-only (empty content,
# no tool calls). Without a rescue the caller shows "(no answer)" — the user
# gets nothing even though the searches already ran. These nudges force one
# written turn: FORCE_TEXT_TEXT for the one-shot review flow, FORCE_SUMMARY_TEXT
# for the interactive chat (summary so far + ask permission to continue).
FORCE_TEXT_TEXT = ("Stop calling tools — write your final answer now as plain "
                   "text, from what you have already found. If nothing covers "
                   "the question, say so plainly.")

FORCE_SUMMARY_TEXT = ("You reached the research round limit for this turn. "
                      "Write your reply now as plain text — no more tool "
                      "calls. If you already have enough to answer the "
                      "question, answer it fully. If you were cut off "
                      "mid-research: summarize what you found so far, note "
                      "what is still missing or unverified, and finish by "
                      "asking the user whether they want you to continue "
                      "researching.")


async def _force_text_answer(cfg, messages, tools, purpose, out=None,
                             nudge=FORCE_TEXT_TEXT) -> dict | None:
    """One best-effort turn that forces a written answer (no tool calls).

    Appends the nudge above and asks again — first with tool_choice='none'
    (the spec way to forbid tools); providers that reject 'none' fall back to
    'auto' with the same nudge. Returns the new message dict only when it has
    non-empty content; None otherwise (every attempt errored or stayed empty).
    Never raises — the rescue must not break the caller."""
    msgs = list(messages) + [{"role": "user", "content": nudge}]
    for choice in ("none", "auto"):
        try:
            msg = await chat_tools(cfg, msgs, tools, tool_choice=choice,
                                   timeout=120, out=out, purpose=purpose)
        except Exception:
            continue
        if str(msg.get("content") or "").strip():
            return msg
    return None


# ---------------------------------------------------------------- the loop

async def _run_loop(cfg, messages, writes, transcript, user_name,
                    max_rounds, max_writes, out, on_step=None,
                    tools=TOOLS, read_only=False, sources=None,
                    purpose="agent-cards") -> tuple:
    """Model <-> tools until the model replies without tool calls (or the
    round cap is hit). Returns (final message dict, rounds used).

    `tools` picks the offered schema list (ASK_TOOLS for Ask AI); `read_only`
    refuses write tools even if the model calls them anyway; `sources`
    (optional list) collects citation candidates from read results."""
    rounds = 0
    msg = {"content": "", "tool_calls": []}
    last_thinking = ""
    while rounds < max_rounds:
        rounds += 1
        msg = await chat_tools(cfg, messages, tools, timeout=120, out=out,
                               purpose=purpose)
        thinking = str((out or {}).get("thinking") or "")
        if thinking and thinking != last_thinking:
            last_thinking = thinking
            await _emit_step(on_step,
                             {"type": "thinking",
                              "text": _short(thinking, _THINKING_CAP)})
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            return msg, rounds
        messages.append({"role": "assistant",
                         "content": msg.get("content") or "",
                         "tool_calls": tool_calls})
        for tc in tool_calls:
            name, args = _parse_tool_call(tc)
            raw_args = ((tc.get("function") or {}).get("arguments"))
            transcript.append(f"[round {rounds}] model -> tool {name or '?'} "
                              f"{_short(raw_args if isinstance(raw_args, str) else json.dumps(raw_args), 400)}")
            await _emit_step(on_step, {"type": "tool", "tool": name or "?",
                                       "detail": _step_detail(name, args)})
            result = await _run_tool(name, args, user_name, writes,
                                     max_writes, read_only)
            result_text = json.dumps(result, ensure_ascii=False)
            transcript.append(f"  result: {_short(result_text, _MAX_TRANSCRIPT_LINE)}")
            if sources is not None:
                _collect_sources(name, result, sources)
            await _emit_step(on_step,
                             {"type": "result", "tool": name or "?",
                              "ok": bool(isinstance(result, dict)
                                         and result.get("ok")),
                              "detail": _result_detail(name, result)})
            messages.append({"role": "tool",
                             "tool_call_id": str(tc.get("id") or ""),
                             "content": result_text[:_MAX_TOOL_RESULT_CHARS]})
    return msg, rounds


async def run_review(cfg, channel_name: str, sender: str, message_text: str,
                     result: dict, notes: str, user_name: str,
                     categories=None, tags=None,
                     max_rounds: int = 8, max_writes: int = 4,
                     out: dict | None = None, on_step=None) -> dict:
    """Run the knowledge agent over ONE reviewed message.

    `on_step` is an optional async callback receiving one dict per visible
    step (thinking / tool / result / nudge / final) for live UI display; it
    is fully fail-safe.

    Returns {"final": str, "writes": [{"action","id","card"}], "transcript":
    str, "rounds": int, "thinking": str}. Writes are already saved and
    changelogged (with the audit transcript) by the time this returns.
    Raises ai_client.AIError when the provider call itself fails.
    """
    out = out if out is not None else {}
    system, user = build_agent_prompts(channel_name, sender, message_text,
                                       result, notes, categories, tags)
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": user}]
    transcript = ["=== knowledge agent run (review) ==="]
    writes: list = []

    msg, rounds = await _run_loop(cfg, messages, writes, transcript,
                                  user_name, max_rounds, max_writes, out,
                                  on_step)

    # No writes yet? One nudge, then a short second loop — knowledge must
    # not be lost silently.
    if not writes:
        if msg.get("content"):
            transcript.append(f"[round {rounds}] model (no writes): "
                              f"{_short(msg['content'], _MAX_TRANSCRIPT_LINE)}")
        await _emit_step(on_step, {"type": "nudge",
                                   "text": "No card written yet — asking the "
                                           "model to write one."})
        messages.append({"role": "user", "content": NUDGE_TEXT})
        msg2, rounds2 = await _run_loop(cfg, messages, writes, transcript,
                                        user_name, 3, max_writes, out,
                                        on_step)
        rounds += rounds2
        if msg2.get("tool_calls") or not msg2.get("content"):
            msg = msg2 or msg

    # Still no text? (round cap hit mid-tool, or thinking-only final turn)
    # Force one written answer so the popup never shows "(no answer)".
    if not str(msg.get("content") or "").strip():
        await _emit_step(on_step, {"type": "nudge",
                                   "text": "No reply text yet — asking the "
                                           "model to write one."})
        msg3 = await _force_text_answer(cfg, messages, TOOLS,
                                        "agent-cards", out)
        if msg3 and str(msg3.get("content") or "").strip():
            msg = msg3
            rounds += 1

    transcript.append(f"[final] {_short(msg.get('content') or '(no reply)', _MAX_TRANSCRIPT_LINE)}")
    await _emit_step(on_step, {"type": "final",
                               "text": _short(msg.get("content") or "(no reply)",
                                              _STEP_DETAIL_CAP)})

    # Audit trail: one changelog entry per write, carrying the agent
    # transcript (shape "agent" — the log UI shows it behind 'show response').
    ai_meta = knowledge.ai_log_meta("\n".join(transcript), "agent")
    for w in writes:
        card = w.get("card") or {}
        detail = (f"reviewed message from #{channel_name or '?'}"
                  + (" — updated existing card" if w["action"] == "updated"
                     else " (agent loop)"))
        knowledge.log_change(w["action"], w.get("id", ""), user_name,
                             detail=detail, title=card.get("title", ""),
                             ai=ai_meta)
    return {"final": msg.get("content") or "",
            "writes": writes,
            "transcript": "\n".join(transcript),
            "rounds": rounds,
            "thinking": out.get("thinking", "")}


# Chat-session history caps: the client holds the session, so a long
# conversation can grow — keep the loop bounded and each turn small.
_CHAT_HISTORY_CAP = 40      # past turns replayed
_CHAT_MSG_CAP = 4000        # chars per replayed turn


async def run_chat(cfg, history: list, user_content, user_name: str,
                   max_rounds: int = 16, out: dict | None = None,
                   on_step=None) -> dict:
    """READ-ONLY multi-turn chat session (the Ask AI modal).

    `history` is the client-held conversation so far (OpenAI-style text
    turns: role user/assistant). `user_content` is the CURRENT user message:
    a plain string, or a list of OpenAI content parts (text / image_url)
    when attachments ride along. The loop is stateless — the caller keeps
    the session and closing the modal discards it.

    `on_step` is an optional async callback receiving one dict per visible
    step (thinking / tool / result / final) for live UI display; it is fully
    fail-safe. `sources` collects citation candidates (cards, Slack messages,
    files) from every read tool result.

    Returns {"final": str, "sources": [...], "transcript": str, "rounds": int,
    "thinking": str}. Nothing is ever written — the loop refuses write tools
    even if the model calls them anyway. `final` is never empty: when the loop
    ends without text (round cap hit mid-tool, or a thinking-only final turn)
    a forced-text rescue turn takes over; only if that fails too does a
    graceful fallback message come back. The 16-round cap fits a full
    deep-research chain (vault search -> read two cards -> two Slack
    variations -> Spotter driver/statement/PO lookups -> final answer) with
    room for retries. When the cap IS hit, the rescue asks the model for a
    SUMMARY of what it found so far plus permission to continue — the user
    answers "continue" in the same session and research resumes (the summary
    rides along in the client-held history).
    Raises ai_client.AIError when the provider call itself fails.
    """
    out = out if out is not None else {}
    messages = [{"role": "system", "content": CHAT_SYSTEM_PROMPT}]
    for m in (history or [])[-_CHAT_HISTORY_CAP:]:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip()
        content = m.get("content")
        if isinstance(content, list):      # tolerate part-lists in history
            content = " ".join(str(p.get("text") or "")
                               for p in content
                               if isinstance(p, dict)
                               and p.get("type") == "text")
        content = str(content or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content[:_CHAT_MSG_CAP]})
    messages.append({"role": "user", "content": user_content})
    transcript = ["=== knowledge agent chat session ==="]
    writes: list = []
    sources: list = []

    msg, rounds = await _run_loop(cfg, messages, writes, transcript,
                                  user_name, max_rounds, 0, out, on_step,
                                  tools=ASK_TOOLS, read_only=True,
                                  sources=sources, purpose="agent-chat")

    # No usable text? The round cap may have hit while the model still wanted
    # tools, or its final turn was thinking-only (empty content). Force one
    # written turn: a summary of the research so far + permission to continue
    # — "(no answer)" is never acceptable while sources were already found.
    if not str(msg.get("content") or "").strip():
        await _emit_step(on_step, {"type": "nudge",
                                   "text": "Research cut off — asking the "
                                           "model for a summary so far."})
        msg2 = await _force_text_answer(cfg, messages, ASK_TOOLS,
                                        "agent-chat", out,
                                        nudge=FORCE_SUMMARY_TEXT)
        if msg2:
            msg = msg2
            rounds += 1

    final = str(msg.get("content") or "").strip()
    if not final:
        # Last resort: the rescue failed too. Say so honestly instead of an
        # empty bubble — sources (if any) still render below the answer.
        final = ("I searched, but the model returned no written answer. "
                 + ("The sources it found are listed below — try asking again "
                    "or rephrase the question." if sources else
                    "Please try again or rephrase the question."))

    transcript.append(f"[final] {_short(final or '(no reply)', _MAX_TRANSCRIPT_LINE)}")
    await _emit_step(on_step, {"type": "final",
                               "text": _short(final or "(no reply)",
                                              _STEP_DETAIL_CAP)})
    return {"final": final,
            "sources": sources,
            "transcript": "\n".join(transcript),
            "rounds": rounds,
            "thinking": out.get("thinking", "")}