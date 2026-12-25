"""The guard: the only door for test actions above `observe`.

One command line for scope, decisions, approvals, rate limits and the ledger; see
`references/guard-contract.md` in the skill for the contract. Exit codes: 0 ok or allow, 2 bad
usage, 3 ask (a human must approve), 4 deny or not proven, 5 integrity failure (scope or ledger),
124 the wrapped tool timed out, 125 `run` refused to start it, 126 found but not executable,
127 not found; 123 the wrapped tool itself exited with 124 to 127 (see `EXIT_TOOL_RESERVED`). Standard library only.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import math
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, NamedTuple, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import approvals  # noqa: E402
import bucket  # noqa: E402
import cmdline  # noqa: E402
import confirmations  # noqa: E402
import execute as _execute_module  # noqa: E402
import ledger  # noqa: E402
import ownership  # noqa: E402
import paths  # noqa: E402
import scope as scope_module  # noqa: E402
import tools  # noqa: E402
from cmdline import redact_argv  # noqa: E402,F401  (public: findings and the tests read it from here)
from locking import LockTimeout, locked  # noqa: E402
# the masker lives in its own module so that deep-qa can share it without importing this one's CLI
from masking import (  # noqa: E402,F401  (re-exported: findings and the tests read them from here)
    SECRET_FLAGS_LONG, SECRET_FLAGS_SHORT, _NAME_RE, _SCHEME_AUTH_RE, _SENSITIVE, mask_text, mask_values_deep, plain_text,
    redact_text, secret_values)
from scope import CLASSES, DEFAULT_RATE, Decision, Scope, ScopeError, Target, decide, draft_text, load_scope, public_view  # noqa: E402
from targets import is_local_match  # noqa: E402

# The command-line and process code moved out; the guard keeps the old private names.
_candidates = cmdline.candidates
_argv_targets = cmdline.argv_targets
_is_ip_literal = cmdline.is_ip_literal
_guard_recursion = cmdline.guard_recursion
_execute = _execute_module.execute

AGENT_EVENTS = ("run.start", "run.end", "model.stage", "actions", "blocked_by_policy", "budget.stop",
                "finding.added", "test.generated", "lease.created", "lease.deleted", "note")
GUARD_EVENTS = ("action.check", "action.start", "action.end", "action.refused", "approval.granted",
                "ownership.verified", "ownership.failed", "backoff", "scope.confirmed")

_UINT_RE = re.compile(r"[0-9]{1,15}", re.ASCII)

VERDICT_EXIT = {"allow": 0, "ask": 3, "deny": 4}
GUARD_RANGE = (124, 125, 126, 127)      # exit codes of `run` that are the guard's own: timeout, refusal, not executable, not found
EXIT_TOOL_RESERVED = 123                # `run` reports the wrapped command's own 124 to 127 as this; the ledger keeps the real code
MAX_TARGET_CHARS = 2048
MAX_DETAIL_BYTES = 65536
MAX_SECONDS = 10 ** 9
MAX_SURFACES_BYTES = 1048576


class Exit(Exception):
    """Stop with this exit code; the message, if any, goes to stderr."""

    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- argument validation

def check_root(args: argparse.Namespace) -> Path:
    root = Path(os.path.abspath(args.root))
    if not root.is_dir():
        raise Exit(2, "--root is not a directory")
    try:
        paths.check_state_dir(root)
    except paths.StateDirError as exc:
        raise Exit(5, str(exc))
    return root


def need_id(value: str, label: str = "target id") -> str:
    if paths.ID_RE.fullmatch(value) is None:
        raise Exit(2, "invalid %s" % label)
    return value


def need_flow(value: Optional[str]) -> Optional[str]:
    if value is not None and paths.FLOW_RE.fullmatch(value) is None:
        raise Exit(2, "invalid flow")
    return value


def need_surface(value: Optional[str]) -> Optional[str]:
    if value is not None and value not in paths.SURFACES:
        raise Exit(2, "surface must be one of %s" % ", ".join(paths.SURFACES))
    return value


def need_target(value: str) -> str:
    if not value or len(value) > MAX_TARGET_CHARS:
        raise Exit(2, "target must be 1 to %d characters" % MAX_TARGET_CHARS)
    return value


def need_class(value: str) -> str:
    if value not in CLASSES:
        raise Exit(2, "class must be one of %s" % ", ".join(CLASSES))
    return value


def need_run(root: Path, value: str) -> Path:
    """The directory of an existing run; exit 2 for a malformed id or a run that was never created."""
    if paths.RUN_ID_RE.fullmatch(value) is None:
        raise Exit(2, "invalid run id")
    directory = paths.run_dir(root, value)
    if not directory.is_dir():
        raise Exit(2, "no such run")
    return directory


def parse_uint(text: str, label: str) -> int:
    if _UINT_RE.fullmatch(text) is None:
        raise Exit(2, "%s must be a non-negative integer" % label)
    return int(text)


def parse_number(text: str, label: str, *, maximum: float = float(MAX_SECONDS), positive: bool = False) -> float:
    try:
        value = float(text)
    except ValueError:
        raise Exit(2, "%s must be a number" % label)
    if not math.isfinite(value) or value < 0 or value > maximum or (positive and value == 0):
        raise Exit(2, "%s must be a %snumber of at most %g" % (label, "positive " if positive else "non-negative ", maximum))
    return value


def emit(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def drop_none(fields: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None}


# ---------------------------------------------------------------- scope and decisions

class ScopeState(NamedTuple):
    scope: Optional[Scope]
    status: str                 # "ok", "missing" or "invalid"
    errors: List[str]


def load_state(root: Path, file: Optional[Path] = None) -> ScopeState:
    """The scope of the project (`file`, when given, is read in place of `scope.yml`, for `scope validate --file`): any error in the file, even one dropped target, makes it invalid."""
    try:
        found = load_scope(paths.scope_file(root) if file is None else file, os.environ, root)
    except (ScopeError, RecursionError) as exc:
        return ScopeState(None, "invalid", [str(exc) or type(exc).__name__])
    if found is None:
        return ScopeState(None, "missing", [])
    if found.errors:
        return ScopeState(found, "invalid", list(found.errors))
    return ScopeState(found, "ok", [])


def need_scope(root: Path) -> Scope:
    state = load_state(root)
    if state.status != "ok" or state.scope is None:
        raise Exit(5, "scope.yml is %s" % state.status)
    return state.scope


class Judge:
    """Decisions for one invocation: the scope, the cached ownership proofs, the approvals of one run."""

    def __init__(self, root: Path, state: ScopeState, run_id: Optional[str], flow: Optional[str]) -> None:
        self.root = root
        self.state = state
        self.run_id = run_id
        self.flow = flow
        self.approval_ids: Dict[Tuple[str, str], str] = {}
        self._proofs: Optional[Dict[str, ownership.Proof]] = None
        self._confirmation: Optional[bool] = None

    def decide(self, target: str, action_class: str, surface: Optional[str] = None) -> Decision:
        """`surface` (`android` or `ios`, declared by the caller like the class) picks the `app` target of that platform for an `app:ID` target."""
        if action_class not in CLASSES:
            return Decision("deny", "unknown-class", None, None)
        if self.state.status == "invalid":
            return Decision("deny", "scope-invalid", None, None)
        decision = decide(self.state.scope, target, action_class, ownership_ok=self._owned, approval_ok=self._approved, surface=surface)
        if (decision.verdict != "deny" and action_class != "observe" and self.run_id is not None
                and not self._confirmed()):
            return Decision("ask", "scope-unconfirmed", decision.target_id, decision.env)
        return decision

    def _confirmed(self) -> bool:
        """Whether the human confirmed the current scope for this run. Without a run there is nothing to bind to."""
        if self.run_id is None or self.state.scope is None:
            return False
        if self._confirmation is None:
            self._confirmation = confirmations.is_confirmed(
                paths.approvals_dir(self.root), run_id=self.run_id, scope_sha256=self.state.scope.sha256)
        return self._confirmation

    def _owned(self, target: Target) -> bool:
        if self._proofs is None:
            self._proofs = ownership.load_proofs(paths.cache_dir(self.root) / "ownership.json")
        return ownership.proof_valid(self._proofs.get(target.id), target, now=time.time())

    def _approved(self, target: Target, action_class: str) -> bool:
        if self.run_id is None or self.flow is None or self.state.scope is None:
            return False
        found = approvals.find_valid(paths.approvals_dir(self.root), run_id=self.run_id, target_id=target.id,
                                     action_class=action_class, flow=self.flow, scope_sha256=self.state.scope.sha256)
        if found is None:
            return False
        self.approval_ids[(target.id, action_class)] = found.id
        return True


_VALUES_CACHE: Dict[str, Tuple[Tuple[Any, ...], Any]] = {}      # scope file -> (what the values were read from, the values)


def ledger_values(run_dir: Path) -> Any:
    """The secret values of the scope of the project that owns `run_dir` (`<root>/.deep-qa/runs/<run>`): the values behind
    the `${VAR}` of its roles and ownership tokens, with their forms. Empty when there is no readable scope.

    Every ledger entry asks for these, so the scope is parsed once per version of `scope.yml` (its `st_mtime_ns` and `st_size`)
    and of the environment the `${VAR}` are read from, not once per entry."""
    try:
        root = run_dir.parents[2]
        stat = os.stat(str(paths.scope_file(root)))
    except (IndexError, OSError):
        return frozenset()
    name = str(paths.scope_file(root))
    version = (stat.st_mtime_ns, stat.st_size, tuple(sorted(os.environ.items())))
    hit = _VALUES_CACHE.get(name)
    if hit is not None and hit[0] == version:
        return hit[1]
    try:
        state = load_state(root)
    except OSError:
        return frozenset()
    values = secret_values(state.scope, os.environ) if state.scope is not None else frozenset()
    _VALUES_CACHE[name] = (version, values)
    return values


def log(run_dir: Path, event: str, **fields: Any) -> dict:
    """Append one entry to the run's ledger; a ledger that cannot be written stops the command (exit 5).

    Every string of the entry has the secret values of the scope's roles and ownership tokens replaced by `***` first: a
    ledger line is never a place a value the human gave a role can end up (`--detail` is text the agent wrote)."""
    values = ledger_values(run_dir)
    if values:
        fields = mask_values_deep(fields, values)
    try:
        return ledger.append(run_dir / "ledger.jsonl", event, fields)
    except (ValueError, OSError, LockTimeout) as exc:
        raise Exit(5, "cannot write the ledger: %s" % (exc,))


# ---------------------------------------------------------------- scope commands

def need_validate_file(root: Path, value: str) -> Tuple[Path, str]:
    """The `.yml` file `scope validate --file` reads, and its path relative to the project: inside the project's `.deep-qa` folder by its real path, like `scope draft --out`."""
    resolved = Path(os.path.realpath(value))
    state = Path(os.path.realpath(str(paths.state_dir(root))))
    if state not in resolved.parents or resolved.suffix != ".yml":
        raise Exit(2, "a scope file to validate is a .yml file inside the project's .deep-qa folder")
    return resolved, os.path.relpath(str(resolved), os.path.realpath(str(root)))


