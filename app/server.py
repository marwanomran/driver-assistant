"""FastAPI app: web UI + REST API + WebSocket activity feed.

Run:  python -m app.server   (or: python run.py)
"""
import asyncio
import base64
import glob
import json
import os
import re
import threading
import time
import uuid
from contextlib import AsyncExitStack
from typing import Optional

import httpx
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import db
from .activity import feed
from . import ai_client
from . import hub
from . import hub_host
from . import knowledge
from . import knowledge_agent
from . import mcp_server
from .ai_client import AIError, chat, decisions, classification_from_answers
from .channel_names import extract_driver_name, is_driver_channel_name
from . import config
from .config import (DEFAULT_LOADING, DEFAULT_PROVIDERS, DEFAULT_SYNC_DOMAIN,
                      DATA_DIR, HOST, PORT, STATIC_DIR)
from .pipeline import _auth_dead_error, pipeline, thinking_directive
from .prompt import (DEFAULT_SYSTEM_PROMPT, DEFAULT_THREAD_PROMPT,
                     DEFAULT_RESPONSE_PROMPT, DEFAULT_DECISION_QUESTIONS,
                     DEFAULT_THREAD_DECISIONS, DEFAULT_THRESHOLDS,
                     LEGACY_THREAD_PROMPT, PREV_THREAD_PROMPT,
                     PREV_THREAD_DECISIONS, PREV_SYSTEM_PROMPT,
                     PREV_DECISION_QUESTIONS, LUMPER_SYSTEM_PROMPT,
                     LUMPER_DECISION_QUESTIONS)
from . import slack_client
from .slack_client import SlackReadOnlyClient
from . import spotter
from . import strata_ctl
from . import strata_launch
from . import updater

app = FastAPI(title="Driver Assistant")

# MCP session manager task group — entered in startup, exited in shutdown.
# The mounted sub-app's own lifespan never runs under Starlette, so the parent
# app owns it (see the mount at the bottom of this file).
_mcp_stack: Optional[AsyncExitStack] = None


def _migrate_thread_prompt():
    """The thread re-check now ALSO reads newer top-level channel messages
    (people often answer outside the thread), on top of the relaxed rules: ANY
    non-driver response cancels the delayed alert, EXCEPT afterhours department
    holding statements ("not working right now, they'll fix it when they come")
    which still fire. Install the new defaults for installs still running the
    previous ones — user edits are never overwritten."""
    if db.get_setting("thread_prompt") in (LEGACY_THREAD_PROMPT,
                                           PREV_THREAD_PROMPT):
        db.set_setting("thread_prompt", DEFAULT_THREAD_PROMPT)
    if db.get_setting("thread_decisions") == PREV_THREAD_DECISIONS:
        db.set_setting("thread_decisions", DEFAULT_THREAD_DECISIONS)


def _migrate_classification_prompts():
    """The classification defaults gained cash-advance rules: any driver asking
    for a cash advance / paycheck advance is ALWAYS an immediate alert, whether
    or not a manager is tagged or mentioned. Install the new defaults for
    installs still running the previous ones — user edits are never
    overwritten."""
    if db.get_setting("system_prompt") in (PREV_SYSTEM_PROMPT,
                                           LUMPER_SYSTEM_PROMPT):
        db.set_setting("system_prompt", DEFAULT_SYSTEM_PROMPT)
    if db.get_setting("decision_questions") in (PREV_DECISION_QUESTIONS,
                                                LUMPER_DECISION_QUESTIONS):
        db.set_setting("decision_questions", DEFAULT_DECISION_QUESTIONS)


def _merge_default_providers():
    """Seed providers on first run AND pick up newly added default providers
    (e.g. the cloud ones) on existing installs — never overwriting user edits."""
    current = db.get_setting("providers", {}) or {}
    changed = False
    for name, cfg in DEFAULT_PROVIDERS.items():
        if name not in current:
            current[name] = dict(cfg)
            changed = True
    if changed:
        db.set_setting("providers", current)


def _migrate_lmstudio_provider():
    """v3.26: the LM Studio card became a generic OpenAI-compatible route for
    ANY local model (was chat-only, pinned to google/gemma-4-26b-a4b). Update
    installs that still carry the old default label; keep the user's base URL
    and API key, and drop the old pinned model name."""
    providers = db.get_setting("providers", {}) or {}
    lm = providers.get("lmstudio")
    if not isinstance(lm, dict) or lm.get("label") != "LM Studio (chat)":
        return
    lm["label"] = DEFAULT_PROVIDERS["lmstudio"]["label"]
    lm["hint"] = DEFAULT_PROVIDERS["lmstudio"]["hint"]
    if lm.get("model") == "google/gemma-4-26b-a4b":
        lm["model"] = ""
    providers["lmstudio"] = lm
    db.set_setting("providers", providers)


def _seed_defaults():
    """Seed defaults on first run (never overwrite user edits). Also used by
    the reset endpoint after the database file has been deleted and recreated."""
    _merge_default_providers()
    _migrate_lmstudio_provider()
    if db.get_setting("system_prompt") is None:
        db.set_setting("system_prompt", DEFAULT_SYSTEM_PROMPT)
    if db.get_setting("thread_prompt") is None:
        db.set_setting("thread_prompt", DEFAULT_THREAD_PROMPT)
    _migrate_thread_prompt()
    if db.get_setting("response_prompt") is None:
        db.set_setting("response_prompt", DEFAULT_RESPONSE_PROMPT)
    if db.get_setting("decision_questions") is None:
        db.set_setting("decision_questions", DEFAULT_DECISION_QUESTIONS)
    _migrate_classification_prompts()
    if db.get_setting("thread_decisions") is None:
        db.set_setting("thread_decisions", DEFAULT_THREAD_DECISIONS)
    if db.get_setting("decision_thresholds") is None:
        db.set_setting("decision_thresholds", DEFAULT_THRESHOLDS)
    if db.get_setting("loading") is None:
        db.set_setting("loading", DEFAULT_LOADING)
    if db.get_setting("dry_run") is None:
        db.set_setting("dry_run", True)
    if db.get_setting("thinking") is None:
        db.set_setting("thinking", True)
    if db.get_setting("thinking_effort") is None:
        db.set_setting("thinking_effort", "medium")
    if db.get_setting("alert_ack_required") is None:
        db.set_setting("alert_ack_required", True)
    if db.get_setting("alert_sound_loop") is None:
        # default ON: the alert sound keeps looping until every alert is
        # acknowledged (can be turned off in Settings → Alert sound)
        db.set_setting("alert_sound_loop", True)
    if db.get_setting("active_provider") is None:
        db.set_setting("active_provider", "strata")
    if db.get_setting("provider_fallback") is None:
        # default OFF: only the selected provider is ever used. ON lets
        # automatic AI flows try the next enabled provider when one fails
        # (Settings → AI providers).
        db.set_setting("provider_fallback", False)
    if db.get_setting("poll_interval_seconds") is None:
        db.set_setting("poll_interval_seconds", 30)
    if db.get_setting("delay_minutes") is None:
        db.set_setting("delay_minutes", 10)
    if db.get_setting("max_messages_per_poll") is None:
        db.set_setting("max_messages_per_poll", 50)
    if not db.list_channels():
        from .config import DEFAULT_CHANNELS
        for ch in DEFAULT_CHANNELS:
            db.add_channel(ch["id"], ch["name"])


@app.on_event("startup")
async def _startup():
    db.init_db()
    # The startup note below is for first-time users only: it is published
    # when no settings exist yet (fresh install or a reset), so "dry-run by
    # default" is actually true. Later restarts skip it.
    first_run = db.get_setting("dry_run") is None
    _seed_defaults()
    # One-time: estimate token counts for decisions logged before the Metrics
    # tab's token logging existed, so counts and costs tell one story.
    # Idempotent + never raises; a no-op once the settings guard is set.
    db.backfill_estimated_usage()
    # Recreate feed bubbles for still-pending delayed alerts (queue is in
    # SQLite and survives restarts; the bubbles were in memory only).
    await pipeline.restore_queued_bubbles()
    # Finalize bubbles left spinning at 'classifying' by a previous run
    # (killed mid-processing, or older builds that never finalized 'log'
    # messages). Runs after queued seeding so queue items stay 'queued'.
    await pipeline.recover_stuck_bubbles()
    pipeline.start()
    if first_run:
        await feed.publish("startup", "Driver Assistant started (dry-run by default)")
    # Announce a completed self-update (written by the detached updater script)
    result = updater.read_update_result()
    if result:
        updater.clear_update_result()
        if result.get("status") == "updated":
            await feed.publish("update", f"Updated to {result.get('detail', 'latest version')}", result)
        else:
            await feed.publish("update", f"Update failed: {result.get('detail', 'unknown error')}", result)
    # Background update check (throttled, notify-only). If behind, publish a
    # feed event; the UI banner is driven by /api/update/status on load.
    asyncio.create_task(_update_startup_check())
    # Strata is the active provider but not serving? Start it in the
    # background (saved preset, no screens). Silent when Strata is up, not
    # installed, or has no saved model yet — those cases only note the feed.
    asyncio.create_task(_ensure_strata_running())
    # Pre-compute the app-as-hub check (cached) so Hub-tab visibility
    # resolves promptly; carry over the legacy standalone-hub state once if
    # this machine is now the hub host.
    asyncio.create_task(_warm_hub_host_state())
    # Hourly background knowledge sync (same push/pull as 'Sync now');
    # idle unless sync is enabled with a token in Settings.
    asyncio.create_task(_auto_sync_loop())
    # Credential-health sweep every 15 minutes: when the stored Slack or
    # Spotter token expires/is rejected, raise a persistent alert instead of
    # letting scans and Ask AI TMS searches fail silently.
    asyncio.create_task(_token_health_loop())
    # Automatic driver-channel scan on start: skips silently when no token is
    # configured or a scan (manual or automatic) ran within the last 30
    # minutes; otherwise it scans and auto-adds every 5-digit channel found.
    asyncio.create_task(_auto_scan_at_startup())
    # Keep the MCP session manager's task group alive for the app's lifetime
    # (the mounted sub-app's own lifespan never runs under Starlette).
    global _mcp_stack
    _mcp_stack = AsyncExitStack()
    await _mcp_stack.enter_async_context(mcp_server.server.session_manager.run())


async def _update_startup_check():
    try:
        await asyncio.sleep(3)
        status = updater.check(force=False)
        if status.get("status") == "update":
            # Use the check's own message: it covers both "N commits behind"
            # and the restart-pending case (folder newer than this process,
            # behind == 0), which a fixed "X commit(s) behind" would misstate.
            await feed.publish("update",
                              status.get("message", "Update available.") +
                              " Open Settings → Updates to update now.", status)
    except Exception:
        pass  # updates must never disturb the app


async def _auto_scan_at_startup():
    """Automatic driver-channel scan on app start. Skips silently when no
    Slack token is configured, or when a scan (manual OR automatic) happened
    within the last 30 minutes. Otherwise it scans and auto-adds every
    5-digit channel it finds — same treatment as the login-import flow
    (scanning on, driver name parsed; manual driver names never overwritten).
    Best-effort: never disturbs the app."""
    try:
        await asyncio.sleep(_STARTUP_SCAN_DELAY_SECS)
        token = pipeline.slack_token()
        if not token:
            return
        if _scan_cooldown_wait() > 0:
            return  # scanned recently (manual or automatic) — stay quiet
        kept, skipped = await _scan_driver_channels(token)
        added = _auto_add_driver_channels(kept)
        note = (f"Startup scan: {len(kept)} driver channel(s) found, "
                f"{added} added to the watch list")
        if skipped:
            note += f" — skipped {skipped} you are not a member of"
        await feed.publish("scan", note)
    except Exception as e:
        print(f"[startup-scan] skipped: {e}", flush=True)


async def _warm_hub_host_state():
    """Pre-compute the app-as-hub check so the Hub tab appears promptly, and
    migrate the legacy standalone-hub state once if this machine is now the
    hub host. Best-effort: never disturbs the app."""
    try:
        state = await asyncio.to_thread(hub_host.hub_state,
                                        _effective_sync_domain())
    except Exception:
        return
    print(f"[hub-host] {state['reason']}", flush=True)
    if state["hosted"]:
        report = await asyncio.to_thread(hub.migrate_legacy_hub)
        if report.get("migrated"):
            print(f"[hub-host] migrated legacy hub state "
                  f"({', '.join(report['copied'])})", flush=True)


async def _ensure_strata_running():
    """When Strata is the active provider and its server is not up, start it
    in the background using the most recently used saved preset. Never
    downloads anything, never opens screens, and never disturbs the app:
    every branch either does nothing or notes the activity feed."""
    try:
        await asyncio.sleep(2)  # let the app finish starting first
        if db.get_setting("active_provider", "strata") != "strata":
            return
        providers = db.get_setting("providers", {}) or {}
        cfg = providers.get("strata") or DEFAULT_PROVIDERS["strata"]
        host, port = strata_launch.parse_base_url(cfg.get("base_url", ""))
        if strata_launch.port_up(host, port):
            return  # already serving — nothing to do
        cli = strata_launch.strata_cli()
        if cli is None:
            await feed.publish(
                "strata",
                "Strata is the active provider but is not installed on this "
                "machine — install it, or pick another provider in Settings.")
            return
        preset = await asyncio.to_thread(strata_launch.latest_preset, cli)
        if not preset:
            await feed.publish(
                "strata",
                "Strata is installed but no model is set up yet — run "
                "`strata launch` once to pick and download a model. After "
                "that, the app starts Strata automatically on launch.")
            return
        if not strata_launch.start_background(cli, preset):
            await feed.publish(
                "strata",
                f"Strata is not serving and could not be started in the "
                f"background (preset: {preset}).")
            return
        await feed.publish(
            "strata",
            f"Strata is not serving — starting it in the background "
            f"(preset: {preset}). Classification begins once it is ready.")
        deadline = time.time() + 240  # big models can take minutes to load
        while time.time() < deadline:
            await asyncio.sleep(5)
            if strata_launch.port_up(host, port):
                await feed.publish(
                    "strata",
                    f"Strata is up at http://{host}:{port} — classification "
                    f"active.")
                return
        await feed.publish(
            "strata",
            "Strata did not come up within 4 minutes — it may still be "
            "loading, or need a one-time setup (`strata launch`).")
    except Exception:
        pass  # Strata handling must never disturb the app


