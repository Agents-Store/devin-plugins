"""The human's confirmation of a scope, one file per run and scope hash in `.deep-qa/approvals/`.

A `scope.yml` can arrive committed in a cloned repository, so the human reads the scope as text
and confirms it once per run before any action above `observe`. The confirmation is bound to the
run and to the scope's sha256: edit `scope.yml` or start another run and it no longer applies. The
file is `confirm-<run id>-<first 16 hex of the sha256>.json`. Only a file that `is_confirmed`
accepts counts; a planted or stale file is replaced by the human's real confirmation.
"""
from __future__ import annotations

import calendar
import json
import time
from pathlib import Path
from typing import Callable, Optional

from approvals import FUTURE_SKEW_S, MAX_FILE_BYTES, SHA256_RE, TIME_RE, epoch, publish_text
from paths import RUN_ID_RE

KIND = "scope-confirmation"


def _file(approvals_dir: Path, run_id: str, scope_sha256: str) -> Path:
    return Path(approvals_dir) / ("confirm-%s-%s.json" % (run_id, scope_sha256[:16]))


def _well_formed(run_id: object, scope_sha256: object) -> bool:
    return (isinstance(run_id, str) and RUN_ID_RE.fullmatch(run_id) is not None
            and isinstance(scope_sha256, str) and SHA256_RE.fullmatch(scope_sha256) is not None)


def _run_started(run_id: str) -> int:
    """The UTC second a run id was generated at."""
    return calendar.timegm(time.strptime(run_id[:15], "%Y%m%d-%H%M%S"))


def _fmt(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def is_confirmed(approvals_dir: Path, *, run_id: str, scope_sha256: str,
                 clock: Callable[[], float] = time.time) -> bool:
    """Whether the human confirmed exactly this scope for exactly this run.

    The named file must be a plain file of at most 64 KiB whose JSON holds the right `kind`, `run_id` and
    full `scope_sha256`, and a `confirmed_at` that is neither before the run began nor more than 300 s ahead
    of now. Anything else, including a file that cannot be read, is not a confirmation."""
    if not _well_formed(run_id, scope_sha256):
        return False
    path = _file(approvals_dir, run_id, scope_sha256)
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
            return False
        obj = json.loads(path.read_bytes().decode("utf-8"))
        if (not isinstance(obj, dict) or obj.get("kind") != KIND or obj.get("run_id") != run_id
                or obj.get("scope_sha256") != scope_sha256):
            return False
        stamp = obj.get("confirmed_at")
        answer = obj.get("answer")
        if not isinstance(stamp, str) or TIME_RE.fullmatch(stamp) is None:
            return False
        if not isinstance(answer, str) or answer.strip() == "":
            return False
        confirmed = epoch(stamp)
    except (OSError, ValueError, RecursionError):
        return False
    return _run_started(run_id) <= confirmed <= clock() + FUTURE_SKEW_S


def confirm(approvals_dir: Path, *, run_id: str, scope_sha256: str, answer: str,
            clock: Callable[[], float] = time.time) -> Path:
    """Record the human's yes for this run and scope; ValueError when a bound field is malformed.

    Returns the path of the confirmation. A file that already counts is kept and returned. A file that does
    not (planted, dated before the run, damaged) is replaced atomically by this one, so it cannot block the
    human's real confirmation."""
    if not _well_formed(run_id, scope_sha256):
        raise ValueError("run id or scope hash is malformed")
    if not isinstance(answer, str) or answer.strip() == "":
        raise ValueError("answer must hold the human's words")
    body = json.dumps({"kind": KIND, "run_id": run_id, "scope_sha256": scope_sha256, "answer": answer,
                       "confirmed_at": _fmt(int(clock()))}, sort_keys=True)
    if len(body.encode("utf-8")) > MAX_FILE_BYTES:
        raise ValueError("answer is too long: the confirmation would not fit in %d bytes" % MAX_FILE_BYTES)
    directory = Path(approvals_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = _file(directory, run_id, scope_sha256)
    if publish_text(directory, target.name, body):
        return target
    if is_confirmed(directory, run_id=run_id, scope_sha256=scope_sha256, clock=clock):
        return target
    publish_text(directory, target.name, body, replace=True)       # the existing file does not count: take its place
    return target
