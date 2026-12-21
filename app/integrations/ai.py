"""AI classification client.

Providers are configurable at runtime (stored in SQLite settings):
  - strata / lmstudio             (local, OpenAI-compatible chat)
  - openjev                       (local LM Studio, decision model — System One)
  - deepseek / kimi / qwen        (cloud, OpenAI-compatible chat — need a key)

Chat providers speak the OpenAI /chat/completions protocol. Decision providers
(kind="decision") speak the TypeSafe System One protocol (POST /v1/systemone):
typed questions (noul/choice/score) answered with probabilities — no text
generation. Both paths produce the same classification dict, so routing
(alert / delayed / log) is identical.

Every provider has a `concurrency` loading setting (default 1): at most that
many in-flight requests hit a given model at once, so a loaded model is never
overrun.
"""
import asyncio
import json
import re
from typing import Optional

import httpx


class AIError(RuntimeError):
    pass


# ---------------- concurrency limiting (per loaded model) ----------------

_semaphores: dict[str, asyncio.Semaphore] = {}


def _semaphore(key: str, concurrency: int) -> asyncio.Semaphore:
    """One semaphore per (endpoint, model, concurrency). Default concurrency 1
    keeps requests to a loaded model serialized."""
    sem = _semaphores.get(key)
    if sem is None:
        sem = asyncio.Semaphore(max(1, int(concurrency)))
        _semaphores[key] = sem
    return sem


def _provider_concurrency(provider_cfg: dict) -> int:
    try:
        return max(1, int(provider_cfg.get("concurrency") or 1))
    except (TypeError, ValueError):
        return 1


def _headers(provider_cfg: dict) -> dict:
    headers = {"Content-Type": "application/json"}
    api_key = provider_cfg.get("api_key", "")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _require(provider_cfg: dict) -> tuple[str, str]:
    base_url = (provider_cfg.get("base_url") or "").rstrip("/")
    model = provider_cfg.get("model", "")
    if not base_url or not model:
        raise AIError("AI provider not configured (base_url/model missing)")
    if not provider_cfg.get("api_key") and base_url.startswith("https://"):
        # Cloud provider with no key pasted yet — a request would fail with a
        # confusing provider-side auth error; say what to do instead. Keys are
        # never hardcoded; each install pastes its own in Settings.
        label = provider_cfg.get("label") or "This cloud provider"
        raise AIError(f"{label} has no API key — paste it in Settings "
                      "(this provider's card), then try again.")
    return base_url, model


# ---------------- chat providers ----------------

def _record_usage(provider_cfg: dict, model: str, purpose: str,
                  usage: dict, message_ts: Optional[str]) -> None:
    """Log one AI call's token usage for the Metrics tab. The db import is
    deferred so tests that monkeypatch chat()/chat_tools() never touch it."""
    try:
        from .. import db
        db.log_ai_usage(provider_cfg.get("_provider_name") or "",
                        model, purpose, usage, message_ts)
    except Exception:
        pass