def cmd_scope_validate(args: argparse.Namespace) -> int:
    root = check_root(args)
    only: Optional[Path] = None
    shown: Optional[str] = None
    if args.file is not None:
        only, shown = need_validate_file(root, args.file)               # reads one file in place; it writes nothing and is never the scope of check, run or confirm
    state = load_state(root, only)
    body: Dict[str, Any] = {"status": state.status,
                            "errors": state.errors or ([("scope.yml" if shown is None else "the file") + " does not exist"] if state.status == "missing" else [])}
    if state.scope is not None:
        body["targets"] = len(state.scope.targets)
        body["sha256"] = state.scope.sha256
        warnings = scope_module.overlap_warnings(state.scope)
        if warnings:
            body["warnings"] = warnings
    if shown is not None:
        body["file"] = shown
    emit(body)
    return 0 if state.status == "ok" else 5


def _role_variables(role: Dict[str, Any]) -> List[str]:
    """The environment variable names a role reads; the values are never resolved."""
    names: List[str] = []
    for value in role.values():
        if isinstance(value, str):
            names.extend(m for m in scope_module.VAR_RE.findall(value) if m not in names)
    return names


def _launch_lines(target: Target, t: Any) -> List[str]:
    """The keys of a target that decide WHAT RUNS or WHERE IT TALKS, one indented line each under the target: `run` (the argv that starts an mcp or cli target, shown as a
    JSON list so that its words and their borders are visible), `transport`, `service` and `binary` (where the program is), `port` and `path` of an http mcp target, and the
    `platform` and `backends` of an app. A scope the human confirms is a scope the human has read: a key that starts a process must not be one they never saw."""
    shown: List[Tuple[str, str]] = []
    if target.run:
        shown.append(("run", json.dumps([t(word) for word in target.run])))
    for key in ("transport", "service", "binary", "port", "path", "platform"):
        value = getattr(target, key, None)
        if value is not None:
            shown.append((key, t(value)))
    if target.backends:
        shown.append(("backends", ", ".join(t(origin) for origin in target.backends)))
    return ["      %s: %s" % (key, value) for key, value in shown]


