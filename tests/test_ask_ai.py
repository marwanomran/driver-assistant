"""Tests for the Ask AI flow (read-only Q&A over the vault + Slack search).

Exercises the real /api/knowledge/ask endpoint, knowledge_agent.run_ask and
SlackReadOnlyClient.search in-process with stubbed providers: no port, no
network, no real model. Throwaway DATA_DIR so the real vault and DB are
never touched.

Scenarios:
  A: endpoint — agent answers from the vault; sources cite the card; the
     vault is NOT written; steps broadcast tagged with the review_id
  B: endpoint — vault miss -> search_slack; sources cite the Slack message
  C: read-only gate — a create_card call is refused, nothing is saved
  D: ask mode offers exactly the read tools + search_slack (no write tools)
  E: endpoint — empty question / decision-model provider -> 400
  F: slack_client.search — compact rows + permalink; one side failing
     never breaks the other

Run: python -m pytest tests/test_ask_ai.py -q  (or: python tests/test_ask_ai.py)
"""
import asyncio
import json
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import — knowledge.VAULT_DIR derives from it.
_tmp = tempfile.mkdtemp(prefix="da_ask_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx

from app import db  # noqa: E402

db.init_db()

from app import knowledge, knowledge_agent, server, slack_client  # noqa: E402
from app.pipeline import pipeline  # noqa: E402


def _fresh_vault():
    """Point the module at a clean empty vault dir."""
    d = tempfile.mkdtemp(prefix="da_ask_vault_", dir=_tmp)
    knowledge.VAULT_DIR = d
    return knowledge.ensure_vault()


class StubTools:
    """Stand-in for knowledge_agent.chat_tools: returns scripted assistant
    messages in order; once the script is empty, ends the loop cleanly."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def __call__(self, acfg, messages, tools, temperature=0.0,
                       timeout=None, tool_choice="auto", out=None, **kw):
        self.calls.append({"messages": messages, "tools": tools})
        if self.script:
            return self.script.pop(0)
        return {"content": "", "tool_calls": []}


def _tc(name, args, call_id="call_1"):
    """One OpenAI-format tool_call."""
    return {"id": call_id, "type": "function",
            "function": {"name": name,
                         "arguments": args if isinstance(args, str)
                         else json.dumps(args)}}


def _text_turn(content):
    return {"content": content, "tool_calls": []}


def _make_card(title, category="Dispatch", channel="Reefer 22933"):
    card = knowledge.validate_card({
        "title": title, "category": category, "tags": [],
        "lessons": [f"Remember: {title}"],
    })
    card["id"] = "case-" + knowledge.slugify(title)
    card["channel"] = channel
    knowledge.save_card(card)
    return card


async def _ask(client, question="How long is a reefer hold?", rid=None):
    body = {"question": question}
    if rid:
        body["review_id"] = rid
    return await client.post("/api/knowledge/ask", json=body)


async def _main():
    _real_cfg = pipeline.provider_cfg
    _real_fallback = pipeline.provider_fallback_enabled
    _real_tools = knowledge_agent.chat_tools
    _real_ws = pipeline._workspace_info
    _real_search = slack_client.SlackReadOnlyClient.search
    _real_token = pipeline.slack_token
    pipeline.provider_cfg = lambda: {"kind": "chat", "label": "stub"}
    pipeline.provider_fallback_enabled = lambda: False

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://127.0.0.1:8000") as client:
        # ---- A: endpoint — the agent answers from the vault; the card is
        #      cited as a source; NOTHING is written (read-only)
        _fresh_vault()
        _make_card("Reefer hold at dock for 10 minutes")
        before = len(knowledge.list_cards())
        captured = []
        real_pt = server.feed.publish_transient

        async def pt(kind, message, data):
            captured.append((kind, data))

        server.feed.publish_transient = pt
        try:
            stub = StubTools([
                {"content": "", "tool_calls": [_tc("search_cards",
                                                  {"query": "reefer hold"},
                                                  "c1")]},
                _text_turn("Hold a reefer at the dock for 10 minutes and "
                           "check the unit before moving the trailer."),
            ])
            knowledge_agent.chat_tools = stub
            r = await _ask(client, rid="ask-test-a")
            j = r.json()
            assert r.status_code == 200 and j.get("ok"), j
            assert "10 minutes" in j["answer"], j
            assert j.get("review_id") == "ask-test-a", j
            types = [s["type"] for _, d in captured for s in [d["step"]]]
            assert "tool" in types and types[-1] == "final", types
            assert all(d.get("review_id") == "ask-test-a" for _, d in captured)
            # the cited card appears as a source
            assert any(s["type"] == "card"
                       for s in j["sources"]), j["sources"]
            # read-only: vault untouched, no changelog entries
            assert len(knowledge.list_cards()) == before, "vault was written!"
            assert not knowledge.read_changelog(), "changelog was written!"
            kinds = {e["kind"] for e in db.load_feed_events(500)}
            assert "review-step" not in kinds, kinds
            print("A ok: answered from the vault; card cited; nothing written")
        finally:
            server.feed.publish_transient = real_pt

        # ---- B: endpoint — vault miss -> search_slack; message cited
        _fresh_vault()
        db.set_setting("slack_token", "xoxb-test-token")

        async def fake_ws(c):
            return {"domain": "https://example.slack.com", "team_id": "T1"}

        async def fake_search(self, query, count=8, domain=""):
            return {
                "messages": [{"text": "hold at dock 10 min",
                              "channel_id": "C9", "channel_name": "ops",
                              "ts": "1734500000.000200",
                              "permalink": "https://example.slack.com/"
                                           "archives/C9/p1734500000000200"}],
                "files": [{"title": "hold policy", "name": "hold.pdf",
                           "type": "pdf",
                           "permalink": "https://files.example/hold.pdf"}],
                "errors": [],
            }

        pipeline._workspace_info = fake_ws
        slack_client.SlackReadOnlyClient.search = fake_search
        try:
            stub = StubTools([
                {"content": "", "tool_calls": [_tc("search_cards",
                                                  {"query": "zzz"}, "c1")]},
                {"content": "", "tool_calls": [_tc("search_slack",
                                                  {"query": "reefer hold"},
                                                  "c2")]},
                _text_turn("Slack says: hold at the dock for 10 minutes."),
            ])
            knowledge_agent.chat_tools = stub
            r = await _ask(client, question="What is the hold policy?")
            j = r.json()
            assert r.status_code == 200 and j.get("ok"), j
            assert "10 minutes" in j["answer"], j
            stypes = {s["type"] for s in j["sources"]}
            assert stypes == {"slack_message", "slack_file"}, j["sources"]
            msg = [s for s in j["sources"] if s["type"] == "slack_message"][0]
            assert msg["permalink"].endswith("/p1734500000000200"), msg
            print("B ok: vault miss -> Slack search; message + file cited")
        finally:
            pipeline._workspace_info = _real_ws
            slack_client.SlackReadOnlyClient.search = _real_search
            db.set_setting("slack_token", "")

        # ---- C: read-only gate — a create_card call is refused, nothing
        #      is saved even though the model tried
        _fresh_vault()
        stub = StubTools([
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Sneaky card", "category": "Dispatch",
                         "tags": [], "lessons": ["L"]}}, "c1")]},
            _text_turn("Could not write — answering instead: hold 10 minutes."),
        ])
        knowledge_agent.chat_tools = stub
        result = await knowledge_agent.run_ask(
            {"kind": "chat"}, "how long is the hold?", "tester")
        assert knowledge.read_card("case-sneaky-card") is None
        assert not knowledge.read_changelog()
        assert "read-only mode" in result["transcript"], result["transcript"]
        assert "writes" not in result, result.keys()  # ask mode never writes
        print("C ok: write tool refused in ask mode; vault untouched")

        # ---- D: ask mode offers exactly the read tools + search_slack
        _fresh_vault()
        stub = StubTools([_text_turn("no tools here")])
        knowledge_agent.chat_tools = stub
        await knowledge_agent.run_ask({"kind": "chat"}, "q", "tester")
        names = [t["function"]["name"] for t in stub.calls[0]["tools"]]
        assert names == ["search_cards", "read_card", "list_cards",
                         "search_slack"], names
        print("D ok: only read tools + search_slack are offered")

        # ---- E: endpoint guards — empty question / decision provider -> 400
        r = await _ask(client, question="   ")
        assert r.status_code == 400, r.status_code
        pipeline.provider_cfg = lambda: {"kind": "decision", "label": "Jev"}
        r = await _ask(client, question="anything")
        assert r.status_code == 400, r.status_code
        pipeline.provider_cfg = _real_cfg
        print("E ok: empty question and decision model are refused")

        # ---- F: slack_client.search — compact rows + permalink; one side
        #      failing never breaks the other
        sc = slack_client.SlackReadOnlyClient("xoxb-test-token")

        async def fake_call(c, method, params):
            if method == "search.messages":
                return {"ok": True, "messages": {"matches": [
                    {"text": "driver reported reefer alarm " * 40,
                     "channel": {"id": "C1", "name": "ops"},
                     "ts": "1734500000.000100"}]}}
            if method == "search.files":
                raise RuntimeError("missing_scope")
            raise RuntimeError(f"unexpected method {method}")

        sc._call_method = fake_call
        data = await sc.search("reefer", count=5,
                               domain="https://example.slack.com")
        # files side failed -> its error is reported; messages side is intact
        assert data["errors"] == ["files: missing_scope"], data
        m = data["messages"][0]
        assert m["channel_id"] == "C1" and m["channel_name"] == "ops"
        assert m["permalink"] == ("https://example.slack.com/archives/"
                                  "C1/p1734500000000100"), m
        assert len(m["text"]) <= 400, len(m["text"])
        assert data["files"] == []
        assert data["errors"] and "messages" not in data["errors"][0], data
        print("F ok: search returns compact rows; file-side failure "
              "surfaced in errors only")

    pipeline.provider_cfg = _real_cfg
    pipeline.provider_fallback_enabled = _real_fallback
    knowledge_agent.chat_tools = _real_tools
    pipeline._workspace_info = _real_ws
    slack_client.SlackReadOnlyClient.search = _real_search
    pipeline.slack_token = _real_token
    print("\nAll Ask AI tests passed.")


def test_ask_ai():
    asyncio.run(_main())


if __name__ == "__main__":
    test_ask_ai()