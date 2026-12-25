"""Shared helpers of the deep-qa scripts: where the guard lives, and JSON files that never half-write.

`qa-guard` is a sibling skill folder, so the guard is found relative to this file and works the
same in the Claude source and in every converted mirror. Importing this module puts the guard's
scripts on `sys.path` and re-exports `paths`.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

GUARD_SCRIPTS = Path(__file__).resolve().parents[2] / "qa-guard" / "scripts"
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_JSON_DEPTH = 64

if not GUARD_SCRIPTS.is_dir():
    sys.stderr.write("qa-guard skill missing next to deep-qa: install the whole plugin\n")
    sys.exit(2)

if str(GUARD_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(GUARD_SCRIPTS))

import paths  # noqa: E402,F401  (re-exported)
import qa_guard  # noqa: E402
from scope import DEFAULT_RATE, TargetError, match_targets  # noqa: E402

GUARD_CODES = qa_guard.GUARD_RANGE      # 124 timeout, 125 refusal, 126 not executable, 127 not found: the guard's own, nothing else


def guard_argv(*args: str) -> List[str]:
    """The command line that runs the guard with `args`."""
    return [sys.executable, "-B", str(GUARD_SCRIPTS / "qa_guard.py"), *args]


NOTE_GUARD_TIMEOUT = 60.0     # the guard's own `ledger append` is local and quick: this only stops a hung child


class LedgerNoteError(Exception):
    """The guard did not write a ledger note. `code` is the exit code a command should end with (5: the ledger is state the
    run cannot go on without); each caller turns this into its own stop type."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def note(root: Path, run_id: str, detail: Mapping[str, object], *, surface: Optional[str]) -> None:
    """Write one ledger `note` entry for `run_id`, through the guard, on `surface` (one of `paths.SURFACES`), or on none: `surface=None` is a note of the run's infrastructure (the sandbox's up, reset
    and down), which belongs to no surface and must not be counted as one.

    This is the one public way a scanner wrapper records what happened (`{"scanner", "status", "exit", "results", "seconds"}`
    and `error`): the report reads these notes by their `surface` and `scanner`. The detail travels as one JSON argument, never
    through a shell. ValueError for a surface that is not one of the plugin's; `LedgerNoteError` (code 5) when the guard cannot
    be run, times out or refuses the entry."""
    if surface is not None and (not isinstance(surface, str) or surface not in paths.SURFACES):
        raise ValueError("a ledger note names one of the surfaces: %s" % ", ".join(paths.SURFACES))
    argv = guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event", "note",
                      *(("--surface", surface) if surface is not None else ()), "--detail", json.dumps(dict(detail)))
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=NOTE_GUARD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LedgerNoteError(5, "the guard did not write the ledger note: %s" % type(exc).__name__)
    if done.returncode != 0:
        raise LedgerNoteError(5, "the guard refused the ledger note (exit %d): %s" % (done.returncode, done.stderr.strip()[-200:]))


class LockError(Exception):
    """`tools.lock.json` is missing, unreadable or inconsistent. A command turns this into its own stop (exit 5)."""


def load_lock() -> dict:
    """The parsed tools lock: the one loader every wrapper uses. `LockError` when it is damaged.

    `provision` imports this module, so it is imported here, inside the function: a top-level import would be a cycle."""
    import provision
    try:
        return provision.load_lock()
    except provision.IntegrityError as exc:
        raise LockError(str(exc)) from None


def image_present(root: Path, tool: str, lock: dict, environ: Mapping[str, str], runner: Any) -> bool:
    """Whether the pinned image of `tool` is on this machine's Docker engine; `runner` is the caller's patchable seam."""
    import provision
    code, _out, _err = runner(["docker", "image", "inspect", provision.image_ref(tool, lock)], env=provision._env(environ),
                              cwd=str(root), timeout=60.0)
    return code == 0


GUARD_SLACK = 30.0       # the guard's own timeout is this much under the runner's: the guard stops the tool, not the runner


