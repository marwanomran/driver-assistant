"""Knowledge-graph customization routes (baseline `app/server.py:728–819`).

Saved look & feel of the 3D knowledge graph (per-category hue shifts, global
brightness/saturation, glow levels, node/link sizes) — validated + clamped
server-side, kept separate from /api/settings. External modules per
01-server.md §7.1: `db`; `_clamp_float` imported from `.settings` (not
redefined here).
"""
import re

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from .. import db
from .settings import _clamp_float

router = APIRouter()


# ---------------- knowledge-graph customization ----------------
# Saved look & feel of the 3D knowledge graph (per-category hue shifts,
# global brightness/saturation, glow levels, node/link sizes). Stored as a
# plain dict; the UI clamps + merges with its built-in defaults, so a missing
# or partial payload is always safe. Kept separate from /api/settings so the
# main settings form stays untouched.

GRAPH_SETTINGS_DEFAULTS = {
    "hues": {},                 # category -> hue shift in degrees (-180..180)
    "colors": {},               # category -> picked base color "#rrggbb" (empty = default)
    "bg": "#000000",            # graph background color "#rrggbb"
    "link_color": "",           # picked structural link color "" = built-in default
    "brightness": 1.0,          # global color brightness multiplier
    "saturation": 1.0,          # global color saturation multiplier
    "base_glow": 0.15,          # emissive luminance of every node at rest
    "hover_glow": 2.0,          # emissive luminance of the hovered node
    "bloom_base": 0.9,          # bloom pass strength, idle
    "bloom_hover": 2.4,         # bloom pass strength, hovering
    "node_size": 4.0,           # nodeRelSize
    "link_width": 0.9,          # structural link width (tag edges = 55% of it)
    "label_size": 1.0,          # label sprite scale multiplier (0.5..3.0)
}

_GRAPH_RANGE = (
    ("brightness", 0.25, 2.0), ("saturation", 0.0, 2.0),
    ("base_glow", 0.0, 0.6), ("hover_glow", 0.0, 6.0),
    ("bloom_base", 0.0, 3.0), ("bloom_hover", 0.0, 6.0),
    ("node_size", 1.0, 10.0), ("link_width", 0.1, 3.0),
    ("label_size", 0.5, 3.0),
)

_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _clean_color(value, fallback):
    """A "#rrggbb" string, or the fallback when invalid/missing."""
    if isinstance(value, str) and _HEX_COLOR.match(value.strip()):
        return value.strip().lower()
    return fallback


def _validate_graph_settings(payload) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("settings must be an object")
    out = dict(GRAPH_SETTINGS_DEFAULTS)
    out["hues"] = dict(GRAPH_SETTINGS_DEFAULTS["hues"])
    out["colors"] = dict(GRAPH_SETTINGS_DEFAULTS["colors"])
    hues = payload.get("hues")
    if isinstance(hues, dict):
        clean = {}
        for k, v in hues.items():
            k = str(k)[:60]
            try:
                clean[k] = round(_clamp_float(v, -180.0, 180.0, 0.0), 1)
            except (TypeError, ValueError):
                continue
        out["hues"] = clean
    colors = payload.get("colors")
    if isinstance(colors, dict):
        clean = {}
        for k, v in colors.items():
            k = str(k)[:60]
            if isinstance(v, str) and _HEX_COLOR.match(v.strip()):
                clean[k] = v.strip().lower()
        out["colors"] = clean
    if "bg" in payload:
        out["bg"] = _clean_color(payload.get("bg"), GRAPH_SETTINGS_DEFAULTS["bg"])
    if "link_color" in payload:
        out["link_color"] = _clean_color(payload.get("link_color"), "")
    for key, lo, hi in _GRAPH_RANGE:
        if key in payload:
            out[key] = round(_clamp_float(payload[key], lo, hi, out[key]), 2)
    return out


@router.get("/api/graph-settings")
async def get_graph_settings():
    """Saved graph look & feel. Empty settings = UI uses its built-in defaults."""
    stored = db.get_setting("graph_settings", {}) or {}
    return {"ok": True,
            "settings": stored if isinstance(stored, dict) else {}}


@router.post("/api/graph-settings")
async def update_graph_settings(payload: dict):
    """Save the graph look & feel; every value is clamped to a safe range."""
    try:
        clean = _validate_graph_settings(payload)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    db.set_setting("graph_settings", clean)
    return {"ok": True, "settings": clean}