def scope_text(scope: Scope) -> str:
    """The scope as plain text for the human to read before confirming it; names only, no values.

    The scope file may come from a cloned repository, so every string in it goes through `plain_text`: a
    control character or a line break in it cannot forge or overwrite a line the human relies on."""
    t = plain_text
    lines = ["Scope of project %s" % t(scope.project),
             "capability level: %s" % t(scope.capability_level),
             "sha256: %s" % t(scope.sha256),
             "", "Targets (id  kind  match  env  classes  rate  ownership-method  local):"]
    for target in scope.targets:
        lines.append("  %s  %s  %s  %s  %s  %g rps burst %d  %s  local: %s" % (
            t(target.id), t(target.kind), t(target.match), t(target.env), t(",".join(target.classes)),
            target.rate.rps, target.rate.burst, t(target.ownership.method) if target.ownership else "none",
            "yes" if is_local_match(target.kind, target.match) else "no"))
        lines += _launch_lines(target, t)
    lines += ["", "Third parties (observe only):"]
    lines += ["  %s" % t(origin) for origin in scope.third_party] or ["  none"]
    lines += ["", "Roles (name: variables read):"]
    lines += ["  %s: %s" % (t(role.get("name", "?")), ", ".join(t(v) for v in _role_variables(role)) or "none")
              for role in scope.roles] or ["  none"]
    return "\n".join(lines) + "\n"


def cmd_scope_show(args: argparse.Namespace) -> int:
    scope = need_scope(check_root(args))
    if args.format == "text":
        sys.stdout.write(scope_text(scope))
    else:
        emit(public_view(scope))
    return 0


def cmd_scope_confirm(args: argparse.Namespace) -> int:
    root = check_root(args)
    run_dir = need_run(root, args.run)
    scope = need_scope(root)
    answer = mask_text(args.answer)
    already = confirmations.is_confirmed(paths.approvals_dir(root), run_id=args.run, scope_sha256=scope.sha256)
    try:
        written = confirmations.confirm(paths.approvals_dir(root), run_id=args.run, scope_sha256=scope.sha256, answer=answer)
    except ValueError as exc:
        raise Exit(2, str(exc))
    try:
        log(run_dir, "scope.confirmed", scope_sha256=scope.sha256, answer=answer)
    except Exit:
        if not already:                          # as `approve grant`: no confirmation without its ledger entry (one that counted before stays)
            try:
                os.unlink(str(written))
            except OSError:
                pass
        raise
    emit({"confirmed": True, "run_id": args.run, "scope_sha256": scope.sha256})
    return 0


