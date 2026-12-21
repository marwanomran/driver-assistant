"""Thin facade for the AI client (03-TARGET-STRUCTURE §2:84, §4:146-176;
04-integrations §4:274).

The implementation lives in `app/integrations/ai.py`. This module re-exports
every public name (plus the private helpers tests/callers reach through the
original path) as the SAME objects — no wrappers, no copies — so:

  - callers keep importing the original path: `from . import ai_client` and
    `from .ai_client import ...` (pipeline.py:30, server.py:23/29,
    knowledge_agent.py:29, tests/test_live_strata.py:8);
  - tests reassign `ai_client.chat` / `ai_client.decisions` at the original
    path (tests/test_pipeline.py:115,191,612,782,911-917,1051,1469,1567,
    1677-1715,1794-1858,1951-1994) and the pipeline resolves those module
    attributes at call time (pipeline.py:155,160) — patchable module attrs;
  - tests read `ai_client._provider_concurrency` / `ai_client._semaphore`
    (tests/test_pipeline.py:392-397) — private surface stays exported.
"""
from .integrations.ai import (
    AIError,
    VALID_QUESTION_TYPES,
    _headers,
    _provider_concurrency,
    _record_usage,
    _require,
    _semaphore,
    _semaphores,
    chat,
    chat_tools,
    classification_from_answers,
    decisions,
    parse_classification,
    parse_suggestions,
    parse_thread_verdict,
    route_action,
    verdict_from_answers,
)

__all__ = [
    # The 11 public names (04-integrations §4:274).
    "AIError",
    "chat",
    "chat_tools",
    "decisions",
    "classification_from_answers",
    "verdict_from_answers",
    "parse_classification",
    "parse_thread_verdict",
    "parse_suggestions",
    "route_action",
    "VALID_QUESTION_TYPES",
    # Private module surface preserved at the original import path so every
    # call site/test seam keeps resolving (tests/test_pipeline.py:392-397).
    "_semaphores",
    "_semaphore",
    "_provider_concurrency",
    "_headers",
    "_require",
    "_record_usage",
]