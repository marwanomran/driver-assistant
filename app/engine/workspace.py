"""Workspace identity helpers (baseline `app/pipeline.py:638-675`): URL +
team ID from `auth.test`, cached per token.

`_workspace_info` is patched on the singleton (tests/test_ask_ai.py:224, 246,
368) and called by server.py:1651 / knowledge_agent.py:440, and
`_workspace_domain`/`_workspace_team_id` must call `self._workspace_info(...)`
— never a module-level alias — so instance patches and fresh-instance calls
both work (02-engine §2.3:153). `_workspace_cache` is initialized in
lifecycle `__init__` (§2.3:154).
"""
from ..slack_client import SlackReadOnlyClient, get_session


class WorkspaceMixin:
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
