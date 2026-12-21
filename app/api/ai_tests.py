"""AI/alert test routes (baseline `app/server.py:1150–1302`).

POST /api/test-alert (posts only when dry-run OFF), POST /api/test-ai (chat
or decision-provider connection test), POST /api/chat (free-form manual chat
test). External modules per 01-server.md §7.1: `db`, `ai_client`,
`prompt`, `feed`; `pipeline`/`thinking_directive` imported
lazily at call time per the task directive.
"""
import json

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import ai_client, db
from ..activity import feed
from ..ai_client import (AIError, chat, classification_from_answers, decisions)
from ..prompt import (DEFAULT_DECISION_QUESTIONS, DEFAULT_SYSTEM_PROMPT,
                      DEFAULT_THRESHOLDS)

router = APIRouter()


def _server():
    """Call-time resolver for the `app.server` monkeypatch surface
    (01-server.md §7.3:379): tests rebind `server.chat`; call sites resolve
    through the server module at call time (same principle as
    `app/engine/seams.py`) so the patch still wins after the split."""
    from .. import server
    return server


# ---------------- test alert (posts only when dry-run OFF) ----------------

@router.post("/api/test-alert")
async def test_alert():
    from ..pipeline import pipeline  # lazy at call time per task directive
    if pipeline.dry_run():
        return JSONResponse({"ok": False,
                             "error": "Dry-run is ON — turn it off in Settings to allow "
                                      "posting (this is the go-live switch)"},
                            status_code=400)
    if not pipeline.alert_post_enabled():
        return JSONResponse(
            {"ok": False,
             "error": "Slack alert posting is OFF (sound-only mode) — tick "
                      "'Post alerts to Slack' in Settings to test posting"},
            status_code=400)
    channel = pipeline.alert_channel()
    if not channel:
        return JSONResponse({"ok": False, "error": "No alert channel configured"}, status_code=400)
    posted = await pipeline.send_alert(
        ":bell: Driver Assistant test alert — posting works.")
    if not posted:
        return JSONResponse(
            {"ok": False,
             "error": "Alert post failed — check the Activity feed for details"},
            status_code=502)
    return {"ok": True}


# ---------------- AI test ----------------

@router.post("/api/test-ai")
async def test_ai(payload: dict):
    from ..pipeline import pipeline, thinking_directive  # lazy per task directive
    provider = payload.get("provider")  # name, or use active
    cfg = None
    if provider:
        providers = db.get_setting("providers", {}) or {}
        cfg = providers.get(provider)
    if cfg is None:
        cfg = pipeline.provider_cfg()
    test_msg = ("Test message — please answer with the standard format. "
                "Query type: Test\nThis is a connection test, no action needed.")
    try:
        if cfg.get("kind") == "decision":
            # Decision providers answer typed questions — no chat contract.
            questions = db.get_setting("decision_questions", DEFAULT_DECISION_QUESTIONS)
            thresholds = db.get_setting("decision_thresholds", DEFAULT_THRESHOLDS)
            state = ("Driver message: my trailer brakes are making a grinding noise "
                     "and I can't find a shop near Amarillo.\n"
                     "https://slack.example/archives/C1/p123")
            answers = await decisions(cfg, state, questions, timeout=120,
                                     purpose="test")
            cls = None
            try:
                cls = classification_from_answers(answers, state, thresholds)
            except Exception:
                pass
            await feed.publish("ai-test",
                               f"Decision test OK via {cfg.get('label', '?')} "
                               f"({len(answers)} answer(s))")
            return {"ok": True, "raw": json.dumps(answers, indent=2), "parsed": cls}
        sp = db.get_setting("system_prompt", DEFAULT_SYSTEM_PROMPT)
        out: dict = {}
        if db.get_setting("thinking", True):
            sp += thinking_directive("before answering.")
        raw = await _server().chat(cfg, sp, test_msg, timeout=45, out=out,
                          purpose="test")
        cls = None
        try:
            from ..ai_client import parse_classification
            cls = parse_classification(raw)
        except Exception:
            pass
        await feed.publish("ai-test", f"AI test OK via {cfg.get('label', '?')}")
        return {"ok": True, "raw": raw, "parsed": cls,
                "thinking": out.get("thinking", "")}
    except AIError as e:
        await feed.publish("error", f"AI test failed: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


# ---------------- manual chat test ----------------

@router.post("/api/chat")
async def chat_test(payload: dict):
    """Free-form chat against the configured AI provider — a manual test aid.

    Payload: {provider?: name, messages: [{role, content}, ...],
              use_classification_prompt?: bool (default true)}
    The last message must be from the user; earlier ones form the history.
    Decision providers cannot do free-form chat and are refused with an
    explanation.
    """
    from ..pipeline import pipeline, thinking_directive  # lazy per task directive
    provider = payload.get("provider")
    cfg = None
    if provider:
        providers = db.get_setting("providers", {}) or {}
        cfg = providers.get(provider)
    if cfg is None:
        cfg = pipeline.provider_cfg()
    if cfg.get("kind") == "decision":
        return JSONResponse(
            {"ok": False,
             "error": f"{cfg.get('label', provider or 'active')} is a decision "
                      "model (System One) — it answers typed questions with "
                      "probabilities, not free-form chat. Pick a chat provider "
                      "to use the chat test."},
            status_code=400)

    clean: list[dict] = []
    for m in (payload.get("messages") or [])[-20:]:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = str(m.get("content") or "")[:4000]
        if role in ("user", "assistant") and content.strip():
            clean.append({"role": role, "content": content})
    if not clean or clean[-1]["role"] != "user":
        return JSONResponse({"ok": False, "error": "No user message to answer"},
                            status_code=400)
    history, text = clean[:-1], clean[-1]["content"]

    use_cls = bool(payload.get("use_classification_prompt", True))
    if use_cls:
        system = db.get_setting("system_prompt", DEFAULT_SYSTEM_PROMPT)
    else:
        system = ("You are Driver Assistant's AI, in a manual test chat. "
                  "Answer the user's messages helpfully and concisely. "
                  "Ignore any message-classification format unless asked.")
    if db.get_setting("thinking", True):
        system += thinking_directive("before answering.")
    out: dict = {}
    try:
        reply = await _server().chat(cfg, system, text, history=history, timeout=60,
                          out=out, purpose="chat")
    except AIError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    parsed = None
    if use_cls:
        # Same parser the pipeline uses (ai_client.parse_classification): when
        # the model followed the line contract, hand the UI the structured
        # fields so it can render them instead of the raw response. When
        # nothing matched (free-form answer), parsed stays null and the UI
        # falls back to showing the raw text.
        try:
            cls = ai_client.parse_classification(reply)
            if any(cls.get(k) for k in ("original_message", "query_type",
                                        "requires_attention", "wait_10_minutes",
                                        "alert_now", "reasoning", "link")):
                parsed = cls
        except Exception:
            pass
    return {"ok": True, "reply": reply, "thinking": out.get("thinking", ""),
            "parsed": parsed}