async def chat(provider_cfg: dict, system_prompt: str, user_text: str,
               temperature: float = 0.0, timeout: float = 60.0,
               history: Optional[list[dict]] = None,
               out: Optional[dict] = None,
               purpose: str = "", message_ts: Optional[str] = None) -> str:
    """OpenAI-compatible chat completion. When `out` is a dict, the model's
    hidden reasoning (reasoning_content, emitted by thinking models) is
    captured into out["thinking"] so the UI can show it. Token usage is also
    copied into out["usage"] and logged to the Metrics tab when `purpose` is
    set (empty purpose = caller opted out of metrics, e.g. test scripts)."""
    base_url, model = _require(provider_cfg)
    messages = [{"role": "system", "content": system_prompt}]
    for m in (history or []):
        role = m.get("role")
        if role in ("user", "assistant") and m.get("content"):
            messages.append({"role": role, "content": str(m["content"])})
    messages.append({"role": "user", "content": user_text})
    body = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
    }
    concurrency = _provider_concurrency(provider_cfg)
    key = f"{base_url}|{model}|{concurrency}"
    async with _semaphore(key, concurrency):
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{base_url}/chat/completions", json=body,
                             headers=_headers(provider_cfg))
    if r.status_code != 200:
        raise AIError(f"HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError):
        raise AIError(f"Unexpected response shape: {json.dumps(data)[:300]}")
    if out is not None and isinstance(msg.get("reasoning_content"), str):
        out["thinking"] = msg["reasoning_content"]
    usage = data.get("usage") if isinstance(data, dict) else None
    if isinstance(usage, dict):
        if out is not None:
            out["usage"] = usage
        if purpose:
            _record_usage(provider_cfg, model, purpose, usage, message_ts)
    content = msg.get("content")
    if not content:
        raise AIError(f"Empty model response: {json.dumps(data)[:300]}")
    return content


async def chat_tools(provider_cfg: dict, messages: list, tools: list,
                     temperature: float = 0.0, timeout: float = 120.0,
                     tool_choice: str = "auto",
                     out: Optional[dict] = None,
                     purpose: str = "", message_ts: Optional[str] = None) -> dict:
    """Chat completion with OpenAI tool-calling.

    `messages` is the FULL conversation (system + user + prior assistant
    tool-call turns + tool results). `tools` is the OpenAI function schema
    list. Returns the assistant message as
    {"content": str, "tool_calls": [{"id", "type", "function": {...}}]}.
    Unlike chat(), empty content is fine — a tool-call turn has no text.
    Providers that ignore `tools` simply return content with no tool_calls,
    which callers treat as a plain final answer (graceful degradation).
    """
    base_url, model = _require(provider_cfg)
    body = {
        "model": model,
        "temperature": temperature,
        "messages": messages,
        "tools": tools,
        "tool_choice": tool_choice,
    }
    concurrency = _provider_concurrency(provider_cfg)
    key = f"{base_url}|{model}|{concurrency}"
    async with _semaphore(key, concurrency):
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{base_url}/chat/completions", json=body,
                             headers=_headers(provider_cfg))
    if r.status_code != 200:
        raise AIError(f"HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    try:
        msg = data["choices"][0]["message"]
    except (KeyError, IndexError):
        raise AIError(f"Unexpected response shape: {json.dumps(data)[:300]}")
    if out is not None and isinstance(msg.get("reasoning_content"), str):
        out["thinking"] = msg["reasoning_content"]
    usage = data.get("usage") if isinstance(data, dict) else None
    if isinstance(usage, dict):
        if out is not None:
            out["usage"] = usage
        if purpose:
            _record_usage(provider_cfg, model, purpose, usage, message_ts)
    return {
        "content": msg.get("content") or "",
        "tool_calls": msg.get("tool_calls") or [],
    }


# ---------------- decision providers (Jev / OpenJev, System One) ----------------

VALID_QUESTION_TYPES = ("noul", "choice", "score")


async def decisions(provider_cfg: dict, state, questions: dict,
                    timeout: float = 120.0,
                    purpose: str = "", message_ts: Optional[str] = None) -> dict:
    """Ask a decision model typed questions about `state`.

    POST {base_url}/systemone  (TypeSafe-compatible System One API, served by
    LM Studio for decision models). Returns the `answers` object:
      noul   -> {"noul": probability}
      choice -> {"choice": best option, "probabilities": {...}, "confidence": ..}
      score  -> {"score": weighted level index, "legend": {...}, ...}
    """
    base_url, model = _require(provider_cfg)
    if not isinstance(questions, dict) or not questions:
        raise AIError("No decision questions configured")
    for qid, q in questions.items():
        if not isinstance(q, dict) or q.get("type") not in VALID_QUESTION_TYPES:
            raise AIError(f"Question {qid!r} has invalid type "
                          f"(must be one of {VALID_QUESTION_TYPES})")
        if not q.get("instructions"):
            raise AIError(f"Question {qid!r} has no instructions")

    body = {"model": model, "state": state, "questions": questions}
    concurrency = _provider_concurrency(provider_cfg)
    key = f"{base_url}|{model}|{concurrency}"
    async with _semaphore(key, concurrency):
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(f"{base_url}/systemone", json=body,
                             headers=_headers(provider_cfg))
    if r.status_code == 501:
        raise AIError("The loaded model is not a decision model (HTTP 501). "
                      "Load a Jev/OpenJev decision model in LM Studio "
                      "(Model loading → Load model), not a chat model.")
    if r.status_code != 200:
        raise AIError(f"HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    answers = data.get("answers")
    if not isinstance(answers, dict):
        raise AIError(f"Unexpected /v1/systemone response: {json.dumps(data)[:300]}")
    usage = data.get("usage")
    if isinstance(usage, dict) and purpose:
        # System One usually reports no usage — logged when a server does.
        _record_usage(provider_cfg, model, purpose, usage, message_ts)
    return answers


def classification_from_answers(answers: dict, text: str,
                                thresholds: Optional[dict] = None) -> dict:
    """Convert System One answers into the same classification dict the chat
    path produces, so route_action() and the UI work unchanged."""
    th = thresholds or {}

    def prob(qid: str) -> float:
        try:
            return float(answers.get(qid, {}).get("noul", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def yes(qid: str) -> bool:
        try:
            t = float(th.get(qid, 0.5))
        except (TypeError, ValueError):
            t = 0.5
        return prob(qid) >= t

    alert_now = yes("alert_now")
    requires_attention = yes("requires_attention")

    # Optional score-based escalation (default threshold 4.0 = disabled).
    try:
        urgency_level = answers.get("urgency", {}).get("score")
        esc = float(th.get("urgency_alert_level", 4.0))
        if urgency_level is not None and requires_attention \
                and float(urgency_level) >= esc:
            alert_now = True
    except (TypeError, ValueError):
        pass

    qt = answers.get("query_type", {})
    query_type = qt.get("choice", "") if isinstance(qt, dict) else ""

    urgency = answers.get("urgency", {})
    urgency_score = urgency.get("score") if isinstance(urgency, dict) else None

    parts = []
    if query_type:
        p = (qt.get("probabilities") or {}).get(query_type)
        parts.append(f"query_type={query_type}" + (f" (p={float(p):.2f})" if p is not None else ""))
    parts.append(f"attention p={prob('requires_attention'):.2f}")
    parts.append(f"alert-now p={prob('alert_now'):.2f}")
    if urgency_score is not None:
        parts.append(f"urgency={float(urgency_score):.2f}")

    return {
        "original_message": text,
        "query_type": query_type,
        "requires_attention": "yes" if requires_attention else "no",
        "wait_10_minutes": "yes" if yes("wait_10_minutes") else "no",
        "alert_now": "yes" if alert_now else "no",
        "reasoning": ", ".join(parts),
        "link": "",
        "probabilities": {
            "requires_attention": prob("requires_attention"),
            "wait_10_minutes": prob("wait_10_minutes"),
            "alert_now": prob("alert_now"),
            "query_type_confidence": qt.get("confidence") if isinstance(qt, dict) else None,
            "urgency_score": urgency_score,
        },
        "raw": json.dumps(answers),
    }


def verdict_from_answers(answers: dict, thresholds: Optional[dict] = None) -> dict:
    """Convert thread re-check System One answers into the verdict dict the
    chat path produces (resolved yes/no)."""
    try:
        p = float(answers.get("resolved", {}).get("noul", 0.0) or 0.0)
    except (TypeError, ValueError):
        p = 0.0
    try:
        t = float((thresholds or {}).get("resolved", 0.5))
    except (TypeError, ValueError):
        t = 0.5
    return {
        "resolved": "yes" if p >= t else "no",
        "responded_by": "",  # decision models don't generate text — no name extraction
        "reasoning": f"decision model p(resolved)={p:.2f} vs threshold {t:.2f}",
        "raw": json.dumps(answers),
    }


# ---------------- chat-path parsers (unchanged contract) ----------------

def parse_classification(raw: str) -> dict:
    """Parse the strict line-based output contract.

    Returns dict with: original_message, query_type, requires_attention,
    wait_10_minutes, alert_now, reasoning, link. Mirrors the n8n parser fields.
    """
    def extract(field: str) -> str:
        m = re.search(rf"{re.escape(field)}:\s*(.+?)(?:\n|$)", raw, re.IGNORECASE)
        return m.group(1).strip() if m else ""

    result = {
        "original_message": extract("Original message"),
        "query_type": extract("Query type"),
        "requires_attention": extract("Requires attention").lower(),
        "wait_10_minutes": extract("Wait 10 minutes").lower(),
        "alert_now": extract("Alert now").lower(),
        "reasoning": extract("Reasoning"),
        "link": extract("Link"),
    }
    result["raw"] = raw
    return result


def parse_thread_verdict(raw: str) -> dict:
    """Parse the thread re-check output contract.

    Returns dict with: resolved ('yes'/'no'), responded_by, reasoning, raw.
    """
    def extract(field: str) -> str:
        m = re.search(rf"{re.escape(field)}:\s*(.+?)(?:\n|$)", raw, re.IGNORECASE)
        return m.group(1).strip() if m else ""

    result = {
        "resolved": extract("Resolved").lower(),
        "responded_by": extract("Responded by"),
        "reasoning": extract("Reasoning"),
        "raw": raw,
    }
    return result


def parse_suggestions(raw: str) -> list:
    """Parse AI reply suggestions into a clean list of options.

    Accepts a JSON array (optionally code-fenced) or one option per line.
    Strips numbering/bullets/quotes, dedupes case-insensitively, caps at 8
    options of 300 chars each. Returns [] when nothing usable is found."""
    text = (raw or "").strip()
    # Strip code fences if the model wrapped its answer
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()

    items: list = []
    # First try: a JSON array of strings
    try:
        data = json.loads(text)
        if isinstance(data, list):
            items = [str(x) for x in data]
    except Exception:
        pass
    if not items:
        # Fallback: one option per line
        for line in text.splitlines():
            line = line.strip()
            # Strip leading numbering / bullets / "Option 1:" style prefixes
            line = re.sub(r"^(?:\d+[.)]|[-*•]|\(?[a-z]\)|option\s*\d+\s*[:.)-]?)\s*",
                          "", line, flags=re.IGNORECASE)
            items.append(line)

    out: list = []
    seen = set()
    for item in items:
        item = item.strip().strip('"“”').strip()
        if not item:
            continue
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item[:300])
        if len(out) >= 8:
            break
    return out


def route_action(cls: dict, dry_run: bool) -> str:
    """Decide the action for a classification, same semantics as the n8n flow."""
    if cls.get("alert_now") == "yes":
        # explicit suffix so process_message maps it to real == "alert"
        # (a bare "dry-run" would degrade to "log" and skip alert handling)
        return "dry-run-alert" if dry_run else "alert"
    if cls.get("requires_attention") == "yes" and cls.get("wait_10_minutes") == "yes":
        return "dry-run-delayed" if dry_run else "delayed"
    return "dry-run-log" if dry_run else "log"