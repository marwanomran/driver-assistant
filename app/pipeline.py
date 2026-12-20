"""Pipeline worker.

Cycle:
  1. Poll each configured channel (READ-ONLY) for messages newer than last seen ts.
  1b. Thread scan: conversations.history only returns TOP-LEVEL messages, so
      driver messages posted as thread replies would be invisible. A separate
      scan fetches each channel's recent active threads (conversations.replies)
      and processes any new [Driver Name] replies through the same pipeline.
  2. Dedup via SQLite, and keep ONLY driver messages — those posted by the
     driver bot that always start with [Driver Name] (see _is_driver_message).
     A channel with a driver name set matches that driver exactly.
  3. Classify each message with the configured AI provider. The message's
     ENTIRE Slack thread is fetched at first-pull time and included as
     context, so an already-answered/handled thread needs no action.
  4. Route:
       - alert_now=yes        -> immediate alert   (dry-run: log only)
       - wait-10-min yes      -> persistent delayed queue, re-check after the
                                 configured wait window (default 10 min)
       - else                 -> log only
  5. Delayed queue: on fire (10 min later), pull the message's FULL thread via
     conversations.replies and ask the AI (thread_prompt) whether the issue was
     answered/fixed — cancel if yes, alert if no.

Dry-run is the default and cannot post to Slack anywhere in this codebase.
"""
import asyncio
import time
from typing import Optional

from . import ai_client, db, knowledge
from .activity import feed
from .prompt import (DEFAULT_SYSTEM_PROMPT, DEFAULT_THREAD_PROMPT,
                     DEFAULT_DECISION_QUESTIONS, DEFAULT_THREAD_DECISIONS,
                     DEFAULT_THRESHOLDS)
from .slack_client import SlackReadOnlyClient, get_session


def _bubble_key(channel: dict, ts: str) -> str:
    """Stable activity-bubble key for one Slack message (channel + ts)."""
    return f"{channel.get('id', '')}:{ts}"


def _bubble_created(ts: str) -> float:
    """Bubble time = the message's own Slack timestamp (chronological order);
    falls back to now when ts is missing or unparseable."""
    try:
        return float(ts)
    except (TypeError, ValueError):
        return time.time()


# Slack reaction names -> emoji for the signals dispatchers commonly use.
# Unknown names fall back to their Slack-style :name: form (models read those
# fine), so no reaction is ever lost.
_REACTION_EMOJI = {
    "white_check_mark": "✅",
    "heavy_check_mark": "✔️",
    "eyes": "👀",
    "x": "❌",
    "negative_squared_cross_mark": "❎",
    "fire": "🔥",
    "thumbsup": "👍",
    "thumbsdown": "👎",
    "warning": "⚠️",
    "rotating_light": "🚨",
    "sos": "🆘",
    "clipboard": "📋",
    "bell": "🔔",
    "calendar": "📅",
    "clock": "🕐",
    "hourglass_flowing_sand": "⌛",
    "oncoming_automobile": "🚗",
    "truck": "🚚",
    "house": "🏠",
    "moneybag": "💰",
    "star": "⭐",
    "ok": "🆗",
    "clap": "👏",
    "question": "❓",
}

REACTIONS_HINT = ("Emoji reactions may be attached to messages — treat them as "
                  "signals: ✅ usually means someone has acknowledged or handled "
                  "the issue, 👀 means someone is looking at it.")


def format_reactions(msg: dict) -> str:
    """Render a Slack message's reactions compactly for AI context:
    '✅ ×2, 👀'. Returns '' when the message has none. Reactions ride along
    free with conversations.history / conversations.replies responses —
    nothing extra is fetched."""
    out = []
    for r in (msg.get("reactions") or []):
        try:
            name = str(r.get("name", "")).strip()
            count = int(r.get("count", 1) or 1)
        except (TypeError, ValueError, AttributeError):
            continue
        if not name:
            continue
        emoji = _REACTION_EMOJI.get(name, f":{name}:")
        out.append(f"{emoji} ×{count}" if count > 1 else emoji)
    return ", ".join(out)


def _bubble_base(payload: dict, ts: str) -> dict:
    """Display fields for a bubble reconstructed from a delayed-queue payload
    (used after restarts, when the original bubble is gone from memory)."""
    ch = payload.get("channel", {}) or {}
    msg = payload.get("msg", {}) or {}
    return {"created": _bubble_created(ts),
            "channel_name": ch.get("name") or ch.get("id", "?"),
            "channel_id": ch.get("id", ""),
            "sender": msg.get("user", msg.get("username", "?")),
            "text": msg.get("text", ""),
            "link": payload.get("link", "")}


def _is_driver_message(msg: dict, driver: str) -> bool:
    """Driver messages come from the driver bot and ALWAYS start with
    [Driver Name] — this mirrors the original n8n workflow's driver-only
    search. With a driver name configured on the channel, only that exact
    driver's messages ([Name] prefix, case-insensitive) are processed;
    without one, any [Name]-prefixed message counts as a driver message.
    Plain messages (dispatch replies, small talk) are never classified."""
    text = (msg.get("text") or "").strip()
    if not text.startswith("["):
        return False
    end = text.find("]")
    if end <= 1:
        return False
    name = text[1:end].strip()
    if not name:
        return False
    driver = (driver or "").strip()
    if not driver:
        return True  # no driver configured -> any driver-format message
    return name.casefold() == driver.casefold()


def _thread_is_active(msg: dict, cutoff: float) -> bool:
    """True when a thread had recent activity. Slack reports `latest_reply`
    on the parent message whenever the thread has replies; threads whose last
    activity is older than the cutoff are skipped so the scan stays cheap.
    Falls back to the parent's own ts, and treats unparseable values as active."""
    try:
        last = float(msg.get("latest_reply") or msg.get("ts") or 0)
    except (TypeError, ValueError):
        return True
    return last >= cutoff


async def _ai_chat(provider_cfg, system_prompt, user_text, **kw):
    """Indirection so tests can monkeypatch ai_client.chat."""
    return await ai_client.chat(provider_cfg, system_prompt, user_text, **kw)


async def _ai_decisions(provider_cfg, state, questions, **kw):
    """Indirection so tests can monkeypatch ai_client.decisions."""
    return await ai_client.decisions(provider_cfg, state, questions, **kw)


