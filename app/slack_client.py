"""Thin facade for the READ-ONLY Slack client.

The implementation lives in `app/integrations/slack_read.py`; this module
re-exports the same objects (no wrappers) at the original import path so
`from app import slack_client`, `from app.slack_client import SlackReadOnlyClient`
and every test patch surface keep working (03-TARGET-STRUCTURE §4 rules 1, 5).

Only read endpoints are ever called: conversations.list, conversations.history,
conversations.replies, search.messages, search.files, auth.test and
users.info. Write endpoints live in `app/integrations/slack_write.py` (and its
facade) only.
"""
from .integrations.slack_read import (
    SLACK_API,
    SlackReadOnlyClient,
    clear_session,
    get_session,
    set_session,
)

__all__ = [
    "SLACK_API",
    "SlackReadOnlyClient",
    "clear_session",
    "get_session",
    "set_session",
]