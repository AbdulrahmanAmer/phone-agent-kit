#!/usr/bin/env python3
"""Android's side of the wake word, through adb to the phone itself (wireless debugging), like the bridge.

Termux can't start an app from the background (Android blocks it) and can't see which apps use the
microphone. Android's shell user can do both, so this goes through adb when it's connected.

  android.py open PACKAGE [--mode auto|assist|app] [--key ASSIST]   open it, then check it came up
  android.py mic [--ignore PKG,...]                                 who needs the microphone now
  android.py duet PACKAGE [--unrestrict]                            its assistant and battery settings

Exit codes: 0 done, 1 not confirmed, 3 no adb connection.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable

TERMUX = frozenset({"com.termux", "com.termux.api"})  # the listener's own recording
LAUNCHER = "-a android.intent.action.MAIN -c android.intent.category.LAUNCHER"


class NoAdb(RuntimeError):
    """No phone on adb: wireless debugging is off, or the bridge hasn't connected it yet."""


_serial: str | None = None


def adb(cmd: str, timeout: float = 15) -> str:
    """Run a command line in the phone's shell, on the first connected device (as the bridge picks)."""
    global _serial
    for _ in range(2):
        if not _serial:
            try:
                out = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=10,
                                     check=False).stdout
            except (OSError, subprocess.TimeoutExpired) as e:
                raise NoAdb(f"adb isn't available ({e})") from None
            _serial = next((ln.split("\t")[0] for ln in out.splitlines()[1:] if ln.endswith("\tdevice")), None)
            if not _serial:
                raise NoAdb("no phone on adb: turn on wireless debugging, then phone-bridge doctor")
        try:
            p = subprocess.run(["adb", "-s", _serial, "shell", f"{cmd}; true"], capture_output=True, text=True,
                               timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            p = None
        if p and p.returncode == 0:
            return p.stdout
        _serial = None  # the device went away: look again once
    raise NoAdb("adb lost the phone")


# ---------- reading Android's state ----------
def recording_apps(appops: str) -> set[str]:
    """Packages whose RECORD_AUDIO is running, from `dumpsys appops --op RECORD_AUDIO`."""
    apps, pkg = set(), None
    for line in appops.splitlines():
        if m := re.match(r"\s*(?:Package (\S+)|Uid \S+):", line):
            pkg = m[1]
        elif pkg and "Running start" in line:
            apps.add(pkg)
    return apps


def in_call(registry: str) -> bool:
    """A phone call ringing or on, from `dumpsys telephony.registry` (one mCallState per SIM)."""
    return any(n != "0" for n in re.findall(r"mCallState=(\d)", registry))


def mic_busy(ignore: frozenset[str] = frozenset()) -> str | None:
    """Why the listener should let go of the microphone now, or None."""
    appops, _, calls = adb("dumpsys appops --op RECORD_AUDIO; echo @@; "
                           "dumpsys telephony.registry | grep mCallState=").partition("@@")
    if users := sorted(recording_apps(appops) - TERMUX - ignore):
        return f"{', '.join(users)} {'is' if len(users) == 1 else 'are'} using the microphone"
    return "a phone call is on" if in_call(calls) else None


def focused(windows: str) -> str | None:
    """The package in front, from `dumpsys window`: the focused window, else the focused activity."""
    for pattern in (r"mCurrentFocus=Window\{\S+ \S+ ([\w.]+)", r"mFocusedApp=\S+\{\S+ \S+ ([\w.]+)/"):
        if (m := re.search(pattern, windows)) and "." in m[1]:
            return m[1]
    return None


def front_app() -> str | None:
    return focused(adb("dumpsys window | grep -E 'mCurrentFocus=|mFocusedApp='"))


def default_assistant() -> str | None:
    return adb("settings get secure assistant").strip().partition("/")[0] or None


# ---------- opening the app ----------
def open_app(package: str, mode: str = "auto", key: str = "ASSIST") -> str:
    """Open the app as Android's shell user, then check it came up. Raises NoAdb or RuntimeError.

    auto: the assistant key when the app is the default assistant (that starts its voice), else its start
    screen; if the key doesn't bring it up, the start screen.
    """
    if package in recording_apps(adb("dumpsys appops --op RECORD_AUDIO")):
        return f"{package} is already listening; left it alone"
    modes = (mode,)
    if mode == "auto":
        modes = ("assist", "app") if default_assistant() == package else ("app",)
    adb("input keyevent KEYCODE_WAKEUP")  # a launch on a sleeping screen shows nothing
    failed = []
    for m in modes:
        if m == "assist":  # the default assistant's own voice session, as a long press on home starts it
            adb(f"input keyevent KEYCODE_{key}")
        else:
            found = adb(f"cmd package resolve-activity --brief {LAUNCHER} {package}").strip().splitlines()
            if not found or not re.fullmatch(r"[\w.]+/[\w.$]+", found[-1]):
                raise RuntimeError(f"{package} has no start screen")
            adb(f"am start -n {found[-1]} -f 0x10200000")
        for _ in range(10):
            if (front := front_app()) == package:
                return f"{package} is in front ({' after '.join(reversed([*failed, m]))})"
            time.sleep(0.3)
        failed.append(m)
    raise RuntimeError(f"tried {' then '.join(failed)} for {package}, but {front or 'nothing known'} is in front"
                       " (the screen may be locked)")


# ---------- sharing the microphone ----------
class MicGuard:
    """Watches, every few seconds, whether another app or a call needs the microphone.

    `reason` says why to pause (None: free); wait_free() blocks until it is free again. Without adb it
    can't tell, so it never pauses and looks again every 30 s.
    """

    def __init__(self, ignore: frozenset[str] = frozenset(), every: float = 3.0,
                 log: Callable[[str], None] = print, busy: Callable[[], str | None] | None = None) -> None:
        self.reason: str | None = None
        self.every, self.log = every, log
        self._busy = busy or (lambda: mic_busy(ignore))
        self._free = threading.Event()
        self._free.set()
        threading.Thread(target=self._watch, daemon=True, name="mic-guard").start()

    def _watch(self) -> None:
        blind = False
        while True:
            try:
                self.reason, wait = self._busy(), self.every
                blind = False
            except NoAdb as e:
                if not blind:
                    self.log(f"Mic sharing paused: {e}. Until then, a Claude Duet call can lose the microphone.")
                self.reason, wait, blind = None, 30.0, True
            (self._free.clear if self.reason else self._free.set)()
            time.sleep(wait)

    def wait_free(self) -> None:
        self._free.wait()


# ---------- battery settings for the app ----------
def battery_state(package: str) -> dict[str, bool]:
    out = adb(f"dumpsys deviceidle whitelist; echo @@; cmd appops get {package} RUN_ANY_IN_BACKGROUND")
    idle, _, bg = out.partition("@@")
    return {"default assistant": default_assistant() == package,
            "battery optimization off": f",{package}," in idle,
            "allowed in the background": "ignore" not in bg and "deny" not in bg}


def unrestrict(package: str) -> None:
    adb(f"dumpsys deviceidle whitelist +{package}; cmd appops set {package} RUN_ANY_IN_BACKGROUND allow")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open")
    o.add_argument("package")
    o.add_argument("--mode", choices=("auto", "assist", "app"), default="auto")
    o.add_argument("--key", default="ASSIST", help="assistant key: ASSIST or VOICE_ASSIST")
    m = sub.add_parser("mic")
    m.add_argument("--ignore", default="", help="packages that may hold the mic without pausing, comma-separated")
    d = sub.add_parser("duet")
    d.add_argument("package")
    d.add_argument("--unrestrict", action="store_true", help="turn its battery optimization off")
    a = p.parse_args(argv)
    try:
        if a.cmd == "open":
            print(f"Opened: {open_app(a.package, a.mode, a.key)}")
        elif a.cmd == "mic":
            why = mic_busy(frozenset(filter(None, a.ignore.split(","))))
            print(f"Microphone: {'busy, ' + why if why else 'free'}")
        else:
            if a.unrestrict:
                unrestrict(a.package)
            for name, ok in battery_state(a.package).items():
                print(f"{name.capitalize() + ':':28}{'yes' if ok else 'no'}")
    except NoAdb as e:
        print(f"No adb: {e}", file=sys.stderr)
        return 3
    except RuntimeError as e:
        print(f"Not confirmed: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
