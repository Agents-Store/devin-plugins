"""Cross-process exclusive lock on `<path>.lock`.

The lock lives on a sibling file, never on the data file itself, so the data file can be
replaced or appended to while the lock is held. POSIX uses `fcntl.flock`, Windows
`msvcrt.locking`; both are polled so a stuck holder ends in `LockTimeout`, not a hang.
"""
from __future__ import annotations

import contextlib
import os
import stat
import time
from pathlib import Path
from typing import Iterator, Optional

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt

POLL_S = 0.01


class LockTimeout(RuntimeError):
    """The lock was still held by someone else when the timeout ran out."""


class LockUnsafe(LockTimeout):
    """The lock file is not a plain file that this process may open: a link (followed or dangling), a folder or a device in its place. A
    `LockTimeout`, so every caller that already stops on a lock that cannot be taken stops on this too."""


def _open_lock(path: Path) -> int:
    """Open (and create, mode 0600) the lock file without following a link, and require a regular file: a link planted at the lock path would
    otherwise be opened, locked and written through, and a dangling one would create its target."""
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise LockUnsafe("cannot open the lock file %s safely: %s" % (path.name, exc.strerror or type(exc).__name__))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LockUnsafe("the lock file %s is not a plain file" % path.name)
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_holder(path: Path, limit: int = 200) -> str:
    """The first bytes of a plain lock file (who holds it), never through a link; empty when it cannot be read."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        return os.read(fd, limit).decode("utf-8", "replace")
    except OSError:
        return ""
    finally:
        os.close(fd)


def _try_lock(fd: int) -> bool:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:  # pragma: no cover - Windows
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:  # pragma: no cover - Windows
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextlib.contextmanager
def locked(path: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold an exclusive lock on `<path>.lock` for the duration of the block."""
    path = Path(path)
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = _open_lock(lock_path)
    try:
        deadline = time.monotonic() + timeout_s
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise LockTimeout("could not lock %s within %.1fs" % (lock_path.name, timeout_s))
            time.sleep(POLL_S)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def try_hold(path: Path) -> "Optional[int]":
    """Open `path` (created 0600, not truncated) and take a non-blocking exclusive lock on it for as long as the returned descriptor is open:
    the descriptor, or None when another holder has it. The caller closes it with `release`; the kernel releases it at process exit."""
    fd = _open_lock(Path(path))
    if _try_lock(fd):
        return fd
    os.close(fd)
    return None


def release(fd: int) -> None:
    try:
        _unlock(fd)
    finally:
        os.close(fd)
