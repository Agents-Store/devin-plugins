"""Secrets of roles and targets hidden by value wherever text that a tool produced is written.

`masking.mask_text` hides a credential by its shape: a `Bearer` header, a secret-named field, a secret flag. A token that a
target echoes back in a 401 body (`Invalid token: <the token>`) has no such shape, so the writers of tool-derived text also
hide the values themselves. The values come from the guard (`masking.secret_values`): the value behind every `${VAR}` of the
scope's roles and of a target's `ownership.token`, each in its URL-encoded, base64 and JSON-escaped forms. A value shorter than
`masking.MIN_SECRET_LEN` is ignored.

- `values_of(scope, environ)` is the guard's `secret_values`; `values_for(root)` reads `<root>/.deep-qa/scope.yml` and the
  process environment (cached until either changes). Plan 5 (Task 17, CARRY5 C8) adds the Telegram test secrets that no role names: the environment's `TG_TEST_API_HASH` and
  `TG_TEST_BOT_TOKEN`, and what `tg_accounts.py` registers in `<root>/.deep-qa/cache/tg-secrets.json` (`tg_values`): the session files' content, the bot token file's content
  and the test phone numbers of the live runs. The registry holds paths and numbers, never a session; it is cleared at `tg_accounts.py down`.
- Plan 6 (B5) adds the role tokens a login made at run time (`api_cmd.py login`): `run_store_values(root)` reads every `runs/<run>/secrets/role-tokens.env` of the project (a link or an oversized file adds nothing; read again when its size, time or inode changes)
  and `values_for` includes them with their forms, so a token a target echoes is hidden like a role value; the scope's "`${VAR}` is not set" warning is not said for a variable the store holds.
- `scrub(text, root)` is `mask_text` plus `mask_values`; `scrub_values` is the value pass alone (for text whose shape matters, such as
  a Markdown report); `scrub_json` is the value pass over every string of a JSON document. `scrub(text, root, structured=True)` reads the text as output that may be JSON
  (`masking.mask_text_structured`: a line that is JSON stays JSON, a number after a quoted secret-named key is kept, every string inside a secret-named array or object is hidden; used by `remote.py exec` and by nothing else), and `scrub_document(value, root)` is the JSON
  text of a parsed value with each string masked on its own (`masking.mask_json`), for a document that is printed after a scrub.
- The note `the scope names ${NAME} but it is not set` (a role's variable that this process does not have) leaves out the field `token` of a role, which `api_cmd.py login` fills at run time (there is nothing to hide before the login), and is the one warning with a switch: `unset_note(False)` turns it off for a block, and the
  environment variable `DEEP_QA_SCRUB_UNSET_NOTE=0` for a whole process. `remote.py` turns it off for its own process (it holds no role values by design), and `exec` sets the variable on the machine
  unless `--with-secrets` was given.
- Which project's values apply is never guessed. A call with an explicit `root` uses that project (a project with no scope or no
  roles has no values, so `scrub` is `mask_text` alone, as it should be). A call without `root` uses the innermost `active(root)`
  block, so a writer deep in a parser needs no extra argument; with neither, it raises `NoProject` (a `ValueError`: the
  CLIs report it as a usage error) instead of falling back to shape-only masking, so a new writer that forgot the block fails
  its first test instead of looking scrubbed. `active(None)` (a run folder that is not `<root>/.deep-qa/runs/<id>`) keeps the
  values of the enclosing block, and raises when there is none.
- `hide(value)` adds one value (with its forms) to every function below for the length of a block, whatever the project: the key of a container that
  one command started.
- `root_of(run_dir)` is the project of a run folder.
- `scrub_tree(folder, root)` rewrites the raw output of a tool in place: a text file that holds a value is rewritten atomically with
  `***`; a binary file that holds one, or a file too large to scrub, is removed and listed. Nothing a scrub could not clean stays
  behind: a file that can be neither rewritten nor removed is listed as failed and the caller must stop.
- `file_holds_value(path, root)` reads a file in blocks and says whether it holds a value (for files that are copied as they are,
  such as screenshots).
- `production_shaped(value)` says whether a value has the shape of a live credential (`production_shape` names which); `remote.py secrets` refuses to send such a value to a rented
  machine, and `pilot_env.py` refuses one in a pilot's environment. It reads the SHAPE only, never a project's scope: a value that merely looks like a credential is refused too.

Standard library only.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import contextlib
import functools
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Tuple

from common import ROLE_TOKENS_FILE, SECRETS_FOLDER, guard_argv, parse_role_tokens, paths  # noqa: E402  (also puts the guard's scripts on sys.path)
import masking  # noqa: E402
from masking import MASK, MIN_SECRET_LEN, State, mask_text, mask_text_keep_refs, mask_text_structured, mask_values  # noqa: E402,F401
from scope import ScopeError, parse_scope  # noqa: E402

MAX_SCRUB_BYTES = 64 * 1024 * 1024        # a raw file larger than this is removed, never kept unscrubbed
MAX_SCOPE_BYTES = 1024 * 1024
BLOCK = 1 << 20
GUARD_TIMEOUT_S = 60.0
_VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")

_cache: Dict[str, Tuple[str, Tuple[str, ...], Tuple[Optional[str], ...], FrozenSet[str]]] = {}
_stack: List[FrozenSet[str]] = []
_extra: List[FrozenSet[str]] = []         # values `hide` added for the length of one command: a per-run key that no scope names
_warned: set = set()                      # (project, reason) of the warnings already printed: one line per run, not one per call
UNSET_NOTE_ENV = "DEEP_QA_SCRUB_UNSET_NOTE"   # `0`: this process does not print the note about a role's variable that is not set
_unset_note: List[bool] = [True]          # the in-process switch of `unset_note`


# ---------------------------------------------------------------- the values

def values_of(scope: Any, environ: Mapping[str, str]) -> FrozenSet[str]:
    """The secret values of a scope with their forms: the guard's `masking.secret_values`, nothing added here."""
    return masking.secret_values(scope, environ)


