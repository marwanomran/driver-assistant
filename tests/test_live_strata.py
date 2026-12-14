"""Live smoke test: classify a realistic driver message via Strata (dry-run, read-only)."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ai_client
from app.config import DEFAULT_PROVIDERS
from app.prompt import DEFAULT_SYSTEM_PROMPT

SAMPLES = [
    "[10:14 AM] Mike Torres: any dispatcher got eyes on load 88342? I'm stuck behind a car at the gate",
    "[10:22 AM] Dan Whit: payroll shorted me again this week, third time now",
    "[10:31 AM] Luis Ramirez: headin home tomorrow, let me know when the load drops",
    "[10:40 AM] Sam Lee: cool thanks",  # no-action sample
]


async def main():
    cfg = DEFAULT_PROVIDERS["strata"]
    print(f"Testing against {cfg['base_url']} model={cfg['model']}\n")
    ok = 0
    for text in SAMPLES:
        try:
            raw = await ai_client.chat(cfg, DEFAULT_SYSTEM_PROMPT, text, timeout=60)
            cls = ai_client.parse_classification(raw)
            action = ai_client.route_action(cls, dry_run=True)
            print(f"--- {text[:60]}")
            print(f"    type={cls['query_type']!r} attention={cls['requires_attention']!r} "
                  f"wait10={cls['wait_10_minutes']!r} alertNow={cls['alert_now']!r}")
            print(f"    reasoning: {cls['reasoning'][:90]}")
            print(f"    route (dry-run): {action}")
            ok += 1
        except ai_client.AIError as e:
            print(f"FAILED: {e}")
    print(f"\n{ok}/{len(SAMPLES)} samples classified successfully")


if __name__ == "__main__":
    asyncio.run(main())