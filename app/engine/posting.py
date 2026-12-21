"""Alert posting (baseline `app/pipeline.py:677-694`)."""
from ..activity import feed


class PostingMixin:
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
        from ..slack_writer import post_with_fallback
        try:
            # user token first (same as reads); bot token fallback on refusal
            _, label = await post_with_fallback(channel, "", text)
            return True, label
        except Exception as e:
            return False, str(e)