def guarded(root: Path, target: str, cls: str, run_id: str, surface: str, timeout: float,
            command: Sequence[str], flow: Optional[str] = None) -> List[str]:
    """The guard command for `command`: `qa_guard.py run` at class `cls` for the one `target`, on `surface`.

    `--timeout` (a little under the runner's, `GUARD_SLACK`) makes the guard stop the process group, and so `docker run`
    forwards the stop to its container; killing the guard alone would leave the container scanning. Every wrapper that
    aims a tool at a target builds its command here, so the guard is the one door.

    `flow` (a name that `paths.FLOW_RE` accepts, else ValueError) becomes `--flow FLOW`: the guard then looks for the human's approval of that
    flow on that target and class, which a production active scan or write needs. It adds nothing else: without a granted approval the
    guard still asks (and refuses to run)."""
    if flow is not None and (not isinstance(flow, str) or paths.FLOW_RE.fullmatch(flow) is None):
        raise ValueError("invalid flow")
    return guard_argv("--root", str(root), "run", "--target", target, "--class", cls, "--run", run_id,
                      "--surface", surface, "--timeout", "%d" % max(1, int(timeout - GUARD_SLACK)),
                      *(("--flow", flow) if flow is not None else ()), "--", *command)


@dataclass(frozen=True)
class Pace:
    """How fast a tool may send requests to one target. Not the guard's `targets.Rate` (the scope's declared rps and burst):
    this is what a wrapper hands to a tool, computed from it by `pace_for`.

    `rps` is whole requests per second (at least 1) for a tool whose flag takes no less. `per_minute` is the exact pace:
    `Pace(5)` is 300 a minute, `pace_for` of a scope target at 0.7 requests a second is 42 a minute, and a tool that
    can pace itself by the minute or by a delay in milliseconds (`delay_ms`) uses those, so a rate below one request a
    second is never rounded up to a faster one."""
    rps: int
    per_minute: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.rps, bool) or not isinstance(self.rps, int) or self.rps < 1:
            raise ValueError("a rate is a whole number of requests per second, at least 1")
        if self.per_minute == 0:
            object.__setattr__(self, "per_minute", self.rps * 60)
        if isinstance(self.per_minute, bool) or not isinstance(self.per_minute, int) or self.per_minute < 1:
            raise ValueError("requests per minute is a whole number, at least 1")

    @property
    def delay_ms(self) -> int:
        """The wait between two requests of one sender, rounded up so that the pace is never exceeded."""
        return -(-60000 // self.per_minute)


def pace_for(scope: object, url: str) -> Pace:
    """The pace the scope sets for `url`: the slowest rate of the scope targets that cover it (the guard's default when none
    does). Requests per minute is `int(rps * 60)`, at least 1."""
    try:
        rates = [t.rate.rps for t in match_targets(scope, url)]  # type: ignore[arg-type]
    except TargetError:
        rates = []
    per_minute = max(1, int(min(rates or [DEFAULT_RATE.rps]) * 60))
    return Pace(max(1, per_minute // 60), per_minute)


_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", re.ASCII)
_VAR_REF_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}", re.ASCII)
_VAR_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*", re.ASCII)

# ---------------------------------------------------------------- the role tokens a run made at run time (plan 6, B5)
SECRETS_FOLDER = "secrets"                    # `runs/<run>/secrets/`, mode 0700: the run's own secrets, left out of every copy
ROLE_TOKENS_FILE = "role-tokens.env"          # `VAR=value` lines, mode 0600: `VAR` is the name of the role's own `token: ${VAR}`
LOGINS_FILE = "logins.json"                   # `runs/<run>/api/logins.json`: how each role logs in (names only, no secret)
LOGINS_SCHEMA = "deep-qa/api-logins@1"
MAX_ROLE_TOKEN_BYTES = 8192
MAX_STORE_BYTES = 1024 * 1024
DEFAULT_SCHEME = "Bearer"
SCHEMES = ("Bearer", "JWT", "Token")      # the words the masker lets stand before a `{{token}}` reference (qa-guard `masking.py`)


def secrets_dir(run_dir: Path) -> Path:
    """`runs/<run>/secrets/`: where the tokens a login made are kept (never copied, pulled, reported or published)."""
    return Path(run_dir) / SECRETS_FOLDER


def role_tokens_path(run_dir: Path) -> Path:
    return secrets_dir(run_dir) / ROLE_TOKENS_FILE


def token_problem(value: object) -> Optional[str]:
    """Why `value` cannot be a role token, or None when it can: not empty, at most 8 KiB, no white space, line break or other
    control character (no header, file or `VAR=value` line can carry one). The reason names the rule, never the value."""
    if not isinstance(value, str) or not value:
        return "the token is empty"
    if len(value.encode("utf-8", "replace")) > MAX_ROLE_TOKEN_BYTES:
        return "the token is longer than %d bytes" % MAX_ROLE_TOKEN_BYTES
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return "the token holds white space, a line break or a control character"
    return None


def _read_plain(path: Path, limit: int) -> Optional[bytes]:
    """The bytes of a regular file that is not a link (at most `limit`), None when there is none or it cannot be read."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.read(fd, limit + 1)[:limit + 1]
    except OSError:
        return None
    finally:
        os.close(fd)


def parse_role_tokens(data: bytes) -> Dict[str, str]:
    """`{VAR: token}` of a store file: a line that is not `NAME=value` with a valid token is ignored; a later line wins."""
    found: Dict[str, str] = {}
    for line in data.decode("utf-8", "replace").splitlines():
        name, sep, value = line.partition("=")
        if sep and _VAR_NAME_RE.fullmatch(name) is not None and token_problem(value) is None:
            found[name] = value
    return found


def read_role_tokens(run_dir: Path) -> Dict[str, str]:
    """The tokens the run's store holds, by variable name; empty when there is no store, it is a link, or it is larger than 1 MiB."""
    data = _read_plain(role_tokens_path(run_dir), MAX_STORE_BYTES)
    return {} if data is None or len(data) > MAX_STORE_BYTES else parse_role_tokens(data)


def _write_private_atomic(path: Path, data: bytes) -> None:
    """`data` into `path` (mode 0600) by a temporary file in the same folder that is renamed over it: a reader sees the old file or the new one."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_role_token(run_dir: Path, var: str, token: str) -> None:
    """Keep `token` as `var` in the run's store (folder 0700, file 0600, written whole and renamed into place, under the folder's lock).
    ValueError, naming the rule and no value, for a variable name or a token that is not valid; the store is then untouched."""
    if not isinstance(var, str) or _VAR_NAME_RE.fullmatch(var) is None:
        raise ValueError("the variable name of a role token is capital letters, digits and '_'")
    problem = token_problem(token)
    if problem is not None:
        raise ValueError(problem)
    folder = secrets_dir(run_dir)
    os.makedirs(str(folder), mode=0o700, exist_ok=True)
    os.chmod(str(folder), 0o700)
    import locking
    with locking.locked(role_tokens_path(run_dir), 10.0):          # `role-tokens.env.lock` beside it
        tokens = read_role_tokens(run_dir)
        tokens[var] = token
        _write_private_atomic(role_tokens_path(run_dir), "".join("%s=%s\n" % item for item in sorted(tokens.items())).encode("utf-8"))


def logins_path(run_dir: Path) -> Path:
    return Path(run_dir) / "api" / LOGINS_FILE


def read_logins(run_dir: Path) -> Dict[str, Dict[str, Any]]:
    """`{role: recipe}` of the run's `api/logins.json`; empty when there is none or it is not readable."""
    data = _read_plain(logins_path(run_dir), MAX_STORE_BYTES)
    if data is None or len(data) > MAX_STORE_BYTES:
        return {}
    try:
        document = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return {}
    roles = document.get("roles") if isinstance(document, dict) and document.get("schema") == LOGINS_SCHEMA else None
    return {name: dict(item) for name, item in roles.items() if isinstance(name, str) and isinstance(item, dict)} if isinstance(roles, dict) else {}


def write_login(run_dir: Path, role: str, recipe: Mapping[str, Any]) -> None:
    """Record how `role` logs in (`recipe`: the path, field names, token field, scheme and where; names only) in the run's `api/logins.json`."""
    path = logins_path(run_dir)
    os.makedirs(str(path.parent), exist_ok=True)
    folder = secrets_dir(run_dir)
    os.makedirs(str(folder), mode=0o700, exist_ok=True)
    import locking
    with locking.locked(role_tokens_path(run_dir), 10.0):          # the store's own lock: two logins at once keep each other's recipe
        logins = read_logins(run_dir)
        logins[role] = dict(recipe)
        write_json_atomic(path, {"schema": LOGINS_SCHEMA, "roles": logins})


def valid_scheme(word: object) -> bool:
    """Whether `word` is one of `SCHEMES` (`Bearer`, `JWT`, `Token`), spelled so: the first word of an Authorization header value. A closed list, not a
    pattern: the word sits next to a `{{token}}` reference in files the masker has to leave alone, and an arbitrary word there could be a credential."""
    return isinstance(word, str) and word in SCHEMES


def auth_scheme(run_dir: Optional[Path], role: str) -> str:
    """The scheme word `role` logs in with: the one its recipe in the run holds, `Bearer` when there is none (or it is not valid)."""
    if run_dir is None:
        return DEFAULT_SCHEME
    word = read_logins(run_dir).get(role, {}).get("scheme")
    return word if valid_scheme(word) else DEFAULT_SCHEME


def auth_value(scheme: str, token: str) -> str:
    """`<scheme> <token>`: the value of an Authorization header; a scheme that is not a plain word is replaced by `Bearer`."""
    return "%s %s" % (scheme if valid_scheme(scheme) else DEFAULT_SCHEME, token)


def auth_header_value(scope: object, role: str, environ: Mapping[str, str], root: Optional[Path] = None, run: Optional[str] = None,
                      token: Optional[str] = None, scheme: Optional[str] = None) -> str:
    """`<scheme> <token>` for `role`: the token from `role_token` (or `token` when the caller holds a placeholder such as `{{token}}`),
    the scheme word from the run's recipe (`Bearer` without one; `scheme` is a word the caller already read from it). The value of the
    header, for a tool that names the header itself."""
    run_dir = paths.run_dir(Path(root), run) if root is not None and run is not None else None
    value = token if token is not None else role_token(scope, role, environ, root, run)
    return auth_value(scheme if scheme is not None else auth_scheme(run_dir, role), value)


def auth_header(scope: object, role: str, environ: Mapping[str, str], root: Optional[Path] = None, run: Optional[str] = None,
                token: Optional[str] = None, scheme: Optional[str] = None) -> str:
    """`Authorization: <scheme> <token>` for `role` (`auth_header_value` after the header name). Every place that builds the header calls
    this or `auth_header_value`, so the scheme word of a run's login recipe reaches every tool."""
    return "Authorization: " + auth_header_value(scope, role, environ, root, run, token, scheme)


def role_token(scope: object, name: str, environ: Mapping[str, str], root: Optional[Path] = None, run: Optional[str] = None) -> str:
    """The token of the role `name`: the `${VAR}` reference is read from the scope, the value from `environ`; when `environ` does not
    set it and the project `root` and the run `run` are given, from the token the run's login stored under that variable
    (`write_role_token`): the environment wins. ValueError (the command layers turn it into a usage error) names the role and the
    variable, never a value."""
    if _ROLE_RE.fullmatch(name) is None:
        raise ValueError("a role name holds letters, digits, '.', '_' and '-' only")
    role = next((r for r in scope.roles if r.get("name") == name), None)  # type: ignore[attr-defined]
    if role is None:
        raise ValueError("scope.yml has no role %s" % name[:60])
    reference = role.get("token")
    found = _VAR_REF_RE.fullmatch(reference) if isinstance(reference, str) else None
    if found is None:
        raise ValueError("role %s has no token: add token: ${VAR} to it in scope.yml" % name)
    var = found.group(1)
    value = environ.get(var, "")
    if not value and root is not None and run is not None:
        try:
            value = read_role_tokens(paths.run_dir(Path(root), run)).get(var, "")
        except ValueError:
            value = ""
        if not value:
            raise ValueError("role %s: the environment variable %s is not set and no login of this run stored a token for it "
                             "(api_cmd.py login --run %s --role %s; on a leased machine the variable comes from secrets.env: run the command "
                             "through `remote.py exec --with-secrets`)" % (name, var, run, name))
    if not value:
        raise ValueError("role %s: the environment variable %s is not set (on a leased machine it comes from secrets.env: "
                         "run the command through `remote.py exec --with-secrets`)" % (name, var))
    if any(c in value for c in "\r\n\x00"):
        raise ValueError("role %s: %s holds a line break, which no header or file can carry" % (name, var))
    return value


OUT_FOLDERS = ("candidates", "verify")
OUT_REFUSED_NAMES = ("ledger.jsonl", "env.json", "flows.json")


def confine_out(run_dir: Path, raw: str) -> Path:
    """The file an importer may write for `--out RAW`: inside `runs/<run>/candidates/` or `runs/<run>/verify/`.

    `raw` resolves against the current folder. Refused (ValueError, which the scripts turn into exit 2): a path whose
    parent folder, symlinks followed, is not one of the two folders or a plain folder below them, a name that is the
    run's `ledger.jsonl`, `env.json` or `flows.json`, an existing symlink, an existing folder.
    """
    base = os.path.realpath(str(run_dir))
    target = os.path.abspath(raw)
    parent = os.path.realpath(os.path.dirname(target))
    name = os.path.basename(target)
    inside = any(parent == os.path.join(base, folder) or parent.startswith(os.path.join(base, folder) + os.sep)
                 for folder in OUT_FOLDERS)
    if not inside or not name or name in OUT_REFUSED_NAMES or os.path.islink(target) or os.path.isdir(target):
        raise ValueError("--out must be a new or plain file inside runs/<run>/%s/ (never ledger.jsonl, env.json or "
                         "flows.json, a symlink or a folder)" % "/ or runs/<run>/".join(OUT_FOLDERS))
    return Path(os.path.join(parent, name))


def write_json_atomic(path: Path, data: object) -> None:
    """Write `data` as JSON next to `path`, flush it to disk, then rename it over `path`."""
    path = Path(path)
    text = json.dumps(data, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, default: object) -> object:
    """The parsed file; `default` only when the file does not exist, ValueError for anything unreadable."""
    path = Path(path)
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return default
    if size > MAX_JSON_BYTES:
        raise ValueError("%s is larger than %d bytes" % (path.name, MAX_JSON_BYTES))
    try:
        return json.loads(path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, RecursionError):
        raise ValueError("%s is not valid JSON" % path.name) from None


def _refuse_constant(name: str) -> object:
    raise ValueError("%s is not valid JSON" % name)


def loads_bounded(text: str, max_depth: int = MAX_JSON_DEPTH, object_pairs_hook: Optional[Callable] = None) -> object:
    """Parse JSON text that came from a tool or a target: brackets nested deeper than `max_depth` are refused
    before `json.loads` runs (one pass over the text, brackets inside strings do not count), and `NaN` and
    `Infinity` are refused. `object_pairs_hook` is passed to `json.loads`. ValueError for anything else that is not JSON."""
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > max_depth:
                raise ValueError("JSON nested deeper than %d levels" % max_depth)
        elif char in "]}":
            depth -= 1
    try:
        return json.loads(text, parse_constant=_refuse_constant, object_pairs_hook=object_pairs_hook)
    except RecursionError:
        raise ValueError("JSON nested too deeply") from None


def read_bounded_json(path: Path, max_bytes: int = MAX_JSON_BYTES, max_depth: int = MAX_JSON_DEPTH) -> object:
    """The parsed JSON file at `path`: at most `max_bytes` of strict UTF-8, nested at most `max_depth` levels.
    ValueError when it is larger, not UTF-8, too deep or not JSON; OSError when it cannot be read."""
    path = Path(path)
    with open(str(path), "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("%s is larger than %d bytes" % (path.name, max_bytes))
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("%s is not UTF-8" % path.name) from None
    try:
        return loads_bounded(text, max_depth)
    except ValueError as exc:
        raise ValueError("%s: %s" % (path.name, exc)) from None
