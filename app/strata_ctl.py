"""Thin facade for the original module path `app.strata_ctl`.

The implementation lives in `app/integrations/strata_ctl.py`; this module
re-exports every symbol (same objects, no wrappers) so all call sites and
test patch surfaces keep resolving through the original import path:
`server.py` reads `strata_ctl.snapshot` / `.ACTIONS` / `.start_action` at
call time, and `tests/test_strata_ctl.py:330,396` reassign
`strata_ctl.start_action` — the facade attribute must BE the implementation
function object (03-TARGET-STRUCTURE §4 rule 1; 04-integrations §4:279).
`_lock`/`_state` stay module globals with call-time reads (05-RISKS hazard 5).
"""
from .integrations.strata_ctl import (
    ACTIONS,
    StrataCtlError,
    snapshot,
    parse_profiles,
    discover_profile,
    start_action,
    _wait_idle,
    _NO_WINDOW,
    _TIMEOUTS,
    _lock,
    _state,
    _MESSAGES,
    _run,
    _first_json,
    _model_of,
    _state_of,
    _log,
    _phase,
    _finish,
    _step,
    _worker,
)

__all__ = [
    "ACTIONS", "StrataCtlError", "snapshot", "parse_profiles",
    "discover_profile", "start_action", "_wait_idle",
    "_NO_WINDOW", "_TIMEOUTS", "_lock", "_state", "_MESSAGES",
    "_run", "_first_json", "_model_of", "_state_of",
    "_log", "_phase", "_finish", "_step", "_worker",
]
