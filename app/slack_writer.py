"""Facade: the original `app.slack_writer` module path.

The implementation lives in `app/integrations/slack_write.py`
(03-TARGET-STRUCTURE §2:86). This facade re-exports the SAME objects, so
every call site and every test patch surface resolves through the original
import path: `app.slack_writer.SlackWriter` is the class object the tests
import and patch (tests/test_pipeline.py:479, :1297, :1383), and
`post_with_fallback` resolves the writer class through THIS module at call
time. The write-endpoint strings live only in the implementation module.

Dry-run invariant (with the implementation): while dry-run is ON and no one
confirms a reply, no code path ever posts to Slack.
"""
from .integrations.slack_write import (
    SLACK_API,
    SlackWriter,
    post_with_fallback,
    posting_token_chain,
)

__all__ = ["SLACK_API", "SlackWriter", "post_with_fallback",
           "posting_token_chain"]
