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
from typing import Optional

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

from . import db
from .activity import feed
from . import ai_client
from . import knowledge
from .ai_client import AIError, chat, decisions, classification_from_answers
from .channel_names import extract_driver_name, is_driver_channel_name
from . import config
from .config import (DEFAULT_LOADING, DEFAULT_PROVIDERS, DATA_DIR, HOST, PORT,
                      STATIC_DIR)
from .pipeline import pipeline, thinking_directive
from .prompt import (DEFAULT_SYSTEM_PROMPT, DEFAULT_THREAD_PROMPT,
                     DEFAULT_RESPONSE_PROMPT, DEFAULT_DECISION_QUESTIONS,
                     DEFAULT_THREAD_DECISIONS, DEFAULT_THRESHOLDS,
                     LEGACY_THREAD_PROMPT, PREV_SYSTEM_PROMPT,
                     PREV_DECISION_QUESTIONS)
from . import slack_client
from .slack_client import SlackReadOnlyClient
from . import strata_launch
from . import updater

app = FastAPI(title="Driver Assistant")


def _migrate_thread_prompt():
    """The thread re-check prompt gained relaxed rules: ANY non-driver reply
    cancels the delayed alert, EXCEPT afterhours department holding statements
    ("not working right now, they'll fix it when they come") which still fire.
    Install the new default for installs still running the previous default —
    user edits are never overwritten."""
    if db.get_setting("thread_prompt") == LEGACY_THREAD_PROMPT:
        db.set_setting("thread_prompt", DEFAULT_THREAD_PROMPT)


def _migrate_classification_prompts():
    """The classification defaults gained lumper-fee rules: payment for getting
    the vehicle loaded/unloaded ("payment for unloading", lumper pay) is a
    MAINTENANCE matter with the 10-minute wait — not driver-rep payroll, never
    an immediate alert. Install the new defaults for installs still running the
    previous ones — user edits are never overwritten."""
    if db.get_setting("system_prompt") == PREV_SYSTEM_PROMPT:
        db.set_setting("system_prompt", DEFAULT_SYSTEM_PROMPT)
    if db.get_setting("decision_questions") == PREV_DECISION_QUESTIONS:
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


def _seed_defaults():
    """Seed defaults on first run (never overwrite user edits). Also used by
    the reset endpoint after the database file has been deleted and recreated."""
    _merge_default_providers()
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
    _seed_defaults()
    # Recreate feed bubbles for still-pending delayed alerts (queue is in
    # SQLite and survives restarts; the bubbles were in memory only).
    await pipeline.restore_queued_bubbles()
    # Finalize bubbles left spinning at 'classifying' by a previous run
    # (killed mid-processing, or older builds that never finalized 'log'
    # messages). Runs after queued seeding so queue items stay 'queued'.
    await pipeline.recover_stuck_bubbles()
    pipeline.start()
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


async def _update_startup_check():
    try:
        await asyncio.sleep(3)
        status = updater.check(force=False)
        if status.get("status") == "update":
            await feed.publish("update",
                              f"Update available — {status.get('behind', 0)} commit(s) behind. "
                              f"Open Settings → Updates to update now.", status)
    except Exception:
        pass  # updates must never disturb the app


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


# ---------------- pages ----------------

@app.get("/")
async def index():
    # no-store: after a self-update the browser must never serve a stale page.
    return FileResponse(os.path.join(STATIC_DIR, "index.html"),
                        headers={"Cache-Control": "no-store"})


