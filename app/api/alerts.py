"""Alerts + reply-suggestion routes (baseline `app/server.py:1989–2168`).

Persistent alerts (list/ack/clear), AI-drafted reply suggestions, and the one
confirmed manual send path. External modules per 01-server.md §7.1: `db`,
`feed`, `pipeline`, `knowledge`, `ai_client`, `slack_client`,
`SlackReadOnlyClient`, `chat`, `AIError`, `thinking_directive`.
"""
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db, knowledge
from ..activity import feed
from ..ai_client import AIError, chat
from ..pipeline import pipeline, thinking_directive
from ..prompt import DEFAULT_RESPONSE_PROMPT

router = APIRouter()


def _server():
    """Call-time resolver for the `app.server` monkeypatch surface
    (01-server.md §7.3:379): tests rebind `server.chat`; call sites resolve
    through the server module at call time (same principle as
    `app/engine/seams.py`) so the patch still wins after the split."""
    from .. import server
    return server


# ---------------- alerts (persistent, require acknowledgment) ----------------

@router.get("/api/alerts")
async def alerts(limit: int = 100):
    """Alerts, newest first. Alerts persist until acknowledged in the UI -
    unless acknowledgment is turned off, then they auto-expire after 60 s."""
    if not db.get_setting("alert_ack_required", True):
        db.prune_old_alerts(60)
    return db.list_alerts(limit)


@router.post("/api/alerts/ack")
async def ack_alert(payload: dict):
    """Acknowledge one alert (id), or all unacked when id is omitted/None."""
    aid = payload.get("id")
    if aid is None:
        n = db.acknowledge_all_alerts()
        if n:
            await feed.publish("alert", f"Acknowledged {n} alert(s)")
        return {"ok": True, "acked": n}
    try:
        aid = int(aid)
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "invalid alert id"}, status_code=400)
    ok = db.acknowledge_alert(aid)
    return {"ok": True, "acked": ok}


@router.delete("/api/alerts")
async def clear_alerts():
    n = db.clear_alerts()
    return {"ok": True, "cleared": n}


# ---------------- suggest response (Alerts tab) ----------------

def _alert_or_400(aid) -> tuple:
    try:
        aid = int(aid)
    except (TypeError, ValueError):
        return None, JSONResponse({"ok": False, "error": "invalid alert id"},
                                  status_code=400)
    alert = db.get_alert(aid)
    if not alert:
        return None, JSONResponse({"ok": False, "error": "alert not found"},
                                  status_code=404)
    return alert, None


