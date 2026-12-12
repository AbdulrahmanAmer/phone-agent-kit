"""Writes into Ubuntu's folders that never follow a link.

Claude runs as root inside Ubuntu and can turn any folder there into a symlink that
points back into Termux's private files. Every path the bridge writes under the
rootfs is therefore walked one part at a time with O_NOFOLLOW, and files are
created with O_EXCL and renamed into place, so a planted link can't redirect a write.
"""

from __future__ import annotations

import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath

from .config import rootfs

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class SandboxError(OSError):
    pass


@contextmanager
def open_dir(inside: str, *, create: bool = True) -> Iterator[int]:
    """fd of a folder given by its path inside Ubuntu, e.g. "/root/phone/screens"."""
    root = rootfs()
    if root is None:
        raise SandboxError("Ubuntu isn't installed. Run setup.sh first.")
    fd = os.open(root, _DIR)
    try:
        for part in PurePosixPath(inside).parts[1:]:
            if part in ("..", "."):
                raise SandboxError(f"bad path {inside}")
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o755, dir_fd=fd)
            try:
                nfd = os.open(part, _DIR, dir_fd=fd)
            except OSError as e:
                raise SandboxError(f"{inside}: {part} is not a plain folder") from e
            os.close(fd)
            fd = nfd
        yield fd
    finally:
        os.close(fd)


def write(inside_dir: str, name: str, data: bytes | str, mode: int = 0o644) -> str:
    """Atomically replace inside_dir/name. Returns the path as Claude sees it."""
    if "/" in name or name in ("", ".", ".."):
        raise SandboxError(f"bad file name {name!r}")
    blob = data.encode() if isinstance(data, str) else data
    with open_dir(inside_dir) as fd:
        tmp = f".{name}.{secrets.token_hex(4)}"
        wfd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=fd)
        try:
            with os.fdopen(wfd, "wb") as f:
                f.write(blob)
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            os.unlink(tmp, dir_fd=fd)
            raise
    return f"{inside_dir.rstrip('/')}/{name}"


def read(inside: str, limit: int) -> bytes:
    """A plain file under Ubuntu, read without following links, up to limit bytes."""
    folder, _, name = inside.rpartition("/")
    if name in ("", ".", ".."):
        raise SandboxError(f"bad file name {name!r}")
    with open_dir(folder or "/", create=False) as fd:
        try:
            rfd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        except OSError as e:
            raise SandboxError(f"{inside}: no such plain file") from e
        with os.fdopen(rfd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise SandboxError(f"{inside} is not a plain file")
            if st.st_size > limit:
                raise SandboxError(f"{inside} is over {limit // 2**20} MB")
            return f.read(limit)


def append(inside_dir: str, name: str, line: str) -> None:
    with open_dir(inside_dir) as fd:
        afd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644, dir_fd=fd)
        with os.fdopen(afd, "a", encoding="utf-8") as f:
            f.write(line.rstrip("\n") + "\n")


def host_path(inside: str) -> Path:
    """Where an Ubuntu path is in Termux. Only for reading or listing, never for writing."""
    root = rootfs()
    if root is None:
        raise SandboxError("Ubuntu isn't installed. Run setup.sh first.")
    return root / inside.lstrip("/")
