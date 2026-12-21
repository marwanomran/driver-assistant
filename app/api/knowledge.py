"""Knowledge Vault + Ask-AI routes (baseline `app/server.py:2171–3023`).

The vault routes (changelog, cards, graph, review/manual/update), the Ask-AI
chat session, and the shared helpers `_current_user_name` (also used by
sync.py) and `_pdf_text`. External modules per 01-server.md §7.1: `db`,
`feed`, `pipeline`, `knowledge`, `knowledge_agent`, `hub`, `chat`, `AIError`.
"""
import base64
import os
import time
import uuid

from fastapi import APIRouter
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .. import db, hub, knowledge, knowledge_agent
from ..activity import feed
from ..ai_client import AIError, chat
from ..pipeline import pipeline

router = APIRouter()


def _server():
    """Call-time resolver for the `app.server` monkeypatch surface
    (01-server.md §7.3:379): tests rebind `server.chat`; call sites resolve
    through the server module at call time (same principle as
    `app/engine/seams.py`) so the patch still wins after the split."""
    from .. import server
    return server


# ---------------- knowledge vault ----------------
# A case-by-case knowledge base built from user-reviewed chat messages.
# JSON is the source of truth; HTML views are derived. Retrieval feeds the
# classification and reply-suggestion prompts (fail-safe everywhere).

def _current_user_name() -> str:
    """The user name from Settings — stamps the knowledge change log so every
    card change is attributable (forward-compatible with a centralized hub)."""
    try:
        return str(db.get_setting("user_name", "") or "").strip()[:80]
    except Exception:
        return ""


@router.get("/api/knowledge/changelog")
async def knowledge_changelog(limit: int = 50):
    """Who changed what in the vault, newest first. Full model replies are
    omitted here to keep the list light — the log UI fetches them per entry
    on demand via /api/knowledge/changelog/{id}/response."""
    entries = knowledge.read_changelog(limit=max(1, min(limit, 500)))
    for e in entries:
        ai = e.get("ai")
        if isinstance(ai, dict) and "response" in ai:
            e["ai"] = {k: v for k, v in ai.items() if k != "response"}
    return {"ok": True, "count": len(entries), "entries": entries}


@router.get("/api/knowledge/changelog/{entry_id}/response")
async def knowledge_changelog_response(entry_id: str):
    """The raw model reply recorded on one changelog entry (the log UI's
    'show response' button)."""
    entry = knowledge.find_changelog_entry(entry_id)
    if not entry:
        return JSONResponse({"ok": False, "error": "entry not found"},
                            status_code=404)
    ai = entry.get("ai") or {}
    return {"ok": True, "shape": ai.get("shape", ""),
            "chars": ai.get("chars", 0),
            "repaired": bool(ai.get("repaired")),
            "response": ai.get("response", "")}


@router.get("/api/knowledge/cards")
async def knowledge_cards():
    """Manifest index — every card (id, title, category, tags, lessons, status)."""
    cards = knowledge.list_cards()
    return {"ok": True, "count": len(cards), "cards": cards}


@router.get("/api/knowledge/graph")
async def knowledge_graph():
    """Nodes + edges for the graph view (see knowledge.graph_data). Nodes
    carry their degree so the view can size them; edges are explicit manifest
    links (kind 'link') plus faint shared-tag associations (kind 'tag').
    Manifest-only — never HTML."""
    return knowledge.graph_data(knowledge.load_manifest())


@router.get("/api/knowledge/cards/{card_id}")
async def knowledge_card_get(card_id: str):
    """One full card plus its server-rendered HTML fragment (deterministic —
    the AI never writes markup)."""
    card = knowledge.read_card(card_id)
    if card is None:
        return JSONResponse({"ok": False, "error": "card not found"},
                            status_code=404)
    title_of = {c.get("id", ""): c.get("title", "")
                for c in knowledge.list_cards()}
    cards_of, backlinks = knowledge.reference_context(
        card_id, card.get("links"))
    return {"ok": True, "card": card,
            "html": knowledge.render_card_fragment(card, title_of,
                                                  cards_of=cards_of,
                                                  backlinks=backlinks)}


