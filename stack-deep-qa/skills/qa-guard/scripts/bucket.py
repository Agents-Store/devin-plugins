"""An on-disk token bucket, one file per key, shared by every process that works on a target.

State lives in `<state_dir>/<key>.json` as `tokens`, `updated` and `blocked_until` and is only
read or written under `locking.locked`, so parallel subagents never double-spend a token. The folder is
`state_dir(root, run_id)`, `.deep-qa/cache/buckets/<run>/`: guarded state like the ownership cache (the hook
asks before the agent writes there), since an emptied or backdated bucket would lift the rate limit. A
server's `Retry-After` or a Telegram flood wait is recorded with `backoff`; after the block the
bucket is empty and refills at the normal rate. A missing state file starts full; one that is
unreadable, oversized or malformed restarts empty (fail closed) and is overwritten.
"""
from __future__ import annotations

import email.utils
import json
import math
import os
import re
import tempfile
import time
from datetime import timezone
from pathlib import Path
from typing import Callable, Dict, Optional

from locking import locked
from paths import ID_RE, RUN_ID_RE, cache_dir

MAX_STATE_BYTES = 4096
_EPSILON = 1e-9
_DIGITS_RE = re.compile(r"-?[0-9]+(\.[0-9]+)?", re.ASCII)
_FLOOD_RE = re.compile(r"FLOOD_WAIT_([0-9]+)|wait of ([0-9]+) seconds|retry after ([0-9]+)", re.IGNORECASE | re.ASCII)
_MAX_FLOOD_S = 10 ** 9
_BAD = object()


class RateLimitTimeout(RuntimeError):
    """The wait for a token would be longer than the caller is willing to wait."""


def state_dir(root: Path, run_id: str) -> Path:
    """`<root>/.deep-qa/cache/buckets/<run id>`, the folder of one run's buckets; ValueError unless `run_id` is exactly a run id."""
    if not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return cache_dir(Path(root)) / "buckets" / run_id


def _check_key(key: str) -> None:
    if not isinstance(key, str) or ID_RE.fullmatch(key) is None:
        raise ValueError("invalid bucket key")


def _is_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:                  # an integer too large for a float
        return False


def _path(state_dir: Path, key: str) -> Path:
    _check_key(key)
    return Path(state_dir) / (key + ".json")


def _read(path: Path) -> object:
    """None when the file is missing, `_BAD` when unusable, else the state dict."""
    try:
        with open(str(path), "rb") as fh:
            raw = fh.read(MAX_STATE_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError:
        return _BAD
    if len(raw) > MAX_STATE_BYTES:
        return _BAD
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):   # includes UnicodeDecodeError
        return _BAD
    if not isinstance(data, dict):
        return _BAD
    state: Dict[str, float] = {}
    for name in ("tokens", "updated", "blocked_until"):
        if not _is_number(data.get(name)):
            return _BAD
        state[name] = float(data[name])
    return state


def _write(path: Path, state: Dict[str, float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, sort_keys=True, allow_nan=False)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def take(state_dir: Path, key: str, rps: float, burst: int, *, clock: Callable[[], float] = time.time,
         sleep: Callable[[float], None] = time.sleep, max_wait_s: float = 300.0) -> float:
    """Spend one token of bucket `key`, waiting for it; returns the seconds waited.

    Raises `RateLimitTimeout`, before sleeping, when the total wait would exceed `max_wait_s`.
    """
    path = _path(state_dir, key)
    if not _is_number(rps) or rps <= 0:
        raise ValueError("rps must be a positive number")
    if not isinstance(burst, int) or isinstance(burst, bool) or burst < 1:
        raise ValueError("burst must be an integer of at least 1")
    waited = 0.0
    while True:
        with locked(path):
            now = clock()
            found = _read(path)
            if found is None or found is _BAD:
                # first use starts full; unusable state restarts empty. Persist it now, so a
                # wait below counts from this moment and not from the next read of the bad file.
                state = {"tokens": float(burst) if found is None else 0.0, "updated": now, "blocked_until": 0.0}
                _write(path, state)
            else:
                state = found  # type: ignore[assignment]
            tokens = max(0.0, min(float(burst), state["tokens"]))
            blocked = state["blocked_until"]
            start = max(min(state["updated"], now), blocked)
            ready = start + max(0.0, 1.0 - tokens) / rps
            if now + _EPSILON >= ready:
                tokens = min(float(burst), tokens + max(0.0, now - start) * rps)
                _write(path, {"tokens": max(0.0, tokens - 1.0), "updated": now, "blocked_until": blocked})
                return waited
            wait = ready - now
        if waited + wait > max_wait_s:
            raise RateLimitTimeout("the wait for bucket %s would be %.1fs, over the %.1fs limit"
                                   % (key, waited + wait, max_wait_s))
        sleep(wait)
        waited += wait


def backoff(state_dir: Path, key: str, seconds: float, *, clock: Callable[[], float] = time.time) -> float:
    """Block bucket `key` for `seconds` (negative counts as 0); returns the blocked-until timestamp.

    An existing, later block is kept: a backoff never shortens one. The bucket is emptied.
    """
    path = _path(state_dir, key)
    if not _is_number(seconds):
        raise ValueError("seconds must be a finite number")
    with locked(path):
        now = clock()
        until = now + max(0.0, float(seconds))
        found = _read(path)
        if found is not None and found is not _BAD:
            until = max(until, found["blocked_until"])  # type: ignore[index]
        _write(path, {"tokens": 0.0, "updated": now, "blocked_until": until})
        return until


def parse_retry_after(value: str, *, now: float) -> float:
    """Seconds to wait from a `Retry-After` header: delta-seconds or an HTTP date; ValueError otherwise."""
    text = value.strip() if isinstance(value, str) else ""
    if _DIGITS_RE.fullmatch(text):
        seconds = float(text)
    else:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):    # an older Python raises TypeError on garbage
            raise ValueError("not a Retry-After value")
        if when is None:
            raise ValueError("not a Retry-After value")
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = when.timestamp() - now
    if not math.isfinite(seconds):
        raise ValueError("not a Retry-After value")
    return max(0.0, seconds)


def parse_flood_wait(text: str) -> Optional[float]:
    """Seconds named by a flood-wait message (`FLOOD_WAIT_37`, `wait of 420 seconds`, `retry after 15`)."""
    match = _FLOOD_RE.search(text) if isinstance(text, str) else None
    if match is None:
        return None
    digits = next(g for g in match.groups() if g is not None)
    return float(int(digits)) if len(digits) <= 12 else float(_MAX_FLOOD_S)
