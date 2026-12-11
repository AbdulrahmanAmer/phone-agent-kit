"""App names: "Duet", "YouTube" or a package name, turned into the package to open or check.

A name is looked up in the [apps] names in config.toml first, then in the names the phone's launcher
shows, which a small helper (bridge/android/AppLabels.java) reads through adb and apps.json caches.
A name that fits more than one app gives the candidates back instead of a guess.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from .config import BRIDGE, PACKAGE, settings
from .system import Adb, PhoneError, run_dex

HELPER = Path(__file__).parent.parent / "android" / "app-labels.dex"
HELPER_SHA256 = "55bd3ee3329062da16ec5ce9b81b8458ff19d3834c76a69584371b607860493e"  # bridge/android/build.sh
CACHE = BRIDGE / "apps.json"
STALE = 600  # seconds: a name that isn't found reads the phone again when the cache is older than this
_LINE = re.compile(rf"({PACKAGE})\t(.+)")


def _key(name: str) -> str:
    return " ".join(name.casefold().split())


def cached() -> dict[str, str]:
    """package -> name on the launcher, as last read from the phone; {} when never read."""
    try:
        return json.loads(CACHE.read_text())["labels"]
    except (OSError, ValueError, KeyError):
        return {}


def stale() -> bool:
    try:
        return time.time() - json.loads(CACHE.read_text())["at"] > STALE
    except (OSError, ValueError, KeyError):
        return True


def fetch() -> dict[str, str]:
    """Read the names of apps with a start screen from the phone, and cache them. Needs wireless debugging."""
    Adb.serial()  # raises when wireless debugging is off
    out = run_dex(HELPER, HELPER_SHA256, "AppLabels", timeout=60)
    found = dict(sorted(m.groups() for line in out.splitlines() if (m := _LINE.fullmatch(line.strip()))))
    if not found:
        raise PhoneError("Couldn't read the app names from the phone: " + (out.strip()[-200:] or "no output"))
    tmp = CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"at": time.time(), "labels": found}, ensure_ascii=False, indent=1))
    os.replace(tmp, CACHE)
    return found


def known(*, refresh: bool = False) -> dict[str, str]:
    """The cached names, read from the phone first when asked or never read; the cache if that fails."""
    if refresh or not CACHE.is_file():
        try:
            return fetch()
        except PhoneError:
            pass
    return cached()


def _matches(key: str, found: dict[str, str]) -> list[str]:
    """Packages whose name is the key, else starts with it, else contains it."""
    names = {pkg: _key(label) for pkg, label in found.items()}
    for fits in (str.__eq__, str.startswith, str.__contains__):
        if hits := [pkg for pkg, name in names.items() if fits(name, key)]:
            return hits
    return []


def resolve(name: str) -> str:
    """The package for an app name or package. Raises PhoneError with the candidates when it isn't one app."""
    name, key = name.strip(), _key(name)
    if not key:
        raise PhoneError("Name the app, or give its package.")
    if pkg := settings()["apps"].get(key):
        return pkg
    is_package = bool(re.fullmatch(PACKAGE, name))
    names = cached()  # a package needs no lookup; the cache only catches names like Booking.com
    if is_package and (name in names or not names):
        return name
    hits = _matches(key, names)
    if not hits and stale():
        hits = _matches(key, names := known(refresh=True) or names)
    if len(hits) == 1:
        return hits[0]
    if hits:
        some = "; ".join(f"{names[p]} ({p})" for p in sorted(hits, key=lambda p: _key(names[p]))[:8])
        raise PhoneError(f"'{name}' fits {len(hits)} apps: {some}. Say which one, by its full name or package.")
    if is_package:  # a package with no start screen, such as one only expect_package checks for
        return name
    raise PhoneError(f"No app called '{name}'. The apps tool lists them; names can be added under [apps] in "
                     "the bridge's config.toml.")