@contextlib.contextmanager
def unset_note(on: bool) -> Iterator[None]:
    """For the length of the block the note `the scope names ${NAME} but it is not set` is printed (`on`) or not. It is the only warning that has a switch: a scope that cannot be read or parsed is always said."""
    _unset_note.append(bool(on))
    try:
        yield
    finally:
        _unset_note.pop()


def _unset_note_wanted() -> bool:
    return _unset_note[-1] and os.environ.get(UNSET_NOTE_ENV) != "0"


def _warn_once(key: Tuple[str, str], text: str) -> None:
    if key not in _warned:
        _warned.add(key)
        sys.stderr.write("secrets_scrub: %s\n" % text)


def _unset_names(scope: Any, environ: Mapping[str, str]) -> List[str]:
    """The `${VAR}` names of the roles and ownership tokens of `scope` that `environ` does not set (names only, never values). The field `token` of a role is left out: it is the one `api_cmd.py login` fills at run time (`runs/<run>/secrets/role-tokens.env`), so it
    does not exist before the login and there is nothing to hide; a name in any other field of a role, and an ownership token, is named when it is unset."""
    texts: List[object] = []
    for role in getattr(scope, "roles", None) or ():
        if isinstance(role, Mapping):
            texts += [field for key, field in role.items() if key != "token"]
    for target in getattr(scope, "targets", None) or ():
        texts.append(getattr(getattr(target, "ownership", None), "token", None))
    return sorted({name for text in texts if isinstance(text, str) for name in _VAR_RE.findall(text) if not environ.get(name)})


TG_ENV_SECRETS = ("TG_TEST_API_HASH", "TG_TEST_BOT_TOKEN")      # plan 5, Task 17: the test account's `api_hash` and the test bot's token, by the names they reach a process by
TG_REGISTRY_NAME = "tg-secrets.json"                            # in `.deep-qa/cache/`: what `tg_accounts.py` made (paths of private files, test phone numbers), per run
TG_REGISTRY_SCHEMA = "deep-qa/tg-secrets@1"
TG_REGISTRY_BYTES = 256 * 1024
TG_FILE_BYTES = 16 * 1024                                       # a session string or a token file is read this far
_tg_cache: Dict[str, Tuple[Tuple[Any, ...], FrozenSet[str]]] = {}
_tg_registry_cache: Dict[str, Tuple[Optional[Tuple[int, int]], Tuple[str, ...], Tuple[str, ...]]] = {}


def tg_registry_path(root: Path) -> Path:
    return paths.cache_dir(Path(root)) / TG_REGISTRY_NAME