def cmd_scope_draft(args: argparse.Namespace) -> int:
    root = check_root(args)
    try:
        with open(args.surfaces, "rb") as fh:
            raw = fh.read(MAX_SURFACES_BYTES + 1)
    except OSError:
        raise Exit(2, "cannot read the surfaces file")
    if len(raw) > MAX_SURFACES_BYTES:
        raise Exit(2, "the surfaces file is too large")
    try:
        surfaces = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Exit(2, "the surfaces file is not JSON")
    if not isinstance(surfaces, dict):
        raise Exit(2, "the surfaces file must hold a JSON object")
    if not surfaces.get("project"):
        surfaces["project"] = root.name or "my-project"
    out_path = Path(args.out) if args.out else paths.draft_file(root)
    resolved = Path(os.path.realpath(str(out_path)))
    protected = Path(os.path.realpath(str(paths.scope_file(root))))
    state = Path(os.path.realpath(str(paths.state_dir(root))))
    inside_state = [Path(os.path.realpath(str(d))) for d in
                    (paths.approvals_dir(root), paths.runs_dir(root), paths.cache_dir(root))]
    same_file = resolved.exists() and protected.exists() and os.path.samefile(str(resolved), str(protected))
    if resolved == protected or same_file or any(d == resolved or d in resolved.parents for d in inside_state):
        raise Exit(2, "a draft is never written to scope.yml or into approvals, runs or cache; "
                      "the human reviews it and saves scope.yml")
    if state not in resolved.parents or resolved.suffix != ".yml":
        raise Exit(2, "a draft is a .yml file inside the project's .deep-qa folder")
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        # an explicit --out never replaces a file; the default draft is the guard's own file and is rewritten
        with open(str(resolved), "x" if args.out else "w", encoding="utf-8") as fh:
            fh.write(draft_text(surfaces))
    except FileExistsError:
        raise Exit(2, "the draft file exists; choose another --out or remove it")
    except OSError as exc:
        raise Exit(2, "cannot write the draft: %s" % (exc.strerror or type(exc).__name__))
    emit({"draft": str(resolved)})
    return 0


# ---------------------------------------------------------------- check

def cmd_check(args: argparse.Namespace) -> int:
    root = check_root(args)
    run_dir = need_run(root, args.run) if args.run is not None else None
    flow = need_flow(args.flow)
    surface = need_surface(args.surface)
    target = need_target(args.target)
    judge = Judge(root, load_state(root), args.run, flow)
    decision = judge.decide(target, args.cls, surface)
    if run_dir is not None:
        log(run_dir, "action.check", verdict=decision.verdict, reason=decision.reason, target=redact_text(target),
            target_id=decision.target_id, flow=flow, **{"class": args.cls}, **drop_none({"surface": surface}))
    emit(decision.to_json())
    return VERDICT_EXIT[decision.verdict]


# ---------------------------------------------------------------- run

EGRESS_PROXY_PORT = 3128


def _own_egress_proxy(run_id: Optional[str]) -> Tuple[str, ...]:
    """The two spellings of the egress proxy that the wrappers of this run start (`egress.py`): `http://qa-<run>-egress:3128`, with
    or without one trailing slash, and nothing else (another run, another port, `https`, a path, user-info, a query and any other
    case do not match). A tool's own proxy option names it on the command line; it is not a target and no scope can list it."""
    if run_id is None or paths.RUN_ID_RE.fullmatch(run_id) is None:
        return ()
    base = "http://qa-%s-egress:%d" % (run_id, EGRESS_PROXY_PORT)
    return (base, base + "/")


_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def _scope_origins(scope: Scope) -> "frozenset[Tuple[str, int]]":
    """The `(host, port)` of every origin the scope lists for a proxy to let through: the `backends` of its app targets and its `third_party` origins (what `traffic_cmd.allow_pairs` draws from)."""
    from urllib.parse import urlsplit
    found = set()
    texts = [origin for t in scope.targets if t.kind == "app" for origin in t.backends] + list(scope.third_party)
    for text in texts:
        try:
            parts = urlsplit(text)
            host, port = parts.hostname, parts.port or _DEFAULT_PORTS.get(parts.scheme.lower())
        except ValueError:
            continue
        if host and port:
            found.add((host.lower(), port))
    return frozenset(found)


def _mitm_context(judge: Judge) -> Optional[tools.MitmContext]:
    """Which project and run the gate judges for, with the origins of the scope: the capture proxy of the plugin reads as `observe` only inside its own run's session folder."""
    scope = judge.state.scope
    if judge.run_id is None or scope is None:
        return None
    return tools.MitmContext(str(judge.root), judge.run_id, _scope_origins(scope))


_SCHEME_WORD_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://(.*)", re.DOTALL)
_SCOPE_SCHEMES = ("http", "https", "ws", "wss")
_SCHEME_PORTS = {"ftp": 21, "ftps": 990, "sftp": 22, "ssh": 22, "telnet": 23, "gopher": 70, "ldap": 389, "ldaps": 636, "smb": 445}       # the port a client of that scheme uses when the URL names none