@app.on_event("shutdown")
async def _shutdown():
    await pipeline.stop()
    if _mcp_stack is not None:
        await _mcp_stack.aclose()


# ---------------- pages ----------------

@app.get("/")
async def index():
    # no-store: after a self-update the browser must never serve a stale page.
    return FileResponse(os.path.join(STATIC_DIR, "index.html"),
                        headers={"Cache-Control": "no-store"})


@app.get("/graph")
async def graph_page():
    """The standalone full-window graph view (Knowledge tab's Browser button
    opens it in a new browser window). no-store like the main page."""
    return FileResponse(os.path.join(STATIC_DIR, "graph.html"),
                        headers={"Cache-Control": "no-store"})


@app.get("/vendor/3d-force-graph.min.js")
async def vendor_force_graph():
    """The vendored 3D graph library (three.js bundled inside) for the
    Knowledge tab's graph view. Fixed path only (no directory serving),
    cached hard — it never changes."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "3d-force-graph.min.js"),
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/vendor/three.module.js")
async def vendor_three_module():
    """three.js r187 module build — the same revision the graph bundle
    carries internally. three-setup.js exposes it as window.THREE so the
    bundle and its label sprites share ONE three instance. Module scripts
    require a JavaScript MIME type, hence the explicit media_type. Cached
    hard — it never changes."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "three.module.js"),
                        media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/vendor/three.core.js")
async def vendor_three_core():
    """Core half of the three.js r187 build (three.module.js imports it)."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "three.core.js"),
                        media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/vendor/three-setup.js")
async def vendor_three_setup():
    """The tiny module wrapper that assigns window.THREE. Never cached —
    it may change between releases."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "three-setup.js"),
                        media_type="text/javascript",
                        headers={"Cache-Control": "no-store"})


# ---------------- settings ----------------

def _clamp_int(value, lo: int, hi: int, fallback: int) -> int:
    """Coerce user input into a sane integer within [lo, hi]."""
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return fallback


def _clamp_float(value, lo: float, hi: float, fallback: float) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return fallback


