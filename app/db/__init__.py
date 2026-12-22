"""SQLite storage: settings, channels, seen messages, decision log, delayed queue.

All tables are created on first run. Settings are key/value JSON.

This package IS the original `app.db` module path: it re-exports every symbol
(same objects, no wrappers) from the split implementation modules so
`from app import db`, `db.get_setting(...)`, and `db.config.DB_PATH` patching
keep working at the original import path (02-engine §4.1/§4.3, 03 §4 rule 3).
"""
from .. import config
from .. import pricing

# One-shot init guard, process-global. Tests reassign `db._schema_done = False`;
# schema.py reads/writes THIS package attribute via the connection.py helpers
# (02-engine §4.3 option (a)) — that is why the flag lives here, not in schema.
_schema_done = False

from .connection import _conn, _lock
from .schema import (
    _legacy_data_dirs,
    _db_has_schema,
    migrate_legacy_data,
    init_db,
    reset_database,
)
from .settings import get_setting, set_setting, all_settings
from .channels import (
    list_channels,
    active_channels,
    add_channel,
    set_channel_driver,
    set_channel_deactivated,
    remove_channel,
)
from .seen import is_seen, mark_seen
from .decisions import log_decision, recent_decisions, FIRE_ACTIONS
from .usage import (
    log_ai_usage,
    backfill_estimated_usage,
    period_start,
    metrics_summary,
    EST_PROMPT_OVERHEAD_CHARS,
)
from .queue import (
    enqueue_delayed,
    pending_delayed,
    mark_queue,
    bump_queue_attempts,
    cancel_delayed_for_message,
)
from .alerts import (
    create_alert,
    get_alert,
    list_alerts,
    unacked_count,
    has_unacked_alert,
    acknowledge_alert,
    acknowledge_all_alerts,
    acknowledge_task_alerts,
    clear_alerts,
    prune_old_alerts,
)
from .feed import (
    save_feed_event,
    load_feed_events,
    prune_feed_events,
    upsert_bubble,
    delete_bubble,
    load_bubbles,
    prune_bubbles,
)
from .tasks import (
    create_task,
    get_task,
    list_tasks,
    finish_task,
    add_flags,
    task_flags,
    running_task,
    recover_interrupted,
)

# All 46 baseline symbols (42 functions + 4 constants) + the `config`/`pricing`
# module attrs tests rely on.
__all__ = [
    "config", "pricing",
    "_schema_done", "_lock", "_conn",
    "_legacy_data_dirs", "_db_has_schema", "migrate_legacy_data",
    "init_db", "reset_database",
    "get_setting", "set_setting", "all_settings",
    "list_channels", "active_channels", "add_channel", "set_channel_driver",
    "set_channel_deactivated", "remove_channel",
    "is_seen", "mark_seen",
    "log_decision", "recent_decisions", "FIRE_ACTIONS",
    "log_ai_usage", "backfill_estimated_usage", "period_start",
    "metrics_summary", "EST_PROMPT_OVERHEAD_CHARS",
    "enqueue_delayed", "pending_delayed", "mark_queue", "bump_queue_attempts",
    "cancel_delayed_for_message",
    "create_alert", "get_alert", "list_alerts", "unacked_count",
    "has_unacked_alert", "acknowledge_alert", "acknowledge_all_alerts",
    "acknowledge_task_alerts",
    "clear_alerts", "prune_old_alerts",
    "save_feed_event", "load_feed_events", "prune_feed_events",
    "upsert_bubble", "delete_bubble", "load_bubbles", "prune_bubbles",
    # background task storage (Check Tolls)
    "create_task", "get_task", "list_tasks", "finish_task",
    "add_flags", "task_flags", "running_task", "recover_interrupted",
]