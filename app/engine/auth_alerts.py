"""Slack credential-death detection + alert persistence (baseline
`app/pipeline.py:297-327, 696-707`).

Re-exported by `app/pipeline.py`: `_auth_dead_error` (server.py:34, used
1886), `_alert_token_dead` (tests/test_token_health.py:43).
"""
from .. import db

# Slack errors meaning our credentials are rejected outright. Retrying the
# remaining channels in the same cycle is pointless AND burns the rate-limit
# budget (the usual cause of a later 'ratelimited' error from scans).
_AUTH_DEAD_MARKERS = ("invalid_auth", "token_revoked", "not_authed")


def _auth_dead_error(e: Exception) -> bool:
    return any(m in str(e) for m in _AUTH_DEAD_MARKERS)


def _alert_token_dead(where: str) -> bool:
    """Persistent, deduplicated alert when Slack rejects the stored token.
    Shares the 'slack-token' kind with the server's credential-health loop,
    so whichever notices first wins and the user is never spammed — the
    alert stays until acknowledged in the UI. Returns True when a NEW alert
    was created (False when one is already pending). Failures here must not
    break the scan loops."""
    try:
        if db.has_unacked_alert("slack-token"):
            return False
        db.create_alert(
            "slack-token",
            "Slack token expired or rejected",
            f"Slack rejected the stored credentials during {where}. Scanning "
            "and alerts are dead until a fresh token is saved: open your "
            "Slack app → OAuth & Permissions → Reinstall to Workspace → "
            "copy the fresh xoxp token → Settings → Slack token → Save → "
            "Test.")
        return True
    except Exception:
        return False


class AlertPersistenceMixin:
    """Alert rows that persist until acknowledged in the UI (Alerts panel)."""

    @staticmethod
    def _persist_alert(kind: str, ts: str, channel: dict, text: str, link: str,
                       title: str, body: str) -> None:
        """Record an alert for acknowledgment. Alerts persist until the user
        acknowledges them in the UI (the Alerts panel) — they never disappear
        on their own. Failures here must not break the pipeline."""
        try:
            db.create_alert(kind, title, text[:2000], link,
                            channel.get("id", ""), channel.get("name", ""),
                            message_ts=ts)
        except Exception:
            pass
