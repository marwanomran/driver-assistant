"""Application configuration — everything is configurable at runtime via the UI.

Nothing is hardcoded: tokens, models, channels, prompts are all stored in the
SQLite settings table and editable in the web UI. Tokens are NEVER written to
disk in plaintext in the repository — they live in the local SQLite database
only (git-ignored).
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _documents_dir() -> str:
    """The user's real Documents folder, honouring redirections (e.g. OneDrive).

    Reads the per-user shell folder registry value; falls back to ~/Documents.
    """
    if os.name == "nt":
        try:
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
            try:
                value, _ = winreg.QueryValueEx(key, "Personal")
            finally:
                winreg.CloseKey(key)
            value = os.path.expandvars(str(value))
            if value:
                return value
        except OSError:
            pass
    return os.path.join(os.path.expanduser("~"), "Documents")


# Mutable data (SQLite DB, uploaded alert sounds) lives OUTSIDE the app folder
# so copying/overwriting app files never touches user settings. Both source and
# frozen runs use <Documents>\DriverAssistant; a DA_DATA_DIR env var overrides
# it (used by tests / unusual installs). The live DB (real Slack token) is
# never bundled — a fresh install starts with an empty DB and dry-run ON.
# Old locations (app/data for source runs, %LOCALAPPDATA% for frozen builds)
# are migrated once on first start — see app/db.py:migrate_legacy_data().
DATA_DIR = os.environ.get("DA_DATA_DIR") or os.path.join(
    _documents_dir(), "DriverAssistant")
DB_PATH = os.path.join(DATA_DIR, "app.db")
# Captured before any test/code override of DB_PATH; db.py compares against it
# to decide whether a legacy-data migration is allowed.
DEFAULT_DB_PATH = DB_PATH

# Static assets (index.html) and bundled data files (default alert sound):
# under app/ in both modes — in a frozen build that means inside sys._MEIPASS
# via --add-data "app/static;app/static" and --add-data "app/assets;app/assets".
if getattr(sys, "frozen", False):
    BUNDLE_DIR = getattr(sys, "_MEIPASS",
                         os.path.dirname(os.path.abspath(sys.executable)))
else:
    BUNDLE_DIR = os.path.dirname(BASE_DIR)
STATIC_DIR = os.path.join(BUNDLE_DIR, "app", "static")
ASSETS_DIR = os.path.join(BUNDLE_DIR, "app", "assets")

HOST = os.environ.get("DA_HOST", "127.0.0.1")
PORT = int(os.environ.get("DA_PORT", "8322"))

# Default knowledge hub address (public sync endpoint on the home server).
# Used whenever no custom hub is configured; every client can override it in
# Settings -> Knowledge Vault & sync (sync_domain).
DEFAULT_SYNC_DOMAIN = "https://knowledge.homelab.sarl"

# Default LLM routes (editable in UI). Local ones are live-verified on this
# machine; cloud ones need an API key pasted in Settings before they work.
DEFAULT_PROVIDERS = {
    "strata": {
        "label": "Strata (local)",
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key": "strata-local",
        "model": "qwen4-35b-a3b-gsq-rco-iq3_xxs",
    },
    "lmstudio": {
        "label": "LM Studio (local)",
        "base_url": "http://192.168.56.1:1234/v1",
        "api_key": "lmstudio",
        "model": "",
        "hint": "Standard OpenAI-compatible REST API for ANY local model — press "
                "Load models to list what your LM Studio server serves and pick "
                "one, or type a model name. Decision models (System One "
                "probabilities) go through the OpenJev provider instead.",
    },
    "openjev": {
        "label": "OpenJev (Jev decision model)",
        "kind": "decision",
        "base_url": "http://192.168.56.1:1234/v1",
        "api_key": "lmstudio",
        "model": "openjev",
        "hint": "Decision-model route (TypeSafe System One, /v1/systemone). Load a "
                "DECISION model in LM Studio first (openjev, kev, clef, ...) — a "
                "chat model returns HTTP 501 here. Classification becomes typed "
                "questions with probability thresholds instead of free text. "
                "Use the Load model button under Model loading to load it.",
    },
    "deepseek": {
        "label": "DeepSeek (cloud)",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "deepseek-chat",
        "hint": "Paste an API key from platform.deepseek.com. "
                "deepseek-chat = latest chat model; deepseek-reasoner for deep reasoning. "
                "Very cheap per-message — fine for continuous triage.",
    },
    "kimi": {
        "label": "Kimi / Moonshot (cloud)",
        "base_url": "https://api.moonshot.ai/v1",
        "api_key": "",
        "model": "kimi-k3.1-pro-highspeed",
        "hint": "Paste an API key from platform.kimi.ai (international) or "
                "platform.moonshot.cn (China). Use Load models to pick the current "
                "model — older names like kimi-k2-turbo-preview are deprecated.",
    },
    "qwen": {
        "label": "Qwen / Alibaba DashScope (cloud)",
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "api_key": "",
        "model": "qwen-plus",
        "hint": "Paste an API key from Alibaba Cloud Model Studio "
                "(dashscope.console.aliyun.com). China region: change the base URL to "
                "https://dashscope.aliyuncs.com/compatible-mode/v1. qwen-max is stronger, "
                "qwen-turbo is cheaper.",
    },
    "claude": {
        "label": "Claude / Anthropic (cloud)",
        "base_url": "https://api.anthropic.com/v1",
        "api_key": "",
        "model": "claude-sonnet-4-5",
        "hint": "Paste an API key from console.anthropic.com (starts with sk-ant-). "
                "Uses Anthropic's OpenAI-compatible endpoint. Press Load models to pick "
                "the current model, or type one manually (e.g. claude-sonnet-4-5, "
                "claude-opus-4-5, claude-haiku-4-5). Haiku = cheapest/fastest for "
                "continuous triage, Sonnet = balanced default, Opus = strongest. "
                "Chat provider only — decision-model features (OpenJev) do not apply.",
    },
    "google": {
        "label": "Google AI Studio / Gemini (cloud)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_key": "",
        "model": "gemini-3.5-flash-lite",
        "hint": "Paste an API key from aistudio.google.com (Get API key; free "
                "tier available). Default gemini-3.5-flash-lite is the fast/cheap "
                "model — the 2.5 generation is retired for new keys. Press Load "
                "models for stronger ones; a 503 'high demand' means retry.",
    },
    "groq": {
        "label": "Groq (cloud)",
        "base_url": "https://api.groq.com/openai/v1",
        "api_key": "",
        "model": "openai/gpt-oss-120b",
        "hint": "Paste an API key from console.groq.com (free tier available). "
                "Fully OpenAI-compatible. Free chat models (Dec 2026): "
                "openai/gpt-oss-120b, openai/gpt-oss-20b, qwen/qwen3.8-27b — "
                "the old llama-3.3-70b-versatile is retired on free keys. "
                "Press Load models to list everything your key serves.",
    },
    "cloudflare": {
        "label": "Cloudflare Workers AI (cloud)",
        "base_url": "https://api.cloudflare.com/client/v4/accounts/YOUR_ACCOUNT_ID/ai/v1",
        "api_key": "",
        "model": "@cf/openai/gpt-oss-120b",
        "hint": "Paste an API token from dash.cloudflare.com and replace "
                "YOUR_ACCOUNT_ID in the base URL with your account ID "
                "(Dashboard → Workers & Pages → Account ID). Free daily quota "
                "on most text models. Model IDs look like @cf/... — press Free "
                "list for verified picks or type one manually; Cloudflare has "
                "no OpenAI-style /models endpoint, so Load models queries its "
                "account catalog instead.",
    },
}

# Per-provider loading settings (editable in Settings UI, SQLite key 'loading').
#   concurrency      — how many AI requests may hit a loaded model at once.
#                      Defaults to 1: decision/llama.cpp models serve best when
#                      requests are serialized (one prompt evaluated at a time).
#   LM Studio load   — passed to POST /api/v1/models/load when you click
#                      "Load model" (only meaningful for LM Studio servers).
DEFAULT_LOADING = {
    "openjev": {
        "concurrency": 1,
    },
    "lmstudio": {
        "concurrency": 1,
        "context_length": 4096,
        "eval_batch_size": 512,
        "flash_attention": True,
        "num_experts": -1,                    # -1 = auto (all experts)
        "offload_kv_cache_to_gpu": False,
        "echo_load_config": True,
    },
}

# Slack: READ-ONLY. The app never posts to Slack until go-live is approved.
DEFAULT_SLACK_SCOPES_NOTE = "Read-only token usage: conversations.history only."

# Seed watch list: the channel the live n8n workflow listens on. Editable/removable
# in the UI; use the 5-digit scan to add driver channels.
DEFAULT_CHANNELS = [
    {"id": "C0BJL9CRQUB", "name": "n8n trigger channel (seed)"},
]

os.makedirs(DATA_DIR, exist_ok=True)