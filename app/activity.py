"""Live activity feed — two kinds of broadcast over WebSocket:

  * system events  — cycle summaries, settings changes, channel changes,
    alert acks… broadcast as flat lines (kind/message/data).
  * message bubbles — ONE bubble per driver message. The bubble is created
    when the message is detected and updated IN PLACE as its lifecycle
    progresses (thinking -> classification result -> queued/re-check ->
    outcome/error). Clients group everything by bubble key, so reconnects
    replay complete bubble snapshots and a bubble is never split.

Both streams are ALSO persisted to SQLite (feed_events / bubbles tables),
so a restart replays the same history and in-flight bubbles — the feed is
never blank after an app restart.
"""
import asyncio
import json
import time
from typing import Optional

from fastapi import WebSocket

from . import db

MAX_BUBBLES = 100   # keep the most recent N message bubbles
MAX_EVENTS = 300    # keep the most recent N system events
# A dead/half-open WebSocket client can block ws.send_text indefinitely.
# Cap each send so one bad client never stalls the whole feed (publish/
# update_bubble hold _lock across the sends).
_WS_SEND_TIMEOUT = 5


async def _send(ws: WebSocket, payload: str) -> bool:
    """Send one frame; False means the client is dead — drop it."""
    try:
        await asyncio.wait_for(ws.send_text(payload), timeout=_WS_SEND_TIMEOUT)
        return True
    except Exception:
        return False


class ActivityFeed:
    def __init__(self, history_size: int = MAX_EVENTS):
        self._clients: set[WebSocket] = set()
        self._history: list[dict] = []
        self._history_size = history_size
        # bubble key -> bubble state (insertion-ordered; oldest first)
        self._bubbles: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._load_persisted()

    def _load_persisted(self) -> None:
        """Restore history and bubbles from SQLite so restarts are seamless.
        Best-effort: a broken/missing table must never stop the app."""
        try:
            events = db.load_feed_events(self._history_size)
            self._history = events[-self._history_size:]
            self._bubbles = db.load_bubbles()
            while len(self._bubbles) > MAX_BUBBLES:
                self._bubbles.pop(next(iter(self._bubbles)))
        except Exception:
            pass

    async def publish(self, kind: str, message: str, data: Optional[dict] = None) -> None:
        """Broadcast a system event (flat line) and remember it for replay."""
        event = {"kind": kind, "message": message, "data": data or {},
                 "ts": time.time()}
        async with self._lock:
            self._history.append(event)
            if len(self._history) > self._history_size:
                self._history = self._history[-self._history_size:]
            dead = []
            for ws in list(self._clients):
                if not await _send(ws, json.dumps(event)):
                    dead.append(ws)
            for ws in dead:
                self._clients.discard(ws)
            try:
                db.save_feed_event(kind, message, event["data"], event["ts"])
                db.prune_feed_events(self._history_size)
            except Exception:
                pass

    async def publish_transient(self, kind: str, message: str,
                                data: Optional[dict] = None) -> None:
        """Broadcast like publish() but WITHOUT persisting or remembering.

        Used for ephemeral, client-targeted streams (e.g. the knowledge
        review step log) — a disconnected client simply misses the frames;
        nothing is replayed after reconnect or restart."""
        event = {"kind": kind, "message": message, "data": data or {},
                 "ts": time.time()}
        async with self._lock:
            dead = []
            for ws in list(self._clients):
                if not await _send(ws, json.dumps(event)):
                    dead.append(ws)
            for ws in dead:
                self._clients.discard(ws)

    async def update_bubble(self, key: str, *, created: Optional[float] = None,
                            sound: bool = False, **fields) -> dict:
        """Create-or-update one message bubble and broadcast a full snapshot.

        The FIRST call for a key creates the bubble (status 'classifying');
        later calls merge the given fields into the existing state, so the UI
        updates the bubble in place instead of appending a new line. `created`
        is only used at creation (the message's own Slack timestamp, so bubbles
        stay chronologically ordered). `sound` is a transient broadcast flag —
        it is never stored, so history replay never re-beeps."""
        async with self._lock:
            bubble = self._bubbles.get(key)
            if bubble is None:
                bubble = {"key": key, "created": created or time.time(),
                          "status": "classifying"}
                self._bubbles[key] = bubble
                while len(self._bubbles) > MAX_BUBBLES:
                    self._bubbles.pop(next(iter(self._bubbles)))
            for name, value in fields.items():
                if value is not None:
                    bubble[name] = value
            try:
                db.upsert_bubble(key, bubble)
                db.prune_bubbles(MAX_BUBBLES)
            except Exception:
                pass
            event = {"kind": "bubble", "key": key, "sound": sound,
                     "bubble": dict(bubble), "ts": time.time()}
            dead = []
            for ws in list(self._clients):
                if not await _send(ws, json.dumps(event)):
                    dead.append(ws)
            for ws in dead:
                self._clients.discard(ws)
            return dict(bubble)

    def bubbles_snapshot(self) -> list[dict]:
        """Complete snapshot of every retained bubble (for reconnect replay)."""
        return [dict(b) for b in self._bubbles.values()]

    async def clear_persisted(self) -> None:
        """Drop all persisted bubbles/events (tests: simulate a fresh start)."""
        async with self._lock:
            self._history = []
            self._bubbles = {}
            try:
                con = db._conn()
                con.execute("DELETE FROM feed_events")
                con.execute("DELETE FROM bubbles")
                con.commit()
                con.close()
            except Exception:
                pass

    async def register(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.add(ws)
            replay = {"events": self._history,
                      "bubbles": self.bubbles_snapshot()}
        # send recent history so the UI is never empty
        await ws.send_text(json.dumps({"kind": "history", "message": "",
                                       "data": replay, "ts": time.time()}))

    def unregister(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    @property
    def client_count(self) -> int:
        return len(self._clients)


feed = ActivityFeed()