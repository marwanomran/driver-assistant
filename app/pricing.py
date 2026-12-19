"""DeepSeek pricing for the Metrics tab (USD per 1M tokens).

Rates verified against api-docs.deepseek.com (Dec 2026):

                       deepseek-flash        deepseek-v4-pro
  input (cache hit)    $0.003 / $0.006       $0.022 / $0.044
  input (cache miss)   $0.15  / $0.30        $0.66  / $1.32
  output               $0.60  / $1.20        $1.98  / $3.96
                       (off-peak / peak)

Peak hours are 01:00–04:00 and 06:00–10:00 UTC, Monday through Friday
(excluding Chinese public holidays — not modelled here). Everything else
is off-peak at half rate. Legacy names (deepseek-v4-flash,
deepseek-v4-flash-vision-exp) are billed at the Flash rates.

The active provider may be local (free), so these numbers are a hypothetical
"what this traffic would cost on DeepSeek" estimate, computed at query time
from logged token counts — never stored.
"""
from datetime import datetime, timezone

# (off-peak, peak) USD per 1M tokens
RATES = {
    "flash": {"hit": (0.003, 0.006), "miss": (0.15, 0.30), "out": (0.60, 1.20)},
    "pro":   {"hit": (0.022, 0.044), "miss": (0.66, 1.32), "out": (1.98, 3.96)},
}
DEFAULT_FAMILY = "flash"
PEAK_HOURS_UTC = frozenset({1, 2, 3, 6, 7, 8, 9})


def is_peak(epoch: float) -> bool:
    """True when `epoch` falls in a DeepSeek peak window (UTC)."""
    dt = datetime.fromtimestamp(epoch, timezone.utc)
    return dt.weekday() < 5 and dt.hour in PEAK_HOURS_UTC


def family_for(model: str) -> str:
    """Map a model name to a pricing family. Unknown names bill as Flash
    (DeepSeek's default/budget tier); legacy flash names bill as Flash too."""
    m = str(model or "").lower()
    if "pro" in m:
        return "pro"
    return DEFAULT_FAMILY


def tier_cost_usd(family: str, prompt_tokens: int, completion_tokens: int,
                  cached_tokens: int, epoch: float) -> float:
    """Expected USD cost of ONE call on a specific DeepSeek tier ("flash" or
    "pro"), priced at `epoch`'s peak/off-peak window. Used both for the actual
    model's cost and for the "what if this ran on the other tier" box."""
    r = RATES[family if family in RATES else DEFAULT_FAMILY]
    i = 1 if is_peak(epoch) else 0
    cached = max(0, min(int(cached_tokens or 0), int(prompt_tokens or 0)))
    miss = max(0, int(prompt_tokens or 0) - cached)
    return (cached * r["hit"][i] + miss * r["miss"][i]
            + int(completion_tokens or 0) * r["out"][i]) / 1_000_000


def call_cost_usd(model: str, prompt_tokens: int, completion_tokens: int,
                  cached_tokens: int, epoch: float) -> float:
    """Expected USD cost of ONE call made at `epoch` (its own peak/off-peak
    window determines the rates). `prompt_tokens` includes cached tokens
    (OpenAI convention), so the miss count is prompt - cached."""
    return tier_cost_usd(family_for(model), prompt_tokens, completion_tokens,
                         cached_tokens, epoch)


# Other cloud providers, for the Metrics tab's "what if I ran this traffic on
# X" comparison boxes. USD per 1M tokens, flat rates (no peak/off-peak windows
# like DeepSeek). Cached input bills at each provider's cache-read rate;
# `prompt_tokens` again includes cached tokens. Rates checked Dec 2026:
#   qwen   — qwen-plus tier on Alibaba Model Studio ($0.40 in / $1.20 out,
#            cache read $0.04). qwen-max is ~4x, qwen-turbo ~10x cheaper.
#   kimi   — K3 flagship tier on platform.kimi.ai ($3.00 in / $15.00 out,
#            cache hit $0.30). K2.6 is ~3x cheaper ($0.95 / $4.00).
#   claude — Sonnet 4.5 on the Anthropic API ($3.00 in / $15.00 out,
#            cache read $0.30). Haiku 4.5 is ~3x cheaper ($1 / $5).
#   kimi_k2 / claude_opus — extra comparison tiers: Kimi K2.6 (still served
#            until Moonshot retires the K2 series end of Dec 2026; K2.5 was
#            retired 31 Aug 2026) and Claude Opus 4.5/4.6.
PROVIDER_RATES = {
    "qwen":        {"in": 0.40, "out": 1.20,  "cache": 0.04},
    "kimi":        {"in": 3.00, "out": 15.00, "cache": 0.30},
    "claude":      {"in": 3.00, "out": 15.00, "cache": 0.30},
    "kimi_k2":     {"in": 0.95, "out": 4.00,  "cache": 0.16},
    "claude_opus": {"in": 5.00, "out": 25.00, "cache": 0.50},
}


def provider_cost_usd(provider: str, prompt_tokens: int, completion_tokens: int,
                      cached_tokens: int) -> float:
    """Expected USD cost of ONE call on a flat-rate provider (qwen/kimi/claude).
    Unknown providers bill as the cheapest (qwen) so the box never crashes."""
    r = PROVIDER_RATES.get(provider, PROVIDER_RATES["qwen"])
    cached = max(0, min(int(cached_tokens or 0), int(prompt_tokens or 0)))
    miss = max(0, int(prompt_tokens or 0) - cached)
    return (cached * r["cache"] + miss * r["in"]
            + int(completion_tokens or 0) * r["out"]) / 1_000_000
