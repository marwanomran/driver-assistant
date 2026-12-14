"""WebSocket smoke test: connect, receive history replay + a published event."""
import asyncio
import json
import sys

import websockets


async def main():
    uri = "ws://127.0.0.1:8321/ws"
    async with websockets.connect(uri) as ws:
        first = json.loads(await ws.recv())
        assert first["kind"] == "history", first
        print(f"history replay OK ({len(first['data']['events'])} events)")

        # trigger an event by asking the server to poll (no token -> warn event)
        import urllib.request
        req = urllib.request.Request("http://127.0.0.1:8321/api/poll-now",
                                     data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=10)

        got_warn = False
        for _ in range(20):
            ev = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            print(f"event: {ev['kind']}: {ev['message'][:80]}")
            if ev["kind"] in ("warn", "poll", "error"):
                got_warn = True
                break
        assert got_warn, "no poll-related event received"
        print("websocket live feed OK")


if __name__ == "__main__":
    asyncio.run(main())