@router.get("/knowledge/cards/{card_id}.html")
async def knowledge_card_page(card_id: str):
    """One card as a full standalone web page (serves the derived .html when
    present, otherwise renders it on the fly). Used by the graph view's
    "Open as page" button so cards behave like real website articles."""
    path = knowledge._html_path(card_id)
    if os.path.isfile(path):
        return FileResponse(path, media_type="text/html")
    card = knowledge.read_card(card_id)
    if card is None:
        return JSONResponse({"ok": False, "error": "card not found"},
                            status_code=404)
    return HTMLResponse(knowledge.render_card_document(card))


@router.post("/api/knowledge/cards")
async def knowledge_card_save(payload: dict):
    """Save/replace one card. The server owns id/status/origin/updated;
    content fields are validated against the controlled vocabulary."""
    raw = payload.get("card") if isinstance(payload.get("card"), dict) else payload
    card_id = str(raw.get("id") or "").strip()
    if not card_id:
        return JSONResponse({"ok": False, "error": "card id is required"},
                            status_code=400)
    m = knowledge.load_manifest()
    card = knowledge.validate_card(raw,
                                   existing_ids=set(m.get("cards", {}).keys()))
    card["id"] = card_id
    card["updated"] = time.strftime("%Y-%m-%d")
    user = _current_user_name()
    existed = card_id in m.get("cards", {})
    card["updated_by"] = user
    if not card.get("created_by"):
        card["created_by"] = user
    knowledge.save_card(card)
    knowledge.log_change("updated" if existed else "created", card_id, user,
                         detail="edited in the Knowledge tab",
                         title=card.get("title", ""))
    await feed.publish("knowledge",
                       f"Knowledge saved: {card.get('title') or card_id}")
    return {"ok": True, "card": card}


@router.delete("/api/knowledge/cards/{card_id}")
async def knowledge_card_delete(card_id: str):
    # Deletes are hub-only: the hub machine is the source of truth, and a
    # client that deleted a card would just re-pull it on the next sync (or
    # lose it everywhere via the delete-propagating sync). "Hub machine" =
    # the sync domain resolves to this machine's IP, or DA_HUB_MODE=1.
    if not hub.hub_mode():
        return JSONResponse(
            {"ok": False,
             "error": "cards can only be deleted on the hub machine"},
            status_code=403)
    card = knowledge.read_card(card_id)
    title = (card or {}).get("title", "")
    removed = knowledge.delete_card(card_id)
    if not removed:
        return JSONResponse({"ok": False, "error": "card not found"},
                            status_code=404)
    user = _current_user_name()
    knowledge.log_change("deleted", card_id, user,
                         detail="deleted from the Knowledge tab", title=title)
    await feed.publish("knowledge", f"Knowledge removed: {card_id}")
    return {"ok": True, "removed": True}