def _decision_questions(kind_setting: str, default: dict) -> dict:
    q = db.get_setting(kind_setting, default)
    return q if isinstance(q, dict) and q else default


def _decision_thresholds() -> dict:
    t = db.get_setting("decision_thresholds", DEFAULT_THRESHOLDS)
    return t if isinstance(t, dict) and t else DEFAULT_THRESHOLDS


# Driver-rep name: the rep whose mentions trigger an immediate alert. The name
# is configurable in Settings -> Prompt ("Driver Rep app name"). At every AI
# send site the configured name REPLACES the legacy hard-coded "Marwan" inside
# the stored prompts (user edits included — they are never overwritten) and is
# APPENDED at the end of the prompt, so the AI always knows who the driver rep
# is. Blank setting = prompts are sent exactly as saved.
def driver_rep_name() -> str:
    """Configured driver-rep app name; empty string when unset."""
    return str(db.get_setting("driver_rep_name", "") or "").strip()[:80]


def _driver_rep_swap(text: str) -> str:
    """Swap the legacy hard-coded rep name for the configured one."""
    name = driver_rep_name()
    return text.replace("Marwan", name) if name else text


def _driver_rep_note() -> str:
    """The name block appended at the end of the prompts sent to the AI."""
    name = driver_rep_name()
    if not name:
        return ""
    return ("\n\nThe driver rep's name is: " + name + ". Any message "
            "mentioning this name is a driver-rep matter and must be "
            "alerted on immediately.")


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


async def _ai_classify(provider_cfg, system_prompt, user_text,
                       thinking: bool = False,
                       message_ts: Optional[str] = None) -> dict:
    """Classify one message. Decision providers (kind='decision') answer typed
    questions with probabilities; chat providers follow the line contract.
    Both return the same classification dict shape. When `thinking` is on, a
    step-by-step directive is appended and the model's hidden reasoning (if
    any) is captured into cls["thinking"] for the activity feed."""
    if provider_cfg.get("kind") == "decision":
        answers = await _ai_decisions(provider_cfg, user_text,
                                      _decision_questions_with_rep(
                                          "decision_questions",
                                          DEFAULT_DECISION_QUESTIONS),
                                      purpose="classify", message_ts=message_ts)
        return ai_client.classification_from_answers(answers, user_text,
                                                    _decision_thresholds())
    out: dict = {}
    sp = system_prompt
    # Knowledge Vault: lessons from user-reviewed messages inform classification
    # (bounded block, fail-safe — an empty or broken vault simply adds nothing).
    kctx = knowledge.knowledge_context(user_text, "classification")
    if kctx:
        sp += "\n\n" + kctx
    if thinking:
        sp += thinking_directive(
            "what does the driver need, which department should act "
            "(Dispatch, Maintenance, ELD, Driver rep), and how urgent is it? "
            "Then give the final answer in the exact format.")
    raw = await _ai_chat(provider_cfg, sp, user_text, out=out,
                         purpose="classify", message_ts=message_ts)
    cls = ai_client.parse_classification(raw)
    if out.get("thinking"):
        cls["thinking"] = out["thinking"]
    return cls

# Defaults — overridable at runtime from the Settings UI (SQLite-backed).
DEFAULT_POLL_INTERVAL = 30    # seconds between Slack scans
QUEUE_CHECK_INTERVAL = 5      # seconds between delayed-queue checks (internal)
DEFAULT_DELAY_MINUTES = 10    # wait window before the thread re-check
MAX_POST_ATTEMPTS = 3         # failed alert posts are retried at most this many times
DEFAULT_MAX_MESSAGES_PER_POLL = 50
# Thread-reply scan: conversations.history returns TOP-LEVEL messages only, so
# driver messages posted inside threads need a separate conversations.replies
# pass over each channel's recent active threads.
DEFAULT_THREAD_SCAN_INTERVAL = 60   # seconds between thread-reply scans
DEFAULT_THREAD_SCAN_DEPTH = 5       # recent threads scanned per channel
THREAD_ACTIVE_WINDOW = 24 * 3600    # only threads active in the last 24h are scanned

# Slack errors meaning our credentials are rejected outright. Retrying the
# remaining channels in the same cycle is pointless AND burns the rate-limit
# budget (the usual cause of a later 'ratelimited' error from scans).
_AUTH_DEAD_MARKERS = ("invalid_auth", "token_revoked", "not_authed")


def _auth_dead_error(e: Exception) -> bool:
    return any(m in str(e) for m in _AUTH_DEAD_MARKERS)


def _alert_token_dead(where: str) -> bool:
    """Persistent, deduplicated alert when Slack rejects the stored token.
    Shares the 'slack-token' kind with the server's credential-health loop,
    so whichever notices first wins and the user is never spammed — the
    alert stays until acknowledged in the UI. Returns True when a NEW alert
    was created (False when one is already pending). Failures here must not
    break the scan loops."""
    try:
        if db.has_unacked_alert("slack-token"):
            return False
        db.create_alert(
            "slack-token",
            "Slack token expired or rejected",
            f"Slack rejected the stored credentials during {where}. Scanning "
            "and alerts are dead until a fresh token is saved: open your "
            "Slack app → OAuth & Permissions → Reinstall to Workspace → "
            "copy the fresh xoxp token → Settings → Slack token → Save → "
            "Test.")
        return True
    except Exception:
        return False


