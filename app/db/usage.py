"""AI-usage telemetry + Metrics-tab aggregations.

log_ai_usage is telemetry only — must never raise into the caller.
backfill_estimated_usage inserts estimated rows for historical decisions
(idempotent, never raises). metrics_summary prices logged tokens at QUERY
time from the app.pricing rate tables — cost is never stored.
"""
import json
import time
from typing import Optional

from .. import pricing
from .connection import _conn
from .decisions import FIRE_ACTIONS
from .settings import get_setting

# knowledge-injection block + message framing
EST_PROMPT_OVERHEAD_CHARS = 600


def log_ai_usage(provider: str, model: str, purpose: str, usage: dict,
                 message_ts: Optional[str] = None) -> None:
    """Record one AI call's token usage for the Metrics tab.

    Telemetry only — a metrics hiccup must not break message processing.
    """
    try:
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        det = usage.get("prompt_tokens_details")
        cached = int(det.get("cached_tokens") or 0) if isinstance(det, dict) else 0
        con = _conn()
        con.execute(
            "INSERT INTO ai_usage(created_at,provider,model,purpose,"
            "prompt_tokens,completion_tokens,cached_tokens,message_ts) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (time.time(), provider or "", model or "", purpose or "",
             pt, ct, cached, message_ts or None))
        con.commit()
        con.close()
    except Exception:
        pass


