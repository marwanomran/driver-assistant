"""Thin facade: the ORIGINAL `app.hub` import path.

The implementation lives at `app/integrations/hub_store.py` (move + facade —
03-TARGET-STRUCTURE.md §2:91, analysis/04-integrations.md §4:281). Every name
below is re-exported as the SAME object from the implementation module — no
wrappers, no copies — because every test patch surface (`hub.HUB_DIR`,
`hub.legacy_hub_dir`, plus the private `_path`/`_read_json`/`_write_json`
seams the tests reach through this path) and every call-site resolution
(`server`, `desktop`, the hub routes) patches / reads module attributes at
THIS path at call time (03 §4 rules 1+5; 05-RISKS R-HUBDIR / R-GLOBALS).

The implementation resolves its internal path globals and cross-calls (e.g.
`migrate_legacy_hub` -> `legacy_hub_dir`, `_path` -> `HUB_DIR`) through this
module at call time (sys.modules lookup — the `app/db/_schema_done` /
`integrations/hub_host` `_seam` pattern), so a reassignment made HERE
(`hub.HUB_DIR = tmp`, `hub.legacy_hub_dir = fake`) is honored THERE too:
semantics identical to the single-module baseline.
"""
from .integrations.hub_store import (
    HUB_DIR,
    LEGACY_HUB_SUBDIR,
    _MIGRATION_FLAG,
    SESSION_TTL_SECONDS,
    _PBKDF2_ROUNDS,
    ROLES,
    ROLE_ORDER,
    _CONTENT_FIELDS,
    hub_mode,
    legacy_hub_dir,
    migrate_legacy_hub,
    _path,
    _read_json,
    _write_json,
    inbox_dir,
    _inbox_path,
    list_users,
    create_user,
    verify_user,
    delete_user,
    _hash_password,
    create_session,
    session_user,
    destroy_session,
    has_role,
    list_machines,
    create_machine,
    machine_by_token,
    revoke_machine,
    content_hash,
    read_inbox,
    list_inbox,
    _write_inbox,
    ingest,
    set_inbox_status,
    inbox_authors,
    pending_updates,
    _card_diff_lines,
    diff_cards,
    _card_tokens,
    find_duplicates,
    hub_state_path,
    read_hub_state,
    write_hub_state,
)

# All 44 baseline symbols (36 functions + 8 module constants), incl. the
# private test seams the suites reach through this path (`_path`, `_read_json`,
# `_write_json`, `_hash_password`, `_inbox_path`, `_write_inbox`,
# `_card_diff_lines`, `_card_tokens`; 05-RISKS R-EXPORT).
__all__ = [
    "HUB_DIR", "LEGACY_HUB_SUBDIR", "_MIGRATION_FLAG", "SESSION_TTL_SECONDS",
    "_PBKDF2_ROUNDS", "ROLES", "ROLE_ORDER", "_CONTENT_FIELDS",
    "hub_mode", "legacy_hub_dir", "migrate_legacy_hub",
    "_path", "_read_json", "_write_json", "inbox_dir", "_inbox_path",
    "list_users", "create_user", "verify_user", "delete_user",
    "_hash_password",
    "create_session", "session_user", "destroy_session", "has_role",
    "list_machines", "create_machine", "machine_by_token", "revoke_machine",
    "content_hash", "read_inbox", "list_inbox", "_write_inbox", "ingest",
    "set_inbox_status", "inbox_authors", "pending_updates",
    "_card_diff_lines", "diff_cards",
    "_card_tokens", "find_duplicates",
    "hub_state_path", "read_hub_state", "write_hub_state",
]