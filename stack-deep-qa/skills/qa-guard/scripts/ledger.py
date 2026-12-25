"""Append-only, hash-chained ledger of guarded actions and human approvals.

One JSON object per line. Each entry carries `seq`, `ts`, `event`, the caller's fields,
`prev` (the previous entry's hash, `GENESIS` for the first) and `hash`, the SHA-256 of
`prev + "\\n" + canonical(entry without "hash")`. Editing or removing an entry in the middle
breaks the chain at that point. Cutting entries off the end cannot be seen from the file alone.
Appends, `read` and `verify` take the same file lock, so parallel writers produce one chain and a reader
never sees an entry that is half written. The lock is not re-entrant: a caller that already holds it
(`with locked(path)`) uses `read_unlocked` and `verify_unlocked`.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional

from locking import locked

GENESIS = "0" * 64
CHAIN_KEYS = ("seq", "ts", "event", "prev", "hash")


def canonical(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def entry_hash(prev: str, entry: Mapping[str, object]) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256((prev + "\n" + canonical(body)).encode("utf-8")).hexdigest()


def _loads(raw: bytes) -> object:
    """Parse one line; ValueError for anything that is not JSON (deep nesting included)."""
    try:
        return json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError("line does not parse") from None


def _is_seq(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _last_line(f, size: int) -> bytes:
    """The last line of a non-empty file that ends with a newline, without that newline."""
    pos = size
    buf = b""
    while pos > 0:
        step = min(8192, pos)
        pos -= step
        f.seek(pos)
        buf = f.read(step) + buf
        body = buf[:-1]
        idx = body.rfind(b"\n")
        if idx != -1 or pos == 0:
            return body[idx + 1:]
    return b""


def _tail(f) -> "tuple[int, str]":
    """`(seq, hash)` of the last entry; ValueError when the file cannot be extended safely."""
    size = f.seek(0, os.SEEK_END)
    if size == 0:
        return 0, GENESIS
    f.seek(size - 1)
    if f.read(1) != b"\n":
        raise ValueError("ledger ends with an incomplete line; not appending")
    try:
        last = _loads(_last_line(f, size))
    except ValueError:
        raise ValueError("ledger's last line does not parse; not appending") from None
    if not isinstance(last, dict) or not _is_seq(last.get("seq")) or not isinstance(last.get("hash"), str):
        raise ValueError("ledger's last line is not a ledger entry; not appending")
    return last["seq"], last["hash"]


def append(path: Path, event: str, fields: Mapping[str, object], *,
           clock: Callable[[], float] = time.time) -> dict:
    """Add one entry to the chain and return it."""
    if not isinstance(event, str) or not event:
        raise ValueError("event must be a non-empty string")
    clash = [k for k in CHAIN_KEYS if k in fields]
    if clash:
        raise ValueError("fields may not set chain keys: %s" % ", ".join(clash))
    path = Path(path)
    with locked(path):
        with open(str(path), "a+b") as f:
            seq, prev = _tail(f)
            entry: Dict[str, object] = {
                "seq": seq + 1,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock())),
                "event": event,
            }
            entry.update(fields)
            entry["prev"] = prev
            entry["hash"] = entry_hash(prev, entry)
            f.write((canonical(entry) + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
    return entry


def _lines(data: bytes) -> List[bytes]:
    """Split on newline bytes only (not on other Unicode line separators)."""
    parts = data.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()
    return parts


def read_unlocked(path: Path) -> List[dict]:
    """`read` for a caller that already holds the ledger's lock."""
    path = Path(path)
    if not path.exists():
        return []
    entries: List[dict] = []
    for number, raw in enumerate(_lines(path.read_bytes()), 1):
        try:
            obj = _loads(raw)
        except ValueError:
            raise ValueError("ledger line %d does not parse" % number) from None
        if not isinstance(obj, dict):
            raise ValueError("ledger line %d is not an object" % number)
        entries.append(obj)
    return entries


def read(path: Path) -> List[dict]:
    """All entries in order, under the ledger's lock; ValueError names the first line that is not a JSON object."""
    path = Path(path)
    if not path.exists():                     # nothing to lock, and a read creates no file
        return []
    with locked(path):
        return read_unlocked(path)


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    entries: int
    bad_seq: Optional[int]
    message: str


def verify_unlocked(path: Path) -> VerifyResult:
    """`verify` for a caller that already holds the ledger's lock."""
    path = Path(path)
    if not path.exists():
        return VerifyResult(True, 0, None, "no ledger")
    data = path.read_bytes()
    lines = _lines(data)
    complete = data == b"" or data.endswith(b"\n")
    prev_seq, prev_hash = 0, GENESIS
    for number, raw in enumerate(lines, 1):
        def bad(seq: object, why: str) -> VerifyResult:
            at = seq if _is_seq(seq) else number
            return VerifyResult(False, number - 1, at, "entry %s: %s" % (at, why))

        if number == len(lines) and not complete:
            return bad(None, "incomplete last line")
        try:
            entry = _loads(raw)
        except ValueError:
            return bad(None, "line does not parse")
        if not isinstance(entry, dict):
            return bad(None, "line is not an object")
        seq = entry.get("seq")
        if not _is_seq(seq) or seq != prev_seq + 1:
            return bad(seq, "seq is not %d" % (prev_seq + 1))
        if entry.get("prev") != prev_hash:
            return bad(seq, "prev does not match the previous hash")
        if entry.get("hash") != entry_hash(prev_hash, entry):
            return bad(seq, "hash does not match the content")
        prev_seq, prev_hash = seq, entry["hash"]
    return VerifyResult(True, len(lines), None, "chain intact")


def verify(path: Path) -> VerifyResult:
    """Walk the chain under the ledger's lock; the first broken entry decides the result."""
    path = Path(path)
    if not path.exists():
        return VerifyResult(True, 0, None, "no ledger")
    with locked(path):
        return verify_unlocked(path)
