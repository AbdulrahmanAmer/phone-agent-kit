"""Optional: a Claude Code session in tmux that the connector can type into and read.

Off by default ([mcp] claude = "deny"). The session runs in the Ubuntu sandbox with the
ask-first settings, signed in to whichever Claude account you chose with `phone-rc login`,
and its work counts against that account's Claude Code usage.
"""

from __future__ import annotations

import subprocess

from .config import RC_SETTINGS, distro_login
from .system import PhoneError, has, run

SESSION = "pk-claude"
KEYS = {"enter": "Enter", "escape": "Escape", "up": "Up", "down": "Down", "tab": "Tab",
        "shift-tab": "BTab", "ctrl-c": "C-c", "1": "1", "2": "2", "3": "3", "y": "y", "n": "n"}


def running() -> bool:
    if not has("tmux"):
        return False
    return subprocess.run(["tmux", "has-session", "-t", SESSION], capture_output=True, check=False).returncode == 0


def start() -> str:
    if not has("tmux"):
        raise PhoneError("tmux isn't installed. Run: pkg install tmux")
    if running():
        return "The Claude Code session is already running."
    run("tmux", "new-session", "-d", "-s", SESSION, "-x", "160", "-y", "50",
        *distro_login(f"exec claude --settings {RC_SETTINGS}"))
    return "Started Claude Code in the sandbox. Read the screen with claude_read before you type."


def _need() -> None:
    if not running():
        raise PhoneError("No Claude Code session is running. Start one with claude_start.")


def send(text: str) -> str:
    _need()
    run("tmux", "send-keys", "-t", SESSION, "-l", "--", text)
    run("tmux", "send-keys", "-t", SESSION, "Enter")
    return "Sent. Read the reply with claude_read."


def keys(names: list[str]) -> str:
    _need()
    unknown = [k for k in names if k not in KEYS]
    if unknown:
        raise ValueError(f"Unknown keys {unknown}. Allowed: {', '.join(KEYS)}")
    run("tmux", "send-keys", "-t", SESSION, *(KEYS[k] for k in names))
    return f"Pressed {' '.join(names)}."


def read(lines: int) -> str:
    _need()
    out = run("tmux", "capture-pane", "-p", "-J", "-t", SESSION, "-S", f"-{lines}")
    return "\n".join(ln.rstrip() for ln in out.rstrip().splitlines()) or "(the screen is empty)"


def stop() -> str:
    if running():
        run("tmux", "kill-session", "-t", SESSION)
        return "Stopped the Claude Code session."
    return "No Claude Code session was running."
