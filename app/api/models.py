"""Model listing + LM Studio model-load routes (baseline
`app/server.py:977–1095`).

GET /api/models lists the active (or named) provider's models over HTTP;
POST /api/models/load-model drives LM Studio's REST load endpoint with the
per-provider loading settings and reports the loaded model `type` ('decision'
= usable for /v1/systemone). External modules per 01-server.md §7.1: `db`,
`config` (DEFAULT_PROVIDERS), `feed`, `httpx`.
"""
from typing import Optional

import httpx
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db
from ..activity import feed
from ..config import DEFAULT_PROVIDERS

router = APIRouter()


# ---------------- model listing (strata / LM Studio / any OpenAI-compatible) --------

@router.get("/api/models")
async def list_models(provider: Optional[str] = None):
    name = provider or db.get_setting("active_provider", "strata")
    providers = db.get_setting("providers", {}) or {}
    cfg = providers.get(name) or DEFAULT_PROVIDERS.get(name, {})
    base = (cfg.get("base_url") or "").rstrip("/")
    if not base:
        return JSONResponse({"ok": False, "error": "provider has no base_url"}, status_code=400)
    if not cfg.get("api_key") and base.startswith("https://"):
        # Cloud provider with no key pasted yet — listing without an Authorization
        # header fails with a confusing provider-side error; say what to do instead.
        label = cfg.get("label") or name
        return JSONResponse({"ok": False,
                             "error": (f"{label} has no API key — paste it in "
                                       "Settings (this provider's card), then "
                                       "press Load models again.")},
                            status_code=400)
    if "api.cloudflare.com" in base:
        # Workers AI's OpenAI-compatible surface has NO GET /models — the
        # account-aware catalog lives at /ai/models/search (different envelope).
        # Query it directly and map items to @cf/... chat model IDs.
        return await _list_cloudflare_models(name, cfg)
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


# ---------------- Cloudflare Workers AI model listing (account catalog) ----------------

def _cf_account_root(base_url: str) -> str:
    """https://api.cloudflare.com/client/v4/accounts/{id}/ai/v1 -> .../accounts/{id}."""
    root = (base_url or "").rstrip("/")
    if root.endswith("/ai/v1"):
        root = root[: -len("/ai/v1")]
    return root


async def _list_cloudflare_models(name: str, cfg: dict):
    """List Workers AI text-generation models via the account catalog endpoint
    GET /accounts/{id}/ai/models/search (Workers AI has no OpenAI-style
    /models). Item shape varies between Cloudflare releases, so accept
    {result:[...]} / {data:[...]} and pull the identifier from id/name/model;
    bare names are prefixed with @cf/ (optionally @cf/{author}/{name})."""
    root = _cf_account_root(cfg.get("base_url") or "")
    if "YOUR_ACCOUNT_ID" in root:
        return JSONResponse({"ok": False,
                             "error": ("Cloudflare provider still has the YOUR_ACCOUNT_ID "
                                       "placeholder — replace it in the base URL with your "
                                       "account ID (Dashboard → Workers & Pages → Account ID), "
                                       "paste your API token, then press Load models again.")},
                            status_code=400)
    if not cfg.get("api_key"):
        return JSONResponse({"ok": False,
                             "error": "Cloudflare Workers AI has no API token — paste it in "
                                      "this provider's card, then press Load models again."},
                            status_code=400)
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(f"{root}/ai/models/search",
                            params={"task": "Text Generation", "per_page": 100,
                                    "hide_experimental": "true"},
                            headers={"Authorization": f"Bearer {cfg['api_key']}"})
    except Exception as e:
        return JSONResponse({"ok": False,
                             "error": f"Cloudflare unreachable: {e}"}, status_code=400)
    if r.status_code != 200:
        try:
            err = r.json()
            msg = (err.get("messages") or err.get("error") or r.text[:200])
            if isinstance(msg, list):
                msg = msg[0] if msg else r.text[:200]
        except Exception:
            msg = r.text[:200]
        return JSONResponse({"ok": False,
                             "error": f"HTTP {r.status_code}: {msg}"}, status_code=400)
    data = r.json()
    items = data.get("result") or data.get("data") or []
    models = []
    for it in items:
        if isinstance(it, str):
            ident = it
        elif isinstance(it, dict):
            ident = it.get("id") or it.get("name") or it.get("model") or ""
            if ident and not str(ident).startswith("@"):
                author = it.get("author") or ""
                ident = f"@cf/{author}/{ident}" if author else f"@cf/{ident}"
        else:
            continue
        if ident:
            models.append(str(ident))
    if not models:
        return JSONResponse({"ok": False,
                             "error": ("Cloudflare returned no text-generation models — "
                                       "use the 'Free list' button or type a model manually "
                                       "(e.g. @cf/openai/gpt-oss-120b).")},
                            status_code=400)
    return {"ok": True, "provider": name, "models": sorted(models),
            "current": cfg.get("model", "")}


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


@router.post("/api/models/load-model")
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
