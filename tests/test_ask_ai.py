"""Tests for the Ask AI chat-session flow (read-only vault + Slack search).

Exercises the real /api/ask/chat endpoint, knowledge_agent.run_chat and
SlackReadOnlyClient.search in-process with stubbed providers: no port, no
network, no real model. Throwaway DATA_DIR so the real vault and DB are
never touched.

Scenarios:
  A: endpoint — agent answers from the vault; history turns are replayed;
     sources cite the card; the vault is NOT written; steps broadcast
     tagged with the review_id
  B: endpoint — vault miss -> search_slack; sources cite Slack results
  C: read-only gate — a create_card call is refused, nothing is saved
  D: chat mode offers exactly the read tools + search_slack (no writes)
  E: endpoint guards — empty message without attachments / decision model
     -> 400; attachments-only message is accepted
  F: attachments — image -> vision content part; text inlined; PDF text
     extracted; 8-attachment cap
  G: slack_client.search — compact rows + permalink; one side failing
     never breaks the other

Run: python -m pytest tests/test_ask_ai.py -q  (or: python tests/test_ask_ai.py)
"""
import asyncio
import base64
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


def _pdf_bytes(text):
    """Minimal valid one-page PDF with extractable text (for the PDF case)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
        + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_pos = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n"
            + str(xref_pos).encode() + b"\n%%EOF")
    return bytes(out)


def _img_att(name="shot.png", mime="image/png"):
    raw = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR"
        "42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
    return {"kind": "image", "name": name, "mime": mime,
            "data": base64.b64encode(raw).decode()}


async def _chat(client, message, history=None, attachments=None, rid=None):
    body = {"message": message}
    if history is not None:
        body["history"] = history
    if attachments is not None:
        body["attachments"] = attachments
    if rid:
        body["review_id"] = rid
    return await client.post("/api/ask/chat", json=body)


async def _main():
    _real_cfg = pipeline.provider_cfg
    _real_fallback = pipeline.provider_fallback_enabled
    _real_tools = knowledge_agent.chat_tools
    _real_ws = pipeline._workspace_info
    _real_search = slack_client.SlackReadOnlyClient.search
    pipeline.provider_cfg = lambda: {"kind": "chat", "label": "stub"}
    pipeline.provider_fallback_enabled = lambda: False

    transport = httpx.ASGITransport(app=server.app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://127.0.0.1:8000") as client:
        # ---- A: endpoint — the agent answers from the vault; history turns
        #      are replayed; the card is cited as a source; NOTHING is
        #      written (read-only)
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
            history = [{"role": "user", "content": "What is our reefer "
                                                   "policy?"},
                       {"role": "assistant", "content": "Checking the "
                                                        "vault now."}]
            r = await _chat(client, "How long is a reefer hold?",
                            history=history, rid="ask-test-a")
            j = r.json()
            assert r.status_code == 200 and j.get("ok"), j
            assert "10 minutes" in j["answer"], j
            assert j.get("review_id") == "ask-test-a", j
            types = [s["type"] for _, d in captured for s in [d["step"]]]
            assert "tool" in types and types[-1] == "final", types
            assert all(d.get("review_id") == "ask-test-a" for _, d in captured)
            # history turns replayed before the current message
            sent = stub.calls[0]["messages"]
            roles = [m["role"] for m in sent]
            assert roles[:4] == ["system", "user", "assistant", "user"], roles
            assert sent[1]["content"] == "What is our reefer policy?", sent[1]
            assert sent[2]["content"] == "Checking the vault now.", sent[2]
            # the cited card appears as a source
            assert any(s["type"] == "card"
                       for s in j["sources"]), j["sources"]
            # read-only: vault untouched, no changelog entries
            assert len(knowledge.list_cards()) == before, "vault was written!"
            assert not knowledge.read_changelog(), "changelog was written!"
            kinds = {e["kind"] for e in db.load_feed_events(500)}
            assert "review-step" not in kinds, kinds
            print("A ok: answered from the vault; history replayed; card "
                  "cited; nothing written")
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
            r = await _chat(client, "What is the hold policy?")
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
        result = await knowledge_agent.run_chat(
            {"kind": "chat"}, [], "how long is the hold?", "tester")
        assert knowledge.read_card("case-sneaky-card") is None
        assert not knowledge.read_changelog()
        assert "read-only mode" in result["transcript"], result["transcript"]
        assert "writes" not in result, result.keys()  # chat mode never writes
        print("C ok: write tool refused in chat mode; vault untouched")

        # ---- D: chat mode offers exactly the read tools + search_slack +
        #      the Spotter TMS read tools
        _fresh_vault()
        stub = StubTools([_text_turn("no tools here")])
        knowledge_agent.chat_tools = stub
        await knowledge_agent.run_chat({"kind": "chat"}, [], "q", "tester")
        names = [t["function"]["name"] for t in stub.calls[0]["tools"]]
        assert names == ["search_cards", "read_card", "list_cards",
                         "search_slack", "spotter_find_driver",
                         "spotter_statement", "spotter_po"], names
        print("D ok: read tools + search_slack + spotter tools are offered")

        # ---- E: endpoint guards — empty message (no attachments) /
        #      decision provider -> 400; attachments-only is accepted
        r = await _chat(client, "   ")
        assert r.status_code == 400, r.status_code
        pipeline.provider_cfg = lambda: {"kind": "decision", "label": "Jev"}
        r = await _chat(client, "anything")
        assert r.status_code == 400, r.status_code
        pipeline.provider_cfg = lambda: {"kind": "chat", "label": "stub"}
        # attachments only, no text -> not refused
        stub = StubTools([_text_turn("Looking at the picture: a reefer "
                                    "alarm panel.")])
        knowledge_agent.chat_tools = stub
        r = await _chat(client, "", attachments=[_img_att()])
        j = r.json()
        assert r.status_code == 200 and j.get("ok"), j
        print("E ok: empty message and decision model refused; "
              "attachments-only accepted")

        # ---- F: attachments — image -> vision part; text inlined; PDF
        #      extracted; 8-attachment cap
        _fresh_vault()
        stub = StubTools([_text_turn("ok")])
        knowledge_agent.chat_tools = stub
        txt = {"kind": "text", "name": "notes.txt", "mime": "text/plain",
               "data": base64.b64encode(b"hold policy: 10 minutes").decode()}
        pdf = {"kind": "pdf", "name": "policy.pdf", "mime": "application/pdf",
               "data": base64.b64encode(_pdf_bytes("reefer hold ten minutes"))
                      .decode()}
        r = await _chat(client, "Check these", attachments=[_img_att(), txt,
                                                            pdf])
        j = r.json()
        assert r.status_code == 200 and j.get("ok"), j
        sent = stub.calls[0]["messages"]
        content = sent[-1]["content"]
        assert isinstance(content, list), "multi-part message expected"
        kinds = [p.get("type") for p in content]
        imgs = [p for p in content if p.get("type") == "image_url"]
        assert len(imgs) == 1, kinds
        url = imgs[0]["image_url"]["url"]
        assert url.startswith("data:image/png;base64,"), url[:40]
        joined = " ".join(p.get("text", "") for p in content
                          if p.get("type") == "text")
        assert "[attached text file: notes.txt]" in joined, joined
        assert "hold policy: 10 minutes" in joined, joined
        assert "[attached PDF: policy.pdf]" in joined, joined
        assert "reefer hold ten minutes" in joined, joined
        # cap: 9 attachments -> only 8 ride along (server truncates)
        nine = [_img_att(f"i{i}.png") for i in range(9)]
        stub = StubTools([_text_turn("ok")])
        knowledge_agent.chat_tools = stub
        r = await _chat(client, "many", attachments=nine)
        assert r.status_code == 200, r.status_code
        content = stub.calls[0]["messages"][-1]["content"]
        assert sum(1 for p in content if p.get("type") == "image_url") == 8
        print("F ok: image/text/PDF attachments processed; 8-cap enforced")

        # ---- G: slack_client.search — compact rows + permalink; one side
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
        print("G ok: search returns compact rows; file-side failure "
              "surfaced in errors only")

    pipeline.provider_cfg = _real_cfg
    pipeline.provider_fallback_enabled = _real_fallback
    knowledge_agent.chat_tools = _real_tools
    pipeline._workspace_info = _real_ws
    slack_client.SlackReadOnlyClient.search = _real_search
    print("\nAll Ask AI tests passed.")


def test_ask_ai():
    asyncio.run(_main())


if __name__ == "__main__":
    test_ask_ai()