@app.get("/vendor/cytoscape.min.js")
async def vendor_cytoscape():
    """The vendored graph library for the Knowledge tab's graph view. Fixed
    path only (no directory serving), cached hard — it never changes."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "cytoscape.min.js"),
                        headers={"Cache-Control": "public, max-age=86400"})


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
        "sync_domain": s.get("sync_domain", ""),
        "sync_enabled": bool(s.get("sync_enabled", False)),
        "alert_post_enabled": s.get("alert_post_enabled", True),
        "thinking": s.get("thinking", True),
        "thinking_effort": s.get("thinking_effort", "medium"),
        "alert_channel": s.get("alert_channel", ""),
        "alert_ack_required": s.get("alert_ack_required", True),
        "alert_sound_loop": s.get("alert_sound_loop", True),
        "poll_interval_seconds": s.get("poll_interval_seconds", 30),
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
    if "sync_domain" in payload:
        d = (payload["sync_domain"] or "").strip()
        if d and not re.match(r"^https?://", d, re.IGNORECASE):
            d = "https://" + d
        db.set_setting("sync_domain", d[:300])
    if "sync_enabled" in payload:
        db.set_setting("sync_enabled", bool(payload["sync_enabled"]))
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

@app.get("/api/update/status")
async def update_status():
    """Current version + whether an update is available (throttled git fetch)."""
    ver = updater.version_string()
    status = updater.check(force=False)
    return {"version": ver, "status": status}


@app.post("/api/update/check")
async def update_check():
    """Force a fresh check (ignores the throttle). Returns the same
    {version, status} envelope as GET /api/update/status so the UI's single
    parser handles both endpoints."""
    ver = updater.version_string()
    status = updater.check(force=True)
    if status.get("status") == "update":
        await feed.publish("update", status.get("message", "Update available"), status)
    elif status.get("status") == "diverged":
        await feed.publish("update", status.get("message", "Update blocked"), status)
    return {"version": ver, "status": status}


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
            answers = await decisions(cfg, state, questions, timeout=120)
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
        raw = await chat(cfg, sp, test_msg, timeout=45, out=out)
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
                           out=out)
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
    """Workspace URL from auth.test (cached) — used to locate the session
    page when capturing browser-session credentials."""
    token = pipeline.slack_token()
    if not token:
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    client = SlackReadOnlyClient(token)
    domain = await pipeline._workspace_domain(client)
    if not domain:
        return JSONResponse({"ok": False,
                            "error": "Could not determine workspace domain"},
                            status_code=400)
    return {"ok": True, "domain": domain}


@app.post("/api/channels/scan")
async def scan_channels():
    """Scan Slack for channels whose names begin with 5 digits."""
    token = pipeline.slack_token()
    if not token and not slack_client.get_session():
        return JSONResponse({"ok": False, "error": "No Slack token configured"},
                            status_code=400)
    try:
        client = SlackReadOnlyClient(token)
        found = await _bounded(_driver_channels(client))
        kept, skipped = _filter_non_members(found)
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
    only = payload.get("names")  # optional filter
    try:
        client = SlackReadOnlyClient(token)
        found = await _bounded(_driver_channels(client))
        kept, skipped = _filter_non_members(found)
        existing = {c["id"]: c for c in db.list_channels()}
        added = 0
        for c in kept:
            if only and c["name"] not in only:
                continue
            # Same treatment as the auto-import path: scanning on, driver name
            # parsed from the channel name; a manually configured driver name
            # is never overwritten.
            prev = existing.get(c["id"])
            driver = (prev or {}).get("driver") or extract_driver_name(c["name"])
            db.add_channel(c["id"], c["name"], auto_scan=1, driver=driver)
            added += 1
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


# ---------------- history / queue ----------------

@app.get("/api/decisions")
async def decisions(limit: int = 100):
    return db.recent_decisions(limit)


@app.get("/api/queue")
async def queue_status():
    items = db.pending_delayed()
    return [{"id": i["id"], "message_ts": i["message_ts"], "fire_at": i["fire_at"],
             "status": i["status"]} for i in items]


@app.post("/api/poll-now")
async def poll_now():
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
            raw = await chat(acfg, system, user_text, timeout=60, out=out)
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
    """Who changed what in the vault, newest first."""
    entries = knowledge.read_changelog(limit=max(1, min(limit, 500)))
    return {"ok": True, "count": len(entries), "entries": entries}


@app.get("/api/knowledge/cards")
async def knowledge_cards():
    """Manifest index — every card (id, title, category, tags, lessons, status)."""
    cards = knowledge.list_cards()
    return {"ok": True, "count": len(cards), "cards": cards}


@app.get("/api/knowledge/graph")
async def knowledge_graph():
    """Nodes + edges for the graph view, derived from manifest links only
    (never from HTML — the AI path keeps links as card ids)."""
    m = knowledge.load_manifest()
    cards = list(m.get("cards", {}).values())
    ids = {c.get("id", "") for c in cards}
    nodes = [{"id": c.get("id", ""), "title": c.get("title", ""),
              "category": c.get("category", "Other"),
              "tags": c.get("tags") or [], "status": c.get("status", "approved")}
             for c in cards]
    edges = []
    for c in cards:
        for t in c.get("links") or []:
            if t in ids and t != c.get("id"):
                edges.append({"source": c.get("id", ""), "target": t})
    return {"ok": True, "nodes": nodes, "edges": edges}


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
    return {"ok": True, "card": card,
            "html": knowledge.render_card_fragment(card, title_of)}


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

    Payload: {channel_id, channel_name?, ts, text, sender?, result?, notes?}

    The active chat provider writes the card as pure JSON; the server validates
    it and stores it. Decision models are refused with a clear error. Malformed
    JSON gets ONE repair retry; if that still fails, the raw text is kept as a
    minimal card — knowledge is never lost, and vault problems never touch the
    classification pipeline.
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

    m = knowledge.load_manifest()
    cats, tags = knowledge.vocabulary(m)
    card_id = knowledge.case_card_id(channel_name, channel_id, ts)
    existing = [c for cid, c in m.get("cards", {}).items() if cid != card_id]
    system, user = knowledge.build_review_prompt(
        channel_name, sender, text[:4000], result, notes, existing, cats, tags)

    # Provider hand-over mirrors reply suggestions: with fallback ON, a failing
    # provider hands over to the next enabled chat provider (logged in the feed).
    attempts = [cfg]
    if pipeline.provider_fallback_enabled():
        attempts = [c for _n, c in pipeline.enabled_provider_chain()
                    if c.get("kind") != "decision"] or [cfg]

    raw = ""
    out: dict = {}
    for i, acfg in enumerate(attempts):
        out.clear()
        try:
            raw = await chat(acfg, system, user, timeout=60, out=out)
            break
        except AIError as e:
            if i + 1 < len(attempts):
                await feed.publish(
                    "error",
                    f"{acfg.get('label') or '?'} failed ({e}) — trying the "
                    f"next chat provider for knowledge review")
            else:
                await feed.publish("error", f"Knowledge review failed: {e}")
                return JSONResponse({"ok": False, "error": str(e)},
                                    status_code=400)

    obj, err = knowledge.parse_ai_json(raw)
    if obj is None:
        # One repair retry, then keep the raw text instead of losing it.
        try:
            raw2 = await chat(attempts[0],
                              system + "\n\n" + knowledge.REPAIR_PROMPT,
                              user, timeout=60)
            obj, err = knowledge.parse_ai_json(raw2)
        except AIError:
            obj, err = None, "repair attempt failed"
    uname = _current_user_name()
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
    """Create a knowledge card from user-provided description (no message needed).

    Payload: {text}

    The active chat provider writes the card as pure JSON; the server validates
    it and stores it. Decision models are refused with a clear error.
    """
    text = str(payload.get("text") or "").strip()
    if not text:
        return JSONResponse({"ok": False, "error": "description is required"},
                            status_code=400)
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
        try:
            raw = await chat(acfg, system, user, timeout=60, out=out)
            break
        except AIError as e:
            if i + 1 < len(attempts):
                await feed.publish(
                    "error",
                    f"{acfg.get('label') or '?'} failed ({e}) — trying the "
                    f"next chat provider for manual knowledge creation")
            else:
                await feed.publish("error", f"Manual knowledge creation failed: {e}")
                return JSONResponse({"ok": False, "error": str(e)},
                                    status_code=400)

    obj, err = knowledge.parse_ai_json(raw)
    if obj is None:
        # One repair retry, then keep the raw text instead of losing it.
        try:
            raw2 = await chat(attempts[0],
                              system + "\n\n" + knowledge.REPAIR_PROMPT,
                              user, timeout=60)
            obj, err = knowledge.parse_ai_json(raw2)
        except AIError:
            obj, err = None, "repair attempt failed"
    uname = _current_user_name()
    if obj is None:
        card = knowledge.fallback_card(text, "", "manual", "manual", "")
        card["created_by"] = uname
        card["updated_by"] = uname
        knowledge.save_card(card)
        knowledge.log_change("created", card.get("id", ""), uname,
                             detail="written manually (raw text)",
                             title=card.get("title", ""))
        preview = (card.get("title") or "")[:60]
        await feed.publish("knowledge", f"Manual knowledge saved (raw text): {preview}")
        return {"ok": True, "card": card, "raw_fallback": True,
                "warning": "The model's reply wasn't valid JSON — the raw "
                           "description was saved as the card instead."}

    # Server-owned fields; deterministic id for manual cards.
    card_id = f"manual--{uuid.uuid4().hex[:12]}"
    obj["channel"] = "manual"
    obj["user_notes"] = ""
    obj["status"] = "approved"
    obj["created_by"] = uname
    obj["updated_by"] = uname
    card = knowledge.validate_card(obj, existing_ids={c.get("id", "")
                                                      for c in existing})
    card["id"] = card_id
    card["type"] = "case"
    knowledge.save_card(card)
    knowledge.log_change("created", card_id, uname,
                         detail="written manually", title=card.get("title", ""))
    await feed.publish("knowledge",
                       f"Manual knowledge saved: {card.get('title') or card_id}")
    return {"ok": True, "card": card}


@app.post("/api/knowledge/cards/{card_id}/update")
async def knowledge_card_update(card_id: str, payload: dict):
    """Update an existing knowledge card with new information.

    Payload: {notes}

    The active chat provider updates the card as pure JSON; the server validates
    it and stores it. Decision models are refused with a clear error.
    """
    notes = str(payload.get("notes") or "").strip()
    if not notes:
        return JSONResponse({"ok": False, "error": "notes are required"},
                            status_code=400)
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
        try:
            raw = await chat(acfg, system, user, timeout=60, out=out)
            break
        except AIError as e:
            if i + 1 < len(attempts):
                await feed.publish(
                    "error",
                    f"{acfg.get('label') or '?'} failed ({e}) — trying the "
                    f"next chat provider for knowledge update")
            else:
                await feed.publish("error", f"Knowledge update failed: {e}")
                return JSONResponse({"ok": False, "error": str(e)},
                                    status_code=400)

    obj, err = knowledge.parse_ai_json(raw)
    if obj is None:
        # One repair retry, then fail cleanly (don't overwrite with garbage).
        try:
            raw2 = await chat(attempts[0],
                              system + "\n\n" + knowledge.REPAIR_PROMPT,
                              user, timeout=60)
            obj, err = knowledge.parse_ai_json(raw2)
        except AIError:
            obj, err = None, "repair attempt failed"
    if obj is None:
        return JSONResponse({"ok": False,
                             "error": "The model's reply wasn't valid JSON — "
                                      "the card was not updated."},
                            status_code=400)

    # Preserve server-owned fields; update content fields only.
    uname = _current_user_name()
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
                         title=card.get("title", ""))
    await feed.publish("knowledge",
                       f"Knowledge updated: {card.get('title') or card_id}")
    return {"ok": True, "card": card}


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


def main():
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()