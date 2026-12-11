"""The way in from outside: a Cloudflare tunnel to the bridge on 127.0.0.1.

quick: no account; a new random https://*.trycloudflare.com address each start.
named: your own Cloudflare tunnel and hostname, so the connector address never changes.
"""

from __future__ import annotations

import base64
import json
import os
import re
import signal
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import suppress
from pathlib import Path

from .config import BRIDGE, private_dir, settings
from .system import PhoneError, has, run

PID, URL_FILE, LOG = BRIDGE / "tunnel.pid", BRIDGE / "public_url", BRIDGE / "tunnel.log"
TOKEN = BRIDGE / "tunnel.token"  # a dashboard-made tunnel's token: owner-only, never printed or logged
QUICK_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
REGISTERED = "Registered tunnel connection"  # cloudflared logs this once Cloudflare can route to it
# Where cloudflared serves its status page. It picks the first free port of 20241-20245 itself; a
# fixed --metrics port would make it exit while a stopping cloudflared still holds that port.
METRICS = re.compile(r"Starting metrics server on (\S+)/metrics")


def running() -> int | None:
    """cloudflared's pid, or None. A dead process the watchdog started (a zombie until reaped) or a
    reused pid doesn't count: either would hide a dead tunnel from the watchdog for good."""
    try:
        pid = int(PID.read_text())
        with suppress(ChildProcessError):  # not our child: whoever started it reaps it
            os.waitpid(pid, os.WNOHANG)
        proc = Path(f"/proc/{pid}")
        state = proc.joinpath("stat").read_text().rsplit(")", 1)[1].split()[0]
        return pid if state != "Z" and b"cloudflared" in proc.joinpath("cmdline").read_bytes() else None
    except (OSError, ValueError, IndexError):
        return None


def ready() -> int | None:
    """Live connections from this phone to Cloudflare, from cloudflared's own /ready page; None if it
    can't say. 0 means the process runs but Claude's calls can't get through."""
    try:
        if not (m := METRICS.search(LOG.read_text(errors="replace"))):
            return None
        url = f"http://{m[1]}/ready"
        with urllib.request.urlopen(url, timeout=5) as r:
            body = r.read()
    except urllib.error.HTTPError as e:  # 503 when there are none: its body still has the count
        body = e.read()
    except (urllib.error.URLError, TimeoutError, OSError):
        return None
    try:
        return int(json.loads(body)["readyConnections"])
    except (ValueError, KeyError, TypeError):
        return None


def start(mode: str, wait: float = 30) -> str:
    """Start the tunnel and return its public base address."""
    cfg = settings()["server"]
    if not has("cloudflared"):
        raise PhoneError("cloudflared isn't installed. Run: pkg install cloudflared")
    stop()
    private_dir(BRIDGE)
    # HTTP/2 over TCP is steadier than QUIC on mobile networks, which drop QUIC's UDP packets.
    base = ["cloudflared", "tunnel", "--no-autoupdate", "--protocol", cfg["protocol"]]
    match mode:
        case "quick":
            cmd, env = [*base, "--url", f"http://127.0.0.1:{cfg['port']}"], {}
        case "named":
            cmd, env = _named_cmd(base, cfg)
        case _:
            raise ValueError(f"Unknown tunnel {mode}")
    with suppress(FileNotFoundError):  # keep the last run's log: it holds why that tunnel failed
        LOG.replace(LOG.with_suffix(".log.1"))
    with LOG.open("wb") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True, env={**os.environ, **env})
    PID.write_text(str(proc.pid))
    # A quick address shows up before Cloudflare can route to it; until then it answers with an error.
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        text = LOG.read_text(errors="replace")
        if REGISTERED in text:
            if mode == "named":
                return cfg["public_url"].rstrip("/")
            if m := QUICK_URL.search(text):
                URL_FILE.write_text(m[0])
                return m[0]
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    stop()
    raise PhoneError(f"The tunnel didn't connect to Cloudflare. See {LOG}")


