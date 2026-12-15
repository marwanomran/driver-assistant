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

from app import hub, knowledge  # noqa: E402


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
    assert hub.hub_mode() is False
    os.environ["DA_HUB_MODE"] = "1"
    assert hub.hub_mode() is True
    os.environ["DA_HUB_MODE"] = ""
    assert hub.hub_mode() is False
    print("hub mode flag OK")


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


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("\nall hub tests passed")


if __name__ == "__main__":
    main()