def _read_small(path: str, limit: int) -> Optional[bytes]:
    """The first `limit` bytes of a regular file that is not a link, None when it cannot be read: a registry entry that names a file that is gone hides nothing."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.read(fd, limit)
    except OSError:
        return None
    finally:
        os.close(fd)


def _tg_registry(root: Path) -> Tuple[Optional[Tuple[int, int]], Tuple[str, ...], Tuple[str, ...]]:
    """`(signature, phones, files)` of the registry: the signature is `(st_mtime_ns, st_size)` or None when there is no usable registry. Parsed again only when the signature changes."""
    registry = tg_registry_path(root)
    try:
        info = os.stat(str(registry))
    except OSError:
        return None, (), ()
    if not stat.S_ISREG(info.st_mode) or info.st_size > TG_REGISTRY_BYTES:
        return None, (), ()
    sig = (info.st_mtime_ns, info.st_size)
    key = os.path.abspath(str(root))
    hit = _tg_registry_cache.get(key)
    if hit is not None and hit[0] == sig:
        return hit
    raw = _read_small(str(registry), TG_REGISTRY_BYTES)
    try:
        document = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (ValueError, UnicodeDecodeError, RecursionError):
        document = None
    runs = document.get("runs") if isinstance(document, dict) and document.get("schema") == TG_REGISTRY_SCHEMA else None
    phones: List[str] = []
    files: List[str] = []
    for entry in (runs.values() if isinstance(runs, dict) else ()):
        if isinstance(entry, dict):
            phones += [p for p in entry.get("phones", ()) if isinstance(p, str)] if isinstance(entry.get("phones"), list) else []
            files += [f for f in entry.get("files", ()) if isinstance(f, str) and os.path.isabs(f)] if isinstance(entry.get("files"), list) else []
    result = (sig, tuple(phones), tuple(files))
    _tg_registry_cache[key] = result
    return result


def tg_values(root: Path, environ: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """The Telegram test secrets of the project, each with its forms (`masking.value_forms`): `TG_TEST_API_HASH` and `TG_TEST_BOT_TOKEN` of `environ` (default: the process environment), the content
    of every private file the registry names (a session string, the token BotFather gave) and every test phone number it lists. A registry that is missing, too large or unreadable adds nothing;
    a value shorter than `MIN_SECRET_LEN` has no forms. Read again when the registry or one of its files changes (`st_mtime_ns` and size)."""
    environ = os.environ if environ is None else environ
    env_texts = tuple(environ[name] for name in TG_ENV_SECRETS if isinstance(environ.get(name), str) and environ[name])
    reg_sig, phones, files = _tg_registry(root)
    if not env_texts and reg_sig is None:
        return frozenset()
    stats: List[Tuple[str, int, int]] = []
    for name in files:
        try:
            info = os.stat(name)
            stats.append((name, info.st_mtime_ns, info.st_size))
        except OSError:
            stats.append((name, 0, 0))
    key = os.path.abspath(str(root))
    sig = (env_texts, reg_sig, tuple(stats))
    hit = _tg_cache.get(key)
    if hit is not None and hit[0] == sig:
        return hit[1]
    texts: List[str] = list(env_texts) + list(phones)
    for name in files:
        data = _read_small(name, TG_FILE_BYTES)
        if data:
            texts.append(data.decode("utf-8", "replace").strip())
    found: set = set()
    for text in texts:
        found |= masking.value_forms(text)
    value = frozenset(found)
    _tg_cache[key] = (sig, value)
    return value


_store_cache: Dict[str, Tuple[Tuple[Any, ...], Dict[str, str]]] = {}
STORE_BYTES = 1024 * 1024


def _run_store_tokens(root: Path) -> Dict[str, str]:
    """`{VAR: token}` over the role-token stores of every run of the project (`runs/<run>/secrets/role-tokens.env`, written by `api_cmd.py login`):
    a variable that two runs hold takes the value of the later run folder. A store that is missing, a link, not a plain file or larger than
    1 MiB adds nothing. Read again when a store's size, time or inode changes (`os.replace` of a new file changes the inode, so a rewrite of
    the same size within the clock's tick is seen)."""
    folder = paths.runs_dir(Path(root))
    sig: List[Tuple[Any, ...]] = []
    files: List[str] = []
    try:
        names = sorted(entry.name for entry in os.scandir(str(folder)) if entry.is_dir(follow_symlinks=False))
    except OSError:
        return {}
    for name in names:
        path = os.path.join(str(folder), name, SECRETS_FOLDER, ROLE_TOKENS_FILE)
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > STORE_BYTES:
            continue
        sig.append((path, info.st_mtime_ns, info.st_size, info.st_ino))
        files.append(path)
    key = os.path.abspath(str(root))
    hit = _store_cache.get(key)
    if hit is not None and hit[0] == tuple(sig):
        return hit[1]
    tokens: Dict[str, str] = {}
    for path in files:
        data = _read_small(path, STORE_BYTES)
        if data:
            tokens.update(parse_role_tokens(data))
    _store_cache[key] = (tuple(sig), tokens)
    return tokens