@router.post("/api/knowledge/review")
async def knowledge_review(payload: dict):
    """Turn ONE user-reviewed message into a knowledge card.

    Payload: {channel_id, channel_name?, ts, text, sender?, result?, notes?,
              review_id?}

    When the client sends a review_id, every agent step is broadcast live
    over the WebSocket as transient "review-step" events tagged with it, so
    the review popup shows the AI's work round by round.

    The active chat provider runs as a TOOL-USE agent over the vault
    (knowledge_agent): it searches and reads existing cards first, then
    creates a new card or updates an existing one (the old version is backed
    up to trash, so it is reversible). Decision models are refused with a
    clear error. Providers that ignore tools, or agents that write nothing,
    fall back to the single-shot JSON prompt; if that reply is malformed it
    gets ONE repair retry; if that still fails, the raw text is kept as a
    minimal card — knowledge is never lost, and vault problems never touch
    the classification pipeline.
    """
    text = str(payload.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "message text is required"},
                            status_code=400)
    cfg = pipeline.provider_cfg()
    if cfg.get("kind") == "decision":
        return JSONResponse(
            {"ok": False,
             "error": f"{cfg.get('label', 'active')} is a decision model — it "
                      "cannot write knowledge cards. Pick a chat provider in "
                      "Settings to use Review."},
            status_code=400)

    channel_id = str(payload.get("channel_id") or "")
    channel_name = str(payload.get("channel_name") or channel_id)
    ts = str(payload.get("ts") or "")
    sender = str(payload.get("sender") or "")
    notes = str(payload.get("notes") or "")
    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}

    # Live step log: every agent step is broadcast over the WebSocket as a
    # transient "review-step" event tagged with this review_id, so the open
    # review popup can show what the AI is doing round by round. Nothing is
    # persisted — the audit transcript on the changelog is the permanent
    # record.
    rid = str(payload.get("review_id") or "").strip() or uuid.uuid4().hex

    async def on_step(step):
        await feed.publish_transient(
            "review-step", "", {"review_id": rid, "step": step})

    m = knowledge.load_manifest()
    cats, tags = knowledge.vocabulary(m)
    card_id = knowledge.case_card_id(channel_name, channel_id, ts)
    existing = [c for cid, c in m.get("cards", {}).items() if cid != card_id]
    uname = _current_user_name()

    # Provider hand-over mirrors reply suggestions: with fallback ON, a failing
    # provider hands over to the next enabled chat provider (logged in the feed).
    attempts = [cfg]
    if pipeline.provider_fallback_enabled():
        attempts = [c for _n, c in pipeline.enabled_provider_chain()
                    if c.get("kind") != "decision"] or [cfg]

    # ---- agent path: the model searches/reads the vault via tools, then
    # writes — create_card for new knowledge, update_card when the message
    # refines an existing card (old version backed up to trash first).
    agent = None
    agent_err: Exception | None = None
    for acfg in attempts:
        try:
            agent = await knowledge_agent.run_review(
                acfg, channel_name, sender, text[:4000], result, notes,
                uname, cats, tags, on_step=on_step)
            break
        except AIError as e:
            agent_err = e
            if acfg is not attempts[-1]:
                await feed.publish(
                    "error",
                    f"{acfg.get('label') or '?'} failed ({e}) — trying the "
                    f"next chat provider for knowledge review")
    if agent is None:
        await feed.publish("error", f"Knowledge review failed: {agent_err}")
        return JSONResponse({"ok": False, "error": str(agent_err)},
                            status_code=400)

    writes = agent.get("writes") or []
    if writes:
        primary = writes[0]
        saved = primary.get("card") or {}
        verb = "updated" if primary.get("action") == "updated" else "saved"
        await feed.publish("knowledge",
                           f"Knowledge {verb}: "
                           f"{saved.get('title') or saved.get('id', '?')}")
        resp = {"ok": True, "card": saved,
                "updated": primary.get("action") == "updated",
                "summary": agent.get("final", "")}
        if len(writes) > 1:
            resp["cards"] = [w.get("card") for w in writes]
            resp["warning"] = (f"The agent wrote {len(writes)} cards — "
                               f"see the Knowledge tab.")
        return resp

    # The agent wrote nothing. If its final text is a card JSON (providers
    # that ignore tools reply this way), use it; otherwise fall back to the
    # proven single-shot prompt.
    obj, err = knowledge.parse_ai_json(agent.get("final", ""))
    if obj is None:
        system, user = knowledge.build_review_prompt(
            channel_name, sender, text[:4000], result, notes, existing, cats, tags)
        out: dict = {}
        try:
            raw = await _server().chat(attempts[0], system, user, timeout=60, out=out,
                             purpose="knowledge-review")
        except AIError as e:
            await feed.publish("error", f"Knowledge review failed: {e}")
            return JSONResponse({"ok": False, "error": str(e)},
                                status_code=400)
        obj, err = knowledge.parse_ai_json(raw)
        if obj is None:
            # One repair retry, then keep the raw text instead of losing it.
            try:
                raw2 = await _server().chat(attempts[0],
                                  system + "\n\n" + knowledge.REPAIR_PROMPT,
                                  user, timeout=60, purpose="knowledge-review")
                obj, err = knowledge.parse_ai_json(raw2)
            except AIError:
                obj, err = None, "repair attempt failed"

    if obj is None:
        card = knowledge.fallback_card(text, notes, channel_name, channel_id, ts)
        card["created_by"] = uname
        card["updated_by"] = uname
        knowledge.save_card(card)
        knowledge.log_change("created", card.get("id", ""), uname,
                             detail=f"from #{channel_name or channel_id} (raw text)",
                             title=card.get("title", ""))
        preview = (card.get("title") or "")[:60]
        await feed.publish("knowledge", f"Knowledge saved (raw text): {preview}")
        return {"ok": True, "card": card, "raw_fallback": True,
                "warning": "The model's reply wasn't valid JSON — the raw "
                           "message text was saved as the card instead."}

    # Server-owned fields; AI output only fills title/category/tags/lessons/
    # sections/links. Deterministic id: same message on another instance
    # produces the same id, so a future hub merges cleanly.
    obj["channel"] = channel_name
    obj["user_notes"] = notes
    obj["status"] = "approved"
    obj["created_by"] = uname
    obj["updated_by"] = uname
    card = knowledge.validate_card(obj, existing_ids={c.get("id", "")
                                                      for c in existing})
    card["id"] = card_id
    card["type"] = "case"
    knowledge.save_card(card)
    knowledge.log_change("created", card_id, uname,
                         detail=f"reviewed message from #{channel_name or channel_id}",
                         title=card.get("title", ""))
    await feed.publish("knowledge",
                       f"Knowledge saved: {card.get('title') or card_id}")
    return {"ok": True, "card": card}