def _with_default_port(scheme: str, rest: str) -> str:
    """`rest` (what follows `scheme://`) with the scheme's own default port in its authority when it names none, so that a scope line `http://host` (port 80) does not cover `ftp://host` (port 21). A scheme
    with no entry in `_SCHEME_PORTS` is left as it is; a port that is written, a bracketed IPv6 literal and a user name in front of the host are read as a URL reads them."""
    port = _SCHEME_PORTS.get(scheme.lower())
    if port is None:
        return rest
    end = len(rest)
    for mark in "/?#":
        found = rest.find(mark)
        if found != -1:
            end = min(end, found)
    authority, tail = rest[:end], rest[end:]
    hostport = authority.rpartition("@")[2]
    if hostport.startswith("["):
        after = hostport.partition("]")[2]
        has_colon, written = after.startswith(":"), after[1:]
    else:
        has_colon, written = ":" in hostport, hostport.rpartition(":")[2]
    if has_colon and written:
        return rest                                                  # a port that is written stays as it is
    if has_colon:
        authority = authority[:-1]                                   # an empty port (`host:`) is no port: the client uses the scheme's own
    return "%s:%d%s" % (authority, port, tail)


def _judged_candidate(candidate: str) -> Tuple[Optional[str], Optional[str]]:
    """`(the text to judge, a refusal reason)` for one URL of the command line. A URL of another scheme (`ftp://`, `sftp://`, `ldap://`, `smb://`, ...) is judged by its host, as an `http://` URL
    with the same host and port is, where a port the URL does not write is the scheme's own (`_SCHEME_PORTS`: `ftp://host` is port 21, so a scope line `http://host` does not cover it); `file:` is refused for every command (`unsupported-scheme`: any program that reads a URL reads this machine's files, which no scope line covers; `_gate` lets the
    tool argument of an MCP Inspector call through before it asks); a URL with no host (`unix:///path`, `ftp://`) names no network host and is not judged."""
    if candidate[:5].lower() == "file:":
        return None, "unsupported-scheme"
    found = _SCHEME_WORD_RE.fullmatch(candidate)
    if found is None or found.group(1).lower() in _SCOPE_SCHEMES:
        return candidate, None
    rest = found.group(2)
    if not rest or rest[0] in "/?#":
        return None, None
    return "http://" + _with_default_port(found.group(1), rest), None


def _gate(judge: Judge, cmd: Sequence[str], target: str, cls: str,
          surface: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[Decision]]:
    """`(refusal, None)` when the command may not start, else `(None, the allowing decision)`. `surface` only picks the platform of an `app:ID` target."""
    if cls not in CLASSES:
        return judge.decide(target, cls).to_json(), None
    tool = tools.tool_of(cmd)
    if _guard_recursion(cmd):
        return {"verdict": "deny", "reason": "guard-recursion", "tool": tool}, None
    if tool in tools.SHELLS:
        return {"verdict": "deny", "reason": "shell-wrapper", "tool": tool}, None
    if tools.driver_code_word(cmd) is not None:       # Node-side code of the browser driver is outside the browser policy
        return {"verdict": "deny", "reason": "driver-code", "tool": tool}, None
    needed = tools.required_class(cmd, _mitm_context(judge))
    if needed is not None and not tools.class_covers(cls, needed):
        return {"verdict": "deny", "reason": "class-too-low", "tool": tool, "required_class": needed}, None
    decision = judge.decide(target, cls, surface)
    if decision.verdict != "allow":
        return decision.to_json(), None
    own_proxy = _own_egress_proxy(judge.run_id)
    inspector_data: Optional[FrozenSet[int]] = None
    for index, candidate in _argv_targets(cmd):
        if candidate in own_proxy:               # the run's own proxy is infrastructure the wrapper started, not a target
            continue
        if candidate[:5].lower() == "file:":
            if inspector_data is None:
                inspector_data = tools.inspector_data_indexes(cmd)
            if index in inspector_data:          # the MCP path-traversal probe sends a `file://` canary to the server under test as a tool argument
                continue
        judged, why = _judged_candidate(candidate)
        if why is not None:
            return {"verdict": "deny", "reason": "argv-out-of-scope", "argument": redact_text(candidate),
                    "argument_index": index, "argument_reason": why}, None
        if judged is None:
            continue
        inner = judge.decide(judged, cls)
        if inner.verdict != "allow":
            refusal = {"verdict": "deny", "reason": "argv-out-of-scope", "argument": redact_text(candidate),
                       "argument_index": index, "argument_reason": inner.reason}
            if inner.detail is not None:
                refusal["argument_detail"] = inner.detail
            return refusal, None
    return None, decision


def _refuse(run_dir: Path, base: Dict[str, Any], payload: Dict[str, Any]) -> int:
    extra = {k: v for k, v in payload.items() if k not in ("reason", "target_id", "env")}
    log(run_dir, "action.refused", reason=payload["reason"], **{**base, **drop_none({"target_id": payload.get("target_id")}), **extra})
    sys.stderr.write(json.dumps(payload) + "\n")
    return 125


