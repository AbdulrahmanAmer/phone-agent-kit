"""Thin wrappers over the phone's own tools: Termux:API, am/pm and adb to the phone itself."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import cache
from pathlib import Path

from .config import BRIDGE, PREFIX, SYSROOT


class PhoneError(RuntimeError):
    """A phone tool failed or is missing. The message is meant for the person."""


def run(*cmd: str, timeout: float = 20, binary: bool = False, check: bool = True) -> str | bytes:
    if shutil.which(cmd[0]) is None:
        raise PhoneError(f"`{cmd[0]}` isn't installed. Run: phone-bridge check")
    # Its own process group, so a timeout also ends helpers (like termux-api's) that would hold the pipes open.
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=not binary, start_new_session=True) as p:
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as e:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.communicate(timeout=2)
            raise PhoneError(f"`{cmd[0]}` took longer than {timeout:g} s") from e
    if check and p.returncode:
        err = err if isinstance(err, str) else err.decode(errors="replace")
        raise PhoneError(f"`{' '.join(cmd[:3])}` failed: {err.strip()[:300] or f'exit {p.returncode}'}")
    return out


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
    """Finds the phone's own wireless-debugging connect port and keeps one connection.

    Android picks a new connect port each time wireless debugging turns on, so the port is
    looked up again whenever the saved connection is gone: the system property first, then
    the last port that worked, then mDNS, then a scan of this phone's own open ports.
    """

    HOST = "127.0.0.1"
    PORT_FILE = BRIDGE / "adb_port"
    SCAN = range(32768, 61000)  # Linux's ephemeral range, where adbd's ports land
    _lock = threading.RLock()
    _serial: str | None = None

    @classmethod
    def serial(cls) -> str:
        with cls._lock:
            if not (cls._serial and cls._serial in cls._devices()):
                cls._serial = cls._connect()
            return cls._serial

    @classmethod
    def connect(cls, port: int) -> bool:
        """Connect to one port; remember it when it works."""
        target = f"{cls.HOST}:{port}"
        with cls._lock:
            run("adb", "connect", target, timeout=10, check=False)
            if target not in cls._devices():
                run("adb", "disconnect", target, timeout=10, check=False)  # drop a half-open entry
                return False
            cls.PORT_FILE.parent.mkdir(parents=True, exist_ok=True)
            cls.PORT_FILE.write_text(str(port))
            cls._serial = target
            return True

    @staticmethod
    def _devices(state: str = "device") -> list[str]:
        out = run("adb", "devices", timeout=10)
        return [ln.split()[0] for ln in out.splitlines()[1:] if ln.split()[1:2] == [state]]

    @classmethod
    def _connect(cls) -> str:
        local = [d for d in cls._devices() if d.startswith((f"{cls.HOST}:", "localhost:"))]
        if local:
            return local[0]
        for stale in cls._devices("offline"):  # an old port after a toggle or reboot
            run("adb", "disconnect", stale, timeout=10, check=False)
        tried: set[int] = set()
        for port in cls._candidates():
            if port in tried:
                continue
            tried.add(port)
            if cls.connect(port):
                return f"{cls.HOST}:{port}"
        raise PhoneError(
            "Can't reach the phone over wireless debugging. Check it's on (Settings > Developer options > "
            "Wireless debugging). If it is, run: phone-bridge adb-connect PORT, with the port under "
            "\"IP address & Port\". The first time, pair once with: phone-bridge adb-pair PORT CODE")

    @classmethod
    def _candidates(cls) -> Iterator[int]:
        """Likely connect ports, cheapest lookup first. Later sources run only if needed."""
        if has("getprop"):  # set by Android 11+ while wireless debugging is on
            yield from _ports(str(run("getprop", "service.adb.tls.port", timeout=5, check=False)))
        with contextlib.suppress(OSError):
            yield from _ports(cls.PORT_FILE.read_text())
        services = run("adb", "mdns", "services", timeout=10, check=False)
        yield from _ports(" ".join(re.findall(r"_adb-tls-connect\._tcp\.?\s+\S*?:(\d+)", str(services))))
        yield from cls._open_ports()[:8]

    @classmethod
    def _open_ports(cls) -> list[int]:
        def is_open(port: int) -> bool:
            with socket.socket() as s:
                s.settimeout(0.2)
                return s.connect_ex((cls.HOST, port)) == 0

        with ThreadPoolExecutor(max_workers=256) as pool:
            return [p for p, up in zip(cls.SCAN, pool.map(is_open, cls.SCAN), strict=True) if up]

    _sh: _Shell | None = None

    @classmethod
    def shell(cls, *args: str, timeout: float = 20) -> str:
        """Run a command in the phone's shell. Arguments are quoted for the device shell.

        Goes through one long-lived `adb shell`, which saves starting adb for every command;
        if that shell has died, it is opened again once before giving up.
        """
        cmd = shlex.join(args)
        with cls._lock:
            for attempt in (1, 2):
                if cls._sh is None or not cls._sh.alive():
                    cls._sh = _Shell(cls.serial())
                try:
                    return cls._sh.run(cmd, timeout)
                except _ShellGone:
                    cls._sh = None
                    if attempt == 2:
                        raise PhoneError("The phone's adb shell keeps closing. Check wireless debugging.") from None
        raise AssertionError("unreachable")

    @classmethod
    def push(cls, local: Path, remote: str, timeout: float = 60) -> None:
        run("adb", "-s", cls.serial(), "push", str(local), remote, timeout=timeout)

    @classmethod
    def connected(cls) -> bool:
        """Whether adb is connected now, without searching for the port (cheap enough for every minute)."""
        try:
            return bool(cls._serial and cls._serial in cls._devices())
        except PhoneError:
            return False

    @classmethod
    def exec_out(cls, *args: str, timeout: float = 30) -> bytes:
        return run("adb", "-s", cls.serial(), "exec-out", shlex.join(args), timeout=timeout, binary=True)


class _ShellGone(PhoneError):
    """The persistent adb shell closed; the caller opens a new one."""


class _Shell:
    """One `adb shell` kept open. Each command ends with a marker line that carries its exit code."""

    def __init__(self, serial: str) -> None:
        if not has("adb"):
            raise PhoneError("`adb` isn't installed. Run: phone-bridge check")
        self.mark = f"__pk_{os.urandom(6).hex()}__"
        self.p = subprocess.Popen(["adb", "-s", serial, "shell", "-T"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, start_new_session=True)

    def alive(self) -> bool:
        return self.p.poll() is None

    def close(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.p.pid, signal.SIGKILL)
        self.p.wait()

    def run(self, cmd: str, timeout: float) -> str:
        assert self.p.stdin and self.p.stdout
        try:
            self.p.stdin.write(f"{cmd} </dev/null 2>&1; echo {self.mark}$?\n".encode())
            self.p.stdin.flush()
        except OSError:
            self.close()
            raise _ShellGone from None
        fd, buf, end = self.p.stdout.fileno(), b"", time.monotonic() + timeout
        tail = re.compile(re.escape(self.mark.encode()) + rb"(\d+)\r?\n")  # the random mark can't be in output
        while not (m := tail.search(buf)):
            if not select.select([fd], [], [], max(0.0, end - time.monotonic()))[0]:
                self.close()  # a stuck command: drop the shell so the next call starts clean
                raise PhoneError(f"`{cmd.split()[0]}` on the phone took longer than {timeout:g} s")
            if not (chunk := os.read(fd, 65536)):
                self.close()
                raise _ShellGone
            buf += chunk
        out = buf[:m.start()].decode(errors="replace")
        if code := int(m[1]):
            raise PhoneError(f"`{cmd[:60]}` failed on the phone: {out.strip()[-300:] or f'exit {code}'}")
        return out


def _ports(text: str) -> list[int]:
    return [int(n) for n in re.findall(r"\d+", text) if 0 < int(n) < 65536]


def foreground_app() -> str | None:
    """Package of the app in front, or None when adb isn't reachable."""
    try:
        out = Adb.shell("dumpsys", "window", "displays", timeout=10)
    except PhoneError:
        return None
    m = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([\w.]+)/", out) or re.search(r"mFocusedApp=.*? ([\w.]+)/", out)
    return m[1] if m else None


