"""Unit tests for the Knowledge Hub module (accounts, sessions, machine
tokens, inbox revisions/conflicts, duplicates, trash, client sync state).

Uses a throwaway DATA_DIR so the real hub and DB are never touched.
Run: python -m pytest tests/test_hub.py -q  (or: python tests/test_hub.py).
"""
import json
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import.
_tmp = tempfile.mkdtemp(prefix="da_hub_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import hub, hub_host, knowledge  # noqa: E402


def _fresh_hub():
    """Point the module at a clean empty hub dir."""
    d = tempfile.mkdtemp(prefix="da_hub_", dir=_tmp)
    hub.HUB_DIR = d
    return d


def _fresh_vault():
    d = tempfile.mkdtemp(prefix="da_vault_", dir=_tmp)
    knowledge.VAULT_DIR = d
    return knowledge.ensure_vault()


def _card(cid, title="Lumper fee", lessons=("Charge lumper with receipt",),
          tags=("lumper",), machine="pc-a", user="Marwa"):
    return {"id": cid, "title": title, "category": "Payment",
            "tags": list(tags), "lessons": list(lessons),
            "sections": [], "status": "approved", "origin": "local",
            "created_by": user, "updated_by": user, "machine": machine}


# ---------------------------------------------------------------- mode

def test_hub_mode_flag():
    os.environ.pop("DA_HUB_MODE", None)
    _real_state = hub_host.hub_state
    try:
        # No env flag + host check says "not the hub host" -> client machine.
        hub_host.hub_state = lambda d: {"hosted": False, "reason": "fake"}
        assert hub.hub_mode() is False
        # Host check says this machine IS the hub host -> app-as-hub mode.
        hub_host.hub_state = lambda d: {"hosted": True, "reason": "fake"}
        assert hub.hub_mode() is True
        # Explicit env flag wins regardless of the host check.
        os.environ["DA_HUB_MODE"] = "1"
        hub_host.hub_state = lambda d: {"hosted": False, "reason": "fake"}
        assert hub.hub_mode() is True
        os.environ["DA_HUB_MODE"] = ""
        assert hub.hub_mode() is False
    finally:
        os.environ.pop("DA_HUB_MODE", None)
        hub_host.hub_state = _real_state
    print("hub mode flag OK")


def test_migrate_legacy_hub():
    hubd = _fresh_hub()
    src = os.path.join(_tmp, "legacy_src")
    os.makedirs(os.path.join(src, "inbox"))
    with open(os.path.join(src, "users.json"), "w") as f:
        f.write('{"users": []}')
    with open(os.path.join(src, "inbox", "c1.json"), "w") as f:
        f.write("{}")
    _real_legacy = hub.legacy_hub_dir
    hub.legacy_hub_dir = lambda: src
    try:
        rep = hub.migrate_legacy_hub()
        assert rep["migrated"] is True
        assert "users.json" in rep["copied"]
        assert "inbox/c1.json" in rep["copied"]
        assert os.path.exists(os.path.join(hubd, "users.json"))
        assert os.path.exists(os.path.join(hubd, "inbox", "c1.json"))
        # second call: the flag file prevents re-migration
        rep2 = hub.migrate_legacy_hub()
        assert rep2["migrated"] is False
        # the source folder is never modified
        assert os.path.exists(os.path.join(src, "users.json"))
        assert os.path.exists(os.path.join(src, "inbox", "c1.json"))
    finally:
        hub.legacy_hub_dir = _real_legacy
    print("legacy migration OK")


# ---------------------------------------------------------------- accounts

def test_users_create_verify_delete():
    _fresh_hub()
    u = hub.create_user("Marwa", "secret123", role="admin")
    assert u and u["role"] == "admin"
    # duplicate (case-insensitive) and weak passwords rejected
    assert hub.create_user("marwa", "another123") is None
    assert hub.create_user("Short", "abc") is None
    assert hub.create_user("", "secret123") is None
    # verify
    got = hub.verify_user("Marwa", "secret123")
    assert got and got["username"] == "Marwa"
    assert hub.verify_user("Marwa", "wrong") is None
    assert hub.verify_user("nobody", "secret123") is None
    # the raw password never touches disk
    raw = open(hub._path("users.json"), encoding="utf-8").read()
    assert "secret123" not in raw
    # delete
    assert hub.delete_user("Marwa") is True
    assert hub.delete_user("Marwa") is False
    print("accounts OK")


def test_sessions_expire_and_destroy():
    _fresh_hub()
    token = hub.create_session("Marwa", "admin")
    assert hub.session_user(token) == {"username": "Marwa", "role": "admin"}
    assert hub.session_user("bogus") is None
    assert hub.session_user("") is None
    # force expiry: rewrite the session file with a past deadline
    data = json.loads(open(hub._path("sessions.json"), encoding="utf-8").read())
    data[token]["expires"] = 0
    with open(hub._path("sessions.json"), "w", encoding="utf-8") as f:
        json.dump(data, f)
    assert hub.session_user(token) is None          # expired -> removed
    assert token not in json.loads(
        open(hub._path("sessions.json"), encoding="utf-8").read())
    # destroy
    t2 = hub.create_session("Bob", "viewer")
    hub.destroy_session(t2)
    assert hub.session_user(t2) is None
    # role ordering
    assert hub.has_role({"role": "admin"}, "viewer")
    assert hub.has_role({"role": "approver"}, "approver")
    assert not hub.has_role({"role": "viewer"}, "approver")
    print("sessions OK")


# ---------------------------------------------------------------- machines

def test_machines_tokens_and_revoke():
    _fresh_hub()
    m = hub.create_machine("kitchen-pc")
    assert m and m["token"].startswith("dam-")
    assert hub.create_machine("kitchen-pc") is None      # active duplicate
    assert hub.create_machine("") is None
    assert hub.machine_by_token(m["token"])["name"] == "kitchen-pc"
    assert hub.machine_by_token("nope") is None
    assert hub.revoke_machine("kitchen-pc") is True
    assert hub.machine_by_token(m["token"]) is None      # revoked -> no sync
    # re-adding a revoked name refreshes with a fresh token
    m2 = hub.create_machine("kitchen-pc")
    assert m2 and m2["token"] != m["token"]
    assert hub.machine_by_token(m["token"]) is None      # old token stays dead
    print("machines OK")


# ---------------------------------------------------------------- content hash

def test_content_hash_ignores_attribution_and_metadata():
    a = _card("case-x--1", user="Marwa", machine="pc-a")
    b = dict(a, created_by="Ana", updated_by="Ana", status="pending",
             origin="hub", updated="2020-01-01", updated_ts=1.0)
    assert hub.content_hash(a) == hub.content_hash(b)
    c = dict(a, lessons=["Totally different advice"])
    assert hub.content_hash(a) != hub.content_hash(c)
    print("content hash OK")


# ---------------------------------------------------------------- inbox

def test_ingest_queued_updated_skipped_conflict():
    _fresh_hub()
    r = hub.ingest("pc-a", "Marwa", _card("case-x--1"))
    assert r["action"] == "queued"
    # identical content again -> skipped
    r = hub.ingest("pc-a", "Marwa", _card("case-x--1"))
    assert r["action"] == "skipped"
    # same machine, edited -> updated
    r = hub.ingest("pc-a", "Marwa",
                   _card("case-x--1", lessons=["Newer advice"]))
    assert r["action"] == "updated"
    entry = hub.read_inbox("case-x--1")
    assert len(entry["revisions"]) == 2
    assert not entry["conflict"]
    # different machine, different content -> conflict, both kept
    r = hub.ingest("pc-b", "Ana",
                   _card("case-x--1", lessons=["Other machine's advice"],
                       user="Ana", machine="pc-b"))
    assert r["action"] == "conflict" and r["conflict"] is True
    entry = hub.read_inbox("case-x--1")
    assert entry["conflict"] and len(entry["revisions"]) == 3
    # invalid payloads never raise
    assert hub.ingest("pc-a", "Marwa", None)["action"] == "invalid"
    assert hub.ingest("pc-a", "Marwa", {"no_id": 1})["action"] == "invalid"
    print("inbox ingest OK")


def test_approved_card_requeues_on_conflict():
    _fresh_hub()
    hub.ingest("pc-a", "Marwa", _card("case-y--1"))
    hub.set_inbox_status("case-y--1", "approved", by="Marwa", note="ok")
    assert hub.read_inbox("case-y--1")["status"] == "approved"
    r = hub.ingest("pc-b", "Ana",
                   _card("case-y--1", lessons=["Changed after approval"],
                       user="Ana", machine="pc-b"))
    assert r["action"] == "conflict"
    entry = hub.read_inbox("case-y--1")
    assert entry["status"] == "pending"            # re-queued for review
    assert entry["conflict_with_approved"] is True
    # resolution is recorded for the aggregated activity
    assert hub.set_inbox_status("case-y--1", "rejected", by="Marwa",
                                note="stale") is True
    entry = hub.read_inbox("case-y--1")
    assert entry["status"] == "rejected"
    assert entry["resolved_by"] == "Marwa" and entry["resolution"] == "stale"
    assert entry["resolved_at"]
    # merged-away revisions stay on file (reversible)
    assert len(entry["revisions"]) == 2
    print("approved re-queue + resolution OK")


def test_inbox_authors_and_list():
    _fresh_hub()
    hub.ingest("pc-a", "Marwa", _card("case-z--1"))
    hub.ingest("pc-b", "Ana", _card("case-z--1", lessons=["Other"],
                                   user="Ana", machine="pc-b"))
    authors = hub.inbox_authors("case-z--1")
    assert "Marwa (pc-a)" in authors and "Ana (pc-b)" in authors
    pending = hub.list_inbox(status="pending")
    assert len(pending) == 1 and pending[0]["card_id"] == "case-z--1"
    assert hub.list_inbox(status="approved") == []
    print("inbox authors/list OK")


def test_stale_repush_does_not_loop():
    """The conflict-loop regression: once both versions are in the entry's
    history, stale re-pushes of EITHER version must be skipped, not append a
    fresh conflict revision on every sync."""
    _fresh_hub()
    old = _card("case-loop--1", lessons=["Old advice"])
    new = _card("case-loop--1", lessons=["New advice"],
                user="Ana", machine="pc-b")
    assert hub.ingest("pc-a", "Marwa", old)["action"] == "queued"
    assert hub.ingest("pc-b", "Ana", new)["action"] == "conflict"
    # Stale machine re-pushing its old version repeatedly -> skipped.
    for _ in range(3):
        r = hub.ingest("pc-a", "Marwa", old)
        assert r["action"] == "skipped", r
    # Same for the other machine's version.
    for _ in range(3):
        r = hub.ingest("pc-b", "Ana", new)
        assert r["action"] == "skipped", r
    entry = hub.read_inbox("case-loop--1")
    assert len(entry["revisions"]) == 2      # no unbounded accumulation
    assert entry["conflict"] and entry["conflict_with_approved"] is False


def test_same_machine_revert_still_lands():
    """Exception to the history dedupe: the same machine moving its own
    unconflicted card BACK to an earlier version is a real update."""
    _fresh_hub()
    v1 = _card("case-rev--1", lessons=["Version 1"])
    v2 = _card("case-rev--1", lessons=["Version 2"])
    assert hub.ingest("pc-a", "Marwa", v1)["action"] == "queued"
    assert hub.ingest("pc-a", "Marwa", v2)["action"] == "updated"
    r = hub.ingest("pc-a", "Marwa", v1)
    assert r["action"] == "updated", r
    entry = hub.read_inbox("case-rev--1")
    assert len(entry["revisions"]) == 3
    assert not entry["conflict"]
    # But a DIFFERENT machine re-pushing v1 is still a stale re-push -> skipped.
    r = hub.ingest("pc-b", "Ana",
                   _card("case-rev--1", lessons=["Version 1"],
                         user="Ana", machine="pc-b"))
    assert r["action"] == "skipped", r


def test_vault_match_is_skipped():
    """A push identical to the currently approved vault card is not new
    information — skip instead of re-conflicting a resolved entry."""
    _fresh_hub()
    _fresh_vault()
    card = _card("case-vault--1")
    knowledge.save_card(card)
    r = hub.ingest("Hub", "Hub", dict(card))
    assert r["action"] == "skipped", r
    assert hub.read_inbox("case-vault--1") is None
    print("ingest dedupe + vault match OK")


def test_pending_updates():
    """Sanitize's safety net: pending inbox revisions for a card are exposed
    so the AI proposal can fold them in; resolved entries are excluded."""
    _fresh_hub()
    hub.ingest("pc-a", "Marwa", _card("case-pu--1"))
    hub.ingest("pc-b", "Ana", _card("case-pu--1", lessons=["Other"],
                                    user="Ana", machine="pc-b"))
    hub.ingest("pc-a", "Marwa", _card("case-pu--2"))
    hub.set_inbox_status("case-pu--2", "approved", by="Marwa", note="ok")
    pending = hub.pending_updates(["case-pu--1", "case-pu--2", "missing"])
    # Only the pending entry's revisions come back.
    assert [p["card_id"] for p in pending] == ["case-pu--1", "case-pu--1"]
    assert any(p["user"] == "Ana" and p["machine"] == "pc-b" for p in pending)
    assert all(isinstance(p["card"], dict) for p in pending)
    assert hub.pending_updates([]) == []
    print("pending updates OK")


# ---------------------------------------------------------------- duplicates

def test_find_duplicates_clusters():
    cards = [
        {"id": "a", "title": "Lumper fee at unloading",
         "tags": ["lumper", "payment"],
         "lessons": ["Charge lumper only with a receipt", "Keep the receipt"]},
        {"id": "b", "title": "Lumper fee rules",
         "tags": ["lumper", "payment"],
         "lessons": ["Charge lumper only with a receipt", "Keep the receipt"]},
        {"id": "c", "title": "Reefer breakdown on route",
         "tags": ["reefer"],
         "lessons": ["Call the reefer tech before pulling over"]},
    ]
    clusters = hub.find_duplicates(cards)
    assert len(clusters) == 1
    ids = {c["id"] for c in clusters[0]}
    assert ids == {"a", "b"}
    print("duplicate clustering OK")


# ---------------------------------------------------------------- trash

def test_trash_backup_is_reversible():
    _fresh_vault()
    card = knowledge.validate_card(
        {"title": "Old lumper card", "category": "Payment",
         "lessons": ["Old lesson"]}, existing_ids=set())
    card["id"] = "case-trash--1"
    knowledge.save_card(card)
    assert knowledge.backup_card(card) is True
    trash = knowledge.list_trash()
    assert any(t.get("id") == "case-trash--1" for t in trash)
    knowledge.delete_card("case-trash--1")
    assert knowledge.read_card("case-trash--1") is None
    # the backup file still holds the full card -> reversible
    restored = knowledge._read_card_json(
        os.path.join(knowledge.trash_dir(), "case-trash--1.json"))
    assert restored and restored["title"] == "Old lumper card"
    print("trash backup OK")


# ---------------------------------------------------------------- sync state

def test_hub_state_roundtrip_and_failsafe():
    _fresh_vault()
    assert hub.read_hub_state() == {}               # missing file -> empty
    hub.write_hub_state({"last_sync": "now", "last_errors": []})
    assert hub.read_hub_state()["last_sync"] == "now"
    # corrupt file -> degrades to {} instead of crashing
    with open(hub.hub_state_path(), "w", encoding="utf-8") as f:
        f.write("{{{")
    assert hub.read_hub_state() == {}
    print("hub state OK")


def test_corrupt_hub_files_degrade_quietly():
    d = _fresh_hub()
    for name in ("users.json", "machines.json"):
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            f.write("not json {{{")
    assert hub.list_users() == []
    assert hub.list_machines() == []
    with open(os.path.join(d, "sessions.json"), "w", encoding="utf-8") as f:
        f.write("not json {{{")
    assert hub.session_user("x") is None            # corrupt -> no session
    print("failsafe hub files OK")


# ---------------------------------------------------------------- diff view

def test_diff_cards_added_lines():
    old = {"title": "Fuel", "lessons": ["Fill up"], "category": "Driving"}
    new = {"title": "Fuel", "lessons": ["Fill up", "Keep receipts"],
           "category": "Driving", "user_notes": "for tax"}
    lines = hub.diff_cards(old, new)
    kinds = [ln["t"] for ln in lines]
    assert "add" in kinds and "del" not in kinds
    assert any(ln["t"] == "add" and "receipts" in ln["text"] for ln in lines)
    print("diff added lines OK")


def test_diff_cards_removed_lines():
    old = {"title": "Fuel", "lessons": ["Fill up", "Keep receipts"]}
    new = {"title": "Fuel", "lessons": ["Fill up"]}
    lines = hub.diff_cards(old, new)
    assert any(ln["t"] == "del" and "receipts" in ln["text"] for ln in lines)
    assert not any(ln["t"] == "add" for ln in lines)
    print("diff removed lines OK")


def test_diff_cards_word_level_mod():
    old = {"title": "Fuel", "lessons": ["Fill up at 25 percent"]}
    new = {"title": "Fuel", "lessons": ["Fill up at 20 percent"]}
    lines = hub.diff_cards(old, new)
    mods = [ln for ln in lines if ln["t"] == "mod"]
    assert len(mods) == 1
    wt = [w["t"] for w in mods[0]["words"]]
    assert "del" in wt and "add" in wt          # 25 struck red, 20 green
    assert "same" in wt                          # untouched words stay neutral
    assert any(w["w"] == "25" and w["t"] == "del" for w in mods[0]["words"])
    assert any(w["w"] == "20" and w["t"] == "add" for w in mods[0]["words"])
    print("diff word-level mod OK")


def test_diff_cards_empty_baseline_shows_all_added():
    new = {"title": "Fuel", "lessons": ["Fill up"]}
    lines = hub.diff_cards(None, new)
    assert lines and all(ln["t"] == "add" for ln in lines)
    print("diff empty baseline OK")


def test_diff_cards_identical_all_same():
    card = {"title": "Fuel", "lessons": ["Fill up"], "category": "Driving"}
    lines = hub.diff_cards(card, dict(card))
    assert lines and all(ln["t"] == "same" for ln in lines)
    print("diff identical OK")


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("\nall hub tests passed")


if __name__ == "__main__":
    main()