"""Tests for the in-app knowledge agent (tool-using review flow).

Exercises the real /api/knowledge/review endpoint and knowledge_agent.run_review
in-process with a stubbed chat_tools provider: no port, no network, no real
model. Throwaway DATA_DIR so the real vault and DB are never touched.

Scenarios:
  A: agent searches then creates a card (changelog carries agent transcript)
  B: agent reads then UPDATES an existing card (old version -> trash)
  C: write cap enforced (3rd write refused, fed back as a tool error)
  D: invalid tool arguments fed back; model recovers with create_card
  E: nudge — model ends without writing, nudge round makes it write
  F: endpoint — agent ignores tools, final text is card JSON (legacy save)
  G: endpoint — agent and legacy both fail -> raw-text fallback card
  H: live step log — on_step emits thinking/tool/result/final in order
  I: live step log — nudge step reported before the recovery round
  J: live step log — a throwing listener cannot fail the review
  K: endpoint — review steps broadcast tagged with the client review_id
  L: publish_transient reaches clients without persisting
  M: manual-add + update endpoints broadcast tagged steps; nothing persisted

Run: python -m pytest tests/test_knowledge_agent.py -q  (or: python tests/test_knowledge_agent.py)
"""
import asyncio
import json
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import — knowledge.VAULT_DIR derives from it.
_tmp = tempfile.mkdtemp(prefix="da_agent_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx

from app import db  # noqa: E402

db.init_db()

from app import knowledge, knowledge_agent, server  # noqa: E402
from app.pipeline import pipeline  # noqa: E402


def _fresh_vault():
    """Point the module at a clean empty vault dir."""
    d = tempfile.mkdtemp(prefix="da_vault_", dir=_tmp)
    knowledge.VAULT_DIR = d
    return knowledge.ensure_vault()


def _make_card(title, category="Dispatch", channel="Reefer 22933"):
    card = knowledge.validate_card({
        "title": title, "category": category, "tags": [],
        "lessons": [f"Remember: {title}"],
    })
    card["id"] = "case-" + knowledge.slugify(title)
    card["channel"] = channel
    knowledge.save_card(card)
    return card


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


class StubChat:
    """Stand-in for server.chat (legacy single-shot path)."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def __call__(self, acfg, system, user, timeout=None, out=None, **kw):
        self.calls.append({"system": system, "user": user})
        return self.replies.pop(0) if self.replies else "{}"


def _tc(name, args, call_id="call_1"):
    """One OpenAI-format tool_call."""
    return {"id": call_id, "type": "function",
            "function": {"name": name,
                         "arguments": args if isinstance(args, str)
                         else json.dumps(args)}}


def _text_turn(content):
    return {"content": content, "tool_calls": []}


async def _review(client, text="Driver said detention fees start at 48 hours.",
                  notes=""):
    return await client.post("/api/knowledge/review",
                             json={"channel_id": "C123", "channel_name": "ops",
                                   "ts": "1734500000.000100", "text": text,
                                   "sender": "marwa", "notes": notes,
                                   "result": {}})


async def _main():
    _real_cfg = pipeline.provider_cfg
    _real_fallback = pipeline.provider_fallback_enabled
    _real_chat = server.chat
    _real_tools = knowledge_agent.chat_tools
    pipeline.provider_cfg = lambda: {"kind": "chat", "label": "stub"}
    pipeline.provider_fallback_enabled = lambda: False

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://127.0.0.1:8000") as client:
        # ---- A: agent searches then creates; changelog carries the transcript
        _fresh_vault()
        stub = StubTools([
            {"content": "", "tool_calls": [_tc("search_cards",
                                              {"query": "detention fee"}, "c1")]},
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Detention fees start at 48 hours",
                         "category": "Dispatch", "tags": [],
                         "lessons": ["Charge detention from hour 48."],
                         "sections": [{"type": "paragraph",
                                      "heading": "Policy",
                                      "content": "Detention fees start at 48h."}]}},
                "c2")]},
            _text_turn("Saved the detention fee card."),
        ])
        knowledge_agent.chat_tools = stub
        r = await _review(client)
        j = r.json()
        assert r.status_code == 200 and j.get("ok"), j
        assert j["card"]["title"] == "Detention fees start at 48 hours", j
        assert j.get("updated") is False, j
        assert knowledge.read_card(j["card"]["id"]) is not None
        entries = knowledge.read_changelog()
        assert entries and entries[0]["action"] == "created", entries
        ai = entries[0].get("ai") or {}
        assert ai.get("shape") == "agent", ai
        assert "search_cards" in (ai.get("response") or ""), ai
        print("A ok: agent searched then created; audit transcript recorded")

        # ---- B: agent reads then UPDATES an existing card; old -> trash
        _fresh_vault()
        old = _make_card("Reefer hold at dock")
        stub = StubTools([
            {"content": "", "tool_calls": [_tc("read_card",
                                              {"card_id": old["id"]}, "c1")]},
            {"content": "", "tool_calls": [_tc("update_card", {
                "card_id": old["id"],
                "card": {"title": "Reefer hold: 10-minute dock check",
                         "category": "Dispatch", "tags": [],
                         "lessons": ["Hold reefer 10 min at dock before calling maintenance."]},
                }, "c2")]},
            _text_turn("Updated the reefer hold card."),
        ])
        knowledge_agent.chat_tools = stub
        r = await _review(client, text="Reefer needs a 10 minute dock check first.")
        j = r.json()
        assert r.status_code == 200 and j.get("ok"), j
        assert j.get("updated") is True, j
        assert j["card"]["id"] == old["id"], j
        assert "10-minute dock check" in j["card"]["title"], j
        saved = knowledge.read_card(old["id"])
        assert saved and "10-minute dock check" in saved.get("title", ""), saved
        trash = [t["id"] for t in knowledge.list_trash()]
        assert old["id"] in trash, trash
        entries = knowledge.read_changelog()
        assert entries and entries[0]["action"] == "updated", entries
        print("B ok: agent updated existing card; old version in trash")

        # ---- C: write cap — 3rd create refused as a tool error
        _fresh_vault()
        stub = StubTools([
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "One", "category": "Dispatch", "tags": [],
                         "lessons": ["L1"]}}, "c1")]},
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Two", "category": "Dispatch", "tags": [],
                         "lessons": ["L2"]}}, "c2")]},
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Three", "category": "Dispatch", "tags": [],
                         "lessons": ["L3"]}}, "c3")]},
            _text_turn("Done."),
        ])
        knowledge_agent.chat_tools = stub
        result = await knowledge_agent.run_review(
            {"kind": "chat"}, "ops", "driver", "split into three",
            {}, "make three cards", "tester", max_writes=2)
        assert len(result["writes"]) == 2, result["writes"]
        # the refused call must appear in the transcript as an error
        assert "write limit reached" in result["transcript"], result["transcript"]
        assert knowledge.read_card("case-three") is None
        print("C ok: write cap enforced (2 of 3 writes saved)")

        # ---- D: invalid tool arguments -> error fed back, model recovers
        _fresh_vault()
        stub = StubTools([
            {"content": "", "tool_calls": [_tc("update_card",
                                              "NOT VALID JSON", "c1")]},
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Recovered card", "category": "Dispatch",
                         "tags": [], "lessons": ["L"]}}, "c2")]},
            _text_turn("Saved after recovering."),
        ])
        knowledge_agent.chat_tools = stub
        result = await knowledge_agent.run_review(
            {"kind": "chat"}, "ops", "driver", "some message", {}, "", "tester")
        assert len(result["writes"]) == 1, result["writes"]
        assert result["writes"][0]["action"] == "created"
        assert "not valid JSON" in result["transcript"], result["transcript"]
        print("D ok: invalid args fed back; model recovered with create_card")

        # ---- E: nudge — no writes after main loop -> nudge round writes
        _fresh_vault()
        stub = StubTools([
            _text_turn("I considered it but wrote nothing."),
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Nudged card", "category": "Dispatch",
                         "tags": [], "lessons": ["L"]}}, "c2")]},
            _text_turn("Saved after the nudge."),
        ])
        knowledge_agent.chat_tools = stub
        result = await knowledge_agent.run_review(
            {"kind": "chat"}, "ops", "driver", "some message", {}, "", "tester")
        assert len(result["writes"]) == 1, result["writes"]
        assert result["writes"][0]["card"]["title"] == "Nudged card"
        print("E ok: nudge round recovered a silent agent")

        # ---- F: endpoint — agent ignores tools; final text is card JSON
        _fresh_vault()
        card_json = json.dumps({
            "title": "Tool-less provider card", "category": "Dispatch",
            "tags": [], "lessons": ["L"], "sections": [],
        })
        knowledge_agent.chat_tools = StubTools([_text_turn(card_json)] * 4)
        legacy = StubChat([card_json])
        server.chat = legacy
        r = await _review(client)
        j = r.json()
        assert r.status_code == 200 and j.get("ok"), j
        assert j["card"]["title"] == "Tool-less provider card", j
        # deterministic case id (legacy save path), not agent-assigned
        expected_id = knowledge.case_card_id("ops", "C123", "1734500000.000100")
        assert j["card"]["id"] == expected_id, j
        print("F ok: tool-less agent degrades to legacy JSON save")

        # ---- G: endpoint — agent junk + legacy junk -> raw-text fallback
        _fresh_vault()
        knowledge_agent.chat_tools = StubTools([_text_turn("blah blah")] * 4)
        legacy = StubChat(["not json at all", "still not json"])
        server.chat = legacy
        r = await _review(client)
        j = r.json()
        assert r.status_code == 200 and j.get("ok"), j
        assert j.get("raw_fallback") is True, j
        assert "detention" in json.dumps(j["card"]).lower(), j
        print("G ok: raw-text fallback preserved the message")

        # ---- H: live step log — on_step sees thinking/tool/result/final,
        #        in order, with no duplicated thinking across rounds
        _fresh_vault()

        class ThinkingStub(StubTools):
            """Scripted stub that also reports provider thinking via out."""
            async def __call__(self, acfg, messages, tools, temperature=0.0,
                               timeout=None, tool_choice="auto", out=None,
                               **kw):
                if out is not None:
                    out["thinking"] = "weighing the driver's note"
                return await super().__call__(acfg, messages, tools,
                                              temperature=temperature,
                                              timeout=timeout,
                                              tool_choice=tool_choice,
                                              out=out, **kw)

        steps = []

        async def record(step):
            steps.append(step)

        knowledge_agent.chat_tools = ThinkingStub([
            {"content": "", "tool_calls": [_tc("search_cards",
                                              {"query": "fee"}, "c1")]},
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Fee card", "category": "Dispatch",
                         "tags": [], "lessons": ["L"]}}, "c2")]},
            _text_turn("Saved."),
        ])
        result = await knowledge_agent.run_review(
            {"kind": "chat"}, "ops", "driver", "msg", {}, "", "tester",
            out={}, on_step=record)
        types = [s["type"] for s in steps]
        assert "thinking" in types and "tool" in types and "result" in types
        assert types[-1] == "final", types
        think_texts = [s["text"] for s in steps if s["type"] == "thinking"]
        assert len(think_texts) == len(set(think_texts)), think_texts
        tools_seen = {s["tool"] for s in steps if s["type"] == "tool"}
        assert tools_seen == {"search_cards", "create_card"}, tools_seen
        assert len(result["writes"]) == 1, result["writes"]
        print("H ok: on_step emitted thinking/tool/result/final in order")

        # ---- I: nudge step reported when the model wrote nothing first
        _fresh_vault()
        steps = []
        knowledge_agent.chat_tools = StubTools([
            _text_turn("Nothing to save."),
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Nudged", "category": "Dispatch",
                         "tags": [], "lessons": ["L"]}}, "c2")]},
            _text_turn("Saved after nudge."),
        ])
        result = await knowledge_agent.run_review(
            {"kind": "chat"}, "ops", "driver", "msg", {}, "", "tester",
            on_step=record)
        types = [s["type"] for s in steps]
        assert "nudge" in types, types
        assert types.index("nudge") < types.index("final"), types
        print("I ok: nudge step reported before the recovery round")

        # ---- J: a throwing on_step listener must not fail the review
        _fresh_vault()

        async def boom(step):
            raise RuntimeError("listener down")

        knowledge_agent.chat_tools = StubTools([
            {"content": "", "tool_calls": [_tc("create_card", {
                "card": {"title": "Safe", "category": "Dispatch",
                         "tags": [], "lessons": ["L"]}}, "c1")]},
            _text_turn("Saved."),
        ])
        result = await knowledge_agent.run_review(
            {"kind": "chat"}, "ops", "driver", "msg", {}, "", "tester",
            on_step=boom)
        assert len(result["writes"]) == 1, result["writes"]
        print("J ok: broken listener did not break the review")

        # ---- K: the endpoint broadcasts review-step frames tagged with the
        #        client's review_id (transient — nothing persisted)
        _fresh_vault()
        captured = []
        real_pt = server.feed.publish_transient

        async def pt(kind, message, data):
            captured.append((kind, data))

        server.feed.publish_transient = pt
        try:
            knowledge_agent.chat_tools = StubTools([
                {"content": "", "tool_calls": [_tc("create_card", {
                    "card": {"title": "Endpoint card", "category": "Dispatch",
                             "tags": [], "lessons": ["L"]}}, "c1")]},
                _text_turn("Saved."),
            ])
            r = await client.post("/api/knowledge/review",
                                  json={"channel_id": "C123",
                                        "channel_name": "ops",
                                        "ts": "1734500000.000900",
                                        "text": "endpoint check",
                                        "sender": "marwa", "notes": "",
                                        "result": {},
                                        "review_id": "rv-test-1"})
            j = r.json()
            assert r.status_code == 200 and j.get("ok"), j
            assert captured, "no review-step frames were published"
            assert all(k == "review-step" for k, _ in captured), captured
            assert all(d.get("review_id") == "rv-test-1" for _, d in captured)
            assert any(d["step"]["type"] == "tool" for _, d in captured)
            # transient frames must NOT land in the persisted feed history
            kinds = {e["kind"] for e in db.load_feed_events(500)}
            assert "review-step" not in kinds, kinds
            print("K ok: steps broadcast live with review_id; nothing persisted")
        finally:
            server.feed.publish_transient = real_pt

        # ---- L: publish_transient itself sends to connected clients only
        class FakeWS:
            def __init__(self):
                self.sent = []

            async def send_text(self, payload):
                self.sent.append(payload)

        ws = FakeWS()
        server.feed._clients.add(ws)
        try:
            await server.feed.publish_transient("review-step", "",
                                                {"review_id": "x",
                                                 "step": {"type": "tool"}})
            assert len(ws.sent) == 1, ws.sent
            frame = json.loads(ws.sent[0])
            assert frame["kind"] == "review-step", frame
            kinds = {e["kind"] for e in db.load_feed_events(500)}
            assert "review-step" not in kinds, kinds
            print("L ok: transient publish reached the client without persisting")
        finally:
            server.feed._clients.discard(ws)

        # ---- M: the manual-add and update endpoints broadcast tagged steps
        _fresh_vault()
        captured = []
        real_pt = server.feed.publish_transient

        async def pt(kind, message, data):
            captured.append((kind, data))

        server.feed.publish_transient = pt
        real_chat2 = server.chat

        async def thinking_chat(acfg, system, user, timeout=None, out=None, **kw):
            if out is not None:
                out["thinking"] = "considering the vault"
            return ('{"title": "Manual card", "category": "Dispatch", '
                    '"tags": [], "lessons": ["L"]}')

        server.chat = thinking_chat
        try:
            r = await client.post("/api/knowledge/manual",
                                  json={"text": "some fact",
                                        "review_id": "mn-test-1"})
            j = r.json()
            assert r.status_code == 200 and j.get("ok"), j
            assert captured, "manual endpoint published no steps"
            assert all(d.get("review_id") == "mn-test-1" for _, d in captured)
            types = [d["step"]["type"] for _, d in captured]
            assert "ask" in types and "thinking" in types, types
            captured.clear()
            old = _make_card("Old card")
            r = await client.post("/api/knowledge/cards/" + old["id"]
                                  + "/update",
                                  json={"notes": "new info",
                                        "review_id": "up-test-1"})
            j = r.json()
            assert r.status_code == 200 and j.get("ok"), j
            assert captured, "update endpoint published no steps"
            assert all(d.get("review_id") == "up-test-1" for _, d in captured)
            types = [d["step"]["type"] for _, d in captured]
            assert "ask" in types and "thinking" in types, types
            # transient frames must NOT land in the persisted feed history
            kinds = {e["kind"] for e in db.load_feed_events(500)}
            assert "review-step" not in kinds, kinds
            print("M ok: manual + update broadcast tagged steps; nothing persisted")
        finally:
            server.feed.publish_transient = real_pt
            server.chat = real_chat2

    pipeline.provider_cfg = _real_cfg
    pipeline.provider_fallback_enabled = _real_fallback
    server.chat = _real_chat
    knowledge_agent.chat_tools = _real_tools
    print("\nAll knowledge-agent tests passed.")


def test_knowledge_agent():
    asyncio.run(_main())


if __name__ == "__main__":
    test_knowledge_agent()