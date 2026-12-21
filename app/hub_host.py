"""Thin facade: the ORIGINAL `app.hub_host` import path.

The implementation lives at `app/integrations/hub_host.py` (pure move —
03-TARGET-STRUCTURE.md §2:92, 04-integrations.md §4:282). Every name below
is re-exported as the SAME object from the implementation module — no
wrappers, no copies — because every test patch surface (`hub_state`,
`_resolve`, `is_hub_host`, plus `local_ipv4_addresses` /
`public_ipv4_address`) and every call-site resolution (`hub.hub_mode`,
`server`, `desktop._hub_autostart`) patches / reads module attributes at
THIS path at call time (hard constraint §13.5; 04-integrations.md §5:295).

The implementation resolves its internal cross-calls (e.g. `hub_state` ->
`is_hub_host`) through this module at call time (sys.modules lookup — the
app/db `_schema_done` pattern), so a patch applied here is honored there
too: semantics identical to the single-module baseline.
"""
from .integrations.hub_host import (
    HUB_PORT,
    _IP_RE,
    _resolve,
    domain_addresses,
    local_ipv4_addresses,
    public_ipv4_address,
    hub_host_match,
    is_hub_host,
    CACHE_TTL_SECONDS,
    _HOST_CACHE,
    hub_state,
    reset_hub_cache,
    hub_listening,
)

# All 13 baseline symbols (11 functions + 2 constants), incl. the private
# test seams `_resolve` / `_IP_RE` / `_HOST_CACHE` (04-integrations §4:282).
__all__ = [
    "HUB_PORT", "_IP_RE", "_resolve", "domain_addresses",
    "local_ipv4_addresses", "public_ipv4_address", "hub_host_match",
    "is_hub_host", "CACHE_TTL_SECONDS", "_HOST_CACHE", "hub_state",
    "reset_hub_cache", "hub_listening",
]
