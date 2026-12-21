"""Driver Assistant — native Windows app window.

Runs the same FastAPI server + UI as the browser version, but inside its own
native app window (pywebview + system WebView2/Chromium runtime) instead of a
browser tab. The server runs in a daemon thread inside this process, so closing
the window shuts everything down. If the server was started by ANOTHER process
(e.g. run.py), closing the window still kills the running app: the process
listening on the app port is terminated.

Run:  python desktop.py   (or double-click "Start Driver Assistant.bat")

If a server is already running on the port (e.g. started via run.py), this just
opens the window pointed at it instead of starting a second server.
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request

# Under pythonw (console-less launch) sys.stdout/stderr are None and print()
# would raise — point them at devnull so startup logging is simply dropped.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

# Let alert sounds play without requiring a prior click (Chromium autoplay
# policy). Harmless if WebView2 is not the backend.
os.environ.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
                      "--autoplay-policy=no-user-gesture-required")

HOST = os.environ.get("DA_HOST", "127.0.0.1")
PORT = int(os.environ.get("DA_PORT", "8322"))
URL = f"http://{HOST}:{PORT}"
TITLE = "Driver Assistant"


HELPER_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "slack_login_helper.py")

# App root: where start_hub.bat lives (source runs) / next to the exe
# (frozen builds). Used by the hub auto-start below.
APP_DIR = (os.path.dirname(os.path.abspath(sys.executable))
           if getattr(sys, "frozen", False)
           else os.path.dirname(os.path.abspath(__file__)))


def _helper_command(url: str) -> list:
    """Command line that launches the Slack-login helper process.

    Source runs: the current interpreter + the helper script. Frozen builds:
    PyInstaller bundles the helper as its own exe next to the main one."""
    if getattr(sys, "frozen", False):
        exe = os.path.join(
            os.path.dirname(os.path.abspath(sys.executable)),
            "slack_login_helper.exe")
        return [exe, url, URL]
    return [sys.executable, HELPER_SCRIPT, url, URL]

# The login-helper process lives in a module global, NOT on the js_api
# object: pywebview introspects every non-callable attribute of the js_api
# on every page navigation, and walking a subprocess.Popen object there is
# exactly the kind of cross-object walk that floods the log and can crash
# the process. A lock guards against double-launch from rapid clicks.
_LOGIN_PROC = None
_LOGIN_LOCK = threading.Lock()


class _SlackWindowAPI:
    """Exposed to the main window's JS as window.pywebview.api.

    Methods only — see the note on _LOGIN_PROC above.

    Opens the Slack-login helper in a SEPARATE process: pywebview's WebView2
    backend gives every window in a process the same user-data folder, so a
    second in-process window hits a locked folder, renders blank screens and
    can crash the whole app. The helper owns its own folder, detects the
    sign-in automatically and reads the channel list straight from the
    signed-in page's HTML (posts it to the local server).
    READ-only use — never posts anything."""

    def open_login(self):
        """Launch the Slack-login helper process (once)."""
        global _LOGIN_PROC
        url = "https://app.slack.com/client/"
        try:
            with urllib.request.urlopen(f"{URL}/api/slack/workspace",
                                        timeout=8) as r:
                j = json.loads(r.read())
            if j.get("ok") and j.get("domain"):
                url = j["domain"].rstrip("/") + "/"
        except Exception:
            pass
        with _LOGIN_LOCK:
            if _LOGIN_PROC is not None and _LOGIN_PROC.poll() is None:
                return {"ok": True,
                        "message": "The Slack login window is already open — "
                                   "finish signing in there."}
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            try:
                _LOGIN_PROC = subprocess.Popen(
                    _helper_command(url),
                    cwd=os.path.dirname(os.path.abspath(sys.executable))
                    if getattr(sys, "frozen", False)
                    else os.path.dirname(HELPER_SCRIPT),
                    creationflags=flags)
            except Exception as e:
                return {"ok": False,
                        "error": f"Could not open the login window: {e}"}
        return {"ok": True,
                "message": "A separate Slack login window has opened. Sign in "
                           "there — once signed in, the channel list is read "
                           "straight from the page (no scopes, no API calls); "
                           "close the window when it says the channels were "
                           "imported. Then press List all channels here."}


SLACK_API_OBJ = _SlackWindowAPI()


def _server_up(timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"{URL}/api/settings", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def start_server_thread() -> None:
    """Run uvicorn in a daemon thread; it dies with this process."""
    import uvicorn
    from app.server import app

    def run():
        uvicorn.run(app, host=HOST, port=PORT, log_level="warning")

    threading.Thread(target=run, name="server", daemon=True).start()


def _hub_autostart() -> None:
    """Report whether this machine IS the hub host (app-as-hub mode).

    The hub website configured in Settings (sync_domain) is resolved; if its
    IP is one of this machine's own (any adapter, or the public egress IP —
    the NAT case), the hub belongs here and THIS app acts as the hub: its
    Hub tab serves login/inbox/approve/deny and hub state lives in its own
    data dir. The separate 8411 launcher is deliberately NOT started — a
    second hub process with a different data dir would split-brain the hub
    state. Best-effort: never blocks or crashes the app.
    """
    try:
        from app import hub_host
        with urllib.request.urlopen(f"{URL}/api/settings", timeout=8) as r:
            domain = json.loads(r.read()).get("sync_domain") or ""
        if not domain:
            return
        matches, reason = hub_host.is_hub_host(domain)
        print(f"[hub-autostart] {reason}", flush=True)
        if matches:
            print("[hub-autostart] this machine is the hub host — the app "
                  "itself acts as the hub; not launching the separate 8411 "
                  "process (would split-brain the hub state)", flush=True)
    except Exception as e:
        print(f"[hub-autostart] check failed: {e}", flush=True)


def _kill_port_listener() -> None:
    """Terminate whatever process is LISTENING on the app port.

    Closing the window must kill the running app even when THIS process does
    not own the server (it was started by another instance or run.py — then
    this window is only a viewer and exiting it would leave the app alive).
    Find the port's listener via PowerShell and stop it. Never kills our own
    PID; best-effort, never raises."""
    if os.name != "nt":
        return
    ps = ("$c = Get-NetTCPConnection -LocalPort %d -State Listen "
          "-ErrorAction SilentlyContinue | Select-Object -First 1; "
          "if ($c -and $c.OwningProcess -ne %d) { "
          "Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue }"
          % (PORT, os.getpid()))
    try:
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True, timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception:
        pass


# ---------------- native window icon ----------------
# pywebview only honours a window icon on the GTK/Qt backends, so on Windows
# the icon is installed manually: once the host window exists, WM_SETICON
# gives it app/static/icon.ico (taskbar + titlebar). A daemon thread polls
# for this process's visible window and applies the icon to any NEW host
# window it sees (the runtime may recreate the HWND during startup).


def _window_icon_path() -> str | None:
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(here, "app", "static", "icon.ico"),
                 os.path.join(APP_DIR, "app", "static", "icon.ico")):
        if os.path.isfile(cand):
            return cand
    return None


def _apply_window_icon() -> None:
    """Windows-only: install the app icon on the pywebview host window."""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    path = _window_icon_path()
    if not path:
        return
    user32 = ctypes.windll.user32
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR,
                                  wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                  wintypes.UINT]
    h_icon = user32.LoadImageW(None, path, 1, 0, 0,
                               0x00000010)          # IMAGE_ICON + LR_LOADFROMFILE
    if not h_icon:
        return
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.SendMessageW.restype = wintypes.LPARAM
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                    wintypes.WPARAM, wintypes.LPARAM]
    pid = os.getpid()
    seen: set = set()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _visit(hwnd, _lparam):
        proc = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc))
        if proc.value != pid or not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindowTextLengthW(hwnd) <= 0 or hwnd in seen:
            return True
        seen.add(hwnd)
        user32.SendMessageW(hwnd, 0x0080, 1, h_icon)   # WM_SETICON / ICON_BIG
        user32.SendMessageW(hwnd, 0x0080, 0, h_icon)   # WM_SETICON / ICON_SMALL
        return True

    deadline = time.time() + 30
    while time.time() < deadline:
        user32.EnumWindows(_visit, 0)
        time.sleep(0.5)


def main() -> int:
    owned_server = False
    if not _server_up():
        print("[startup] starting local server…", flush=True)
        start_server_thread()
        owned_server = True
        deadline = time.time() + 30
        while not _server_up() and time.time() < deadline:
            time.sleep(0.25)
        if not _server_up():
            print(f"[error] local server did not start — is port {PORT} blocked?",
                  file=sys.stderr)
            return 1
    else:
        print(f"[startup] server already running at {URL} — opening window only",
              flush=True)

    # This machine may BE the hub host: check the configured hub domain by IP
    # and, if it points here, start the hub like start_hub.bat does. Runs in
    # the background — never delays the window or the app itself.
    threading.Thread(target=_hub_autostart, name="hub-autostart",
                     daemon=True).start()

    try:
        import webview
    except ImportError:
        webview = None

    if webview is not None:
        try:
            window = webview.create_window(
                TITLE,
                URL,
                width=1300,
                height=840,
                min_size=(940, 620),
                text_select=True,
                background_color="#0f1420",
                js_api=SLACK_API_OBJ,
            )
            threading.Thread(target=_apply_window_icon, name="window-icon",
                             daemon=True).start()
            webview.start(debug=False)
            # Window closed -> this process exits and its daemon server thread
            # dies with it. If ANOTHER process owns the server (another
            # instance or run.py), closing the window must still kill the
            # running app: terminate whatever process listens on the app port.
            if not owned_server:
                _kill_port_listener()
            return 0
        except Exception as e:
            print(f"[warn] native window could not open ({e}) — falling back "
                  f"to the default browser", file=sys.stderr)

    # Fallback: no native window available (missing WebView2 runtime, etc.).
    # The app works fully in the browser; this process keeps serving until
    # stopped (Task Manager -> Driver Assistant.exe).
    import webbrowser
    webbrowser.open(URL)
    print(f"[startup] app opened in your default browser at {URL}. Keep this "
          f"process running while you use it — stop it from Task Manager "
          f"(Driver Assistant.exe) when done.", flush=True)
    threading.Event().wait()  # serve until the process is stopped
    return 0


if __name__ == "__main__":
    sys.exit(main())