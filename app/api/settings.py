"""Settings routes + shared seeding/migration helpers (baseline
`app/server.py:57–165, 403–835`).

GET/POST /api/settings and POST /api/reset, plus POST
/api/settings/detect-driver-rep-name (resolves the Slack token owner's name —
returned, never saved), plus the helpers that server-core imports and
re-exports (never redefines): `_clamp_int`, `_clamp_float`, `_mask`,
`_loading_with_defaults`, `_validate_questions`, `_effective_sync_domain`,
`_seed_defaults` and the four migrators (`_merge_default_providers`,
`_migrate_lmstudio_provider`, `_migrate_thread_prompt`,
`_migrate_classification_prompts`). Defined HERE per the 01-server.md §7.1
fallback; `_sound_path`/`DEFAULT_SOUND_PATH` live in `.sound` and are imported
from there. External modules per 01-server.md §7.1: `db`, `config`, `prompt`,
`hub_host`, `feed`; `pipeline` is imported lazily inside `reset_to_defaults`
per the task directive; the Slack client is imported lazily inside
`_detect_driver_rep_name`.
"""
import os
import re

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db, hub_host
from ..activity import feed
from ..config import DEFAULT_LOADING, DEFAULT_PROVIDERS, DEFAULT_SYNC_DOMAIN
from ..prompt import (DEFAULT_SYSTEM_PROMPT, DEFAULT_THREAD_PROMPT,
                      DEFAULT_RESPONSE_PROMPT, DEFAULT_DECISION_QUESTIONS,
                      DEFAULT_THREAD_DECISIONS, DEFAULT_THRESHOLDS,
                      LEGACY_THREAD_PROMPT, PREV_THREAD_PROMPT,
                      PREV_THREAD_DECISIONS, PREV_SYSTEM_PROMPT,
                      PREV_DECISION_QUESTIONS, LUMPER_SYSTEM_PROMPT,
                      LUMPER_DECISION_QUESTIONS, MARWAN_SYSTEM_PROMPT,
                      MARWAN_DECISION_QUESTIONS)
from .sound import DEFAULT_SOUND_PATH, _sound_path

router = APIRouter()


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
    from ..ai_client import VALID_QUESTION_TYPES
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
    or not a manager is tagged or mentioned. Later generation: the hard-coded
    "Marwan" mention rule became neutral (name variations or the role), so no
    fresh install shows a stranger's name in the prompt. Install the new
    defaults for installs still running the previous ones — user edits are
    never overwritten."""
    if db.get_setting("system_prompt") in (PREV_SYSTEM_PROMPT,
                                           LUMPER_SYSTEM_PROMPT,
                                           MARWAN_SYSTEM_PROMPT):
        db.set_setting("system_prompt", DEFAULT_SYSTEM_PROMPT)
    if db.get_setting("decision_questions") in (PREV_DECISION_QUESTIONS,
                                                LUMPER_DECISION_QUESTIONS,
                                                MARWAN_DECISION_QUESTIONS):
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
        from ..config import DEFAULT_CHANNELS
        for ch in DEFAULT_CHANNELS:
            db.add_channel(ch["id"], ch["name"])


@router.get("/api/settings")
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


@router.post("/api/settings")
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


async def _detect_driver_rep_name() -> str:
    """The Slack token owner's real name via auth.test -> users.info.
    Returns "" when there is no token, the token is a BOT token (its identity
    is the app, not a person), the lookup fails (missing users:read without a
    usable session, rate limits, …) or the profile carries no name. Never
    raises — detection must not disturb the app."""
    token = str(db.get_setting("slack_token", "") or "").strip()
    if not token:
        return ""
    try:
        from ..slack_client import SlackReadOnlyClient  # lazy at call time
        cli = SlackReadOnlyClient(token)
        auth = await cli.auth_test()
        if not auth.get("ok") or auth.get("bot_id"):
            return ""
        user_id = str(auth.get("user") or auth.get("user_id") or "").strip()
        if not user_id:
            return ""
        info = await cli.user_info(user_id)
        user = info.get("user") or {}
        profile = user.get("profile") or {}
        name = (profile.get("real_name") or profile.get("display_name")
                or str(user.get("real_name") or "")).strip()
        return name[:80]
    except Exception:
        return ""


@router.post("/api/settings/detect-driver-rep-name")
async def detect_driver_rep_name():
    """Resolve the Slack token owner's name (auth.test -> users.info) and
    return it WITHOUT saving — the UI fills the field and the user saves it.
    Never touches the stored setting, so a manual edit is never overwritten
    here. 400 when no personal name could be resolved (no token, bot token,
    missing users:read without a session, lookup failure)."""
    name = await _detect_driver_rep_name()
    if not name:
        return JSONResponse(
            {"ok": False,
             "error": "No name detected — the stored Slack token must be a "
                      "personal (xoxp) token with users:read, or a captured "
                      "browser session. You can still type the name manually."},
            status_code=400)
    return {"ok": True, "name": name}


@router.post("/api/reset")
async def reset_to_defaults():
    """Delete the settings database and recreate it with factory defaults.

    The app keeps running: background tasks are stopped, the DB file is
    removed, defaults are re-seeded, and the tasks are restarted. The UI
    reloads afterwards to pick up the fresh state."""
    from ..pipeline import pipeline  # lazy at call time per task directive
    await pipeline.stop()
    db.reset_database()
    _seed_defaults()
    await feed.clear_persisted()
    pipeline.start()
    await feed.publish("reset", "All settings reset to defaults — database recreated")
    return {"ok": True}
