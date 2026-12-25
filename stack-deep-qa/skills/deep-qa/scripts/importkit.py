"""The base that every importer shares: reading a tool's files, one-line masked text, signatures, candidate ids, and the shape of a run.

The importers of the plugin (`api_results`, `pw_results`, `static_import`, `dast_import`, `mobile_results` and, from plan 5, `mcp_results`, `mcp_lint`, `cli_results`,
`tg_results`) read what a tool left in a run's folder and write `candidates/<surface>-<name>.json`. They are read-only importers: they start no process and open no
socket, so this module and `termtext` start none either; the only write is `write_candidates`, inside the run folder.

- `Skip` is the exception for a file that is not read. `read_plain(path, limit, base=..., truncate=...)` reads a regular file that is not a link (and below `base` with no
  link on the way); `read_json(path, base=...)` reads bounded JSON from one.
- `clip(text, limit)` is one masked line (escape sequences and invisible characters cut by `termtext.visible`, secret values and credential shapes masked);
  `signature(text)` is the stable signature of a failure; `sha16(*parts)` the 16 hex digits of the sha256 of the parts joined by `|`.
- `candidate(surface, prefix, screen, oracle, signature, **fields)` is a candidate whose id is the prefix and 8 hex digits of `sha16(surface|screen|oracle|signature)`.
- `mask_parsed(value, scope)` masks a PARSED tree: every string leaf (and key) goes through `termtext.clean` first and is then masked in the form a reader sees AND
  in the forms a markup or terminal layer could have hidden it in (entities, zero-width characters). Results are masked on the parsed form, never on bytes (CARRY5 C1).
- `write_candidates(run_dir, surface, name, payload)` writes `candidates/<surface>-<name>.json`; `finish(payload)` prints the summary and returns the exit code (5
  when no result could be read: a run that left no report is not a pass).
- `settle(run_dir, out, result, replace=...)` is what every `candidates` command does before it writes: it merges the fresh candidates with the file that is already at `out`
  by candidate id (a fresh one replaces the same id, one only in the old file is kept; `replace` writes only the fresh ones), drops every id that another file of the run's
  `candidates/` holds (`findings.find_candidate` refuses an id that two files carry), and returns the three counts the summary prints. `settle_notes(stats, out)` is the text for stderr.

Standard library only.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import hashlib
import html
import json
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from common import confine_out, loads_bounded, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import secrets_scrub  # noqa: E402
import termtext  # noqa: E402

TEXT_CHARS = 300
SIGNATURE_CHARS = 200
JSON_BYTES = 8 * 1024 ** 2
JSON_DEPTH = 32
MAX_TREE_NODES = 200000
MAX_TREE_DEPTH = 64
_SPACE = re.compile(r"\s+")
_NUMBER = re.compile(r"(?<![A-Za-z_\d])\d+(?:\.\d+)?")
_HEX = re.compile(r"\b(?:0x[0-9a-f]+|(?=[0-9a-f]*\d)[0-9a-f]{8,})\b", re.I)
_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


class Skip(Exception):
    """A file that is not read."""


# ---------------------------------------------------------------- reading files that a tool wrote

def _chain_plain(base: Optional[Path], path: Path) -> None:
    """`Skip` when a folder between `base` and `path` is a link: a folder that leads out of the run is never read from."""
    if base is None:
        return
    try:
        parts = path.relative_to(base).parts[:-1]
    except ValueError:
        raise Skip("outside the folder") from None
    here = base
    for part in parts:
        here = here / part
        try:
            if stat.S_ISLNK(os.lstat(str(here)).st_mode):
                raise Skip("a link on the way")
        except OSError:
            raise Skip("cannot be read") from None


def present(path: Path) -> bool:
    """Whether something (a link, a broken one included) stands at `path`, asked with `lstat`. Only FileNotFoundError means absent. Any other error (a folder that cannot be searched,
    a name that is too long, a link loop, a parent that is a file) is `Skip`: `os.path.lexists` reads every one of them as "not there", and a result folder that cannot be searched would
    then read as one that holds no results, a clean run. A caller that gets `Skip` marks the run incomplete."""
    try:
        os.lstat(str(path))
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        raise Skip("cannot be checked (%s)" % (getattr(exc, "strerror", None) or type(exc).__name__)) from None
    return True


def is_present(path: Path) -> bool:
    """`present(path)` as a plain bool, for a path whose caller can never stop: a delete, a sweep, a forget and the timer that watches a machine (`lease.py`). A path that cannot be checked (`Skip`)
    reads as absent there, as `os.path.lexists` did, because an exception in the middle of a deletion would leave a paid machine running; the other callers use `present`, whose `Skip` marks the
    run incomplete."""
    try:
        return present(path)
    except Skip:
        return False


def read_plain(path: Path, limit: int, *, base: Optional[Path] = None, truncate: bool = False) -> bytes:
    """The bytes of a regular file that is not a link (and below `base` with no link on the way): at most `limit` of them (`Skip` for a bigger file, unless
    `truncate` is set: then its first `limit`)."""
    path = Path(path)
    _chain_plain(Path(base) if base is not None else None, path)
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise Skip("cannot be opened as a plain file") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_size > limit and not truncate):
            raise Skip("not a plain file within the limit")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(limit)
    finally:
        if fd >= 0:
            os.close(fd)


def read_json(path: Path, *, base: Optional[Path] = None) -> object:
    """The parsed JSON of a plain file of at most `JSON_BYTES` bytes nested at most `JSON_DEPTH` deep; `Skip` for anything else. Invalid UTF-8 is read with replacement."""
    try:
        return loads_bounded(read_plain(path, JSON_BYTES, base=base).decode("utf-8", "replace"), JSON_DEPTH)
    except (ValueError, RecursionError):
        raise Skip("not JSON within the limits") from None


# ---------------------------------------------------------------- the Inspector's envelope

ENVELOPE_KEYS = frozenset(("result", "jsonrpc", "id", "appInfo", "schemaFindings"))      # what the Inspector's own envelope may carry next to `result` (TOOLS5 3.2: `{result, appInfo?, schemaFindings?}`)


def unwrap(value: Any) -> Any:
    """The `result` of the Inspector's envelope, when `result` stands alone with the keys of that envelope (`jsonrpc`, `id`, `appInfo`, `schemaFindings`); every other value as it is. An object
    that holds `result` next to any other key is not that envelope: `{"result": {"tools": []}, "nextCursor": "x"}` is a reply that is not what was asked for, and reading its inner list as the whole
    answer would call a half-read server empty. Kept whole, it has no list key, so a list method reports it as an incomplete failure. The `result` itself may be anything (`null`, a list, a
    text): the caller checks that what it got is the object it needs. The one definition, kept here in the core so that the importers of every surface and the app model share it."""
    if isinstance(value, dict) and "result" in value and set(value) <= ENVELOPE_KEYS:
        return value["result"]
    return value


# ---------------------------------------------------------------- text, signatures and ids

def clip(text: object, limit: int = TEXT_CHARS, *, values: bool = True) -> str:
    """One masked line of at most `limit` characters. The text is cut to what a reader sees first (`termtext.visible`), then secret values are masked on it
    (`values`, before the white space is collapsed: a value may hold a space), then credential shapes. `None` is empty."""
    shown = termtext.visible("" if text is None else text)
    if values:
        shown = secrets_scrub.scrub_values(shown)
    return secrets_scrub.scrub(_SPACE.sub(" ", shown).strip())[:limit]


def signature(text: str) -> str:
    """A stable signature of a failure: the first non-empty line of `text`, escape sequences and invisible characters cut, numbers and long hex ids written as N,
    white space collapsed, masked and cut to `SIGNATURE_CHARS`."""
    for line in secrets_scrub.scrub_values(termtext.visible(text)).split("\n"):
        if line.strip():
            line = _HEX.sub("N", _SPACE.sub(" ", line.strip()))
            return secrets_scrub.scrub(_NUMBER.sub("N", line))[:SIGNATURE_CHARS]
    return "empty"


def sha16(*parts: str) -> str:
    """The first 16 hex digits of the sha256 of the parts joined by `|`."""
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def candidate(surface: str, prefix: str, screen: str, oracle: str, signature: str, **fields: Any) -> Dict[str, Any]:
    """A candidate: `id` is `prefix` (`MCP-`, `CLI-`, `TG-`, ...) and 8 hex digits of `sha16(surface|screen|oracle|signature)`; `surface`, `route` (the screen),
    `oracle` and `signature` are set from the arguments and `fields` adds the rest. ValueError for a prefix that is not one of `findings.CANDIDATE_PREFIXES`."""
    if prefix not in tuple(p + "-" for p in findings.CANDIDATE_PREFIXES):
        raise ValueError("a candidate id prefix is one of %s" % ", ".join(p + "-" for p in findings.CANDIDATE_PREFIXES))
    made: Dict[str, Any] = {"id": prefix + sha16(surface, screen, oracle, signature)[:8], "surface": surface, "route": screen, "oracle": oracle, "signature": signature}
    made.update(fields)
    return made


# ---------------------------------------------------------------- masking a parsed tree

_CHARREF = re.compile(r"&#(?:[xX]([0-9a-fA-F]{1,8})|([0-9]{1,10}))(;?)")
MASK_ROUNDS = 8                 # a string is masked again while one of its views still holds a secret: at most this many times (each round removes at least one place)
DECODE_ROUNDS = 3               # `P&amp;amp;ss`: entity decoding is tried this many times in a row


def _numeric(found: "re.Match[str]") -> str:
    """One numeric character reference as a markup or XML reader reads it: the character of that number, exactly. (`html.unescape` maps `&#x9b;` to U+203A, the way a browser
    reads the Windows code page; an XML reader makes the control U+009B, which a terminal reads as a CSI: both readers exist, so this one is tried too.)"""
    code = int(found.group(1), 16) if found.group(1) is not None else int(found.group(2))
    if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF:
        return chr(code)
    return found.group(0)


def _unescape(text: str) -> str:
    return html.unescape(_CHARREF.sub(_numeric, text))


def _decodings(text: str):
    """The text, then its markup-entity decodings, up to `DECODE_ROUNDS` rounds (`P&amp;amp;ss`). A decoding is NOT cut: it can hold a character that only the decoding made."""
    yield text
    shown = text
    for _ in range(DECODE_ROUNDS):
        decoded = _unescape(shown)
        if decoded == shown:
            return
        shown = decoded
        yield shown


def _struck(text: str) -> str:
    """`text` with every control and format character removed one by one, with no escape sequence read: `termtext.visible` lets a C1 `CSI` take the next characters as its own
    parameters (`P&ss"w<CSI>-demo-7` reads as `P&ss"wemo-7`), which a terminal does too, but a value that such a character was merely INSERTED into re-forms here."""
    return "".join(c for c in text if c in "\n\r\t" or not (termtext.is_hidden(c) or unicodedata.category(c) in ("Cc", "Cf")))


def _views(text: str):
    """Every form of one string that a layer between the target and the importer could have hidden a secret in: each decoding of `_decodings`, and each of them as a reader sees
    it (`termtext.visible`: every hidden character and escape sequence removed, so a value that a zero-width character or an escape sequence splits re-forms), and with each
    control or format character struck out alone (`_struck`). A decoding is cut AFTER it is decoded, so a character that only the decoding made (`&#8203;`, `&#xe0041;`,
    `&#x9b;`, `&#27;[31m`) is removed too."""
    for decoding in _decodings(text):
        yield decoding
        for shown in (termtext.visible(decoding), _struck(decoding)):
            if shown != decoding:
                yield shown


def _mask_once(text: str, scope: Optional[Path]) -> Optional[str]:
    """The text with the secrets of the FIRST of its views that holds one masked (not yet cleaned: a hidden character of another place stays a character, so that a secret it
    splits there is still found in the next round), or None when no view holds a secret. The first view is the text itself, so a text with no entity keeps what `clean` shows
    at the end; a secret that only a cut or decoded view holds is masked in that view."""
    for view in _views(text):
        masked = secrets_scrub.scrub_values(view, scope)
        if masked != view:
            return masked
    return None


def _mask_string(text: str, scope: Optional[Path]) -> str:
    """One string of a parsed tree, cleaned and masked: every view that holds a secret is masked, one after the other, to a bounded fixed point (a secret that stands both plain and
    entity-encoded in one string is masked in both places), and the result is cleaned (`termtext.clean`: what was hidden is shown as a token) and masked by shape. A string that
    still holds a secret after `MASK_ROUNDS` rounds is dropped (`***`). The result is a fixed point of this function: a second pass changes nothing."""
    current = text
    for _ in range(MASK_ROUNDS):
        masked = _mask_once(current, scope)
        if masked is None:
            break
        current = masked
    else:
        if _mask_once(current, scope) is not None:
            return "***"
    shown = secrets_scrub.scrub(termtext.clean(current).text, scope)
    return "***" if _mask_once(shown, scope) is not None else shown


def mask_string(text: str, scope: Optional[Path] = None) -> str:
    """One string that is NOT part of a parsed tree (a stderr, an excerpt of output that did not parse), cleaned and masked exactly as `mask_parsed` masks each of its strings: every view that
    holds a secret value (entity-decoded, with hidden characters cut), to a bounded fixed point, then `termtext.clean` and the shape pass."""
    return _mask_string(text if isinstance(text, str) else str(text), scope)


def mask_parsed(value: Any, scope: Optional[Path] = None) -> Any:
    """A copy of a parsed JSON tree with every string (keys included) cleaned (`termtext.clean`) and masked. `scope` is the project root whose secret values apply
    (default: the project of the enclosing `secrets_scrub.active` block). A tree deeper than `MAX_TREE_DEPTH` or with more than `MAX_TREE_NODES` nodes is refused
    (ValueError)."""
    budget = [MAX_TREE_NODES]

    def walk(item: Any, depth: int) -> Any:
        budget[0] -= 1
        if budget[0] < 0 or depth > MAX_TREE_DEPTH:
            raise ValueError("a parsed tree that is too large or too deep is not masked")
        if isinstance(item, str):
            return _mask_string(item, scope)
        if isinstance(item, list):
            return [walk(x, depth + 1) for x in item]
        if isinstance(item, dict):
            made: Dict[Any, Any] = {}
            for key, child in item.items():
                name = _mask_string(key, scope) if isinstance(key, str) else key
                while name in made:
                    name = "%s~" % name
                made[name] = walk(child, depth + 1)
            return made
        return item

    return walk(value, 0)


# ---------------------------------------------------------------- writing the result

def write_candidates(run_dir: Path, surface: str, name: str, payload: object) -> Path:
    """Write `payload` as `<run>/candidates/<surface>-<name>.json` (the name reduced to letters, digits and `._-`), atomically, and return the path.
    ValueError for a surface that is not a plain word or a path that is not a plain file inside the run's `candidates/`."""
    if not isinstance(surface, str) or re.fullmatch(r"[a-z][a-z0-9-]{0,30}", surface) is None:
        raise ValueError("a surface is a short lowercase word")
    safe = _NAME_UNSAFE.sub("_", name)[:80].strip(".") or "result"
    folder = Path(run_dir) / "candidates"
    out = confine_out(Path(run_dir), str(folder / ("%s-%s.json" % (surface, safe))))
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, payload)
    return out


