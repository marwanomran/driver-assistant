"""Driver Assistant — Slack login helper (separate process).

Why a separate process? pywebview's WebView2 backend hands every window in a
process the SAME user-data folder; a second in-process window therefore hits
a locked folder and renders blank screens (and can crash the whole app).
This helper runs the login window in its own process with its own persistent
folder, so the main app is never affected.

Flow:
  1. desktop.py launches this script with the workspace URL + server URL.
  2. The user signs in to Slack in this window (login persists between uses).
  3. Once signed in, the helper reads the channel list straight from the
     page's HTML (scrolling the virtualized sidebar to collect every row)
     and posts it to the main app (/api/channels/imported). No Slack API
     calls are made, so this works even while Slack rate-limits the account.
  4. Session capture is NOT attempted automatically: it would call Slack's
     API while the account may be rate-limited, and the xoxc route proved
     unreliable. A green "Capture Slack session" button is still injected
     into the page as a manual fallback.

Design notes (why this file looks the way it does):
  * The js_api object exposes ONLY methods. pywebview introspects every
    non-callable attribute of the js_api on every page navigation; exposing
    the window object there makes it walk the whole WinForms/WebView2 COM
    graph from a background thread, which floods the log with UI-thread
    errors and can crash the process. Window state lives in module globals.
  * The poll thread only uses evaluate_js (which pywebview marshals to the
    UI thread). It never calls get_cookies in a loop — that is a blocking
    Invoke+Semaphore from a background thread and contends with the UI.
  * The storage-folder lock is claimed atomically (O_EXCL) so two helpers
    can never race for the same WebView2 folder.

Run standalone (for testing):
  python slack_login_helper.py https://spotterai.slack.com http://127.0.0.1:8321
"""
import faulthandler
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

