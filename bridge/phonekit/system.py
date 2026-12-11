"""Thin wrappers over the phone's own tools: Termux:API, am/pm and adb to the phone itself."""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import threading
from functools import cache
from pathlib import Path

from .config import PREFIX, SYSROOT


class PhoneError(RuntimeError):
    """A phone tool failed or is missing. The message is meant for the person."""


def run(*cmd: str, timeout: float = 20, binary: bool = False, check: bool = True) -> str | bytes:
    if shutil.which(cmd[0]) is None:
        raise PhoneError(f"`{cmd[0]}` isn't installed. Run: phone-bridge check")
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, text=not binary, check=False)
    except subprocess.TimeoutExpired as e:
        raise PhoneError(f"`{cmd[0]}` took longer than {timeout:.0f} s") from e
    if check and p.returncode:
        err = p.stderr if isinstance(p.stderr, str) else p.stderr.decode(errors="replace")
        raise PhoneError(f"`{' '.join(cmd[:3])}` failed: {err.strip()[:300] or f'exit {p.returncode}'}")
    return p.stdout


def has(tool: str) -> bool:
    return shutil.which(tool) is not None


def termux_json(*cmd: str) -> dict:
    """JSON from a Termux:API command, or {} when the app or command isn't there."""
    if not has(cmd[0]):
        return {}
    try:
        return json.loads(run(*cmd, timeout=10) or "{}")
    except (PhoneError, json.JSONDecodeError):
        return {}


def read_sys(path: str) -> str:
    try:
        return Path(SYSROOT + path).read_text().strip()
    except OSError:
        return ""


# ---------- adb to the phone itself (wireless debugging on 127.0.0.1) ----------
class Adb:
    """Finds the phone's own wireless-debugging port and keeps one connection."""

    _lock = threading.Lock()
    _serial: str | None = None

    @classmethod
    def serial(cls) -> str:
        with cls._lock:
            if cls._serial and cls._serial in cls._devices():
                return cls._serial
            cls._serial = cls._connect()
            return cls._serial

    @staticmethod
    def _devices() -> list[str]:
        out = run("adb", "devices", timeout=10)
        return [ln.split()[0] for ln in out.splitlines()[1:] if ln.endswith("\tdevice")]

    @classmethod
    def _connect(cls) -> str:
        local = [d for d in cls._devices() if d.startswith(("127.0.0.1:", "localhost:"))]
        if local:
            return local[0]
        # The connect port changes each time wireless debugging turns on; mDNS announces it.
        services = run("adb", "mdns", "services", timeout=10, check=False)
        for port in re.findall(r"_adb-tls-connect\._tcp\.?\s+\S+:(\d+)", services):
            target = f"127.0.0.1:{port}"
            if "connected" in run("adb", "connect", target, timeout=10, check=False):
                return target
        raise PhoneError(
            "Can't reach the phone over wireless debugging. Turn it on (Settings > Developer options > "
            "Wireless debugging); the first time, pair once with: phone-bridge adb-pair")

    @classmethod
    def shell(cls, *args: str, timeout: float = 20) -> str:
        """Run a command in the phone's shell. Arguments are quoted for the device shell."""
        return run("adb", "-s", cls.serial(), "shell", shlex.join(args), timeout=timeout)

    @classmethod
    def exec_out(cls, *args: str, timeout: float = 30) -> bytes:
        return run("adb", "-s", cls.serial(), "exec-out", shlex.join(args), timeout=timeout, binary=True)


def foreground_app() -> str | None:
    """Package of the app in front, or None when adb isn't reachable."""
    try:
        out = Adb.shell("dumpsys", "window", "displays", timeout=10)
    except PhoneError:
        return None
    m = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([\w.]+)/", out) or re.search(r"mFocusedApp=.*? ([\w.]+)/", out)
    return m[1] if m else None


# ---------- Android intents and packages through Termux's own am/pm ----------
def packages(third_party: bool = True) -> list[str]:
    args = ["list", "packages", *(["-3"] if third_party else [])]
    out = run("pm", *args, timeout=30) if has("pm") else Adb.shell("pm", *args, timeout=30)
    return sorted(ln.removeprefix("package:").strip() for ln in out.splitlines() if ln.startswith("package:"))


def am_start(*args: str) -> None:
    out = run("am", "start", *args, timeout=15)
    if "Error" in out:
        raise PhoneError(out.strip()[:300])


@cache
def duet_package() -> str | None:
    """Claude Duet: the one Anthropic app that isn't the regular Claude app."""
    try:
        duet = [p for p in packages(third_party=False) if "anthropic" in p and p != "com.anthropic.claude"]
    except PhoneError:
        return None
    return duet[0] if len(duet) == 1 else None


# ---------- notifications to the owner ----------
def notify(nid: str, title: str, text: str, *, buttons: tuple[tuple[str, str], ...] = (),
           open_duet: bool = False, vibrate: bool = True) -> None:
    """Post a phone notification. Text must hold no secrets: it shows on the lock screen."""
    if not has("termux-notification"):
        return
    cmd = ["termux-notification", "--id", nid, "--title", title, "--content", text,
           "--group", "phone-agent-kit", "--priority", "high"]
    if vibrate:
        cmd += ["--vibrate", "200,120,200"]
    for i, (label, action) in enumerate(buttons, 1):
        cmd += [f"--button{i}", label, f"--button{i}-action", action]
    if open_duet and (pkg := duet_package()):
        cmd += ["--action", f"am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p {pkg}"]
    run(*cmd, timeout=10, check=False)


def bridge_cmd(*args: str) -> str:
    """A shell line that runs phone-bridge from a notification button."""
    return shlex.join([str(PREFIX / "bin" / "phone-bridge"), *args])