def cmd_run(args: argparse.Namespace) -> int:
    root = check_root(args)
    run_dir = need_run(root, args.run)
    flow = need_flow(args.flow)
    surface = need_surface(args.surface)
    target = need_target(args.target)
    cmd = list(args.command)
    if not cmd or cmd[0] != "--" or len(cmd) < 2:
        raise Exit(2, "put the command after --")
    cmd = cmd[1:]
    timeout = parse_number(args.timeout, "--timeout", positive=True) if args.timeout is not None else None
    cls = args.cls
    judge = Judge(root, load_state(root), args.run, flow)
    tool = tools.tool_of(cmd)
    shown = redact_argv(cmd)
    base = {"class": cls, "target": redact_text(target), "flow": flow, "surface": surface, "tool": tool, "argv": shown}

    refusal, decision = _gate(judge, cmd, target, cls, surface)
    if refusal is not None or decision is None:
        return _refuse(run_dir, base, refusal or {"verdict": "deny", "reason": "out-of-scope"})
    if decision.target_id is None:                       # third-party observe
        key, rate = "third-party", DEFAULT_RATE
    else:
        scope = judge.state.scope
        rate = next((t.rate for t in (scope.targets if scope else ()) if t.id == decision.target_id), DEFAULT_RATE)
        key = decision.target_id
    try:
        bucket.take(bucket.state_dir(root, args.run), key, rate.rps, rate.burst)
    except (bucket.RateLimitTimeout, LockTimeout) as exc:
        return _refuse(run_dir, base, {"verdict": "deny", "reason": "rate-limited", "target_id": decision.target_id,
                                       "detail": str(exc)})
    approval_id = judge.approval_ids.get((decision.target_id or "", cls))
    start = log(run_dir, "action.start", approval=approval_id, target_id=decision.target_id, **base)
    began = time.monotonic()
    code, extra = _execute(cmd, timeout, no_stdin=tools.names_httpie_client(cmd))      # an httpie-family client sends what it finds on standard input as the body of the request
    reported = code
    if code in GUARD_RANGE and not extra.get("timed_out") and not extra.get("error"):
        # The command itself exited with a number the guard keeps for its own answers: `docker run` exits 125 for an engine error
        # (the same number as a refusal), 126 and 127 for a container command it could not run, and `timeout` 124. The guard's own
        # 124, 126 and 127 carry `timed_out` or `error`; a refusal never gets here. The ledger keeps the real code.
        extra = {"tool_exit_code": code, "reported_exit": EXIT_TOOL_RESERVED}
        reported = EXIT_TOOL_RESERVED
    try:
        log(run_dir, "action.end", start_seq=start["seq"], exit_code=code,
            duration_s=round(time.monotonic() - began, 3), **extra)
    except Exit as exc:
        sys.stderr.write("qa_guard: %s\n" % exc.message)
    return reported


# ---------------------------------------------------------------- approvals and ownership

def cmd_approve_grant(args: argparse.Namespace) -> int:
    root = check_root(args)
    run_dir = need_run(root, args.run)
    target_id = need_id(args.target_id)
    cls = need_class(args.cls)
    flow = need_flow(args.flow)
    ttl = parse_uint(args.ttl_minutes, "--ttl-minutes") if args.ttl_minutes is not None else approvals.DEFAULT_TTL_MINUTES
    if ttl < 1:
        raise Exit(2, "--ttl-minutes must be at least 1")
    scope = need_scope(root)
    if target_id not in [t.id for t in scope.targets]:
        raise Exit(4, "the scope has no target with this id")
    try:
        granted = approvals.grant(paths.approvals_dir(root), run_id=args.run, target_id=target_id, action_class=cls,
                                  flow=flow or "", answer=args.answer, scope_sha256=scope.sha256, ttl_minutes=ttl)
    except ValueError as exc:
        raise Exit(2, str(exc))
    try:
        log(run_dir, "approval.granted", approval=granted.id, target_id=target_id, flow=flow, answer=granted.answer,
            expires_at=granted.expires_at, scope_sha256=scope.sha256, **{"class": cls})
    except Exit:
        try:
            os.unlink(str(paths.approvals_dir(root) / (granted.id + ".json")))
        except OSError:
            pass
        raise
    emit(granted.to_json())
    return 0


def cmd_approve_list(args: argparse.Namespace) -> int:
    root = check_root(args)
    if args.run is not None:
        need_run(root, args.run)
    found = approvals.list_all(paths.approvals_dir(root))
    emit([a.to_json() for a in found if args.run is None or a.run_id == args.run])
    return 0


def cmd_ownership_verify(args: argparse.Namespace) -> int:
    root = check_root(args)
    run_dir = need_run(root, args.run) if args.run is not None else None
    target_id = need_id(args.target_id)
    scope = need_scope(root)
    target = next((t for t in scope.targets if t.id == target_id), None)
    if target is None:
        raise Exit(4, "the scope has no target with this id")
    if target.env == "local":
        sys.stdout.write("not needed: %s is a local target\n" % target.id)
        return 0
    proof = ownership.check(target)
    ownership.save_proof(paths.cache_dir(root) / "ownership.json", proof)
    if run_dir is not None:
        log(run_dir, "ownership.verified" if proof.ok else "ownership.failed", target_id=target.id,
            method=proof.method, token_sha256=proof.token_sha256, detail=proof.detail)
    emit(proof.to_json())
    return 0 if proof.ok else 4


# ---------------------------------------------------------------- backoff and ledger

def cmd_backoff(args: argparse.Namespace) -> int:
    root = check_root(args)
    run_dir = need_run(root, args.run)
    target_id = need_id(args.target_id)
    if args.seconds is not None:
        seconds, source = parse_number(args.seconds, "--seconds"), "seconds"
    elif args.retry_after is not None:
        try:
            seconds = bucket.parse_retry_after(args.retry_after, now=time.time())
        except ValueError:
            raise Exit(2, "--retry-after is neither seconds nor an HTTP date")
        source = "retry-after"
    else:
        found = bucket.parse_flood_wait(args.flood_wait)
        if found is None:
            raise Exit(2, "--flood-wait names no number of seconds")
        seconds, source = found, "flood-wait"
    seconds = min(seconds, float(MAX_SECONDS))
    until = bucket.backoff(bucket.state_dir(root, args.run), target_id, seconds)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))
    log(run_dir, "backoff", target_id=target_id, seconds=seconds, source=source, blocked_until=stamp)
    emit({"target_id": target_id, "seconds": seconds, "blocked_until": stamp})
    return 0


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def _reject_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(text)
    return value


