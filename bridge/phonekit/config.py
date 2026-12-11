"""Paths and settings for the phone bridge. Settings live in ~/.phone-kit/bridge/config.toml."""

from __future__ import annotations

import os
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
KINDS = ("read", "screen", "control", "job", "claude")

DEFAULTS: dict[str, Any] = {
    "server": {"port": 8765, "mcp": False, "tunnel": "quick", "tunnel_name": "", "public_url": ""},
    # Claude Code inside Ubuntu already asks you in Duet before each command.
    "local": {"read": "allow", "screen": "allow", "control": "allow", "job": "allow", "claude": "deny"},
    # Claude through the custom connector: OK on the phone before anything that changes it.
    "mcp": {"read": "allow", "screen": "ask", "control": "ask", "job": "ask", "claude": "deny"},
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
