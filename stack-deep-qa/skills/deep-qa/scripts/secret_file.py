"""Private temporary files and folders for a tool that cannot read a credential from its environment.

The folder is created with mode 0700 and the file with mode 0600, both outside any `.deep-qa` folder, and both
are removed when the block ends, even when it raised. Standard library only.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import contextlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Iterator

_SUFFIX_RE = re.compile(r"[A-Za-z0-9._-]*", re.ASCII)
STATE_NAME = ".deep-qa"


def _inside_state(folder: Path) -> bool:
    candidates = (folder, Path(os.path.realpath(str(folder))))
    return any(STATE_NAME in candidate.parts for candidate in candidates)


def make_private_dir(prefix: str = "deep-qa-") -> Path:
    """A new folder, mode 0700, outside any `.deep-qa` folder, that stays until `remove_private_dir` removes it: for a credential that outlives one command (a Telegram session
    that `tg_accounts.py` makes and `tg_user.py` reads, removed at `tg_accounts.py down`). `private_dir` is the same folder with a scope."""
    if _SUFFIX_RE.fullmatch(prefix) is None:
        raise ValueError("a prefix holds letters, digits, '.', '_' and '-' only")
    folder = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        os.chmod(str(folder), 0o700)
        if _inside_state(folder):
            raise ValueError("the temporary folder is inside a .deep-qa folder: set TMPDIR elsewhere")
    except BaseException:
        shutil.rmtree(str(folder), ignore_errors=True)
        raise
    return folder


def remove_private_dir(folder: Path) -> bool:
    """Remove a folder `make_private_dir` made, with everything in it, and say whether it is gone. A link is removed as a link, never followed; a missing folder is gone."""
    folder = Path(folder)
    try:
        if os.path.islink(str(folder)):
            os.unlink(str(folder))
        else:
            shutil.rmtree(str(folder))
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        os.lstat(str(folder))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):                   # a name that cannot be checked is not confirmed removed (this module is standard-library only: it does not use `importkit`)
        return False
    return False


@contextlib.contextmanager
def private_dir() -> Iterator[Path]:
    """A new folder, mode 0700, outside any `.deep-qa` folder; deleted with everything in it when the block ends."""
    folder = make_private_dir()
    try:
        yield folder
    finally:
        shutil.rmtree(str(folder), ignore_errors=True)


@contextlib.contextmanager
def private_file(content: bytes, *, suffix: str = "") -> Iterator[Path]:
    """A new file holding `content`, mode 0600, in its own 0700 folder; both are deleted when the block ends."""
    if not isinstance(content, (bytes, bytearray)):
        raise ValueError("the content is bytes")
    if _SUFFIX_RE.fullmatch(suffix) is None:
        raise ValueError("a suffix holds letters, digits, '.', '_' and '-' only")
    with private_dir() as folder:
        path = folder / ("secret" + suffix)
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(bytes(content))
        finally:
            if fd >= 0:
                os.close(fd)
        yield path
