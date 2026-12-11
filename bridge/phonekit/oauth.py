"""Sign-in for the custom connector: OAuth 2.1 with PKCE and automatic client registration.

Claude registers itself (/register), sends the owner to /authorize, where they type the
one-time pairing code that `phone-bridge pair` printed in Termux, then trades the code for
tokens (/token). Only hashes of codes and tokens are stored, in Termux's private folder.
An optional fixed token (`phone-bridge token new`) serves clients that send a header instead.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .config import BRIDGE, private_dir

STORE = BRIDGE / "oauth.json"
PAIR = BRIDGE / "pair.json"
STATIC = BRIDGE / "token.json"
ACCESS_TTL, REFRESH_TTL, CODE_TTL, PAIR_TTL = 3600, 30 * 86400, 300, 600
PAIR_TRIES, MAX_CLIENTS = 5, 20
SCOPES = ["phone", "offline_access"]
CLAUDE_CALLBACKS = {"https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"}


class OAuthError(Exception):
    def __init__(self, error: str, desc: str, status: int = 400):
        super().__init__(desc)
        self.error, self.desc, self.status = error, desc, status


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _write_private(path, data: dict[str, Any]) -> None:
    private_dir(path.parent)
    tmp = path.with_suffix(f".{secrets.token_hex(3)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
    tmp.replace(path)


def _read(path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


@contextmanager
def _store():
    """oauth.json under an exclusive lock, written back on exit. Also used by the CLI."""
    private_dir(BRIDGE)
    with (BRIDGE / "oauth.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _read(STORE) or {"clients": {}, "access": {}, "refresh": {}}
        now = time.time()
        for kind in ("access", "refresh"):
            data[kind] = {h: t for h, t in data[kind].items() if t["exp"] > now}
        yield data
        _write_private(STORE, data)


# ---------- pairing code (shown in Termux only, never in a notification) ----------
def new_pairing_code() -> str:
    code = f"{secrets.randbelow(10**8):08d}"
    _write_private(PAIR, {"hash": _hash(code), "exp": time.time() + PAIR_TTL, "tries": 0})
    return code


def check_pairing_code(code: str) -> bool:
    with (private_dir(BRIDGE) / "oauth.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pair = _read(PAIR)
        if not pair or pair["exp"] < time.time() or pair["tries"] >= PAIR_TRIES:
            PAIR.unlink(missing_ok=True)
            raise OAuthError("access_denied", "No pairing code is active. Run `phone-bridge pair` in Termux.", 403)
        if hmac.compare_digest(pair["hash"], _hash(re.sub(r"\D", "", code))):
            PAIR.unlink()  # single use
            return True
        pair["tries"] += 1
        _write_private(PAIR, pair)
        return False


# ---------- client registration ----------
def redirect_ok(uri: str) -> bool:
    if uri in CLAUDE_CALLBACKS:
        return True
    u = urlsplit(uri)  # Claude Code and other local clients listen on a loopback port
    return u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1") and not u.username and not u.fragment


def register(body: dict[str, Any]) -> dict[str, Any]:
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) and redirect_ok(u) for u in uris):
        raise OAuthError("invalid_redirect_uri", "Only Claude's own sign-in return addresses are accepted.")
    if body.get("token_endpoint_auth_method", "none") != "none":
        raise OAuthError("invalid_client_metadata", "Only public clients (token_endpoint_auth_method none).")
    name = str(body.get("client_name", "MCP client"))[:80]
    cid = "pk-" + secrets.token_urlsafe(18)
    with _store() as data:
        clients = data["clients"]
        if len(clients) >= MAX_CLIENTS:  # drop the oldest client that holds no live refresh token
            live = {t["client"] for t in data["refresh"].values()}
            idle = sorted((c for c in clients if c not in live), key=lambda c: clients[c]["created"])
            if not idle:
                raise OAuthError("invalid_client_metadata", "Too many connected clients. Run `phone-bridge kill`.")
            clients.pop(idle[0])
        clients[cid] = {"redirect_uris": uris, "name": name, "created": int(time.time())}
    return {"client_id": cid, "client_id_issued_at": int(time.time()), "client_name": name, "redirect_uris": uris,
            "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"]}


def client(cid: str) -> dict[str, Any] | None:
    with _store() as data:
        return data["clients"].get(cid)


# ---------- authorization codes (memory only, five minutes) ----------
@dataclass(frozen=True, slots=True)
class Grant:
    client: str
    redirect_uri: str
    challenge: str
    scope: str
    exp: float


_codes: dict[str, Grant] = {}
_codes_lock = threading.Lock()


def check_authorize(q: dict[str, str], resource: str) -> dict[str, Any]:
    """Validate an /authorize request. Errors that can't safely redirect are raised as OAuthError."""
    c = client(q.get("client_id", ""))
    if c is None:
        raise OAuthError("invalid_client", "Unknown client. Remove the connector and add it again.")
    if q.get("redirect_uri") not in c["redirect_uris"]:
        raise OAuthError("invalid_request", "That return address isn't registered for this client.")
    if q.get("response_type") != "code":
        raise OAuthError("unsupported_response_type", "Only response_type=code is supported.")
    if q.get("code_challenge_method") != "S256" or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}",
                                                                     q.get("code_challenge", "")):
        raise OAuthError("invalid_request", "PKCE with S256 is required.")
    if q.get("resource") not in (None, "", resource):
        raise OAuthError("invalid_target", f"This server's resource is {resource}.")
    return c


