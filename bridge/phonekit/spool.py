"""The local channel: the `phone` command in Ubuntu drops a request file, the bridge answers.

Requests live in /root/.phone-bridge/req inside Ubuntu, so anything there can ask, which is
why the local channel still goes through policy, the blocked-app check and the log.
Every read and write goes through folder fds with O_NOFOLLOW (see sandboxfs).
"""

from __future__ import annotations

import os
import re
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from . import core, sandboxfs
from .config import SPOOL

REQ, RES = f"{SPOOL}/req", f"{SPOOL}/res"
_ID = re.compile(r"[0-9A-Za-z-]{1,64}")
MAX_REQUEST = 64 * 1024


def help_text() -> str:
    rows = [f"  {a.name.replace('_', '-'):13} {' '.join(p.name if p.required else f'[{p.name}]' for p in a.params):22}"
            f" {a.desc.split('. ')[0]}" for a in core.visible("local")]
    return "Usage: phone ACTION [values] [--name value]\n\n" + "\n".join(rows)


def answer(argv: list[str]) -> tuple[int, str]:
    if not argv or argv[0] in ("help", "-h", "--help"):
        return 0, help_text()
    act = core.REGISTRY.get(argv[0].replace("-", "_"))
    if act is None:
        return 1, f"No action {argv[0]}.\n\n{help_text()}"
    try:
        args = act.from_argv(argv[1:])
    except ValueError as e:
        return 1, str(e)
    res = core.call("local", act.name, args)
    return res.code, res.text


def _read(fd: int, name: str) -> bytes | None:
    rfd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    with os.fdopen(rfd, "rb") as f:
        st = os.fstat(f.fileno())
        return f.read(MAX_REQUEST + 1) if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_REQUEST else None


def handle(rid: str) -> None:
    with sandboxfs.open_dir(REQ) as fd:
        try:
            raw = _read(fd, f"{rid}.work")
        finally:
            with suppress(FileNotFoundError):
                os.unlink(f"{rid}.work", dir_fd=fd)
    if raw is None or len(raw) > MAX_REQUEST:
        code, text = 1, "That request is too large or isn't a plain file."
    else:
        argv = raw.decode(errors="replace").removesuffix("\0").split("\0")
        code, text = answer(argv if argv != [""] else [])
    sandboxfs.write(RES, f"{rid}.out", text + "\n", 0o600)
    sandboxfs.write(RES, f"{rid}.rc", f"{code}\n", 0o600)  # written last: the client waits for it


def poll_once(pool: ThreadPoolExecutor) -> int:
    started = 0
    with sandboxfs.open_dir(REQ) as fd:
        for name in os.listdir(fd):
            rid, dot, ext = name.partition(".")
            if ext != "req" or not dot or not _ID.fullmatch(rid):
                continue
            try:
                os.rename(name, f"{rid}.work", src_dir_fd=fd, dst_dir_fd=fd)
            except FileNotFoundError:
                continue
            pool.submit(handle, rid)
            started += 1
    return started


def sweep(max_age: float = 600) -> None:
    """Drop answers nobody picked up."""
    with sandboxfs.open_dir(RES) as fd:
        for name in os.listdir(fd):
            with suppress(FileNotFoundError):
                if time.time() - os.stat(name, dir_fd=fd, follow_symlinks=False).st_mtime > max_age:
                    os.unlink(name, dir_fd=fd)


def serve(stop: threading.Event, interval: float = 0.2) -> None:
    for d in (REQ, RES):
        with sandboxfs.open_dir(d):
            pass
    last_sweep = 0.0
    with ThreadPoolExecutor(4, thread_name_prefix="spool") as pool:
        while not stop.is_set():
            try:
                poll_once(pool)
                if time.monotonic() - last_sweep > 60:
                    sweep()
                    last_sweep = time.monotonic()
            except OSError as e:  # e.g. Ubuntu removed under us; keep serving the connector
                print(f"spool: {e}", flush=True)
                stop.wait(5)
            stop.wait(interval)
