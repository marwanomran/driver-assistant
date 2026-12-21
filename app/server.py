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

# ---- facade re-exports ----------------------------------------------------
# 03-TARGET-STRUCTURE.md §4 rule 6 / 04-SPLIT-PLAYBOOK.md Phase 4 item 3:
# every moved route handler and shared helper stays importable at THIS
# module level — the SAME objects, not copies — so the test patch and
# direct-call surfaces keep working (`server.app`, `server.chat`,
# `server.feed.publish`, `server._scan_driver_channels`,
# `asyncio.run(server.get_settings())`, `server._seed_defaults()` …;
# 01-server.md §7.3:377-398). The verbatim import block above stays
# untouched for the same reason: sibling code and tests may monkeypatch
# these names on `app.server`.
from .api.pages import (index, graph_page, vendor_force_graph,
                        vendor_three_module, vendor_three_core,
                        vendor_three_setup)
from .api.ws import ws_endpoint
from .api.settings import (get_settings, update_settings, reset_to_defaults,
                           detect_driver_rep_name, _detect_driver_rep_name,
                           _clamp_int, _clamp_float, _mask,
                           _loading_with_defaults, _validate_questions,
                           _effective_sync_domain, _migrate_thread_prompt,
                           _migrate_classification_prompts,
                           _merge_default_providers, _migrate_lmstudio_provider,
                           _seed_defaults)
from .api.graph_settings import (get_graph_settings, update_graph_settings,
                                 _validate_graph_settings)
from .api.updates import update_status, update_check, update_apply
from .api.sound import (get_sound, upload_sound, delete_sound,
                        DEFAULT_SOUND_PATH, _sound_path)
from .api.models import list_models, load_model
from .api.strata import strata_status, strata_action, _strata_model_hint
from .api.ai_tests import test_alert, test_ai, chat_test
from .api.channels import (list_channels, add_channel, update_channel,
                           del_channel, import_channels, auto_add_channels,
                           get_imported_channels, list_all_channels,
                           get_slack_session, save_slack_session,
                           delete_slack_session, slack_workspace,
                           scan_channels, scan_apply, test_slack,
                           _auto_add_channels, _driver_channels,
                           _scan_cooldown_wait, _scan_driver_channels,
                           _auto_add_driver_channels,
                           SCAN_MIN_INTERVAL_SECS, _STARTUP_SCAN_DELAY_SECS)
from .api.spotter import spotter_status, spotter_login
from .api.health import _check_token_health, _token_health_loop
from .api.history import list_decisions, get_metrics, queue_status, poll_now
from .api.alerts import (alerts, ack_alert, clear_alerts, suggest_responses,
                         send_reply)
from .api.knowledge import (knowledge_changelog,
                            knowledge_changelog_response, knowledge_cards,
                            knowledge_graph, knowledge_card_get,
                            knowledge_card_page, knowledge_card_save,
                            knowledge_card_delete, knowledge_review,
                            knowledge_manual, ask_chat, knowledge_card_update,
                            _current_user_name)
from .api.hub import (hub_status, hub_setup, hub_login, hub_logout, hub_users,
                      hub_user_create, hub_user_delete, hub_machines,
                      hub_machine_create, hub_machine_revoke, hub_inbox,
                      hub_inbox_diff, hub_inbox_approve,
                      hub_inbox_approve_all, hub_inbox_reject, hub_activity,
                      hub_duplicates, hub_sanitize_preview,
                      hub_sanitize_apply)
from .api.sync import (hub_sync_push, hub_sync_pull, knowledge_sync,
                       _sync_lock, SYNC_AUTO_INTERVAL_SECONDS,
                       _auto_sync_loop)

# MCP session manager task group — entered in startup, exited in shutdown.
# The mounted sub-app's own lifespan never runs under Starlette, so the parent
# app owns it (see the mount in create_app below). Keep it module-global:
# tests may inspect it (server-core.md:28).
_mcp_stack: Optional[AsyncExitStack] = None


