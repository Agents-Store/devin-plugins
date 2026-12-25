"""The scope model and the guard's decision: may this action run against this target?

Standard library only. `parse_scope` reads the human-written `.deep-qa/scope.yml` and fails
closed: a structural mistake raises ScopeError; a mistake inside one target drops that target
alone and records the reason in `Scope.errors`. `decide` then judges a target string and an
action class against the scope, and takes the strictest verdict when several targets match.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import paths
import scope_yaml
import targets as _targets
from targets import (APP_PLATFORMS, CLASSES, DEFAULT_RATE, ENVS, KINDS, LAUNCH_KEYS, LEVELS, MAX_BURST, MAX_RPS, SENTINEL, Ownership,  # noqa: F401
                     Parsed, Rate, Target, TargetError)
# the moved public helpers, under their old import path as well
from targets import (check_path, effective_port, is_ip, is_local_match, is_number, norm_host, parse_bare, parse_ownership,  # noqa: F401
                     miss_reason, parse_rate, parse_target, parse_url, reject_chars, same_origin, scope_parse, target_matches, validate_match)

# The moved names keep their old private spellings here, so the code below reads as before.
_SCHEMES = _targets._SCHEMES
_Parsed = _targets.Parsed
_reject_chars = _targets.reject_chars
_norm_host = _targets.norm_host
_check_path = _targets.check_path
_parse_url = _targets.parse_url
_parse_bare = _targets.parse_bare
_parse_target = _targets.parse_target
_effective_port = _targets.effective_port
_same_origin = _targets.same_origin
_scope_parse = _targets.scope_parse
_target_matches = _targets.target_matches
_is_number = _targets.is_number
_validate_match = _targets.validate_match
_is_ip = _targets.is_ip
_parse_rate = _targets.parse_rate
_parse_ownership = _targets.parse_ownership

VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")      # `${NAME}` in a role field or a target match
_VAR_RE = VAR_RE                                          # the old private spelling
_VAR_ONLY_RE = re.compile(r"^\$\{[A-Z_][A-Z0-9_]*\}$")
_TARGET_KEYS = frozenset(("id", "kind", "match", "env", "classes", "rate", "ownership", "platform", "backends") + LAUNCH_KEYS)
_APP_ONLY_KEYS = ("platform", "backends")
_TOP_KEYS = frozenset(("version", "project", "capability_level", "lease_budget_eur", "targets",
                       "third_party", "roles"))
_RANK = {"allow": 0, "ask": 1, "deny": 2}


class ScopeError(ValueError):
    """The scope file is structurally invalid; nothing in it can be trusted."""


@dataclass(frozen=True)
class Scope:
    version: int
    project: str
    capability_level: str
    lease_budget_eur: float
    targets: Tuple[Target, ...]
    third_party: Tuple[str, ...]
    roles: Tuple[dict, ...]
    sha256: str
    errors: Tuple[str, ...]


@dataclass(frozen=True)
class Decision:
    verdict: str
    reason: str
    target_id: Optional[str]
    env: Optional[str]
    detail: Optional[str] = None            # a fixed phrase, never the target's text: the cause of a `target-unparseable` refusal, the targets tried by an `out-of-scope` one, the targets that cancelled each other's classes in a `class-not-allowed` one; absent from the JSON otherwise

    def to_json(self) -> dict:
        out = {"verdict": self.verdict, "reason": self.reason,
               "target_id": self.target_id, "env": self.env}
        if self.detail is not None:
            out["detail"] = self.detail
        return out


# ---------------------------------------------------------------- scope matching

def match_targets(scope: Scope, target: str) -> List[Target]:
    """Every scope target that covers `target`, in file order. Raises TargetError."""
    parsed = _parse_target(target)
    return [t for t in scope.targets if _target_matches(t, parsed)]


def is_third_party(scope: Scope, target: str) -> bool:
    """True when `target` lies on a declared third-party origin. Raises TargetError."""
    parsed = _parse_target(target)
    for origin in scope.third_party:
        o = _scope_parse(origin)
        if o is not None and _same_origin(o, parsed):
            return True
    return False


# ---------------------------------------------------------------- decision

def _check(callback: Callable[..., bool], *args: Any) -> bool:
    try:
        return bool(callback(*args))
    except Exception:
        return False   # a proof or approval that cannot be checked is not a proof


def _decide_one(scope: Scope, t: Target, cls: str, ownership_ok: Callable[[Target], bool],
                approval_ok: Callable[[Target, str], bool]) -> Decision:
    def make(verdict: str, reason: str) -> Decision:
        return Decision(verdict, reason, t.id, t.env)

    if cls not in t.classes:
        return make("deny", "class-not-allowed")
    if cls == "load" and t.env == "production":
        return make("deny", "load-on-production")
    if (cls in ("active-scan", "exploit") and t.env == "production"
            and not (t.kind == "url" or (t.kind == "host" and "*" not in t.match))):
        return make("deny", "production-needs-named-host")
    if cls in ("active-scan", "exploit") and t.env != "local" and not _check(ownership_ok, t):
        return make("deny", "ownership-unproven")
    if cls == "exploit" and scope.capability_level != "L2":
        return make("deny", "capability-level")
    if ((cls in ("mutate", "active-scan", "exploit") and t.env == "production") or cls == "load"):
        if _check(approval_ok, t, cls):
            return make("allow", "allowed")
        return make("ask", "approval-required")
    return make("allow", "allowed")


_TRIED_SHOWN = 8
_NEAR_MISS = ("the path is outside the target's path", "port differs", "scheme differs", "the platform differs", "host differs", "the host is not under the wildcard",
              "the address is outside the range", "the host is not an IP address", "the name differs", "the match cannot be read", "a different kind of target")      # closest first: what a target that almost covered the address says


def _tried(scope: Scope, parsed: Parsed, surface: Optional[str]) -> Optional[str]:
    """The `detail` of an `out-of-scope` refusal: every target the scope holds (at most 8, then a count) and the part of it that did not cover the address (host, scheme, port, path, range, name or
    platform). Ids come from the scope file (`[a-z0-9-]`) and the reasons are fixed phrases: nothing of the requested address or of a `match` is repeated. When the scope holds more than 8 targets the one
    that came closest (`_NEAR_MISS`, the first of them on a tie) is listed first, so it is never behind the count; up to 8 targets are listed in the scope's order."""
    if not scope.targets:
        return None
    tried = [(t.id, miss_reason(t, parsed, surface)) for t in scope.targets]
    if len(tried) > _TRIED_SHOWN:
        closest = min(range(len(tried)), key=lambda i: (_NEAR_MISS.index(tried[i][1]) if tried[i][1] in _NEAR_MISS else len(_NEAR_MISS), i))
        tried.insert(0, tried.pop(closest))
    shown = ", ".join("%s (%s)" % pair for pair in tried[:_TRIED_SHOWN])
    more = len(tried) - _TRIED_SHOWN
    return "no target covers it; tried " + shown + (" and %d more" % more if more > 0 else "")


