"""XOS (Transsion: Infinix, Tecno, itel) freezes Termux. This turns that freezer off and keeps it off.

XOS's own power manager, Usf (package com.transsion.usf), has a freezer called "hiber" that freezes an
app's whole UID cgroup about 5 s after the app leaves the screen. Android itself still reports Termux as
running, so battery and standby settings don't help. Usf's allow list can't hold Termux, which shares its
UID with its add-ons, so the freezer has to go off for every app. Usf has no setting for it; its own binder
interface has, so a small helper (bridge/android/UsfHiber.java) calls it as Android's shell user, through
the bridge's adb link. Usf keeps the choice; if XOS turns the freezer back on (after an update or a
restart), the watchdog turns it off again while config.toml has xos_freezer = "off".
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .system import Adb, PhoneError, run_dex

USF = "com.transsion.usf"
TESTED = ("26.08.05.001",)  # Usf versionName values whose binder interface the helper was checked against
HELPER = Path(__file__).parent.parent / "android" / "usf-hiber.dex"
HELPER_SHA256 = "e85ceeaaa94532aece7ef7ae95cda32c42aa551026de1e537392590ba54c545c"  # bridge/android/build.sh
_ASK = f"dumpsys activity service {USF}.UsfMainService -hiber is_enabled_hiber"


def usf_version() -> str | None:
    """Usf's version, or None when this phone has no Usf (not an XOS phone)."""
    out = Adb.shell("sh", "-c", f"dumpsys package {USF} | grep -m1 versionName=; true", timeout=15)
    return m[1] if (m := re.search(r"versionName=(\S+)", out)) else None


def freezer_on() -> bool | None:
    """Whether Usf's freezer is on, or None when Usf doesn't say."""
    m = re.search(r"result=(true|false)", Adb.shell("sh", "-c", f"{_ASK}; true", timeout=15))
    return m[1] == "true" if m else None


def termux_frozen() -> bool | None:
    """Whether Termux's own cgroup is frozen right now (it can't be while this runs, but its add-ons can)."""
    uid = os.getuid()  # Termux's app UID: it differs from phone to phone
    out = Adb.shell("sh", "-c", f"cat /sys/fs/cgroup/apps/uid_{uid}/cgroup.freeze "
                    f"/sys/fs/cgroup/uid_{uid}/cgroup.freeze 2>/dev/null; true", timeout=10).split()
    return out[0] == "1" if out else None


def set_freezer(on: bool, *, any_version: bool = False) -> None:
    """Turn Usf's freezer on or off, then read it back. Raises PhoneError with the reason when it can't."""
    if not (version := usf_version()):
        raise PhoneError("This isn't an XOS phone (no Usf), so there's no XOS freezer to change.")
    if version not in TESTED and not any_version:
        raise PhoneError(f"Usf {version} isn't one the kit was checked on ({', '.join(TESTED)}). To try anyway, "
                         "add --any-version: Usf refuses the call if its interface changed, and the result is "
                         "read back either way.")
    run_dex(HELPER, HELPER_SHA256, "UsfHiber", "on" if on else "off")
    if freezer_on() is not on:
        raise PhoneError(f"Usf took the call but its freezer still reads {'off' if on else 'on'}.")


def keep_off() -> str | None:
    """For the watchdog: if adb is up and XOS turned its freezer back on, turn it off again. Never raises."""
    try:
        if not Adb.connected() or not freezer_on():
            return None
        set_freezer(False, any_version=True)  # the owner already chose this, on this phone's own Usf
    except PhoneError as e:
        return f"XOS freezer is back on and couldn't be turned off: {e}"
    return "XOS had turned its freezer back on; turned it off again"