def _parse_detail(text: str) -> Dict[str, Any]:
    try:
        detail = json.loads(text, parse_constant=_reject_constant, parse_float=_reject_float)
    except (ValueError, RecursionError):
        raise Exit(2, "--detail must be a JSON object")
    if not isinstance(detail, dict):
        raise Exit(2, "--detail must be a JSON object")
    try:
        if len(json.dumps(detail, ensure_ascii=False).encode("utf-8")) > MAX_DETAIL_BYTES:
            raise Exit(2, "--detail is larger than %d bytes" % MAX_DETAIL_BYTES)
    except (RecursionError, ValueError):
        raise Exit(2, "--detail must be a JSON object")
    return detail


def cmd_ledger_append(args: argparse.Namespace) -> int:
    root = check_root(args)
    run_dir = need_run(root, args.run)
    if args.event in GUARD_EVENTS:
        raise Exit(2, "%s is written only by the guard's own commands" % args.event)
    if args.event not in AGENT_EVENTS:
        raise Exit(2, "event must be one of %s" % ", ".join(AGENT_EVENTS))
    fields: Dict[str, Any] = {}
    if args.surface is not None:
        fields["surface"] = need_surface(args.surface)
    if args.model is not None:
        if not args.model or len(args.model) > 200 or any(ord(c) < 32 or ord(c) == 127 for c in args.model):
            raise Exit(2, "--model must be 1 to 200 printable characters")
        fields["model"] = args.model
    if args.tokens is not None:
        fields["tokens"] = parse_uint(args.tokens, "--tokens")
    if args.count is not None:
        fields["count"] = parse_uint(args.count, "--count")
    if args.usd is not None:
        fields["usd"] = parse_number(args.usd, "--usd")
    if args.eur is not None:
        fields["eur"] = parse_number(args.eur, "--eur")
    if args.detail is not None:
        fields["detail"] = _parse_detail(args.detail)
    emit(log(run_dir, args.event, **fields))
    return 0


def cmd_ledger_verify(args: argparse.Namespace) -> int:
    run_dir = need_run(check_root(args), args.run)
    result = ledger.verify(run_dir / "ledger.jsonl")
    emit({"ok": result.ok, "entries": result.entries, "bad_seq": result.bad_seq, "message": result.message})
    return 0 if result.ok else 5


# ---------------------------------------------------------------- doctor

def _lock_selftest() -> str:
    """Take a lock in a scratch directory and prove a second taker is kept out while it is held."""
    try:
        with tempfile.TemporaryDirectory(prefix="deep-qa-doctor-") as scratch:
            probe = Path(scratch) / "probe"
            with locked(probe):
                try:
                    with locked(probe, timeout_s=0.05):
                        return "failed: a second lock was granted while the first was held"
                except LockTimeout:
                    pass
            with locked(probe, timeout_s=1.0):
                pass
    except (OSError, LockTimeout) as exc:
        return "failed: %s" % (type(exc).__name__,)
    return "ok"


def _ledger_state(run_dir: Path) -> Dict[str, Any]:
    path = run_dir / "ledger.jsonl"
    try:
        if not path.exists():
            return {"ledger": "absent", "entries": 0}
        result = ledger.verify(path)
    except Exception as exc:    # one unreadable run must not hide the others
        return {"ledger": "broken", "entries": 0, "message": "cannot read the ledger: %s" % type(exc).__name__}
    if result.ok:
        return {"ledger": "intact", "entries": result.entries}
    return {"ledger": "broken", "entries": result.entries, "bad_seq": result.bad_seq, "message": result.message}


def cmd_doctor(args: argparse.Namespace) -> int:
    root = check_root(args)
    state = load_state(root)
    runs: List[Dict[str, Any]] = []
    try:
        names = sorted(os.listdir(str(paths.runs_dir(root))))
    except OSError:
        names = []
    for name in names:
        directory = paths.runs_dir(root) / name
        if paths.RUN_ID_RE.fullmatch(name) and directory.is_dir():
            runs.append(dict(run=name, **_ledger_state(directory)))
    dns = "dig" if shutil.which("dig") else "nslookup" if shutil.which("nslookup") else "none"
    scope_info: Dict[str, Any] = {"status": state.status, "errors": state.errors}
    if state.scope is not None:
        scope_info["targets"] = len(state.scope.targets)
    emit({"schema": "deep-qa/guard-doctor@1", "python": "%d.%d.%d" % sys.version_info[:3], "scope": scope_info,
          "runs": runs, "dns_tool": dns, "lock_selftest": _lock_selftest()})
    broken = any(r["ledger"] == "broken" for r in runs)
    return 5 if state.status == "invalid" or broken else 0


