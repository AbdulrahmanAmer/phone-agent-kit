"""The OK step: a phone notification with Allow and Deny that only the owner can press.

Neither Claude channel can approve anything: approvals are files in Termux's private
folder, changed only by `phone-bridge approve|deny`, which the notification buttons run
(see system.bridge_cmd).
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from . import system
from .config import BRIDGE, private_dir, settings

DIR = BRIDGE / "approvals"
type State = Literal["pending", "approved", "denied", "used", "expired"]


@dataclass
class Request:
    id: str
    via: str
    action: str
    args: dict[str, Any]
    summary: str
    state: State = "pending"
    created: float = field(default_factory=time.time)

    @property
    def path(self):
        return DIR / f"{self.id}.json"

    def save(self) -> None:
        private_dir(DIR)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(asdict(self), f)
        tmp.replace(self.path)


def load(rid: str) -> Request | None:
    if not rid.isalnum():
        return None
    try:
        req = Request(**json.loads((DIR / f"{rid}.json").read_text()))
    except (FileNotFoundError, json.JSONDecodeError, TypeError):
        return None
    if req.state == "pending" and time.time() - req.created > settings()["approvals"]["expire_seconds"]:
        req.state = "expired"
        req.save()
    return req


def ask(via: str, action: str, args: dict[str, Any], summary: str) -> Request:
    req = Request(id=secrets.token_hex(3), via=via, action=action, args=args, summary=summary)
    req.save()
    threading.Thread(target=system.notify, name=f"ok-{req.id}",  # posting it never holds up the call
                     args=(f"pk-ok-{req.id}", f"Claude asks: {summary}", f"Request {req.id} from {via}. Allow it?"),
                     kwargs={"buttons": (("Allow", system.bridge_cmd("approve", req.id)),
                                         ("Deny", system.bridge_cmd("deny", req.id)))}).start()
    return req


def wait(rid: str, seconds: float) -> Request | None:
    deadline = time.monotonic() + seconds
    while (req := load(rid)) and req.state == "pending" and time.monotonic() < deadline:
        time.sleep(0.5)
    return req


def decide(rid: str, allow: bool) -> Request | None:
    req = load(rid)
    if req and req.state == "pending":
        req.state = "approved" if allow else "denied"
        req.save()
        if system.has("termux-notification-remove"):
            system.run("termux-notification-remove", f"pk-ok-{rid}", check=False)
    return req


def consume(rid: str) -> Request | None:
    """The approved request, once: marks it used so a second call can't replay it."""
    req = load(rid)
    if req and req.state == "approved":
        req.state = "used"
        req.save()
        return req
    return None


def pending() -> list[Request]:
    if not DIR.is_dir():
        return []
    reqs = (load(p.stem) for p in DIR.glob("*.json"))
    return sorted((r for r in reqs if r and r.state == "pending"), key=lambda r: r.created)


def prune(max_age: float = 86400) -> None:
    for p in DIR.glob("*.json") if DIR.is_dir() else ():
        if time.time() - p.stat().st_mtime > max_age:
            p.unlink(missing_ok=True)
