"""Settings access layer (baseline `app/pipeline.py:163-246, 348-401,
478-488, 566-636`): the 16 settings-accessor staticmethods on `SettingsMixin`
plus the module-level prompt/thinking/decision helpers.

`thinking_directive` is re-exported by `app/pipeline.py` (server.py:34, used
1213, 1279, 2084); `_decision_questions_with_rep` is accessed as
`PL._decision_questions_with_rep` (tests/test_pipeline.py:864, 875).
"""
from .. import db
from ..prompt import (DEFAULT_SYSTEM_PROMPT, DEFAULT_THREAD_PROMPT,
                      DEFAULT_THRESHOLDS)
from .constants import (DEFAULT_POLL_INTERVAL, DEFAULT_DELAY_MINUTES,
                        DEFAULT_MAX_MESSAGES_PER_POLL,
                        DEFAULT_THREAD_SCAN_INTERVAL)


def _decision_questions(kind_setting: str, default: dict) -> dict:
    q = db.get_setting(kind_setting, default)
    return q if isinstance(q, dict) and q else default


def _decision_thresholds() -> dict:
    t = db.get_setting("decision_thresholds", DEFAULT_THRESHOLDS)
    return t if isinstance(t, dict) and t else DEFAULT_THRESHOLDS


# Driver-rep name: the rep whose mentions trigger an immediate alert. The name
# is configurable in Settings -> Prompt ("Driver Rep app name") and can be
# detected from the Slack token (api/settings.py). At every AI send site the
# configured name REPLACES the legacy hard-coded "Marwan" inside stored prompts
# that still carry it (user edits included — they are never overwritten) and is
# APPENDED at the end of the prompt, so the AI always knows who the driver rep
# is. The current defaults no longer hard-code any name — the mention rule is
# neutral (name variations or the role). Blank setting = prompts are sent
# exactly as saved.
def driver_rep_name() -> str:
    """Configured driver-rep app name; empty string when unset."""
    return str(db.get_setting("driver_rep_name", "") or "").strip()[:80]


def _driver_rep_swap(text: str) -> str:
    """Swap the legacy hard-coded rep name for the configured one. Kept for
    user edits that still carry the old name — the current defaults carry no
    name, so the swap is a no-op there."""
    name = driver_rep_name()
    return text.replace("Marwan", name) if name else text


def _driver_rep_note() -> str:
    """The name block appended at the end of the prompts sent to the AI.
    Deliberately LENIENT: a mention counts through any reasonable variation
    of the name (first name, nickname, different spelling) or through the
    role itself, so references the exact name would miss still trigger."""
    name = driver_rep_name()
    if not name:
        return ""
    return ("\n\nThe driver rep's name is: " + name + ". Any message "
            "mentioning this name — or a reasonable variation of it "
            "(first name, nickname, different spelling), or the role "
            "'driver rep' / 'driver representative' — is a driver-rep "
            "matter and must be alerted on immediately.")


def _decision_questions_with_rep(kind_setting: str, default: dict) -> dict:
    """Classification decision questions with the driver-rep name swapped in
    for the legacy hard-coded name; the name is also appended to the two
    questions that decide immediate alerts. Thread-re-check questions are not
    affected (they never mention the rep)."""
    q = _decision_questions(kind_setting, default)
    out = {}
    for k, v in q.items():
        if isinstance(v, dict) and isinstance(v.get("instructions"), str):
            v = dict(v)
            v["instructions"] = _driver_rep_swap(v["instructions"])
            if k in ("wait_10_minutes", "alert_now"):
                v["instructions"] += _driver_rep_note()
        out[k] = v
    return out


# Thinking effort: how deep the step-by-step reasoning goes at EVERY AI call
# site when the Thinking toggle is ON. 'low' keeps it quick, 'medium' (default)
# is balanced, 'high' is exhaustive (slower, most careful).
THINKING_EFFORTS = ("low", "medium", "high")
DEFAULT_THINKING_EFFORT = "medium"


def thinking_effort() -> str:
    """Configured effort level; unknown/missing values fall back to default."""
    e = str(db.get_setting("thinking_effort",
                           DEFAULT_THINKING_EFFORT) or "").strip().lower()
    return e if e in THINKING_EFFORTS else DEFAULT_THINKING_EFFORT


def thinking_directive(task: str, effort=None) -> str:
    """Step-by-step directive appended to an AI prompt when the Thinking
    toggle is ON. `task` says what to reason about; the effort level controls
    how deep the model is asked to think."""
    e = thinking_effort() if effort is None else str(effort or "").strip().lower()
    if e not in THINKING_EFFORTS:
        e = DEFAULT_THINKING_EFFORT
    if e == "low":
        return (f"\n\nThink briefly but in order, step by step: {task} "
                "Keep the reasoning short.")
    if e == "high":
        return (f"\n\nThink very carefully and exhaustively, step by step: {task} "
                "Explore every plausible interpretation, weigh alternatives and "
                "edge cases, and double-check the conclusion against the "
                "evidence before answering.")
    return f"\n\nThink carefully step by step: {task}"


