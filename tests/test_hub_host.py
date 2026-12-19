"""Tests for the hub-host IP check (app/hub_host.py) and the desktop
auto-start wiring (desktop._hub_autostart).

Everything is hermetic: DNS, the local-IP enumeration, the public-IP lookup
and the hub process launch are all fed fake data; no real network calls and
no real Knowledge Hub process is started or stopped here.
Run: python tests/test_hub_host.py
"""
import json
import os
import socket
import subprocess
import sys
import urllib.request

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _root)

from app import hub_host  # noqa: E402

_failures: list[str] = []


def check(cond, label):
    if cond:
        print(f"  ok: {label}")
    else:
        _failures.append(label)
        print(f"  FAIL: {label}")


# ---------------- pure decision ----------------
print("hub_host_match (pure):")
check(hub_host.hub_host_match({"1.2.3.4"}, {"1.2.3.4"}, None),
      "exact local NIC match")
check(hub_host.hub_host_match({"1.2.3.4"}, {"192.168.1.5"}, "1.2.3.4"),
      "public egress IP match (NAT case)")
check(not hub_host.hub_host_match({"1.2.3.4"}, {"192.168.1.5"}, "9.9.9.9"),
      "no match anywhere")
check(not hub_host.hub_host_match(set(), {"1.2.3.4"}, None),
      "unresolved domain never matches")
check(not hub_host.hub_host_match({"1.2.3.4"}, set(), None),
      "no local IPs, no egress match -> no")

# ---------------- domain parsing (fake resolver) ----------------
print("domain_addresses (fake resolver):")
_resolved_hosts: list[str] = []


def _fake_resolve(host):
    _resolved_hosts.append(host)
    if host == "knowledge.homelab.sarl":
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                 ("102.42.140.253", 443)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "",
                 ("2001:db8::1", 443, 0, 0))]
    if host == "bad.dns":
        raise socket.gaierror("no such host")
    if hub_host._IP_RE.match(host):
        # getaddrinfo passes a literal IP straight through.
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 443))]
    return []


hub_host._resolve = _fake_resolve
check(hub_host.domain_addresses("https://knowledge.homelab.sarl")
      == {"102.42.140.253"},
      "https URL -> host extracted, IPv4 kept, IPv6 dropped")
check(hub_host.domain_addresses("knowledge.homelab.sarl/path/x")
      == {"102.42.140.253"},
      "bare host with path still resolves")
check(hub_host.domain_addresses("https://192.0.2.9:8441") == {"192.0.2.9"},
      "literal IP with port is kept as-is")
_n_dns = len(_resolved_hosts)
check(hub_host.domain_addresses("") == set(), "empty domain -> empty set")
check(len(_resolved_hosts) == _n_dns, "empty domain never hits DNS")
check(hub_host.domain_addresses("https://bad.dns") == set(),
      "DNS failure -> empty set")

# ---------------- is_hub_host (all seams faked) ----------------
print("is_hub_host (faked seams):")
_fake_local = {"192.168.1.184", "172.23.183.33"}
hub_host.local_ipv4_addresses = lambda: set(_fake_local)

hub_host.public_ipv4_address = lambda timeout=8.0: "41.44.212.42"
ok, reason = hub_host.is_hub_host("https://knowledge.homelab.sarl")
check(not ok and "not the hub host" in reason,
      "public IP differs from domain -> no match")
check("102.42.140.253" in reason and "41.44.212.42" in reason,
      "no-match reason lists domain IP, local and public IPs (debuggable)")

hub_host.public_ipv4_address = lambda timeout=8.0: "102.42.140.253"
ok, reason = hub_host.is_hub_host("https://knowledge.homelab.sarl")
check(ok and "public IP" in reason,
      "domain == this machine's egress IP -> hub host (NAT case)")

hub_host._resolve = lambda host: [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                                   ("172.23.183.33", 443))]
ok, reason = hub_host.is_hub_host("https://anything.example")
check(ok and "local address" in reason,
      "domain == a local ZeroTier/NIC address -> hub host")

