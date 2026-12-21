"""Engine lifecycle (baseline `app/pipeline.py:331-344, 711-846`): `__init__`
state, start/stop, startup bubble recovery, the pause-announcement helper and
the three background loops.

This mixin owns `_tasks`, `_workspace_cache`, `_pause_wake` and
`_pause_announced` (02-engine §2.1:129, §2.3:154, §2.3:161). The loops call
`self.poll_once` / `self.thread_scan_once` / `self.check_delayed_queue` so
instance-attribute overrides in tests still take effect (§2.3:160). Settings
are re-read every cycle so UI changes apply immediately without a restart.
"""
import asyncio
from typing import Optional

from .. import db
from ..activity import feed
from .constants import DEFAULT_DELAY_MINUTES, QUEUE_CHECK_INTERVAL
from .formatting import _bubble_base, _bubble_key


class LifecycleMixin:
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