def run_store_names(root: Path) -> FrozenSet[str]:
    """The variable names the runs' role-token stores hold (names only)."""
    return frozenset(_run_store_tokens(root))


def run_store_values(root: Path) -> FrozenSet[str]:
    """The tokens the runs of the project stored, each with its forms (`masking.value_forms`): a token a login made at run time is hidden like any role value."""
    found: set = set()
    for token in _run_store_tokens(root).values():
        found |= masking.value_forms(token)
    return frozenset(found)


def values_for(root: Path, environ: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """The secret values of the project at `root`: its scope's (`scope_values`), its Telegram test secrets (`tg_values`) and the role tokens its runs stored (`run_store_values`)."""
    return scope_values(root, environ) | tg_values(root, environ) | run_store_values(root)


def scope_values(root: Path, environ: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    """The secret values of the scope of the project at `root`, read from `.deep-qa/scope.yml` and `environ` (default: the
    process environment). Empty when there is no scope, it cannot be read, or no role holds a value. The result is cached per
    project; it is read again when the scope text or the value of a variable it names changes.

    A scope that exists but cannot be read, and a `${VAR}` of a role or an ownership token that is not set, are said once on
    standard error (the name of the variable, never a value): a value that is not known cannot be hidden."""
    environ = os.environ if environ is None else environ
    key = os.path.abspath(str(root))
    try:
        with open(str(paths.scope_file(Path(root))), "rb") as handle:
            raw = handle.read(MAX_SCOPE_BYTES + 1)
    except FileNotFoundError:
        return frozenset()
    except OSError:
        _warn_once((key, "unreadable"), "the scope of the project cannot be read: its secret values are not hidden")
        return frozenset()
    if len(raw) > MAX_SCOPE_BYTES:
        _warn_once((key, "too-large"), "the scope of the project is larger than %d bytes: its secret values are not hidden"
                   % MAX_SCOPE_BYTES)
        return frozenset()
    digest = hashlib.sha256(raw).hexdigest()
    names = tuple(sorted(set(_VAR_RE.findall(raw.decode("utf-8", "replace")))))
    seen = tuple(environ.get(name) for name in names)
    hit = _cache.get(key)
    if hit is not None and hit[0] == digest and hit[1] == names and hit[2] == seen:
        return hit[3]
    try:
        scope = parse_scope(raw.decode("utf-8"), environ)
    except (ScopeError, UnicodeDecodeError, RecursionError):
        _warn_once((key, "unparsable"), "the scope of the project cannot be parsed: its secret values are not hidden")
        return frozenset()
    stored = run_store_names(Path(root))
    unset = [name for name in _unset_names(scope, environ) if name not in stored]       # a token the run's login stored is known
    if unset and _unset_note_wanted():
        _warn_once((key, "unset:" + ",".join(unset)), "the scope names %s but %s not set: %s value is not hidden"
                   % (", ".join("${%s}" % n for n in unset), "it is" if len(unset) == 1 else "they are",
                      "its" if len(unset) == 1 else "their"))
    values = values_of(scope, environ)
    _cache[key] = (digest, names, seen, values)
    return values


class NoProject(ValueError):
    """A scrub was asked for with no project: no `root` argument and no enclosing `active` block."""


def clear_cache() -> None:
    _cache.clear()
    _tg_cache.clear()
    _tg_registry_cache.clear()
    _store_cache.clear()
    _warned.clear()


def root_of(run_dir: Path) -> Optional[Path]:
    """The project of a run folder `<root>/.deep-qa/runs/<run id>`; None for any other folder."""
    run_dir = Path(run_dir)
    try:
        root = run_dir.parents[2]
    except IndexError:
        return None
    return root if run_dir.parent == paths.runs_dir(root) else None


@contextlib.contextmanager
def active(root: Optional[Path], environ: Optional[Mapping[str, str]] = None) -> Iterator[FrozenSet[str]]:
    """Inside the block, `scrub(text)` without a root hides the secret values of the project at `root`. `root=None` keeps
    the values of the enclosing block; NoProject when there is none."""
    if root is None:
        if not _stack:
            raise NoProject("no project to scrub for: the run folder is not <root>/.deep-qa/runs/<id> and no enclosing block names one")
        values = _stack[-1]
    else:
        values = values_for(root, environ)
    _stack.append(values)
    try:
        yield values
    finally:
        _stack.pop()


@contextlib.contextmanager
def hide(value: str) -> Iterator[None]:
    """For the length of the block, `value` (a credential of this one command that no scope names, such as the key of a container started for the run)
    and each of its `masking.value_forms` are hidden by every function of this module, whichever project they are asked about: `scrub`, `scrub_values`, `scrub_json`,
    `holds_value`, `scrub_file`, `scrub_tree` and so every writer that uses them. Removed on every exit; blocks may nest. A value under `MIN_SECRET_LEN` hides nothing."""
    added = frozenset(masking.value_forms(value)) | ({value} if isinstance(value, str) and len(value) >= MIN_SECRET_LEN else frozenset())
    _extra.append(added)
    try:
        yield
    finally:
        _extra.remove(added)


def require_project() -> None:
    """NoProject unless a block is active: for a writer that would otherwise meet the error inside a `try` that counts it as a skip."""
    if not _stack:
        raise NoProject("scrubbing needs a project: call inside secrets_scrub.active(root)")


def _values(root: Optional[Path]) -> FrozenSet[str]:
    if root is not None:
        found = values_for(root)
    elif not _stack:
        raise NoProject("scrubbing needs a project: pass root, or call inside secrets_scrub.active(root)")
    else:
        found = _stack[-1]
    return found.union(*_extra) if _extra else found


# ---------------------------------------------------------------- text

def scrub(text: str, root: Optional[Path] = None, *, keep_refs: bool = False, structured: bool = False, state: Optional[State] = None) -> str:
    """`text` with every secret value, then every credential shape, replaced by `***`.

    `root` is the project; without it the project of the innermost `active` block (none: shapes only). `keep_refs` leaves a
    sensitive value that is exactly one `${NAME}` or `{{name}}` reference visible, as `masking.mask_text_keep_refs` does. `structured` reads the text as output that may be JSON
    (`masking.mask_text_structured`): the values of the project are hidden first as always, and a line that is JSON is JSON after the scrub. `state` (an empty list kept by the caller)
    carries the open brackets from one call to the next, for a document that is scrubbed line by line."""
    values = _values(root)
    text = mask_values(text, values)
    text = (functools.partial(mask_text_structured, state=state) if structured else mask_text_keep_refs if keep_refs else mask_text)(text)
    return mask_values(text, values) if values else text


def scrub_values(text: str, root: Optional[Path] = None) -> str:
    """Only the value pass of `scrub`, for text whose shape must stay (a Markdown report, a JUnit file)."""
    return mask_values(text, _values(root))


def scrub_json(value: Any, root: Optional[Path] = None) -> Any:
    """A copy of a JSON value with the value pass applied to every string, keys included (`masking.mask_values_deep`)."""
    return masking.mask_values_deep(value, _values(root))


def scrub_document(value: Any, root: Optional[Path] = None, *, indent: Optional[int] = 2) -> str:
    """The JSON text of a parsed `value` (default: indented by 2) with every string masked on its own, by the project's values and by shape (`masking.mask_json`): a number, `true`, `false` and `null` are
    kept unless the number IS a known value (it becomes `"***"`), and every string under a secret-named key is hidden at any depth, so what is printed is valid JSON with the shape the document had. The one way to print or write a document after a scrub; `scrub(json.dumps(value))` is not (it reads the text as text)."""
    return json.dumps(masking.mask_json(value, _values(root)), indent=indent)


def holds_value(text: str, root: Optional[Path] = None) -> bool:
    """Whether `text` holds a secret value."""
    return any(v in text for v in _values(root))


# ---------------------------------------------------------------- files

class ScrubReport:
    """What `scrub_tree` did: files rewritten (`scrubbed`), files removed with the reason (`removed`) and files it could
    neither rewrite nor remove (`failed`), all as paths relative to the folder."""

    def __init__(self) -> None:
        self.scrubbed: List[str] = []
        self.removed: List[Tuple[str, str]] = []
        self.failed: List[str] = []

    def record(self, name: str, outcome: str, reason: str = "") -> None:
        """Add one `(outcome, reason)` of `scrub_file`, `scrub_tree`'s own steps or `remove` under the file's name."""
        if outcome == "scrubbed":
            self.scrubbed.append(name)
        elif outcome == "removed":
            self.removed.append((name, reason))
        elif outcome == "failed":
            self.failed.append(name)

    def extend(self, other: "ScrubReport") -> None:
        self.scrubbed += other.scrubbed
        self.removed += other.removed
        self.failed += other.failed

    @property
    def ok(self) -> bool:
        return not self.failed

    def to_json(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        if self.scrubbed:
            out["scrubbed"] = len(self.scrubbed)
        if self.removed:
            out["removed"] = [{"file": name, "reason": why} for name, why in self.removed]
        if self.failed:
            out["failed"] = list(self.failed)
        return out


def _write_atomic(path: Path, data: bytes, mode: int) -> None:
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _open_plain(path: Path) -> Optional[Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    return os.fdopen(fd, "rb")


def _scrub_one(path: Path, values: FrozenSet[str], limit: int) -> Tuple[str, str]:
    """`(outcome, reason)` for one file: `clean`, `scrubbed`, `removed`, `failed` or `skipped` (not a plain file)."""
    try:
        info = os.lstat(str(path))
    except OSError:
        return "skipped", ""
    if not stat.S_ISREG(info.st_mode):
        return "skipped", ""
    if info.st_size > limit:
        return remove(path, "larger than %d bytes, too large to scrub" % limit)
    handle = _open_plain(path)
    if handle is None:
        return "skipped", ""
    with handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        return remove(path, "larger than %d bytes, too large to scrub" % limit)
    needles = [v.encode("utf-8") for v in values]
    if not any(n in data for n in needles):
        return "clean", ""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return remove(path, "a binary file that holds a secret value")
    try:
        _write_atomic(path, mask_values(text, values).encode("utf-8"), stat.S_IMODE(info.st_mode))
    except OSError:
        return remove(path, "could not be rewritten")
    return "scrubbed", ""


def remove(path: Path, reason: str) -> Tuple[str, str]:
    """Delete a file that cannot be cleaned: `("removed", reason)`, or `("failed", reason)` when it cannot be deleted either."""
    try:
        os.unlink(str(path))
    except OSError:
        return "failed", reason
    return "removed", reason


def scrub_file(path: Path, root: Optional[Path] = None, *, limit: Optional[int] = None) -> Tuple[str, str]:
    """Scrub one file in place by value; `(outcome, reason)` as in `scrub_tree`. A project with no secret value touches nothing."""
    values = _values(root)
    if not values:
        return "clean", ""
    return _scrub_one(Path(path), values, MAX_SCRUB_BYTES if limit is None else limit)


def scrub_tree(folder: Path, root: Optional[Path] = None, *, limit: Optional[int] = None) -> ScrubReport:
    """Scrub every plain file below `folder` in place by value (a link is neither followed nor touched). A project with no secret
    value touches nothing. The report lists what was rewritten, removed or failed."""
    report = ScrubReport()
    values = _values(root)
    base = Path(folder)
    if not values or not base.is_dir() or base.is_symlink():
        return report
    for here, dirs, files in os.walk(str(base), followlinks=False):
        dirs.sort()
        for name in sorted(files):
            path = Path(here) / name
            outcome, reason = _scrub_one(path, values, MAX_SCRUB_BYTES if limit is None else limit)
            report.record(path.relative_to(base).as_posix(), outcome, reason)
    return report


def file_holds_value(path: Path, root: Optional[Path] = None) -> bool:
    """Whether the file holds a secret value, read in blocks so that a large file costs no memory. A file that cannot be read
    counts as holding one."""
    values = _values(root)
    if not values:
        return False
    needles = [v.encode("utf-8") for v in values]
    keep = max(len(n) for n in needles) - 1
    handle = _open_plain(Path(path))
    if handle is None:
        return True
    carry = b""
    try:
        with handle:
            while True:
                block = handle.read(BLOCK)
                if not block:
                    return False
                data = carry + block
                if any(n in data for n in needles):
                    return True
                carry = data[-keep:] if keep > 0 else b""
    except OSError:
        return True


# ---------------------------------------------------------------- production-shaped values

# What a live credential looks like, by vendor prefix: the `secret-material` table of the repository's own scrub (`scripts/scrub_check.py`, `SECRET_PATTERNS`), plus the live Stripe key formats and a
# Telegram bot token of any age (`<digits>:<35 characters>`; the scrub's own line only knows the `AA` ones). A test-mode Stripe key (`sk_test_...`) is not here: it opens no live account.
PRODUCTION_SHAPES: Tuple[Tuple["re.Pattern[str]", str], ...] = tuple((re.compile(pattern), label) for pattern, label in (
    (r"\bsk-ant-(?:api|oat|sid)[A-Za-z0-9_-]{2,}-[A-Za-z0-9_-]{24,}", "Anthropic key"),
    (r"\bsk-proj-[A-Za-z0-9_-]{24,}", "OpenAI project key"),
    (r"\bsk-[A-Za-z0-9]{32,}", "OpenAI-style key"),
    (r"\b(?:sk|rk|pk)_live_[A-Za-z0-9]{10,}", "live Stripe key"),
    (r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}", "GitHub token"),
    (r"\bgithub_pat_[A-Za-z0-9_]{40,}", "GitHub fine-grained token"),
    (r"\bglpat-[A-Za-z0-9_-]{18,}", "GitLab token"),
    (r"\bxox[baprs]-[A-Za-z0-9-]{10,}", "Slack token"),
    (r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", "AWS access key id"),
    (r"\bAIza[0-9A-Za-z_-]{35}\b", "Google API key"),
    (r"\bdckr_pat_[A-Za-z0-9_-]{20,}", "Docker Hub token"),
    (r"\bst\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}", "Infisical service token"),
    (r"\bhf_[A-Za-z0-9]{30,}", "HuggingFace token"),
    (r"(?<![A-Za-z0-9])\d{6,12}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])", "Telegram bot token"),
    (r"\bnpm_[A-Za-z0-9]{30,}", "npm token"),
    (r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}", "JWT"),
    (r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY(?: BLOCK)?-----", "private key"),            # also the armor of a PGP secret key (`-----BEGIN PGP PRIVATE KEY BLOCK-----`); a PGP public key block, message and signature are not secret
))
_PLACEHOLDER_TAIL = 2                  # a match whose last 12 characters are this few distinct ones or fewer (`..._xxxxxxxxxxxx`) is a written-out placeholder, not a credential


def production_shape(value: object) -> Optional[str]:
    """The kind of live credential `value` has the shape of (`"live Stripe key"`, `"Telegram bot token"`, ...), or None. The label never holds any of the value."""
    if not isinstance(value, str):
        return None
    for pattern, label in PRODUCTION_SHAPES:
        for found in pattern.finditer(value):
            if len(set(found.group(0)[-12:])) > _PLACEHOLDER_TAIL or label in ("private key", "JWT"):
                return label
    return None


def production_shaped(value: object) -> bool:
    """True when `value` has the shape of a live credential (`production_shape`). The one test that `remote.py secrets` and `pilot_env.py` share: no production secret reaches a lease or a pilot."""
    return production_shape(value) is not None


# ---------------------------------------------------------------- the ledger note

def note_removed(root: Path, run_id: str, surface: str, source: str, report: ScrubReport) -> None:
    """Record, as a ledger note of the run, every file a scrub removed or could not clean. Best effort: the removal has
    happened either way, and a refusal of the guard is printed, not raised."""
    if not report.removed and not report.failed:
        return
    import json
    detail = {"scrub": source, "removed": [{"file": name, "reason": why} for name, why in report.removed][:50],
              "failed": report.failed[:50]}
    argv = guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event", "note", "--surface", surface,
                      "--detail", json.dumps(detail))
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=GUARD_TIMEOUT_S)
        problem = None if done.returncode == 0 else "the guard refused the note (exit %d)" % done.returncode
    except (OSError, subprocess.TimeoutExpired) as exc:
        problem = "the guard did not run: %s" % type(exc).__name__
    if problem is not None:
        sys.stderr.write("secrets_scrub: %s; the removal is listed in the command's output\n" % problem)
