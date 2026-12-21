"""Renderers — deterministic HTML derived from card JSON.

The AI never writes markup: these functions turn a validated card schema into
HTML. Sections dispatch per type; machine provenance sections
(HIDDEN_SECTION_HEADINGS) stay in the card JSON for MCP/AI but are skipped
in the human view. `link_prefix` is "" for standalone HTML documents or "#"
for in-app fragments (the UI intercepts a[data-card] clicks).

No top-level vault_store import — vault_store imports THIS module at top for
save_card's derived view — so reference_context and render_card_document
reach read_card/load_manifest/_id_title_map via lazy call-time imports.
"""
import html


def render_paragraph(heading: str, content: str) -> str:
    h = f"<h3>{html.escape(heading)}</h3>" if heading else ""
    return f"{h}<p>{html.escape(content)}</p>"


def render_list(heading: str, items, ordered: bool = False) -> str:
    h = f"<h3>{html.escape(heading)}</h3>" if heading else ""
    tag = "ol" if ordered else "ul"
    body = "".join(f"<li>{html.escape(str(i))}</li>" for i in (items or []))
    return f"{h}<{tag}>{body}</{tag}>"


def render_table(heading: str, rows) -> str:
    h = f"<h3>{html.escape(heading)}</h3>" if heading else ""
    trs = []
    for row in (rows or []):
        tds = "".join(f"<td>{html.escape(str(c))}</td>" for c in (row or []))
        trs.append(f"<tr>{tds}</tr>")
    return f"{h}<table>{''.join(trs)}</table>"


def render_links(heading: str, targets, title_of=None, link_prefix: str = "") -> str:
    """Card-id links. `link_prefix` is "" for standalone HTML documents
    (links to sibling .html files) or "#" for in-app fragments (the UI
    intercepts clicks on [data-card] and opens the card panel)."""
    h = f"<h3>{html.escape(heading)}</h3>" if heading else ""
    title_of = title_of or {}
    items = []
    for t in (targets or []):
        label = title_of.get(t, t)
        items.append(
            f"<li><a data-card=\"{html.escape(t)}\" "
            f"href=\"{html.escape(link_prefix + t + '.html')}\">{html.escape(label)}</a></li>")
    return f"{h}<ul class=\"kv-links\">{''.join(items)}</ul>"


# Machine provenance sections (source file names, evidence timestamps) are
# kept in the card JSON — the MCP/AI reads them via read_card — but skipped
# in the human HTML view so people don't see the raw internals.
HIDDEN_SECTION_HEADINGS = {"source"}


def render_sections(sections, title_of=None, link_prefix: str = "") -> str:
    out = []
    for sec in sections or []:
        kind = sec.get("type")
        if str(sec.get("heading", "")).strip().lower() in HIDDEN_SECTION_HEADINGS:
            continue  # provenance: JSON keeps it for AI/MCP, HTML hides it
        if kind == "paragraph":
            out.append(render_paragraph(sec.get("heading", ""),
                                        sec.get("content", "")))
        elif kind == "list":
            out.append(render_list(sec.get("heading", ""), sec.get("items", "")))
        elif kind == "table":
            out.append(render_table(sec.get("heading", ""), sec.get("rows", "")))
        elif kind == "links":
            out.append(render_links(sec.get("heading", ""), sec.get("targets", ""),
                                    title_of, link_prefix))
    return "\n".join(out)


def reference_context(card_id: str, links=None) -> tuple:
    """Build (cards_of, backlinks) for the rich Reference section.

    cards_of: id -> full card dict, for the outgoing targets whose content is
    shown inline. backlinks: ids of cards whose `links` include card_id."""
    from .vault_store import load_manifest, read_card  # lazy: avoids import cycle
    cards_of = {}
    for t in (links or []):
        tgt = read_card(t)
        if isinstance(tgt, dict):
            cards_of[t] = tgt
    backlinks = []
    try:
        mcards = load_manifest().get("cards", {})
        for cid, c in mcards.items():
            if cid != card_id and card_id in (c.get("links") or []):
                backlinks.append(cid)
    except Exception:
        pass
    return cards_of, backlinks


def _ref_anchor(tid, label, link_prefix, cat="", kind=""):
    chips = ""
    if cat:
        chips += f" <span class=\"kv-cat\">{html.escape(cat)}</span>"
    if kind:
        chips += f" <span class=\"kv-meta\">{html.escape(kind)}</span>"
    return (f"<a data-card=\"{html.escape(tid)}\" "
            f"href=\"{html.escape(link_prefix + tid + '.html')}\">"
            f"{html.escape(label)}</a>{chips}")


