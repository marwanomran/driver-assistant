"""READ-ONLY live Slack smoke test.

Uses the decrypted n8n user token (xoxp) to:
  1. auth.test
  2. conversations.list (find 5-digit channels)
  3. conversations.history on ONE channel (read only — never posts)

Token is never printed. Run manually in the morning after approval if desired.
"""
import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.slack_client import SlackReadOnlyClient

N8N_DB = os.path.join(os.environ["TEMP"], "opencode", "n8n_live.sqlite")
N8N_KEY = os.environ.get("N8N_ENCRYPTION_KEY", "")


def _evp_bytes_to_key(password: bytes, salt: bytes, key_len: int = 32, iv_len: int = 16):
    d = b""
    prev = b""
    while len(d) < key_len + iv_len:
        prev = hashlib.md5(prev + password + salt).digest()
        d += prev
    return d[:key_len], d[key_len:key_len + iv_len]


def decrypt_n8n_credential(blob: str) -> str:
    raw = base64.b64decode(blob)
    assert raw[:8] == b"Salted__", "not a Salted__ blob"
    salt = raw[8:16]
    data = raw[16:]
    key, iv = _evp_bytes_to_key(N8N_KEY.encode(), salt)
    # AES-256-CBC via cryptography if available, else skip
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError:
        raise RuntimeError("install 'cryptography' to decrypt n8n credentials")
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = dec.update(data) + dec.finalize()
    pad = padded[-1]
    return padded[:-pad].decode("utf-8")


def get_token(prefer: str = "user") -> str:
    """prefer='user' -> xoxp (Slack account 3), 'bot' -> xoxb (Slack account)."""
    con = sqlite3.connect(N8N_DB)
    rows = con.execute("SELECT name, data FROM credentials_entity").fetchall()
    con.close()
    want = "Slack account 3" if prefer == "user" else "Slack account"
    for name, blob in rows:
        n = name or ""
        if prefer == "user":
            if "Slack account 3" in n:
                c = json.loads(decrypt_n8n_credential(blob))
                return c.get("accessToken") or c.get("token") or ""
        else:
            # exact 'Slack account' but not 'Slack account 3'
            if n.strip() == "Slack account":
                c = json.loads(decrypt_n8n_credential(blob))
                return c.get("accessToken") or c.get("token") or ""
    return ""


async def main():
    if not N8N_KEY:
        print("N8N_ENCRYPTION_KEY not set in env — skipping live test.")
        return

    # Try bot token first (has channel scopes), fall back to user token
    token = get_token("bot")
    kind = "bot (xoxb)"
    if not token:
        token = get_token("user")
        kind = "user (xoxp)"
    if not token:
        print("Could not extract Slack token — skipping.")
        return
    print(f"Token extracted [{kind}] {token[:4]}…{token[-4:]}, len={len(token)} — READ-ONLY test")

    client = SlackReadOnlyClient(token)
    auth = await client.auth_test()
    print(f"auth.test: ok={auth.get('ok')} user={auth.get('user')} team={auth.get('team')}")
    print(f"scopes: {', '.join(auth.get('scopes', []))}")

    chans = await client.list_channels()
    five = [c for c in chans if c.get("name", "")[:5].isdigit()]
    print(f"channels visible: {len(chans)}; 5-digit-name channels: {len(five)}")
    for c in five[:10]:
        print(f"  #{c['name']} ({c['id']})")

    if five:
        target = five[0]
        msgs = await client.history(target["id"], limit=5)
        print(f"\nREAD sample from #{target['name']} ({len(msgs)} msgs, newest first):")
        for m in msgs[:3]:
            print(f"  [{m.get('ts')}] {(m.get('text') or '')[:80]}")
    print("\nDone — nothing was posted. READ-ONLY confirmed.")


if __name__ == "__main__":
    asyncio.run(main())