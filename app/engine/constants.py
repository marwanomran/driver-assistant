"""Runtime-overridable defaults (baseline `app/pipeline.py:284-295`).

Zero-dependency module: every other engine module may import from here
without risking import cycles (02-engine §2.1:116). Re-exported by
`app/pipeline.py` (`MAX_POST_ATTEMPTS` imported at tests/test_pipeline.py:659).
"""

# Defaults — overridable at runtime from the Settings UI (SQLite-backed).
DEFAULT_POLL_INTERVAL = 30    # seconds between Slack scans
QUEUE_CHECK_INTERVAL = 5      # seconds between delayed-queue checks (internal)
DEFAULT_DELAY_MINUTES = 10    # wait window before the thread re-check
MAX_POST_ATTEMPTS = 3         # failed alert posts are retried at most this many times
DEFAULT_MAX_MESSAGES_PER_POLL = 50
# Thread-reply scan: conversations.history returns TOP-LEVEL messages only, so
# driver messages posted inside threads need a separate conversations.replies
# pass over each channel's recent active threads.
DEFAULT_THREAD_SCAN_INTERVAL = 60   # seconds between thread-reply scans
DEFAULT_THREAD_SCAN_DEPTH = 5       # recent threads scanned per channel
THREAD_ACTIVE_WINDOW = 24 * 3600    # only threads active in the last 24h are scanned