def backfill_estimated_usage() -> int:
    """Insert estimated ai_usage rows for historical decisions logged before
    real token logging existed, so Metrics tells one consistent story.

    Estimates from text size (~4 chars/token), one estimate per counted
    message, real-logged messages untouched, guarded by a settings key +
    message_ts dedupe. Idempotent, never raises; returns rows added.
    """
    try:
        if get_setting("metrics_backfill"):
            return 0
        sp = get_setting("system_prompt", "") or ""
        prov = get_setting("active_provider", "") or ""
        providers = get_setting("providers", {})
        model = ""
        if isinstance(providers, dict):
            model = (providers.get(prov) or {}).get("model", "") or ""
        ph = ",".join("?" for _ in FIRE_ACTIONS)
        con = _conn()
        try:
            rows = con.execute(
                "SELECT ts, text, classification, created_at FROM decisions "
                f"WHERE classification IS NOT NULL AND action NOT IN ({ph}) "
                "AND ts NOT IN (SELECT message_ts FROM ai_usage "
                "WHERE message_ts IS NOT NULL)",
                (*FIRE_ACTIONS,)).fetchall()
            n = 0
            for r in rows:
                pt = max(1, (len(sp) + len(r["text"] or "")
                             + EST_PROMPT_OVERHEAD_CHARS) // 4)
                ct = max(1, len(r["classification"] or "") // 4)
                con.execute(
                    "INSERT INTO ai_usage(created_at,provider,model,purpose,"
                    "prompt_tokens,completion_tokens,cached_tokens,estimated,"
                    "message_ts) VALUES(?,?,?,?,?,?,0,1,?)",
                    (r["created_at"], prov, model, "classify", pt, ct, r["ts"]))
                n += 1
            # Mark done BEFORE commit so a failure leaves no half-state
            # (rows uncommitted -> next run redoes them, deduped)
            con.execute(
                "INSERT INTO settings(key,value) VALUES('metrics_backfill',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps("v1"),))
            con.commit()
            return n
        finally:
            con.close()
    except Exception:
        return 0


def period_start(period: str) -> float:
    """Epoch seconds where the named period begins (local-time buckets).
    "week" = this week's Sunday 00:00 local (Sunday-through-Saturday week)."""
    now = time.time()
    if period == "week":
        t = time.localtime(now)
        # tm_wday: Monday=0 ... Sunday=6. For a Sunday-start week subtract
        # (tm_wday + 1) % 7: Sunday subtracts 0 (today IS the start), Monday
        # subtracts 1 (yesterday's Sunday), Saturday subtracts 6. mktime
        # normalizes day<1 backwards across month/year boundaries.
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday - (t.tm_wday + 1) % 7,
                            0, 0, 0, 0, 0, -1))
    if period == "7d":
        return now - 7 * 86400
    if period == "30d":
        return now - 30 * 86400
    if period == "month":
        t = time.localtime(now)
        return time.mktime((t.tm_year, t.tm_mon, 1, 0, 0, 0, 0, 0, -1))
    if period == "all":
        return 0.0
    # default "today": local midnight
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def metrics_summary(since: float) -> dict:
    """All aggregations for the Metrics tab: messages sent to the AI, token
    totals, per-purpose breakdown, per-day chart buckets, and expected
    DeepSeek cost split peak/off-peak. Cost computed at QUERY time from
    logged tokens — never stored.
    """
    ph = ",".join("?" for _ in FIRE_ACTIONS)
    con = _conn()
    try:
        messages = con.execute(
            "SELECT COUNT(*) FROM decisions WHERE created_at >= ? "
            f"AND action NOT IN ({ph})", (since, *FIRE_ACTIONS)).fetchone()[0]
        totals = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(prompt_tokens),0), "
            "COALESCE(SUM(completion_tokens),0), COALESCE(SUM(cached_tokens),0), "
            "COALESCE(SUM(estimated),0) "
            "FROM ai_usage WHERE created_at >= ?", (since,)).fetchone()
        rows = con.execute(
            "SELECT purpose, model, prompt_tokens, completion_tokens, "
            "cached_tokens, created_at FROM ai_usage WHERE created_at >= ?",
            (since,)).fetchall()
        purposes = con.execute(
            "SELECT purpose, COUNT(*), COALESCE(SUM(prompt_tokens),0), "
            "COALESCE(SUM(completion_tokens),0) FROM ai_usage "
            "WHERE created_at >= ? GROUP BY purpose ORDER BY COUNT(*) DESC",
            (since,)).fetchall()
    finally:
        con.close()

    peak = offpeak = 0.0
    pro_peak = pro_offpeak = 0.0
    pcost: dict[str, float] = {}
    days: dict[str, dict] = {}
    # "what if this traffic ran on X" flat rates; only DeepSeek has peak windows
    pcost_by_provider = {p: 0.0 for p in pricing.PROVIDER_RATES}
    for r in rows:
        # Price at PROCESSED (review) time, not message send time; epochs are
        # absolute and pricing.is_peak() converts to UTC so local timezone
        # never affects the split.
        epoch = r["created_at"]
        usd = pricing.call_cost_usd(r["model"], r["prompt_tokens"],
                                    r["completion_tokens"], r["cached_tokens"],
                                    epoch)
        # Hypothetical DeepSeek Pro tier, same peak/off-peak split.
        pro_usd = pricing.tier_cost_usd("pro", r["prompt_tokens"],
                                        r["completion_tokens"], r["cached_tokens"],
                                        epoch)
        if pricing.is_peak(epoch):
            pro_peak += pro_usd
        else:
            pro_offpeak += pro_usd
        for pname in pcost_by_provider:
            pcost_by_provider[pname] += pricing.provider_cost_usd(
                pname, r["prompt_tokens"], r["completion_tokens"],
                r["cached_tokens"])
        if pricing.is_peak(epoch):
            peak += usd
        else:
            offpeak += usd
        # Same pricing basis per purpose so rows add up to the headline cost.
        pcost[r["purpose"]] = pcost.get(r["purpose"], 0.0) + usd
        # Local day matching the period dropdown.
        key = time.strftime("%Y-%m-%d", time.localtime(epoch))
        d = days.setdefault(key, {"day": key, "calls": 0, "prompt_tokens": 0,
                                  "completion_tokens": 0, "cost_peak": 0.0,
                                  "cost_offpeak": 0.0})
        d["calls"] += 1
        d["prompt_tokens"] += r["prompt_tokens"] or 0
        d["completion_tokens"] += r["completion_tokens"] or 0
        if pricing.is_peak(epoch):
            d["cost_peak"] += usd
        else:
            d["cost_offpeak"] += usd

    for d in days.values():
        d["cost_peak"] = round(d["cost_peak"], 6)
        d["cost_offpeak"] = round(d["cost_offpeak"], 6)

    return {
        "messages_sent": messages,
        "ai_calls": totals[0],
        "estimated_calls": totals[4],
        "prompt_tokens": totals[1],
        "completion_tokens": totals[2],
        "cached_tokens": totals[3],
        "cost_peak": round(peak, 6),
        "cost_offpeak": round(offpeak, 6),
        "cost_total": round(peak + offpeak, 6),
        # "what if this ran on the Pro tier" box
        "cost_pro_peak": round(pro_peak, 6),
        "cost_pro_offpeak": round(pro_offpeak, 6),
        "cost_pro_total": round(pro_peak + pro_offpeak, 6),
        # "what if this traffic ran on X" boxes (flat rates)
        "cost_providers": {p: round(v, 6) for p, v in pcost_by_provider.items()},
        "by_day": sorted(days.values(), key=lambda d: d["day"]),
        "by_purpose": [
            {"purpose": p["purpose"], "calls": p[1], "prompt_tokens": p[2],
             "completion_tokens": p[3],
             "cost": round(pcost.get(p["purpose"], 0.0), 6)}
            for p in purposes],
    }