@router.post("/api/knowledge/manual")
async def knowledge_manual(payload: dict):
    """Create one or more knowledge cards from a user-provided description.

    Payload: {text, review_id?}

    The active chat provider writes the card(s) as pure JSON (a single card,
    or {"cards": [...]} for several distinct facts); the server validates and
    stores each. Decision models are refused with a clear error.

    When the client sends a review_id, every step is broadcast live over the
    WebSocket as transient "review-step" events tagged with it (same mechanism
    as the review popup); nothing is persisted.
    """
    text = str(payload.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "description is required"},
                            status_code=400)

    # Live step log (same mechanism as the review popup): best-effort, never
    # fails the request; no-op when the client did not send a review_id.
    rid = str(payload.get("review_id") or "").strip()

    async def step(step_type: str, detail: str) -> None:
        if not rid:
            return
        try:
            await feed.publish_transient(
                "review-step", "",
                {"review_id": rid, "step": {"type": step_type,
                                            "detail": detail}})
        except Exception:
            pass

    cfg = pipeline.provider_cfg()
    if cfg.get("kind") == "decision":
        return JSONResponse(
            {"ok": False,
             "error": f"{cfg.get('label', 'active')} is a decision model — it "
                      "cannot write knowledge cards. Pick a chat provider in "
                      "Settings to use manual creation."},
            status_code=400)

    m = knowledge.load_manifest()
    cats, tags = knowledge.vocabulary(m)
    existing = list(m.get("cards", {}).values())
    system, user = knowledge.build_manual_prompt(text[:4000], existing, cats, tags)

    # Provider hand-over mirrors review: with fallback ON, a failing provider
    # hands over to the next enabled chat provider.
    attempts = [cfg]
    if pipeline.provider_fallback_enabled():
        attempts = [c for _n, c in pipeline.enabled_provider_chain()
                    if c.get("kind") != "decision"] or [cfg]

    raw = ""
    out: dict = {}
    for i, acfg in enumerate(attempts):
        out.clear()
        await step("ask", f"Asking {acfg.get('label') or '?'} to write "
                          f"the card(s)…")
        try:
            raw = await _server().chat(acfg, system, user, timeout=60, out=out,
                             purpose="knowledge-manual")
            break
        except AIError as e:
            if i + 1 < len(attempts):
                await step("error", f"{acfg.get('label') or '?'} failed "
                                    f"({e}) — trying the next chat provider")
                await feed.publish(
                    "error",
                    f"{acfg.get('label') or '?'} failed ({e}) — trying the "
                    f"next chat provider for manual knowledge creation")
            else:
                await feed.publish("error", f"Manual knowledge creation failed: {e}")
                return JSONResponse({"ok": False, "error": str(e)},
                                    status_code=400)

    if out.get("thinking"):
        await step("thinking", str(out["thinking"])[:300])
    obj, err = knowledge.parse_ai_json(raw)
    raws = knowledge.manual_cards(obj) if obj is not None else []
    repaired = False
    if not raws:
        # One repair retry, then keep the raw text instead of losing it.
        await step("nudge", "The reply wasn't valid JSON — asking once more.")
        try:
            raw2 = await _server().chat(attempts[0],
                              system + "\n\n" + knowledge.REPAIR_PROMPT,
                              user, timeout=60, purpose="knowledge-manual")
            obj, err = knowledge.parse_ai_json(raw2)
            raws = knowledge.manual_cards(obj) if obj is not None else []
            if raws:
                repaired, raw = True, raw2  # log the reply that produced them
        except AIError:
            obj, err = None, "repair attempt failed"
            raws = []
    uname = _current_user_name()
    if not raws:
        await step("nudge", "The model's reply wasn't valid JSON — saving "
                            "your raw text as the card instead.")
        card = knowledge.fallback_card(text, "", "manual", "manual", "")
        card["created_by"] = uname
        card["updated_by"] = uname
        knowledge.save_card(card)
        knowledge.log_change("created", card.get("id", ""), uname,
                             detail="written manually (raw text)",
                             title=card.get("title", ""),
                             ai=knowledge.ai_log_meta(raw, "raw-fallback",
                                                      repaired=repaired))
        preview = (card.get("title") or "")[:60]
        await feed.publish("knowledge", f"Manual knowledge saved (raw text): {preview}")
        return {"ok": True, "card": card, "raw_fallback": True,
                "warning": "The model's reply wasn't valid JSON — the raw "
                           "description was saved as the card instead."}

    # Server-owned fields; deterministic ids. Cards saved earlier in the same
    # batch join the link vocabulary so later cards may relate to them.
    existing_ids = {c.get("id", "") for c in existing}
    shape = "batch" if len(raws) >= 2 else "single"
    ai_meta = knowledge.ai_log_meta(raw, shape, repaired=repaired)
    saved = []
    for ro in raws:
        card_id = f"manual--{uuid.uuid4().hex[:12]}"
        ro["channel"] = "manual"
        ro["user_notes"] = ""
        ro["status"] = "approved"
        ro["created_by"] = uname
        ro["updated_by"] = uname
        card = knowledge.validate_card(ro, existing_ids=existing_ids)
        card["id"] = card_id
        card["type"] = "case"
        knowledge.save_card(card)
        knowledge.log_change("created", card_id, uname,
                             detail="written manually",
                             title=card.get("title", ""), ai=ai_meta)
        existing_ids.add(card_id)
        saved.append(card)

    if len(saved) == 1:
        await feed.publish("knowledge",
                           f"Manual knowledge saved: "
                           f"{saved[0].get('title') or saved[0]['id']}")
    else:
        await feed.publish("knowledge",
                           f"Manual knowledge saved: {len(saved)} cards")
    return {"ok": True, "cards": saved, "card": saved[0],
            "count": len(saved)}


