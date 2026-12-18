"""Endpoint tests for the knowledge card UPDATE flow — including splitting.

Exercises the real /api/knowledge/cards/{id}/update endpoint in-process via
ASGI with a stubbed chat provider: no port, no network, no real model.
Throwaway DATA_DIR so the real vault and DB are never touched.

Run: python -m pytest tests/test_card_split.py -q  (or: python tests/test_card_split.py)
"""
import asyncio
import json
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import — knowledge.VAULT_DIR derives from it.
_tmp = tempfile.mkdtemp(prefix="da_split_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx

from app import db  # noqa: E402

db.init_db()

from app import knowledge, server  # noqa: E402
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


class StubChat:
    """Stand-in for ai_client.chat: returns canned replies in order."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    async def __call__(self, acfg, system, user, timeout=None, out=None, **kw):
        self.calls.append({"system": system, "user": user})
        return self.replies.pop(0) if self.replies else "{}"


async def _update(client, card_id, notes):
    return await client.post(f"/api/knowledge/cards/{card_id}/update",
                             json={"notes": notes})


async def _main():
    _real_cfg = pipeline.provider_cfg
    _real_fallback = pipeline.provider_fallback_enabled
    _real_chat = server.chat
    pipeline.provider_cfg = lambda: {"kind": "chat", "label": "stub"}
    pipeline.provider_fallback_enabled = lambda: False
    try:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://127.0.0.1:8000") as client:
            # ---- A: split into two cards; original backed up to trash
            _fresh_vault()
            card = _make_card("Reefer hold at dock")
            server.chat = StubChat([json.dumps({"cards": [
                {"title": "Reefer hold: 10-minute dock check",
                 "category": "Dispatch", "tags": [],
                 "lessons": ["Hold at the dock 10 minutes while dispatch checks"],
                 "sections": [{"type": "paragraph", "heading": "Rule",
                               "content": "Hold at the dock 10 minutes."}]},
                {"title": "Log the setpoint before release",
                 "category": "Dispatch", "tags": [],
                 "lessons": ["Log the setpoint before releasing the trailer"]},
            ]})])
            r = await _update(client, card["id"],
                              "Split this into two cards: the hold rule and "
                              "the setpoint log.")
            assert r.status_code == 200, r.text
            j = r.json()
            assert j["ok"] and j["split"] is True and j["count"] == 2
            ids = [c["id"] for c in j["cards"]]
            assert all(i.startswith("manual--") for i in ids)
            # original gone, backup in trash, changelog attributable
            assert knowledge.read_card(card["id"]) is None
            assert [t["id"] for t in knowledge.list_trash()] == [card["id"]]
            details = [e["detail"] for e in knowledge.read_changelog()]
            assert any(f"split from {card['id']}" in d for d in details)
            assert any("split into 2 cards" in d for d in details)
            # server-owned fields stamped on the new cards
            for c in j["cards"]:
                assert c["type"] == "case" and c["status"] == "approved"
                assert c["channel"] == card["channel"]
                assert c["user_notes"] == ""
            # the split rule reached the model
            assert "SPLIT" in server.chat.calls[0]["system"]

            # ---- B: normal single-card update, nothing trashed
            _fresh_vault()
            card2 = _make_card("Lumper receipt rule", category="Payment")
            server.chat = StubChat([json.dumps({
                "title": "Lumper fees need a receipt",
                "category": "Payment", "tags": ["lumper"],
                "lessons": ["Charge lumper only with a receipt"]})])
            r = await _update(client, card2["id"], "Refine the wording.")
            j = r.json()
            assert r.status_code == 200 and j["ok"]
            assert not j.get("split")
            assert knowledge.read_card(card2["id"])["title"] == "Lumper fees need a receipt"
            assert knowledge.list_trash() == []

            # ---- C: {"cards": [one]} wrapper -> still a normal update
            _fresh_vault()
            card3 = _make_card("Gate fee policy")
            server.chat = StubChat([json.dumps({"cards": [{
                "title": "Gate fee policy updated", "category": "Payment",
                "tags": [], "lessons": ["Never pay a gate fee without approval"]}]})])
            r = await _update(client, card3["id"], "Tighten the rule.")
            j = r.json()
            assert r.status_code == 200 and j["ok"] and not j.get("split")
            assert knowledge.read_card(card3["id"])["title"] == "Gate fee policy updated"
            assert knowledge.list_trash() == []

            # ---- D: empty batch triggers the repair retry, then splits
            _fresh_vault()
            card4 = _make_card("Detention clock")
            stub = StubChat(['{"cards": []}', json.dumps({"cards": [
                {"title": "Detention starts at unload", "category": "Dispatch",
                 "tags": [], "lessons": ["Start the detention clock at unload"]},
                {"title": "Detention needs BOL timestamps", "category": "Dispatch",
                 "tags": [], "lessons": ["Capture BOL timestamps before release"]}]})])
            server.chat = stub
            r = await _update(client, card4["id"], "Split into two detention cards.")
            j = r.json()
            assert r.status_code == 200 and j["split"] and j["count"] == 2
            assert len(stub.calls) == 2  # first reply rejected, repair ran

            # ---- E: all-junk batch -> clean 400, card untouched
            _fresh_vault()
            card5 = _make_card("Scale ticket rule")
            server.chat = StubChat(['{"cards": [{"notes": "x"}, {}]}'])
            r = await _update(client, card5["id"], "Split this.")
            assert r.status_code == 400
            assert "not modified" in r.json()["error"]
            assert knowledge.read_card(card5["id"]) is not None
            assert knowledge.list_trash() == []

            # ---- F: split intent ignored (single card) -> firm retry splits.
            # Regression for the real failure: the quantized local model
            # answered "Can you split this card into different department
            # cards" with a single card.
            _fresh_vault()
            card6 = _make_card("Department ownership index")
            stub = StubChat([json.dumps({
                "title": "Department ownership index", "category": "Dispatch",
                "tags": [], "lessons": ["Route to the owning department"]}),
                json.dumps({"cards": [
                    {"title": "Driver rep lane", "category": "Dispatch",
                     "tags": [], "lessons": ["Route driver issues to driver rep"]},
                    {"title": "Dispatch lane", "category": "Dispatch",
                     "tags": [], "lessons": ["Route load issues to dispatch"]}]})])
            server.chat = stub
            r = await _update(client, card6["id"],
                              "Can you split this card into different "
                              "department cards")
            j = r.json()
            assert r.status_code == 200 and j["split"] and j["count"] == 2
            assert len(stub.calls) == 2  # first reply rejected, retry ran
            # the reminder reached the model both times (late position)
            assert "SPLIT" in stub.calls[0]["user"]
            assert "REMINDER" in stub.calls[1]["system"]
            assert knowledge.read_card(card6["id"]) is None
            assert [t["id"] for t in knowledge.list_trash()] == [card6["id"]]

            # ---- G: split intent still ignored after retry -> clean 400,
            # card NOT silently rewritten
            _fresh_vault()
            card7 = _make_card("Detention clock")
            single = json.dumps({
                "title": "Detention clock", "category": "Dispatch",
                "tags": [], "lessons": ["Start the clock at unload"]})
            stub = StubChat([single, single])
            server.chat = stub
            r = await _update(client, card7["id"],
                              "Can you split this card into different "
                              "department cards")
            assert r.status_code == 400
            assert "not modified" in r.json()["error"]
            assert len(stub.calls) == 2
            assert knowledge.read_card(card7["id"])["title"] == "Detention clock"
            assert knowledge.list_trash() == []

            # ---- H: changelog records the AI reply shape + raw response;
            # list strips the heavy field, the response endpoint serves it.
            _fresh_vault()
            card8 = _make_card("Weigh station rule")
            batch_reply = json.dumps({"cards": [
                {"title": "Weigh station A", "category": "Dispatch",
                 "tags": [], "lessons": ["Note station A times"]},
                {"title": "Weigh station B", "category": "Dispatch",
                 "tags": [], "lessons": ["Note station B times"]}]})
            server.chat = StubChat([batch_reply])
            r = await _update(client, card8["id"], "Split into two station cards.")
            assert r.status_code == 200 and r.json()["split"]
            entries = knowledge.read_changelog()
            ai_entries = [e for e in entries if isinstance(e.get("ai"), dict)]
            assert ai_entries and all(
                e["ai"]["shape"] == "batch" and e["ai"]["repaired"] is False
                for e in ai_entries)
            # the raw reply is stored on disk (truncated cap applies)
            assert all(e["ai"]["response"] == batch_reply for e in ai_entries)
            # list endpoint: shape stays, heavy response stripped
            lr = await client.get("/api/knowledge/changelog")
            lj = lr.json()
            assert lr.status_code == 200
            listed = [e for e in lj["entries"] if isinstance(e.get("ai"), dict)]
            assert listed and all("response" not in e["ai"] for e in listed)
            # per-entry response endpoint: full reply behind the button
            entry_id = ai_entries[0]["id"]
            rr = await client.get(f"/api/knowledge/changelog/{entry_id}/response")
            rj = rr.json()
            assert rr.status_code == 200 and rj["ok"]
            assert rj["shape"] == "batch" and rj["response"] == batch_reply
            # unknown id -> clean 404
            r404 = await client.get("/api/knowledge/changelog/nope123/response")
            assert r404.status_code == 404

            # ---- I: repair retry marks the entry repaired + logs the reply
            # that actually produced the cards.
            _fresh_vault()
            card9 = _make_card("Tire pressure log")
            good = json.dumps({"title": "Tire pressure before departure",
                              "category": "Maintenance", "tags": [],
                              "lessons": ["Log tire pressure before departure"]})
            server.chat = StubChat(["not json", good])
            r = await _update(client, card9["id"], "Clarify the wording.")
            assert r.status_code == 200 and r.json()["ok"]
            entries = knowledge.read_changelog()
            upd = [e for e in entries if e["action"] == "updated"]
            assert upd and upd[0]["ai"]["repaired"] is True
            assert upd[0]["ai"]["shape"] == "single"
            assert upd[0]["ai"]["response"] == good  # logged the reply that saved
    finally:
        pipeline.provider_cfg = _real_cfg
        pipeline.provider_fallback_enabled = _real_fallback
        server.chat = _real_chat

    print("card update + split endpoint OK")


def test_card_update_and_split():
    asyncio.run(_main())


if __name__ == "__main__":
    test_card_update_and_split()