def _mask(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 8:
        return "*" * len(token)
    return token[:4] + "*" * (len(token) - 8) + token[-4:]


def _loading_with_defaults(stored: dict) -> dict:
    """Stored per-provider loading settings, filled with defaults for any
    provider that has no entry yet (concurrency always defaults to 1)."""
    names = set(stored or {})
    names |= set(DEFAULT_LOADING)
    names |= set(db.get_setting("providers", {}) or {})
    out = {}
    for name in names:
        cfg = dict(DEFAULT_LOADING.get(name, {}))
        cfg.setdefault("concurrency", 1)
        cfg.update((stored or {}).get(name, {}) or {})
        out[name] = cfg
    return out


def _validate_questions(q, field: str) -> dict:
    """Decision questions must be {qid: {type, instructions, [criteria]}} with
    a valid type — reject anything else with a 400 instead of a runtime surprise."""
    from .ai_client import VALID_QUESTION_TYPES
    if not isinstance(q, dict) or not q:
        raise ValueError(f"{field} must be a non-empty JSON object of questions")
    for qid, question in q.items():
        if not isinstance(question, dict):
            raise ValueError(f"{field}: question {qid!r} must be an object")
        if question.get("type") not in VALID_QUESTION_TYPES:
            raise ValueError(f"{field}: question {qid!r} type must be one of "
                             f"{list(VALID_QUESTION_TYPES)}")
        if not question.get("instructions"):
            raise ValueError(f"{field}: question {qid!r} needs instructions")
        if question["type"] == "choice":
            crit = question.get("criteria")
            if not isinstance(crit, dict) or not crit:
                raise ValueError(f"{field}: choice question {qid!r} needs a "
                                 f"non-empty criteria object")
        if question["type"] == "score":
            crit = question.get("criteria")
            if not isinstance(crit, list) or len(crit) < 2:
                raise ValueError(f"{field}: score question {qid!r} needs a "
                                 f"criteria array of at least 2 levels")
    return q


def _effective_sync_domain() -> str:
    """The hub address to use for sync: whatever is stored in Settings, or
    the built-in default when none is set. A bare host (no scheme) is
    normalized to https:// so clients can paste just the domain."""
    d = str(db.get_setting("sync_domain", "") or "").strip().rstrip("/")
    if not d:
        d = DEFAULT_SYNC_DOMAIN
    if d and not re.match(r"^https?://", d, re.IGNORECASE):
        d = "https://" + d
    return d


@app.get("/api/settings")
async def get_settings():
    s = db.all_settings()
    providers = s.get("providers", DEFAULT_PROVIDERS)
    # Tokens masked for display; full values never leave the server unless
    # the user explicitly pastes new ones.
    safe_providers = {}
    for k, v in providers.items():
        v = dict(v)
        v["api_key_masked"] = _mask(v.get("api_key", ""))
        v.pop("api_key", None)
        v["enabled"] = bool(v.get("enabled", True))
        safe_providers[k] = v
    token = s.get("slack_token", "")
    bot = s.get("slack_bot_token", "")
    snd = _sound_path()
    return {
        "slack_token_masked": _mask(token),
        "slack_token_set": bool(token),
        "slack_bot_token_masked": _mask(bot),
        "slack_bot_token_set": bool(bot),
        "posting_bot_fallback": s.get("posting_bot_fallback", False),
        "providers": safe_providers,
        "active_provider": s.get("active_provider", "strata"),
        "provider_fallback": s.get("provider_fallback", False),
        "system_prompt": s.get("system_prompt", DEFAULT_SYSTEM_PROMPT),
        "thread_prompt": s.get("thread_prompt", DEFAULT_THREAD_PROMPT),
        "response_prompt": s.get("response_prompt", DEFAULT_RESPONSE_PROMPT),
        "decision_questions": s.get("decision_questions", DEFAULT_DECISION_QUESTIONS),
        "thread_decisions": s.get("thread_decisions", DEFAULT_THREAD_DECISIONS),
        "decision_thresholds": s.get("decision_thresholds", DEFAULT_THRESHOLDS),
        "loading": _loading_with_defaults(s.get("loading", {})),
        "dry_run": s.get("dry_run", True),
        "user_name": s.get("user_name", ""),
        "driver_rep_name": s.get("driver_rep_name", ""),
        "sync_domain": _effective_sync_domain(),
        "sync_enabled": bool(s.get("sync_enabled", False)),
        "sync_token_set": bool(str(s.get("sync_token", "") or "").strip()),
        "alert_post_enabled": s.get("alert_post_enabled", True),
        "thinking": s.get("thinking", True),
        "thinking_effort": s.get("thinking_effort", "medium"),
        "alert_channel": s.get("alert_channel", ""),
        "alert_ack_required": s.get("alert_ack_required", True),
        "alert_sound_loop": s.get("alert_sound_loop", True),
        "poll_interval_seconds": s.get("poll_interval_seconds", 30),
        "polling_paused": bool(s.get("polling_paused", False)),
        "thread_scan_enabled": s.get("thread_scan_enabled", True),
        "thread_scan_interval_seconds": s.get("thread_scan_interval_seconds", 60),
        "delay_minutes": s.get("delay_minutes", 10),
        "max_messages_per_poll": s.get("max_messages_per_poll", 50),
        "sound_set": snd is not None,
        "sound_default": snd == DEFAULT_SOUND_PATH,
        "sound_name": os.path.basename(snd) if snd else "",
    }


@app.post("/api/settings")
async def update_settings(payload: dict):
    """Partial update. Secrets accepted only when non-empty (never blank out)."""
    if "slack_token" in payload:
        t = (payload["slack_token"] or "").strip()
        if t:
            db.set_setting("slack_token", t)
    if "slack_bot_token" in payload:
        # optional posting fallback (bot token from the n8n workflow);
        # only accepted when non-empty, never blanked out
        t = (payload["slack_bot_token"] or "").strip()
        if t:
            db.set_setting("slack_bot_token", t)
    if "posting_bot_fallback" in payload:
        # default OFF: posts use the user token only; ON adds the bot token
        # as a fallback when the user token is refused
        db.set_setting("posting_bot_fallback", bool(payload["posting_bot_fallback"]))
    if "provider_fallback" in payload:
        # default OFF: only the selected provider is used. ON: automatic AI
        # flows try the next enabled provider when one fails (manual Test/
        # Chat always use the explicitly picked provider).
        db.set_setting("provider_fallback", bool(payload["provider_fallback"]))
    if "providers" in payload:
        current = db.get_setting("providers", {}) or {}
        for k, v in (payload["providers"] or {}).items():
            cur = dict(current.get(k, {}))
            for field in ("label", "base_url", "model", "kind"):
                if field in v:
                    cur[field] = v[field]
            if "enabled" in v:
                cur["enabled"] = bool(v["enabled"])
            # api_key: only overwrite when a new value is supplied
            if v.get("api_key"):
                cur["api_key"] = v["api_key"]
            current[k] = cur
        # Invariant: at least one provider must stay enabled. Disabling the
        # active provider auto-switches to the first enabled one (settings
        # order) so automatic flows never lose their provider.
        enabled = [k for k, v in current.items() if v.get("enabled", True)]
        if not enabled:
            return JSONResponse(
                {"ok": False,
                 "error": "At least one provider must stay enabled — "
                          "re-enable one before disabling the others."},
                status_code=400)
        active = db.get_setting("active_provider", "strata")
        if active not in enabled:
            db.set_setting("active_provider", enabled[0])
            await feed.publish(
                "settings",
                f"Provider '{active}' was disabled — the active provider "
                f"switched to '{enabled[0]}'")
        db.set_setting("providers", current)
    if "active_provider" in payload:
        ap = str(payload["active_provider"] or "")
        known = set((db.get_setting("providers", {}) or DEFAULT_PROVIDERS).keys())
        if ap not in known:
            return JSONResponse({"ok": False,
                                 "error": f"Unknown provider: {ap}"},
                                status_code=400)
        cfg = (db.get_setting("providers", {}) or {}).get(ap) \
            or DEFAULT_PROVIDERS.get(ap, {})
        if not cfg.get("enabled", True):
            return JSONResponse(
                {"ok": False,
                 "error": f"Provider '{ap}' is disabled — enable it first"},
                status_code=400)
        db.set_setting("active_provider", ap)
    if "thinking" in payload:
        db.set_setting("thinking", bool(payload["thinking"]))
    if "thinking_effort" in payload:
        e = str(payload["thinking_effort"] or "").strip().lower()
        if e not in ("low", "medium", "high"):
            return JSONResponse(
                {"ok": False,
                 "error": "thinking_effort must be low, medium or high"},
                status_code=400)
        db.set_setting("thinking_effort", e)
    if "system_prompt" in payload:
        db.set_setting("system_prompt", payload["system_prompt"])
    if "thread_prompt" in payload:
        db.set_setting("thread_prompt", payload["thread_prompt"])
    if "response_prompt" in payload:
        rp = str(payload["response_prompt"] or "").strip()
        if not rp:
            return JSONResponse({"ok": False,
                                 "error": "response_prompt cannot be empty"},
                                status_code=400)
        db.set_setting("response_prompt", rp)
    if "decision_questions" in payload:
        try:
            db.set_setting("decision_questions",
                           _validate_questions(payload["decision_questions"],
                                               "decision_questions"))
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    if "thread_decisions" in payload:
        try:
            db.set_setting("thread_decisions",
                           _validate_questions(payload["thread_decisions"],
                                               "thread_decisions"))
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    if "decision_thresholds" in payload:
        t = payload["decision_thresholds"]
        if not isinstance(t, dict):
            return JSONResponse({"ok": False, "error": "decision_thresholds must be an object"},
                                status_code=400)
        clean = {}
        for k in ("requires_attention", "wait_10_minutes", "alert_now", "resolved"):
            if k in t:
                clean[k] = _clamp_float(t[k], 0.0, 1.0, 0.5)
        if "urgency_alert_level" in t:
            clean["urgency_alert_level"] = _clamp_float(t["urgency_alert_level"],
                                                        0.0, 10.0, 4.0)
        db.set_setting("decision_thresholds", clean)
    if "loading" in payload:
        current = db.get_setting("loading", {}) or {}
        for name, cfg in (payload["loading"] or {}).items():
            if not isinstance(cfg, dict):
                continue
            cur = dict(current.get(name, {}))
            if "concurrency" in cfg:
                cur["concurrency"] = _clamp_int(cfg["concurrency"], 1, 16, 1)
            # LM Studio load parameters (passed to POST /api/v1/models/load)
            if "context_length" in cfg:
                cur["context_length"] = _clamp_int(cfg["context_length"], 512, 262144, 4096)
            if "eval_batch_size" in cfg:
                cur["eval_batch_size"] = _clamp_int(cfg["eval_batch_size"], 1, 8192, 512)
            if "flash_attention" in cfg:
                cur["flash_attention"] = bool(cfg["flash_attention"])
            if "num_experts" in cfg:
                cur["num_experts"] = _clamp_int(cfg["num_experts"], -1, 512, -1)
            if "offload_kv_cache_to_gpu" in cfg:
                cur["offload_kv_cache_to_gpu"] = bool(cfg["offload_kv_cache_to_gpu"])
            if "echo_load_config" in cfg:
                cur["echo_load_config"] = bool(cfg["echo_load_config"])
            current[name] = cur
        db.set_setting("loading", current)
    if "dry_run" in payload:
        db.set_setting("dry_run", bool(payload["dry_run"]))
    if "user_name" in payload:
        # plain text, used to stamp the knowledge change log; blank clears it
        db.set_setting("user_name", (payload["user_name"] or "").strip()[:80])
    if "driver_rep_name" in payload:
        # appended at the end of the prompts sent to the AI; replaces the
        # legacy hard-coded rep name inside stored prompts; blank = as saved
        db.set_setting("driver_rep_name",
                       (payload["driver_rep_name"] or "").strip()[:80])
    if "sync_domain" in payload:
        d = (payload["sync_domain"] or "").strip()
        if d and not re.match(r"^https?://", d, re.IGNORECASE):
            d = "https://" + d
        db.set_setting("sync_domain", d[:300])
        hub_host.reset_hub_cache()  # re-check app-as-hub for the new domain
    if "sync_enabled" in payload:
        db.set_setting("sync_enabled", bool(payload["sync_enabled"]))
    if "sync_token" in payload:
        # Machine token issued by the hub (shown once) — blank clears it.
        db.set_setting("sync_token", (payload["sync_token"] or "").strip()[:300])
    if "alert_post_enabled" in payload:
        db.set_setting("alert_post_enabled", bool(payload["alert_post_enabled"]))
    if "alert_channel" in payload:
        db.set_setting("alert_channel", (payload["alert_channel"] or "").strip())
    if "alert_ack_required" in payload:
        db.set_setting("alert_ack_required", bool(payload["alert_ack_required"]))
    if "alert_sound_loop" in payload:
        db.set_setting("alert_sound_loop", bool(payload["alert_sound_loop"]))
    if "poll_interval_seconds" in payload:
        db.set_setting("poll_interval_seconds",
                       _clamp_int(payload["poll_interval_seconds"], 5, 3600, 30))
    if "polling_paused" in payload:
        # Stops all background Slack work (scans + queued re-checks) until
        # unchecked; the loops idle and re-read the setting every cycle, so no
        # restart is needed and nothing posted meanwhile is lost.
        db.set_setting("polling_paused", bool(payload["polling_paused"]))
    if "thread_scan_enabled" in payload:
        # default ON: driver messages posted as thread replies must be caught
        db.set_setting("thread_scan_enabled", bool(payload["thread_scan_enabled"]))
    if "thread_scan_interval_seconds" in payload:
        db.set_setting("thread_scan_interval_seconds",
                       _clamp_int(payload["thread_scan_interval_seconds"], 15, 3600, 60))
    if "delay_minutes" in payload:
        db.set_setting("delay_minutes",
                       _clamp_int(payload["delay_minutes"], 1, 240, 10))
    if "max_messages_per_poll" in payload:
        db.set_setting("max_messages_per_poll",
                       _clamp_int(payload["max_messages_per_poll"], 1, 200, 50))
    await feed.publish("settings", "Settings updated")
    return {"ok": True}


# ---------------- knowledge-graph customization ----------------
# Saved look & feel of the 3D knowledge graph (per-category hue shifts,
# global brightness/saturation, glow levels, node/link sizes). Stored as a
# plain dict; the UI clamps + merges with its built-in defaults, so a missing
# or partial payload is always safe. Kept separate from /api/settings so the
# main settings form stays untouched.

GRAPH_SETTINGS_DEFAULTS = {
    "hues": {},                 # category -> hue shift in degrees (-180..180)
    "colors": {},               # category -> picked base color "#rrggbb" (empty = default)
    "bg": "#000000",            # graph background color "#rrggbb"
    "link_color": "",           # picked structural link color "" = built-in default
    "brightness": 1.0,          # global color brightness multiplier
    "saturation": 1.0,          # global color saturation multiplier
    "base_glow": 0.15,          # emissive luminance of every node at rest
    "hover_glow": 2.0,          # emissive luminance of the hovered node
    "bloom_base": 0.9,          # bloom pass strength, idle
    "bloom_hover": 2.4,         # bloom pass strength, hovering
    "node_size": 4.0,           # nodeRelSize
    "link_width": 0.9,          # structural link width (tag edges = 55% of it)
    "label_size": 1.0,          # label sprite scale multiplier (0.5..3.0)
}

_GRAPH_RANGE = (
    ("brightness", 0.25, 2.0), ("saturation", 0.0, 2.0),
    ("base_glow", 0.0, 0.6), ("hover_glow", 0.0, 6.0),
    ("bloom_base", 0.0, 3.0), ("bloom_hover", 0.0, 6.0),
    ("node_size", 1.0, 10.0), ("link_width", 0.1, 3.0),
    ("label_size", 0.5, 3.0),
)

_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _clean_color(value, fallback):
    """A "#rrggbb" string, or the fallback when invalid/missing."""
    if isinstance(value, str) and _HEX_COLOR.match(value.strip()):
        return value.strip().lower()
    return fallback


def _validate_graph_settings(payload) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("settings must be an object")
    out = dict(GRAPH_SETTINGS_DEFAULTS)
    out["hues"] = dict(GRAPH_SETTINGS_DEFAULTS["hues"])
    out["colors"] = dict(GRAPH_SETTINGS_DEFAULTS["colors"])
    hues = payload.get("hues")
    if isinstance(hues, dict):
        clean = {}
        for k, v in hues.items():
            k = str(k)[:60]
            try:
                clean[k] = round(_clamp_float(v, -180.0, 180.0, 0.0), 1)
            except (TypeError, ValueError):
                continue
        out["hues"] = clean
    colors = payload.get("colors")
    if isinstance(colors, dict):
        clean = {}
        for k, v in colors.items():
            k = str(k)[:60]
            if isinstance(v, str) and _HEX_COLOR.match(v.strip()):
                clean[k] = v.strip().lower()
        out["colors"] = clean
    if "bg" in payload:
        out["bg"] = _clean_color(payload.get("bg"), GRAPH_SETTINGS_DEFAULTS["bg"])
    if "link_color" in payload:
        out["link_color"] = _clean_color(payload.get("link_color"), "")
    for key, lo, hi in _GRAPH_RANGE:
        if key in payload:
            out[key] = round(_clamp_float(payload[key], lo, hi, out[key]), 2)
    return out


@app.get("/api/graph-settings")
async def get_graph_settings():
    """Saved graph look & feel. Empty settings = UI uses its built-in defaults."""
    stored = db.get_setting("graph_settings", {}) or {}
    return {"ok": True,
            "settings": stored if isinstance(stored, dict) else {}}


@app.post("/api/graph-settings")
async def update_graph_settings(payload: dict):
    """Save the graph look & feel; every value is clamped to a safe range."""
    try:
        clean = _validate_graph_settings(payload)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    db.set_setting("graph_settings", clean)
    return {"ok": True, "settings": clean}


@app.post("/api/reset")
async def reset_to_defaults():
    """Delete the settings database and recreate it with factory defaults.

    The app keeps running: background tasks are stopped, the DB file is
    removed, defaults are re-seeded, and the tasks are restarted. The UI
    reloads afterwards to pick up the fresh state."""
    await pipeline.stop()
    db.reset_database()
    _seed_defaults()
    await feed.clear_persisted()
    pipeline.start()
    await feed.publish("reset", "All settings reset to defaults — database recreated")
    return {"ok": True}


# ---------------- updates ----------------

def _update_envelope(force: bool) -> dict:
    """{version, status} envelope for the update endpoints. `version` is the
    code THIS process is running (not the folder on disk); `restart_pending`
    is added when the folder moved ahead without a restart."""
    ver = updater.running_version()
    status = updater.check(force=force)
    body = {"version": ver, "status": status}
    pending = updater.restart_pending()
    if pending:
        body["restart_pending"] = pending
    return body


@app.get("/api/update/status")
async def update_status():
    """Running version + whether an update is available (throttled git fetch)."""
    return _update_envelope(force=False)


@app.post("/api/update/check")
async def update_check():
    """Force a fresh check (ignores the throttle). Returns the same
    {version, status} envelope as GET /api/update/status so the UI's single
    parser handles both endpoints."""
    body = _update_envelope(force=True)
    status = body["status"]
    if status.get("status") == "update":
        await feed.publish("update", status.get("message", "Update available"), status)
    elif status.get("status") == "diverged":
        await feed.publish("update", status.get("message", "Update blocked"), status)
    return body


@app.post("/api/update/apply")
async def update_apply():
    """Run safety gates, then hand off to the detached updater script.

    When the user clicks Update now, the gates must pass (clean tree,
    fast-forward, no local divergence) before the updater script is launched;
    the app then closes so the script can fast-forward safely and reopens it
    via the launcher .bat. The delay before closing lets this response reach
    the browser first."""
    gates = updater.update_gates()
    if not gates.get("ok"):
        await feed.publish("update", f"Update blocked: {gates.get('reason', 'unknown')}", gates)
        return JSONResponse(status_code=400, content={"ok": False, "error": gates.get("reason")})
    result = updater.write_update_script()
    if not result.get("ok"):
        await feed.publish("update", f"Update failed: {result.get('error', 'unknown')}", result)
        return JSONResponse(status_code=500, content={"ok": False, "error": result.get("error")})
    await feed.publish("update", "Update started — the app will close, update, and reopen.", result)
    threading.Timer(1.5, _close_for_update).start()
    return {"ok": True, "message": result.get("message", "Update started.")}


def _close_for_update() -> None:
    """Exit the process so the detached updater can fast-forward the repo.
    os._exit is deliberate: SQLite is crash-safe, the updater relaunches the
    app via the .bat seconds later, and no graceful path also works in
    browser-fallback mode (there is no window to close)."""
    try:
        os._exit(0)
    except Exception:
        pass


# ---------------- alert sound ----------------

ALLOWED_SOUND_EXT = {".mp3", ".wav", ".ogg", ".webm", ".m4a"}
MAX_SOUND_BYTES = 8 * 1024 * 1024
DEFAULT_SOUND_PATH = os.path.join(config.ASSETS_DIR, "default_alert.wav")


def _custom_sound_path() -> Optional[str]:
    """User-uploaded sound in DATA_DIR, if any."""
    hits = glob.glob(os.path.join(config.DATA_DIR, "alert_sound.*"))
    return hits[0] if hits else None


def _sound_path() -> Optional[str]:
    """The sound that plays: user-uploaded first, bundled default otherwise."""
    return _custom_sound_path() or (
        DEFAULT_SOUND_PATH if os.path.exists(DEFAULT_SOUND_PATH) else None)


@app.get("/api/sound")
async def get_sound():
    path = _sound_path()
    if not path:
        return JSONResponse({"ok": False, "error": "no sound uploaded"}, status_code=404)
    return FileResponse(path)


@app.post("/api/sound")
async def upload_sound(payload: dict):
    """Upload alert sound as base64 JSON (avoids multipart dependency)."""
    name = (payload.get("filename") or "").lower()
    ext = os.path.splitext(name)[1]
    if ext not in ALLOWED_SOUND_EXT:
        return JSONResponse({"ok": False,
                             "error": f"unsupported type {ext or '?'} — allowed: mp3, wav, ogg, webm, m4a"},
                            status_code=400)
    try:
        raw = base64.b64decode(payload.get("data_base64", ""))
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid base64"}, status_code=400)
    if not raw:
        return JSONResponse({"ok": False, "error": "empty file"}, status_code=400)
    if len(raw) > MAX_SOUND_BYTES:
        return JSONResponse({"ok": False, "error": "file too large (max 8 MB)"}, status_code=400)
    # replace any previous sound
    for old in glob.glob(os.path.join(config.DATA_DIR, "alert_sound.*")):
        try:
            os.remove(old)
        except OSError:
            pass
    path = os.path.join(config.DATA_DIR, "alert_sound" + ext)
    with open(path, "wb") as f:
        f.write(raw)
    await feed.publish("settings", f"Alert sound set: {os.path.basename(path)} "
                                   f"({len(raw)//1024} KB)")
    return {"ok": True, "name": os.path.basename(path)}


@app.delete("/api/sound")
async def delete_sound():
    """Remove the custom sound; the bundled default takes over again."""
    removed = False
    for old in glob.glob(os.path.join(config.DATA_DIR, "alert_sound.*")):
        try:
            os.remove(old)
            removed = True
        except OSError:
            pass
    return {"ok": True, "removed": removed}


# ---------------- model listing (strata / LM Studio / any OpenAI-compatible) --------

@app.get("/api/models")
async def list_models(provider: Optional[str] = None):
    name = provider or db.get_setting("active_provider", "strata")
    providers = db.get_setting("providers", {}) or {}
    cfg = providers.get(name) or DEFAULT_PROVIDERS.get(name, {})
    base = (cfg.get("base_url") or "").rstrip("/")
    if not base:
        return JSONResponse({"ok": False, "error": "provider has no base_url"}, status_code=400)
    headers = {}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
        # Anthropic's native /models endpoint wants x-api-key (its OpenAI
        # compatibility layer only covers /chat/completions), so send both.
        if "anthropic.com" in base:
            headers["x-api-key"] = cfg["api_key"]
            headers["anthropic-version"] = "2023-06-01"
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(f"{base}/models", headers=headers)
        if r.status_code != 200:
            # Cloud providers return a clear auth error without a valid key —
            # surface it instead of an empty list.
            try:
                err = r.json().get("error")
                if isinstance(err, dict):
                    err = err.get("message") or str(err)
                msg = err or r.text[:200]
            except Exception:
                msg = r.text[:200]
            return JSONResponse({"ok": False,
                                 "error": f"HTTP {r.status_code}: {msg}"},
                                status_code=400)
        data = r.json()
    except Exception as e:
        return JSONResponse({"ok": False,
                             "error": f"{cfg.get('label', name)} unreachable: {e}"},
                            status_code=400)
    models = sorted(m.get("id", "") for m in data.get("data", []) if m.get("id"))
    return {"ok": True, "provider": name, "models": models, "current": cfg.get("model", "")}


# ---------------- LM Studio model loading (REST /api/v1/models/load) ----------------

def _lmstudio_root(base_url: str) -> str:
    """http://host:1234/v1 -> http://host:1234 (LM Studio REST root)."""
    root = (base_url or "").rstrip("/")
    # Check "/api/v1" BEFORE "/v1" — the longer suffix wins.
    for suffix in ("/api/v1", "/v1"):
        if root.endswith(suffix):
            root = root[:-len(suffix)]
            break
    return root


@app.post("/api/models/load-model")
async def load_model(payload: dict):
    """Load a model into LM Studio with the configured loading settings.

    POST {root}/api/v1/models/load with context_length / eval_batch_size /
    flash_attention / num_experts / offload_kv_cache_to_gpu / echo_load_config
    from the per-provider loading settings. The response reports the model
    `type` — 'decision' means it can serve /v1/systemone (Jev/OpenJev).
    """
    name = payload.get("provider") or db.get_setting("active_provider", "strata")
    providers = db.get_setting("providers", {}) or {}
    cfg = providers.get(name) or DEFAULT_PROVIDERS.get(name, {})
    base = cfg.get("base_url") or ""
    if not base:
        return JSONResponse({"ok": False, "error": "provider has no base_url"},
                            status_code=400)
    root = _lmstudio_root(base)
    loading = ((db.get_setting("loading", {}) or {}).get(name) or {})
    body = {
        "model": cfg.get("model", ""),
        "context_length": loading.get("context_length", 4096),
        "eval_batch_size": loading.get("eval_batch_size", 512),
        "flash_attention": loading.get("flash_attention", True),
        "num_experts": loading.get("num_experts", -1),
        "offload_kv_cache_to_gpu": loading.get("offload_kv_cache_to_gpu", False),
        "echo_load_config": loading.get("echo_load_config", True),
    }
    if not body["model"]:
        return JSONResponse({"ok": False,
                             "error": "no model set for this provider — pick or type one first"},
                            status_code=400)
    try:
        async with httpx.AsyncClient(timeout=300) as c:
            r = await c.post(f"{root}/api/v1/models/load", json=body)
    except Exception as e:
        msg = (f"{cfg.get('label', name)} unreachable at {root} — is LM Studio running "
               f"with its server on? ({e})")
        await feed.publish("error", f"Load model failed: {msg}")
        return JSONResponse({"ok": False, "error": msg}, status_code=400)
    try:
        data = r.json()
    except Exception:
        data = {"raw": r.text[:300]}
    if r.status_code != 200:
        err = data.get("error") if isinstance(data.get("error"), dict) else data.get("error")
        msg = (err.get("message") if isinstance(err, dict) else err) or r.text[:300]
        await feed.publish("error", f"Load model failed: HTTP {r.status_code}: {msg}")
        return JSONResponse({"ok": False, "error": f"HTTP {r.status_code}: {msg}"},
                            status_code=400)
    mtype = data.get("type", "?")
    note = ""
    if cfg.get("kind") == "decision" and mtype != "decision":
        note = (f"WARNING: loaded a '{mtype}' model but this provider is a decision "
                f"route — /v1/systemone needs a decision model (openjev, kev, clef, …)")
    elif mtype == "decision":
        note = "Decision model loaded — /v1/systemone is ready."
    await feed.publish("settings",
                       f"Loaded {body['model']} ({mtype}) in {data.get('load_time_seconds', '?')}s"
                       + (f" — {note}" if note else ""))
    return {"ok": True, "provider": name, "model": body["model"],
            "type": mtype, "instance_id": data.get("instance_id"),
            "load_time_seconds": data.get("load_time_seconds"),
            "status": data.get("status"), "note": note, "load_config": data.get("load_config")}


# ---------------- Strata lifecycle (Settings: Restart / Launch / Close) -----
# The Strata provider runs under Strata's own supervisor (`strata runtime`).
# These endpoints drive that supervisor with the same commands the manual
# "Restart Strata.bat" uses. Operations run in a worker thread (model reloads
# take minutes) so the POST returns immediately; the UI polls the status and
# the activity feed announces the result when it finishes.

def _strata_model_hint() -> str:
    """The app's Strata provider model — used to pick the right launch profile."""
    providers = db.get_setting("providers", {}) or {}
    cfg = providers.get("strata") or DEFAULT_PROVIDERS["strata"]
    return str(cfg.get("model", "") or "")


@app.get("/api/strata/status")
async def strata_status():
    """Snapshot of the lifecycle tracker: busy flag, phase, last result, log."""
    return {"ok": True, "status": strata_ctl.snapshot()}


@app.post("/api/strata/{action}")
async def strata_action(action: str):
    """Start a lifecycle operation ('start' | 'stop' | 'restart'). One at a
    time: 409 when another is still running."""
    if action not in strata_ctl.ACTIONS:
        return JSONResponse({"ok": False,
                             "error": f"Unknown Strata action: {action}"},
                            status_code=400)
    loop = asyncio.get_running_loop()

    def announce(result: dict) -> None:
        # worker thread -> main loop: announce completion on the feed
        ok = bool(result.get("ok"))
        msg = result.get("message") or result.get("error") \
            or "Strata operation finished."
        asyncio.run_coroutine_threadsafe(
            feed.publish("strata" if ok else "error", msg,
                         {"action": action, "ok": ok}),
            loop)

    started = strata_ctl.start_action(action, model_hint=_strata_model_hint(),
                                      on_done=announce)
    if not started:
        return JSONResponse(
            {"ok": False,
             "error": "A Strata operation is already running — wait for it "
                      "to finish first."},
            status_code=409)
    return {"ok": True, "started": True, "action": action,
            "status": strata_ctl.snapshot()}


# ---------------- test alert (posts only when dry-run OFF) ----------------

@app.post("/api/test-alert")
async def test_alert():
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

@app.post("/api/test-ai")
async def test_ai(payload: dict):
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
        raw = await chat(cfg, sp, test_msg, timeout=45, out=out,
                         purpose="test")
        cls = None
        try:
            from .ai_client import parse_classification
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

@app.post("/api/chat")
async def chat_test(payload: dict):
    """Free-form chat against the configured AI provider — a manual test aid.

    Payload: {provider?: name, messages: [{role, content}, ...],
              use_classification_prompt?: bool (default true)}
    The last message must be from the user; earlier ones form the history.
    Decision providers cannot do free-form chat and are refused with an
    explanation.
    """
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
        reply = await chat(cfg, system, text, history=history, timeout=60,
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


# ---------------- channels ----------------

@app.get("/api/channels")
async def list_channels():
    return db.list_channels()


@app.post("/api/channels")
async def add_channel(payload: dict):
    cid = (payload.get("id") or "").strip()
    name = (payload.get("name") or "").strip()
    driver = (payload.get("driver") or "").strip()
    if not cid:
        return JSONResponse({"ok": False, "error": "channel id required"}, status_code=400)
    db.add_channel(cid, name or cid, int(payload.get("auto_scan", 0)), driver)
    await feed.publish("channels", f"Channel added: {name or cid}")
    return {"ok": True}


@app.put("/api/channels/{channel_id}")
async def update_channel(channel_id: str, payload: dict):
    """Set the channel's driver name — used for the exact driver-message
    search (only messages starting with [Driver Name] get classified).
    An empty value clears it."""
    driver = (payload.get("driver") or "").strip()
    if not db.set_channel_driver(channel_id, driver):
        return JSONResponse({"ok": False, "error": "channel not found"}, status_code=404)
    await feed.publish("channels",
                       f"Driver for {channel_id}: {driver or '(cleared)'}")
    return {"ok": True}


@app.delete("/api/channels/{channel_id}")
async def del_channel(channel_id: str):
    db.remove_channel(channel_id)
    await feed.publish("channels", f"Channel removed: {channel_id}")
    return {"ok": True}


@app.post("/api/channels/imported")
async def import_channels(payload: dict):
    """Store a channel list scraped from the user's signed-in Slack page by
    the desktop login helper. No Slack API calls are involved — this is how
    channels are discovered when the token lacks channels:read scopes."""
    raw = payload.get("channels")
    if not isinstance(raw, list) or not raw:
        return JSONResponse({"ok": False, "error": "channels list required"},
                            status_code=400)
    seen, chans = set(), []
    for c in raw[:3000]:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "").strip().upper()
        if not cid or cid in seen or not re.fullmatch(r"[CG][A-Z0-9]{8,}", cid):
            continue
        seen.add(cid)
        chans.append({"id": cid,
                      "name": str(c.get("name") or "").strip()[:80],
                      "is_private": bool(c.get("is_private"))})
    if not chans:
        return JSONResponse({"ok": False,
                             "error": "no valid channel ids in the list"},
                            status_code=400)
    db.set_setting("imported_channels", {
        "channels": chans,
        "ts": time.time(),
        "domain": str(payload.get("domain") or "").strip(),
    })
    added = _auto_add_channels(chans)
    await feed.publish("channels",
                       f"Imported {len(chans)} channel(s) from the browser "
                       f"session — {added} driver channel(s) added automatically")
    return {"ok": True, "count": len(chans), "auto_added": added}


def _auto_add_channels(chans: list) -> int:
    """Add every channel whose name starts with a 5-digit number (the
    driver-channel convention) to the monitored list, with scanning on and
    the driver name parsed out of the channel name. A driver name the user
    configured manually is never overwritten. Returns how many channels
    were added."""
    existing = {c["id"]: c for c in db.list_channels()}
    added = 0
    for c in chans:
        name = c.get("name") or ""
        if not is_driver_channel_name(name):
            continue
        prev = existing.get(c["id"])
        driver = (prev or {}).get("driver") or extract_driver_name(name)
        db.add_channel(c["id"], name, 1, driver)
        added += 1
    return added


def _with_driver(chans: list) -> list:
    """list-all-compatible channel dicts enriched with the driver name parsed
    from the channel name (numeric driver channels only), so the UI can show
    what would be auto-added."""
    out = []
    for c in chans:
        d = dict(c)
        name = d.get("name") or ""
        if is_driver_channel_name(name):
            d["driver"] = extract_driver_name(name)
        out.append(d)
    return out


@app.post("/api/channels/auto-add")
async def auto_add_channels():
    """(Re-)apply auto-add to the stored scraped list: channels whose names
    start with a 5-digit number are added/refreshed with their parsed driver
    name. Lets the user re-apply without re-opening the login window."""
    rec = db.get_setting("imported_channels") or {}
    chans = rec.get("channels") or []
    if not chans:
        return JSONResponse(
            {"ok": False,
             "error": "No imported channel list yet — use 'Open Slack login' "
                      "first."}, status_code=400)
    added = _auto_add_channels(chans)
    await feed.publish("channels",
                       f"Auto-added {added} driver channel(s) from the "
                       f"imported list")
    return {"ok": True, "count": added}


@app.get("/api/channels/imported")
async def get_imported_channels():
    """The channel list previously scraped from the signed-in Slack page."""
    rec = db.get_setting("imported_channels") or {}
    return {"ok": True,
            "channels": rec.get("channels") or [],
            "ts": rec.get("ts"),
            "domain": rec.get("domain", "")}


def _scan_error_msg(e: Exception) -> str:
    """Turn a raw Slack error into something a user can act on.

    Listing channels needs the channels:read scope. A user token (xoxp) that
    lacks it cannot enumerate channels — but it CAN read channels it belongs to
    by ID, which is all monitoring needs. Surface that guidance instead of a
    bare 'missing_scope'. invalid_auth on a xoxp token means the token itself
    is rejected: almost always because it was installed before the scope was
    added (Slack freezes scopes at install time).
    """
    msg = str(e)
    if "timed out" in msg:
        return ("Slack did not respond in time. Wait about a minute and try "
                "again. If it keeps happening, press Test in Settings to "
                "confirm your token is valid.")
    if "ratelimited" in msg:
        return ("Slack is rate limiting channel listings — too many "
                "'Scan' / 'List all' requests in a short window (each one "
                "pages through every channel in the workspace). Wait about 30 "
                "seconds, then press it once. Your token is fine; this just "
                "needs a short pause.")
    if "invalid_auth" in msg:
        return ("Slack rejected the stored token (invalid_auth). It is a user "
                "token (xoxp), and the scan uses your user scopes — so the "
                "token itself is the problem: it was almost certainly created "
                "BEFORE the channels:read scope was added (Slack only grants "
                "the scopes that existed when the token was installed). Fix: "
                "open api.slack.com/apps → your app → OAuth & Permissions → "
                "Reinstall to Workspace, copy the fresh xoxp token, paste it "
                "in Settings → Slack token → Save, then press Test. (If Test "
                "also fails, the token is revoked — reinstall is the fix.)")
    if "missing_scope" in msg:
        return ("This token can't list channels (missing channels:read / "
                "groups:read scopes — channels:read covers PUBLIC channels, "
                "groups:read covers PRIVATE ones). Use 'Open Slack login' "
                "once — the channel list is then read straight from your "
                "signed-in Slack page (no scopes needed) and 'List all "
                "channels' uses it. You can also still READ channels by ID — "
                "add them manually.")
    return msg


def _imported_channel_fallback():
    """Channels scraped from the signed-in Slack page (browser DOM), if any
    are stored. Returned as a list-all-compatible dict, else None."""
    rec = db.get_setting("imported_channels") or {}
    chans = rec.get("channels") or []
    if not chans:
        return None
    return {"channels": chans, "via": "browser-page", "imported_at": rec.get("ts")}


def _merge_imported(channels: list[dict]) -> tuple[list[dict], int]:
    """Add channels the browser-page scrape saw that conversations.list did
    NOT return, deduped by id (token entries win on duplicates).

    Why this is needed: a user token without groups:read lists PUBLIC channels
    only. Private driver channels — the 5-digit-named ones that matter — are
    invisible to conversations.list even though the user is a member and the
    token can read them by ID. The desktop login helper scrapes the signed-in
    sidebar, which DOES include them, so merging fills the gap. Returns
    (merged_list, added_count) so callers can report how many were filled in.
    """
    rec = db.get_setting("imported_channels") or {}
    seen = {c.get("id") for c in channels}
    out = list(channels)
    added = 0
    for c in rec.get("channels") or []:
        cid = c.get("id")
        if cid and cid not in seen:
            seen.add(cid)
            out.append({"id": cid, "name": c.get("name", ""),
                        "is_private": bool(c.get("is_private"))})
            added += 1
    return out, added


async def _driver_channels(client: SlackReadOnlyClient) -> list[dict]:
    """Driver channels (names starting with exactly 5 digits) from the token's
    conversations.list MERGED with the browser-page scrape — so private driver
    channels the token cannot enumerate are still found. If the token listing is
    unavailable (rate limit, timeout), the browser-page import is used alone, so
    the scan still surfaces your driver channels instead of failing outright."""
    try:
        token_chans = await _bounded(client.list_channels())
    except Exception:
        token_chans = []
    merged, _added = _merge_imported(token_chans)
    return [c for c in merged if is_driver_channel_name(c.get("name", ""))]


def _filter_non_members(chans: list[dict]) -> tuple[list[dict], int]:
    """Split channels into (member, non-member count).

    conversations.list carries an is_member flag on every channel it returns.
    A channel the signed-in user is NOT a member of can never be read, so it
    is never offered for the watch list. Entries without the flag — the
    browser-page scrape, which only sees the signed-in user's own channels —
    count as members."""
    kept = [c for c in chans if c.get("is_member") is not False]
    return kept, len(chans) - len(kept)


# Server-side hard cap on channel-listing operations. The UI aborts at 30s;
# this guarantees a JSON answer (with a clear error) BEFORE that, so buttons
# never hang silently. 20s leaves headroom under the UI's 30s abort.
SLACK_OP_TIMEOUT = 20


async def _bounded(coro):
    """Run a Slack operation under SLACK_OP_TIMEOUT; convert to a clean error."""
    try:
        return await asyncio.wait_for(coro, timeout=SLACK_OP_TIMEOUT)
    except asyncio.TimeoutError:
        raise RuntimeError(f"Slack call timed out after {SLACK_OP_TIMEOUT}s")


@app.post("/api/channels/list-all")
async def list_all_channels():
    """List every channel the user can see.

    Preferred: the token's conversations.list (needs channels:read /
    groups:read). When that fails — typical for a user token without those
    scopes — the list scraped from the user's signed-in Slack page is used:
    the desktop login helper reads it straight from the sidebar's HTML, so no
    scopes are needed and no Slack API call is made."""
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        fb = _imported_channel_fallback()
        if fb:
            fb["channels"] = _with_driver(fb["channels"])
            return {"ok": True, **fb}
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    try:
        client = SlackReadOnlyClient(token)
        token_chans = await _bounded(client.list_channels())
        chans, added = _merge_imported(token_chans)
        await feed.publish("scan", f"Listed {len(chans)} visible channel(s)")
        result = {"ok": True,
                  "channels": _with_driver(
                      [{"id": c["id"], "name": c.get("name", ""),
                        "is_private": bool(c.get("is_private"))}
                       for c in chans]),
                  "via": "browser-session" if client.used_session else "token"}
        if added:
            result["note"] = (f"{added} channel(s) — including private ones the "
                              "token cannot list — came from your signed-in "
                              "Slack page.")
        return result
    except Exception as e:
        fb = _imported_channel_fallback()
        if fb:
            fb["channels"] = _with_driver(fb["channels"])
            await feed.publish(
                "scan", f"Using {len(fb['channels'])} channel(s) discovered "
                        f"from your signed-in Slack page")
            return {"ok": True, **fb,
                    "note": "The token couldn't enumerate channels ("
                            + _scan_error_msg(e) + ") — showing the list "
                            "scraped from your browser session instead."}
        msg = _scan_error_msg(e)
        await feed.publish("error", f"Channel list failed: {msg}")
        return JSONResponse({"ok": False, "error": msg}, status_code=400)


@app.get("/api/slack-session")
async def get_slack_session():
    """Status of the captured browser session (tokens never leave the
    app; only whether one is configured is reported)."""
    sess = slack_client.get_session()
    if not sess:
        return {"configured": False}
    return {"configured": True, "domain": sess.get("domain", "")}


@app.post("/api/slack-session")
async def save_slack_session(payload: dict):
    """Store captured browser-session credentials (xoxc + d cookie) from
    the desktop login window. READ fallback only — never used to post."""
    xoxc = (payload.get("xoxc") or "").strip()
    d_cookie = (payload.get("d") or "").strip()
    domain = (payload.get("domain") or "").strip()
    if not re.fullmatch(r"xox[a-zA-Z]-[a-zA-Z0-9-]+", xoxc):
        return JSONResponse({"ok": False, "error": "invalid xoxc token"},
                            status_code=400)
    if not d_cookie:
        return JSONResponse({"ok": False, "error": "missing d cookie"},
                            status_code=400)
    slack_client.set_session(xoxc, d_cookie, domain)
    return {"ok": True}


@app.delete("/api/slack-session")
async def delete_slack_session():
    slack_client.clear_session()
    return {"ok": True}


@app.get("/api/slack/workspace")
async def slack_workspace():
    """Workspace URL + team ID from auth.test (cached) — used to locate the
    session page when capturing browser-session credentials, and by the UI
    to build slack:// deep links. A captured session alone is enough."""
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    client = SlackReadOnlyClient(token)
    info = await pipeline._workspace_info(client)
    domain = info.get("domain", "")
    team_id = info.get("team_id", "")
    if not domain and not team_id:
        return JSONResponse({"ok": False,
                            "error": "Could not determine workspace info"},
                            status_code=400)
    return {"ok": True, "domain": domain, "team_id": team_id}


# Scans page through EVERY channel in the workspace, so they are limited to
# one per 30 minutes (manual button, and the startup scan counts as one too).
SCAN_MIN_INTERVAL_SECS = 30 * 60
# Let the rest of the startup settle before the automatic scan runs.
_STARTUP_SCAN_DELAY_SECS = 5


def _scan_cooldown_wait() -> float:
    """Seconds until the next scan is allowed; <= 0 when allowed (or never
    scanned — the epoch-based 'last' makes a missing timestamp age out)."""
    try:
        last = float(db.get_setting("last_driver_scan_ts") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return SCAN_MIN_INTERVAL_SECS - (time.time() - last)


def _scan_rate_limit_response():
    """429 when the last scan (manual OR automatic) was under 30 minutes ago,
    else None. Carries wait_minutes/wait_seconds so the UI can tell the user
    how long to wait or to add a channel manually instead."""
    wait = _scan_cooldown_wait()
    if wait <= 0:
        return None
    return JSONResponse({"ok": False, "rate_limited": True,
                         "wait_minutes": max(1, round(wait / 60)),
                         "wait_seconds": int(wait)}, status_code=429)


async def _scan_driver_channels(token: str) -> tuple[list[dict], int]:
    """List 5-digit driver channels via the token and drop channels the user
    is not a member of. Stamps the scan time so the 30-minute cooldown also
    covers automatic scans (the startup scan then skips after a recent one)."""
    client = SlackReadOnlyClient(token)
    found = await _bounded(_driver_channels(client))
    kept, skipped = _filter_non_members(found)
    db.set_setting("last_driver_scan_ts", time.time())
    return kept, skipped


def _auto_add_driver_channels(chans: list[dict]) -> int:
    """Add driver channels to the watch list — same treatment as the
    auto-import path: scanning on, driver name parsed from the channel name;
    a manually configured driver name is never overwritten. Returns the count
    of channels added."""
    existing = {c["id"]: c for c in db.list_channels()}
    added = 0
    for c in chans:
        prev = existing.get(c["id"])
        driver = (prev or {}).get("driver") or extract_driver_name(c["name"])
        db.add_channel(c["id"], c["name"], auto_scan=1, driver=driver)
        added += 1
    return added


@app.post("/api/channels/scan")
async def scan_channels():
    """Scan Slack for channels whose names begin with 5 digits."""
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    limited = _scan_rate_limit_response()
    if limited is not None:
        return limited
    try:
        kept, skipped = await _scan_driver_channels(token)
        note = (f"Scan found {len(kept)} channel(s) starting with 5 digits"
                + (f" — skipped {skipped} you are not a member of" if skipped else ""))
        await feed.publish("scan", note)
        result = {"ok": True,
                  "channels": [{"id": c["id"], "name": c["name"],
                               "is_private": bool(c.get("is_private")),
                               "driver": extract_driver_name(c["name"])}
                              for c in kept]}
        if skipped:
            result["skipped_non_member"] = skipped
        return result
    except Exception as e:
        msg = _scan_error_msg(e)
        await feed.publish("error", f"Scan failed: {msg}")
        return JSONResponse({"ok": False, "error": msg}, status_code=400)


@app.post("/api/channels/scan/apply")
async def scan_apply(payload: dict):
    """Scan then add all/matching results to the watch list."""
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    limited = _scan_rate_limit_response()
    if limited is not None:
        return limited
    only = payload.get("names")  # optional filter
    try:
        kept, skipped = await _scan_driver_channels(token)
        targets = [c for c in kept if not only or c["name"] in only]
        added = _auto_add_driver_channels(targets)
        note = f"Added {added} scanned channel(s) to watch list"
        if skipped:
            note += f" — skipped {skipped} you are not a member of"
        await feed.publish("scan", note)
        result = {"ok": True, "added": added}
        if skipped:
            result["skipped_non_member"] = skipped
        return result
    except Exception as e:
        msg = _scan_error_msg(e)
        await feed.publish("error", f"Scan-apply failed: {msg}")
        return JSONResponse({"ok": False, "error": msg}, status_code=400)


# ---------------- slack test ----------------

@app.post("/api/test-slack")
async def test_slack():
    token = pipeline.slack_token()
    if not token:
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    try:
        client = SlackReadOnlyClient(token)
        auth = await client.auth_test()
        scopes = auth.get("scopes", [])
        write_scopes = [s for s in scopes if s.startswith(("chat:", "channels:write",
                                                           "incoming"))]
        # used_session=True means the stored token was REJECTED (invalid_auth)
        # and this answer came from the captured browser session instead —
        # surface that so Test doesn't silently mask a dead token.
        result = {"ok": True, "team": auth.get("team"), "user": auth.get("user"),
                  "scopes": scopes, "write_scopes_present": bool(write_scopes),
                  "token_invalid": client.used_session,
                  "used_session": client.used_session,
                  "list_scopes_present": any(
                      s in scopes for s in ("channels:read", "groups:read"))}
        note = (f"Slack auth OK ({auth.get('user')}) — via browser session; "
                "stored token was rejected" if client.used_session
                else f"Slack auth OK ({auth.get('user')})"
                     + (" — WARNING: write scopes present" if write_scopes else ""))
        await feed.publish("slack-test", note)
        return result
    except Exception as e:
        await feed.publish("error", f"Slack test failed: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


# ---------------- spotter / TMS session ----------------

@app.get("/api/spotter/status")
async def spotter_status():
    """Spotter TMS session health for the Settings pane — mirrors the MCP
    spotter_status tool: is a session stored, is it alive, who is signed in.
    `email_stored` is added so the UI can pre-fill the sign-in form."""
    st = await spotter.SpotterClient().status()
    st["email_stored"] = str(db.get_setting("spotter_email", "") or "")
    return st


@app.post("/api/spotter/login")
async def spotter_login(payload: dict):
    """Sign in to Spotter TMS from the UI — the same flow as the MCP
    spotter_login tool: exchanges email+password for access/refresh tokens
    and stores them. The password is used once and never stored. 2FA /
    password-change outcomes are reported back, not hidden."""
    email = str(payload.get("email") or "").strip()
    password = str(payload.get("password") or "")
    if not email or not password:
        return JSONResponse({"ok": False,
                             "error": "email and password are required"},
                            status_code=400)
    try:
        result = await spotter.SpotterClient().login(email, password)
    except spotter.SpotterError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    if result.get("ok"):
        await feed.publish("spotter", f"Signed in to Spotter TMS as {email}")
    else:
        await feed.publish("spotter",
                           f"Spotter sign-in incomplete: "
                           f"{result.get('detail') or 'see the message'}")
    return result


# ---------------- credential health (token-expiry alerts) ----------------

TOKEN_HEALTH_INTERVAL_S = 15 * 60   # sweep every 15 minutes
# Spotter detail strings that mean "the session is dead" (as opposed to the
# site being unreachable — that must NOT raise an expiry alert).
_SPOTTER_DEAD_MARKERS = ("session expired", "refresh failed",
                         "no spotter session")


def _spotter_dead(detail: str) -> bool:
    d = str(detail or "").lower()
    return any(m in d for m in _SPOTTER_DEAD_MARKERS)


def _alert_once(kind: str, title: str, body: str) -> bool:
    """Create a persistent alert unless one of this kind still awaits
    acknowledgment. Returns True when a NEW alert was created (the caller
    announces it); False when the pending one is still there."""
    if db.has_unacked_alert(kind):
        return False
    db.create_alert(kind, title, body)
    return True


async def _check_token_health() -> dict:
    """One credential-health sweep: verify the stored Slack and Spotter
    tokens are still accepted. Expired/rejected credentials raise ONE
    persistent alert per kind (Alerts tab) + a feed line, instead of failing
    silently mid-scan. Returns a summary dict ({slack/spotter: state}) for
    tests; never raises — health checks must not disturb the app."""
    out = {"slack": "skipped", "spotter": "skipped"}
    # Slack — auth.test is one cheap validity call. A rejected stored token
    # (invalid_auth/token_revoked/not_authed), or a silent browser-session
    # fallback, means the stored token is dead.
    token = pipeline.slack_token()
    if token:
        try:
            cli = SlackReadOnlyClient(token)
            auth = await cli.auth_test()
            err = str(auth.get("error") or "")
            if cli.used_session or (not auth.get("ok")
                                    and _auth_dead_error(RuntimeError(err))):
                if _alert_once(
                        "slack-token",
                        "Slack token expired or rejected",
                        "Slack rejected the stored token during the health "
                        "check. Scanning and alerts are dead until a fresh "
                        "token is saved: open your Slack app → OAuth & "
                        "Permissions → Reinstall to Workspace → copy the "
                        "fresh xoxp token → Settings → Slack token → Save "
                        "→ Test."):
                    await feed.publish(
                        "alert",
                        "Slack token expired or rejected — see the Alerts tab")
                out["slack"] = "expired"
            elif auth.get("ok"):
                out["slack"] = "ok"
            else:
                out["slack"] = f"check failed: {err or 'unknown'}"
        except Exception as e:
            out["slack"] = f"check failed: {e}"
    # Spotter — status() exercises the live session (auto-refresh included)
    # and reports whether it is alive. Only genuine expiry raises an alert;
    # an unreachable site does not.
    access = str(db.get_setting("spotter_access_token", "") or "")
    refresh = str(db.get_setting("spotter_refresh_token", "") or "")
    if access or refresh:
        try:
            st = await spotter.SpotterClient().status()
            if st.get("ok"):
                out["spotter"] = "ok"
            elif _spotter_dead(st.get("detail", "")):
                if _alert_once(
                        "spotter-session",
                        "Spotter TMS session expired",
                        f"Spotter rejected the stored session: "
                        f"{st.get('detail') or 'unknown'}. Ask AI TMS "
                        "searches fail until you sign in again: Settings → "
                        "TMS (Spotter) → Sign in to Spotter."):
                    await feed.publish(
                        "alert",
                        "Spotter TMS session expired — see the Alerts tab")
                out["spotter"] = "expired"
            else:
                out["spotter"] = f"check failed: {st.get('detail') or 'unknown'}"
        except Exception as e:
            out["spotter"] = f"check failed: {e}"
    return out


async def _token_health_loop():
    """Background credential-health sweep: every 15 minutes verify the stored
    Slack + Spotter tokens are still accepted; expiry raises a persistent
    alert (Alerts tab) instead of letting scans/TMS searches fail silently.
    First sweep ~2 minutes after startup. Never raises."""
    await asyncio.sleep(120)
    while True:
        try:
            await _check_token_health()
        except Exception:
            pass
        await asyncio.sleep(TOKEN_HEALTH_INTERVAL_S)


# ---------------- history / queue ----------------

@app.get("/api/decisions")
async def list_decisions(limit: int = 100):
    # Named list_decisions (NOT decisions) so it never shadows the imported
    # ai_client.decisions used by /api/test-ai's decision-provider path.
    return db.recent_decisions(limit)


@app.get("/api/metrics")
async def get_metrics(period: str = "today"):
    """AI usage for the Metrics tab: messages sent to the AI, logged token
    totals, per-day chart data, and expected DeepSeek cost split by
    peak/off-peak. `period` is one of today | week | 7d | 30d | month | all
    (local-time buckets). Costs are priced at each call's processing time,
    evaluated in UTC."""
    since = db.period_start(period)
    summary = db.metrics_summary(since)
    summary["period"] = period
    summary["since"] = since
    return summary


@app.get("/api/queue")
async def queue_status():
    items = db.pending_delayed()
    return [{"id": i["id"], "message_ts": i["message_ts"], "fire_at": i["fire_at"],
             "status": i["status"]} for i in items]


@app.post("/api/poll-now")
async def poll_now():
    if pipeline.polling_paused():
        # Manual polls respect the pause — clicking "Poll now" while paused
        # must not hit Slack behind the user's back.
        return {"ok": True, "processed": 0, "paused": True}
    n = await pipeline.poll_once()
    return {"ok": True, "processed": n}


# ---------------- alerts (persistent, require acknowledgment) ----------------

@app.get("/api/alerts")
async def alerts(limit: int = 100):
    """Alerts, newest first. Alerts persist until acknowledged in the UI -
    unless acknowledgment is turned off, then they auto-expire after 60 s."""
    if not db.get_setting("alert_ack_required", True):
        db.prune_old_alerts(60)
    return db.list_alerts(limit)


@app.post("/api/alerts/ack")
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


@app.delete("/api/alerts")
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


@app.post("/api/suggest-responses")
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
            from .slack_client import SlackReadOnlyClient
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
            raw = await chat(acfg, system, user_text, timeout=60, out=out,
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
    from .ai_client import parse_suggestions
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


@app.post("/api/send-reply")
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
    from .slack_writer import post_with_fallback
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


@app.get("/api/knowledge/changelog")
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


@app.get("/api/knowledge/changelog/{entry_id}/response")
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


@app.get("/api/knowledge/cards")
async def knowledge_cards():
    """Manifest index — every card (id, title, category, tags, lessons, status)."""
    cards = knowledge.list_cards()
    return {"ok": True, "count": len(cards), "cards": cards}


@app.get("/api/knowledge/graph")
async def knowledge_graph():
    """Nodes + edges for the graph view (see knowledge.graph_data). Nodes
    carry their degree so the view can size them; edges are explicit manifest
    links (kind 'link') plus faint shared-tag associations (kind 'tag').
    Manifest-only — never HTML."""
    return knowledge.graph_data(knowledge.load_manifest())


@app.get("/api/knowledge/cards/{card_id}")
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


@app.get("/knowledge/cards/{card_id}.html")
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


@app.post("/api/knowledge/cards")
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


@app.delete("/api/knowledge/cards/{card_id}")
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


@app.post("/api/knowledge/review")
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
            raw = await chat(attempts[0], system, user, timeout=60, out=out,
                             purpose="knowledge-review")
        except AIError as e:
            await feed.publish("error", f"Knowledge review failed: {e}")
            return JSONResponse({"ok": False, "error": str(e)},
                                status_code=400)
        obj, err = knowledge.parse_ai_json(raw)
        if obj is None:
            # One repair retry, then keep the raw text instead of losing it.
            try:
                raw2 = await chat(attempts[0],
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


@app.post("/api/knowledge/manual")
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
            raw = await chat(acfg, system, user, timeout=60, out=out,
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
            raw2 = await chat(attempts[0],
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


@app.post("/api/ask/chat")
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


@app.post("/api/knowledge/cards/{card_id}/update")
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
            raw = await chat(acfg, system, user, timeout=60, out=out,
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
            raw2 = await chat(attempts[0],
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
            raw2 = await chat(attempts[0],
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


# ---------------- knowledge hub ----------------
# Centralization: the SAME app on the home machine with DA_HUB_MODE=1.
# Machines push approved cards (machine-token auth); an approver/admin
# approves, rejects or merges submissions in the Hub tab; machines pull the
# approved set back with "Sync now". Rules:
#   * Nothing is auto-merged and sanitize never runs without confirmation —
#     the AI only PROPOSES (preview), a human applies.
#   * Pending inbox cards are never handed out on pull (only approved vault
#     cards leave the hub).
#   * Endpoint-level auth only: sessions for hub admin/approve endpoints,
#     machine tokens for push/pull. No global auth wall.

def _hub_session(request: Request):
    """Session user for hub UI endpoints, or None. Token via header or Bearer."""
    token = request.headers.get("x-hub-session") or ""
    if not token:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    return hub.session_user(token)


def _machine(request: Request):
    """The machine a sync token belongs to, or None (unknown/revoked)."""
    return hub.machine_by_token(request.headers.get("x-sync-token") or "")


def _hub_gate(request: Request, minimum: str):
    """(user, None) when the session meets the minimum role, else (None, error)."""
    user = _hub_session(request)
    if user is None:
        return None, JSONResponse({"ok": False, "error": "not logged in"},
                                  status_code=401)
    if not hub.has_role(user, minimum):
        return None, JSONResponse(
            {"ok": False, "error": f"this needs the {minimum} role or higher"},
            status_code=403)
    return user, None


@app.get("/api/hub/status")
async def hub_status(request: Request):
    """What this machine is (hub or client), whether setup/login is needed,
    and the local sync configuration state. `hosted_here` says whether THIS
    machine is the hub host (app-as-hub mode) — the UI shows the Hub tab
    only then."""
    users = hub.list_users()
    state = hub.read_hub_state()
    host = hub_host.hub_state(_effective_sync_domain())
    return {"ok": True,
            "hub_mode": hub.hub_mode(),
            "hosted_here": host["hosted"],
            "hosted_reason": host["reason"],
            "setup_needed": hub.hub_mode() and not users,
            "session": _hub_session(request),
            "sync": {"enabled": bool(db.get_setting("sync_enabled", False)),
                     "domain_set": bool(_effective_sync_domain()),
                     "token_set": bool(str(db.get_setting("sync_token", "") or "").strip()),
                     "last_sync": state.get("last_sync", ""),
                     "last_push": state.get("last_push", ""),
                     "last_pull": state.get("last_pull", "")}}


@app.post("/api/hub/setup")
async def hub_setup(payload: dict):
    """First-run: create the admin account (only while no users exist)."""
    if not hub.hub_mode():
        return JSONResponse(
            {"ok": False,
             "error": "this machine is not running in hub mode — set "
                      "DA_HUB_MODE=1 on the home machine"},
            status_code=400)
    if hub.list_users():
        return JSONResponse({"ok": False,
                             "error": "the hub is already set up — log in instead"},
                            status_code=400)
    user = hub.create_user(str(payload.get("username") or ""),
                           str(payload.get("password") or ""), role="admin")
    if user is None:
        return JSONResponse(
            {"ok": False,
             "error": "a username and a password of at least 6 characters "
                      "are required"},
            status_code=400)
    token = hub.create_session(user["username"], user["role"])
    await feed.publish("hub", f"Hub set up — first admin: {user['username']}")
    return {"ok": True, "session": token,
            "user": {"username": user["username"], "role": user["role"]}}


@app.post("/api/hub/login")
async def hub_login(payload: dict):
    user = hub.verify_user(str(payload.get("username") or ""),
                           str(payload.get("password") or ""))
    if user is None:
        return JSONResponse({"ok": False, "error": "wrong username or password"},
                            status_code=401)
    token = hub.create_session(user["username"], user["role"])
    return {"ok": True, "session": token,
            "user": {"username": user["username"], "role": user["role"]}}


@app.post("/api/hub/logout")
async def hub_logout(request: Request):
    token = request.headers.get("x-hub-session") or ""
    if not token:
        auth = request.headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
    hub.destroy_session(token)
    return {"ok": True}


# ---- admin: accounts (admin role) ----

@app.get("/api/hub/users")
async def hub_users(request: Request):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    users = [{"username": u.get("username", ""),
              "role": u.get("role", "viewer"),
              "created_at": u.get("created_at", "")}
             for u in hub.list_users()]
    return {"ok": True, "count": len(users), "users": users}


@app.post("/api/hub/users")
async def hub_user_create(request: Request, payload: dict):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    role = str(payload.get("role") or "viewer")
    if role not in hub.ROLES:
        return JSONResponse({"ok": False,
                             "error": f"role must be one of: {', '.join(hub.ROLES)}"},
                            status_code=400)
    created = hub.create_user(str(payload.get("username") or ""),
                              str(payload.get("password") or ""), role=role)
    if created is None:
        return JSONResponse({"ok": False,
                             "error": "username taken, or password shorter "
                                      "than 6 characters"},
                            status_code=400)
    await feed.publish("hub", f"Hub account created: {created['username']} ({role})")
    return {"ok": True, "user": {"username": created["username"], "role": role}}


@app.delete("/api/hub/users/{username}")
async def hub_user_delete(request: Request, username: str):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    if username == user["username"]:
        return JSONResponse({"ok": False,
                             "error": "you cannot delete your own account"},
                            status_code=400)
    users = hub.list_users()
    target = next((u for u in users
                   if u.get("username", "").lower() == username.lower()), None)
    if target is None:
        return JSONResponse({"ok": False, "error": "user not found"},
                            status_code=404)
    if target.get("role") == "admin" and \
            sum(1 for u in users if u.get("role") == "admin") <= 1:
        return JSONResponse({"ok": False,
                             "error": "cannot remove the last admin"},
                            status_code=400)
    hub.delete_user(username)
    return {"ok": True}


# ---- admin: machines (admin role) ----

@app.get("/api/hub/machines")
async def hub_machines(request: Request):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    machines = [{"name": m.get("name", ""),
                 "created_at": m.get("created_at", ""),
                 "revoked": bool(m.get("revoked"))}
                for m in hub.list_machines()]
    return {"ok": True, "count": len(machines), "machines": machines}


@app.post("/api/hub/machines")
async def hub_machine_create(request: Request, payload: dict):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    machine = hub.create_machine(str(payload.get("name") or ""))
    if machine is None:
        return JSONResponse({"ok": False,
                             "error": "a name is required, and an active "
                                      "machine with that name may not exist"},
                            status_code=400)
    await feed.publish("hub", f"Machine registered: {machine['name']}")
    # The token is shown ONCE here — paste it into that machine's Settings.
    return {"ok": True, "machine": machine}


@app.post("/api/hub/machines/{name}/revoke")
async def hub_machine_revoke(request: Request, name: str):
    user, err = _hub_gate(request, "admin")
    if err:
        return err
    if not hub.revoke_machine(name):
        return JSONResponse({"ok": False, "error": "machine not found"},
                            status_code=404)
    await feed.publish("hub", f"Machine token revoked: {name}")
    return {"ok": True}


# ---- inbox: approve / reject (approver+) ----

@app.get("/api/hub/inbox")
async def hub_inbox(request: Request, status: str = "pending"):
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    entries = hub.list_inbox(status=(status or "").strip() or None)
    return {"ok": True, "count": len(entries), "entries": entries}


@app.get("/api/hub/inbox/{card_id}/diff")
async def hub_inbox_diff(request: Request, card_id: str, a: str = "", b: str = ""):
    """Word-level diff of an inbox card for the 'what changed' view.

    Baseline `a`: "vault" (the approved card, default when one exists), a
    revision index, or "empty". Target `b`: revision index (default latest).
    Returns one unified line list the UI paints green (added) / red (removed)."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    entry = hub.read_inbox(card_id)
    if entry is None:
        return JSONResponse({"ok": False, "error": "card not in the inbox"},
                            status_code=404)
    revs = entry.get("revisions") or []
    if not revs:
        return JSONResponse({"ok": False, "error": "inbox entry has no revisions"},
                            status_code=400)

    def _idx(raw: str) -> int:
        try:
            i = int(raw)
        except (TypeError, ValueError):
            raise ValueError("must be a revision number")
        if not (0 <= i < len(revs)):
            raise ValueError("revision out of range")
        return i

    try:
        bi = _idx(b) if str(b).strip() else len(revs) - 1
    except ValueError as e:
        return JSONResponse({"ok": False, "error": f"b: {e}"}, status_code=400)
    b_rev = revs[bi]
    b_label = (f"v{bi + 1} of {len(revs)} — {b_rev.get('user') or '?'}"
               f" ({b_rev.get('machine') or '?'}) · {b_rev.get('ts') or ''}")

    a_raw = str(a).strip().lower()
    if a_raw in ("", "vault"):
        vault = knowledge.read_card(card_id)
        if vault:
            old, a_label = vault, "approved vault card"
        else:
            old, a_label = None, "no approved card yet (everything is new)"
    elif a_raw == "empty":
        old, a_label = None, "empty (everything is new)"
    else:
        try:
            ai = _idx(a_raw)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": f"a: {e}"}, status_code=400)
        a_rev = revs[ai]
        old = a_rev.get("card") or {}
        a_label = (f"v{ai + 1} — {a_rev.get('user') or '?'}"
                   f" ({a_rev.get('machine') or '?'})")

    return {"ok": True, "card_id": card_id, "a_label": a_label,
            "b_label": b_label, "lines": hub.diff_cards(old, b_rev.get("card"))}


def _approve_inbox_entry(entry: dict, idx: int, user: dict,
                         merged: dict = None) -> dict:
    """Save one chosen revision into the vault and mark the inbox entry.

    Shared by the single and bulk approve endpoints so both behave identically.
    Returns the saved card; raises on validation/save errors."""
    card_id = entry.get("card_id") or ""
    revisions = entry.get("revisions") or []
    if merged is not None:
        chosen = merged
        note = "merged submission"
    else:
        chosen = revisions[idx].get("card") or {}
        note = f"approved revision {idx + 1} of {len(revisions)}"
        if entry.get("conflict"):
            note += " (conflict — the other version stays in the inbox)"

    m = knowledge.load_manifest()
    card = knowledge.validate_card(chosen,
                                   existing_ids=set(m.get("cards", {}).keys()))
    card["id"] = card_id
    card["status"] = "approved"
    card["origin"] = "hub"
    card["created_by"] = (chosen.get("created_by")
                          or revisions[0].get("user") or user["username"])
    card["updated_by"] = user["username"]
    existed = card_id in m.get("cards", {})
    knowledge.save_card(card)
    knowledge.log_change("updated" if existed else "created", card_id,
                         user["username"],
                         detail=f"approved on hub ({note})",
                         title=card.get("title", ""))
    hub.set_inbox_status(card_id, "merged" if merged is not None else "approved",
                         by=user["username"], note=note)
    return card


@app.post("/api/hub/inbox/{card_id}/approve")
async def hub_inbox_approve(request: Request, card_id: str, payload: dict):
    """Approve a submission: pick one revision, or supply a merged card.
    The merged-away revisions stay in the inbox entry (reversible)."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    entry = hub.read_inbox(card_id)
    if entry is None:
        return JSONResponse({"ok": False, "error": "card not in the inbox"},
                            status_code=404)
    if entry.get("status") != "pending":
        return JSONResponse({"ok": False,
                             "error": f"already {entry.get('status')} — nothing to approve"},
                            status_code=400)
    revisions = entry.get("revisions") or []
    if not revisions:
        return JSONResponse({"ok": False, "error": "inbox entry has no revisions"},
                            status_code=400)

    merged = payload.get("card") if isinstance(payload.get("card"), dict) else None
    if merged is None:
        idx = payload.get("revision")
        try:
            idx = int(idx) if idx is not None else len(revisions) - 1
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "revision must be a number"},
                                status_code=400)
        if not (0 <= idx < len(revisions)):
            return JSONResponse({"ok": False, "error": "revision out of range"},
                                status_code=400)

    try:
        card = _approve_inbox_entry(entry, idx, user, merged=merged)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    await feed.publish("hub", f"Hub approved: {card.get('title') or card_id}")
    return {"ok": True, "card": card}


@app.post("/api/hub/inbox/approve-all")
async def hub_inbox_approve_all(request: Request, payload: dict):
    """Bulk approve every pending submission at its LATEST version.

    Optional filter: {"user": "name"} approves only submissions whose revisions
    carry that user (matched case-insensitively against any revision's user).
    Failed entries are reported in `skipped` instead of aborting the batch."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    want = str(payload.get("user") or "").strip().lower()
    entries = hub.list_inbox(status="pending")
    approved, skipped = [], []
    for entry in entries:
        cid = entry.get("card_id") or ""
        revs = entry.get("revisions") or []
        if entry.get("status") != "pending" or not revs:
            skipped.append(cid)
            continue
        if want and not any(str(r.get("user") or "").strip().lower() == want
                            for r in revs):
            continue
        try:
            _approve_inbox_entry(entry, len(revs) - 1, user)
            approved.append(cid)
        except Exception:
            skipped.append(cid)
    if approved:
        await feed.publish("hub",
                           f"Hub approved {len(approved)} submissions"
                           + (f" from {want}" if want else ""))
    return {"ok": True, "approved": len(approved),
            "approved_ids": approved, "skipped": skipped}


@app.post("/api/hub/inbox/{card_id}/reject")
async def hub_inbox_reject(request: Request, card_id: str, payload: dict):
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    entry = hub.read_inbox(card_id)
    if entry is None:
        return JSONResponse({"ok": False, "error": "card not in the inbox"},
                            status_code=404)
    if entry.get("status") != "pending":
        return JSONResponse({"ok": False,
                             "error": f"already {entry.get('status')} — nothing to reject"},
                            status_code=400)
    hub.set_inbox_status(card_id, "rejected", by=user["username"],
                         note=str(payload.get("reason") or "")[:400])
    return {"ok": True}


@app.get("/api/hub/activity")
async def hub_activity(request: Request, limit: int = 50):
    """Aggregated activity: hub vault change log + inbox resolutions,
    newest first (any logged-in role may read)."""
    user, err = _hub_gate(request, "viewer")
    if err:
        return err
    limit = max(1, min(int(limit), 500))
    events = [{"ts": e.get("ts", ""), "kind": "vault",
               "action": e.get("action", ""), "card_id": e.get("card_id", ""),
               "title": e.get("title", ""), "user": e.get("user", ""),
               "detail": e.get("detail", "")}
              for e in knowledge.read_changelog(limit=limit)]
    for entry in hub.list_inbox():
        by = entry.get("resolved_by") or ""
        if not by:
            continue
        revisions = entry.get("revisions") or []
        title = ((revisions[-1].get("card") or {}).get("title", "")
                 if revisions else "")
        events.append({"ts": entry.get("resolved_at", ""), "kind": "inbox",
                       "action": entry.get("status", ""),
                       "card_id": entry.get("card_id", ""), "title": title,
                       "user": by, "detail": entry.get("resolution", "")})
    events.sort(key=lambda e: e.get("ts") or "", reverse=True)
    return {"ok": True, "count": len(events[:limit]), "events": events[:limit]}


# ---- sanitize: find duplicates, AI-proposed merge (approver+) ----

def _sanitize_attempts():
    """Chat-provider chain for sanitize, mirroring manual/update. Returns
    (attempts, None) or (None, error) when the active provider is decision-only."""
    cfg = pipeline.provider_cfg()
    if cfg.get("kind") == "decision":
        return None, (f"{cfg.get('label', 'active')} is a decision model — it "
                      "cannot sanitize knowledge cards. Pick a chat provider "
                      "in Settings to use Sanitize.")
    if pipeline.provider_fallback_enabled():
        attempts = [c for _n, c in pipeline.enabled_provider_chain()
                    if c.get("kind") != "decision"] or [cfg]
    else:
        attempts = [cfg]
    return attempts, None


async def _run_sanitize_ai(system: str, user_prompt: str):
    """Shared AI loop: provider hand-over + one repair retry. AI output always
    passes the same validator. Returns (obj, err)."""
    attempts, err = _sanitize_attempts()
    if err:
        return None, err
    raw = ""
    out: dict = {}
    for i, acfg in enumerate(attempts):
        out.clear()
        try:
            raw = await chat(acfg, system, user_prompt, timeout=60, out=out,
                             purpose="sanitize")
            break
        except AIError as e:
            if i + 1 < len(attempts):
                await feed.publish("error",
                                   f"{acfg.get('label') or '?'} failed ({e}) — "
                                   "trying the next chat provider for sanitize")
            else:
                return None, str(e)
    obj, _err = knowledge.parse_ai_json(raw)
    if obj is None:
        # One repair retry, then fail cleanly — never save garbage.
        try:
            raw2 = await chat(attempts[0],
                              system + "\n\n" + knowledge.REPAIR_PROMPT,
                              user_prompt, timeout=60, purpose="sanitize")
            obj, _err = knowledge.parse_ai_json(raw2)
        except AIError:
            obj = None
    if obj is None:
        return None, ("the model's reply wasn't valid JSON — nothing was "
                      "proposed and nothing was saved")
    return obj, None


@app.get("/api/hub/duplicates")
async def hub_duplicates(request: Request):
    """Clusters of approved hub cards that teach substantially the same thing
    (keyword-overlap scoring, no AI needed to FIND candidates)."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    clusters = hub.find_duplicates()
    return {"ok": True, "count": len(clusters),
            "clusters": [[{"id": c.get("id", ""), "title": c.get("title", ""),
                           "category": c.get("category", ""),
                           "updated": c.get("updated", "")}
                          for c in group] for group in clusters]}


@app.post("/api/hub/sanitize/preview")
async def hub_sanitize_preview(request: Request, payload: dict):
    """AI proposes a merged/sanitized card. NOTHING is saved here — this is
    the preview step; Apply is the confirmation."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    cluster_ids = [str(x) for x in (payload.get("cluster") or []) if str(x).strip()][:8]
    card_id = str(payload.get("card_id") or "").strip()
    cards = []
    if cluster_ids:
        for cid in cluster_ids:
            c = knowledge.read_card(cid)
            if c:
                cards.append(c)
    elif card_id:
        c = knowledge.read_card(card_id)
        if c is None:
            return JSONResponse({"ok": False, "error": "card not found"},
                                status_code=404)
        cards = [c]
    if not cards:
        return JSONResponse({"ok": False,
                             "error": "pick at least one card to sanitize"},
                            status_code=400)

    m = knowledge.load_manifest()
    cats, tags = knowledge.vocabulary(m)
    in_cluster = {c.get("id", "") for c in cards}
    existing = [c for cid, c in m.get("cards", {}).items() if cid not in in_cluster]
    # Pending inbox revisions for these cards: fold them into the proposal so
    # sanitizing a stale vault card cannot silently drop an unapproved update.
    pending = hub.pending_updates([c.get("id", "") for c in cards])
    system, user_prompt = knowledge.build_sanitize_prompt(
        cards, existing, cats, tags, pending_updates=pending)
    obj, err = await _run_sanitize_ai(system, user_prompt)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=400)

    proposed = knowledge.validate_card(
        obj, existing_ids=set(m.get("cards", {}).keys()) | in_cluster)
    proposed["id"] = cards[0].get("id", "")
    proposed["type"] = cards[0].get("type", "case")
    proposed["channel"] = cards[0].get("channel", "")
    proposed["status"] = "approved"
    proposed["created_by"] = cards[0].get("created_by") or user["username"]
    proposed["updated_by"] = user["username"]
    title_of = {c.get("id", ""): c.get("title", "")
                for c in m.get("cards", {}).values()}
    warning = "Nothing is saved yet — press Apply to confirm."
    if pending:
        who = sorted({str(p.get("user") or p.get("machine") or "?")
                      for p in pending})
        warning = (f"Nothing is saved yet — press Apply to confirm. NOTE: "
                   f"{len(pending)} pending inbox update(s) from "
                   f"{', '.join(who)} were folded into this proposal; Apply "
                   "also marks them merged (revisions stay in the inbox). "
                   "Check the proposal kept their content.")
    return {"ok": True, "preview": True, "proposed": proposed,
            "html": knowledge.render_card_fragment(proposed, title_of),
            "before": [{"id": c.get("id", ""), "title": c.get("title", "")}
                       for c in cards],
            "pending": [{"card_id": p["card_id"],
                         "user": p.get("user", ""),
                         "machine": p.get("machine", "")} for p in pending],
            "warning": warning}


@app.post("/api/hub/sanitize/apply")
async def hub_sanitize_apply(request: Request, payload: dict):
    """Confirm a sanitize: save the proposed card, merge the others away.
    Merged-away originals are backed up to <vault>/trash (reversible)."""
    user, err = _hub_gate(request, "approver")
    if err:
        return err
    keep_id = str(payload.get("card_id") or "").strip()
    drop_ids = [str(x).strip() for x in (payload.get("drop_ids") or [])
                if str(x).strip()]
    proposed = payload.get("card") if isinstance(payload.get("card"), dict) else None
    if not keep_id or proposed is None:
        return JSONResponse({"ok": False,
                             "error": "card_id and the proposed card are "
                                      "required — preview first, then apply"},
                            status_code=400)
    if keep_id in drop_ids:
        return JSONResponse({"ok": False,
                             "error": "cannot drop the card being kept"},
                            status_code=400)
    kept = knowledge.read_card(keep_id)
    if kept is None:
        return JSONResponse({"ok": False, "error": "card not found"},
                            status_code=404)

    m = knowledge.load_manifest()
    card = knowledge.validate_card(proposed,
                                   existing_ids=set(m.get("cards", {}).keys()))
    card["id"] = keep_id
    card["type"] = kept.get("type", "case")
    card["channel"] = kept.get("channel", "")
    card["status"] = "approved"
    card["origin"] = kept.get("origin", "local")
    card["created_by"] = kept.get("created_by") or user["username"]
    card["updated_by"] = user["username"]
    merge_note = ("Sanitized: merged " + ", ".join(drop_ids)) if drop_ids \
        else "Sanitized: rewritten"
    old_notes = (kept.get("user_notes") or "").strip()
    card["user_notes"] = ((old_notes + "\n\n" if old_notes else "")
                          + merge_note)[:2000]
    knowledge.save_card(card)
    knowledge.log_change("updated", keep_id, user["username"],
                         detail=merge_note, title=card.get("title", ""))

    dropped = []
    for did in drop_ids:
        old = knowledge.read_card(did)
        if old is None:
            continue
        knowledge.backup_card(old)          # reversible: trash copy first
        knowledge.delete_card(did)
        knowledge.log_change("deleted", did, user["username"],
                             detail=f"merged into {keep_id} by sanitize",
                             title=old.get("title", ""))
        dropped.append(did)

    # Pending inbox updates for the merged-away cards are superseded by the
    # sanitized proposal: resolve them so they stop sitting as conflicts.
    # The revisions stay on file in each entry (reversible) and the
    # resolution note records who folded them in.
    superseded = []
    for cid in [keep_id] + drop_ids:
        entry = hub.read_inbox(cid)
        if entry is None or entry.get("status") != "pending":
            continue
        hub.set_inbox_status(cid, "merged", by=user["username"],
                             note=(f"superseded by sanitize into "
                                   f"{card.get('title') or keep_id} — "
                                   "revisions kept in the inbox"))
        superseded.append(cid)

    msg = (f"Sanitize applied: {card.get('title') or keep_id} "
           f"({len(dropped)} merged away)")
    if superseded:
        msg += f"; {len(superseded)} pending inbox update(s) marked merged"
    await feed.publish("hub", msg)
    return {"ok": True, "card": card, "dropped": dropped,
            "superseded": superseded}


# ---- sync: machine-token push / pull ----

@app.post("/api/hub/sync/push")
async def hub_sync_push(request: Request, payload: dict):
    """A machine pushes its approved cards. Idempotent: the hub dedupes by
    content hash, so re-pushing unchanged cards is a cheap no-op. Each new or
    changed card lands in the inbox for approval — conflicts become inbox
    entries with multiple revisions (a human resolves them)."""
    machine = _machine(request)
    if machine is None:
        return JSONResponse({"ok": False,
                             "error": "invalid or revoked sync token"},
                            status_code=401)
    cards = payload.get("cards")
    if not isinstance(cards, list):
        return JSONResponse({"ok": False, "error": "cards must be a list"},
                            status_code=400)
    if len(cards) > 500:
        return JSONResponse({"ok": False,
                             "error": "too many cards in one push (max 500)"},
                            status_code=400)
    user_name = str(payload.get("user") or "").strip()[:80]
    machine_name = machine.get("name", "?")
    m = knowledge.load_manifest()
    results = []
    counts = {"queued": 0, "updated": 0, "conflict": 0, "skipped": 0, "invalid": 0}
    for raw in cards:
        if not isinstance(raw, dict) or not str(raw.get("id") or "").strip():
            counts["invalid"] += 1
            continue
        card = knowledge.validate_card(raw,
                                       existing_ids=set(m.get("cards", {}).keys()))
        card["id"] = str(raw.get("id")).strip()
        action = hub.ingest(machine_name, user_name, card)
        act = action.get("action", "invalid")
        counts[act] = counts.get(act, 0) + 1
        if act in ("queued", "updated", "conflict"):
            # Aggregated activity on the hub comes from its own log — the
            # client's changelog is not pushed, so no duplicate entries.
            detail = f"pushed from {machine_name}"
            if user_name:
                detail += f" by {user_name}"
            if act == "conflict":
                detail += " (conflict — needs review)"
            knowledge.log_change("updated" if act == "updated" else "created",
                                 card["id"], machine_name, detail=detail,
                                 title=card.get("title", ""))
        results.append({"card_id": card["id"], "action": act})
    return {"ok": True, "counts": counts, "results": results}


@app.post("/api/hub/sync/pull")
async def hub_sync_pull(request: Request, payload: dict):
    """A machine pulls approved cards it is missing or stale on. The client
    sends {id: updated_ts} of what it has; the hub sends back approved vault
    cards newer than that. Pending inbox cards never leave the hub."""
    machine = _machine(request)
    if machine is None:
        return JSONResponse({"ok": False,
                             "error": "invalid or revoked sync token"},
                            status_code=401)
    local = payload.get("cards") if isinstance(payload.get("cards"), dict) else {}
    m = knowledge.load_manifest()
    out = []
    for cid, entry in (m.get("cards", {}) or {}).items():
        if (entry or {}).get("status") != "approved":
            continue
        card = knowledge.read_card(cid)
        if not card:
            continue
        try:
            hub_ts = float(card.get("updated_ts") or 0)
            local_ts = float(local.get(cid) or 0)
        except (TypeError, ValueError):
            hub_ts, local_ts = 0.0, 0.0
        if hub_ts > local_ts:
            out.append(card)
    return {"ok": True, "count": len(out), "cards": out}


def _err_text(resp) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            return str(data["error"])[:200]
    except Exception:
        pass
    return (resp.text or "")[:200]


_sync_lock = asyncio.Lock()
SYNC_AUTO_INTERVAL_SECONDS = 3600  # hourly background sync


def _sync_config():
    """(enabled, domain, token) as configured in Settings."""
    return (bool(db.get_setting("sync_enabled", False)),
            _effective_sync_domain(),
            str(db.get_setting("sync_token", "") or "").strip())


async def _perform_sync():
    """Push my approved cards to the hub, then pull the hub's approved set
    back. Shared by the manual 'Sync now' endpoint and the hourly auto-sync.
    Returns (payload, status_code)."""
    enabled, domain, token = _sync_config()
    if not enabled:
        return ({"ok": False,
                "error": "sync is OFF — enable it in Settings first"}, 400)
    if not domain or not token:
        return ({"ok": False,
                 "error": "sync needs a sync token — paste the one "
                          "your hub issued in Settings"}, 400)

    user_name = _current_user_name()
    m = knowledge.load_manifest()
    cards = []
    local_map = {}
    for cid, entry in (m.get("cards", {}) or {}).items():
        if (entry or {}).get("status") != "approved":
            continue
        card = knowledge.read_card(cid)
        if not card:
            continue
        cards.append(card)
        try:
            local_map[cid] = float(card.get("updated_ts") or 0)
        except (TypeError, ValueError):
            local_map[cid] = 0.0

    push_counts: dict = {}
    pulled_applied = 0
    pulled_skipped = 0
    errors: list = []
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            pr = await client.post(f"{domain}/api/hub/sync/push",
                                   headers={"X-Sync-Token": token},
                                   json={"user": user_name, "cards": cards})
            if pr.status_code != 200:
                errors.append(f"push failed ({pr.status_code}): {_err_text(pr)}")
            else:
                push_counts = (pr.json() or {}).get("counts", {}) or {}
            qr = await client.post(f"{domain}/api/hub/sync/pull",
                                   headers={"X-Sync-Token": token},
                                   json={"cards": local_map})
            if qr.status_code != 200:
                errors.append(f"pull failed ({qr.status_code}): {_err_text(qr)}")
            else:
                known = set(local_map)
                for card in (qr.json() or {}).get("cards", []) or []:
                    cid = str(card.get("id") or "").strip()
                    if not cid:
                        continue
                    try:
                        hub_ts = float(card.get("updated_ts") or 0)
                    except (TypeError, ValueError):
                        hub_ts = 0.0
                    if hub_ts and local_map.get(cid, 0.0) >= hub_ts:
                        pulled_skipped += 1      # my local copy is newer
                        continue
                    clean = knowledge.validate_card(card, existing_ids=known)
                    clean["id"] = cid
                    clean["status"] = "approved"
                    existed = cid in m.get("cards", {})
                    knowledge.save_card(clean)
                    knowledge.log_change("updated" if existed else "created",
                                         cid, "hub",
                                         detail="pulled from the hub",
                                         title=clean.get("title", ""))
                    pulled_applied += 1
    except httpx.HTTPError as e:
        errors.append(f"could not reach the hub at {domain}: {e}")

    state = hub.read_hub_state()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    state["last_sync"] = now
    if push_counts:
        state["last_push"] = now
    if pulled_applied:
        state["last_pull"] = now
    state["last_errors"] = errors[:3]
    hub.write_hub_state(state)

    if errors:
        return ({"ok": False, "error": "; ".join(errors),
                 "push": push_counts, "pulled": pulled_applied}, 400)
    return ({"ok": True, "push": push_counts, "pulled": pulled_applied,
             "skipped": pulled_skipped}, 200)


@app.post("/api/knowledge/sync")
async def knowledge_sync():
    """'Sync now': push my approved cards to the hub, then pull the
    hub's approved set back. An hourly background task runs the same
    sync automatically while the app is up. Needs sync_enabled + sync
    token in Settings. The hub address defaults to the built-in one and
    is editable in Settings."""
    async with _sync_lock:
        payload, status = await _perform_sync()
    return JSONResponse(payload, status_code=status)


async def _auto_sync_loop():
    """Hourly background sync — the same push/pull as 'Sync now', run
    automatically while sync is configured (enabled + token + hub
    address). First round ~1 minute after startup, then every hour.
    Skips a round if one is already running; errors are recorded in the
    hub sync state and never disturb the app."""
    await asyncio.sleep(60)
    while True:
        try:
            enabled, domain, token = _sync_config()
            if enabled and domain and token and not _sync_lock.locked():
                async with _sync_lock:
                    await _perform_sync()
        except Exception:
            pass  # auto-sync must never disturb the app
        await asyncio.sleep(SYNC_AUTO_INTERVAL_SECONDS)


# ---------------- activity feed ----------------

@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    await feed.register(ws)
    try:
        while True:
            # keep-alive; client messages are ignored
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        feed.unregister(ws)


# ---------------- MCP endpoint ----------------
# Mounted LAST so the root mount never shadows the routes above. The inner app
# serves Streamable HTTP at exactly /mcp (no redirect, no extra port or
# process — localhost-only via the app's own 127.0.0.1 binding).
app.mount("", mcp_server.mcp_app)


def main():
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()