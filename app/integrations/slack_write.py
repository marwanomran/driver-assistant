"""Slack WRITE client.

Two separate write paths, both explicit:
  1. Pipeline alert posts — only called after checking dry_run (go-live).
  2. Manual thread replies from the Alerts tab ("Suggest reply" button) —
      the server endpoint posts only after the user confirms the exact text,
      so it works even while dry-run is ON; nothing posts automatically.

While dry-run is ON (the default) and no one confirms a reply, no code path
ever posts to Slack.

Posting token chain (post_with_fallback): posts use the USER token by
default (xoxp — same one used for reads, so messages appear as you). The
bot token (xoxb, from the original n8n workflow) is only used when the
"posting_bot_fallback" toggle is ON in Settings — then it acts as a
fallback if the user token is refused (e.g. missing_scope). Both write
paths use this chain, so alert posts and manual replies behave identically.
"""
import httpx

SLACK_API = "https://slack.com/api"


class SlackWriter:
    def __init__(self, token: str, allow_write: bool = False):
        if not token:
            raise ValueError("Slack token is not configured")
        # Hard gate: refuse to construct without explicit write approval.
        if not allow_write:
            raise PermissionError("SlackWriter requires allow_write=True (go-live)")
        self._headers = {"Authorization": f"Bearer {token}"}

    async def post_message(self, channel: str, text: str) -> dict:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{SLACK_API}/chat.postMessage", headers=self._headers,
                             json={"channel": channel, "text": text})
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("error", "chat.postMessage failed"))
        return data

    async def post_thread_reply(self, channel: str, thread_ts: str,
                                text: str) -> dict:
        """Reply inside an existing thread (thread_ts = the driver message's
        ts). Used ONLY by the user-initiated Alerts-tab reply path — the
        server endpoint requires explicit confirmation before calling this."""
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{SLACK_API}/chat.postMessage", headers=self._headers,
                             json={"channel": channel, "text": text,
                                   "thread_ts": thread_ts})
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(data.get("error", "chat.postMessage failed"))
        return data


def posting_token_chain() -> list:
    """Ordered [(label, token)] for posting. DEFAULT: the user token only
    (posts as you, same token used for reads) — the app does not rely on a
    bot. The bot token (xoxb, from the original n8n workflow) is appended
    only when the 'posting_bot_fallback' toggle is ON in Settings. Secrets
    come only from the settings DB — never hardcoded."""
    from .. import db
    chain = []
    user = (db.get_setting("slack_token", "") or "").strip()
    if user:
        chain.append(("user token", user))
    if db.get_setting("posting_bot_fallback", False):
        bot = (db.get_setting("slack_bot_token", "") or "").strip()
        if bot and bot != user:
            chain.append(("bot token", bot))
    return chain


async def post_with_fallback(channel: str, thread_ts: str, text: str):
    """Post via the token chain: try each token in order; on Slack refusal
    (missing_scope etc.) fall back to the next one. Returns (data, label).
    Raises the last error when every token fails. thread_ts empty -> plain
    channel post."""
    from ..activity import feed
    # Seam (02-engine §2.1:117 pattern): resolve SlackWriter through the
    # app.slack_writer facade at call time, so patches of
    # app.slack_writer.SlackWriter (tests/test_pipeline.py:1297, :1383)
    # still intercept this construction site.
    import app.slack_writer as sw_mod
    chain = posting_token_chain()
    if not chain:
        raise RuntimeError("no Slack token configured for posting")
    last_error = None
    for label, token in chain:
        writer = sw_mod.SlackWriter(token, allow_write=True)  # explicit: caller gated
        try:
            if thread_ts:
                return await writer.post_thread_reply(channel, thread_ts, text), label
            return await writer.post_message(channel, text), label
        except Exception as e:
            last_error = e
            if len(chain) > 1:
                await feed.publish("warn",
                                   f"{label} refused to post ({e}) — "
                                   f"falling back to next token")
    raise last_error
