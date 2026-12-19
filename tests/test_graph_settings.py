"""Tests for graph-customize settings validation (v3.34 suite).

Exercises app.server._validate_graph_settings directly — the whitelist the
/api/graph-settings POST applies before saving. Covers the new keys added in
v3.34 (colors, bg, link_color, label_size) plus regression of the old ones.

Run: python -m pytest tests/test_graph_settings.py -q  (or: python tests/test_graph_settings.py)
"""
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import — nothing touches the real vault/DB.
_tmp = tempfile.mkdtemp(prefix="da_gs_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import db  # noqa: E402

db.init_db()

from app.server import _validate_graph_settings  # noqa: E402


def test_non_dict_payload_raises():
    for bad in (None, [], "x", 5):
        try:
            _validate_graph_settings(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad!r}")


def test_empty_payload_returns_defaults():
    out = _validate_graph_settings({})
    assert out["colors"] == {}
    assert out["hues"] == {}
    assert out["bg"] == "#000000"
    assert out["link_color"] == ""
    assert out["label_size"] == 1.0
    assert out["brightness"] == 1.0 and out["node_size"] == 4.0


def test_colors_picked_hexes_kept_and_cleaned():
    out = _validate_graph_settings({"colors": {
        "Dispatch": "#FF8800",          # valid -> lowercased
        "ELD": "not-a-color",           # invalid -> dropped
        "Maintenance": 42,              # wrong type -> dropped
        "x" * 80: "#abcdef",            # key truncated to 60 chars
    }})
    assert out["colors"]["Dispatch"] == "#ff8800"
    assert "ELD" not in out["colors"]
    assert "Maintenance" not in out["colors"]
    assert out["colors"]["x" * 60] == "#abcdef"


def test_bg_and_link_color_validation():
    out = _validate_graph_settings({"bg": "#123456", "link_color": "#AABBCC"})
    assert out["bg"] == "#123456"
    assert out["link_color"] == "#aabbcc"
    # invalid values fall back to defaults; empty link_color means "built-in"
    out = _validate_graph_settings({"bg": "red", "link_color": ""})
    assert out["bg"] == "#000000"
    assert out["link_color"] == ""
    out = _validate_graph_settings({"bg": "#zzz123"})
    assert out["bg"] == "#000000"


def test_label_size_clamped():
    assert _validate_graph_settings({"label_size": 2.5})["label_size"] == 2.5
    assert _validate_graph_settings({"label_size": 99})["label_size"] == 3.0
    assert _validate_graph_settings({"label_size": 0.01})["label_size"] == 0.5
    assert _validate_graph_settings({"label_size": "abc"})["label_size"] == 1.0


def test_old_keys_still_clamp():
    out = _validate_graph_settings({
        "hues": {"Dispatch": 999, "ELD": -999},
        "brightness": 50, "node_size": 0.2, "link_width": 99,
    })
    assert out["hues"]["Dispatch"] == 180.0
    assert out["hues"]["ELD"] == -180.0
    assert out["brightness"] == 2.0
    assert out["node_size"] == 1.0
    assert out["link_width"] == 3.0


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\n{len(fns)} tests passed")