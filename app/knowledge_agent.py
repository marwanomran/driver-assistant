"""In-app knowledge agent — a tool-using loop over the vault.

The Review button gives the chat model the same read-then-write capability
the MCP server exposes to external clients: search_cards / read_card /
list_cards / create_card / update_card. The model checks what already exists
BEFORE writing (instead of being handed the whole vault as prompt context),
and can UPDATE an existing card when the message refines it, or CREATE a new
one when the knowledge is genuinely new.

The Ask AI button runs the same loop in READ-ONLY mode over a smaller tool
set (search_cards / read_card / list_cards + search_slack): the model answers
a question from the vault first, and searches Slack messages + files (legacy
search.messages / search.files — scope search:read only) when the vault does
not cover it. It never writes anything — no cards, no Slack posts.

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

# Ask AI runs read-only: the three vault read tools + Slack search. No write
# tool is offered, and the loop refuses any write call that slips through.
ASK_TOOLS = [TOOLS[0], TOOLS[1], TOOLS[2], SEARCH_SLACK_SCHEMA]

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


CHAT_SYSTEM_PROMPT = """You are Driver Assistant's Ask AI chat session. You hold a conversation with a dispatcher, using the vault first and Slack second.

Tools:
- search_cards(query, limit): keyword search over existing cards. Start every question here.
- read_card(card_id): full content of one card.
- list_cards(limit, category, tag): compact index of all cards.
- search_slack(query, limit): search Slack MESSAGES and FILES (legacy search). Use ONLY when the vault does not cover the question. Read-only.

How to work:
1. Search the vault (1-3 searches). Read the best candidate(s) with read_card.
2. If the vault answers the question -> answer from the cards.
3. If the vault does not cover it -> call search_slack with focused keywords (try 1-2 variations), then answer from the results.
4. If neither covers it -> say plainly that you could not find an answer. Never invent facts, numbers or links.
5. Images and attached files in the user's message are part of the question — read them carefully.

Reply rules:
- Answer in the user's language, concise and practical.
- Cite where each part came from: card titles, or Slack channel names / file names.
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


async def _run_tool(name: str, args, user_name: str,
                    writes: list, max_writes: int,
                    read_only: bool = False) -> dict:
    """Dispatch one tool call. `args` is None when the arguments were not
    valid JSON — that is fed back as an error so the model can retry.

    `read_only` (Ask AI mode) refuses any write tool the model calls anyway,
    so the loop can never touch the vault even if the model ignores the
    offered tool list. Slack search is async (httpx); everything else is not.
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
                   max_rounds: int = 6, out: dict | None = None,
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
    even if the model calls them anyway.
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

    transcript.append(f"[final] {_short(msg.get('content') or '(no reply)', _MAX_TRANSCRIPT_LINE)}")
    await _emit_step(on_step, {"type": "final",
                               "text": _short(msg.get("content") or "(no reply)",
                                              _STEP_DETAIL_CAP)})
    return {"final": msg.get("content") or "",
            "sources": sources,
            "transcript": "\n".join(transcript),
            "rounds": rounds,
            "thinking": out.get("thinking", "")}