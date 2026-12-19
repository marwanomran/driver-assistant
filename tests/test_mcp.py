"""End-to-end tests for the Knowledge Vault MCP server (v2.0.4).

Exercises the real tool surface over Streamable HTTP, in-process via ASGI —
no port, no network. Uses a throwaway DATA_DIR so the real vault and DB are
never touched.

Run: python -m pytest tests/test_mcp.py -q  (or: python tests/test_mcp.py)
"""
import asyncio
import json
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import — knowledge.VAULT_DIR derives from it.
_tmp = tempfile.mkdtemp(prefix="da_mcp_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx
from fastapi import FastAPI

from app import knowledge
from app import mcp_server

EXPECTED_TOOLS = {"get_vocabulary", "list_cards", "read_card", "search_cards",
                  "create_card", "update_card", "delete_card", "restore_card",
                  "list_trash",
                  # Spotter TMS connector (v3.36+; assignments added v3.38)
                  "spotter_status", "spotter_login", "spotter_list_companies",
                  "spotter_switch_company", "spotter_search_loads",
                  "spotter_get_load", "spotter_list_profiles",
                  "spotter_assignments", "spotter_fuel_summary",
                  "spotter_payroll_adjustments", "spotter_tolls",
                  "spotter_po_items", "spotter_history"}

# Context-cost guardrail (v3.38): every tool's schema + description ships in
# the model context each turn. Measured ~7.3K chars after trimming; the cap
# catches accidental re-bloat. Was ~11.2K before v3.38.
SCHEMA_CHAR_BUDGET = 8000


def _fresh_vault():
    """Point the module at a clean empty vault dir."""
    d = tempfile.mkdtemp(prefix="da_vault_", dir=_tmp)
    knowledge.VAULT_DIR = d
    return knowledge.ensure_vault()


def _payload(result):
    """JSON payload of a CallToolResult (structured content preferred)."""
    if result.structured_content:
        return result.structured_content
    return json.loads(result.content[0].text)


async def _main():
    _fresh_vault()
    # Mirror server.py: the MCP app is mounted at the root, endpoint is /mcp.
    parent = FastAPI()
    parent.mount("", mcp_server.mcp_app)

    async with mcp_server.server.session_manager.run():
        transport = httpx.ASGITransport(app=parent)
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://127.0.0.1:8000") as client:
            from mcp.client.session import ClientSession
            from mcp.client.streamable_http import streamable_http_client

            async with streamable_http_client("http://127.0.0.1:8000/mcp",
                                              http_client=client) as streams:
                read, write = streams
                async with ClientSession(read, write) as session:
                    info = await session.initialize()
                    assert info.server_info.name == "driver-assistant-knowledge"

                    tools = (await session.list_tools()).tools
                    names = {t.name for t in tools}
                    assert names == EXPECTED_TOOLS, names

                    # context-cost guardrail: schema + description budget
                    total = sum(len(json.dumps(t.input_schema or {}, default=str))
                                + len(t.description or "") for t in tools)
                    assert total <= SCHEMA_CHAR_BUDGET, \
                        f"tool schema budget exceeded: {total} chars"

                    # vocabulary
                    p = _payload(await session.call_tool("get_vocabulary", {}))
                    assert p["ok"] and "Dispatch" in p["categories"]
                    assert "load" in p["tags"] and "case" in p["card_types"]

                    # create: junk tag dropped, id/status server-assigned
                    p = _payload(await session.call_tool("create_card", {"card": {
                        "type": "case", "title": "Lumper fee at unloading",
                        "category": "maintenance",          # case-insensitive
                        "tags": ["lumper", "made-up-tag"],  # junk dropped
                        "lessons": ["Charge lumper only with receipt"],
                        "id": "hacker-id", "status": "pending",  # server-owned
                    }}))
                    card = p["card"]
                    assert p["ok"] and card["category"] == "Maintenance"
                    assert card["tags"] == ["lumper"]
                    assert card["id"] == "case-lumper-fee-at-unloading"
                    assert card["status"] == "approved"

                    # list + read + search
                    p = _payload(await session.call_tool("list_cards", {}))
                    assert p["count"] == 1
                    p = _payload(await session.call_tool(
                        "read_card", {"card_id": card["id"]}))
                    assert p["card"]["title"] == "Lumper fee at unloading"
                    p = _payload(await session.call_tool(
                        "search_cards", {"query": "lumper receipt"}))
                    assert p["count"] == 1

                    # unknown card -> is_error result, not a crash
                    r = await session.call_tool("read_card", {"card_id": "nope"})
                    assert r.is_error and "not found" in r.content[0].text

                    # create without title -> is_error
                    r = await session.call_tool("create_card", {"card": {"title": ""}})
                    assert r.is_error

                    # update: partial fields merge, old version trashed
                    p = _payload(await session.call_tool(
                        "update_card",
                        {"card_id": card["id"],
                         "card": {"title": "Lumper fees at unloading"}}))
                    assert p["card"]["title"] == "Lumper fees at unloading"
                    assert p["card"]["lessons"] == ["Charge lumper only with receipt"]
                    p = _payload(await session.call_tool("list_trash", {}))
                    assert p["count"] == 1 and p["items"][0]["id"] == card["id"]

                    # delete -> trash; restore -> back; trash emptied
                    p = _payload(await session.call_tool(
                        "delete_card", {"card_id": card["id"]}))
                    assert p["removed"]
                    p = _payload(await session.call_tool("list_cards", {}))
                    assert p["count"] == 0
                    p = _payload(await session.call_tool(
                        "restore_card", {"card_id": card["id"]}))
                    assert p["card"]["title"] == "Lumper fees at unloading"
                    p = _payload(await session.call_tool("list_cards", {}))
                    assert p["count"] == 1
                    p = _payload(await session.call_tool("list_trash", {}))
                    assert p["count"] == 0

                    # titles stay short in list/search output; read_card is full
                    long_title = ("This is a deliberately long card title that goes "
                                  "well past the short-tile display limit")
                    p = _payload(await session.call_tool("create_card", {"card": {
                        "type": "case", "title": long_title,
                        "category": "dispatch", "tags": ["load"],
                    }}))
                    cid = p["card"]["id"]
                    p = _payload(await session.call_tool("list_cards", {}))
                    listed = next(c for c in p["cards"] if c["id"] == cid)
                    assert listed["title"].endswith("…")
                    assert len(listed["title"]) == 48
                    p = _payload(await session.call_tool(
                        "search_cards", {"query": "deliberately"}))
                    hit = next(c for c in p["cards"] if c["id"] == cid)
                    assert hit["title"].endswith("…")
                    p = _payload(await session.call_tool(
                        "read_card", {"card_id": cid}))
                    assert p["card"]["title"] == long_title

    print("MCP end-to-end OK")


def test_mcp_end_to_end():
    asyncio.run(_main())


if __name__ == "__main__":
    test_mcp_end_to_end()