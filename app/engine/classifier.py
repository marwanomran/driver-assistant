"""AI classification / verdict layer (baseline `app/pipeline.py:153-160,
249-282, 403-476`).

Canonical definitions of the test seams `_ai_chat` / `_ai_decisions` live
here and are re-exported by `app/pipeline.py`; call sites in this module go
through the `seams` resolver so patches applied on `app.pipeline` win
(02-engine §2.1:121, §2.3:156-157). `_ai_chat`/`_ai_decisions` keep delegating
to `ai_client.chat` / `ai_client.decisions` by attribute lookup, so patches on
the ai_client module itself (tests/test_pipeline.py:115, 191, 1051, …) also
work.
"""
from typing import Optional

from .. import ai_client, knowledge
from ..activity import feed
from ..prompt import DEFAULT_DECISION_QUESTIONS, DEFAULT_THREAD_DECISIONS
from . import seams
from .settings_access import (_decision_questions, _decision_thresholds,
                              _decision_questions_with_rep, thinking_directive)


async def _ai_chat(provider_cfg, system_prompt, user_text, **kw):
    """Indirection so tests can monkeypatch ai_client.chat."""
    return await ai_client.chat(provider_cfg, system_prompt, user_text, **kw)


async def _ai_decisions(provider_cfg, state, questions, **kw):
    """Indirection so tests can monkeypatch ai_client.decisions."""
    return await ai_client.decisions(provider_cfg, state, questions, **kw)


async def _ai_classify(provider_cfg, system_prompt, user_text,
                       thinking: bool = False,
                       message_ts: Optional[str] = None) -> dict:
    """Classify one message. Decision providers (kind='decision') answer typed
    questions with probabilities; chat providers follow the line contract.
    Both return the same classification dict shape. When `thinking` is on, a
    step-by-step directive is appended and the model's hidden reasoning (if
    any) is captured into cls["thinking"] for the activity feed."""
    if provider_cfg.get("kind") == "decision":
        answers = await seams.call_ai_decisions(
            provider_cfg, user_text,
            _decision_questions_with_rep("decision_questions",
                                         DEFAULT_DECISION_QUESTIONS),
            purpose="classify", message_ts=message_ts)
        return ai_client.classification_from_answers(answers, user_text,
                                                    _decision_thresholds())
    out: dict = {}
    sp = system_prompt
    # Knowledge Vault: lessons from user-reviewed messages inform classification
    # (bounded block, fail-safe — an empty or broken vault simply adds nothing).
    kctx = knowledge.knowledge_context(user_text, "classification")
    if kctx:
        sp += "\n\n" + kctx
    if thinking:
        sp += thinking_directive(
            "what does the driver need, which department should act "
            "(Dispatch, Maintenance, ELD, Driver rep), and how urgent is it? "
            "Then give the final answer in the exact format.")
    raw = await seams.call_ai_chat(provider_cfg, sp, user_text, out=out,
                                   purpose="classify", message_ts=message_ts)
    cls = ai_client.parse_classification(raw)
    if out.get("thinking"):
        cls["thinking"] = out["thinking"]
    return cls


class ClassifierMixin:
    """Opt-in auto-fallback wrappers around the AI classification calls."""

    async def _classify_with_fallback(self, user_text: str,
                                      message_ts: Optional[str] = None) -> dict:
        """Classify with opt-in auto-fallback. OFF (default): only the
        selected provider is used, exactly as before. ON: when a provider
        raises AIError, the next enabled provider is tried (each hand-over
        logged in the feed). Every attempt uses that provider's own kind
        (chat vs decision) — both produce the same classification dict."""
        chain = self.enabled_provider_chain()
        if not self.provider_fallback_enabled():
            chain = chain[:1]
        if not chain:
            raise ai_client.AIError("AI provider not configured")
        last: Optional[ai_client.AIError] = None
        for i, (name, cfg) in enumerate(chain):
            try:
                return await _ai_classify(cfg, self.system_prompt(),
                                          user_text,
                                          thinking=self.thinking_enabled(),
                                          message_ts=message_ts)
            except ai_client.AIError as e:
                last = e
                if i + 1 < len(chain):
                    nxt = chain[i + 1][1]
                    await feed.publish(
                        "error",
                        f"{cfg.get('label') or name} failed ({e}) — trying "
                        f"{nxt.get('label') or chain[i + 1][0]}")
        raise last

    async def _verdict_with_fallback(self, user_text: str,
                                     message_ts: Optional[str] = None) -> dict:
        """Thread re-check verdict with the same opt-in auto-fallback rules
        as _classify_with_fallback: decision providers answer typed
        questions, chat providers follow the verdict contract."""
        chain = self.enabled_provider_chain()
        if not self.provider_fallback_enabled():
            chain = chain[:1]
        if not chain:
            raise ai_client.AIError("AI provider not configured")
        last: Optional[ai_client.AIError] = None
        for i, (name, cfg) in enumerate(chain):
            try:
                if cfg.get("kind") == "decision":
                    # NOTE: _decision_questions — NO driver-rep swap; thread
                    # questions never mention the rep (baseline 203-204).
                    answers = await seams.call_ai_decisions(
                        cfg, user_text,
                        _decision_questions("thread_decisions",
                                            DEFAULT_THREAD_DECISIONS),
                        purpose="recheck", message_ts=message_ts)
                    return ai_client.verdict_from_answers(
                        answers, _decision_thresholds())
                sp = self.thread_prompt()
                out: dict = {}
                if self.thinking_enabled():
                    sp += thinking_directive(
                        "read the whole thread and any newer top-level channel "
                        "messages, decide whether the driver's issue was "
                        "answered or fixed, who responded, and whether anything "
                        "is still outstanding. Then give the verdict in the "
                        "exact format.")
                raw = await seams.call_ai_chat(cfg, sp, user_text, out=out,
                                               purpose="recheck",
                                               message_ts=message_ts)
                verdict = ai_client.parse_thread_verdict(raw)
                if out.get("thinking"):
                    verdict["thinking"] = out["thinking"]
                return verdict
            except ai_client.AIError as e:
                last = e
                if i + 1 < len(chain):
                    nxt = chain[i + 1][1]
                    await feed.publish(
                        "error",
                        f"{cfg.get('label') or name} failed ({e}) — trying "
                        f"{nxt.get('label') or chain[i + 1][0]}")
        raise last