@router.post("/api/suggest-responses")
async def suggest_responses(payload: dict):
    """AI-only: draft short reply options for an alert. NEVER posts anything.

    Payload: {alert_id: int}. The existing thread replies (when the alert
    has a message ts) are included so suggestions vary what's already been
    said. A knowledge base can be checked against later via response_prompt.
    """
    alert, err = _alert_or_400(payload.get("alert_id"))
    if err:
        return err
    cfg = pipeline.provider_cfg()
    if cfg.get("kind") == "decision":
        return JSONResponse(
            {"ok": False,
             "error": f"{cfg.get('label', 'active')} is a decision model — it "
                      "cannot draft reply text. Pick a chat provider in Settings."},
            status_code=400)

    user_text = (f"Driver message needing a reply:\n"
                 f"Channel: {alert.get('channel_name') or alert.get('channel_id')}\n"
                 f"Message: {alert.get('body') or alert.get('title')}")
    # Include existing thread replies as context when we have the message ts.
    ts = alert.get("message_ts") or ""
    token = pipeline.slack_token()
    if ts and token and alert.get("channel_id"):
        try:
            # Baseline server.py:2065 lazy-imports HERE (not the server
            # global): test_pipeline.py:1298 patches slack_client's attribute,
            # so do NOT route this through _server() — it would bypass the patch.
            from ..slack_client import SlackReadOnlyClient
            client = SlackReadOnlyClient(token)
            replies = await client.replies(alert["channel_id"], ts, limit=50)
            others = [r for r in replies if r.get("ts") != ts][:6]
            if others:
                lines = "\n".join(f"- {r.get('text', '')}" for r in others)
                user_text += (f"\n\nReplies already sent in the thread "
                              f"(do not repeat these):\n{lines}")
        except Exception:
            pass  # fail-safe: suggestions without thread context
    # Knowledge Vault: lessons from reviewed messages inform reply drafts
    # (bounded block, fail-safe — empty/broken vault adds nothing).
    kctx = knowledge.knowledge_context(
        alert.get("body") or alert.get("title") or "", "reply")
    if kctx:
        user_text += "\n\n" + kctx
    system = db.get_setting("response_prompt", DEFAULT_RESPONSE_PROMPT)
    out: dict = {}
    if db.get_setting("thinking", True):
        system += thinking_directive(
            "what does the driver need, what has already been said in the "
            "thread, and which short reply fits the MY VOICE guidance best? "
            "Then give the suggestions.")
    # Chat providers only — decision models can't draft reply text. With
    # auto-fallback ON, a failing provider hands over to the next enabled
    # chat provider (each hand-over logged in the feed). Manual Test/Chat
    # endpoints are untouched: they always use the explicitly picked provider.
    attempts = [cfg]
    if pipeline.provider_fallback_enabled():
        attempts = [c for _n, c in pipeline.enabled_provider_chain()
                    if c.get("kind") != "decision"] or [cfg]
    raw = ""
    for i, acfg in enumerate(attempts):
        out.clear()
        try:
            raw = await _server().chat(acfg, system, user_text, timeout=60, out=out,
                             purpose="suggestions")
            break
        except AIError as e:
            if i + 1 < len(attempts):
                await feed.publish(
                    "error",
                    f"{acfg.get('label') or '?'} failed ({e}) — trying the "
                    f"next chat provider for reply suggestions")
            else:
                await feed.publish("error", f"Reply suggestion failed: {e}")
                return JSONResponse({"ok": False, "error": str(e)},
                                    status_code=400)
    from ..ai_client import parse_suggestions
    suggestions = parse_suggestions(raw)
    if not suggestions:
        return JSONResponse(
            {"ok": False, "error": "The model returned no usable suggestions"},
            status_code=400)
    await feed.publish("alert",
                       f"Suggested {len(suggestions)} reply option(s) for "
                       f"alert #{alert['id']}")
    return {"ok": True, "suggestions": suggestions,
            "thinking": out.get("thinking", "")}


@router.post("/api/send-reply")
async def send_reply(payload: dict):
    """Manually send a confirmed reply as a thread reply — explicit user action.

    Payload: {alert_id: int, text: str, confirmed: true}.
    This is the ONE write path that works while dry-run is ON: it posts only
    after the user has confirmed the exact text in the UI. Reads and all
    automated flows stay read-only; nothing is ever posted automatically.
    """
    if payload.get("confirmed") is not True:
        return JSONResponse(
            {"ok": False,
             "error": "send requires confirmed=true (user confirmation dialog)"},
            status_code=400)
    alert, err = _alert_or_400(payload.get("alert_id"))
    if err:
        return err
    text = str(payload.get("text") or "").strip()
    if not text or len(text) > 1000:
        return JSONResponse({"ok": False, "error": "reply text required "
                                                  "(1-1000 characters)"},
                            status_code=400)
    if not alert.get("channel_id"):
        return JSONResponse({"ok": False,
                             "error": "alert has no channel to reply in"},
                            status_code=400)
    ts = alert.get("message_ts") or ""
    from ..slack_writer import post_with_fallback
    try:
        # user token first (same as reads); bot token fallback on refusal.
        # This is a confirmed, user-initiated write — allowed while dry-run.
        data, label = await post_with_fallback(alert["channel_id"], ts, text)
        where = ("thread reply" if ts
                 else "channel post (no thread ts on this alert)")
        where += f" via {label}"
    except Exception as e:
        await feed.publish("error", f"Reply send failed: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    preview = text[:120] + ("…" if len(text) > 120 else "")
    await feed.publish("alert",
                       f"Reply sent to #{alert.get('channel_name') or alert['channel_id']} "
                       f"({where}): {preview}")
    return {"ok": True, "ts": (data.get("ts") or ""), "where": where}