class Pipeline:
    def __init__(self):
        self.running = False
        self._tasks: list[asyncio.Task] = []
        self.last_poll: Optional[float] = None
        self.last_error: Optional[str] = None
        # Workspace info cache (URL + team ID) for permalinks and slack://
        # deep links, keyed by token (never hardcoded).
        self._workspace_cache: dict[str, dict] = {}
        # Polling pause: while paused the loops stay alive but idle (wake every
        # _pause_wake seconds), so checking/unchecking in Settings applies
        # immediately without a restart. _pause_announced de-dupes the feed
        # transition line across the three loops.
        self._pause_wake = 15
        self._pause_announced = False

    # ---------- settings accessors ----------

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
            from .config import DEFAULT_PROVIDERS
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
            from .config import DEFAULT_PROVIDERS
            providers = DEFAULT_PROVIDERS
        active = db.get_setting("active_provider", "strata")
        names = [active] + [n for n in providers if n != active]
        loading = db.get_setting("loading", {}) or {}
        chain: list[tuple[str, dict]] = []
        for name in names:
            cfg = dict(providers.get(name) or {})
            if not cfg:
                from .config import DEFAULT_PROVIDERS
                cfg = dict(DEFAULT_PROVIDERS.get(
                    name, DEFAULT_PROVIDERS["strata"]))
            load = loading.get(name) or {}
            if load.get("concurrency") is not None:
                cfg["concurrency"] = load["concurrency"]
            cfg["_provider_name"] = name
            if cfg.get("enabled", True) is not False:
                chain.append((name, cfg))
        return chain

    async def _classify_with_fallback(self, user_text: str,
                                      message_ts: Optional[str] = None) -> dict:
        """Classify with opt-in auto-fallback. OFF (default): only the
        selected provider is used, exactly as before. ON: when a provider
        raises AIError, the next enabled provider is tried (each hand-over
        logged in the feed). Every attempt uses that provider's own kind
        (chat vs decision) — both produce the same classification dict."""
        chain = self.enabled_provider_chain()
        if not self.provider_fallback_enabled():
            chain = chain[:1]
        if not chain:
            raise ai_client.AIError("AI provider not configured")
        last: Optional[ai_client.AIError] = None
        for i, (name, cfg) in enumerate(chain):
            try:
                return await _ai_classify(cfg, self.system_prompt(),
                                          user_text,
                                          thinking=self.thinking_enabled(),
                                          message_ts=message_ts)
            except ai_client.AIError as e:
                last = e
                if i + 1 < len(chain):
                    nxt = chain[i + 1][1]
                    await feed.publish(
                        "error",
                        f"{cfg.get('label') or name} failed ({e}) — trying "
                        f"{nxt.get('label') or chain[i + 1][0]}")
        raise last

    async def _verdict_with_fallback(self, user_text: str,
                                     message_ts: Optional[str] = None) -> dict:
        """Thread re-check verdict with the same opt-in auto-fallback rules
        as _classify_with_fallback: decision providers answer typed
        questions, chat providers follow the verdict contract."""
        chain = self.enabled_provider_chain()
        if not self.provider_fallback_enabled():
            chain = chain[:1]
        if not chain:
            raise ai_client.AIError("AI provider not configured")
        last: Optional[ai_client.AIError] = None
        for i, (name, cfg) in enumerate(chain):
            try:
                if cfg.get("kind") == "decision":
                    answers = await _ai_decisions(
                        cfg, user_text,
                        _decision_questions("thread_decisions",
                                            DEFAULT_THREAD_DECISIONS),
                        purpose="recheck", message_ts=message_ts)
                    return ai_client.verdict_from_answers(
                        answers, _decision_thresholds())
                sp = self.thread_prompt()
                out: dict = {}
                if self.thinking_enabled():
                    sp += thinking_directive(
                        "read the whole thread and any newer top-level channel "
                        "messages, decide whether the driver's issue was "
                        "answered or fixed, who responded, and whether anything "
                        "is still outstanding. Then give the verdict in the "
                        "exact format.")
                raw = await _ai_chat(cfg, sp, user_text, out=out,
                                     purpose="recheck", message_ts=message_ts)
                verdict = ai_client.parse_thread_verdict(raw)
                if out.get("thinking"):
                    verdict["thinking"] = out["thinking"]
                return verdict
            except ai_client.AIError as e:
                last = e
                if i + 1 < len(chain):
                    nxt = chain[i + 1][1]
                    await feed.publish(
                        "error",
                        f"{cfg.get('label') or name} failed ({e}) — trying "
                        f"{nxt.get('label') or chain[i + 1][0]}")
        raise last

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
    async def _recent_context(client, channel_id: str, ts: str,
                              max_msgs: int = 6) -> str:
        """Up to `max_msgs` recent channel messages (excluding the target one),
        oldest first, as a context block for classification. Failures are
        silent — context helps the model understand terse messages but
        classification must never depend on it."""
        try:
            hist = await client.history(channel_id, limit=12)
        except Exception:
            return ""
        older = [m for m in hist
                 if m.get("ts") != ts and (m.get("text") or "").strip()]
        older = older[:max_msgs]      # history is newest-first
        older.reverse()               # -> chronological
        if not older:
            return ""
        lines = []
        for m in older:
            try:
                when = time.strftime('%m-%d %H:%M', time.localtime(float(m["ts"])))
            except (TypeError, ValueError):
                when = "?"
            rx = format_reactions(m)
            lines.append(f"[{when}] {(m.get('text') or '').strip()[:200]}"
                         + (f" [reactions: {rx}]" if rx else ""))
        return ("\n=== RECENT CHANNEL MESSAGES (context only, oldest first) ===\n"
                + "\n".join(lines) + "\n")

    @staticmethod
    async def _thread_context(client, channel_id: str, msg: dict,
                              thread_msgs: Optional[list] = None) -> str:
        """The message's ENTIRE Slack thread (its root plus every reply), as a
        context block for classification. Fetched at FIRST-PULL time so the AI
        sees whether the message's issue has already been answered or handled —
        an already-handled thread must not trigger alerts or waits.
        `thread_msgs` may be a pre-fetched thread (the thread-reply scan already
        has it, avoiding a duplicate API call). Failures are silent and a
        message with no thread activity simply yields no block: classification
        never depends on thread context."""
        ts = msg.get("ts", "")
        root = msg.get("thread_ts") or ts
        if not root:
            return ""
        msgs = thread_msgs
        if msgs is None:
            # Only fetch when there is thread activity: a reply always has
            # thread_ts; a top-level message only when it has replies.
            if not msg.get("thread_ts") and not (msg.get("reply_count") or 0):
                return ""
            try:
                msgs = await client.replies(channel_id, root, limit=100)
            except Exception:
                return ""
        if not msgs:
            return ""
        lines = []
        for m in msgs:
            text = (m.get("text") or "").strip()
            if not text:
                continue
            try:
                when = time.strftime('%m-%d %H:%M',
                                     time.localtime(float(m.get("ts") or 0)))
            except (TypeError, ValueError):
                when = "?"
            who = m.get("user", m.get("username", "?"))
            mark = "  <<< THE MESSAGE BEING CLASSIFIED" if m.get("ts") == ts else ""
            rx = format_reactions(m)
            lines.append(f"[{when}] {who}: {text[:250]}{mark}"
                         + (f" [reactions: {rx}]" if rx else ""))
        if not lines:
            return ""
        return ("\n=== MESSAGE THREAD (its full Slack thread, oldest first — "
                "context only) ===\n" + "\n".join(lines) + "\n")

    @staticmethod
    def thread_prompt() -> str:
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

    async def _workspace_info(self, client: SlackReadOnlyClient) -> dict:
        """Workspace URL + team ID from auth.test, cached per token.
        Returns {"domain": "", "team_id": ""} when unknown — permalinks are
        then omitted and Slack deep links fall back gracefully."""
        token = self.slack_token()
        if token in self._workspace_cache:
            return self._workspace_cache[token]
        info = {"domain": "", "team_id": ""}
        try:
            auth = await client.auth_test()
            url = (auth.get("url") or "").strip()
            if url.startswith("http"):
                info["domain"] = url.rstrip("/")
            elif auth.get("team_domain"):
                info["domain"] = f"https://{auth['team_domain']}.slack.com"
            info["team_id"] = (auth.get("team_id") or "").strip()
        except Exception:
            pass
        if not info["domain"]:
            # Session-captured workspaces know their own domain — use it so
            # permalinks work immediately after a session capture.
            sess = get_session()
            if sess and sess.get("domain"):
                info["domain"] = sess["domain"].rstrip("/")
        if info["domain"] or info["team_id"]:
            # Never cache an empty result: it would stick forever under the
            # empty-token key and break permalinks until restart.
            self._workspace_cache[token] = info
        return info

    async def _workspace_domain(self, client: SlackReadOnlyClient) -> str:
        """Workspace URL (e.g. https://myteam.slack.com) from auth.test, cached
        per token. Returns "" if unknown — permalinks are then omitted."""
        return (await self._workspace_info(client)).get("domain", "")

    async def _workspace_team_id(self, client: SlackReadOnlyClient) -> str:
        """Slack team ID (T…) for slack:// deep links. "" if unknown."""
        return (await self._workspace_info(client)).get("team_id", "")

    async def send_alert(self, text: str) -> tuple:
        """Post an alert to the configured channel. Only called when NOT dry-run.
        Returns (posted: bool, detail: str) — detail names the token used on
        success or the failure reason; callers fold it into the message bubble
        (no flat system lines here, so each message stays ONE bubble)."""
        if self.dry_run():
            return True, "dry-run"  # callers log separately; nothing to post
        channel = self.alert_channel()
        if not channel:
            await feed.publish("warn", "Alert decided but no alert channel configured")
            return False, "no alert channel configured"
        from .slack_writer import post_with_fallback
        try:
            # user token first (same as reads); bot token fallback on refusal
            _, label = await post_with_fallback(channel, "", text)
            return True, label
        except Exception as e:
            return False, str(e)

    @staticmethod
    def _persist_alert(kind: str, ts: str, channel: dict, text: str, link: str,
                       title: str, body: str) -> None:
        """Record an alert for acknowledgment. Alerts persist until the user
        acknowledges them in the UI (the Alerts panel) — they never disappear
        on their own. Failures here must not break the pipeline."""
        try:
            db.create_alert(kind, title, text[:2000], link,
                            channel.get("id", ""), channel.get("name", ""),
                            message_ts=ts)
        except Exception:
            pass

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="poll"),
            asyncio.create_task(self._thread_scan_loop(), name="thread-scan"),
            asyncio.create_task(self._queue_loop(), name="queue"),
        ]

    async def restore_queued_bubbles(self) -> None:
        """Recreate the feed bubble for every still-pending delayed alert.

        The queue itself lives in SQLite and survives restarts, but its bubble
        used to disappear from the activity feed until it fired. Pre-seeding
        makes the wait (and its countdown) visible again right after startup."""
        for item in db.pending_delayed():
            payload = item.get("payload") or {}
            ts = item["message_ts"]
            ch = payload.get("channel", {}) or {}
            key = _bubble_key(ch, ts)
            mins = payload.get("delay_minutes") or DEFAULT_DELAY_MINUTES
            await feed.update_bubble(
                key, **_bubble_base(payload, ts),
                status="queued",
                queued={"fire_at": item["fire_at"], "delay_minutes": mins},
                outcome=f"Waiting {mins} min before re-check "
                        f"(app restarted while queued)")

    async def recover_stuck_bubbles(self) -> None:
        """Finalize bubbles left at 'classifying' by a previous run.

        A persisted bubble can only still be 'classifying' when the previous
        run ended before finalizing the message: the app was closed or killed
        mid-processing (older builds also never finalized live-mode 'log'
        messages, which left them spinning forever). The message is already
        marked seen, so it will never be reprocessed — finalize the bubble
        here so the feed tells the truth instead of spinning forever."""
        for key, bub in db.load_bubbles().items():
            if bub.get("status") != "classifying":
                continue
            result = bub.get("result") or {}
            if result:
                # Classification completed, outcome never written: finalize
                # exactly like the normal 'log' path does.
                qt = result.get("query_type") or "?"
                await feed.update_bubble(
                    key, status="done",
                    outcome=f"logged — no action needed ({qt})")
            else:
                # Killed mid-classification: it was never classified at all.
                await feed.update_bubble(
                    key, status="failed",
                    error="Interrupted by app restart — classification never "
                          "completed (message already seen; not reprocessed)")

    async def stop(self) -> None:
        self.running = False
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def _announce_pause_state(self, paused: bool) -> None:
        """Emit the feed transition line exactly once per state change. All
        three loops call this every cycle; the first one to notice flips
        _pause_announced (synchronously, before any await) so the others no-op."""
        if self._pause_announced == paused:
            return
        self._pause_announced = paused
        if paused:
            await feed.publish(
                "warn", "Polling paused — Slack scans and thread re-checks are "
                "on hold until you uncheck Pause polling in Settings")
        else:
            await feed.publish(
                "settings", "Polling resumed — scans continue from the saved cursors")

    async def _poll_loop(self) -> None:
        while self.running:
            if self.polling_paused():
                await self._announce_pause_state(True)
                await asyncio.sleep(self._pause_wake)
                continue
            await self._announce_pause_state(False)
            try:
                await self.poll_once()
                self.last_error = None
            except Exception as e:
                self.last_error = str(e)
                await feed.publish("error", f"Poll error: {e}")
            # Re-read the setting every cycle so UI changes apply immediately.
            await asyncio.sleep(self.poll_interval())

    async def _thread_scan_loop(self) -> None:
        """Separate cadence for thread-reply scans: the extra
        conversations.replies calls must not crowd out the top-level poll or
        exceed Slack's rate limits. Toggle/interval re-read every cycle so
        Settings changes apply without a restart. The polling pause idles this
        loop too — no conversations.replies calls while paused."""
        while self.running:
            try:
                if self.polling_paused():
                    await self._announce_pause_state(True)
                    await asyncio.sleep(self._pause_wake)
                    continue
                await self._announce_pause_state(False)
                if self.thread_scan_enabled():
                    await self.thread_scan_once()
                    self.last_error = None
                    await asyncio.sleep(self.thread_scan_interval())
                else:
                    # Disabled: wake often so enabling it in the UI takes effect
                    # promptly without hitting Slack at all.
                    await asyncio.sleep(15)
            except Exception as e:
                self.last_error = str(e)
                await feed.publish("error", f"Thread-scan error: {e}")
                await asyncio.sleep(self.thread_scan_interval())

    async def _queue_loop(self) -> None:
        while self.running:
            if self.polling_paused():
                # Hold queued re-checks too: they stay pending and fire (late)
                # after resuming, so nothing is lost and no Slack call is made.
                await self._announce_pause_state(True)
                await asyncio.sleep(self._pause_wake)
                continue
            await self._announce_pause_state(False)
            try:
                await self.check_delayed_queue()
            except Exception as e:
                self.last_error = str(e)
                await feed.publish("error", f"Queue error: {e}")
            await asyncio.sleep(QUEUE_CHECK_INTERVAL)

    # ---------- core ----------

    async def poll_once(self) -> int:
        """Poll all channels once. Returns number of new messages processed."""
        token = self.slack_token()
        channels = db.list_channels()
        if not token and not get_session():
            await feed.publish("warn", "No Slack token configured — polling paused")
            return 0
        if not channels:
            await feed.publish("warn", "No channels configured — add channels in the UI")
            return 0

        client = SlackReadOnlyClient(token)
        processed = 0
        self.last_poll = time.time()
        await feed.publish("poll", f"Polling {len(channels)} channel(s)…")

        for ch in channels:
            try:
                oldest = db.get_setting(f"cursor:{ch['id']}", None)
                messages = await client.history(ch["id"], oldest=oldest,
                                               limit=self.max_messages_per_poll())
                # history returns newest-first; process oldest-first
                new_msgs = [m for m in reversed(messages)
                            if not db.is_seen(m["ts"])]
                if messages:
                    db.set_setting(f"cursor:{ch['id']}", messages[0]["ts"])
                driver = ch.get("driver") or ""
                skipped = 0
                for m in new_msgs:
                    if not _is_driver_message(m, driver):
                        skipped += 1  # not a driver message — leave it alone
                        continue
                    db.mark_seen(m["ts"], ch["id"])
                    await self.process_message(ch, m, client)
                    processed += 1
                if skipped:
                    await feed.publish(
                        "poll",
                        f"#{ch.get('name') or ch['id']}: skipped {skipped} "
                        f"non-driver message(s)"
                        + (f" (driver: {driver})" if driver else ""))
            except Exception as e:
                if _auth_dead_error(e):
                    if _alert_token_dead("the channel poll"):
                        await feed.publish(
                            "alert",
                            "Slack token expired or rejected — see the Alerts tab")
                    await feed.publish(
                        "error",
                        f"Slack rejected the stored credentials ({e}) — "
                        "stopping this poll cycle so we don't burn the rate "
                        "limit on every channel. Fix: open your Slack app → "
                        "OAuth & Permissions → Reinstall to Workspace, copy "
                        "the fresh xoxp token, paste it in Settings → Save, "
                        "then Test.")
                    break
                await feed.publish("error",
                                   f"Channel {ch.get('name') or ch['id']}: {e}")
        await feed.publish("poll", f"Poll complete — {processed} new message(s)")
        return processed

    async def thread_scan_once(self) -> int:
        """Scan recent thread replies across all channels.

        conversations.history returns TOP-LEVEL messages only, so driver
        messages posted as thread replies are invisible to poll_once. For each
        channel we fetch its recent active threads (parents with replies, last
        activity within THREAD_ACTIVE_WINDOW), read each thread via
        conversations.replies, and process any new [Driver Name] replies
        through the same classification pipeline. Dispatcher/staff replies
        (no driver prefix) are ignored. Dedup is by message ts, so a reply is
        never processed twice. Returns number of new messages processed."""
        if not self.thread_scan_enabled():
            return 0
        token = self.slack_token()
        channels = db.list_channels()
        if not token and not get_session():
            return 0
        if not channels:
            return 0

        client = SlackReadOnlyClient(token)
        processed = 0
        cutoff = time.time() - THREAD_ACTIVE_WINDOW
        for ch in channels:
            try:
                msgs = await client.history(ch["id"], limit=20)
                driver = ch.get("driver") or ""
                threads = [m for m in msgs
                           if (m.get("reply_count") or 0) > 0
                           and _thread_is_active(m, cutoff)]
                threads = threads[:DEFAULT_THREAD_SCAN_DEPTH]
                found = 0
                for m in threads:
                    replies = await client.replies(ch["id"], m["ts"], limit=100)
                    for r in replies:
                        ts = r.get("ts")
                        if not ts or ts == m.get("ts"):
                            continue  # the thread root is handled by poll_once
                        if db.is_seen(ts):
                            continue  # already processed in an earlier scan
                        if not _is_driver_message(r, driver):
                            continue  # dispatcher chatter — leave it alone
                        db.mark_seen(ts, ch["id"])
                        # pass the thread we already fetched so the AI gets
                        # the message's full thread without a second API call
                        await self.process_message(ch, r, client,
                                                  thread_msgs=replies)
                        processed += 1
                        found += 1
                if found:
                    await feed.publish(
                        "poll",
                        f"#{ch.get('name') or ch['id']}: {found} driver "
                        f"message(s) found in thread replies")
            except Exception as e:
                if _auth_dead_error(e):
                    if _alert_token_dead("the thread-reply scan"):
                        await feed.publish(
                            "alert",
                            "Slack token expired or rejected — see the Alerts tab")
                    await feed.publish(
                        "error",
                        f"Slack rejected the stored credentials ({e}) — "
                        "stopping the thread scan so we don't burn the rate "
                        "limit. Paste a fresh token (Reinstall to Workspace → "
                        "OAuth & Permissions → copy → Settings → Save).")
                    break
                await feed.publish("error",
                                   f"Thread scan {ch.get('name') or ch['id']}: {e}")
        if processed:
            await feed.publish(
                "poll",
                f"Thread scan complete — {processed} in-thread driver "
                f"message(s) processed")
        return processed

    async def process_message(self, channel: dict, msg: dict,
                              client: SlackReadOnlyClient,
                              thread_msgs: Optional[list] = None) -> None:
        text = msg.get("text", "")
        ts = msg.get("ts", "")
        sender = msg.get("user", msg.get("username", "?"))
        link = client.permalink(channel["id"], ts,
                                await self._workspace_domain(client))
        # One bubble per message: created NOW with the message text so the UI
        # shows it immediately ("classifying…"), then filled in place as each
        # stage lands (thinking -> result -> outcome/error).
        key = _bubble_key(channel, ts)
        await feed.update_bubble(
            key, created=_bubble_created(ts),
            channel_name=channel.get("name") or channel.get("id", "?"),
            channel_id=channel.get("id", ""),
            sender=sender, text=text, link=link, status="classifying")

        posted = time.strftime('%Y-%m-%d %H:%M', time.localtime(float(ts)))
        thread_block = await self._thread_context(client, channel["id"], msg,
                                                  thread_msgs)
        context_block = await self._recent_context(client, channel["id"], ts)
        reactions = format_reactions(msg)
        # Only explain the reaction semantics when reactions are actually
        # present — otherwise the extra line is pure noise in every prompt.
        rx_any = (bool(reactions)
                  or "[reactions:" in thread_block
                  or "[reactions:" in context_block)
        user_text = (
            "Classify the driver's LATEST message below. Its thread and the "
            "older channel messages are context only — use them ONLY to help "
            "understand the latest message and to see whether its issue has "
            "already been answered or handled; never classify or answer about "
            "them.\n"
            + (REACTIONS_HINT + "\n" if rx_any else "") + "\n"
            f"=== LATEST MESSAGE (classify THIS) ===\n{text}\n"
            f"Posted: {posted}\nLink: {link}\n"
            + (f"Reactions on this message: {reactions}\n" if reactions else "")
            + thread_block + context_block)
        try:
            cls = await self._classify_with_fallback(user_text, message_ts=ts)
        except ai_client.AIError as e:
            await feed.update_bubble(key, status="failed",
                                     error=f"AI classification failed: {e}")
            db.log_decision(ts, channel["id"], channel.get("name", ""),
                            sender, text, link, {"error": str(e)}, "error")
            return

        if cls.get("thinking"):
            # full reasoning into the bubble (collapsible in the UI)
            await feed.update_bubble(key, thinking=cls["thinking"].strip())

        action = ai_client.route_action(cls, self.dry_run())
        await feed.update_bubble(key, result={
            "query_type": cls.get("query_type") or "?",
            "requires_attention": cls.get("requires_attention"),
            "wait_10_minutes": cls.get("wait_10_minutes"),
            "alert_now": cls.get("alert_now"),
            "reasoning": cls.get("reasoning", ""),
        })

        if action.startswith("dry-run"):
            real = action.replace("dry-run", "").lstrip("-") or "log"
            db.log_decision(ts, channel["id"], channel.get("name", ""),
                            sender, text, link, cls, f"dry-run({real})")
            if real == "alert":
                self._persist_alert(
                    "dry-run", ts, channel, text, link,
                    f"[DRY-RUN] would ALERT NOW — {cls.get('query_type', '?')}",
                    cls.get("reasoning", ""))
                await feed.update_bubble(
                    key, status="dryrun", sound=True,
                    outcome=f"[DRY-RUN] would ALERT NOW ({cls.get('query_type', '?')}) "
                            f"to {self.alert_channel() or 'unset channel'}")
            elif real == "delayed":
                await feed.update_bubble(
                    key, status="dryrun",
                    outcome=f"[DRY-RUN] would wait {self.delay_minutes()} min for "
                            f"a thread re-check (dry-run: not actually queued)")
            else:
                await feed.update_bubble(
                    key, status="done",
                    outcome=f"logged — no action needed ({cls.get('query_type', '?')})")
            return

        if action == "alert":
            db.log_decision(ts, channel["id"], channel.get("name", ""),
                            sender, text, link, cls, "alert")
            alert_text = (f":rotating_light: *Driver Assistant — immediate attention*\n"
                          f"*{cls.get('query_type', '?')}* — {cls.get('reasoning', '')}\n"
                          f"Link: {link}")
            if self.dry_run():
                self._persist_alert(
                    "dry-run", ts, channel, text, link,
                    f"[DRY-RUN] would ALERT NOW — {cls.get('query_type', '?')}",
                    cls.get("reasoning", ""))
                await feed.update_bubble(
                    key, status="dryrun", sound=True,
                    outcome=f"[DRY-RUN] would ALERT NOW ({cls.get('query_type')}) "
                            f"to {self.alert_channel() or 'unset channel'}")
            elif not self.alert_post_enabled():
                # Slack posting OFF (sound-only mode): the alert still fires
                # locally — Alerts tab + sound alarm — but nothing is posted.
                self._persist_alert(
                    "sound-only", ts, channel, text, link,
                    f"ALERT — {cls.get('query_type', '?')} (Slack posting OFF)",
                    cls.get("reasoning", ""))
                await feed.update_bubble(
                    key, status="alerted", sound=True, error="",
                    outcome=f"ALERT NOW ({cls.get('query_type', '?')}) — sound "
                            f"alarm only; Slack posting is OFF")
            else:
                posted, detail = await self.send_alert(alert_text)
                if posted:
                    self._persist_alert(
                        "immediate", ts, channel, text, link,
                        f"ALERT — {cls.get('query_type', '?')}",
                        cls.get("reasoning", ""))
                    await feed.update_bubble(
                        key, status="alerted", sound=True, error="",
                        outcome=f"ALERT NOW ({cls.get('query_type', '?')}) posted "
                                f"to the alert channel (via {detail}) — needs "
                                f"acknowledgment")
                if not posted:
                    # Message is already marked seen; make the failure visible
                    # in the bubble so it is not silently lost.
                    db.log_decision(ts, channel["id"], channel.get("name", ""),
                                    sender, text, link, cls, "alert-failed")
                    # The alert itself must never be lost either: persist it
                    # so it shows in the Alerts tab and can be sent manually.
                    self._persist_alert(
                        "post-failed", ts, channel, text, link,
                        f"ALERT NOT POSTED — post failed ({cls.get('query_type', '?')}) "
                        f"— send manually",
                        cls.get("reasoning", ""))
                    await feed.update_bubble(
                        key, status="failed", sound=True,
                        error=f"Alert post failed ({detail}) — alert saved to the "
                              f"Alerts tab (please send it manually)")
        elif action == "delayed":
            db.log_decision(ts, channel["id"], channel.get("name", ""),
                            sender, text, link, cls, "delayed")
            mins = self.delay_minutes()
            fire_at = db.enqueue_delayed(ts, {"channel": channel, "msg": msg,
                                              "link": link,
                                              "classification": cls,
                                              "delay_minutes": mins}, mins * 60)
            await feed.update_bubble(
                key, status="queued",
                queued={"fire_at": fire_at, "delay_minutes": mins},
                outcome=f"waiting {mins} min for the thread re-check "
                        f"(fires {time.strftime('%H:%M', time.localtime(fire_at))})")
        elif action == "log":
            # Classified, no action needed: finalize the bubble and record the
            # decision. This branch used to be missing, so in LIVE mode the
            # bubble stayed at "classifying" forever and no decision was
            # logged — the feed looked like everything reverted on restart.
            db.log_decision(ts, channel["id"], channel.get("name", ""),
                            sender, text, link, cls, "log")
            await feed.update_bubble(
                key, status="done",
                outcome=f"logged — no action needed ({cls.get('query_type', '?')})")

    async def check_delayed_queue(self) -> None:
        now = time.time()
        for item in db.pending_delayed():
            if item["fire_at"] > now:
                continue
            payload = item["payload"]
            ts = item["message_ts"]
            ch = payload.get("channel", {})
            link = payload.get("link", "")
            mins = payload.get("delay_minutes") or DEFAULT_DELAY_MINUTES
            # Update the SAME bubble the message got when it was detected
            # (recreated from the payload if the app restarted meanwhile).
            key = _bubble_key(ch, ts)
            base = _bubble_base(payload, ts)

            # Pull the FULL thread and ask the AI whether the issue was
            # answered/fixed. Falls back to the cheap "any reply?" heuristic
            # if the thread read or AI check fails.
            verdict = await self._verify_thread(payload, ts)
            if verdict is not None:
                resolved = verdict.get("resolved") == "yes"
                await feed.update_bubble(
                    key, **base,
                    recheck={"resolved": verdict.get("resolved"),
                             "responded_by": verdict.get("responded_by") or "nobody",
                             "reasoning": verdict.get("reasoning", "")},
                    thinking=verdict.get("thinking"),
                    status="rechecked",
                    outcome=f"Thread re-check after {mins} min: "
                            f"resolved={verdict.get('resolved')} "
                            f"({verdict.get('responded_by') or 'nobody'}) — "
                            f"{verdict.get('reasoning', '')[:120]}")
            else:
                # Fail-safe: an alert is NEVER cancelled without an AI verdict
                # confirming the issue was resolved. If the check is
                # unavailable, treat it as unresolved and fire.
                resolved = False
                await feed.update_bubble(
                    key, **base, status="rechecking",
                    outcome="Thread check unavailable — treating as unresolved "
                            "(alerts are never cancelled without an AI verdict)")

            if resolved:
                db.mark_queue(item["id"], "cancelled")
                db.log_decision(ts, ch.get("id", ""), ch.get("name", ""),
                                "", payload.get("msg", {}).get("text", ""), link,
                                verdict or {"resolved": "yes",
                                            "reasoning": "heuristic: newer message seen"},
                                "cancelled-answered")
                # Retires any persisted 'queued' bubble so a restart can never
                # resurrect a stale countdown for an item that is no longer
                # pending (the status leaves 'queued', so the wait line stops).
                await feed.update_bubble(
                    key, status="done",
                    outcome="Delayed alert cancelled — thread shows the issue "
                            "was addressed")
                continue

            if self.dry_run():
                db.mark_queue(item["id"], "dry-run")
                db.log_decision(ts, ch.get("id", ""), ch.get("name", ""),
                                "", payload.get("msg", {}).get("text", ""), link,
                                verdict or {}, "dry-run-fire")
                self._persist_alert(
                    "dry-run", ts, ch, payload.get("msg", {}).get("text", ""), link,
                    f"[DRY-RUN] {mins}-min window expired — would ALERT NOW",
                    (verdict or {}).get("reasoning", ""))
                await feed.update_bubble(
                    key, status="dryrun", sound=True,
                    outcome=f"[DRY-RUN] {mins}-min window expired, thread shows "
                            f"no resolution — would ALERT NOW")
            elif not self.alert_post_enabled():
                # Slack posting OFF (sound-only mode): fire locally with the
                # sound alarm; the queue item is done (no retry loop).
                preview = payload.get("msg", {}).get("text", "")[:150]
                db.mark_queue(item["id"], "fired")
                db.log_decision(ts, ch.get("id", ""), ch.get("name", ""),
                                "", preview, link, verdict or {},
                                "fired-sound-only")
                self._persist_alert(
                    "sound-only", ts, ch, preview, link,
                    f"ALERT — {mins} min passed, thread shows no resolution "
                    f"(Slack posting OFF)",
                    (verdict or {}).get("reasoning", ""))
                await feed.update_bubble(
                    key, status="alerted", sound=True, error="",
                    outcome=f"{mins}-min window expired, thread shows no "
                            f"resolution — sound alarm only; Slack posting "
                            f"is OFF")
            else:
                preview = payload.get("msg", {}).get("text", "")[:150]
                posted, detail = await self.send_alert(
                    f":alarm_clock: *Driver Assistant — {mins} minutes passed, "
                    f"thread shows no resolution*\n*{preview}*\n"
                    f"Link: {link}")
                if posted:
                    db.mark_queue(item["id"], "fired")
                    db.log_decision(ts, ch.get("id", ""), ch.get("name", ""),
                                    "", preview, link, verdict or {}, "fired")
                    self._persist_alert(
                        "delayed", ts, ch, preview, link,
                        f"ALERT — {mins} min passed, thread shows no resolution",
                        (verdict or {}).get("reasoning", ""))
                    await feed.update_bubble(
                        key, status="alerted", sound=True, error="",
                        outcome=f"{mins}-min window expired, thread shows no "
                                f"resolution — ALERT posted to the alert channel "
                                f"(via {detail})")
                else:
                    # Post failed — retry on later queue cycles, but cap the
                    # retries so a permanently failing post doesn't loop
                    # forever (and re-run the AI re-check every 5 s).
                    attempts = db.bump_queue_attempts(item["id"])
                    if attempts >= MAX_POST_ATTEMPTS:
                        db.mark_queue(item["id"], "failed")
                        # Never lose the alert itself: persist it so it shows
                        # in the Alerts tab and can be sent manually.
                        self._persist_alert(
                            "post-failed", ts, ch, preview, link,
                            f"ALERT NOT POSTED — post failed {attempts}×, "
                            f"{mins} min passed, thread shows no resolution "
                            f"— send manually",
                            (verdict or {}).get("reasoning", ""))
                        await feed.update_bubble(
                            key, status="failed", sound=True,
                            error=f"Delayed alert post failed {attempts} times "
                                  f"({detail}) — alert saved to the Alerts tab "
                                  f"(please send it manually)")
                    else:
                        await feed.update_bubble(
                            key, status="retrying",
                            error=f"Delayed alert post failed ({detail}) — will "
                                  f"retry next cycle (attempt {attempts}/"
                                  f"{MAX_POST_ATTEMPTS})")

    async def _verify_thread(self, payload: dict, ts: str) -> Optional[dict]:
        """Read the full message thread and ask the AI whether the issue was
        answered/fixed. Returns the verdict dict, or None if the check could
        not be completed (caller falls back to the cheap heuristic)."""
        ch = payload.get("channel", {})
        msg = payload.get("msg", {}) or {}
        # A thread reply's OWN ts is not the thread root: conversations.replies
        # called with a reply ts returns only that message, which reads as an
        # empty thread and would falsely fire the alert. Always query the ROOT.
        root_ts = msg.get("thread_ts") or ts
        try:
            client = SlackReadOnlyClient(self.slack_token())
            msgs = await client.replies(ch.get("id", ""), root_ts, limit=100)
        except Exception as e:
            await feed.update_bubble(_bubble_key(ch, ts),
                                     **_bubble_base(payload, ts),
                                     error=f"Thread read failed: {e}")
            return None

        parent = next((m for m in msgs if m.get("ts") == ts),
                      payload.get("msg", {}) or (msgs[0] if msgs else {}))
        replies = [m for m in msgs if m.get("ts") != ts]
        lines = []
        for i, m in enumerate(replies, 1):
            who = m.get("user", m.get("username", "?"))
            try:
                when = time.strftime('%H:%M', time.localtime(float(m.get("ts", 0))))
            except (TypeError, ValueError):
                when = "?"
            rx = format_reactions(m)
            lines.append(f"{i}. [{when}] {who}: {m.get('text', '')}"
                         + (f" [reactions: {rx}]" if rx else ""))

        # People often answer as a NEW top-level message instead of in-thread,
        # so also scan channel messages posted after the original. Failure here
        # is non-fatal — the re-check still runs with the thread alone.
        newer_lines: list[str] = []
        try:
            hist = await client.history(ch.get("id", ""), oldest=ts, limit=30)
            seen = {m.get("ts") for m in msgs} | {ts}
            newer = [m for m in hist
                     if m.get("ts") not in seen and (m.get("text") or "").strip()]
            newer.reverse()               # history is newest-first
            for i, m in enumerate(newer, 1):
                who = m.get("user", m.get("username", "?"))
                try:
                    when = time.strftime('%H:%M', time.localtime(float(m.get("ts", 0))))
                except (TypeError, ValueError):
                    when = "?"
                newer_lines.append(f"{i}. [{when}] {who}: {m.get('text', '')}")
        except Exception:
            pass

        try:
            posted = time.strftime('%Y-%m-%d %H:%M', time.localtime(float(ts)))
        except (TypeError, ValueError):
            posted = "?"
        parent_rx = format_reactions(parent)
        # Reactions are strong handling signals (dispatchers ✅ a message once
        # it is sorted) — surface them and explain them when any are present.
        rx_any = bool(parent_rx) or any("[reactions:" in ln for ln in lines)
        user_text = (
            (REACTIONS_HINT + "\n" if rx_any else "")
            + f"Original message (posted {posted}):\n"
            f"{parent.get('text', '')}\n"
            + (f"Reactions on the original message: {parent_rx}\n" if parent_rx else "")
            + f"\nOther messages in its thread ({len(replies)}), oldest first:\n"
            + ("\n".join(lines) if lines else "(no other messages yet)")
            + "\n\n"
            + f"Newer top-level messages in the channel after the original "
              f"({len(newer_lines)}), oldest first:\n"
            + ("\n".join(newer_lines) if newer_lines else "(none)")
        )
        try:
            return await self._verdict_with_fallback(user_text, message_ts=ts)
        except ai_client.AIError as e:
            await feed.update_bubble(_bubble_key(ch, ts),
                                     **_bubble_base(payload, ts),
                                     error=f"Thread re-check AI failed: {e}")
            return None


pipeline = Pipeline()