# Ask AI chat-session attachment caps (per message, after base64 decode).
_ASK_ATTACH_MAX = 8                # attachments per message
_ASK_IMAGE_MAX = 8 * 1024 * 1024   # decoded image bytes
_ASK_TEXT_MAX = 200000             # chars of attached text
_ASK_PDF_MAX = 20 * 1024 * 1024    # decoded PDF bytes
_ASK_PDF_TEXT_MAX = 30000          # extracted PDF chars
_ASK_PDF_PAGES_MAX = 40            # pages read


def _pdf_text(data: bytes) -> str:
    """Extract text from a PDF for the Ask AI chat session.

    Pure-python pypdf, page- and char-capped. A missing dependency or an
    unreadable file degrades to a bracketed note inside the tool input —
    it never fails the whole turn."""
    if not data:
        return ""
    try:
        import io
        from pypdf import PdfReader
    except ImportError:
        return "[PDF text extraction unavailable — pypdf is not installed]"
    try:
        reader = PdfReader(io.BytesIO(data))
        chunks: list = []
        total = 0
        for page in reader.pages[:_ASK_PDF_PAGES_MAX]:
            try:
                t = page.extract_text() or ""
            except Exception:
                continue
            chunks.append(t)
            total += len(t)
            if total >= _ASK_PDF_TEXT_MAX:
                break
        return "\n".join(chunks)[:_ASK_PDF_TEXT_MAX].strip()
    except Exception as e:
        return f"[PDF could not be read: {e}]"


