"""Change log of every phone action, kept where Claude can't edit it.

The full record is ~/.phone-kit/bridge/actions.jsonl in Termux. A one-line copy goes to
/root/phone/.phone/actions.txt in the sandbox, and the bridge commits that folder to the
sandbox's git history about once a minute, so the change log is in `git log` too.
Private arguments (message text, phone numbers) are masked in both.
"""

from __future__ import annotations

import fcntl
import json
import re
import subprocess
from contextlib import suppress
from datetime import UTC, datetime
from typing import Any

from . import sandboxfs
from .config import BRIDGE, SANDBOX, distro_login, private_dir

LOG = BRIDGE / "actions.jsonl"


def mask(value: Any) -> str:
    s = str(value)
    if re.fullmatch(r"[+\d\s().-]+", s) and sum(c.isdigit() for c in s) >= 6:
        return f"<number ending {s[-2:]}>"
    return f"<{len(s)} characters>"


def record(via: str, action: str, args: dict[str, Any], outcome: str, detail: str = "") -> None:
    now = datetime.now(UTC)
    entry = {"t": now.isoformat(timespec="seconds"), "via": via, "action": action,
             "args": args, "outcome": outcome, "detail": detail[:200]}
    private_dir(BRIDGE)
    with LOG.open("a", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    shown = " ".join(f"{k}={v}" for k, v in args.items())
    line = f"{now.astimezone():%Y-%m-%d %H:%M:%S} {via:5} {action} {shown} -> {outcome}".rstrip()
    with suppress(OSError):  # no sandbox yet: the Termux log above is the record
        sandboxfs.append(f"{SANDBOX}/.phone", "actions.txt", line)


def tail(n: int = 20) -> list[dict[str, Any]]:
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-n:]
    except FileNotFoundError:
        return []
    return [json.loads(ln) for ln in lines if ln.strip()]


_GIT = "git -c core.hooksPath=/dev/null -c user.name='Phone bridge' -c user.email=phone-bridge@localhost"


def commit() -> bool:
    """Commit only the sandbox's .phone folder (action log, job summaries) to its git history."""
    script = (f"[ -d .git ] && [ -n \"$(git status --porcelain -- .phone)\" ] || exit 0; "
              f"{_GIT} add -A -- .phone && {_GIT} commit -q -m 'Phone actions and job results' -- .phone")
    try:
        return subprocess.run(distro_login(script), capture_output=True, timeout=90, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
