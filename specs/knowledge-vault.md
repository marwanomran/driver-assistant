# Knowledge Vault Feature — Full Plan (v1.0.25+)

## Goal

A case-by-case knowledge base built from user-reviewed chat messages, stored as
structured JSON cards on disk, rendered graphically in the app, written by the AI
from reviewed messages, and injected back into classification and reply
suggestions. Zero install friction, provider-agnostic, never touched by updates.

**Core principles:**
- **JSON is the source of truth.** The AI reads and writes pure JSON. HTML is a
  derived view for humans only.
- **Pre-built render functions.** The AI fills a schema; our code deterministically
  renders HTML (`render_paragraph`, `render_list`, `render_table`, `render_links`).
  The AI never writes markup.
- **AI-readability first.** Retrieval and injection work off structured fields
  (`lessons`, `category`, `tags`), never stripped HTML.
- **Local-first.** Vault lives in `Documents\DriverAssistant\knowledge\`, next to
  `app.db`. Updates never touch it.

---

## 1. Vault structure

```
Documents\DriverAssistant\knowledge\
  vault.json                          <- manifest (auto-maintained by the app)
  cards\
    case-<channel-slug>--<ts>.json    <- canonical card (AI reads/writes)
    case-<channel-slug>--<ts>.html    <- derived view (rendered by our code)
    pattern-<slug>.json / .html       <- aggregated learnings
    driver-<name-slug>.json / .html   <- driver context (optional)
  index.html                          <- derived list view, regenerated on change
```

**Card schema:**
```json
{
  "id": "case-22933-tymir-dewitt--1702345678.000100",
  "type": "case",
  "title": "Lumper fee - Maintenance, wait 10 min",
  "category": "Maintenance",
  "driver": "Tymir Dewitt",
  "channel": "22933_tymir-dewitt-au",
  "tags": ["lumper", "payment", "unload"],
  "lessons": [
    "Lumper fees are Maintenance, not Driver Rep payroll.",
    "Wait 10 minutes before alerting; never alert-now."
  ],
  "sections": [
    {"type": "paragraph", "heading": "What happened", "content": "..."},
    {"type": "list", "heading": "Rules", "items": ["..."]},
    {"type": "table", "heading": "Comparison", "rows": [["a","b"]]},
    {"type": "links", "heading": "Related", "targets": ["pattern-lumper-fees"]}
  ],
  "user_notes": "Confirmed with team: ...",
  "origin": "local",
  "status": "approved",
  "updated": "2026-12-14"
}
```

Key points:
- `type` in {case, pattern, driver}; `lessons` is the **unit of injection** —
  1–3 short imperatives.
- Deterministic filenames: re-reviewing the same message updates the same card
  (idempotent).
- Links reference card ids, not filenames — no HTML parsing anywhere on the AI path.
- `vault.json` manifest: `{id, title, category, tags, lessons, links, status,
  updated}` per card, regenerated on every write.

---

## 2. Review-button flow

- **Where:** a "Review" button in each bubble's `.b-head` row in the event feed
  (`bubbleHtml`, `static/index.html:522`), shown only on bubbles with a
  classification result.
- **Modal:** reuses the existing `#chat-modal` pattern. Shows: message text,
  channel, classification chips + reasoning, a **notes textarea**, and
  **Send to AI** / **Cancel**.
- **Endpoint:** `POST /api/knowledge/review` with
  `{channel_id, ts, text, sender, result, notes}`.
- **Flow:** build prompt (message + classification + notes + controlled vocabulary
  + existing-card list) -> `ai_client.chat()` with the **active chat provider**
  -> validate JSON schema -> render HTML -> write card + manifest -> publish feed
  event -> return `{ok, card_id, title}`.
