"""History/queue/metrics routes (baseline `app/server.py:1951–1986`).

Decisions list, AI-usage metrics, delayed-queue snapshot, manual poll-now.
External modules per 01-server.md §7.1: `db`, `pipeline`.
"""
from fastapi import APIRouter

from .. import db
from ..pipeline import pipeline

router = APIRouter()


@router.get("/api/decisions")
async def list_decisions(limit: int = 100):
    # Named list_decisions (NOT decisions) so it never shadows the imported
    # ai_client.decisions used by /api/test-ai's decision-provider path.
    return db.recent_decisions(limit)


@router.get("/api/metrics")
async def get_metrics(period: str = "today"):
    """AI usage for the Metrics tab: messages sent to the AI, logged token
    totals, per-day chart data, and expected DeepSeek cost split by
    peak/off-peak. `period` is one of today | week | 7d | 30d | month | all
    (local-time buckets). Costs are priced at each call's processing time,
    evaluated in UTC."""
    since = db.period_start(period)
    summary = db.metrics_summary(since)
    summary["period"] = period
    summary["since"] = since
    return summary


@router.get("/api/queue")
async def queue_status():
    items = db.pending_delayed()
    return [{"id": i["id"], "message_ts": i["message_ts"], "fire_at": i["fire_at"],
             "status": i["status"]} for i in items]


@router.post("/api/poll-now")
async def poll_now():
    if pipeline.polling_paused():
        # Manual polls respect the pause — clicking "Poll now" while paused
        # must not hit Slack behind the user's back.
        return {"ok": True, "processed": 0, "paused": True}
    n = await pipeline.poll_once()
    return {"ok": True, "processed": n}
