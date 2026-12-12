"""One door for every call, from either channel: policy, blocked apps, the OK step, then the log."""

from __future__ import annotations

import threading
from typing import Any

from . import approvals, audit, devtest, system  # noqa: F401 - devtest registers the app-testing actions
from .actions import REGISTRY, Action, Param, Result, action, blocked
from .config import ASK_OFF, Channel, level, settings
from .system import PhoneError

MCP_MAX_WAIT = 10  # seconds a connector call may wait for the owner's Allow
_SCREEN_HINT = {"off": "the screen is off. Wake it with the key tool (wakeup), then try again.",
                "locked": "the phone is locked. The owner has to unlock it; Claude never enters the PIN."}


def visible(via: Channel) -> list[Action]:
    """Actions this channel may call at all; the rest are hidden from it."""
    return [a for a in REGISTRY.values() if level(via, a.kind) != "deny"]


def call(via: Channel, name: str, args: dict[str, Any] | None = None, *, approved: bool = False) -> Result:
    act = REGISTRY.get(name.replace("-", "_"))
    if act is None:
        return Result(f"No action {name}. Run `phone help` or list the tools.", code=1)
    try:
        args = act.validate(args or {})
    except ValueError as e:
        return Result(str(e), code=1)
    shown = act.masked(args)

    def done(outcome: str, res: Result) -> Result:
        audit.record(via, act.name, shown, outcome, res.text if res.code == 1 else "")
        return res

    lvl = level(via, act.kind)
    if lvl == "deny":
        return done("refused", Result(f"{act.title} is turned off for this channel. The owner can change "
                                      f"[{via}] {act.kind} in ~/.phone-kit/bridge/config.toml.", code=1))
    if via == "mcp" and act.kind == "job" and not settings()["sandbox"]["isolated"]:
        return done("refused", Result("Jobs and terminals from the connector need the isolated sandbox "
                                      "([sandbox] isolated = true).", code=1))
    if act.guard or act.screen:
        front, state = system.screen_info()  # one adb round trip for both checks
        if act.guard and blocked(front):
            return done("refused", Result(f"{front} is in front, and it's on the blocked list (banking, wallet, "
                                          "passwords). Nothing was read or pressed.", code=1))
        if act.screen and state in _SCREEN_HINT and not (act.name == "key" and args.get("key") == "wakeup"):
            return done("error", Result(f"Failed: {_SCREEN_HINT[state]} Nothing was done.", code=1))
    if lvl == "ask" and not act.readonly and not approved:
        req = approvals.ask(via, act.name, args, act.summary(args))
        wait = settings()["approvals"]["wait_seconds"]
        if via == "mcp":  # the connector's request passes through the tunnel, which won't hold it open long
            wait = min(wait, MCP_MAX_WAIT)
        req = approvals.wait(req.id, wait) or req
        match req.state:
            case "approved" if approvals.consume(req.id):
                pass
            case "denied":
                return done("owner said no", Result("The owner said no on the phone. Nothing was done.", code=1))
            case _:
                return done("waiting for OK", Result(
                    f"Waiting for the owner's OK on the phone (request {req.id}). Nothing was done yet. "
                    f"Call approval_check with id {req.id} once they've answered.", code=4))
    try:
        res = act.fn(**args, via=via) if act is _CHECK else act.fn(**args)
    except PermissionError as e:
        return done("refused", Result(str(e), code=1))
    except (PhoneError, ValueError, OSError) as e:
        return done("error", Result(f"Failed: {e}", code=1))
    res = res if isinstance(res, Result) else Result(res)
    if not act.readonly and settings()[via][act.kind] == "ask" and ASK_OFF.exists():
        _show_activity(act.summary(args))
    return done("ok" if res.code != 1 else "error", res)


def _show_activity(summary: str) -> None:
    """With approvals off, one quiet notification, replaced each time, shows the latest action."""
    threading.Thread(target=system.notify, args=("pk-activity", "Claude ran", summary),
                     kwargs={"vibrate": False, "quiet": True}).start()


@action("approval_check", "read", "Check an OK request",
        "After a call came back waiting for the owner's OK: runs it once if they allowed it.",
        Param("id", "string", "Request id", pattern=r"[0-9a-f]{6}", max_len=6))
def approval_check(id: str, via: Channel) -> Result:
    req = approvals.load(id)
    if req is None or req.via != via:  # an OK given to one channel can't be spent by the other
        return Result(f"No request {id}.", code=1)
    match req.state:
        case "pending":
            return Result(f"Still waiting for the owner's OK on request {id}.", code=4)
        case "approved" if approvals.consume(id):
            return call(req.via, req.action, req.args, approved=True)
        case state:
            return Result(f"Request {id} is {state}. Nothing was done.", code=1)


_CHECK = REGISTRY["approval_check"]
