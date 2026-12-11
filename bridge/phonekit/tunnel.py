"""The way in from outside: a Cloudflare tunnel to the bridge on 127.0.0.1.

quick: no account; a new random https://*.trycloudflare.com address each start.
named: your own Cloudflare tunnel and hostname, so the connector address never changes.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

from .config import BRIDGE, private_dir, settings
from .system import PhoneError, has, run

PID, URL_FILE, LOG = BRIDGE / "tunnel.pid", BRIDGE / "public_url", BRIDGE / "tunnel.log"
QUICK_URL = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
REGISTERED = "Registered tunnel connection"  # cloudflared logs this once Cloudflare can route to it


def running() -> int | None:
    try:
        pid = int(PID.read_text())
        os.kill(pid, 0)
        return pid
    except (FileNotFoundError, ValueError, ProcessLookupError):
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
            cmd = [*base, "--url", f"http://127.0.0.1:{cfg['port']}"]
        case "named":
            if not (cfg["tunnel_name"] and cfg["public_url"]):
                raise PhoneError("No named tunnel set up yet. Run once: phone-bridge named phone.YOUR-DOMAIN")
            cmd = [*base, "run", "--url", f"http://127.0.0.1:{cfg['port']}", cfg["tunnel_name"]]
        case _:
            raise ValueError(f"Unknown tunnel {mode}")
    with LOG.open("wb") as log:
        proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)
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


def connections() -> int:
    """How many tunnel connections Cloudflare has registered since the tunnel started."""
    try:
        return LOG.read_text(errors="replace").count(REGISTERED)
    except OSError:
        return 0


def stop() -> bool:
    pid = running()
    if pid:
        with suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGTERM)
    PID.unlink(missing_ok=True)
    URL_FILE.unlink(missing_ok=True)
    return pid is not None


# ---------- one-time setup of a named tunnel on the owner's own domain ----------
HOSTNAME = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


def setup_named(hostname: str, name: str = "phone-kit") -> str:
    """Create (or reuse) the tunnel and point ONE hostname at it. Returns its https address.

    `route dns` adds a single CNAME for that hostname and refuses if a record already exists there,
    so the domain's other records (its websites) are never touched.
    """
    hostname = hostname.lower().strip().removeprefix("https://").rstrip("/")
    if not HOSTNAME.fullmatch(hostname):
        raise PhoneError(f"{hostname!r} isn't a hostname. Use one like phone.example.com")
    if not has("cloudflared"):
        raise PhoneError("cloudflared isn't installed. Run: pkg install cloudflared")
    if not (Path.home() / ".cloudflared/cert.pem").is_file():
        raise PhoneError("Sign in to Cloudflare first, once: cloudflared tunnel login  (open the link it prints,"
                         " pick the domain, Authorize)")
    tunnels = json.loads(run("cloudflared", "tunnel", "list", "--output", "json", timeout=60) or "[]")
    if not any(t.get("name") == name for t in tunnels or []):
        run("cloudflared", "tunnel", "create", name, timeout=60)
    run("cloudflared", "tunnel", "route", "dns", name, hostname, timeout=60)
    return f"https://{hostname}"