- **Errors:** decision-model provider -> clear error ("Review requires a chat
  provider"). Malformed JSON -> one retry with a repair prompt, then surface raw
  text. Never crash the pipeline.

---

## 3. AI card-writing

**Prompt gives the AI:**
1. The original message + classification + user notes.
2. The **controlled vocabulary** — allowed `category` values and canonical `tags`
   drawn from the existing manifest (biggest readability lever: consistent
   vocabulary makes keyword retrieval work).
3. The **existing card list** (id + title) for link decisions.
4. The exact JSON schema + "return only JSON, no markdown fences."

**Server-side validation:**
- Required: `title`, `type`, `sections`. `type` in {case, pattern, driver}.
- Sections validated per type; unknown section types dropped.
- Link targets restricted to existing card ids; dead links dropped.
- `lessons` capped at 3 bullets; string lengths capped.
- **Fallback:** non-JSON output wrapped as a minimal card with raw text in one
  paragraph section — keep the knowledge rather than lose it.

---

## 4. In-app rendering (Knowledge tab)

- New **"Knowledge"** tab next to Channels / Alerts / Settings.
- **Graph view:** nodes = cards, edges = explicit `schema.links` plus faint
  shared-tag associations (manifest only — no HTML parsing). Vendored offline
  JS lib `3d-force-graph` (three.js bundled) in `app/static/vendor/`. Hover
  highlights neighbours; click node -> open card; the "Browser" button opens
  the same graph full-window at `/graph`.
- **Card view:** rendered HTML panel + "Edit notes" button (manual append to
  `user_notes`, no AI).
- **Search:** filter by title / category / tags / lesson text; results list ->
  click to open.
- **Index view:** auto-generated list of all cards (title, category, tags, date).

---

## 5. Retrieval injection

**Where:** classification (`pipeline._ai_classify`) and suggest-responses
(`/api/suggest-responses`). Thread re-check is a deliberate follow-up, not v1.

**Logic (reads only `vault.json` + structured card fields — no HTML):**
- Tokenize the incoming message; score cards by keyword overlap with
  title/tags/lessons.
- Boost +3 for category match, +2 per tag match.
- Top 3 cards.

**Two modes:**
- **Small vault (<= ~20 cards):** dump the entire manifest's lessons — skip
  retrieval entirely. Common case for a long time.
- **Larger vault:** top-3 retrieval, lessons only.

**Injection format (bounded ~300–600 chars):**
```
Learned from reviewed messages:
- [Maintenance] Lumper fees are Maintenance, not Driver Rep payroll. Wait 10 min
  before alerting; never alert-now.
- [Dispatch] Queue delays at shippers: check wait time before escalating.

Use these to inform classification. The current message is still the primary signal.
```

**Guardrails:** empty vault or retrieval failure -> skip silently (fail-safe).
Injection bounded so it fits small local models. Retrieval is pure stdlib Python
— works even if the provider is down. Knowledge only *informs*; never overrides
the primary signal.

---

## 6. Provider story

- Card-writing uses the **active chat provider** (no separate setting) —
  Strata/LM Studio for free offline use, DeepSeek/Kimi/etc. as cloud options
  already wired in `DEFAULT_PROVIDERS`.
- Decision-only providers (`openjev`) get a clear error on Review; they can't
  draft text.
- Retrieval and injection are provider-free.
- Non-technical friends: local Strata by default, DeepSeek an optional upgrade —
  same feature either way.

---

## 7. Install / update story

- Ships entirely through the existing .bat / git-pull update mechanism. **No .bat
  changes, no new dependencies** (stdlib `json`, existing AI client, existing web UI).
- Vault folder auto-creates on first Review.
- `Documents\DriverAssistant\` is never touched by updates; settings/history intact.

---

## 8. Branch, testing, shipping

- **Branch:** `feature/knowledge-vault` off `main` (`v1.0.24`, `5962eea`).
  Production untouched until merge. This spec is committed into the branch as
  `specs/knowledge-vault.md`.
- **Tests:** vault creation, schema validation, renderer functions, link pruning,
  retrieval scoring, manifest regeneration; integration: Review -> API -> AI ->
  card saved -> feed event.
- **Live test:** review a few real messages, verify cards + graph + search,
  confirm classification/suggest-reply don't regress with injection on.
- **Version:** `v1.0.25` (tag-driven), force-update via existing endpoint flow,
  plain-language guidance.

---

## 9. Future: centralized hub (v1 stays local, but stays compatible)

Later plan: host the vault centrally on the user's PC (domain + hub mode of this
same app), with all instances reading/writing to it and a reviewer guarding
submissions. v1 must not block this. Choices made now:

- **Stable deterministic card IDs** (`case-<channel>--<ts>`) — same message on two
  instances yields the same ID; sync merges naturally.
- **Plain JSON files, no DB** — file-level sync, `updated` as tiebreaker, no merge
  conflicts.
- **Two forward-compat fields in the schema from day one (near-zero cost):**
  - `origin`: provenance (`"local"` or instance ID) — hub can trust-filter later.
  - `status`: `"approved" | "pending"` — locally defaults to `approved` (the Review
    button is the approval); hub submissions from other machines land `pending`
    until reviewed. Retrieval skips `pending` cards.
- **Retrieval stays local** — every instance keeps its own vault copy and queries
  local files. The hub is a distribution + review point, never a live dependency:
  if the hub is down, instances keep working fully offline (matches the
  best-effort/non-fatal update rule).
- **Hub mode = a flag on this same app** + small sync API; instances get a hub URL
  in Settings (same pattern as provider `base_url`). No separate install.
- **Privacy:** centralization means reviewed content flows to the hub — must be
  **opt-in per instance**; default stays fully local (same pattern as the
  auto-fallback toggle).

---

## Locked decisions

1. JSON canonical + HTML derived (AI never writes HTML)
2. Active chat provider for card-writing
3. Case + pattern cards (driver cards optional/later)
4. Retrieval into classification + suggest-reply only for v1
5. Controlled vocabulary + `lessons` field for AI-readability
6. Small-vault dump-everything mode before keyword retrieval
7. Forward-compat for centralized hub: `origin` + `status` fields, stable IDs,
   local retrieval, opt-in sync (hub itself is future work, not v1)