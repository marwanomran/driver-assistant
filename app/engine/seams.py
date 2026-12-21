"""Lazy facade-resolver seams (02-engine §2.3:147-187).

Tests monkeypatch `app.pipeline.SlackReadOnlyClient`
(tests/test_pipeline.py:127-128, 145, 173, 1471-1472, 1493, 1539,
1643, 1676-1678, 1714, 1726, 1795, 1829, 1859), `app.pipeline._ai_chat`
(1179-1207) and `app.pipeline._ai_decisions` (430-458). Every engine
construction/call site must resolve those names THROUGH the facade at call
time, so the helpers below do a lazy `import app.pipeline` inside the
function. `app/pipeline.py` imports `app/engine/*` at module top, therefore
nothing here may import the facade at module import time (§2.3:187,
hazards §6.1) — the resolver sketch is kept verbatim from the analysis.
"""


def make_slack_client(token):
    """Construct the read-only Slack client via the `app.pipeline` seam."""
    import app.pipeline as pl          # lazy: avoids import cycle with facade
    return pl.SlackReadOnlyClient(token)


async def call_ai_chat(*args, **kwargs):
    """Chat call via the `app.pipeline._ai_chat` seam."""
    import app.pipeline as pl
    return await pl._ai_chat(*args, **kwargs)


async def call_ai_decisions(*args, **kwargs):
    """Decision call via the `app.pipeline._ai_decisions` seam."""
    import app.pipeline as pl
    return await pl._ai_decisions(*args, **kwargs)