hub_host._resolve = lambda host: (_ for _ in ()).throw(socket.gaierror("x"))
ok, reason = hub_host.is_hub_host("https://knowledge.homelab.sarl")
check(not ok and "did not resolve" in reason,
      "DNS dead -> no match, reason says so")

# ---------------- hub_listening (real ephemeral loopback port) ----------------
print("hub_listening:")
_srv = socket.socket()
_srv.bind(("127.0.0.1", 0))
_srv.listen(1)
_port = _srv.getsockname()[1]
check(hub_host.hub_listening(_port), "a listening port is detected")
_srv.close()
check(not hub_host.hub_listening(_port), "a closed port is not detected")

# ---------------- hub_state (cached host check) ----------------
print("hub_state (cached):")
_real_is_before_state = hub_host.is_hub_host
hub_host.reset_hub_cache()
hub_host.is_hub_host = lambda d: (True, "fake match")
st = hub_host.hub_state("https://hub.example")
check(st["hosted"] and st["reason"] == "fake match",
      "hub_state reports hosted with the check's reason")
_state_calls: list[str] = []
hub_host.is_hub_host = lambda d: (_state_calls.append(d), (False, "x"))[1]
st2 = hub_host.hub_state("https://hub.example")
check(not _state_calls and st2["hosted"],
      "cached within TTL - no re-check, same answer")
hub_host.reset_hub_cache()
hub_host.hub_state("https://hub.example")
check(_state_calls == ["https://hub.example"],
      "reset forces a re-check")
check(hub_host.hub_state("")["hosted"] is False,
      "empty domain -> not hosted, no check")
hub_host.is_hub_host = _real_is_before_state
hub_host.reset_hub_cache()

# ---------------- desktop wiring (fake urlopen / Popen) ----------------
print("desktop._hub_autostart (faked):")
import desktop  # noqa: E402  (module-level code only - no window/server)


class _FakeResp:
    def __init__(self, body: bytes):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_popen_calls: list[dict] = []
_is_hub_host_calls: list[str] = []


def _fake_popen(args, **kw):
    _popen_calls.append({"args": args, **kw})
    return None


def _fake_urlopen(url, timeout=None):
    return _FakeResp(json.dumps({"sync_domain": "https://hub.example"}).encode())


_real_urlopen = urllib.request.urlopen
_real_popen = subprocess.Popen
_real_is = hub_host.is_hub_host
try:
    urllib.request.urlopen = _fake_urlopen
    desktop.urllib.request.urlopen = _fake_urlopen
    subprocess.Popen = _fake_popen
    desktop.subprocess.Popen = _fake_popen
    hub_host.is_hub_host = lambda d: (_is_hub_host_calls.append(d),
                                      (True, "fake match"))[1]

    desktop._hub_autostart()
    check(_is_hub_host_calls == ["https://hub.example"],
          "settings sync_domain is what gets checked")
    check(_popen_calls == [],
          "no separate 8411 launch on a match - the app itself is the hub")

    # no match -> nothing happens either
    _is_hub_host_calls.clear()
    hub_host.is_hub_host = lambda d: (False, "no match")
    desktop._hub_autostart()
    check(_popen_calls == [], "no launch when the IP check says no")

    # empty domain -> check skipped entirely
    _is_hub_host_calls.clear()
    hub_host.is_hub_host = _real_is
    urllib.request.urlopen = (
        lambda url, timeout=None: _FakeResp(b"{}"))
    desktop.urllib.request.urlopen = urllib.request.urlopen
    desktop._hub_autostart()
    check(_is_hub_host_calls == [], "no sync_domain -> nothing checked")
finally:
    urllib.request.urlopen = _real_urlopen
    desktop.urllib.request.urlopen = _real_urlopen
    subprocess.Popen = _real_popen
    desktop.subprocess.Popen = _real_popen
    hub_host.is_hub_host = _real_is

print()
if _failures:
    print(f"{len(_failures)} FAILURE(S):")
    for f in _failures:
        print(f"  - {f}")
    sys.exit(1)
print("ALL TESTS PASSED")