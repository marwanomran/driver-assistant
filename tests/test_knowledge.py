"""Unit tests for the Knowledge Vault module. Run: python -m pytest tests -q
(or: python tests/test_knowledge.py for a no-pytest run).

Uses a throwaway DATA_DIR so the real vault and DB are never touched.
"""
import os
import sys
import tempfile

# Throwaway data dir BEFORE any app import — knowledge.VAULT_DIR derives from it.
_tmp = tempfile.mkdtemp(prefix="da_vault_test_")
os.environ["DA_DATA_DIR"] = _tmp
os.environ["DA_DB"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import knowledge  # noqa: E402


def _fresh_vault():
    """Point the module at a clean empty vault dir."""
    d = tempfile.mkdtemp(prefix="da_vault_", dir=_tmp)
    knowledge.VAULT_DIR = d
    return knowledge.ensure_vault()


# ---------------------------------------------------------------- ids

def test_slugify_and_case_ids():
    assert knowledge.slugify("22933_Tymir DeWitt AU") == "22933-tymir-dewitt-au"
    assert knowledge.slugify("") == "untitled"
    assert knowledge.slugify("A  B   C") == "a-b-c"
    # deterministic: same message -> same id on any instance
    a = knowledge.case_card_id("22933_Tymir", "C123", "1701123456.000100")
    b = knowledge.case_card_id("22933_Tymir", "C123", "1701123456.000100")
    assert a == b == "case-22933-tymir--1701123456.000100"
    print("ids OK")


def test_pattern_id_dedup():
    existing = {"pattern-lumper-fee", "pattern-lumper-fee-2"}
    assert knowledge.pattern_card_id("Lumper Fee", existing) == "pattern-lumper-fee-3"
    assert knowledge.pattern_card_id("Detention Rules", set()) == "pattern-detention-rules"
    print("pattern ids OK")


# ---------------------------------------------------------------- validation

def test_validate_card_normalizes():
    raw = {
        "title": "  Lumper fee at  <b>unloading</b>  ",
        "category": "maintenance",            # case-insensitive -> canonical
        "tags": ["lumper", "payment", "made-up-tag", "LUMPER"],  # dup + junk
        "lessons": ["Charge lumper only with receipt", "Keep receipts",
                    "extra ignored", "fourth also dropped"],  # cap of 3
        "sections": [
            {"type": "paragraph", "heading": "What happened", "content": "Driver paid $50."},
            {"type": "list", "heading": "Steps", "items": ["ask for receipt", "log amount"]},
            {"type": "table", "heading": "Fees", "rows": [["lumper", "$50"]]},
            {"type": "links", "heading": "Related", "targets": ["case-x--1", "ghost"]},
            {"type": "bogus", "heading": "dropped"},
        ],
        "links": ["case-x--1", "ghost", "case-x--1"],
        "status": "approved",
    }
    card = knowledge.validate_card(raw, existing_ids={"case-x--1"})
    assert card["category"] == "Maintenance"
    assert card["tags"] == ["lumper", "payment"]          # dedup + vocabulary filter
    assert len(card["lessons"]) == 3
    assert len(card["sections"]) == 4                     # bogus type dropped
    assert card["sections"][3]["targets"] == ["case-x--1"]  # dead link dropped
    assert card["links"] == ["case-x--1"]
    # title keeps the raw text; escaping happens at render time, not here
    assert "<b>" in card["title"]
    assert card["origin"] == "local"
    print("validate OK")


def test_validate_card_bad_category_and_garbage():
    card = knowledge.validate_card({"title": "x", "category": "nonsense",
                                    "tags": "not-a-list", "lessons": "nope"})
    assert card["category"] == "Other"
    assert card["tags"] == []
    assert card["lessons"] == []
    assert card["status"] == "approved"
    # totally empty dict never raises
    knowledge.validate_card({})
    knowledge.validate_card(None)
    print("garbage-tolerant validation OK")


def test_parse_ai_json():
    obj, err = knowledge.parse_ai_json('```json\n{"title": "t"}\n```')
    assert obj == {"title": "t"} and err is None
    obj, err = knowledge.parse_ai_json('Sure! {"title": "t"} done')
    assert obj == {"title": "t"} and err is None
    obj, err = knowledge.parse_ai_json("no json here")
    assert obj is None and err
    obj, err = knowledge.parse_ai_json("[1,2]")
    assert obj is None and err   # not an object
    print("parse_ai_json OK")


def test_manual_cards_normalization():
    # single card object -> one raw card
    raws = knowledge.manual_cards({"title": "t", "category": "Dispatch"})
    assert raws == [{"title": "t", "category": "Dispatch"}]
    # {"cards": [...]} wrapper -> list, non-dict items dropped
    raws = knowledge.manual_cards({"cards": [{"title": "a"}, "junk",
                                             {"title": "b"}]})
    assert raws == [{"title": "a"}, {"title": "b"}]
    # empty cards list -> empty (server falls back to repair/raw path)
    assert knowledge.manual_cards({"cards": []}) == []
    # garbage -> empty
    assert knowledge.manual_cards(None) == []
    assert knowledge.manual_cards([1, 2]) == []
    # batch cap
    many = {"cards": [{"title": f"c{i}"} for i in range(20)]}
    assert len(knowledge.manual_cards(many)) == knowledge._MAX_MANUAL_CARDS
    print("manual_cards normalization OK")


def test_fallback_card_keeps_text():
    card = knowledge.fallback_card("driver says pay the lumper", "we agreed",
                                   "22933", "C1", "1701123456.000100")
    assert card["id"] == "case-22933--1701123456.000100"
    assert card["sections"][0]["content"] == "driver says pay the lumper"
    assert card["sections"][1]["content"] == "we agreed"
    assert card["status"] == "approved"
    print("fallback card OK")


# ---------------------------------------------------------------- storage

def test_save_read_delete_manifest():
    _fresh_vault()
    card = knowledge.validate_card({
        "title": "Lumper fee case", "category": "Dispatch",
        "tags": ["lumper", "payment"],
        "lessons": ["Charge lumper only with a receipt"],
        "sections": [{"type": "paragraph", "heading": "Case",
                      "content": "Driver paid $50 at unloading."}],
    }, existing_ids=set())
    card["id"] = knowledge.case_card_id("22933", "C1", "1701123456.000100")
    knowledge.save_card(card)

    # canonical json + derived html + manifest all exist
    assert os.path.exists(os.path.join(knowledge.cards_dir(), f"{card['id']}.json"))
    assert os.path.exists(os.path.join(knowledge.cards_dir(), f"{card['id']}.html"))
    m = knowledge.load_manifest()
    assert card["id"] in m["cards"]
    assert m["cards"][card["id"]]["category"] == "Dispatch"
    # categories outside the allowed list normalize to "Other"
    odd = knowledge.validate_card({"title": "Odd", "category": "Payment"},
                                  existing_ids=set())
    assert odd["category"] == "Other"
    # derived index regenerated
    idx = os.path.join(knowledge.vault_dir(), "index.html")
    assert os.path.exists(idx)
    with open(idx, encoding="utf-8") as f:
        assert "Lumper fee case" in f.read()

    # read back
    got = knowledge.read_card(card["id"])
    assert got["title"] == "Lumper fee case"

    # delete
    assert knowledge.delete_card(card["id"]) is True
    assert knowledge.read_card(card["id"]) is None
    assert card["id"] not in knowledge.load_manifest()["cards"]
    print("storage OK")


def test_manifest_corruption_recovers_from_files():
    _fresh_vault()
    card = knowledge.validate_card({"title": "Tires", "category": "Maintenance",
                                    "tags": ["tires"], "lessons": ["Check tires daily"]},
                                   existing_ids=set())
    card["id"] = "case-recover--1"
    knowledge.save_card(card)
    # corrupt the manifest
    with open(knowledge._manifest_path(), "w", encoding="utf-8") as f:
        f.write("{{{not json")
    m = knowledge.load_manifest()
    assert "case-recover--1" in m["cards"]     # rebuilt from card files
    print("manifest recovery OK")


# ---------------------------------------------------------------- renderers

def test_renderers_escape_html():
    p = knowledge.render_paragraph("Head <script>", "content <b>&\"'")
    assert "<script>" not in p and "<b>" not in p
    assert "&lt;script&gt;" in p
    t = knowledge.render_table("h", [["<td>", "x"]])
    assert "&lt;td&gt;" in t          # injected markup escaped inside the cell
    assert "&lt;script&gt;" not in t
    frag = knowledge.render_card_fragment(
        {"title": "T", "category": "Payment", "tags": ["x"],
         "lessons": ["do <thing>"], "sections": [], "user_notes": "n"}, {})
    assert "<thing>" not in frag and "&lt;thing&gt;" in frag
    print("escaping OK")


# ---------------------------------------------------------------- retrieval

def test_build_review_prompt_has_vocabulary():
    system, user = knowledge.build_review_prompt(
        "22933", "Tymir", "reefer noise at the customer",
        {"query_type": "Maintenance", "requires_attention": "yes"},
        "notes here", [{"id": "case-x--1", "title": "Reefer case"}],
        None, None)
    # vocabulary is substituted in, placeholders gone (literal { } in the
    # schema example must survive untouched)
    assert "Dispatch" in system and "Maintenance" in system
    assert "lumper" in system
    assert "{categories}" not in system and "{tags}" not in system
    assert '"title"' in system                # schema example intact
    assert "reefer noise at the customer" in user
    assert "case-x--1" in user
    print("review prompt OK")


def test_build_update_prompt_allows_split():
    """The update prompt must teach the model it MAY return {"cards": [...]}
    when the notes ask to split — the server turns that into new cards and
    trashes the original."""
    card = {"title": "Reefer hold at dock", "category": "Dispatch",
            "lessons": ["Hold at the dock 10 minutes"]}
    system, user = knowledge.build_update_prompt(
        card, "Split this into the hold rule and the setpoint log.",
        [{"id": "case-x--1", "title": "Reefer case"}], None, None)
    assert "SPLIT" in system
    assert '"cards"' in system          # split shape is documented
    assert "{categories}" not in system and "{tags}" not in system
    assert '"title"' in system          # schema example intact
    assert "Split this into the hold rule" in user
    # split intent -> late-positioned reminder appended to the user prompt
    assert "REMINDER" in user and "at least 2 cards" in user
    print("update prompt split rule OK")


def test_has_split_intent():
    """Intent detection must catch every real-world split phrasing (the exact
    ones that failed against the quantized local model) and ignore plain edits."""
    yes = [
        "break this up into separate department cards",
        "I want you to split this card to a card per department",
        "I want you to split this card into a card per department",
        "Can you split this card into different department cards",
        "Can yo split this card into different department cards",
        "Split this into two cards",
        "Make one card per department",
        "Divide the lanes into several cards",
    ]
    no = [
        "Refine the wording.",
        "Update the setpoint rule",
        "The lumper fee changed to $45",
        "",
    ]
    for n in yes:
        assert knowledge.has_split_intent(n), n
    for n in no:
        assert not knowledge.has_split_intent(n), n
    print("split intent detection OK")


def test_retrieval_small_vault_dumps_all():
    _fresh_vault()
    for i in range(3):
        card = knowledge.validate_card(
            {"title": f"Case {i}", "category": "Dispatch", "tags": ["dispatch"],
             "lessons": [f"Lesson {i}"]}, existing_ids=set())
        card["id"] = f"case-t{i}--1"
        card["status"] = "approved"
        knowledge.save_card(card)
    # a pending card is never injected
    p = knowledge.validate_card({"title": "Pending thing", "category": "Other",
                                 "lessons": ["not yet reviewed"]}, existing_ids=set())
    p["id"] = "case-pending--1"
    p["status"] = "pending"
    knowledge.save_card(p)

    ctx = knowledge.knowledge_context("anything at all", "classification")
    assert "Lesson 0" in ctx and "Lesson 1" in ctx and "Lesson 2" in ctx
    assert "not yet reviewed" not in ctx        # pending skipped
    assert ctx.startswith("Learned from reviewed messages:")
    assert "primary signal" in ctx              # footer present
    print("small-vault retrieval OK")


def test_retrieval_keyword_scoring_large_vault():
    _fresh_vault()
    for i in range(25):
        card = knowledge.validate_card(
            {"title": f"Unrelated case {i}", "category": "Other", "tags": [],
             "lessons": [f"Generic lesson {i}"]}, existing_ids=set())
        card["id"] = f"case-g{i}--1"
        knowledge.save_card(card)
    # the relevant card: title + tag overlap
    rel = knowledge.validate_card(
        {"title": "Reefer breakdown on route", "category": "Maintenance",
         "tags": ["reefer", "breakdown"],
         "lessons": ["Call reefer tech before pulling over"]},
        existing_ids=set())
    rel["id"] = "case-rel--1"
    knowledge.save_card(rel)

    top = knowledge.retrieve_cards("the reefer broke down on the route", limit=3)
    assert top[0]["id"] == "case-rel--1"
    assert len(top) <= 3
    print("keyword retrieval OK")


def test_retrieval_fail_safe():
    knowledge.VAULT_DIR = os.path.join(_tmp, "does-not-exist-vault")
    assert knowledge.retrieve_cards("x") == []
    assert knowledge.knowledge_context("x") == ""
    assert knowledge.list_cards() == []
    print("fail-safe OK")


def test_injection_bounded():
    _fresh_vault()
    long_lesson = "x" * 180
    for i in range(10):
        card = knowledge.validate_card(
            {"title": f"Case {i}", "category": "Other",
             "lessons": [long_lesson, "second lesson here", "third lesson too"]},
            existing_ids=set())
        card["id"] = f"case-l{i}--1"
        knowledge.save_card(card)
    ctx = knowledge.knowledge_context("some text", "reply")
    assert len(ctx) <= knowledge.MAX_INJECTION_CHARS   # hard bound, footer intact
    assert "reply drafts" in ctx                # reply-purpose footer survived
    print("bounded injection OK")


def test_change_log():
    _fresh_vault()
    assert knowledge.read_changelog() == []          # missing log -> empty
    knowledge.log_change("created", "case-a--1", "Marwa", "reviewed", "A")
    knowledge.log_change("updated", "case-a--1", "Marwa", "notes", "A")
    knowledge.log_change("deleted", "case-b--1", "", "", "B")
    entries = knowledge.read_changelog()
    assert len(entries) == 3
    assert entries[0]["action"] == "deleted"          # newest first
    assert entries[-1]["action"] == "created"
    assert entries[-1]["user"] == "Marwa"
    print("change log OK")


def test_change_log_capped_and_failsafe():
    _fresh_vault()
    for i in range(knowledge._MAX_LOG_ENTRIES + 20):
        knowledge.log_change("updated", f"c{i}", "u")
    entries = knowledge.read_changelog(limit=500)
    assert len(entries) == knowledge._MAX_LOG_ENTRIES
    # corrupt log -> read_changelog degrades to [] instead of raising
    with open(knowledge._changelog_path(), "w", encoding="utf-8") as f:
        f.write("not json {{{")
    assert knowledge.read_changelog() == []
    print("capped/failsafe log OK")


def test_ai_log_meta_and_entry_lookup():
    _fresh_vault()
    meta = knowledge.ai_log_meta('{"cards": []}', "batch", repaired=True)
    assert meta["shape"] == "batch" and meta["repaired"] is True
    assert meta["chars"] == len('{"cards": []}')
    assert meta["response"] == '{"cards": []}'
    # long replies are truncated, never stored whole
    long_meta = knowledge.ai_log_meta("x" * (knowledge._MAX_LOG_RESPONSE + 500),
                                      "single")
    assert len(long_meta["response"]) == knowledge._MAX_LOG_RESPONSE
    # entries get unique ids; find_changelog_entry locates them
    knowledge.log_change("created", "case-a--1", "Marwa", "d", "A", ai=meta)
    entries = knowledge.read_changelog()
    assert entries and entries[0]["id"]
    found = knowledge.find_changelog_entry(entries[0]["id"])
    assert found and found["ai"]["shape"] == "batch"
    assert knowledge.find_changelog_entry("missing") is None
    print("ai log meta + entry lookup OK")


def test_sanitize_prompt_folds_pending_updates():
    """Sanitize must see unapproved inbox revisions, so rewriting a stale
    vault card cannot silently drop a pending update."""
    system, user = knowledge.build_sanitize_prompt(
        [{"id": "a", "title": "Old card",
          "lessons": ["Old lesson"], "user_notes": "stale notes"}],
        pending_updates=[
            {"card_id": "a", "machine": "pc-b", "user": "Ana",
             "card": {"title": "Old card", "lessons": ["Fuel price update"]}}])
    assert "Pending update" in user
    assert "Fuel price update" in user          # pending content folded in
    assert "Old lesson" in user                 # vault card still present
    assert "Ana" in user                        # credited to its author
    # Without pending updates the prompt is unchanged in shape.
    _s2, u2 = knowledge.build_sanitize_prompt(
        [{"id": "a", "title": "Old card", "lessons": ["Old lesson"]}])
    assert "Pending update" not in u2
    print("sanitize prompt pending-fold OK")


# ---------------------------------------------------------------- graph view

def test_graph_data_links_tags_and_degree():
    """Explicit links + shared-tag associations: deduplicated, self-links and
    missing targets dropped, hairball tag hubs skipped; nodes carry degree."""
    m = {"cards": {
        "a": {"id": "a", "title": "A", "category": "Dispatch",
              "tags": ["load", "receipt"], "status": "approved",
              "links": ["b", "c", "a", "ghost"]},   # self + missing target ignored
        "b": {"id": "b", "title": "B", "category": "Payment",
              "tags": ["pay"], "status": "approved", "links": ["a"]},  # duplicate link
        "c": {"id": "c", "title": "C", "category": "ELD",
              "tags": ["receipt"], "status": "pending", "links": []},
        # 13 cards share a tag -> exceeds _MAX_TAG_HUB, skipped as hairball
        **{f"h{i}": {"id": f"h{i}", "title": f"H{i}", "category": "Other",
                      "tags": ["common"], "status": "approved", "links": []}
           for i in range(13)},
    }}
    g = knowledge.graph_data(m)
    assert g["ok"] is True
    assert len(g["nodes"]) == 16
    by_id = {n["id"]: n for n in g["nodes"]}
    edges = {(e["source"], e["target"], e["kind"]) for e in g["edges"]}
    assert ("a", "b", "link") in edges
    assert ("a", "c", "link") in edges
    assert ("b", "a", "link") not in edges          # duplicate link deduplicated
    assert ("a", "a", "link") not in edges          # self-link dropped
    # 'receipt' tag pair (a,c) already linked explicitly -> link edge wins
    assert all(e["kind"] == "link" for e in g["edges"])
    assert by_id["a"]["degree"] == 2                # a-b link + a-c link
    assert by_id["b"]["degree"] == 1
    assert by_id["c"]["degree"] == 1
    assert by_id["h0"]["degree"] == 0               # hub skipped entirely
    print("graph data OK")


def test_graph_data_tag_edges_and_hub_cap():
    """Shared-tag edges appear as kind 'tag'; a hub of exactly _MAX_TAG_HUB
    cards still connects, one more card skips it."""
    def hub(n):
        return {f"t{i}": {"id": f"t{i}", "title": f"T{i}", "category": "Other",
                          "tags": ["shared"], "status": "approved", "links": []}
                for i in range(n)}
    g = knowledge.graph_data({"cards": hub(knowledge._MAX_TAG_HUB)})
    assert all(e["kind"] == "tag" for e in g["edges"])
    assert len(g["edges"]) == knowledge._MAX_TAG_HUB * (knowledge._MAX_TAG_HUB - 1) // 2
    g2 = knowledge.graph_data({"cards": hub(knowledge._MAX_TAG_HUB + 1)})
    assert g2["edges"] == []                        # hairball guard
    print("graph tag edges OK")


def test_short_title():
    assert knowledge.short_title("  A   B  ") == "A B"     # whitespace collapsed
    assert knowledge.short_title("Lumper fee") == "Lumper fee"
    t = knowledge.short_title("x" * 60)
    assert len(t) == 48 and t.endswith("…")                # trimmed with ellipsis
    assert knowledge.short_title("x" * 48) == "x" * 48     # at cap: unchanged
    print("short title OK")


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("\nall knowledge tests passed")


if __name__ == "__main__":
    main()