@router.post("/api/ask/chat")
async def ask_chat(payload: dict):
    """Ask AI chat session — READ-ONLY multi-turn Q&A over vault + Slack.

    Payload: {message, history?, attachments?, review_id?}

    `message` is the user's new text; `history` is the client-held session
    so far (text-only user/assistant turns); `attachments` is a list of
    {kind: image|text|pdf, name, mime?, data(base64)}. Images become vision
    content parts, text files are inlined, PDFs are extracted — so a picture
    or document can be part of the question. When a review_id is sent, every
    agent step is broadcast live over the WebSocket tagged with it.

    Nothing is persisted: the session lives in the modal until its close
    button. Decision models are refused; with fallback ON a failing provider
    hands over to the next enabled chat provider.
    """
    text = str(payload.get("message") or "").strip()
    attachments = payload.get("attachments")
    if not isinstance(attachments, list):
        attachments = []
    attachments = attachments[:_ASK_ATTACH_MAX]

    parts: list = []
    if text:
        parts.append({"type": "text", "text": text[:4000]})
    notes: list = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        kind = str(att.get("kind") or "")
        name = str(att.get("name") or "attachment")[:120]
        try:
            raw = base64.b64decode(str(att.get("data") or ""), validate=True)
        except Exception:
            notes.append(f"{name}: could not be decoded")
            continue
        if kind == "image":
            if len(raw) > _ASK_IMAGE_MAX:
                notes.append(f"{name}: too large (8 MB cap)")
                continue
            mime = str(att.get("mime") or "image/png")[:50]
            parts.append({"type": "image_url",
                          "image_url": {"url": f"data:{mime};base64,"
                                               + base64.b64encode(raw).decode()}})
        elif kind == "text":
            t = raw.decode("utf-8", "replace")[:_ASK_TEXT_MAX]
            parts.append({"type": "text",
                          "text": f"[attached text file: {name}]\n{t}"})
        elif kind == "pdf":
            if len(raw) > _ASK_PDF_MAX:
                notes.append(f"{name}: too large (20 MB cap)")
                continue
            parts.append({"type": "text",
                          "text": f"[attached PDF: {name}]\n{_pdf_text(raw)}"})
        else:
            notes.append(f"{name}: unsupported attachment type")
    if notes:
        parts.append({"type": "text", "text": "\n".join(notes)})
    if not parts:
        return JSONResponse({"ok": False,
                             "error": "type a message or attach a file first"},
                            status_code=400)
    cfg = pipeline.provider_cfg()
    if cfg.get("kind") == "decision":
        return JSONResponse(
            {"ok": False,
             "error": f"{cfg.get('label', 'active')} is a decision model — it "
                      "cannot answer questions. Pick a chat provider in "
                      "Settings to use Ask AI."},
            status_code=400)

    # Live step log (same mechanism as the review popup): tagged with this
    # review_id, nothing persisted — the answer is the session's reply.
    rid = str(payload.get("review_id") or "").strip() or uuid.uuid4().hex

    async def on_step(step):
        await feed.publish_transient(
            "review-step", "", {"review_id": rid, "step": step})

    uname = _current_user_name()

    # A single plain-text turn stays a plain string; parts only when there
    # is more than text (images / attachments).
    user_content = parts[0]["text"] if len(parts) == 1 \
        and parts[0]["type"] == "text" else parts

    # Provider hand-over mirrors review: with fallback ON, a failing provider
    # hands over to the next enabled chat provider (logged in the feed).
    attempts = [cfg]
    if pipeline.provider_fallback_enabled():
        attempts = [c for _n, c in pipeline.enabled_provider_chain()
                    if c.get("kind") != "decision"] or [cfg]

    agent = None
    agent_err: Exception | None = None
    for acfg in attempts:
        try:
            agent = await knowledge_agent.run_chat(
                acfg, payload.get("history") or [], user_content, uname,
                on_step=on_step)
            break
        except AIError as e:
            agent_err = e
            if acfg is not attempts[-1]:
                await feed.publish(
                    "error",
                    f"{acfg.get('label') or '?'} failed ({e}) — trying the "
                    "next chat provider for Ask AI")
    if agent is None:
        await feed.publish("error", f"Ask AI failed: {agent_err}")
        return JSONResponse({"ok": False, "error": str(agent_err)},
                            status_code=400)

    await feed.publish("knowledge",
                       f"Ask AI answered: "
                       f"{(agent.get('final') or '(no answer)')[:80]}")
    return {"ok": True, "answer": agent.get("final", ""),
            "sources": agent.get("sources") or [],
            "rounds": agent.get("rounds", 0),
            "review_id": rid}


