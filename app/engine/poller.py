"""Channel poll (baseline `app/pipeline.py:850-909`): READ-ONLY scan of every
active channel for messages newer than the last seen ts (deactivated channels
are skipped).

The Slack client is constructed via the `seams` resolver so patches on
`app.pipeline.SlackReadOnlyClient` take effect (02-engine §2.1:125,
§2.3:155); `process_message` is called via `self` so instance overrides work.
"""
import time

from .. import db
from ..activity import feed
from ..slack_client import get_session
from . import seams
from .auth_alerts import _alert_token_dead, _auth_dead_error
from .formatting import _is_driver_message


class PollerMixin:
    async def poll_once(self) -> int:
        """Poll all ACTIVE channels once. Returns number of new messages
        processed. Deactivated (parked) channels are skipped."""
        token = self.slack_token()
        channels = db.active_channels()
        if not token and not get_session():
            await feed.publish("warn", "No Slack token configured — polling paused")
            return 0
        if not channels:
            await feed.publish("warn", "No channels configured — add channels in the UI")
            return 0

        client = seams.make_slack_client(token)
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