POLL_SECONDS = 2.0
# A poll round-trip can legitimately take up to pywebview's 20 s "wait for
# the window to be ready" budget, so anything above that is a wedged call.
POLL_ROUND_TIMEOUT = 25.0
MAX_POLL_TIMEOUTS = 3
MAX_CAPTURE_RETRIES = 5   # manual 'Capture Slack session' button only
SCRAPE_RETRY_SECONDS = 30.0  # gap between scrape attempts while signed in
MAX_SCRAPE_ROUNDS = 90      # scroll steps per scrape (sidebar height bound)
SCRAPE_STALL_ROUNDS = 6     # rounds with no new channel before giving up
XOXC_RE = re.compile(r"xoxc-[A-Za-z0-9-]+")
LOCK_NAME = "helper.lock"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def _validate_pair(xoxc: str, d: str):
    """Check a candidate (xoxc, d) against Slack's auth.test (READ-only).

    Returns (ok, detail). Validating BEFORE storing is what keeps stale cached
    tokens from ever being saved: only a pair Slack actually accepts is stored.
    """
    req = urllib.request.Request(
        "https://slack.com/api/auth.test",
        headers={"Authorization": f"Bearer {xoxc}", "Cookie": f"d={d}",
                 "User-Agent": _UA,
                 "Origin": "https://app.slack.com",
                 "Referer": "https://app.slack.com/",
                 "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            j = json.loads(r.read())
        return bool(j.get("ok")), str(j.get("error") or "ok")
    except Exception as e:
        return False, str(e)


_WINDOW = None            # set once the pywebview window exists
_SERVER_URL = ""
_WORKSPACE_URL = ""       # page URL passed at launch (workspace domain hint)
_STATE = {"captured": False, "scraped": False}
_STATE_LOCK = threading.Lock()

# One combined probe per poll: re-injects the capture button into slack.com
# pages (navigation wipes it) and reports the current URL so the completed
# sign-in can be detected without touching cookies. Idempotent.
PROBE_JS = r"""
(function () {
  try {
    var href = location.href;
    if (!/(^|\.)slack\.com$/.test(location.hostname)) {
      return JSON.stringify({ href: href, inject: 'skip' });
    }
    if (!document.body) {
      return JSON.stringify({ href: href, inject: 'nobody' });
    }
    var inject = 'exists';
    if (!document.getElementById('da-cap-btn')) {
      var b = document.createElement('button');
      b.id = 'da-cap-btn';
      b.textContent = 'Capture Slack session';
      b.style.cssText = 'position:fixed;right:16px;bottom:16px;z-index:2147483647;' +
        'background:#2eb67d;color:#fff;border:none;border-radius:8px;padding:10px 16px;' +
        'font:600 14px system-ui,sans-serif;cursor:pointer;box-shadow:0 2px 10px rgba(0,0,0,.35)';
      b.title = 'Reads the Slack session cookies and connects Driver Assistant ' +
                'to Slack (read-only).';
      b.onclick = function () {
        b.disabled = true;
        b.textContent = 'Capturing…';
        window.pywebview.api.capture().then(function (r) {
          b.disabled = false;
          b.textContent = (r && r.ok) ? 'Session captured ✓' : 'Capture failed — try again';
          b.title = (r && (r.message || r.error)) || '';
        }).catch(function (e) {
          b.disabled = false;
          b.textContent = 'Capture failed — try again';
          b.title = String(e);
        });
      };
      document.body.appendChild(b);
      inject = 'injected';
    }
    // Hook the live client's API calls to capture the token it actually
    // uses RIGHT NOW. Cached storage (localConfig_v2) can hold a stale
    // token, which is why previous captures were rejected by Slack. The
    // hook is idempotent and never breaks the page.
    if (!window.__daIntercepted) {
      window.__daIntercepted = true;
      window.__daCaptured = { xoxc: "" };
      var grab = function (tok) {
        try {
          var m = /xoxc-[A-Za-z0-9-]+/.exec(String(tok || ""));
          if (m && !window.__daCaptured.xoxc) window.__daCaptured.xoxc = m[0];
        } catch (e) { /* never break the page */ }
      };
      window.__daGrab = grab;
      var _of = window.fetch;
      if (_of) {
        window.fetch = function (input, init) {
          try {
            var h = (init && init.headers) || (input && input.headers) || null;
            var tok = "";
            if (h) {
              if (typeof h.get === "function") {
                tok = h.get("authorization") || h.get("Authorization") || "";
              } else {
                tok = h["authorization"] || h["Authorization"] || "";
              }
            }
            if (!tok && init && typeof init.headers === "string") {
              tok = init.headers;
            }
            grab(tok);
          } catch (e) { /* never break the page */ }
          return _of.apply(this, arguments);
        };
      }
      try {
        var _srh = XMLHttpRequest.prototype.setRequestHeader;
        XMLHttpRequest.prototype.setRequestHeader = function (k, v) {
          if (String(k).toLowerCase() === "authorization") grab(v);
          return _srh.apply(this, arguments);
        };
      } catch (e) { /* never break the page */ }
      // RequestEvent observer: catches the Authorization header of ANY
      // future fetch/XHR even when the caller omits it from init/headers
      // (Slack sets it via the request object). Idempotent; safe no-op if
      // the browser lacks RequestObserver.
      try {
        if (typeof PerformanceObserver === "function"
            && !window.__daReqObserved) {
          window.__daReqObserved = true;
          var po = new PerformanceObserver(function (list) {
            list.getEntries().forEach(function (en) {
              try {
                if (typeof en.header === "function") grab(en.header("Authorization"));
              } catch (e) { /* ignore */ }
            });
          });
          po.observe({ type: "resource", buffered: true });
        }
      } catch (e) { /* never break the page */ }
    }
    return JSON.stringify({ href: href, inject: inject });
  } catch (e) {
    return JSON.stringify({ href: location.href, inject: 'err:' + e });
  }
})()
"""

# Reads the channel list straight out of the rendered page. Slack renders the
# sidebar as a VIRTUALIZED list (only the visible rows exist in the DOM), so
# each call scrolls the sidebar one step and reports the rows now rendered;
# the Python side accumulates across calls until the bottom is reached.
# Zero network calls — works even while Slack rate-limits the account.
SCRAPE_JS = r"""
(function () {
  try {
    // Channel rows are virtualized sidebar items. The channel id is NOT in
    // an href (there are no anchors) — it lives in the row's id attribute
    // (e.g. id="C0BT75AKRHP"), with data-qa-channel-sidebar-channel-id and
    // data-item-key as backups. IDs are [CG] + 9-10 chars.
    var ID_RE = /^[CG][A-Z0-9]{9,}$/;
    var rows = document.querySelectorAll(
        '.p-channel_sidebar__static_list__item');
    var items = [];
    var seen = {};
    for (var i = 0; i < rows.length; i++) {
      var el = rows[i];
      var id = String(el.id || '').trim().toUpperCase();
      if (!ID_RE.test(id)) {
        id = String(el.getAttribute('data-qa-channel-sidebar-channel-id') || '')
             .trim().toUpperCase();
      }
      if (!ID_RE.test(id)) {
        id = String(el.getAttribute('data-item-key') || '')
             .trim().toUpperCase();
      }
      // Final validation: every id source may have failed (e.g. a section
      // heading whose data-item-key is a virtual-list key like "Vall_...").
      // Only push ids that actually match the channel-id shape.
      if (!id || !ID_RE.test(id) || seen[id]) continue;
      seen[id] = true;
      var nameEl = el.querySelector('[class*="channel_name"]');
      var name = String((nameEl ? nameEl.textContent : el.textContent) || '')
                   .replace(/\s+/g, ' ').trim().slice(0, 80);
      items.push({ id: id, name: name,
                   is_private: id.charAt(0) === 'G' ||
                     !!el.querySelector('[class*="lock"]') });
    }

    // Scroll container: the sidebar's virtualized-list scroller.
    var sb = document.querySelector('.p-channel_sidebar');
    var scroller = sb ? sb.querySelector('.c-scrollbar__hider') : null;
    if (!scroller && sb) {
      var all = sb.querySelectorAll('*');
      for (var s = 0; s < all.length; s++) {
        var st = getComputedStyle(all[s]);
        if ((st.overflowY === 'auto' || st.overflowY === 'scroll') &&
            all[s].scrollHeight > all[s].clientHeight + 20) {
          scroller = all[s]; break;
        }
      }
    }

    var done = false, top = -1, height = 0, client = 0;
    if (scroller) {
      height = scroller.scrollHeight;
      client = scroller.clientHeight;
      if (window.__daScrollTop) {
        // First round: jump to the top so a sidebar left scrolled from an
        // earlier session is still covered from the beginning. Consumed once.
        window.__daScrollTop = false;
        scroller.scrollTop = 0;
      } else if (scroller.scrollTop + client >= height - 12) {
        // Bottom reached: this round's collect already covered the last
        // rows — nothing more to scroll.
        done = true;
      } else {
        scroller.scrollTop = Math.min(height,
            scroller.scrollTop + Math.max(120, client * 0.6));
      }
      try { scroller.dispatchEvent(new Event('scroll', { bubbles: true })); }
      catch (e) { /* older engines */ }
      top = scroller.scrollTop;
    }
    return JSON.stringify({ items: items, scroller: !!scroller,
                            done: done, top: top, height: height,
                            client: client });
  } catch (e) {
    return JSON.stringify({ items: [], scroller: false, done: true,
                            err: String(e) });
  }
})()
"""

# One-shot diagnostic: what is actually on the page when the scrape finds
# nothing (rate-limit screen? sidebar still loading? unexpected markup?).
# Logged only when the page state changes, so retries don't spam the log.
DIAG_JS = r"""
(function () {
  try {
    // Channel IDs are [CG] + 9-10 alphanumeric chars (11 total, e.g.
    // C0BJL9CRQUB). Match a token that is NOT followed by another alnum.
    var ID_TOK = /[CG][A-Z0-9]{9,}(?![A-Z0-9])/;
    // 1) Substring attribute scan: attributes whose value contains a
    //    channel-ID-like token (e.g. "val_C0...", "C0...-179...", the exact
    //    id, or a data-channel-id). Deduped by attr+token.
    var hits = [];
    var seenHit = {};
    var els = document.querySelectorAll('*');
    for (var i = 0; i < els.length && hits.length < 60; i++) {
      var attrs = els[i].attributes;
      for (var a = 0; a < attrs.length; a++) {
        var v = attrs[a].value || '';
        var m = v.match(ID_TOK);
        if (!m) continue;
        var key = attrs[a].name + '=' + m[0];
        if (seenHit[key]) continue;
        seenHit[key] = true;
        hits.push({ attr: attrs[a].name, val: v.slice(0, 56),
                    tag: els[i].tagName,
                    txt: (els[i].textContent || '')
                         .replace(/\s+/g, ' ').trim().slice(0, 30) });
      }
    }
    // 2) Virtual-list key pattern of every sidebar row — reveals whether
    //    the row's id/data-item-key embeds the channel id.
    var rows = document.querySelectorAll('.p-channel_sidebar__static_list__item');
    var rowKeys = [];
    for (var r = 0; r < rows.length && rowKeys.length < 45; r++) {
      var el = rows[r];
      rowKeys.push({ id: (el.id || '').slice(0, 44),
                    key: (el.getAttribute('data-item-key') || '').slice(0, 44),
                    txt: (el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 36) });
    }
    // 3) Scrollable elements inside the sidebar (for the scroll strategy).
    var sb = document.querySelector('.p-channel_sidebar');
    var scrollables = [];
    if (sb) {
      var all = sb.querySelectorAll('*');
      for (var s = 0; s < all.length && scrollables.length < 10; s++) {
        var st = getComputedStyle(all[s]);
        if ((st.overflowY === 'auto' || st.overflowY === 'scroll') &&
            all[s].scrollHeight > all[s].clientHeight + 20) {
          scrollables.push({ tag: all[s].tagName,
                             cls: String(all[s].className).slice(0, 80),
                             sh: all[s].scrollHeight, ch: all[s].clientHeight });
        }
      }
    }
    // 4) React fiber scan: channel data may live in component props even
    //    though no attribute exposes it. Walk up the fiber chain from each
    //    sidebar row looking for objects with a channel-like id.
    var ID_FULL = /^[CG][A-Z0-9]{9,}(-[0-9.]+)?$/;
    function scanObj(obj, depth, out) {
      if (!obj || typeof obj !== 'object' || depth > 8 || out.length >= 4) return;
      try {
        if (typeof obj.id === 'string' && ID_FULL.test(obj.id)) { out.push(obj.id); return; }
      } catch (e) { /* getter */ }
      var keys;
      try { keys = Object.keys(obj); } catch (e) { return; }
      for (var x = 0; x < keys.length && x < 25; x++) {
        var k = keys[x];
        if (k === 'children' || k === '_owner' || k === 'stateNode' ||
            k === '_store' || k === 'context') continue;
        try { scanObj(obj[k], depth + 1, out); } catch (e) { /* skip */ }
      }
    }
    var fiberRows = [];
    for (var f = 0; f < rows.length && fiberRows.length < 25; f++) {
      var el2 = rows[f];
      var txt = (el2.textContent || '').replace(/\s+/g, ' ').trim();
      if (!txt) continue;
      var fk = '';
      var ok = Object.keys(el2);
      for (var j = 0; j < ok.length; j++) {
        if (ok[j].indexOf('__reactFiber') === 0 ||
            ok[j].indexOf('__reactInternalInstance') === 0) { fk = ok[j]; break; }
      }
      var entry = { txt: txt.slice(0, 40), hasFiber: !!fk, ids: [] };
      var start = el2[fk] || null;
      if (!start && el2.firstElementChild) {
        var ck = Object.keys(el2.firstElementChild);
        for (var cj = 0; cj < ck.length; cj++) {
          if (ck[cj].indexOf('__reactFiber') === 0 ||
              ck[cj].indexOf('__reactInternalInstance') === 0) {
            start = el2.firstElementChild[ck[cj]]; break;
          }
        }
      }
      var ids = [];
      var hops = 0;
      while (start && hops < 40 && !ids.length) {
        try { scanObj(start.memoizedProps, 0, ids); } catch (e) { /* skip */ }
        if (!ids.length) {
          try { scanObj(start.pendingProps, 0, ids); } catch (e) { /* skip */ }
        }
        start = start.return;
        hops++;
      }
      entry.ids = ids.slice(0, 3);
      fiberRows.push(entry);
    }
    // 5) Client caches: the channel list may be cached in storage.
    var storageHits = [];
    function scanStorage(store, label) {
      try {
        for (var i2 = 0; i2 < store.length && storageHits.length < 25; i2++) {
          var k2 = store.key(i2) || '';
          var v2 = store.getItem(k2) || '';
          var ids = v2.match(ID_TOK) || [];
          if (ids.length) {
            storageHits.push({ where: label, key: k2.slice(0, 50),
                              len: v2.length, uniq: ids.length,
                              ids: ids.slice(0, 6) });
          }
        }
      } catch (e) { /* unavailable */ }
    }
    scanStorage(localStorage, 'local');
    scanStorage(sessionStorage, 'session');
    var txt2 = String((document.body && document.body.innerText) || '')
                .replace(/\s+/g, ' ').trim();
    return JSON.stringify({
      href: location.href,
      title: document.title,
      rowCount: rows.length,
      attrHits: hits,
      rowKeys: rowKeys,
      fiberRows: fiberRows,
      storageHits: storageHits,
      scrollables: scrollables,
      bodyStart: txt2.slice(0, 200)
    });
  } catch (e) { return JSON.stringify({ err: String(e) }); }
})()
"""

# Shown once the channel list has been scraped and stored.
IMPORTED_BANNER_JS = r"""
(function () {
  try {
    if (!document.body) return 'nobody';
    if (!document.getElementById('da-imported-banner')) {
      var n = document.createElement('div');
      n.id = 'da-imported-banner';
      n.textContent = '✓ Channels imported into Driver Assistant — you can ' +
                      'close this window.';
      n.style.cssText = 'position:fixed;top:12px;left:50%;transform:translateX(-50%);' +
        'z-index:2147483647;background:#2eb67d;color:#fff;border-radius:8px;' +
        'padding:12px 18px;font:600 14px system-ui,sans-serif;' +
        'box-shadow:0 2px 10px rgba(0,0,0,.35)';
      document.body.appendChild(n);
    }
    var btn = document.getElementById('da-cap-btn');
    if (btn) btn.remove();
    return 'ok';
  } catch (e) { return 'err:' + e; }
})()
"""

# Shown once the session has been captured successfully.
BANNER_JS = r"""
(function () {
  try {
    if (!document.body) return 'nobody';
    if (!document.getElementById('da-cap-banner')) {
      var n = document.createElement('div');
      n.id = 'da-cap-banner';
      n.textContent = '✓ Slack session captured — you can close this window. ' +
                      'Channel reads now work in Driver Assistant.';
      n.style.cssText = 'position:fixed;top:12px;left:50%;transform:translateX(-50%);' +
        'z-index:2147483647;background:#2eb67d;color:#fff;border-radius:8px;' +
        'padding:12px 18px;font:600 14px system-ui,sans-serif;' +
        'box-shadow:0 2px 10px rgba(0,0,0,.35)';
      document.body.appendChild(n);
    }
    var btn = document.getElementById('da-cap-btn');
    if (btn) btn.remove();
    return 'ok';
  } catch (e) { return 'err:' + e; }
})()
"""


def log(msg):
    print(f"[helper] {msg}", flush=True)


def _get_cookies_safe(timeout: float = 15.0):
    """Read the window's cookies without risking a permanent hang.

    Window.get_cookies() marshals to the UI thread and blocks on a
    semaphore. If the underlying WebView2 cookie task faults (e.g. the
    window is closing, or the first navigation never completed so the
    target URL is still None), the semaphore is never released and the
    caller hangs forever. Two guards: refuse to call it while the window
    still has no URL, and run the call on a throwaway thread so a wedged
    call degrades into a timeout error instead of hanging the caller.
    """
    try:
        current = _WINDOW.get_current_url() or ""
    except Exception:
        current = ""
    if not current:
        raise RuntimeError("the login window is still loading — wait for the "
                           "Slack page to appear, then try again")

    box = {}

    def worker():
        try:
            box["cookies"] = _WINDOW.get_cookies()
        except Exception as e:
            box["error"] = e

    t = threading.Thread(target=worker, name="cookies-read", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError("reading the window cookies timed out — wait a few "
                           "seconds and try again")
    if "error" in box:
        raise box["error"]
    return box.get("cookies") or []


class HelperAPI:
    """Exposed to this window's JS as window.pywebview.api.

    IMPORTANT: methods only. pywebview introspects every non-callable
    attribute of the js_api object on every navigation; anything holding a
    reference to the window (or any COM object) there gets walked from a
    background thread and crashes the process. State lives in module globals.
    """

    # ---- credential discovery -------------------------------------------
    def find_credentials(self):
        """Return (d_cookie, xoxc) from the window's cookies."""
        d = ""
        xoxc = ""
        for sc in _get_cookies_safe():
            for name, morsel in sc.items():
                value = morsel.value or ""
                if name == "d" and value:
                    d = value
                if XOXC_RE.fullmatch(name):
                    xoxc = name
                elif not xoxc:
                    m = XOXC_RE.search(value)
                    if m:
                        xoxc = m.group(0)
        return d, xoxc

    # ---- token discovery --------------------------------------------------
    def _find_live_token(self, wait: float = 0.0) -> str:
        """Return the xoxc token the live Slack client is sending right now.

        PROBE_JS hooks fetch/XHR and records the Authorization token of real
        API calls into window.__daCaptured. With wait > 0, poll briefly for
        the token to appear: the hook is installed a poll round after page
        load, and the client's first API calls may precede it.
        """
        js = ("(() => { try { return JSON.stringify("
              "{token: (window.__daCaptured && window.__daCaptured.xoxc) || ''}"
              "); } catch (e) { return JSON.stringify({token: ''}); } })()")
        deadline = time.time() + wait
        while True:
            tok = ""
            try:
                raw = _WINDOW.evaluate_js(js)
                if isinstance(raw, dict):
                    info = raw
                elif isinstance(raw, str):
                    info = json.loads(raw)
                else:
                    info = {}
                tok = info.get("token") or ""
            except Exception as e:
                log(f"live token read failed: {e!r}")
            if tok or time.time() >= deadline:
                return tok
            time.sleep(0.5)

    def _find_xoxc_candidates(self):
        """Every xoxc-looking token in web storage, as (source, token) pairs.

        localConfig_v2 first (the key Slack caches its config under), then
        every other localStorage/sessionStorage key. Cached values can be
        stale, so callers must validate each candidate before use.
        """
        js = (
            "(() => { try {"
            "  const rx = /xoxc-[A-Za-z0-9-]+/;"
            "  const out = [];"
            "  const v = localStorage.getItem('localConfig_v2') || '';"
            "  const m0 = v.match(rx);"
            "  if (m0) out.push(['localConfig_v2', m0[0]]);"
            "  for (let i = 0; i < localStorage.length; i++) {"
            "    const k = localStorage.key(i);"
            "    if (k === 'localConfig_v2') continue;"
            "    const m = (localStorage.getItem(k) || '').match(rx);"
            "    if (m) out.push([k, m[0]]);"
            "  }"
            "  for (let i = 0; i < sessionStorage.length; i++) {"
            "    const k = sessionStorage.key(i);"
            "    const m = (sessionStorage.getItem(k) || '').match(rx);"
            "    if (m) out.push(['session:' + k, m[0]]);"
            "  }"
            "  return JSON.stringify(out);"
            "} catch (e) { return JSON.stringify([]); } })()"
        )
        pairs = []
        try:
            raw = _WINDOW.evaluate_js(js)
            if isinstance(raw, list):
                pairs = raw
            elif isinstance(raw, str):
                pairs = json.loads(raw)
        except Exception as e:
            log(f"storage scan failed: {e!r}")
        seen = set()
        out = []
        for p in pairs or []:
            if (isinstance(p, (list, tuple)) and len(p) == 2
                    and str(p[1]) not in seen):
                seen.add(str(p[1]))
                out.append((str(p[0]), str(p[1])))
        return out

    def _find_xoxc_in_html(self) -> str:
        """Last-resort scan of the rendered page source for a token."""
        try:
            html = _WINDOW.evaluate_js(
                "document.documentElement.outerHTML") or ""
            m = XOXC_RE.search(html)
            return m.group(0) if m else ""
        except Exception:
            return ""

    def _find_xoxc_in_network_cache(self) -> str:
        """Recover the token from the browser's cached request headers.

        When the Slack client has already sent API calls BEFORE our fetch/XHR
        hook was installed, the live interception cannot see them — but the
        browser cached those requests, and PerformanceResourceTiming.header()
        can read their Authorization header back. This recovers the token the
        client ACTUALLY used, regardless of hook timing.
        """
        js = (
            "(() => { try {"
            "  const rx = /xoxc-[A-Za-z0-9-]+/;"
            "  const ents = performance.getEntriesByType('resource');"
            "  const n = ents.length;"
            "  const start = Math.max(0, n - 300);"
            "  for (let i = n - 1; i >= start; i--) {"
            "    const en = ents[i];"
            "    let tok = '';"
            "    try { tok = en.header ? en.header('Authorization') : ''; }"
            "    catch (e) { tok = ''; }"
            "    const m = rx.exec(String(tok || ''));"
            "    if (m) return JSON.stringify({token: m[0], count: n});"
            "  }"
            "  return JSON.stringify({token: '', count: n});"
            "} catch (e) { return JSON.stringify({token: '', count: -1}); } })()"
        )
        try:
            raw = _WINDOW.evaluate_js(js)
            if isinstance(raw, dict):
                info = raw
            elif isinstance(raw, str):
                info = json.loads(raw)
            else:
                info = {}
            tok = info.get("token") or ""
            if tok:
                log(f"xoxc recovered from cached request header "
                    f"(scanned {info.get('count')} requests)")
            return tok
        except Exception as e:
            log(f"network-cache scan failed: {e!r}")
            return ""

    def _diagnose(self):
        """When xoxc is missing, log WHERE credentials do appear (names and
        domains only — never values) so the failure is diagnosable from the
        log file: cookie store, document.cookie, and web storage keys."""
        try:
            url = _WINDOW.get_current_url() or ""
        except Exception:
            url = "?"
        names = []
        try:
            for sc in _get_cookies_safe():
                for name, morsel in sc.items():
                    names.append(f"{name}{'(empty)' if not morsel.value else ''}")
        except Exception as e:
            names.append(f"<cookie scan failed: {e}>")
        log(f"diagnose: url={url}")
        log(f"diagnose: cookie store=[{', '.join(names)}]")
        js = (
            "(() => { try {"
            "  const dc = document.cookie.split(';')"
            "    .map(s => s.split('=')[0].trim()).filter(Boolean);"
            "  const ls = [], ss = [];"
            "  for (let i = 0; i < localStorage.length; i++) { const k = localStorage.key(i);"
            "    ls.push(k + ((localStorage.getItem(k) || '').includes('xoxc-') ? ' *XOXC*' : '')); }"
            "  for (let i = 0; i < sessionStorage.length; i++) { const k = sessionStorage.key(i);"
            "    ss.push(k + ((sessionStorage.getItem(k) || '').includes('xoxc-') ? ' *XOXC*' : '')); }"
            "  return JSON.stringify({dc: dc, ls: ls, ss: ss});"
            "} catch (e) { return JSON.stringify({error: String(e)}); } })()"
        )
        try:
            raw = _WINDOW.evaluate_js(js)
            if isinstance(raw, dict):
                info = raw
            elif isinstance(raw, str):
                info = json.loads(raw)
            else:
                info = {}
            log(f"diagnose: document.cookie names=[{', '.join(info.get('dc') or [])}]")
            log(f"diagnose: localStorage=[{', '.join(info.get('ls') or [])}]")
            log(f"diagnose: sessionStorage=[{', '.join(info.get('ss') or [])}]")
        except Exception as e:
            log(f"diagnose: storage scan failed: {e!r}")

    def capture(self):
        """Read d + xoxc from the window, validate, and store them on the
        local server."""
        with _STATE_LOCK:
            if _STATE["captured"]:
                return {"ok": True, "message": "Session already captured."}
        try:
            d, cookie_xoxc = self.find_credentials()
        except Exception as e:
            return {"ok": False,
                    "error": f"Could not read window cookies: {e}"}
        if not d:
            return {"ok": False,
                    "error": "Not signed in to Slack in this window yet "
                             "(no d cookie). Sign in, then press Capture again."}

        # Candidate tokens, best first. The token the live client is actually
        # sending beats every cached copy — storage can hold a stale token
        # (exactly what broke the previous capture). Give the fetch/XHR hook
        # a few seconds to record one if it has not fired yet, and also scan
        # the browser's cached request headers (the client may have sent its
        # token-bearing calls before the hook was installed).
        candidates = []
        cached_tok = self._find_xoxc_in_network_cache()
        live = self._find_live_token(wait=8.0)
        seen_tok = set()
        for source, token in (("cached api call", cached_tok),
                              ("live api call", live)):
            if token and token not in seen_tok:
                seen_tok.add(token)
                candidates.append((source, token))
                log(f"xoxc candidate from {source}")
        if cookie_xoxc and cookie_xoxc not in seen_tok:
            candidates.append(("cookie", cookie_xoxc))
        for source, token in self._find_xoxc_candidates():
            if token not in seen_tok:
                seen_tok.add(token)
                candidates.append((source, token))
        html_tok = self._find_xoxc_in_html()
        if html_tok and html_tok not in seen_tok:
            candidates.append(("page source", html_tok))

        # Validate every candidate against auth.test (READ-only) BEFORE
        # storing, so a stale token can never be saved again.
        last_detail = ""
        for source, token in candidates[:6]:
            ok, detail = _validate_pair(token, d)
            if ok:
                stored_ok, err = self._store_session(token, d)
                if not stored_ok:
                    return {"ok": False, "error": err}
                with _STATE_LOCK:
                    _STATE["captured"] = True
                try:
                    _WINDOW.evaluate_js(BANNER_JS)
                except Exception:
                    pass
                return {"ok": True,
                        "message": "Session captured. You can close this "
                                   "window — channel reads now work in the app."}
            last_detail = detail
            log(f"candidate from {source} rejected by auth.test: {detail}")

        self._diagnose()
        return {"ok": False,
                "error": "Signed in, but no Slack-accepted session token was "
                         "found. Reload the page in this window and press "
                         "Capture again."
                         + (f" (last check: {last_detail})" if last_detail else "")}

    def scrape_channels(self):
        """Read the workspace's channel list straight from the rendered page.

        Slack renders the sidebar as a VIRTUALIZED list (only the visible rows
        exist in the DOM), so each round scrolls the sidebar one step and
        accumulates every C…/G… channel row seen, until the bottom is reached
        (or nothing new appears for several rounds). Each row's channel id is
        read from its id / data-qa-channel-sidebar-channel-id attribute. The
        full list is then posted to the main app (/api/channels/imported).
        Zero Slack API calls — works even while Slack rate-limits the account.
        Returns {"ok": bool, "message"|"error": str}.
        """
        found = {}
        stall = 0
        rounds = 0
        try:
            # Round 1 jumps back to the top so a sidebar left scrolled from an
            # earlier session is still covered from the beginning.
            _WINDOW.evaluate_js("window.__daScrollTop = true;")
        except Exception:
            pass

        while rounds < MAX_SCRAPE_ROUNDS:
            rounds += 1
            box = {}

            def worker():
                try:
                    box["raw"] = _WINDOW.evaluate_js(SCRAPE_JS)
                except Exception as e:
                    box["error"] = e

            t = threading.Thread(target=worker, name="scrape-round", daemon=True)
            t.start()
            t.join(POLL_ROUND_TIMEOUT)
            if t.is_alive():
                log("scrape round timed out — stopping scroll accumulation")
                break
            if "error" in box:
                log(f"scrape round failed: {box['error']!r}")
                break

            raw = box.get("raw")
            # evaluate_js(parse_json=True) double-parses: the JSON string
            # SCRAPE_JS returns arrives as a dict on the happy path.
            if isinstance(raw, dict):
                info = raw
            elif isinstance(raw, str):
                try:
                    info = json.loads(raw)
                except ValueError:
                    info = {}
            else:
                info = {}
            if info.get("err"):
                log(f"scrape js error: {info['err']}")
                break

            new = 0
            for it in info.get("items") or []:
                cid = str(it.get("id") or "").strip().upper()
                if not cid or cid in found:
                    continue
                found[cid] = {"id": cid,
                              "name": str(it.get("name") or "").strip(),
                              "is_private": bool(it.get("is_private"))}
                new += 1
            stall = 0 if new else stall + 1

            if info.get("done"):
                break  # bottom rows already collected — list fully covered
            if not info.get("scroller"):
                break  # no scrollable sidebar found — take what we have
            if stall >= SCRAPE_STALL_ROUNDS and rounds > 2:
                break
            time.sleep(0.4)  # let the virtualized list render the next rows

        channels = sorted(found.values(), key=lambda c: c["name"].lower())
        if not channels:
            _log_page_diagnostic()
            return {"ok": False,
                    "error": "no channel rows found on the page yet — "
                             "retrying automatically every "
                             f"{int(SCRAPE_RETRY_SECONDS)}s"}
        try:
            j = _post_imported_channels(channels)
        except Exception as e:
            return {"ok": False, "error": f"could not reach the app server: {e}"}
        if not j.get("ok"):
            return {"ok": False,
                    "error": j.get("error", "server rejected the channel list")}
        stored = j.get("count")
        added = j.get("auto_added")
        if stored is not None and stored != len(channels):
            # Should never happen (the scrape validates ids before posting),
            # but surface it loudly instead of silently losing channels.
            log(f"WARNING: scraped {len(channels)} but server stored "
                f"{stored} — {len(channels) - stored} channel(s) dropped")
        log(f"scraped {len(channels)} channel(s) from the page "
            f"({rounds} scroll round(s)) — {stored} stored, "
            f"{added if added is not None else '?'} auto-added")
        msg = (f"imported {stored if stored is not None else len(channels)} "
               f"channel(s) from the Slack page")
        if added:
            msg += (f" — {added} driver channel(s) added automatically "
                    f"(scanning on, driver names parsed from the names)")
        return {"ok": True, "message": msg + " — you can close this window"}

    def _store_session(self, xoxc: str, d: str):
        """POST the validated session to the main app.
        Returns (ok, error_message)."""
        domain = _workspace_domain()
        body = json.dumps({"xoxc": xoxc, "d": d, "domain": domain}).encode()
        req = urllib.request.Request(
            _SERVER_URL + "/api/slack-session", data=body,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                j = json.loads(r.read())
        except Exception as e:
            return False, f"Could not reach the app server: {e}"
        if not j.get("ok"):
            return False, j.get("error", "Server rejected it.")
        return True, ""


def _workspace_domain():
    try:
        with urllib.request.urlopen(
                _SERVER_URL + "/api/slack/workspace", timeout=8) as r:
            return json.loads(r.read()).get("domain", "")
    except Exception:
        return ""


def _post_imported_channels(channels: list) -> dict:
    """POST the scraped channel list to the main app for storage."""
    domain = _workspace_domain() or _WORKSPACE_URL
    body = json.dumps({"domain": domain, "channels": channels}).encode()
    req = urllib.request.Request(
        _SERVER_URL + "/api/channels/imported", data=body,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


_LAST_DIAG = ""


def _log_page_diagnostic():
    """Run DIAG_JS once and log what is actually on the page when the scrape
    finds nothing (rate-limit screen? sidebar still loading? unexpected
    markup?). Only logs when the page state changes, so the periodic retries
    don't spam the log."""
    global _LAST_DIAG
    if _WINDOW is None:
        return
    try:
        raw = _WINDOW.evaluate_js(DIAG_JS)
    except Exception:
        return
    info = raw if isinstance(raw, dict) else {}
    if isinstance(raw, str):
        try:
            info = json.loads(raw)
        except ValueError:
            info = {}
    if not info or info.get("err"):
        return
    try:
        sig = json.dumps(info, sort_keys=True)
    except (TypeError, ValueError):
        sig = str(info)
    if sig == _LAST_DIAG:
        return
    _LAST_DIAG = sig
    log(f"page state: href={info.get('href', '')} "
        f"title={info.get('title', '')!r} rows={info.get('rowCount')}")
    for h in (info.get("attrHits") or [])[:40]:
        log(f"attr hit: {h.get('attr')}={h.get('val')!r} tag={h.get('tag')} "
            f"txt={h.get('txt', '')[:28]!r}")
    for rk in (info.get("rowKeys") or []):
        log(f"row: id={rk.get('id')!r} key={rk.get('key')!r} txt={rk.get('txt')!r}")
    for fr in (info.get("fiberRows") or []):
        if fr.get("ids"):
            log(f"fiber row: txt={fr.get('txt')!r} fiber={fr.get('hasFiber')} "
                f"IDS={fr.get('ids')}")
    for sh in (info.get("storageHits") or []):
        log(f"storage hit [{sh.get('where')}] key={sh.get('key')!r} "
            f"len={sh.get('len')} ids={sh.get('uniq')} sample={sh.get('ids')}")
    for s in (info.get("scrollables") or []):
        log(f"scrollable: {s.get('tag')} cls={s.get('cls')!r} "
            f"scrollHeight={s.get('sh')} clientHeight={s.get('ch')}")


def _looks_signed_in(href: str) -> bool:
    """True once Slack has landed on the app URL (sign-in complete)."""
    if not href:
        return False
    return "/client/" in href or "app.slack.com" in href


def _is_helper_process(pid: int) -> bool:
    """True if pid is a live slack_login_helper.py process (guards against
    PID reuse killing an unrelated process)."""
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}')"
             ".CommandLine"],
            capture_output=True, text=True, timeout=15).stdout
        return "slack_login_helper" in out
    except Exception:
        return False


def _read_lock_pid(lock_path: str) -> int:
    try:
        return int(open(lock_path, encoding="utf-8").read().strip() or 0)
    except Exception:
        return 0


def _claim_storage(base: str):
    """Atomically claim a WebView2 user-data folder for this helper.

    WebView2 locks its user-data folder while an instance is alive; a second
    instance against a locked folder fails to initialize (HRESULT 0x8007139F)
    and renders a WHITE screen. The lock file is created with O_EXCL so two
    helpers can never claim the same folder: the loser terminates the winner
    (or reclaims a stale lock from a dead process). If the folder cannot be
    claimed cleanly, a private per-process folder is used instead (the login
    starts fresh but the window always renders).
    Returns (folder, lock_path).
    """
    os.makedirs(base, exist_ok=True)
    folders = [base, f"{base}-{os.getpid()}"]
    for folder in folders:
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            continue
        lock = os.path.join(folder, LOCK_NAME)
        for _ in range(3):
            try:
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(str(os.getpid()))
                return folder, lock
            except FileExistsError:
                pid = _read_lock_pid(lock)
                if pid and pid != os.getpid() and _is_helper_process(pid):
                    log(f"terminating stale helper pid {pid} "
                        f"(holding the WebView2 folder)…")
                    try:
                        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                                       capture_output=True, timeout=10)
                    except Exception:
                        pass
                    time.sleep(2)  # let WebView2 release the folder lock
                    if _is_helper_process(pid):
                        break  # could not terminate → try a private folder
                else:
                    # stale lock from a dead process → reclaim it
                    try:
                        os.remove(lock)
                    except OSError:
                        break
    log("WARNING: could not cleanly claim the login folder — the window may "
        "render blank if another helper is still using it")
    lock = os.path.join(base, LOCK_NAME)
    try:
        with open(lock, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    return base, lock


def _poll(api: HelperAPI):
    """Watch the page, keep the capture button injected, and once sign-in is
    complete scrape the channel list straight from the page's HTML.

    Only evaluate_js is used here (pywebview marshals it to the UI thread, so
    it is safe from this background thread). get_cookies is NEVER called in
    this loop — it is a blocking UI-thread round-trip and belongs to the
    one-shot capture path only.

    Each round runs on a throwaway worker with a hard timeout: if a round-trip
    wedges (faulted script task, busy UI thread) we stop waiting on it, log it
    and give the next round a fresh worker, so the loop can never freeze
    silently. When the page scrape finds no channels it retries periodically —
    the sidebar may still be rendering, or Slack may be showing its
    "too many sessions" interstitial, which clears on its own.
    """
    stable = 0
    inject_logged = False
    err_logged = False
    timeouts = 0
    last_scrape_try = 0.0
    while True:
        box = {}

        def worker():
            try:
                box["raw"] = _WINDOW.evaluate_js(PROBE_JS)
            except Exception as e:
                box["error"] = e

        t = threading.Thread(target=worker, name="poll-probe", daemon=True)
        t.start()
        t.join(POLL_ROUND_TIMEOUT)
        if t.is_alive():
            timeouts += 1
            if timeouts == 1:
                log("poll round-trip timed out (window busy or navigating) — "
                    "retrying")
            if timeouts >= MAX_POLL_TIMEOUTS:
                log("auto-polling disabled after repeated timeouts — sign in, "
                    "then press the green 'Capture Slack session' button")
                return
            time.sleep(POLL_SECONDS)
            continue

        if "error" in box:
            if not err_logged:
                err_logged = True
                log(f"poll error (continuing): {box['error']!r}")
            time.sleep(POLL_SECONDS)
            continue

        raw = box.get("raw")
        # evaluate_js(parse_json=True) already JSON-parsed the string
        # PROBE_JS returns, so the happy path is a dict; a str can only
        # arrive if the value was not valid JSON.
        if isinstance(raw, dict):
            info = raw
        elif isinstance(raw, str):
            try:
                info = json.loads(raw)
            except ValueError:
                info = {}
        else:
            info = {}
        href = info.get("href", "")
        inject = info.get("inject", "")
        if inject == "injected" and not inject_logged:
            inject_logged = True
            log("capture button injected into the page")
        if _looks_signed_in(href):
            stable += 1
            # While signed in and nothing scraped yet, try the page scrape
            # every SCRAPE_RETRY_SECONDS: the sidebar may need more time to
            # render, and Slack's "too many sessions" interstitial clears on
            # its own after a few minutes. The window stays open until the
            # import succeeds or the user closes it.
            if (stable >= 2 and not _STATE["scraped"]
                    and time.monotonic() - last_scrape_try
                    >= SCRAPE_RETRY_SECONDS):
                last_scrape_try = time.monotonic()
                log("sign-in detected — reading channels from the page…")
                res = api.scrape_channels()
                log(res.get("message") or res.get("error", ""))
                if res.get("ok"):
                    with _STATE_LOCK:
                        _STATE["scraped"] = True
                    try:
                        _WINDOW.evaluate_js(IMPORTED_BANNER_JS)
                    except Exception:
                        pass
                    log("channel list imported — window closing")
                    time.sleep(5)  # let the success banner be seen
                    try:
                        _WINDOW.destroy()
                    except Exception:
                        pass
                    return  # channels stored — nothing left to poll
        else:
            stable = 0
        time.sleep(POLL_SECONDS)


def main() -> int:
    global _WINDOW, _SERVER_URL, _WORKSPACE_URL
    if len(sys.argv) < 3:
        print("usage: slack_login_helper.py <page-url> <server-url>")
        return 2
    page_url, server_url = sys.argv[1], sys.argv[2]

    # Keep a diagnostic log so launch problems can be inspected later.
    log_path = os.path.join(tempfile.gettempdir(),
                            "driver-assistant-slack-login.log")
    try:
        sys.stdout = open(log_path, "a", encoding="utf-8")
        sys.stderr = sys.stdout
    except Exception:
        pass
    # Dump tracebacks to the log if the process dies from a native crash.
    try:
        faulthandler.enable()
    except Exception:
        pass

    try:
        import webview
    except ImportError:
        print("[error] pywebview is not installed — the login window needs it.")
        print("        Install it with:  python -m pip install pywebview")
        return 1

    _SERVER_URL = server_url.rstrip("/")
    _WORKSPACE_URL = page_url

    # Own persistent folder: no clash with the main app's WebView2 folder,
    # and the Slack login survives between captures.
    storage, lock = _claim_storage(os.path.join(tempfile.gettempdir(),
                                               "driver-assistant-slack-login"))

    api = HelperAPI()
    window = webview.create_window(
        "Slack login — Driver Assistant",
        page_url,
        width=1150, height=820,
        min_size=(800, 600),
        background_color="#ffffff",
        js_api=api,
    )
    _WINDOW = window

    threading.Thread(target=_poll, name="slack-poll", args=(api,),
                     daemon=True).start()

    log(f"window opening at {page_url}")
    try:
        webview.start(private_mode=False, storage_path=storage, debug=False)
    finally:
        try:
            os.remove(lock)
        except OSError:
            pass
    log("window closed")
    return 0


if __name__ == "__main__":
    sys.exit(main())