@router.post("/api/knowledge/cards/{card_id}/update")
async def knowledge_card_update(card_id: str, payload: dict):
    """Update an existing knowledge card with new information.

    Payload: {notes, review_id?}

    The active chat provider updates the card as pure JSON; the server validates
    it and stores it. Decision models are refused with a clear error.

    Split: when the notes ask to split the card (or the new info holds several
    distinct facts), the model may return {"cards": [...]}. Those are saved as
    new cards and the original moves to trash — backup kept, recoverable.

    When the client sends a review_id, every step is broadcast live over the
    WebSocket as transient "review-step" events tagged with it (same mechanism
    as the review popup); nothing is persisted.
    """
    notes = str(payload.get("notes") or "").strip()
    if not notes:
        return JSONResponse({"ok": False, "error": "notes are required"},
                            status_code=400)

    # Live step log (same mechanism as the review popup): best-effort, never
    # fails the request; no-op when the client did not send a review_id.
    rid = str(payload.get("review_id") or "").strip()

    async def step(step_type: str, detail: str) -> None:
        if not rid:
            return
        try:
            await feed.publish_transient(
                "review-step", "",
                {"review_id": rid, "step": {"type": step_type,
                                            "detail": detail}})
        except Exception:
            pass

    cfg = pipeline.provider_cfg()
    if cfg.get("kind") == "decision":
        return JSONResponse(
            {"ok": False,
             "error": f"{cfg.get('label', 'active')} is a decision model — it "
                      "cannot update knowledge cards. Pick a chat provider in "
                      "Settings to use Update."},
            status_code=400)

    card = knowledge.read_card(card_id)
    if not card:
        return JSONResponse({"ok": False, "error": "card not found"},
                            status_code=404)

    m = knowledge.load_manifest()
    cats, tags = knowledge.vocabulary(m)
    existing = [c for cid, c in m.get("cards", {}).items() if cid != card_id]
    system, user = knowledge.build_update_prompt(card, notes, existing, cats, tags)

    # Provider hand-over mirrors review/update.
    attempts = [cfg]
    if pipeline.provider_fallback_enabled():
        attempts = [c for _n, c in pipeline.enabled_provider_chain()
                    if c.get("kind") != "decision"] or [cfg]

    raw = ""
    out: dict = {}
    for i, acfg in enumerate(attempts):
        out.clear()
        await step("ask", f"Asking {acfg.get('label') or '?'} to update "
                          f"the card…")
        try:
            raw = await _server().chat(acfg, system, user, timeout=60, out=out,
                             purpose="knowledge-update")
            break
        except AIError as e:
            if i + 1 < len(attempts):
                await step("error", f"{acfg.get('label') or '?'} failed "
                                    f"({e}) — trying the next chat provider")
                await feed.publish(
                    "error",
                    f"{acfg.get('label') or '?'} failed ({e}) — trying the "
                    f"next chat provider for knowledge update")
            else:
                await feed.publish("error", f"Knowledge update failed: {e}")
                return JSONResponse({"ok": False, "error": str(e)},
                                    status_code=400)

    if out.get("thinking"):
        await step("thinking", str(out["thinking"])[:300])
    obj, err = knowledge.parse_ai_json(raw)
    # A "cards" batch with nothing usable in it is a failed reply — same as
    # invalid JSON: give the model one repair chance instead of saving junk.
    if (isinstance(obj, dict) and isinstance(obj.get("cards"), list)
            and not knowledge.manual_cards(obj)):
        obj = None
    repaired = False
    if obj is None:
        # One repair retry, then fail cleanly (don't overwrite with garbage).
        await step("nudge", "The reply wasn't valid JSON — asking once more.")
        try:
            raw2 = await _server().chat(attempts[0],
                              system + "\n\n" + knowledge.REPAIR_PROMPT,
                              user, timeout=60, purpose="knowledge-update")
            obj, err = knowledge.parse_ai_json(raw2)
            if obj is not None:
                repaired, raw = True, raw2
        except AIError:
            obj, err = None, "repair attempt failed"
    if obj is None:
        return JSONResponse({"ok": False,
                             "error": "The model's reply wasn't valid JSON — "
                                      "the card was not updated."},
                            status_code=400)

    uname = _current_user_name()

    # Split: the model returns {"cards": [...]} when the notes ask to split the
    # card (or the new info holds several distinct facts). Those become new
    # cards and the original moves to trash — backup kept, recoverable.
    raws = knowledge.manual_cards(obj)

    # Split intent the model ignored: one firm retry with the reminder (weak
    # models follow recency). If it still returns a single card, fail cleanly
    # — never silently rewrite the card instead of splitting it.
    if knowledge.has_split_intent(notes) and len(raws) <= 1:
        await step("nudge", "The model didn't split the card — asking once "
                            "more with a reminder.")
        try:
            raw2 = await _server().chat(attempts[0],
                              system + "\n\n" + knowledge.REPAIR_PROMPT
                              + "\n\n" + knowledge.SPLIT_REMINDER,
                              user, timeout=60, purpose="knowledge-update")
            obj2, _err2 = knowledge.parse_ai_json(raw2)
            if (isinstance(obj2, dict) and isinstance(obj2.get("cards"), list)
                    and not knowledge.manual_cards(obj2)):
                obj2 = None  # empty/garbage batch — keep the first reply's obj
            if obj2 is not None:
                obj = obj2
                raws = knowledge.manual_cards(obj)
                raw, repaired = raw2, True  # log the reply that produced them
        except AIError:
            pass
        if len(raws) <= 1:
            return JSONResponse(
                {"ok": False,
                 "error": "The model didn't split the card — it was not "
                          "modified. Try again, e.g. \"split this card into "
                          "one card per department\"."},
                status_code=400)

    if len(raws) == 1 and isinstance(obj.get("cards"), list):
        obj = raws[0]  # model wrapped a single card — normal update below

    # Record the reply shape + raw response on the changelog entries so the
    # log UI can show what the model actually returned (audit trail).
    shape = "batch" if len(raws) >= 2 else "single"
    ai_meta = knowledge.ai_log_meta(raw, shape, repaired=repaired)

    if len(raws) >= 2:
        link_ids = {c.get("id", "") for c in existing}
        saved = []
        for ro in raws:
            ro["type"] = card.get("type", "case")
            ro["channel"] = card.get("channel", "")
            ro["user_notes"] = ""
            ro["status"] = "approved"
            ro["created_by"] = uname
            ro["updated_by"] = uname
            new_card = knowledge.validate_card(ro, existing_ids=link_ids)
            if not new_card.get("title"):
                continue  # junk in the batch — never spawn an empty card
            new_id = f"manual--{uuid.uuid4().hex[:12]}"
            new_card["id"] = new_id
            knowledge.save_card(new_card)
            knowledge.log_change("created", new_id, uname,
                                 detail=f"split from {card_id}",
                                 title=new_card.get("title", ""),
                                 ai=ai_meta)
            link_ids.add(new_id)  # later cards may link to earlier ones
            saved.append(new_card)
        if saved:
            knowledge.backup_card(card)  # reversible: keep the original
            knowledge.delete_card(card_id)
            knowledge.log_change("deleted", card_id, uname,
                                 detail=f"split into {len(saved)} cards "
                                        f"(backup in trash)",
                                 title=card.get("title", ""),
                                 ai=ai_meta)
            await feed.publish(
                "knowledge",
                f"Knowledge split: {card.get('title') or card_id} -> "
                f"{len(saved)} cards")
            return {"ok": True, "cards": saved, "card": saved[0],
                    "count": len(saved), "split": True,
                    "removed": card_id}
        # Nothing usable came back from a split batch — don't overwrite the
        # card with junk; report cleanly instead.
        if isinstance(obj.get("cards"), list):
            return JSONResponse(
                {"ok": False,
                 "error": "The model's split reply contained no usable "
                          "cards — the card was not modified."},
                status_code=400)

    # Preserve server-owned fields; update content fields only.
    obj["id"] = card_id
    obj["type"] = card.get("type", "case")
    obj["channel"] = card.get("channel", "")
    obj["status"] = "approved"
    obj["created_by"] = card.get("created_by") or uname
    obj["updated_by"] = uname
    # Merge user_notes: keep original + append the new notes, always marked
    # so provenance stays clear for a future hub merge.
    old_notes = card.get("user_notes", "")
    obj["user_notes"] = ((old_notes + "\n\n" if old_notes else "")
                         + "Update: " + notes).strip()
    card = knowledge.validate_card(obj, existing_ids={c.get("id", "")
                                                      for c in existing})
    card["id"] = card_id
    card["type"] = obj.get("type", "case")
    card["channel"] = obj.get("channel", "")
    card["status"] = "approved"
    card["user_notes"] = obj.get("user_notes", "")
    card["updated"] = time.strftime("%Y-%m-%d")
    knowledge.save_card(card)
    knowledge.log_change("updated", card_id, uname,
                         detail="updated with new info",
                         title=card.get("title", ""),
                         ai=ai_meta)
    await feed.publish("knowledge",
                       f"Knowledge updated: {card.get('title') or card_id}")
    return {"ok": True, "card": card}
