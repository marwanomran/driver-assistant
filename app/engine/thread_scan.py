"""Thread-reply scan (baseline `app/pipeline.py:141-150, 911-985`).

`conversations.history` returns TOP-LEVEL messages only, so driver messages
posted as thread replies are invisible to `poll_once`. This scan fetches each
channel's recent active threads via `conversations.replies` and processes any
new [Driver Name] replies through the same pipeline.

The Slack client is constructed via the `seams` resolver so patches on
`app.pipeline.SlackReadOnlyClient` take effect (02-engine §2.1:126,
§2.3:155); `process_message` is called via `self` so instance overrides work.
"""
import time

from .. import db
from ..activity import feed
from ..slack_client import get_session
from . import seams
from .auth_alerts import _alert_token_dead, _auth_dead_error
from .constants import DEFAULT_THREAD_SCAN_DEPTH, THREAD_ACTIVE_WINDOW
from .formatting import _is_driver_message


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


class ThreadScanMixin:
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
        channels = db.active_channels()   # deactivated (parked) channels skipped
        if not token and not get_session():
            return 0
        if not channels:
            return 0

        client = seams.make_slack_client(token)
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