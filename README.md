# Driver Assistant — Slack message triage for trucking dispatch

A native Windows desktop app that replaces the n8n "My workflow" automation:
polls Slack channels (READ-ONLY), classifies driver messages with an AI —
local (Strata or LM Studio), a **decision model** (Jev/OpenJev via the System
One API: typed questions + probabilities, no text generation), or cloud
(DeepSeek, Kimi, Qwen) — and routes alerts immediately or after a grace
period. Ships with a live activity feed, editable channel list (including a
scan for channels whose names begin with 5 digits), editable prompts and
decision questions, per-provider model-loading settings, and
runtime-configurable tokens and timings — nothing is hardcoded, safe to
distribute.

## Status: DRY-RUN BUILD (pre-go-live)

- **Dry-run is ON by default** and is the go-live switch. While it is on, the
  app cannot post to Slack: alerts are logged as `[DRY-RUN]` events, and the
  write client refuses to construct without explicit approval (enforced by a
  unit test). Turn Dry-run OFF in Settings only after you approve go-live.
- The live n8n workflow was NOT touched and keeps running alongside this app.

## Run

**Easiest:** double-click `Start Driver Assistant.bat`. On first run it
installs Python 3.12 itself if the machine has no Python 3.10+ (per-user
install, no admin rights needed), then the app's Python dependencies — and
then the app window opens **immediately**. Nothing optional ever holds back
startup:

- **It keeps itself up to date.** The repository is public, so every copy can
  update itself with no login and no credentials. A folder downloaded as a ZIP
  has no git history — on first launch the launcher silently converts it into
  a live clone (anonymous fetch, best effort, nothing to configure), and from
  then on it behaves like any clone: on every launch it checks for a newer
  release, and if one exists it updates first (a few seconds), opens the
  updated app, and the activity feed reports the result. If git itself is
  missing it is installed first (winget, else the official per-user installer —
  no admin needed, capped at 3 minutes, never fatal). Anything else unexpected
  — no network, or diverged history — simply starts the app as-is, so updates
  can never hold back startup (a failed conversion is retried on the next
  launch). Updating through the app (Settings → Updates → **Update now**) also
  updates the launcher itself, so every copy gets this behavior after its
  first update.
- **Strata is optional.** Nothing Strata-related ever holds back startup —
  the app runs fully with DeepSeek or any API provider configured in Settings.
  The **app itself** handles Strata: if Strata is the active provider and its
  local server isn't up, it starts Strata in the background on launch using
  your most recently used saved preset (no screens, no questions, nothing is
  ever downloaded from here) and notes it in the activity feed. This only
  works after you've run Strata's guided setup once — on a machine that
  hasn't, the feed tells you to run `strata launch` once to pick and download
  a model (keep the default port 8080 so the app can connect); after that the
  app starts Strata automatically on every launch. To install Strata on a
  machine that doesn't have it: run the official installer once
  (`irm https://github.com/Niko1221/Strata/releases/latest/download/install.ps1 | iex`
  in PowerShell).
- **GitHub CLI (gh)** is provisioned best-effort *after* the app window opens;
  it never delays startup.

In Settings → Strata, **Load models** lists whatever the server is serving, so
you can point the app at your chosen model in one click.

Or manually:

```powershell
pip install -r requirements.txt
python desktop.py     # native app window (recommended)
python run.py         # headless server; open http://127.0.0.1:8322 in a browser
```

Closing the native window stops the app (the server runs inside it).

First-run defaults are seeded into a SQLite database that lives **outside the
app folder**, in `Documents\DriverAssistant\app.db` (honours OneDrive-redirected
Documents). Copying or overwriting the app files therefore never touches your
settings. Existing installs from older versions are migrated automatically on
first start (the old `app\data` / `%LOCALAPPDATA%\DriverAssistant` databases are
copied once; the new location always wins if it already exists).

Tokens are stored only in that local SQLite file, displayed masked/greyed in
the UI, and can be pasted/changed at any time from Settings. Settings →
**Reset everything to defaults** deletes the database and starts fresh
(dry-run ON).

## Updating the app

