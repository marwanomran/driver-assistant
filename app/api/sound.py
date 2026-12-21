"""Alert-sound routes + sound-path helpers (baseline `app/server.py:906–974`).

Upload/list/delete the alert sound (base64 JSON, no multipart dependency).
This module OWNS `DEFAULT_SOUND_PATH`, `_custom_sound_path` and `_sound_path`;
`settings.py` imports `_sound_path` from here rather than redefining it.
External modules per 01-server.md §7.1: `config`, `feed`.
"""
import base64
import glob
import os
from typing import Optional

from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse

from .. import config
from ..activity import feed

router = APIRouter()


# ---------------- alert sound ----------------

ALLOWED_SOUND_EXT = {".mp3", ".wav", ".ogg", ".webm", ".m4a"}
MAX_SOUND_BYTES = 8 * 1024 * 1024
DEFAULT_SOUND_PATH = os.path.join(config.ASSETS_DIR, "default_alert.wav")


def _custom_sound_path() -> Optional[str]:
    """User-uploaded sound in DATA_DIR, if any."""
    hits = glob.glob(os.path.join(config.DATA_DIR, "alert_sound.*"))
    return hits[0] if hits else None


def _sound_path() -> Optional[str]:
    """The sound that plays: user-uploaded first, bundled default otherwise."""
    return _custom_sound_path() or (
        DEFAULT_SOUND_PATH if os.path.exists(DEFAULT_SOUND_PATH) else None)


@router.get("/api/sound")
async def get_sound():
    path = _sound_path()
    if not path:
        return JSONResponse({"ok": False, "error": "no sound uploaded"}, status_code=404)
    return FileResponse(path)


@router.post("/api/sound")
async def upload_sound(payload: dict):
    """Upload alert sound as base64 JSON (avoids multipart dependency)."""
    name = (payload.get("filename") or "").lower()
    ext = os.path.splitext(name)[1]
    if ext not in ALLOWED_SOUND_EXT:
        return JSONResponse({"ok": False,
                             "error": f"unsupported type {ext or '?'} — allowed: mp3, wav, ogg, webm, m4a"},
                            status_code=400)
    try:
        raw = base64.b64decode(payload.get("data_base64", ""))
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid base64"}, status_code=400)
    if not raw:
        return JSONResponse({"ok": False, "error": "empty file"}, status_code=400)
    if len(raw) > MAX_SOUND_BYTES:
        return JSONResponse({"ok": False, "error": "file too large (max 8 MB)"}, status_code=400)
    # replace any previous sound
    for old in glob.glob(os.path.join(config.DATA_DIR, "alert_sound.*")):
        try:
            os.remove(old)
        except OSError:
            pass
    path = os.path.join(config.DATA_DIR, "alert_sound" + ext)
    with open(path, "wb") as f:
        f.write(raw)
    await feed.publish("settings", f"Alert sound set: {os.path.basename(path)} "
                                   f"({len(raw)//1024} KB)")
    return {"ok": True, "name": os.path.basename(path)}


@router.delete("/api/sound")
async def delete_sound():
    """Remove the custom sound; the bundled default takes over again."""
    removed = False
    for old in glob.glob(os.path.join(config.DATA_DIR, "alert_sound.*")):
        try:
            os.remove(old)
            removed = True
        except OSError:
            pass
    return {"ok": True, "removed": removed}