def _render_reference_section(card, title_of, link_prefix, cards_of):
    """Outgoing links as a rich "Reference" list: each target shows its title
    (clickable), category/kind chips, lessons and detail content inline."""
    targets = card.get("links") or []
    if not targets:
        return ""
    title_of = title_of or {}
    items = []
    for t in targets:
        tgt = (cards_of or {}).get(t)
        label = title_of.get(t) or (tgt.get("title") if tgt else "") or t
        cat = tgt.get("category", "") if tgt else ""
        kind = tgt.get("kind", "") if tgt else ""
        content = ""
        if tgt:
            lessons = tgt.get("lessons") or []
            if lessons:
                content += ("<ul>" + "".join(
                    f"<li>{html.escape(str(x))}</li>" for x in lessons)
                    + "</ul>")
            content += render_sections(tgt.get("sections"), title_of,
                                       link_prefix=link_prefix)
        items.append(
            f"<li>{_ref_anchor(t, label, link_prefix, cat, kind)}{content}</li>")
    return f"<h3>Reference</h3><ul class=\"kv-links\">{''.join(items)}</ul>"


def _render_backlinks_section(card, title_of, link_prefix, backlinks):
    """Incoming links ("Linked from") as a compact clickable list. Hub cards
    can have many backlinks, so titles only — no inline content."""
    if not backlinks:
        return ""
    title_of = title_of or {}
    items = []
    for cid in backlinks:
        label = title_of.get(cid) or cid
        items.append(
            f"<li><a data-card=\"{html.escape(cid)}\" "
            f"href=\"{html.escape(link_prefix + cid + '.html')}\">"
            f"{html.escape(label)}</a></li>")
    return f"<h3>Linked from</h3><ul class=\"kv-links\">{''.join(items)}</ul>"


def render_card_fragment(card: dict, title_of=None, link_prefix: str = "#",
                         cards_of=None, backlinks=None) -> str:
    """In-app HTML panel content for one card (no <html> wrapper).

    `link_prefix` is "#" for the in-app panel (the UI intercepts
    `a[data-card]` clicks) or "" for standalone HTML documents (links point
    at sibling .html files). `cards_of`/`backlinks` come from reference_context
    and power the rich Reference + Linked-from sections."""
    badges = [f"<span class=\"kv-cat\">{html.escape(card.get('category', ''))}</span>"]
    if card.get("driver"):
        badges.append(f"<span class=\"kv-meta\">driver: {html.escape(card['driver'])}</span>")
    if card.get("channel"):
        badges.append(f"<span class=\"kv-meta\">#{html.escape(card['channel'])}</span>")
    badges.append(f"<span class=\"kv-meta\">{html.escape(card.get('updated', ''))}</span>")
    tags = " ".join(f"<span class=\"kv-tag\">{html.escape(t)}</span>"
                    for t in (card.get("tags") or []))
    lessons = render_list("Lessons", card.get("lessons", "")) if card.get("lessons") else ""
    body = render_sections(card.get("sections"), title_of, link_prefix=link_prefix)
    refs = _render_reference_section(card, title_of, link_prefix, cards_of)
    from_links = _render_backlinks_section(card, title_of, link_prefix, backlinks)
    notes = ""
    if card.get("user_notes"):
        notes = ("<h3>User notes</h3><p class=\"kv-notes\">"
                 + html.escape(card["user_notes"]) + "</p>")
    origin = f"<div class=\"kv-origin\">origin: {html.escape(card.get('origin', 'local'))}" \
             f" &middot; status: {html.escape(card.get('status', 'approved'))}</div>"
    return (f"<div class=\"kv-badges\">{''.join(badges)}</div>"
            f"<div class=\"kv-tags\">{tags}</div>"
            f"<h2>{html.escape(card.get('title', ''))}</h2>"
            f"{lessons}{body}{refs}{from_links}{notes}{origin}")


def render_card_document(card: dict, title_of=None) -> str:
    """Standalone HTML document for one card (derived view, best-effort)."""
    if title_of is None:
        from .vault_store import _id_title_map  # lazy: avoids import cycle
        title_of = _id_title_map()
    cards_of, backlinks = reference_context(card.get("id", ""), card.get("links"))
    frag = render_card_fragment(card, title_of, link_prefix="",
                                cards_of=cards_of, backlinks=backlinks)
    return ("<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(card.get('title', 'Knowledge card'))}</title>"
            "<style>body{font:14px/1.6 'Segoe UI',sans-serif;margin:28px;"
            "max-width:760px;color:#222}h2{margin-bottom:4px}h3{color:#4f8cff;"
            "font-size:14px;margin:14px 0 6px}table{border-collapse:collapse}"
            "td,th{border:1px solid #ccc;padding:5px 9px;font-size:13px}"
            ".kv-cat{background:#4f8cff;color:#fff;border-radius:10px;"
            "padding:2px 9px;font-size:12px;margin-right:6px}"
            ".kv-meta{color:#777;font-size:12px;margin-right:8px}"
            ".kv-tag{background:#eef2f8;border:1px solid #d5ddda;border-radius:10px;"
            "padding:1px 8px;font-size:11.5px;margin-right:4px}"
            ".kv-notes{background:#fff8e6;border-left:3px solid #f5b942;"
            "padding:6px 10px}.kv-origin{color:#999;font-size:12px;margin-top:18px}"
            "a{color:#4f8cff}</style></head><body>"
            + frag + "</body></html>")