The app folder is a clone of its **public** GitHub repository
(https://github.com/marwanomran/driver-assistant), so updates are plain
**git fast-forwards** — no zips, no installers, no logins.

- **The launcher self-updates on every launch.** `Start Driver Assistant.bat`
  first makes sure the folder is a git working copy: if git is missing it
  installs it (best effort, capped at 3 minutes), and if the folder is not a
  repo yet — e.g. a ZIP download — it converts it into a clone with an
  anonymous fetch (the repo is public, so no credentials are ever needed and
  nothing pops up to configure). Then it checks for a newer release; if one
  exists it fast-forwards first and opens the updated app (the feed reports
  the result). Beyond that, nothing ever holds back startup — offline, a
  half-finished conversion, or diverged history all just start the app as-is,
  and a failed conversion is retried on the next launch.
- **Checking:** while the app runs it checks the remote in the background (at
  most once per 30 minutes). If a newer version exists, a feed event appears and
  the Settings → Updates banner offers **Update now** — a running app never
  updates on its own; you always decide.
- **Check for updates** (Settings → Updates) forces an immediate check and
  reports "Up to date", "Update available (N commits behind)", or the reason a
  check failed.
- **Update now** runs safety gates first: the working tree must be clean, the
  update must be a fast-forward, and no local commits may diverge from the
  remote. If a gate fails, the update is blocked with an explanation and the app
  keeps running on the current version.
- When the gates pass, the app writes a small detached updater script into your
  data folder, closes, fast-forwards the repo, refreshes Python dependencies
  only if `requirements.txt` changed, and reopens via the launcher. The outcome
  ("Updated to …" / "Update failed: …") is shown in the feed on the next start.

Your settings, tokens, channels, prompts and alert history live in
`Documents\DriverAssistant` and are never touched by updates. Pending delayed
alerts survive because the queue is in the database. A copy that is not a git
repository simply reports "updates unavailable" — every update endpoint
degrades gracefully. (Launching via the .bat converts a plain folder into a
clone first, so this only applies when the app was started directly with
`python desktop.py` from a folder that is not a repo.)

## First-time setup in the UI

1. **Settings** tab → paste your Slack token. Use a **user token (`xoxp-`)** to
   keep the app hidden on Slack: it reads channels *you* belong to, so **no bot
   ever has to be invited** and nothing new appears in your channel member lists.
   Click **Test** to verify auth. (A bot token `xoxb-` also works, but then the
   bot must be added to each channel it reads.)
2. **Channels** tab → add channels by ID, or press **Scan for driver channels**
   (needs the `channels:read` scope) to list every channel whose name starts
   with 5 digits and add them one by one or all at once — driver names are
   parsed from the channel names.
3. **Settings** → pick the AI provider. Click **Load models** to list the
   models available on the provider and pick one from the dropdown (or type a
   name manually). Strata serves whatever model you launched; if you turned on
   an API key in Strata's access screen, paste the same key into the Strata
   card. LM Studio was offline during the build. Cloud alternatives are built
   in — paste an API key to activate:
   - **DeepSeek** — key from platform.deepseek.com (very cheap per message)
   - **Kimi / Moonshot** — key from platform.kimi.ai (or platform.moonshot.cn)
   - **Qwen / DashScope** — key from Alibaba Cloud Model Studio; international
     endpoint is preconfigured, China endpoint is in the hint text
   - **Google AI Studio / Gemini** — key from aistudio.google.com (free tier;
     default gemini-3.5-flash-lite, Load models lists the stronger ones)
   Keys are masked after saving and never leave the server except as Bearer
   auth to the provider you configured. The active provider switch takes
   effect immediately — no restart.
   Only the selected provider is used — the app never silently tries the
   others (a failure shows up as a failed bubble). Each card has an
   **Enabled** toggle: disabling the active provider auto-switches to the
   next enabled one, and at least one must stay enabled. The **Auto-fallback**
   toggle (default OFF) makes automatic flows — classification, thread
   re-check, reply suggestions — try the next enabled provider when one
   fails; manual Test/Chat always use only the provider you pick.
4. **Settings → AI providers → Model loading** (per provider): set **Concurrency**
   — how many AI requests may hit a loaded model at once (default **1**, i.e.
   serialized; decision/llama.cpp models serve best one prompt at a time).
   For LM Studio providers you also get the load parameters used by the
   **Load model** button: context length, eval batch size, number of experts,
   flash attention, KV-cache offload. **Load model** calls LM Studio's
   `POST /api/v1/models/load` and reports the loaded model `type` — `decision`
   means it can serve the System One API.
5. **Settings** → set the **Alert channel** (the Slack channel alerts post to
   once you go live). A built-in alert sound plays out of the box; optionally
   **upload your own** (mp3/wav/ogg/…) to replace it — Remove reverts to the
   built-in default. **Loop the alert sound** (default **ON**) keeps the sound
   playing over and over until every alert is acknowledged on the Alerts tab;
   turn it OFF for a single beep per alert.
6. **Settings → Timing & limits** — scan interval (default 30 s), wait window
   before the thread re-check (default 10 min), and max messages read per
   channel per scan (default 50). Applied on the next cycle, no restart.
7. **Prompt** tab → edit the **classification prompt** and the **thread
   re-check prompt** (used after the wait window to decide whether the issue
   was answered). If the active provider is a **decision** model, edit the
   **decision questions** + **probability thresholds** on the same tab instead
   (see "Decision models" below). On the same tab, the **Driver Rep app
   name** is the name whose mentions trigger an **immediate alert**: it is
   appended at the end of the prompts (and replaces an older hard-coded name
   inside your saved prompts). Mentions are matched loosely — any reasonable
   variation of the name (first name, nickname, different spelling) or the
   role itself ("driver rep", "driver representative") counts. **Detect from
   Slack** fills the field with your workspace name (personal token +
   `users:read`, or a captured browser session), and the field fills itself
   automatically on start while it is blank — nothing is ever overwritten
   without your Save.
8. Watch the **Live activity** feed while it polls and classifies.

### Go-live switch

The **Dry-run** checkbox in Settings is the go-live switch:
- ON (default): alerts are logged to the feed + decision history, nothing posts.
- OFF: alerts post to the configured alert channel via `chat.postMessage`.
  The write client additionally refuses to work unless explicitly approved,
  so it can never fire while dry-run is on. Use **Send test alert** to verify.

With dry-run OFF you can still choose **not** to post: untick **Post alerts to
Slack** (Settings → Alert channel) for **sound-only mode** — alerts still fire
locally (Alerts tab, acknowledgment, and the sound alarm, which keeps looping
until acknowledged) but no message is sent to the alert channel. The toggle
only governs posting; the sound is never affected by it.

### Suggest reply (manual, user-confirmed)

Each alert in the **Alerts** tab has a **Suggest reply** button. The AI drafts
several short acknowledgement replies (existing thread replies are included as
context so suggestions don't repeat them). Pick one, edit if needed, press
**Send** — a confirmation dialog appears, and only then is the text posted as a
thread reply on the driver's message using your Slack user token (`xoxp`).

This is the **only** write path that works while dry-run is ON, and it fires
solely on your explicit confirmation — nothing is ever posted automatically.
The suggestion wording lives in Settings → Prompts → **Reply-suggestion
prompt**, so a knowledge base can be added there later.

## Architecture

```
desktop.py         # native Windows app window (pywebview) entry point
run.py             # headless server entry point (browser mode)
app/
  config.py        # paths, defaults (no secrets)
  db.py            # SQLite: settings, channels, dedup, decisions, delayed queue
  slack_client.py  # READ-ONLY Slack client (history/list/replies, auth.test, users.info)
  ai_client.py     # chat clients (OpenAI protocol) + decisions client
                    # (TypeSafe System One) + parsers + routing
  prompt.py        # default prompts + decision questions/thresholds (editable)
  pipeline.py      # poll → dedup → classify → route; 10-min queue with
                   # full-thread AI re-check on expiry
  activity.py      # WebSocket broadcast + history replay
  server.py        # FastAPI routes + single-page UI
  strata_launch.py # optional local-AI (Strata) background auto-launch
  updater.py       # git-based self-update: version, throttled check, safety
                   # gates, detached updater script (notify-only, no auto-restart)
  static/index.html
scripts/
  launcher_repo_bootstrap.ps1 # one-time: turn a ZIP/plain folder into a clone
                              # (public repo, anonymous fetch, best effort)
  launcher_update_check.ps1  # pre-start check: is this git copy behind origin?
  launcher_update_apply.ps1  # detached apply: fast-forward, refresh deps,
                             # write outcome, relaunch via the .bat
  git_ensure.ps1             # pre-start git provisioning: install git if
                             # missing (winget -> official per-user installer)
tests/
  test_pipeline.py     # mocked Slack/AI unit tests + read-only guard
  test_updater.py      # git update flow vs a local bare remote (no network)
  test_launcher_update.py  # launcher self-update scripts vs fake repos (no network)
  test_repo_bootstrap.py   # ZIP -> clone conversion vs a local bare remote
  test_git_ensure.py       # git provisioning decision tree (hermetic, no install)
  test_strata_launch.py    # Strata auto-launch hook (fake CLI, hermetic)
  test_live_strata.py  # live classification smoke test (Strata)
extracted/
  RECONSTRUCTED_PROMPT.md  # why the prompt was reconstructed + evidence
tools/                     # n8n forensics scripts used during the build
```

Pipeline semantics (match the original n8n flow):
- `Alert now: yes` → immediate alert
- `Requires attention: yes` + `Wait 10 minutes: yes` → persistent delayed
  queue; after the configured wait window (default 10 min, editable in
  Settings → Timing), re-check the thread, then alert or drop
- otherwise → log only
- Dry-run (default ON) turns every alert path into a logged decision + feed event.

The delayed queue is persistent (SQLite) — restarting the app does not lose
pending alerts.

The AI also sees Slack emoji **reactions** on the driver message, its thread
replies, and recent channel messages (they ride along free with
`conversations.history`/`conversations.replies` — no extra API calls). ✅ is
read as "acknowledged/handled", 👀 as "someone is looking at it", and the AI
weighs them when deciding — including on the 10-min re-check, where a
dispatcher's ✅ can mean the issue is already sorted. Reactions are context
only: an alert is never auto-cancelled by a reaction alone, the AI verdict
still decides.

## Decision models (Jev / OpenJev)

Decision models (TypeSafe's Jev family — open reproductions like **openjev**,
**kev**, **clef**) don't generate text. They answer **typed questions** about a
`state` with **probabilities** via the System One API
(`POST {base_url}/systemone`, served by LM Studio for decision models):

- `noul`   -> `{"noul": <probability the statement is true>}`
- `choice` -> `{"choice": <best option>, "probabilities": {...}, "confidence": ..}`
- `score`  -> `{"score": <probability-weighted level index>, "legend": {...}, ..}`

The **OpenJev** provider (`kind: decision`) uses this route; chat providers
(strata, lmstudio, cloud) keep the line-based prompt contract. Both paths
produce the same classification dict, so alert / delayed / log routing is
identical.

Default typed questions (editable in Settings -> Prompt -> "Decision model
questions"):

| question | type | role |
|---|---|---|
| `requires_attention` | noul | does the message need action at all |
| `wait_10_minutes`    | noul | give the team ~10 min before escalating |
| `alert_now`          | noul | payroll / safety / home-time / driver-rep mention (name set in Settings → Prompt) |
| `query_type`         | choice | Dispatch, Maintenance, ELD, Payroll, Safety, Compensation, Coordination, Delay, Complaint, Other |
| `urgency`            | score | can wait -> within hours -> today -> right now |

**Thresholds** (editable): a noul answer counts as "yes" when its probability
is >= the threshold (default 0.5). Optional escalation: when the `urgency`
score's weighted level >= `urgency_alert_level` AND attention is needed, an
immediate alert fires even if `alert_now` said no (default 4.0 = disabled with
4 levels; 3.0 = escalate on "right now").

The thread re-check also becomes a decision (`resolved` noul, threshold
0.5): the state is the original message + its replies. Decision models don't
generate text, so there is no "responded by" name extraction on that path —
the verdict is purely probability-based.

To use it: load a **decision** model in LM Studio (Settings -> provider ->
**Load model**; the response `type` should be `decision`), then switch the
active provider to **OpenJev**. A chat model on that route returns HTTP 501
with a clear error. Every provider has a **concurrency** loading setting
(default 1 = one request at a time) so a loaded model is never overrun.

## Docker (for later homelab deployment)

```bash
docker build -t driver-assistant .
docker run -d -p 8322:8322 -v driver-assistant-data:/app/data driver-assistant
```

Compose snippet:

```yaml
  driver-assistant:
    build: ./driver-assistant
    ports: ["8322:8322"]
    volumes: ["da-data:/app/data"]
    restart: unless-stopped
volumes:
  da-data:
```

## Morning checklist (open questions)

1. **Prompt confirmation** — the original n8n system prompt was not stored
   anywhere (workflow JSON, history, execution data, DB all searched). The
   default was reconstructed from 118 real agent outputs + your stated rules.
   Confirm or paste the original in the Prompt tab.
2. **Alert destination** — currently no posting path exists. Same incoming
   webhook as n8n, or post via bot token to a channel?
3. **"openjev"** — now a first-class **decision provider** (kind: decision,
   prefilled model `openjev`, System One route). LM Studio was unreachable
   during the build, so the decision path is verified with mocked responses
   only — once the LM Studio VM is back, load a decision model there
   (openjev/kev/clef) and press **Test** on the OpenJev provider to confirm
   live. The LM Studio provider is the generic OpenAI-compatible REST route for any
    local model (no pinned model; pick one via Load models).
4. ~~Cancel-if-replied logic~~ — implemented: on 10-min expiry the app pulls
   the full thread (`conversations.replies`) and asks the AI (editable thread
   prompt) whether the issue was answered/fixed; falls back to a cheap
   "any newer message" heuristic if the check fails. Tune the prompt if needed.
5. **5-digit channels** — scan currently offers Add / Add all; confirm policy.
6. **UI password / auth** — none currently (bind to 127.0.0.1 by default).
7. **Timezone** — feed timestamps are local machine time.