def listed_elsewhere(run_dir: Path, out: Path) -> Dict[str, str]:
    """`{candidate id: file name}` for every regular `*.json` of `<run>/candidates/` except `out`: `findings.find_candidate` reads all of them and refuses an id that two carry.
    A file that cannot be read as bounded JSON is left out (find_candidate names it itself when it looks the id up). A file outside `candidates/` (`--out` in `verify/`) is not
    one `find_candidate` reads: nothing is held against it."""
    held: Dict[str, str] = {}
    folder = Path(run_dir) / "candidates"
    if os.path.realpath(str(Path(out).parent)) != os.path.realpath(str(folder)):
        return held
    try:
        names = sorted(entry.name for entry in os.scandir(str(folder)) if entry.name.endswith(".json"))
    except OSError:
        return held
    for name in names:
        other = folder / name
        if os.path.realpath(str(other)) == os.path.realpath(str(out)):
            continue
        try:
            document = read_json(other)
        except Skip:
            continue
        items = document.get("candidates") if isinstance(document, dict) else None
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                held.setdefault(item["id"], name)
    return held


def settle(run_dir: Path, out: Path, result: Dict[str, Any], *, replace: bool = False) -> Dict[str, Any]:
    """Settle `result["candidates"]` against the files of the run before they are written to `out`, and return the counts the summary prints:
    `already_listed` (fresh candidates dropped because another file of `candidates/` holds the id; `files` names those files), `kept_from_earlier` (candidates only in the
    old file at `out`, kept), `replaced` (fresh candidates whose id the old file held) and `dropped_from_earlier` (candidates of the old file dropped because another file of
    `candidates/` holds their id; `dropped_files` names those files). An id the old file carries twice counts once, the first entry wins. Without `replace` the old file's other
    candidates stay in the list after the fresh ones; with it they are not read (the old overwrite). ValueError when the old file cannot be read (`replace` overwrites it)."""
    fresh = [c for c in result.get("candidates") or [] if isinstance(c, dict)]
    held = listed_elsewhere(run_dir, out)
    kept = [c for c in fresh if c.get("id") not in held]
    stats: Dict[str, Any] = {"already_listed": len(fresh) - len(kept), "kept_from_earlier": 0, "replaced": 0,
                             "files": sorted({held[c["id"]] for c in fresh if c.get("id") in held})}
    old: List[Dict[str, Any]] = []
    if not replace:
        try:
            there = present(out)
            earlier = read_json(out) if there else None
        except Skip as exc:
            raise ValueError("%s cannot be merged with (%s): --replace writes the fresh candidates over it" % (Path(out).name, exc)) from None
        items = earlier.get("candidates") if isinstance(earlier, dict) else None
        old = [c for c in items if isinstance(c, dict) and isinstance(c.get("id"), str)] if isinstance(items, list) else []
        first: Dict[str, Dict[str, Any]] = {}
        for c in old:
            first.setdefault(c["id"], c)                                                  # an id the old file carries twice is one candidate: the first entry wins
        old = list(first.values())
    fresh_ids = {c.get("id") for c in kept}
    stats["replaced"] = sum(1 for c in old if c["id"] in fresh_ids)
    survivors = [c for c in old if c["id"] not in fresh_ids and c["id"] not in held]
    stats["kept_from_earlier"] = len(survivors)
    stats["dropped_from_earlier"] = sum(1 for c in old if c["id"] in held)
    stats["dropped_files"] = sorted({held[c["id"]] for c in old if c["id"] in held})
    result["candidates"] = kept + survivors
    return stats


