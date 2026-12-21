"""Facade for `app.strata_launch` — implementation moved to
`app/integrations/strata_launch.py` (pure move: leaf module, zero app
imports; 03-TARGET-STRUCTURE §2:89).

This file keeps the original import path as the patch surface: tests patch
`strata_launch.strata_cli / latest_preset / start_background / port_up` as
module attributes here (tests/test_strata_launch.py:161-164), and
`server.py` / `strata_ctl.py` resolve every call through this module at
call time (04-integrations §4:278, §5:295). Every symbol is re-exported as
the SAME object — no wrappers, no copies (03 §4 rule 1).
"""
from .integrations.strata_launch import (
    _CLI_RELS,
    _NO_WINDOW,
    strata_cli,
    parse_base_url,
    port_up,
    parse_presets,
    latest_preset,
    start_background,
)

__all__ = [
    "_CLI_RELS", "_NO_WINDOW",
    "strata_cli", "parse_base_url", "port_up",
    "parse_presets", "latest_preset", "start_background",
]