def decide(scope: Optional[Scope], target: str, action_class: str, *,
           ownership_ok: Callable[[Target], bool],
           approval_ok: Callable[[Target, str], bool],
           surface: Optional[str] = None) -> Decision:
    """The guard's verdict for one action; `deny` unless the scope plainly allows it.

    `surface` (`android` or `ios`) picks the `app` target of that platform for an `app:ID` target; the caller declares it, like the class."""
    if action_class not in CLASSES:
        return Decision("deny", "unknown-class", None, None)
    if scope is None:
        return Decision("deny", "scope-missing", None, None)
    try:
        parsed = _parse_target(target)
    except TargetError as exc:
        return Decision("deny", "target-unparseable", None, None, str(exc))
    matched = [t for t in scope.targets if _target_matches(t, parsed, surface)]
    if not matched:
        if is_third_party(scope, target):
            if action_class == "observe":
                return Decision("allow", "third-party-observe", None, None)
            return Decision("deny", "third-party-observe-only", None, None)
        return Decision("deny", "out-of-scope", None, None, _tried(scope, parsed, surface))
    best: Optional[Decision] = None
    for t in matched:
        d = _decide_one(scope, t, action_class, ownership_ok, approval_ok)
        if best is None or _RANK[d.verdict] > _RANK[best.verdict]:
            best = d
    assert best is not None
    if len(matched) > 1 and best.verdict == "deny" and best.reason == "class-not-allowed":
        # the weaker of two targets on one address cancels the stronger one's classes: name every target and what it allows (ids are `[a-z0-9-]`, never the target's text)
        best = replace(best, detail="%d targets match; the strictest verdict wins: %s" % (
            len(matched), "; ".join("%s allows %s" % (t.id, ", ".join(t.classes)) for t in matched)))
    return best