# ---------------------------------------------------------------- parser and entry point

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qa_guard", allow_abbrev=False,
                                     description="Guard for deep QA runs: scope, approvals, rate limits, ledger.")
    parser.add_argument("--root", default=".", help="project under test; .deep-qa/ lives under it (default: current directory)")
    top = parser.add_subparsers(dest="command_name", required=True, metavar="COMMAND")

    def sub(group: Any, name: str, func: Any, help: str) -> argparse.ArgumentParser:
        p = group.add_parser(name, help=help, allow_abbrev=False)
        p.set_defaults(func=func)
        return p

    scope_p = top.add_parser("scope", help="validate, show, confirm or draft scope.yml", allow_abbrev=False)
    scope_sub = scope_p.add_subparsers(dest="scope_name", required=True, metavar="ACTION")
    p = sub(scope_sub, "validate", cmd_scope_validate, "parse scope.yml and print its errors and warnings")
    p.add_argument("--file", help="validate this .yml file inside the project's .deep-qa folder (a draft, say) in place of scope.yml; "
                   "it writes nothing and is never the scope for confirm, run or check")
    p = sub(scope_sub, "show", cmd_scope_show, "print the normalised scope: JSON, or text for the human to read")
    p.add_argument("--format", choices=("json", "text"), default="json")
    p = sub(scope_sub, "confirm", cmd_scope_confirm, "record the human's yes to this scope for one run")
    p.add_argument("--run", required=True)
    p.add_argument("--answer", required=True, help="the human's own words")
    p = sub(scope_sub, "draft", cmd_scope_draft, "write a draft scope from detected surfaces")
    p.add_argument("--surfaces", required=True, help="JSON file of detected surfaces")
    p.add_argument("--out", help="a new .yml file inside the project's .deep-qa folder, outside approvals, runs and "
                   "cache (default .deep-qa/scope.draft.yml, rewritten each time); never scope.yml")

    p = sub(top, "check", cmd_check, "decide whether an action may run: exit 0 allow, 3 ask, 4 deny")
    p.add_argument("--target", required=True)
    p.add_argument("--class", dest="cls", required=True, help="one of: %s" % ", ".join(CLASSES))
    p.add_argument("--run")
    p.add_argument("--flow")
    p.add_argument("--surface")

    p = sub(top, "run", cmd_run, "check an action, then run a command under it, rate-limited and logged")
    p.add_argument("--target", required=True)
    p.add_argument("--class", dest="cls", required=True, help="one of: %s" % ", ".join(CLASSES))
    p.add_argument("--run", required=True)
    p.add_argument("--surface", required=True)
    p.add_argument("--flow")
    p.add_argument("--timeout", help="seconds before the tool is stopped (exit 124)")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARGS...]")

    approve_p = top.add_parser("approve", help="record or list human approvals", allow_abbrev=False)
    approve_sub = approve_p.add_subparsers(dest="approve_name", required=True, metavar="ACTION")
    p = sub(approve_sub, "grant", cmd_approve_grant, "record the human's approval of one flow on one target")
    p.add_argument("--run", required=True)
    p.add_argument("--target-id", required=True)
    p.add_argument("--class", dest="cls", required=True)
    p.add_argument("--flow", required=True)
    p.add_argument("--answer", required=True, help="the human's own words")
    p.add_argument("--ttl-minutes")
    p = sub(approve_sub, "list", cmd_approve_list, "print approvals as JSON")
    p.add_argument("--run")

    own_p = top.add_parser("ownership", help="prove that the target is the human's", allow_abbrev=False)
    own_sub = own_p.add_subparsers(dest="ownership_name", required=True, metavar="ACTION")
    p = sub(own_sub, "verify", cmd_ownership_verify, "check the ownership token and cache the proof")
    p.add_argument("--target-id", required=True)
    p.add_argument("--run")

    p = sub(top, "backoff", cmd_backoff, "block a target's bucket after a 429 or a flood wait")
    p.add_argument("--run", required=True)
    p.add_argument("--target-id", required=True)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--seconds")
    group.add_argument("--retry-after", help="a Retry-After header value")
    group.add_argument("--flood-wait", help="a flood-wait message such as FLOOD_WAIT_120")

    ledger_p = top.add_parser("ledger", help="append to or verify a run's ledger", allow_abbrev=False)
    ledger_sub = ledger_p.add_subparsers(dest="ledger_name", required=True, metavar="ACTION")
    p = sub(ledger_sub, "append", cmd_ledger_append, "add an agent event: %s" % ", ".join(AGENT_EVENTS))
    p.add_argument("--run", required=True)
    p.add_argument("--event", required=True)
    p.add_argument("--surface")
    p.add_argument("--model")
    p.add_argument("--tokens")
    p.add_argument("--usd")
    p.add_argument("--eur")
    p.add_argument("--count")
    p.add_argument("--detail", help="a JSON object")
    p = sub(ledger_sub, "verify", cmd_ledger_verify, "check the hash chain: exit 0 intact, 5 broken")
    p.add_argument("--run", required=True)

    sub(top, "doctor", cmd_doctor, "report scope, ledgers, DNS tool and the lock self-test as JSON")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        return int(args.func(args))
    except Exit as exc:
        if exc.message:
            sys.stderr.write("qa_guard: %s\n" % exc.message)
        return exc.code
    except (OSError, LockTimeout) as exc:
        sys.stderr.write("qa_guard: cannot read or write state: %s\n" % (type(exc).__name__,))
        return 5


if __name__ == "__main__":
    sys.exit(main())
