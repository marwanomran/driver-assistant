"""Live activity-feed WebSocket (baseline `app/server.py:3909–3920`).

The UI's live feed channel: accept → register, then a keep-alive loop that
discards any client messages; `feed.unregister` ALWAYS runs (finally), even
on unexpected errors. The handler never sends anything itself — server→client
traffic flows via `feed.publish` broadcasting to registered sockets
(01-server.md §6.5:332).

External modules per 01-server.md §7.1: `feed`.
"""
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..activity import feed

router = APIRouter()


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    await feed.register(ws)
    try:
        while True:
            # keep-alive; client messages are ignored
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        feed.unregister(ws)
