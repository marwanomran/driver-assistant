"""Persistent delayed queue (baseline `app/pipeline.py:1150-1364`).

Every `QUEUE_CHECK_INTERVAL` (5 s) the queue fires due items: re-check the
message's full thread via the AI and cancel or alert. `MAX_POST_ATTEMPTS`
caps post retries so a permanently failing post doesn't loop forever. The
Slack client in `_verify_thread` is constructed via the `seams` resolver
(02-engine §2.1:128, §2.3:155); `_verify_thread`/`send_alert` are called via
`self` so instance patches work (§2.3:158-159).
"""
import time
from typing import Optional

from .. import ai_client, db
from ..activity import feed
from . import seams
from .constants import DEFAULT_DELAY_MINUTES, MAX_POST_ATTEMPTS
from .formatting import (REACTIONS_HINT, _bubble_base, _bubble_key,
                         format_reactions)


class QueueMixin:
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
            client = seams.make_slack_client(self.slack_token())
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