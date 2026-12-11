"""Watchdog: keep the bridge up and the connector's address alive for as long as the phone allows.

cloudflared reconnects to Cloudflare by itself, forever, after any network drop, and the quick
tunnel keeps its address while the cloudflared process lives. So the watchdog never stops
cloudflared over errors. Once a minute it:
  - restarts the bridge daemon if it died (the tunnel and its address stay),
  - starts a new tunnel if the cloudflared process is gone (a quick tunnel's address changes), or,
    for a named tunnel (same address), if it has had no connection to Cloudflare for two rounds,
  - checks the public address (which also keeps it in use) and tells the owner when it stays dead
    and when it's back.
Notices show on the lock screen, so they never hold the address or a code.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from . import system, tunnel
from .config import settings
from .server import base_url

NID = "pk-tunnel"
META = "/.well-known/oauth-protected-resource"


def probe(url: str) -> int | None:
    """The status the public address answers with, or None when nothing answers."""
    req = urllib.request.Request(url, headers={"User-Agent": "phone-bridge-watch"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


@dataclass
class Watch:
    daemon_alive: Callable[[], bool]
    start_daemon: Callable[[], None]
    mcp: bool = True  # the connector is on, so there's a tunnel to look after
    check: Callable[[str], int | None] = probe
    failed: int = 0
    told: bool = False
    offline: int = 0  # rounds in a row with cloudflared running but no connection to Cloudflare

    def _notify(self, title: str, text: str) -> None:
        system.notify(NID, title, text, vibrate=True)

    def _new_tunnel(self, mode: str, why: str) -> str:
        tunnel.start(mode)
        self.failed, self.told, self.offline = 0, False, 0
        if mode == "quick":
            self._notify("Phone connector: new address",
                         f"{why} On the phone run: phone-bridge status, then re-add the connector "
                         "in Claude with that address and a code from: phone-bridge pair")
            return f"{why} new quick tunnel"
        self._notify("Phone connector restarted", f"{why} The address is the same.")
        return f"{why} tunnel restarted"

    def tick(self) -> str:
        """One round. Returns what happened, for the log."""
        did = []
        if not self.daemon_alive():
            self.start_daemon()
            did.append("bridge restarted")
        cfg = settings()
        mode = cfg["server"]["tunnel"]
        if not self.mcp or mode == "none":
            return ", ".join(did) or "ok"
        if not tunnel.running():
            did.append(self._new_tunnel(mode, "The tunnel process had stopped."))
            return ", ".join(did)
        self.offline = self.offline + 1 if tunnel.ready() == 0 else 0
        if self.offline:
            did.append(f"no connection to Cloudflare ({self.offline} in a row)")
            if mode == "named" and self.offline >= 2:
                self.offline = 0
                did.append(self._new_tunnel(mode, "The tunnel had lost Cloudflare."))
                return ", ".join(did)
        code = self.check(base_url() + META)
        if code == 200:
            if self.told:
                self._notify("Phone connector is back", "Claude can reach the phone again.")
            self.failed, self.told = 0, False
            return ", ".join(did) or "ok"
        self.failed += 1
        w = cfg["watch"]
        did.append(f"public address answered {code or 'nothing'} ({self.failed} in a row)")
        if self.failed == w["notify_after"] and not self.told:
            self.told = True
            self._notify("Phone connector unreachable",
                         f"Claude hasn't been able to reach the phone for {self.failed} minutes. The tunnel "
                         "keeps retrying by itself. If it stays like this: phone-bridge retunnel")
        if w["new_tunnel_after"] and self.failed >= w["new_tunnel_after"]:
            did.append(self._new_tunnel(mode, f"The address was dead for {self.failed} minutes."))
        return ", ".join(did)


def log(line: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}", flush=True)