async def _startup():
    # Registered by create_app() via app.on_event("startup") — the deprecated
    # on_event API is intentional (01-server.md §7.2:371; a modern lifespan=
    # would change ordering semantics around the MCP stack).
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
    # Background tasks (Check Tolls) die with the process — closing the app
    # window kills the server mid-task. Mark every still-running row
    # interrupted so the UI never shows a phantom task.
    db.recover_interrupted()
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
    # One-time convenience: fill the driver-rep name from the Slack token
    # when it is still blank (never overwrites a manual edit; silent on any
    # failure — retried on the next start).
    asyncio.create_task(_autofill_driver_rep_name())
    # Automatic driver-channel scan on start: skips silently when no token is
    # configured or a scan (manual or automatic) ran within the last 30
    # minutes; otherwise it scans and auto-adds every 5-digit channel found.
    asyncio.create_task(_auto_scan_at_startup())
    # Keep the MCP session manager's task group alive for the app's lifetime
    # (the mounted sub-app's own lifespan never runs under Starlette).
    global _mcp_stack
    _mcp_stack = AsyncExitStack()
    await _mcp_stack.enter_async_context(mcp_server.server.session_manager.run())


async def _autofill_driver_rep_name():
    """One-time convenience at startup: when no driver-rep name is
    configured and a Slack token is stored, detect the token owner's name
    (auth.test -> users.info) and fill the setting in. Only runs while the
    setting is blank — a manual edit is never overwritten; silent on any
    failure, best-effort (retried on the next start)."""
    try:
        if str(db.get_setting("driver_rep_name", "") or "").strip():
            return
        name = await _detect_driver_rep_name()
        if not name:
            return
        # Re-check AFTER the detection await: a manual Save during the
        # detection window must not be overwritten. set_setting is sync, so
        # no other coroutine can interleave between this check and the write.
        if str(db.get_setting("driver_rep_name", "") or "").strip():
            return
        db.set_setting("driver_rep_name", name)
        await feed.publish(
            "settings",
            f"Driver-rep name detected from Slack: {name} — correct it in "
            "Settings → Prompt if it is not the right person")
    except Exception:
        pass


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


async def _shutdown():
    # Registered by create_app() via app.on_event("shutdown"). Background
    # tasks started in _startup are NOT cancelled here; only the pipeline and
    # the MCP task group are torn down.
    await pipeline.stop()
    if _mcp_stack is not None:
        await _mcp_stack.aclose()


def create_app() -> FastAPI:
    """Build the FastAPI app: lifecycle hooks, all 18 API routers, and the
    MCP sub-app mount LAST (01-server.md §7.2:369-373). A root mount
    registered early would shadow every route below it (§6.2:329; R-MOUNT).
    The api modules are imported locally so their names do not shadow the
    app-level modules imported at the top (hub, knowledge, spotter)."""
    from .api import (ai_tests, alerts, channels, graph_settings, health,
                      history, hub, knowledge, models, pages, settings,
                      sound, spotter, strata, sync, tolls, updates, ws)

    app = FastAPI(title="Driver Assistant")

    # Deprecated on_event API is intentional: _startup/_shutdown stay
    # module-level functions (tests may patch them), and a modern lifespan=
    # would change ordering semantics around the MCP stack (§7.2:371).
    app.on_event("startup")(_startup)
    app.on_event("shutdown")(_shutdown)

    app.include_router(pages.router)
    app.include_router(settings.router)
    app.include_router(graph_settings.router)
    app.include_router(updates.router)
    app.include_router(sound.router)
    app.include_router(models.router)
    app.include_router(strata.router)
    app.include_router(ai_tests.router)
    app.include_router(channels.router)
    app.include_router(spotter.router)
    app.include_router(health.router)
    app.include_router(history.router)
    app.include_router(alerts.router)
    app.include_router(knowledge.router)
    app.include_router(hub.router)
    app.include_router(sync.router)
    app.include_router(tolls.router)
    app.include_router(ws.router)

    # MCP endpoint — mounted LAST so the root mount never shadows the routes
    # above. The inner app serves Streamable HTTP at exactly /mcp (no
    # redirect, no extra port or process — localhost-only via the app's own
    # 127.0.0.1 binding). Its session-manager lifespan is owned by
    # _startup/_shutdown (_mcp_stack enter/close pairing).
    app.mount("", mcp_server.mcp_app)
    return app


# Module-level app — the 5 ASGITransport test files import `server.app`
# (01-server.md §6.1:328; 03-TARGET-STRUCTURE.md §4 rule 6).
app = create_app()


def main():
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()