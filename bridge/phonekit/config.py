"""Paths and settings for the phone bridge. Settings live in ~/.phone-kit/bridge/config.toml."""

from __future__ import annotations

import json
import os
import re
import tomllib
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Any, Literal

type Level = Literal["allow", "ask", "deny"]
type Channel = Literal["local", "mcp"]

PREFIX = Path(os.environ.get("PREFIX", "/data/data/com.termux/files/usr"))
STATE = Path(os.environ.get("PK_STATE_DIR") or Path.home() / ".phone-kit")
BRIDGE = STATE / "bridge"
JOBS = STATE / "jobs"
CONFIG_FILE = BRIDGE / "config.toml"
ASK_OFF = BRIDGE / "approvals-off"  # set by `phone-bridge approvals off`: "ask" acts as "allow"
SYSROOT = os.environ.get("PK_SYSROOT", "")  # test hook: fake /sys and /proc

DISTRO = "ubuntu"
SANDBOX = "/root/phone"                       # inside Ubuntu
SPOOL = "/root/.phone-bridge"                 # inside Ubuntu
RC_SETTINGS = "/root/.phone-kit/rc-settings.json"
LEVELS = ("allow", "ask", "deny")
KINDS = ("read", "screen", "control", "job", "test")
PACKAGE = r"[A-Za-z]\w*(?:\.[A-Za-z]\w*)+"  # an Android package name, e.g. com.android.chrome

DEFAULTS: dict[str, Any] = {
    "server": {
        "port": 8765, "mcp": False, "tunnel": "quick", "protocol": "http2", "tunnel_name": "", "public_url": "",
        "xos_freezer": "",  # "off": the watchdog keeps XOS's freezer off (phone-bridge xos-freezer off)
        "termux_terminal": False,  # Claude may open terminals in Termux itself (phone-bridge termux-terminal on)
    },
    # Claude Code inside Ubuntu already asks you in Duet before each command.
    "local": {"read": "allow", "screen": "allow", "control": "allow", "job": "allow", "test": "allow"},
    # Claude through the custom connector: OK on the phone before anything that changes it.
    # "test" is app testing (install an APK, its log, frame times, screen recording): Claude Code's, off here.
    "mcp": {"read": "allow", "screen": "ask", "control": "ask", "job": "ask", "test": "deny"},
    "privacy": {
        "blocked_apps": [
            "*bank*", "*wallet*", "*pay*", "*money*", "*crypto*", "*authenticator*",
            "*password*", "*vault*", "com.x8bit.bitwarden", "com.onepassword.*",
            "com.lastpass.*", "com.google.android.apps.walletnfcrel",
        ],
        "screenshot_keep_hours": 24,
    },
    "approvals": {"wait_seconds": 10, "expire_seconds": 300},
    "sandbox": {"isolated": True},
    # The watchdog checks the public address once a minute. After notify_after dead minutes it tells you;
    # after new_tunnel_after (0 = never) it starts a new tunnel, which gives a quick tunnel a new address.
    "watch": {"notify_after": 5, "new_tunnel_after": 0},
    # Names Claude can use in open_app and expect_package, besides the names on the home screen.
    "apps": {
        "duet": "com.anthropic.aibo", "claude duet": "com.anthropic.aibo", "claude": "com.anthropic.claude",
        "termux": "com.termux", "youtube": "com.google.android.youtube", "whatsapp": "com.whatsapp",
        "telegram": "org.telegram.messenger", "chrome": "com.android.chrome",
    },
}


def _merge(base: dict, extra: dict) -> dict:
    out = deepcopy(base)
    for key, value in extra.items():
        out[key] = _merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


@cache
def settings() -> dict[str, Any]:
    """Defaults overlaid with config.toml. Bad levels fail loudly rather than silently opening up."""
    user = tomllib.loads(CONFIG_FILE.read_text()) if CONFIG_FILE.is_file() else {}
    merged = _merge(DEFAULTS, user)
    for channel in ("local", "mcp"):
        for kind in KINDS:
            if merged[channel].get(kind) not in LEVELS:
                raise ValueError(f"{CONFIG_FILE}: [{channel}] {kind} must be one of {', '.join(LEVELS)}")
    merged["apps"] = {" ".join(name.casefold().split()): pkg for name, pkg in merged["apps"].items()}
    if bad := [name for name, pkg in merged["apps"].items() if not re.fullmatch(PACKAGE, str(pkg))]:
        raise ValueError(f"{CONFIG_FILE}: [apps] {bad[0]} must be a package name, e.g. com.android.chrome")
    return merged


def level(channel: Channel, kind: str) -> Level:
    lvl = settings()[channel][kind]
    return "allow" if lvl == "ask" and ASK_OFF.exists() else lvl


def rootfs() -> Path | None:
    """Ubuntu's root folder as Termux sees it (proot-distro 5 layout, then the older one)."""
    pd = PREFIX / "var/lib/proot-distro"
    for d in (pd / "containers" / DISTRO / "rootfs", pd / "installed-rootfs" / DISTRO):
        if (d / "usr").is_dir():
            return d
    return None


def distro_login(command: str) -> list[str]:
    """argv that runs a bash command line inside the Ubuntu sandbox, isolated from Android files."""
    iso = ["--isolated"] if settings()["sandbox"]["isolated"] else []
    return ["proot-distro", "login", DISTRO, *iso, "--", "/bin/bash", "-c",
            f'export PATH="$HOME/.local/bin:$PATH"; cd {SANDBOX} && {command}']


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def set_server(**values: str | bool) -> None:
    """Set keys under [server] in config.toml, keeping the rest of the file (and its comments) as it is."""
    text = CONFIG_FILE.read_text() if CONFIG_FILE.is_file() else ""
    if not re.search(r"(?m)^\[server\]\s*$", text):
        text = text.rstrip() + "\n\n[server]\n"
    head, _, rest = text.partition("[server]")
    m = re.search(r"(?m)^\[", rest)
    body, tail = (rest[:m.start()], rest[m.start():]) if m else (rest, "")
    for key, value in values.items():
        line = f"{key} = {json.dumps(value)}"
        body, n = re.subn(rf"(?m)^{key}\s*=.*$", lambda _, line=line: line, body)
        if not n:
            body = body.rstrip("\n") + f"\n{line}\n\n"
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(head + "[server]" + body + tail)
    settings.cache_clear()
