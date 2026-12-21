"""Knowledge Vault — a case-by-case knowledge base built from reviewed messages.

Design (locked in specs/knowledge-vault.md):
  * JSON is the source of truth. The AI reads/writes pure JSON; HTML is a
    derived view rendered deterministically by the vault_render functions.
  * The AI NEVER writes markup. It fills a card schema; render_paragraph /
    render_list / render_table / render_links turn it into HTML.
  * `lessons` (1-3 short imperatives) is the unit of injection into
    classification and reply suggestions.
  * Local-first: the vault lives in DATA_DIR/knowledge next to app.db.
    Updates never touch it; every write is atomic (temp file + replace).
  * Forward-compatible with a future centralized hub: deterministic card
    ids (same message on two instances -> same id), plain JSON files, and
    `origin` + `status` fields on every card. Retrieval is local and
    fail-safe — the vault being missing/broken must never affect the
    pipeline.

This module is a thin re-export facade (03-TARGET-STRUCTURE §4 rule 4): the
99 symbols live in the seven `vault_*` implementation modules and are
re-exported here under the original names as the SAME objects, so
`from app import knowledge`, every `knowledge.X(...)` call site and every
patch site keep working untouched. The underscore names `_html_path` and
`_read_card_json` stay exported (H4 — private cross-boundary uses).

VAULT_DIR SEAM (H1): this module's `VAULT_DIR` global is the SINGLE source of
truth at runtime — 7 test sites reassign `knowledge.VAULT_DIR`. No
implementation function caches it at import: `vault_store.vault_dir()` reads
THIS module's attribute at CALL TIME via a lazy import. The re-export below
keeps `knowledge.VAULT_DIR` identical to `vault_store.VAULT_DIR` until a
test repoints the facade global.
"""
from .vault_store import (
    VAULT_DIR,
    CARDS_DIRNAME,
    vault_dir,
    cards_dir,
    _card_path,
    _html_path,
    _manifest_path,
    slugify,
    case_card_id,
    pattern_card_id,
    _empty_manifest,
    load_manifest,
    _rebuild_manifest_from_files,
    _manifest_entry,
    save_manifest,
    _write_json,
    ensure_vault,
    list_cards,
    _MAX_TAG_HUB,
    graph_data,
    short_title,
    read_card,
    save_card,
    delete_card,
    trash_dir,
    backup_card,
    list_trash,
    restore_card,
    _read_card_json,
    _id_title_map,
    regenerate_index,
)
from .vault_validate import (
    CATEGORIES,
    TAGS,
    SECTION_TYPES,
    CARD_TYPES,
    _MAX_TITLE,
    _MAX_LESSON,
    _MAX_NOTES,
    _MAX_CONTENT,
    _MAX_ITEMS,
    _MAX_ROWS,
    _MAX_CELLS,
    _MAX_CELL,
    _MAX_SECTIONS,
    _MAX_TAGS,
    _clean_text,
    _clean_tags,
    _clean_lessons,
    _clean_sections,
    validate_card,
    fallback_card,
)
from .vault_render import (
    render_paragraph,
    render_list,
    render_table,
    render_links,
    HIDDEN_SECTION_HEADINGS,
    render_sections,
    reference_context,
    _ref_anchor,
    _render_reference_section,
    _render_backlinks_section,
    render_card_fragment,
    render_card_document,
)
from .vault_ai import (
    _RESERVED_CARD_FIELDS,
    new_card_id,
    create_card_from_ai,
    update_card_from_ai,
    _JSON_FENCE,
    parse_ai_json,
    _MAX_MANUAL_CARDS,
    manual_cards,
)
from .vault_changelog import (
    _MAX_LOG_ENTRIES,
    _changelog_path,
    _MAX_LOG_RESPONSE,
    ai_log_meta,
    log_change,
    read_changelog,
    find_changelog_entry,
)
from .vault_prompts import (
    _SPLIT_INTENT,
    has_split_intent,
    SPLIT_REMINDER,
    REVIEW_SYSTEM_PROMPT,
    build_review_prompt,
    REPAIR_PROMPT,
    MANUAL_SYSTEM_PROMPT,
    build_manual_prompt,
    UPDATE_SYSTEM_PROMPT,
    build_update_prompt,
    SANITIZE_SYSTEM_PROMPT,
    build_sanitize_prompt,
)
from .vault_search import (
    _STOPWORDS,
    tokenize,
    _score_card,
    retrieve_cards,
    knowledge_context,
    vocabulary,
    SMALL_VAULT_LIMIT,
    TOP_K,
    MAX_INJECTION_CHARS,
)