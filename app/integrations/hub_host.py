"""Is THIS machine the knowledge-hub host? Decided purely by IP.

The hub website configured in Settings (sync_domain, default
https://knowledge.homelab.sarl) is resolved to its IP addresses; if any of
them is one of this machine's own addresses — any network adapter, or the
machine's public egress IP (the NAT case: the domain points at the home WAN
IP, which equals the egress IP of the machine behind that router) — then
this machine hosts the hub and the desktop launcher may auto-start it.

Best-effort everywhere: a DNS failure, an offline network or a missing
PowerShell simply means "not the hub host" — startup is never blocked.
"""
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request

# The ORIGINAL import path of this module is `app.hub_host`, which is now a
# thin facade re-exporting every name from this implementation
# (03-TARGET-STRUCTURE §2:92, 04-integrations §4:282). Tests patch module
# attributes THERE (`hub_host._resolve`, `hub_host.is_hub_host`, ...) and
# every consumer (hub.hub_mode, server, desktop._hub_autostart) resolves
# through the facade at call time. The internal cross-calls below therefore
# resolve their names through that facade module at call time too, so
# patches applied at the original path keep intercepting — the same pattern
# as app/db/connection.py's `_get_schema_done` (02-engine §4.3 option (a)).
_FACADE_MODULE = "app.hub_host"


def _seam(name: str):
    """Resolve a module-global seam through the `app.hub_host` facade.

    When the facade module is loaded its attribute wins (the SAME object as
    this module's global unless a test patched it); when it is not loaded,
    this module's own global is used. The leaf stays self-contained — no app
    imports, pure stdlib (04-integrations §5:297).
    """
    mod = sys.modules.get(_FACADE_MODULE)
    if mod is not None:
        value = getattr(mod, name, None)
        if value is not None:
            return value
    return globals()[name]


HUB_PORT = 8411
_IP_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


def _resolve(host: str) -> list:
    """DNS seam (overridable in tests): getaddrinfo for the hub host."""
    return socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)


def domain_addresses(domain: str) -> set:
    """IPv4 addresses the hub domain resolves to (empty on any failure)."""
    host = re.sub(r"^https?://", "", domain or "", flags=re.IGNORECASE)
    host = host.split("/", 1)[0].split(":", 1)[0]
    if not host:
        return set()
    try:
        infos = _seam("_resolve")(host)
    except Exception:
        return set()
    return {info[4][0] for info in infos
            if info[0] == socket.AF_INET and _IP_RE.match(info[4][0])}


def local_ipv4_addresses() -> set:
    """All IPv4 addresses configured on this machine (every adapter).

    PowerShell's Get-NetIPAddress enumerates all interfaces reliably; the
    hostname lookup is the no-PowerShell fallback (primary adapters only).
    """
    ips = set()
    if os.name == "nt":
        try:
            flags = subprocess.CREATE_NO_WINDOW
        except AttributeError:
            flags = 0
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-NetIPAddress -AddressFamily IPv4).IPAddress"],
                capture_output=True, text=True, timeout=20,
                creationflags=flags)
            for line in (out.stdout or "").splitlines():
                ip = line.strip()
                if _IP_RE.match(ip):
                    ips.add(ip)
        except Exception:
            pass
    try:
        _, _, host_ips = socket.gethostbyname_ex(socket.gethostname())
        ips.update(ip for ip in host_ips if _IP_RE.match(ip))
    except Exception:
        pass
    return ips


def public_ipv4_address(timeout: float = 8.0):
    """The machine's public egress IP (what the internet sees), or None."""
    try:
        with urllib.request.urlopen("https://api.ipify.org",
                                    timeout=timeout) as r:
            ip = r.read().decode().strip()
            return ip if _IP_RE.match(ip) else None
    except Exception:
        return None


def hub_host_match(domain_ips: set, local_ips: set, public_ip) -> bool:
    """Pure decision: is any domain address one of the machine's own?"""
    return bool(domain_ips & local_ips) or bool(public_ip in domain_ips)


def is_hub_host(domain: str):
    """(matches, human-readable reason for the startup log)."""
    ips = _seam("domain_addresses")(domain)
    if not ips:
        return False, f"hub domain {domain or '(none)'} did not resolve"
    local = _seam("local_ipv4_addresses")()
    shared = ips & local
    if shared:
        return True, (f"{domain} resolves to a local address "
                      f"({', '.join(sorted(shared))}) - "
                      f"this machine is the hub host")
    public = _seam("public_ipv4_address")()
    if public and public in ips:
        return True, (f"{domain} resolves to this machine's public IP "
                      f"({public}) - this machine is the hub host")
    return False, (f"{domain} -> {', '.join(sorted(ips))}; this machine: "
                   f"local {', '.join(sorted(local)) or 'none'}, "
                   f"public {public or 'unknown'} - not the hub host")


CACHE_TTL_SECONDS = 300
_HOST_CACHE: dict = {}


def hub_state(domain: str) -> dict:
    """is_hub_host for a domain, cached per-domain for CACHE_TTL_SECONDS.

    DNS resolution and the egress-IP probe are network calls; callers that
    poll (the Hub-tab visibility check, /api/hub/status) must not hammer
    them. Returns {"hosted": bool, "reason": str} — same decision as
    is_hub_host, throttled. A changed domain is simply a new cache key.
    """
    domain = (domain or "").strip()
    if not domain:
        return {"hosted": False, "reason": "no sync domain configured"}
    now = time.monotonic()
    hit = _HOST_CACHE.get(domain)
    if hit is not None and now - hit.get("checked_at", 0.0) < CACHE_TTL_SECONDS:
        return {"hosted": hit["hosted"], "reason": hit["reason"]}
    matches, reason = _seam("is_hub_host")(domain)
    _HOST_CACHE[domain] = {"hosted": bool(matches), "reason": reason,
                           "checked_at": now}
    return {"hosted": bool(matches), "reason": reason}


def reset_hub_cache() -> None:
    """Drop cached host checks (called when the sync domain changes)."""
    _HOST_CACHE.clear()


def hub_listening(port: int = HUB_PORT) -> bool:
    """True if something is already serving the hub port locally."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.5):
            return True
    except Exception:
        return False
