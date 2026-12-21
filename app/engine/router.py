"""Core routing flow (baseline `app/pipeline.py:987-1148`).

Classify one driver message and route it (alert / delayed / log), maintaining
one activity bubble per message. All collaborator calls go through `self`
(`_workspace_domain`, `_classify_with_fallback`, `_persist_alert`, `send_alert`)
so instance-attribute patches in tests keep working (02-engine §2.3:158-159,
§2.1:127). The `SlackReadOnlyClient` import is annotation-only — every client
CONSTRUCTION site goes through the seams resolver.
"""
import time
from typing import Optional

from .. import ai_client, db
from ..activity import feed
from ..slack_client import SlackReadOnlyClient
from .formatting import (REACTIONS_HINT, _bubble_created, _bubble_key,
                         format_reactions)


class RouterMixin:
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
                    # NOTE: no '?' default here (baseline 1085) — kept verbatim.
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