_STATE = ("dumpsys window displays | grep -E 'mCurrentFocus=|mFocusedApp='; dumpsys power | grep -m1 mWakefulness=; "
          "dumpsys window policy | grep -E 'Lockscreen=|KeyguardShowing=| showing='; true")


def screen_info() -> tuple[str | None, str | None]:
    """(app in front, screen state) in one adb round trip. State: on, off or locked; None without adb."""
    try:
        out = Adb.shell("sh", "-c", _STATE, timeout=10)
    except PhoneError:
        return None, None
    m = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([\w.]+)/", out) or re.search(r"mFocusedApp=.*? ([\w.]+)/", out)
    if re.search(r"mWakefulness=(Asleep|Dozing)", out):
        state = "off"
    elif re.search(r"(Lockscreen|KeyguardShowing| showing)=true", out):
        state = "locked"
    else:
        state = "on"
    return (m[1] if m else None), state


_RECT = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_PASSIVE = re.compile(r"inputConfig=\S*\b(NOT_VISIBLE|NOT_TOUCHABLE|SPY)\b|visible=false|alpha=0\.00")


def covered_at(x: int, y: int, package: str) -> str | None:
    """The window that would take a tap at x,y before `package`'s own window does, or None.

    Reads Android's input dispatcher, which lists windows top first with the region each one takes
    touches in. A heads-up notification or another system panel over the app shows up there; the app's
    own popups (same owner) don't count. When the list isn't there or doesn't hold `package`, it answers
    None: no evidence, so the tap goes ahead.
    """
    lines = Adb.shell("dumpsys", "input", timeout=10).splitlines()
    head = next((i for i, ln in enumerate(lines) if ln.strip() == "Windows:"), None)
    if head is None:
        return None
    indent = len(lines[head]) - len(lines[head].lstrip())
    above: list[tuple[str, str]] = []  # (name, owner uid) of windows over the point, top first
    for ln in lines[head + 1:]:
        if ln.strip() and len(ln) - len(ln.lstrip()) <= indent:
            break  # the end of the window list
        if not (m := re.search(r"name='([^']*)'", ln)):
            continue
        owner = m2[1] if (m2 := re.search(r"ownerUid=(\d+)", ln)) else ""
        if package in m[1]:
            return next((name for name, uid in above if uid != owner), None)
        region = _RECT.findall(ln.partition("touchableRegion=")[2].partition(", ")[0])
        if not _PASSIVE.search(ln) and any(int(x1) <= x < int(x2) and int(y1) <= y < int(y2)
                                           for x1, y1, x2, y2 in region):
            above.append((re.sub(r"^Window\{\S+ \S+ (.*)\}$", r"\1", m[1]), owner))
    return None