def _overlap_key(t: Target) -> Optional[Tuple[str, str]]:
    if t.kind in ("host", "url"):
        return (t.kind, t.match.lower() if t.kind == "host" else t.match)
    if t.kind == "app":
        return ("app", t.match)
    return None


def _same_app_platform(a: Target, b: Target) -> bool:
    return a.platform is None or b.platform is None or a.platform == b.platform


def overlap_warnings(scope: Scope) -> List[str]:
    """One line for each pair of `host` or `url` targets with the same match (and of `app` targets with the same match and the same or no platform)
    whose class sets differ: the strictest verdict wins, so the classes one has and the other lacks are refused. Ids only, never a target's text."""
    out: List[str] = []
    for i, a in enumerate(scope.targets):
        key = _overlap_key(a)
        if key is None:
            continue
        for b in scope.targets[i + 1:]:
            if _overlap_key(b) != key or (key[0] == "app" and not _same_app_platform(a, b)):
                continue
            a_lacks = [c for c in b.classes if c not in a.classes]
            b_lacks = [c for c in a.classes if c not in b.classes]
            if not a_lacks and not b_lacks:
                continue
            parts = []
            if a_lacks:
                parts.append("%s's classes that %s lacks (%s)" % (b.id, a.id, ", ".join(a_lacks)))
            if b_lacks:
                parts.append("%s's classes that %s lacks (%s)" % (a.id, b.id, ", ".join(b_lacks)))
            out.append("targets %s and %s match the same address; the strictest verdict wins, so %s are refused" % (a.id, b.id, " and ".join(parts)))
    return out


# ---------------------------------------------------------------- parsing the scope file


def _resolve_vars(text: str, environ: Mapping[str, str], problems: List[str]) -> str:
    def sub(m: "re.Match[str]") -> str:
        value = environ.get(m.group(1))
        if not value:
            problems.append("variable %s is not set" % m.group(1))
            return m.group(0)
        return value
    return _VAR_RE.sub(sub, text)


def _parse_target_entry(raw: Any, environ: Mapping[str, str], root: Optional[Path] = None) -> Tuple[Optional[Target], List[str]]:
    """(target, []) when valid, else (None, problems). With the project `root`, a `binary` that sits behind a link is refused too."""
    if not isinstance(raw, dict):
        return None, ["not a mapping"]
    problems: List[str] = []
    for key in raw:
        if key not in _TARGET_KEYS:
            problems.append("unknown key %s" % repr(key))
    tid = raw.get("id")
    if not isinstance(tid, str) or paths.ID_RE.fullmatch(tid) is None:
        problems.append("id must match [a-z0-9][a-z0-9-]{0,62}")
    kind = raw.get("kind")
    if kind not in KINDS:
        problems.append("unknown kind %s" % repr(kind))
    env = raw.get("env")
    if env not in ENVS:
        problems.append("unknown env %s" % repr(env))
    classes: List[str] = []
    raw_classes = raw.get("classes")
    if not isinstance(raw_classes, list) or not raw_classes:
        problems.append("classes must be a non-empty list")
    else:
        for c in raw_classes:
            if c in CLASSES and isinstance(c, str):
                classes.append(c)
            else:
                problems.append("unknown class %s" % repr(c))
    match = raw.get("match")
    resolved = ""
    if not isinstance(match, str):
        problems.append("match must be a string")
    else:
        resolved = _resolve_vars(match, environ, problems)
        if "${" in resolved:
            problems.append("malformed variable reference in match")
        elif kind in KINDS and not any(p.startswith("variable ") for p in problems):
            issue = _validate_match(kind, resolved)
            if issue is not None:
                problems.append("malformed match (%s)" % issue)
    if (env == "local" and kind in KINDS and resolved and not problems
            and not _targets.is_local_match(kind, resolved)):
        problems.append("env local needs a loopback, private or reserved-name address")
    rate = _parse_rate(raw.get("rate"), problems)
    ownership = _parse_ownership(raw.get("ownership"), problems)
    platform, backends = _parse_app_fields(raw, kind, environ, problems)
    launch = _targets.parse_launch(raw, kind, problems)
    binary = launch.get("binary")
    if root is not None and binary and not problems:
        issue = _targets.binary_problem(root, binary)
        if issue is not None:
            problems.append(issue)
    if problems:
        return None, problems
    assert isinstance(tid, str) and isinstance(kind, str) and isinstance(env, str)
    if kind == "host" and resolved.startswith("*."):
        resolved = "*." + _norm_host(resolved[2:])[0]          # matched against normalised hosts
    return Target(tid, kind, resolved, env, tuple(classes), rate, ownership, platform, backends, **launch), []