def issue_code(q: dict[str, str]) -> str:
    code = secrets.token_urlsafe(32)
    scope = " ".join(s for s in (q.get("scope") or "phone").split() if s in SCOPES) or "phone"
    with _codes_lock:
        now = time.time()
        for k in [k for k, g in _codes.items() if g.exp < now]:
            del _codes[k]
        _codes[_hash(code)] = Grant(q["client_id"], q["redirect_uri"], q["code_challenge"], scope, now + CODE_TTL)
    return code


def _tokens(data: dict[str, Any], cid: str, scope: str) -> dict[str, Any]:
    access, refresh, now = secrets.token_urlsafe(32), secrets.token_urlsafe(48), time.time()
    data["access"][_hash(access)] = {"client": cid, "exp": now + ACCESS_TTL}
    data["refresh"][_hash(refresh)] = {"client": cid, "exp": now + REFRESH_TTL, "scope": scope}
    return {"access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
            "refresh_token": refresh, "scope": scope}


def token(form: dict[str, str], resource: str) -> dict[str, Any]:
    if form.get("resource") not in (None, "", resource):
        raise OAuthError("invalid_target", f"This server's resource is {resource}.")
    match form.get("grant_type"):
        case "authorization_code":
            with _codes_lock:
                grant = _codes.pop(_hash(form.get("code", "")), None)
            verifier = form.get("code_verifier", "")
            digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if (grant is None or grant.exp < time.time() or grant.client != form.get("client_id")
                    or grant.redirect_uri != form.get("redirect_uri")
                    or not hmac.compare_digest(digest, grant.challenge)):
                raise OAuthError("invalid_grant", "The code is wrong, used or expired. Sign in again.")
            with _store() as data:
                if grant.client not in data["clients"]:
                    raise OAuthError("invalid_grant", "This client was removed. Sign in again.")
                return _tokens(data, grant.client, grant.scope)
        case "refresh_token":
            with _store() as data:
                old = data["refresh"].pop(_hash(form.get("refresh_token", "")), None)  # rotation: one use
                if old is None or old["client"] != form.get("client_id") or old["client"] not in data["clients"]:
                    raise OAuthError("invalid_grant", "The refresh token is wrong or expired. Sign in again.")
                return _tokens(data, old["client"], old["scope"])
        case _:
            raise OAuthError("unsupported_grant_type", "Use authorization_code or refresh_token.")


def bearer_ok(header: str) -> bool:
    scheme, _, tok = header.partition(" ")
    if scheme.lower() != "bearer" or not tok:
        return False
    h = _hash(tok.strip())
    if (static := _read(STATIC)) and hmac.compare_digest(static.get("hash", ""), h):
        return True
    with _store() as data:
        return h in data["access"]


# ---------- the fixed token, and the kill switch ----------
def new_static_token() -> str:
    tok = "pk_" + secrets.token_urlsafe(40)
    _write_private(STATIC, {"hash": _hash(tok), "created": int(time.time())})
    return tok


def revoke_all() -> None:
    for p in (STORE, PAIR, STATIC):
        p.unlink(missing_ok=True)
    with _codes_lock:
        _codes.clear()


def summary() -> dict[str, int | bool]:
    data = _read(STORE)
    now = time.time()
    return {"clients": len(data.get("clients", {})),
            "signed_in": sum(t["exp"] > now for t in data.get("refresh", {}).values()),
            "fixed_token": STATIC.exists(), "pairing_open": bool(_read(PAIR))}


# ---------- slow down guessing ----------
class RateLimit:
    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        """Count one failure; False once the key is over the limit."""
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            q.append(now)
            return len(q) <= self.limit

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits.get(key, ())
            return sum(now - t <= self.window for t in q) >= self.limit


FAILURES = RateLimit(20, 600)
