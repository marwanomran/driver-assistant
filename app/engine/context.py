"""Slack context helpers for classification (baseline
`app/pipeline.py:490-564`): recent channel messages and the message's entire
thread. Both are staticmethods and fail silent — classification must never
depend on them.
"""
import time
from typing import Optional

from .formatting import format_reactions


class ContextMixin:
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
