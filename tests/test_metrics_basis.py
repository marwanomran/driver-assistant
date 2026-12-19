"""Tests for the Metrics pricing basis, the "week" period, and per-day chart
buckets. Run: python -m pytest tests -q  (or: python tests/test_metrics_basis.py).

Uses a throwaway DA_DATA_DIR so the real DB is never touched."""
import os
import sys
import tempfile
import time
from datetime import datetime, timezone

# Throwaway data dir BEFORE any app import — config derives DB_PATH from it.
_tmp = tempfile.mkdtemp(prefix="da_basis_")
os.environ["DA_DATA_DIR"] = _tmp
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db, pricing  # noqa: E402


def _fresh():
    """init_db + clear ai_usage so each test starts from an empty table."""
    db.init_db()
    con = db._conn()
    con.execute("DELETE FROM ai_usage")
    con.commit()
    con.close()


def _insert(created_at, message_ts=None, model="deepseek-chat",
            pt=1000, ct=500, cached=0, purpose="classify"):
    con = db._conn()
    con.execute(
        "INSERT INTO ai_usage(created_at,provider,model,purpose,"
        "prompt_tokens,completion_tokens,cached_tokens,estimated,message_ts) "
        "VALUES(?,?,?,?,?,?,?,0,?)",
        (created_at, "test", model, purpose, pt, ct, cached, message_ts))
    con.commit()
    con.close()


def test_pricing_uses_processing_time():
    """Cost is priced at the call's processing time (created_at), NOT the
    message's send time — and the peak window is evaluated in UTC."""
    _fresh()
    # 2026-12-15 is a Tuesday. 02:00 UTC is a DeepSeek peak hour; 13:00 UTC
    # is off-peak. Epochs are absolute, so this holds on any local timezone.
    peak_epoch = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc).timestamp()
    off_epoch = datetime(2026, 12, 15, 13, 0, tzinfo=timezone.utc).timestamp()
    # Row 1: sent during a PEAK hour, processed off-peak -> off-peak price.
    _insert(off_epoch, message_ts=str(peak_epoch))
    # Row 2: sent off-peak, processed during a peak hour -> peak price.
    _insert(peak_epoch, message_ts=str(off_epoch))

    s = db.metrics_summary(min(peak_epoch, off_epoch) - 1)
    one_off = pricing.call_cost_usd("deepseek-chat", 1000, 500, 0, off_epoch)
    one_peak = pricing.call_cost_usd("deepseek-chat", 1000, 500, 0, peak_epoch)
    assert abs(s["cost_offpeak"] - one_off) < 1e-9, s
    assert abs(s["cost_peak"] - one_peak) < 1e-9, s
    print("pricing basis (processing time, UTC) OK")


def test_week_period_starts_sunday():
    _fresh()
    now = time.time()
    start = db.period_start("week")
    assert start <= now
    assert now - start < 7 * 86400
    t = time.localtime(start)
    assert t.tm_wday == 6, t          # Sunday
    assert (t.tm_hour, t.tm_min, t.tm_sec) == (0, 0, 0), t
    print("week period (Sunday 00:00 local, Sunday-Saturday) OK")


def test_by_day_buckets():
    _fresh()
    epoch = time.time()
    _insert(epoch)
    _insert(epoch + 1)
    s = db.metrics_summary(epoch - 1)
    days = s["by_day"]
    assert len(days) == 1, days
    d = days[0]
    assert d["day"] == time.strftime("%Y-%m-%d", time.localtime(epoch))
    assert d["calls"] == 2
    assert d["prompt_tokens"] == 2000
    assert abs((d["cost_peak"] + d["cost_offpeak"]) - s["cost_total"]) < 1e-6
    print("per-day chart buckets OK")


def test_by_purpose_cost():
    """Each purpose row carries the expected cost, priced on the same basis
    (processing time, UTC), and the purpose rows sum to the headline total."""
    _fresh()
    epoch = time.time()
    _insert(epoch, purpose="classify")
    _insert(epoch, purpose="chat", pt=2000)
    s = db.metrics_summary(epoch - 1)
    bp = {x["purpose"]: x for x in s["by_purpose"]}
    assert set(bp) == {"classify", "chat"}, bp
    exp_classify = pricing.call_cost_usd("deepseek-chat", 1000, 500, 0, epoch)
    exp_chat = pricing.call_cost_usd("deepseek-chat", 2000, 500, 0, epoch)
    assert abs(bp["classify"]["cost"] - exp_classify) < 1e-6, bp
    assert abs(bp["chat"]["cost"] - exp_chat) < 1e-6, bp
    assert abs(sum(x["cost"] for x in s["by_purpose"]) - s["cost_total"]) < 1e-6
    print("by-purpose cost OK")


def test_cost_providers():
    """The same tokens priced on the comparison tiers (flat rates, cache-aware)
    plus the hypothetical DeepSeek Pro tier with its peak/off-peak split."""
    _fresh()
    epoch = time.time()
    _insert(epoch, pt=1000, ct=500, cached=0)
    s = db.metrics_summary(epoch - 1)
    cp = s["cost_providers"]
    assert set(cp) == {"qwen", "kimi", "claude", "kimi_k2", "claude_opus"}, cp
    for p in cp:
        exp = pricing.provider_cost_usd(p, 1000, 500, 0)
        assert abs(cp[p] - exp) < 1e-6, (p, cp[p], exp)
    # sanity: Qwen is the cheapest tier for the same tokens
    assert cp["qwen"] < cp["claude"] and cp["qwen"] < cp["kimi"]
    assert cp["qwen"] < cp["kimi_k2"] and cp["qwen"] < cp["claude_opus"]
    # DeepSeek Pro hypothetical: same tokens, Pro rates, same peak split.
    pro_exp = pricing.tier_cost_usd("pro", 1000, 500, 0, epoch)
    assert abs(s["cost_pro_total"] - pro_exp) < 1e-6
    assert abs((s["cost_pro_peak"] + s["cost_pro_offpeak"])
               - s["cost_pro_total"]) < 1e-6
    print("per-provider cost boxes OK")


if __name__ == "__main__":
    test_pricing_uses_processing_time()
    test_week_period_starts_sunday()
    test_by_day_buckets()
    test_by_purpose_cost()
    test_cost_providers()
    print("\nALL METRICS-BASIS TESTS PASSED")