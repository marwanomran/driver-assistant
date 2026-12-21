"""Tracked Slack channels (5-digit scan targets + [Driver] exact match)."""
import time

from .connection import _conn


def list_channels() -> list[dict]:
    """All tracked channels, sorted by the driver's name (alphabetically),
    falling back to the channel name for rows with no driver name.
    Deactivated (parked) channels sink to the very bottom — they are still
    listed in the UI but excluded from every poll/scan pipeline."""
    con = _conn()
    rows = con.execute("SELECT * FROM channels ORDER BY name").fetchall()
    con.close()
    out = [dict(r) for r in rows]
    # Sort by driver name when present, otherwise by channel name. A driver
    # name is set by scan/import (parsed from the channel name) or edited by
    # the user in the UI; the channel name alone is not a good sort key.
    # Deactivated rows always sort last.
    out.sort(key=lambda c: (int(c.get("deactivated") or 0),
                            (c.get("driver") or c.get("name") or "").lower()))
    return out


def active_channels() -> list[dict]:
    """Channels that participate in polling and thread scans — the same order
    as list_channels with deactivated (parked) rows excluded."""
    return [c for c in list_channels() if not int(c.get("deactivated") or 0)]


def add_channel(channel_id: str, name: str, auto_scan: int = 0, driver: str = "") -> None:
    """Add or refresh a channel. An empty driver on re-add keeps the existing
    one (so re-scanning never wipes a configured driver name), and re-adding
    NEVER revives a deactivated channel — the upsert leaves `deactivated`
    untouched, so parked rows stay parked (reactivate them with
    set_channel_deactivated).
    """
    con = _conn()
    con.execute(
        "INSERT INTO channels(id,name,auto_scan,driver,added_at) VALUES(?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
        "driver=COALESCE(NULLIF(excluded.driver,''), channels.driver)",
        (channel_id, name, auto_scan, driver, time.time()))
    con.commit()
    con.close()


def set_channel_driver(channel_id: str, driver: str) -> bool:
    """Set (or clear with '') the driver name for exact message search;
    False if the channel does not exist.
    """
    con = _conn()
    cur = con.execute("UPDATE channels SET driver=? WHERE id=?", (driver, channel_id))
    con.commit()
    n = cur.rowcount
    con.close()
    return n > 0


def set_channel_deactivated(channel_id: str, deactivated: bool) -> bool:
    """Park (True) or reactivate (False) a channel. Deactivated channels stay
    in the list (greyed out, at the bottom) but are excluded from polling;
    startup/manual/automatic scans never revive them. False if the channel
    does not exist."""
    con = _conn()
    cur = con.execute("UPDATE channels SET deactivated=? WHERE id=?",
                      (1 if deactivated else 0, channel_id))
    con.commit()
    n = cur.rowcount
    con.close()
    return n > 0


def remove_channel(channel_id: str) -> None:
    """Delete a channel row (seen_messages/decisions/queue rows are NOT touched)."""
    con = _conn()
    con.execute("DELETE FROM channels WHERE id=?", (channel_id,))
    con.commit()
    con.close()