"""HTTP side of the connector: MCP at /mcp plus the OAuth endpoints, on 127.0.0.1 only.

The tunnel (cloudflared) is the only way in from outside. Every /mcp call needs a bearer token.
"""

from __future__ import annotations

import html
import json
import threading
import traceback
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import mcp, oauth
from .config import BRIDGE, settings

MAX_BODY = 1024 * 1024
ALLOWED_ORIGINS = {"https://claude.ai", "https://claude.com"}
LOG = BRIDGE / "server.log"
_log_lock = threading.Lock()


def base_url() -> str:
    """Public address: the named tunnel's from config, else the quick tunnel's, else local."""
    cfg = settings()["server"]
    if cfg["tunnel"] == "named" and (url := cfg["public_url"]):
        return url.rstrip("/")
    try:
        return (BRIDGE / "public_url").read_text().strip().rstrip("/")
    except FileNotFoundError:
        return f"http://127.0.0.1:{settings()['server']['port']}"


def resource() -> str:
    return base_url() + "/mcp"


def protected_resource_meta() -> dict[str, Any]:
    return {"resource": resource(), "authorization_servers": [base_url()], "scopes_supported": ["phone"],
            "bearer_methods_supported": ["header"], "resource_name": "Phone (phone-agent-kit)"}


def auth_server_meta() -> dict[str, Any]:
    b = base_url()
    return {"issuer": b, "authorization_endpoint": f"{b}/authorize", "token_endpoint": f"{b}/token",
            "registration_endpoint": f"{b}/register", "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": oauth.SCOPES}


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Connect your phone</title>
<style>body{{font:16px system-ui;max-width:28rem;margin:3rem auto;padding:0 1rem}}input,button{{font:inherit;
padding:.6rem;width:100%;box-sizing:border-box;margin:.4rem 0}}.err{{color:#b00}}</style></head><body>
<h1>Connect your phone</h1><p><b>{client}</b> wants to use your phone's tools. Anything that changes the phone
still asks you on the phone first.</p><p>In Termux, run <code>phone-bridge pair</code> and type the 8-digit
code it shows.</p>{error}<form method="post" action="/authorize">{hidden}
<input name="pairing_code" inputmode="numeric" autocomplete="one-time-code" placeholder="Pairing code" required>
<button name="decision" value="allow">Connect</button><button name="decision" value="deny">Cancel</button>
</form></body></html>"""

AUTH_FIELDS = ("response_type", "client_id", "redirect_uri", "code_challenge", "code_challenge_method",
               "state", "scope", "resource")


class Handler(BaseHTTPRequestHandler):
    server_version = "phone-agent-kit"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ---------- plumbing ----------
    def handle(self) -> None:
        with suppress(ConnectionError, TimeoutError):  # a caller that hung up gets no answer, and no traceback
            super().handle()

    def parse_request(self) -> bool:
        self.__dict__.pop("_body", None)  # one handler serves every request on a kept-alive connection
        return super().parse_request()

    def log_message(self, format: str, *args: Any) -> None:
        why = f" {self.__dict__.pop('_why')}" if "_why" in self.__dict__ else ""
        line = f"{self.log_date_time_string()} {self.ip()} {self.command} {urlsplit(self.path).path} " \
               f"{args[1] if len(args) > 1 else ''}{why}\n"  # never the query string: codes travel there
        with _log_lock, LOG.open("a") as f:
            f.write(line)

    def ip(self) -> str:
        return self.headers.get("CF-Connecting-IP") or self.client_address[0]

    def send(self, status: int, body: bytes = b"", ctype: str = "application/json",
             headers: dict[str, str] | None = None) -> None:
        self.body()  # drain whatever the route didn't read, so the next request starts cleanly
        self.send_response(status)
        for k, v in {"Content-Type": ctype, "Content-Length": str(len(body)), "Cache-Control": "no-store",
                     "X-Content-Type-Options": "nosniff", **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status: int, data: Any, headers: dict[str, str] | None = None) -> None:
        self.send(status, json.dumps(data).encode(), headers=headers)

    def body(self) -> bytes | None:
        """The request body, read once. None if it's too big or malformed.

        Every request's body must be read before answering: cloudflared reuses one connection for
        many visitors, and unread bytes would be taken for the next request on it.
        """
        if not hasattr(self, "_body"):
            try:
                self._body = self._read_body()
            except ValueError:  # a malformed chunk size
                self._body = None
            if self._body is None:
                self.close_connection = True  # can't tell where this request ends
        return self._body

    def _read_body(self) -> bytes | None:
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            out = bytearray()
            while (size := int(self.rfile.readline(64).split(b";")[0].strip() or b"0", 16)) > 0:
                if len(out) + size > MAX_BODY:
                    return None
                out += self.rfile.read(size)
                self.rfile.readline(8)  # the CRLF after each chunk
            while self.rfile.readline(1024).strip():  # trailers, then the closing blank line
                pass
            return bytes(out)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if not 0 <= n <= MAX_BODY:
            return None
        data = self.rfile.read(n)
        if len(data) < n:  # the sender went away mid-request (a tunnel drop): nothing to answer
            raise ConnectionAbortedError
        return data

    def form(self) -> dict[str, str] | None:
        raw = self.body()
        return None if raw is None else dict(parse_qsl(raw.decode(errors="replace"), keep_blank_values=True))

    def origin_ok(self, path: str) -> bool:
        origin = self.headers.get("Origin")
        if origin == "null":  # a browser posting the consent form; the pairing code guards that page
            return path == "/authorize"
        return origin is None or origin in ALLOWED_ORIGINS or origin == base_url()

    def oauth_error(self, e: oauth.OAuthError) -> None:
        oauth.FAILURES.hit(self.ip())
        self.json(e.status, {"error": e.error, "error_description": e.desc})

    # ---------- routes ----------
    def do_GET(self) -> None:
        url = urlsplit(self.path)
        match url.path:
            case "/.well-known/oauth-protected-resource" | "/.well-known/oauth-protected-resource/mcp":
                self.json(200, protected_resource_meta())
            case "/.well-known/oauth-authorization-server" | "/.well-known/openid-configuration":
                self.json(200, auth_server_meta())
            case "/authorize":
                self.authorize_page(dict(parse_qsl(url.query)))
            case "/mcp":
                self.send(405, headers={"Allow": "POST"})
            case "/":
                self.send(200, b"phone-agent-kit bridge\n", "text/plain")
            case _:
                self.send(404)

    do_HEAD = do_GET

    def do_DELETE(self) -> None:
        self.send(405, headers={"Allow": "POST"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if not self.origin_ok(path):
            return self.json(403, {"error": "forbidden_origin", "error_description": "Sent from another site."})
        if oauth.FAILURES.blocked(self.ip()):
            return self.json(429, {"error": "slow_down", "error_description": "Too many failed tries."},
                             {"Retry-After": "600"})
        match path:
            case "/mcp":
                self.mcp()
            case "/register":
                raw = self.body()
                try:
                    data = json.loads(raw or b"")
                    self.json(201, oauth.register(data if isinstance(data, dict) else {}))
                except json.JSONDecodeError:
                    self.oauth_error(oauth.OAuthError("invalid_client_metadata", "Send JSON."))
                except oauth.OAuthError as e:
                    self.oauth_error(e)
            case "/authorize":
                self.authorize_submit()
            case "/token":
                form = self.form()
                try:
                    self.json(200, oauth.token(form or {}, resource()))
                except oauth.OAuthError as e:
                    self.oauth_error(e)
            case _:
                self.send(404)

    def mcp(self) -> None:
        if not oauth.bearer_ok(self.headers.get("Authorization", "")):
            oauth.FAILURES.hit(self.ip())
            meta = f"{base_url()}/.well-known/oauth-protected-resource"
            return self.json(401, {"error": "invalid_token"},
                             {"WWW-Authenticate": f'Bearer resource_metadata="{meta}", scope="phone"'})
        version = self.headers.get("MCP-Protocol-Version")
        if version and version not in mcp.VERSIONS:
            self._why = f"(protocol version {version[:20]})"
            return self.json(400, {"error": f"Unsupported MCP-Protocol-Version {version}"})
        raw = self.body()
        if raw is None:
            return self.send(413)
        try:
            status, out = mcp.handle(raw)
        except Exception:  # a broken tool must still answer, or the tunnel reports Bad Gateway
            with _log_lock, (BRIDGE / "serve.log").open("a") as f:
                f.write(traceback.format_exc())
            status, out = 200, mcp.internal_error(raw)
        if status == 400 and out:
            self._why = f"({out['error']['message'][:60]})"
        if out is None:
            self.send(status)
        else:
            self.json(status, out)

    # ---------- the owner's consent page ----------
    def page(self, q: dict[str, str], client: dict[str, Any], error: str = "") -> None:
        hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(q[k])}">'
                         for k in AUTH_FIELDS if k in q)
        body = PAGE.format(client=html.escape(client["name"]), hidden=hidden,
                           error=f'<p class="err">{html.escape(error)}</p>' if error else "")
        self.send(200, body.encode(), "text/html; charset=utf-8",
                  {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' "
                                              "https://claude.ai https://claude.com http://localhost:* "
                                              "http://127.0.0.1:*; frame-ancestors 'none'",
                   "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin"})

    def authorize_page(self, q: dict[str, str]) -> None:
        try:
            client = oauth.check_authorize(q, resource())
        except oauth.OAuthError as e:
            oauth.FAILURES.hit(self.ip())
            return self.send(e.status, f"Can't connect: {e.desc}\n".encode(), "text/plain; charset=utf-8")
        self.page(q, client)

    def authorize_submit(self) -> None:
        q = self.form() or {}
        try:
            client = oauth.check_authorize(q, resource())
        except oauth.OAuthError as e:
            return self.oauth_error(e)
        back = {"state": q["state"]} if q.get("state") else {}
        sep = "&" if "?" in q["redirect_uri"] else "?"
        if q.get("decision") != "allow":
            params = {"error": "access_denied", **back, "iss": base_url()}
            return self.send(302, headers={"Location": q["redirect_uri"] + sep + urlencode(params)})
        try:
            right = oauth.check_pairing_code(q.get("pairing_code", ""))
        except oauth.OAuthError as e:
            return self.page(q, client, e.desc)
        if not right:
            oauth.FAILURES.hit(self.ip())
            return self.page(q, client, "That code isn't right. Check the code in Termux and try again.")
        params = {"code": oauth.issue_code(q), **back, "iss": base_url()}
        self.send(302, headers={"Location": q["redirect_uri"] + sep + urlencode(params)})


def make_server(port: int | None = None) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", settings()["server"]["port"] if port is None else port), Handler)
    srv.daemon_threads = True
    return srv