def typing_state() -> tuple[str | None, bool | None]:
    """(app in front, whether the on-screen keyboard is up) in one round trip: cheap signs of where typing went."""
    try:
        out = Adb.shell("sh", "-c", "dumpsys window displays | grep -m1 mCurrentFocus=; "
                        "dumpsys input_method | grep -m1 mInputShown=; true", timeout=10)
    except PhoneError:
        return None, None
    m = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([\w.]+)/", out)
    return (m[1] if m else None), ("mInputShown=true" in out if "mInputShown=" in out else None)


HELPER_DIR = "/data/local/tmp/phone-kit"  # only the shell user can read it


def run_dex(dex: Path, sha256: str, main: str, *args: str, timeout: float = 30) -> str:
    """Run a helper class from one of the kit's .dex files (bridge/android) as Android's shell user, after
    checking it is the one built from its source, and copying it over when the phone's copy differs."""
    if hashlib.sha256(dex.read_bytes()).hexdigest() != sha256:
        raise PhoneError(f"{dex} doesn't match its checksum. Update the kit again before using it.")
    remote = f"{HELPER_DIR}/{dex.name}"
    have = Adb.shell("sh", "-c", f"mkdir -p {HELPER_DIR} && chmod 700 {HELPER_DIR} && "
                     f"sha256sum {remote} 2>/dev/null; true", timeout=15)
    if sha256 not in have:
        Adb.shell("rm", "-f", remote)
        Adb.push(dex, remote)
        Adb.shell("chmod", "400", remote)  # code that gets loaded stays read-only
    return Adb.shell("sh", "-c", f"CLASSPATH={remote} app_process /system/bin {shlex.join([main, *args])}",
                     timeout=timeout)