def settle_notes(stats: Dict[str, Any], out: Path) -> List[str]:
    """The lines for stderr about a `settle`: what was kept from an earlier file and which files already list the dropped ids."""
    notes: List[str] = []
    if stats.get("kept_from_earlier"):
        notes.append("%d candidate(s) of an earlier run stay in %s (%d replaced by a fresh one); --replace writes only the fresh ones"
                     % (stats["kept_from_earlier"], Path(out).name, stats.get("replaced", 0)))
    if stats.get("dropped_from_earlier"):
        notes.append("%d candidate(s) of an earlier run are dropped from %s: candidates/%s already list(s) the same id"
                     % (stats["dropped_from_earlier"], Path(out).name, ", candidates/".join(stats.get("dropped_files") or ["another file"])))
    if stats.get("already_listed"):
        notes.append("%d candidate(s) are not written: candidates/%s already list(s) the same id%s; keep a copy of a candidates file outside candidates/"
                     % (stats["already_listed"], ", candidates/".join(stats.get("files") or ["another file"]), "" if len(stats.get("files") or []) < 2 else "s"))
    return notes


def finish(payload: Dict[str, Any], *, hint: str = "run the tool first") -> int:
    """Print `payload` (the summary of an import) as one JSON line and return the exit code: 0, or 5 when `payload["files"]` is 0 (no result of the run could be
    read: a run that left no report is not a pass)."""
    sys.stdout.write(json.dumps(payload) + "\n")
    if not payload.get("files"):
        sys.stderr.write("no result of the run could be read: %s; a run that left no report is not a pass\n" % hint)
        return 5
    return 0