def _named_cmd(base: list[str], cfg: dict) -> tuple[list[str], dict[str, str]]:
    """A dashboard-made tunnel runs by its token, passed in the environment so it never shows in the
    process list; its route lives in the dashboard. A cert-made one runs by name, routed to the bridge here."""
    if not cfg["public_url"]:
        raise PhoneError("No named tunnel set up yet. Run once: phone-bridge named phone.YOUR-DOMAIN [--token]")
    if TOKEN.is_file():
        return [*base, "run"], {"TUNNEL_TOKEN": TOKEN.read_text().strip()}
    if cfg["tunnel_name"]:
        return [*base, "run", "--url", f"http://127.0.0.1:{cfg['port']}", cfg["tunnel_name"]], {}
    raise PhoneError("The named tunnel has no token or name. Run again: phone-bridge named phone.YOUR-DOMAIN --token")


def stop(grace: float = 5) -> bool:
    """Stop cloudflared and wait until it's gone (forced after `grace` seconds): left to finish on its
    own it keeps its connections and ports for up to 30 s, alongside the tunnel that replaces it."""
    pid = running()
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2)) if pid else ():
        with suppress(ProcessLookupError):
            os.killpg(pid, sig)
        deadline = time.monotonic() + wait
        while running() and time.monotonic() < deadline:
            time.sleep(0.1)
        if not running():
            break
    PID.unlink(missing_ok=True)
    URL_FILE.unlink(missing_ok=True)
    return pid is not None


# ---------- one-time setup of a named tunnel on the owner's own domain ----------
HOSTNAME = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
TOKEN_TEXT = re.compile(r"eyJ[A-Za-z0-9+/_-]{40,}={0,2}")  # base64 of {"a":..., "t":..., "s":...}


def hostname(text: str) -> str:
    host = text.lower().strip().removeprefix("https://").rstrip("/")
    if not HOSTNAME.fullmatch(host):
        raise PhoneError(f"{host!r} isn't a hostname. Use one like phone.example.com")
    return host


def setup_named(host: str, name: str = "phone-kit") -> str:
    """Cert way: create (or reuse) the tunnel and point ONE hostname at it. Returns its https address.

    `route dns` adds a single CNAME for that hostname and refuses if a record already exists there,
    so the domain's other records (its websites) are never touched.
    """
    host = hostname(host)
    if not has("cloudflared"):
        raise PhoneError("cloudflared isn't installed. Run: pkg install cloudflared")
    if not (Path.home() / ".cloudflared/cert.pem").is_file():
        raise PhoneError("Sign in to Cloudflare first, once: cloudflared tunnel login  (open the link it prints, "
                         "pick the domain, Authorize). If that fails, make the tunnel in the dashboard "
                         "and use --token")
    tunnels = json.loads(run("cloudflared", "tunnel", "list", "--output", "json", timeout=60) or "[]")
    if not any(t.get("name") == name for t in tunnels or []):
        run("cloudflared", "tunnel", "create", name, timeout=60)
    run("cloudflared", "tunnel", "route", "dns", name, host, timeout=60)
    return f"https://{host}"


def save_token(pasted: str) -> None:
    """Token way: keep a dashboard-made tunnel's token, owner-only. Takes the bare token or the whole
    install command it came in. Error messages never repeat what was pasted."""
    m = TOKEN_TEXT.search(pasted)
    try:
        raw = m[0].translate(str.maketrans("-_", "+/")) if m else ""  # either base64 alphabet
        fields = json.loads(base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True)) if raw else {}
    except (ValueError, TypeError):
        fields = {}
    if not {"a", "t", "s"} <= set(fields):
        raise PhoneError("That isn't a tunnel token. In the dashboard's install command, copy the long text "
                         "that starts with eyJ (or paste the whole command).")
    private_dir(BRIDGE)
    fd = os.open(TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(m[0])


def forget_token() -> None:
    TOKEN.unlink(missing_ok=True)