def _parse_backend(entry: Any, environ: Mapping[str, str], problems: List[str], label: str) -> Optional[str]:
    """The origin of one `backends` entry after `${VAR}` resolution (scheme, host and optional port, nothing else), or None with the problem noted."""
    if not isinstance(entry, str) or not entry:
        problems.append("%s must be an origin string" % label)
        return None
    resolved = _resolve_vars(entry, environ, problems)
    if "${" in resolved:
        return None
    try:
        _reject_chars(resolved)
        scheme = resolved.split("://", 1)[0].lower() if "://" in resolved else ""
        if scheme not in _SCHEMES:
            problems.append("%s: the scheme must be one of http, https, ws, wss" % label)
            return None
        parsed = _parse_url(resolved, scheme)
        if parsed.path not in ("", "/") or parsed.extra or "@" in resolved.split("://", 1)[1].split("/", 1)[0]:
            problems.append("%s must be an origin: scheme, host and optional port only" % label)
            return None
    except TargetError as exc:
        problems.append("%s: %s" % (label, exc))
        return None
    return resolved[:-1] if resolved.endswith("/") else resolved       # an origin is kept without its trailing slash


def _parse_app_fields(raw: Dict[str, Any], kind: Any, environ: Mapping[str, str], problems: List[str]) -> Tuple[Optional[str], Tuple[str, ...]]:
    """`platform` and `backends` of an app target. Any other kind refuses both keys."""
    if kind != "app":
        for key in _APP_ONLY_KEYS:
            if key in raw:
                problems.append("%s belongs to an app target only" % key)
        return None, ()
    platform = raw.get("platform")
    if "platform" in raw and (not isinstance(platform, str) or platform not in APP_PLATFORMS):
        problems.append("platform must be one of %s" % ", ".join(APP_PLATFORMS))
        platform = None
    backends: List[str] = []
    if "backends" in raw:
        listed = raw.get("backends")
        if not isinstance(listed, list):
            problems.append("backends must be a list of origins")
        else:
            for n, entry in enumerate(listed):
                origin = _parse_backend(entry, environ, problems, "backends[%d]" % n)
                if origin is not None:
                    backends.append(origin)
    return platform, tuple(backends)


def _backend_covered(targets: List[Target], origin: str) -> bool:
    """Whether a `host` target matches the origin's host, or a `url` target has the origin's scheme, host and port."""
    parsed = _parse_target(origin)
    for t in targets:
        if t.kind == "host" and _target_matches(t, parsed):
            return True
        if t.kind == "url":
            own = _scope_parse(t.match)
            if own is not None and _same_origin(own, parsed):
                return True
    return False


def _parse_third_party(raw: Any, errors: List[str]) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScopeError("third_party must be a list")
    kept: List[str] = []
    for i, entry in enumerate(raw):
        problem: Optional[str] = None
        if not isinstance(entry, str):
            problem = "must be an origin string"
        else:
            try:
                _reject_chars(entry)
                scheme = entry.split("://", 1)[0].lower() if "://" in entry else ""
                if scheme not in _SCHEMES:
                    problem = "scheme must be one of http, https, ws, wss"
                else:
                    parsed = _parse_url(entry, scheme)
                    if parsed.path not in ("", "/") or parsed.extra or "@" in entry.split("://", 1)[1].split("/", 1)[0]:
                        problem = "must be an origin: scheme, host and optional port only"
            except TargetError as exc:
                problem = str(exc)
        if problem is None:
            kept.append(entry)
        else:
            errors.append("third_party[%d]: %s" % (i, problem))
    return tuple(kept)


