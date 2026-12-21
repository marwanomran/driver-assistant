"""API router package — one module per route cluster (01-server.md §7.1).

Each module exposes a bare ``router = APIRouter()``; ``app/server.py``
includes all 18 routers in ``create_app()`` and mounts the MCP sub-app
LAST (04-SPLIT-PLAYBOOK.md Phase 4 item 2).
"""
