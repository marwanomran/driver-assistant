"""Static page + vendor asset routes (baseline `app/server.py:348–398`).

The main UI page, the standalone full-window graph view, and the four
vendored JS assets. Fixed paths only — deliberate "no directory serving"
(baseline :366–367). Cache policy (01-server.md §6.4:331): `/` and `/graph`
are `no-store` (after a self-update the browser must never serve a stale
page); the two never-changing vendor bundles are cached hard; `three-setup.js`
is `no-store` because it may change between releases.

External modules per 01-server.md §7.1: `os`, `config.STATIC_DIR`.
"""
import os

from fastapi import APIRouter
from fastapi.responses import FileResponse

from ..config import STATIC_DIR

router = APIRouter()


@router.get("/")
async def index():
    # no-store: after a self-update the browser must never serve a stale page.
    return FileResponse(os.path.join(STATIC_DIR, "index.html"),
                        headers={"Cache-Control": "no-store"})


@router.get("/graph")
async def graph_page():
    """The standalone full-window graph view (Knowledge tab's Browser button
    opens it in a new browser window). no-store like the main page."""
    return FileResponse(os.path.join(STATIC_DIR, "graph.html"),
                        headers={"Cache-Control": "no-store"})


@router.get("/vendor/3d-force-graph.min.js")
async def vendor_force_graph():
    """The vendored 3D graph library (three.js bundled inside) for the
    Knowledge tab's graph view. Fixed path only (no directory serving),
    cached hard — it never changes."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "3d-force-graph.min.js"),
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/vendor/three.module.js")
async def vendor_three_module():
    """three.js r187 module build — the same revision the graph bundle
    carries internally. three-setup.js exposes it as window.THREE so the
    bundle and its label sprites share ONE three instance. Module scripts
    require a JavaScript MIME type, hence the explicit media_type. Cached
    hard — it never changes."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "three.module.js"),
                        media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/vendor/three.core.js")
async def vendor_three_core():
    """Core half of the three.js r187 build (three.module.js imports it)."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "three.core.js"),
                        media_type="text/javascript",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/vendor/three-setup.js")
async def vendor_three_setup():
    """The tiny module wrapper that assigns window.THREE. Never cached —
    it may change between releases."""
    return FileResponse(os.path.join(STATIC_DIR, "vendor", "three-setup.js"),
                        media_type="text/javascript",
                        headers={"Cache-Control": "no-store"})
