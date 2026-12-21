"""Pure formatting / feed helpers (baseline `app/pipeline.py:38-138`).

Re-exported by `app/pipeline.py`: `REACTIONS_HINT`, `format_reactions`
(tests/test_pipeline.py:1727), `_is_driver_message` (tests/test_pipeline.py:88).

`_is_driver_message` (baseline 119-138) is not listed in the 02-engine §2.1
destination table; it lives here because it is a pure text predicate with zero
dependencies — the two scan modules (poller, thread_scan) are its only callers
and both already import from this module.
"""
import time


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