# ---------- Android intents and packages through Termux's own am/pm ----------
def packages(third_party: bool = True) -> list[str]:
    args = ["list", "packages", *(["-3"] if third_party else [])]
    out = run("pm", *args, timeout=30) if has("pm") else Adb.shell("pm", *args, timeout=30)
    return sorted(ln.removeprefix("package:").strip() for ln in out.splitlines() if ln.startswith("package:"))


def am_start(*args: str) -> None:
    out = run("am", "start", *args, timeout=15)
    if "Error" in out:
        raise PhoneError(out.strip()[:300])


LAUNCH = ("-a", "android.intent.action.MAIN", "-c", "android.intent.category.LAUNCHER")


def launch(package: str) -> None:
    """Open an app's start screen. Through adb when it's connected: Termux's own `am` can't see
    every app (Android hides other apps from it), but the adb shell can."""
    try:
        Adb.serial()
    except PhoneError:  # no wireless debugging: Termux's am is all there is
        return am_start(*LAUNCH, "-f", "0x10200000", "-p", package)
    found = Adb.shell("cmd", "package", "resolve-activity", "--brief", *LAUNCH, package, timeout=15)
    component = found.strip().splitlines()[-1] if found.strip() else ""
    if not re.fullmatch(r"[\w.]+/[\w.$]+", component):
        raise PhoneError(f"{package} has no start screen to open. Check the name with the apps tool.")
    out = Adb.shell("am", "start", "-n", component, "-f", "0x10200000", timeout=15)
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
           open_duet: bool = False, vibrate: bool = True, quiet: bool = False) -> None:
    """Post a phone notification. Text must hold no secrets: it shows on the lock screen."""
    if not has("termux-notification"):
        return
    cmd = ["termux-notification", "--id", nid, "--title", title, "--content", text,
           "--group", "phone-agent-kit", "--priority", "low" if quiet else "high"]
    if vibrate:
        cmd += ["--vibrate", "200,120,200"]
    for i, (label, action) in enumerate(buttons, 1):
        cmd += [f"--button{i}", label, f"--button{i}-action", action]
    if open_duet and (pkg := duet_package()):
        cmd += ["--action", f"am start -a android.intent.action.MAIN -c android.intent.category.LAUNCHER -p {pkg}"]
    with contextlib.suppress(PhoneError):  # a notice that can't be shown must never break the call
        run(*cmd, timeout=10, check=False)


def bridge_cmd(*args: str) -> str:
    """A shell line that runs the bridge from a notification button.

    Termux runs a button's command without the usual shell setup: no PATH, and no termux-exec to
    fix `#!/usr/bin/env` lines, so the phone-bridge script can't start there. Name python and the
    kit's folder directly, and keep the output in buttons.log.
    """
    env = {"HOME": str(Path.home()), "PATH": os.environ.get("PATH", str(PREFIX / "bin")),
           "PYTHONPATH": str(Path(__file__).parent.parent)}
    if state := os.environ.get("PK_STATE_DIR"):
        env["PK_STATE_DIR"] = state
    assign = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    return (f"{assign} {shlex.quote(sys.executable)} -m phonekit {shlex.join(args)} "
            f">> {shlex.quote(str(BRIDGE / 'buttons.log'))} 2>&1")
