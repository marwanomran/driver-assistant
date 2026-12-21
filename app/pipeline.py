"""Public facade / monkeypatch surface for the triage engine.

The implementation lives in `app/engine/` (14 modules, 11 `Pipeline` mixins —
02-engine §2.1:109-130). This module keeps the original `app.pipeline` import
path alive: every name `server.py`, `knowledge_agent.py` and the tests reach
through it is re-exported as the SAME object — no wrappers, no copies
(03-TARGET-STRUCTURE §4 rule 1:141; 04-SPLIT-PLAYBOOK §13 item 13:303) — and
`class Pipeline` composes the mixins in the §2.1:130 order. `pipeline` below
is the single engine instance the whole app shares: `server.pipeline is
knowledge_agent.pipeline` must hold (02-engine §2.2:136).

`ai_client` and `db` stay module attributes so their attribute lookup stays
dynamic (02-engine §2.2:145): tests reassign `ai_client.chat` /
`ai_client.decisions` at the original path, and the engine's canonical
`_ai_chat`/`_ai_decisions` seams delegate by attribute lookup at call time.
All three `SlackReadOnlyClient` construction sites (poll_once,
thread_scan_once, _verify_thread) resolve the facade attribute at call time
via `app/engine/seams.py`, so `pl.SlackReadOnlyClient = fake` still
intercepts (02-engine §2.3:155).
"""
from . import ai_client
from . import db
from .slack_client import SlackReadOnlyClient, get_session

from .engine.auth_alerts import (AlertPersistenceMixin, _alert_token_dead,
                                 _auth_dead_error)
from .engine.classifier import (ClassifierMixin, _ai_chat, _ai_decisions)
from .engine.constants import (DEFAULT_DELAY_MINUTES,
                               DEFAULT_MAX_MESSAGES_PER_POLL,
                               DEFAULT_POLL_INTERVAL,
                               DEFAULT_THREAD_SCAN_DEPTH,
                               DEFAULT_THREAD_SCAN_INTERVAL,
                               MAX_POST_ATTEMPTS, QUEUE_CHECK_INTERVAL,
                               THREAD_ACTIVE_WINDOW)
from .engine.context import ContextMixin
from .engine.formatting import (REACTIONS_HINT, _is_driver_message,
                                format_reactions)
from .engine.lifecycle import LifecycleMixin
from .engine.poller import PollerMixin
from .engine.posting import PostingMixin
from .engine.queue import QueueMixin
from .engine.router import RouterMixin
from .engine.settings_access import (DEFAULT_THINKING_EFFORT,
                                     THINKING_EFFORTS, SettingsMixin,
                                     _decision_questions_with_rep,
                                     driver_rep_name, thinking_directive,
                                     thinking_effort)
from .engine.thread_scan import ThreadScanMixin
from .engine.workspace import WorkspaceMixin


class Pipeline(SettingsMixin, ClassifierMixin, ContextMixin, WorkspaceMixin,
               PostingMixin, AlertPersistenceMixin, PollerMixin, ThreadScanMixin,
               RouterMixin, QueueMixin, LifecycleMixin):
    pass


pipeline = Pipeline()