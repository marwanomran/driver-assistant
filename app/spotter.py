"""Spotter TMS connector — original module path (app.spotter).

Split per docs/refactor/analysis/04-integrations.md §4:277: the client +
request layer live in `app/integrations/tms.py`, the pure view/slim helpers
in `app/integrations/tms_views.py`. This facade re-exports the SAME objects
(no wrappers, no subclasses, no re-binding) so every existing import path
and monkeypatch seam keeps working (03-TARGET §4 rule 3):

- consumers do `from . import spotter` (server, mcp_server, knowledge_agent);
- tests patch the class on the module object (`knowledge_agent.spotter.SpotterClient`)
  and class attributes through the facade (`spotter.SpotterClient.login`) —
  both hit the one class defined in tms.py;
- `spotter._VIEWS` / `spotter.view_fields` / `spotter.row_matches` stay
  reachable by name (mcp_server.py:259,263; tests/test_spotter.py).

The baseline's module-level `from . import db` (78) is now lazy at call time
inside SpotterClient (04-integrations §3.2), so `spotter.db` is no longer a
module attribute; no consumer reads it (verified by grep).
"""
from .integrations.tms import (
    BASE_URL,
    COMPANY_IDS_HINT,
    RETRIES,
    TIMEOUT_S,
    SpotterClient,
    SpotterError,
)
from .integrations.tms_views import (
    _PO_FIELDS,
    _STATEMENT_FIELDS,
    _VIEWS,
    _contains,
    _d,
    _nested,
    _slim_po,
    _slim_statement,
    _today,
    adjustment_view,
    assignment_view,
    driver_view,
    load_view,
    po_view,
    row_matches,
    toll_view,
    trailer_view,
    truck_view,
    view_fields,
)