class SettingsMixin:
    """All settings-backed accessors (baseline 348-401, 478-488, 566-636).

    Kept as staticmethods so class-level calls (`Pipeline.alert_post_enabled`,
    tests/test_pipeline.py:1020, 1027) and instance-level patches both work.
    """

    @staticmethod
    def slack_token() -> str:
        return db.get_setting("slack_token", "") or ""

    @staticmethod
    def provider_cfg() -> dict:
        active = db.get_setting("active_provider", "strata")
        providers = db.get_setting("providers", None)
        if providers and active in providers:
            cfg = dict(providers[active])
        else:
            from ..config import DEFAULT_PROVIDERS
            cfg = dict(DEFAULT_PROVIDERS.get(active, DEFAULT_PROVIDERS["strata"]))
        # Loading settings (concurrency etc.) overlay the provider config.
        loading = (db.get_setting("loading", {}) or {}).get(active) or {}
        if loading.get("concurrency") is not None:
            cfg["concurrency"] = loading["concurrency"]
        cfg["_provider_name"] = active
        return cfg

    @staticmethod
    def provider_fallback_enabled() -> bool:
        """Settings toggle: when ON, a failing provider in an automatic AI
        flow hands over to the next enabled provider (logged in the feed).
        Default OFF — only the selected provider is ever used."""
        return bool(db.get_setting("provider_fallback", False))

    @staticmethod
    def enabled_provider_chain() -> list[tuple[str, dict]]:
        """(name, cfg) for every ENABLED provider: the active one first, then
        the rest in settings order. Disabled providers are excluded. Loading
        settings (concurrency) are overlaid on each config, mirroring
        provider_cfg()."""
        providers = db.get_setting("providers", None)
        if not providers:
            from ..config import DEFAULT_PROVIDERS
            providers = DEFAULT_PROVIDERS
        active = db.get_setting("active_provider", "strata")
        names = [active] + [n for n in providers if n != active]
        loading = db.get_setting("loading", {}) or {}
        chain: list[tuple[str, dict]] = []
        for name in names:
            cfg = dict(providers.get(name) or {})
            if not cfg:
                from ..config import DEFAULT_PROVIDERS
                cfg = dict(DEFAULT_PROVIDERS.get(
                    name, DEFAULT_PROVIDERS["strata"]))
            load = loading.get(name) or {}
            if load.get("concurrency") is not None:
                cfg["concurrency"] = load["concurrency"]
            cfg["_provider_name"] = name
            if cfg.get("enabled", True) is not False:
                chain.append((name, cfg))
        return chain

    @staticmethod
    def system_prompt() -> str:
        """Stored classification prompt with the configured driver-rep name
        swapped in for the legacy hard-coded name and appended at the end."""
        return (_driver_rep_swap(db.get_setting(
            "system_prompt", DEFAULT_SYSTEM_PROMPT)) + _driver_rep_note())

    @staticmethod
    def thinking_enabled() -> bool:
        """Settings toggle: deeper step-by-step reasoning before classifying."""
        return bool(db.get_setting("thinking", True))

    @staticmethod
    def thread_prompt() -> str:
        # NOTE: no driver-rep swap/note here — thread questions never mention
        # the rep (baseline 203-204); the prompt is sent exactly as saved.
        return db.get_setting("thread_prompt", DEFAULT_THREAD_PROMPT)

    @staticmethod
    def poll_interval() -> int:
        """Seconds between Slack scans (editable in Settings; clamped 5-3600)."""
        try:
            return max(5, min(3600, int(db.get_setting(
                "poll_interval_seconds", DEFAULT_POLL_INTERVAL))))
        except (TypeError, ValueError):
            return DEFAULT_POLL_INTERVAL

    @staticmethod
    def thread_scan_enabled() -> bool:
        """Settings toggle: also scan thread replies for driver messages.
        Default ON — drivers sometimes post queries as thread replies."""
        return bool(db.get_setting("thread_scan_enabled", True))

    @staticmethod
    def polling_paused() -> bool:
        """Settings toggle: stop ALL background Slack work — channel scans,
        thread-reply scans and queued thread re-checks — until unchecked.
        The loops stay alive but idle, so unchecking resumes without a
        restart. Message cursors are untouched: anything posted while paused
        is picked up by the first scan after resuming, so nothing is lost."""
        return db.get_setting("polling_paused", False) is True

    @staticmethod
    def thread_scan_interval() -> int:
        """Seconds between thread-reply scans (editable in Settings;
        clamped 15-3600). Kept separate from the top-level poll interval so
        the extra conversations.replies calls stay within Slack rate limits."""
        try:
            return max(15, min(3600, int(db.get_setting(
                "thread_scan_interval_seconds", DEFAULT_THREAD_SCAN_INTERVAL))))
        except (TypeError, ValueError):
            return DEFAULT_THREAD_SCAN_INTERVAL

    @staticmethod
    def delay_minutes() -> int:
        """Wait window before the thread re-check (editable; clamped 1-240)."""
        try:
            return max(1, min(240, int(db.get_setting(
                "delay_minutes", DEFAULT_DELAY_MINUTES))))
        except (TypeError, ValueError):
            return DEFAULT_DELAY_MINUTES

    @staticmethod
    def max_messages_per_poll() -> int:
        """Max messages read per channel per scan (editable; clamped 1-200)."""
        try:
            return max(1, min(200, int(db.get_setting(
                "max_messages_per_poll", DEFAULT_MAX_MESSAGES_PER_POLL))))
        except (TypeError, ValueError):
            return DEFAULT_MAX_MESSAGES_PER_POLL

    @staticmethod
    def dry_run() -> bool:
        # Dry-run invariant: ON unless the setting is literally False
        # (missing/None/0 still dry-run) — nothing posts anywhere by default.
        return db.get_setting("dry_run", True) is not False

    @staticmethod
    def alert_post_enabled() -> bool:
        """Slack posting toggle for alerts (default ON). OFF = sound-only
        mode: alerts still fire locally — Alerts tab + sound alarm — but
        nothing is posted to the Slack alert channel."""
        return db.get_setting("alert_post_enabled", True) is not False

    @staticmethod
    def alert_channel() -> str:
        return db.get_setting("alert_channel", "") or ""