def _parse_roles(raw: Any) -> Tuple[dict, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ScopeError("roles must be a list")
    roles: List[dict] = []
    for i, role in enumerate(raw):
        if not isinstance(role, dict):
            raise ScopeError("roles[%d] must be a mapping" % i)
        name = role.get("name")
        if not isinstance(name, str) or not name:
            raise ScopeError("roles[%d].name is required" % i)
        for key, value in role.items():
            if key != "name" and not (isinstance(value, str) and _VAR_ONLY_RE.fullmatch(value)):
                raise ScopeError("roles[%d].%s must be a `${NAME}` reference with an upper-case name, never a literal value" % (i, key))
        roles.append(dict(role))
    return tuple(roles)


def parse_scope(text: str, environ: Mapping[str, str], root: Optional[Path] = None) -> Scope:
    """Parse and validate scope text. ScopeError for structural faults; bad targets are
    dropped and listed in `errors`. With the project `root`, a `binary` behind a link is dropped too."""
    try:
        data = scope_yaml.loads(text)
    except scope_yaml.YamlSubsetError as exc:
        raise ScopeError(str(exc))
    if not isinstance(data, dict):
        raise ScopeError("the top level must be a mapping")
    for key in data:
        if key not in _TOP_KEYS:
            raise ScopeError("unknown top-level key %s" % repr(key))
    version = data.get("version")
    if isinstance(version, bool) or version != 1:
        raise ScopeError("version must be 1")
    project = data.get("project", "")
    if not isinstance(project, str):
        raise ScopeError("project must be a string")
    level = data.get("capability_level", "L0")
    if level not in LEVELS:
        raise ScopeError("capability_level must be one of %s" % ", ".join(LEVELS))
    budget = data.get("lease_budget_eur", 0)
    if not _is_number(budget) or budget < 0:
        raise ScopeError("lease_budget_eur must be a non-negative number")
    raw_targets = data.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ScopeError("targets must be a non-empty list")
    seen: set = set()
    for entry in raw_targets:
        tid = entry.get("id") if isinstance(entry, dict) else None
        if isinstance(tid, str):
            if tid in seen:
                raise ScopeError("duplicate target id %s" % repr(tid))
            seen.add(tid)
    errors: List[str] = []
    targets: List[Target] = []
    for i, entry in enumerate(raw_targets):
        target, problems = _parse_target_entry(entry, environ, root)
        if target is not None:
            targets.append(target)
            continue
        label = entry.get("id") if isinstance(entry, dict) and isinstance(entry.get("id"), str) else "?"
        for problem in problems:
            errors.append("targets[%d] (%s): %s" % (i, label, problem))
    kept: List[Target] = []
    for t in targets:                                 # an app's backends must each be named by the scope itself
        missing = [origin for origin in t.backends if not _backend_covered(targets, origin)]
        for origin in missing:
            errors.append("targets (%s): backend %s is not covered by a url or host target of the scope" % (t.id, origin))
        if not missing:
            kept.append(t)
    targets = kept
    third_party = _parse_third_party(data.get("third_party"), errors)
    roles = _parse_roles(data.get("roles"))
    return Scope(1, project, level, float(budget), tuple(targets), third_party, roles,
                 hashlib.sha256(text.encode("utf-8")).hexdigest(), tuple(errors))


def load_scope(path: Path, environ: Mapping[str, str], root: Optional[Path] = None) -> Optional[Scope]:
    """The scope at `path`, or None when the file does not exist."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ScopeError("cannot read the scope file: %s" % exc.strerror)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ScopeError("the scope file is not valid UTF-8")
    return parse_scope(text, environ, root)


# ---------------------------------------------------------------- views and drafts

def public_view(scope: Scope) -> dict:
    """The normalised scope as plain JSON types. Role values stay as their `${NAME}` text."""
    targets = []
    for t in scope.targets:
        targets.append({
            "id": t.id, "kind": t.kind, "match": t.match, "env": t.env, "classes": list(t.classes),
            "rate": {"rps": t.rate.rps, "burst": t.rate.burst},
            "ownership": None if t.ownership is None else {"method": t.ownership.method, "token": t.ownership.token},
            **({"platform": t.platform, "backends": list(t.backends)} if t.kind == "app" else {}),
            **({"run": list(t.run), "transport": t.transport, "service": t.service, "binary": t.binary, "port": t.port, "path": t.path}
               if t.kind in _targets.LAUNCH_KINDS else {}),
            **({"network": t.network} if t.network is not None else {}),
        })
    return {"version": scope.version, "project": scope.project, "capability_level": scope.capability_level,
            "lease_budget_eur": scope.lease_budget_eur, "targets": targets,
            "third_party": list(scope.third_party), "roles": [dict(r) for r in scope.roles],
            "errors": list(scope.errors), "sha256": scope.sha256}


_DRAFT_HEADER = """# Draft scope - generated from the detected surfaces. A human reviews and edits it,
# then saves it as .deep-qa/scope.yml. Nothing is tested until that file exists.
#
# classes (what an action may do):
#   observe      read only
#   mutate       change state of the system under test
#   active-scan  send probing traffic
#   exploit      prove a vulnerability (needs capability_level L2)
#   load         generate load (always needs approval; never on production)
# exploit on production needs a named host, proof of ownership, level L2 and the human's approval of each action.
# env: local, staging or production
# capability_level: L0 (default), L1 or L2
#
# rate: a local host is drafted with {rps: 5, burst: 10}, because the default of 2 a second and a burst of 5 makes a scanner run slow.
# On a sandbox this may be raised to 10 a second at most. If you change a target's env to staging or production, lower its rate to 2 or less.
#
# An mcp or cli target says how its program starts: `run` is the argument list (never a shell line) and `service`
# (a Compose service) or `binary` (a path inside the project) says where the program is. Replace every CHANGE-ME:
# a scope that still holds one is unconfirmed, and nothing runs against it.
# An mcp target with `transport: http` reaches an endpoint a web app serves from a route: name its `service` and `port`.
#
# Credentials are references only, resolved from the environment at run time. Name them without the DEEP_QA_ prefix
# (that prefix is this plugin's own, and `remote.py secrets` never sends it to a rented machine):
# roles:
#   - name: admin
#     username: ${QA_ADMIN_USER}
#     secret: ${QA_ADMIN_PASSWORD}
"""


def _plain_id(value: Any) -> Optional[str]:
    if isinstance(value, str) and value and not any(c.isspace() or ord(c) < 0x20 for c in value):
        return value
    return None


_PLAIN_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _launch_name(kind: str, value: Any) -> Optional[str]:
    """A detected name of an mcp server or a CLI, when it is one the scope would accept as a match."""
    text = _plain_id(value)
    return text if text is not None and _targets.validate_match(kind, text) is None else None


def _route_path(value: Any) -> Optional[str]:
    """The URL path of an MCP endpoint that a route serves, when it is one the scope would accept (a dynamic segment arrives as `CHANGE-ME`, and stays unconfirmed)."""
    if not isinstance(value, str):
        return None
    probe = value.replace(_targets.SENTINEL, "x")
    return value if _targets.valid_http_path(probe) else None


def _spec_paths(entries: List[Dict[str, Any]]) -> List[str]:
    """The URL paths at which a route serves the OpenAPI document, each one the scope's path rule accepts."""
    found: List[str] = []
    for e in entries:
        ids = e.get("ids") if isinstance(e.get("ids"), dict) else {}
        value = ids.get("openapi_path") if e.get("surface") == "api" else None
        if isinstance(value, str) and _targets.valid_http_path(value) and value not in found:
            found.append(value)
    return found


SANDBOX_RPS, SANDBOX_BURST = 5, 10              # the rate drafted on a local request target; the owner's ceiling for a sandbox is 10 a second
_RATE_KINDS = ("host", "url")


def draft_text(surfaces: dict) -> str:
    """A conservative scope draft for the detected surfaces: level L0, local targets only,
    never `exploit`, never `production`."""
    entries = [e for e in surfaces.get("surfaces", []) if isinstance(e, dict)]
    found = {e.get("surface") for e in entries}
    project = surfaces.get("project")
    targets: List[Dict[str, Any]] = []
    used: set = set()
    launched: set = set()
    http_names = {("mcp", _launch_name("mcp", (e.get("ids") or {}).get("mcp")) or "${DEEP_QA_MCP_NAME}") for e in entries
                  if e.get("surface") == "mcp" and isinstance(e.get("ids"), dict) and _route_path((e.get("ids") or {}).get("mcp_path")) is not None}

    def add(base: str, kind: str, match: str, classes: List[str], **extra: Any) -> None:
        tid, n = base, 1
        while tid in used:
            n += 1
            tid = "%s-%d" % (base, n)
        used.add(tid)
        if kind in _RATE_KINDS:
            extra = {"rate": scope_yaml.FlowMap(rps=SANDBOX_RPS, burst=SANDBOX_BURST), **extra}
        targets.append({"id": tid, "kind": kind, "match": match, "env": "local", "classes": classes, **extra})

    if found & {"web", "api", "mcp"}:
        add("local-host", "host", "localhost", ["observe", "mutate", "active-scan"])
        add("local-ip", "host", "127.0.0.1", ["observe", "mutate", "active-scan"])
    if "android" in found and not found & {"web", "api", "mcp"}:
        # the host loopback: what `mitmdump --listen-host` names, judged like any argv target. A draft that already holds the `local-ip` target
        # (the same host, with a superset of classes) does not get a second, weaker target there: the strictest verdict of the matching targets
        # wins, and it would refuse every active scan on 127.0.0.1
        add("device-loopback", "host", "127.0.0.1", ["observe", "mutate"])
    for e in entries:
        surface = e.get("surface")
        ids = e.get("ids") if isinstance(e.get("ids"), dict) else {}
        if surface in ("android", "ios"):
            # Monkey is an active scan of the user's own app; there is no such tool for iOS
            add("%s-app" % surface, "app", _plain_id(ids.get(surface)) or "${DEEP_QA_APP_ID}",
                ["observe", "mutate", "active-scan"] if surface == "android" else ["observe", "mutate"], platform=surface, backends=[])
        elif surface == "telegram":
            add("telegram-bot", "bot", "${DEEP_QA_BOT_USERNAME}", ["observe", "mutate"])
        elif surface in ("mcp", "cli"):
            # the program is started by data the human supplies: the placeholders keep the scope unconfirmed until they edit them
            key = "mcp" if surface == "mcp" else "cli"
            name = _launch_name(surface, ids.get(key)) or (_launch_name(surface, e.get("bin")) if surface == "cli" else None)
            name = name or "${DEEP_QA_%s_NAME}" % key.upper()
            mcp_path = _route_path(ids.get("mcp_path")) if surface == "mcp" else None
            if mcp_path is None and (surface, name) in http_names:
                continue                             # the same server is served by a route: the http target below is the draft of it
            if (surface, name) in launched:
                continue
            launched.add((surface, name))
            if mcp_path is not None:
                # an endpoint served by a route of a web app: reached over http; the service and its port are the human's to fill in
                add(surface, surface, name, ["observe", "mutate", "active-scan"], transport="http", service=_targets.SENTINEL,
                    port=_targets.SENTINEL, path=mcp_path)
                if "canary" not in used:
                    # the `ssrf` probe of mcp-qa sends the server URLs on the listener alias `deep-qa-canary`; without a target for it every one of those calls is refused
                    add("canary", "host", _targets.CANARY_HOST, ["observe", "active-scan"])
                continue
            add(surface, surface, name, ["observe", "mutate", "active-scan"] if surface == "mcp" else ["observe", "mutate"],
                run=[_targets.SENTINEL], service=_targets.SENTINEL)
    name = project if isinstance(project, str) and project else "my-project"
    if _PLAIN_NAME_RE.fullmatch(name) is None:
        name = scope_yaml.ForcedQuotes(name)                 # anything but a plain name is written in quotes
    doc = {"version": 1, "project": name,
           "capability_level": "L0", "lease_budget_eur": 0, "third_party": [], "roles": [], "targets": targets}
    hints = "".join(
        "# api: a route of the project serves its OpenAPI document at %s. Fetch it from the running stack at that path; never read it from a file.\n" % url
        for url in _spec_paths(entries))
    return _DRAFT_HEADER + hints + "\n" + scope_yaml.dumps(doc)
