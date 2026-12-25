"""Target strings and the per-target value types of the scope model.

Standard library only. `parse_target` reads a target string as a client would reach it,
`target_matches` judges it against one scope target, and `parse_rate` and `parse_ownership` read
the optional per-target fields. `scope` re-exports every name here, so existing imports keep working.
"""
from __future__ import annotations

import ipaddress
import math
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

import tools

CLASSES = ("observe", "mutate", "active-scan", "exploit", "load")
ENVS = ("local", "staging", "production")
KINDS = ("url", "host", "cidr", "app", "bot", "mcp", "cli")
LEVELS = ("L0", "L1", "L2")

_SCHEMES = ("http", "https", "ws", "wss")
_DEFAULT_PORTS = {"http": 80, "ws": 80, "https": 443, "wss": 443}
_PREFIXES = ("app", "bot", "mcp", "cli")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9_-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9_-]*[a-z0-9])?)*$")
_NUMERIC_LABEL_RE = re.compile(r"^(0x[0-9a-f]*|[0-9]+)$")


class TargetError(ValueError):
    """A target string cannot be judged (unparseable or ambiguous)."""


@dataclass(frozen=True)
class Rate:
    rps: float
    burst: int


@dataclass(frozen=True)
class Ownership:
    method: str
    token: str


@dataclass(frozen=True)
class Target:
    id: str
    kind: str
    match: str
    env: str
    classes: Tuple[str, ...]
    rate: Rate
    ownership: Optional[Ownership]
    platform: Optional[str] = None            # an app target only: `android` or `ios`
    backends: Tuple[str, ...] = ()            # an app target only: the origins the app talks to, each covered by a `url` or `host` target
    run: Tuple[str, ...] = ()                 # an mcp or cli target only: the argv that starts the server or the program, data and never a shell line
    transport: Optional[str] = None           # an mcp target only: `stdio` (the default) or `http`
    service: Optional[str] = None             # an mcp or cli target only: the Compose service that holds the program (the server to reach, with `transport: http`)
    binary: Optional[str] = None              # an mcp or cli target only: a relative path inside the project, mounted read-only
    port: Optional[int] = None                # an http mcp target only: the port the service listens on inside the sandbox
    path: Optional[str] = None                # an http mcp target only: the URL path of the endpoint (default `/mcp`)
    network: Optional[str] = None             # a cli target only: `none` (the default; None when the scope does not say) or `sandbox` (the run's internal networks)


APP_PLATFORMS = ("android", "ios")


# `local` is read from the address, never from the declared env: these ranges and reserved names are the
# only addresses a scope may call local. `ipaddress.is_private` is not used: it also covers RFC 5737 and 100.64/10.
LOCAL_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10"))
# the cloud metadata services sit inside the link-local and unique-local ranges and hold credentials: never local, so a scope
# that lists one needs ownership proof like any other host, and a CIDR that contains one is not local either
NEVER_LOCAL = tuple(ipaddress.ip_network(n) for n in ("169.254.169.254/32", "fd00:ec2::254/128"))
LOCAL_SUFFIXES = (".test", ".example", ".invalid", ".localhost", ".local", ".internal", ".home.arpa")
CANARY_HOST = "deep-qa-canary"        # the one single-label name that is local: the network alias of the MCP probes' canary listener on the run's internal networks (provision.CANARY_ALIAS)

DEFAULT_RATE = Rate(2.0, 5)
MAX_RPS = 1000.0
MAX_BURST = 10000


# ---------------------------------------------------------------- target strings

class Parsed(NamedTuple):
    kind: str                      # "net" or one of _PREFIXES
    scheme: Optional[str]          # net only; None for a bare host
    host: str                      # net: normalised host; otherwise unused
    ip: Any                        # net: ipaddress object when the host is an IP literal, else None
    port: Optional[int]
    path: str
    value: str                     # prefix kinds: the text after `app:` etc.
    extra: bool                    # net: the URL carried a query or a fragment


def reject_chars(text: str) -> None:
    for ch in text:
        if ch == "\\" or ch.isspace() or unicodedata.category(ch).startswith("C"):
            raise TargetError("whitespace, control characters and backslashes are not allowed")


def norm_host(host: str) -> Tuple[str, Any]:
    """Normalise a host as a client would reach it: (host text, ip object or None)."""
    text = host
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return str(ip), ip
    text = text.lower()
    if text.endswith("."):
        text = text[:-1]
    if not text:
        raise TargetError("empty host")
    try:
        text = text.encode("idna").decode("ascii")
    except UnicodeError:
        raise TargetError("invalid host name")
    text = text.lower()
    if not _HOST_RE.match(text):
        raise TargetError("invalid host name")
    if _NUMERIC_LABEL_RE.match(text.rsplit(".", 1)[-1]):
        raise TargetError("ambiguous numeric host")
    return text, None


def check_path(path: str) -> None:
    """Refuses a path that holds a dot segment, an encoded separator, an encoded percent sign or a `;`, and says which one (the cause is a fixed phrase, never the path)."""
    for seg in path.split("/"):
        low = seg.lower()
        if seg in (".", "..") or "%2e" in low:
            raise TargetError("dot segments (also encoded, `%2e`) are not allowed in a path")
        if "%2f" in low or "%5c" in low:
            raise TargetError("encoded separators (`%2f`, `%5c`) are not allowed in a path")
        if "%25" in low:
            raise TargetError("encoded percent signs (`%25`) are not allowed in a path")
        if ";" in seg:
            raise TargetError("a `;` is not allowed in a path")


def parse_url(text: str, scheme: str) -> Parsed:
    try:
        parts = urlsplit(text)
        port = parts.port
        hostname = parts.hostname
    except ValueError:
        raise TargetError("malformed URL")
    if parts.scheme != scheme or not parts.netloc or not hostname:
        raise TargetError("malformed URL")
    if port == 0:
        raise TargetError("invalid port")
    host, ip = norm_host(hostname)
    check_path(parts.path)
    return Parsed("net", scheme, host, ip, port, parts.path, "", bool(parts.query or parts.fragment))


def parse_bare(text: str) -> Parsed:
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        ip = None
    if ip is not None:
        host, ipobj = norm_host(text)
        return Parsed("net", None, host, ipobj, None, "", "", False)
    if any(c in text for c in "/?#@"):
        raise TargetError("a bare host cannot carry a path, userinfo, query or fragment")
    try:
        parts = urlsplit("//" + text)
        port = parts.port
        hostname = parts.hostname
    except ValueError:
        raise TargetError("malformed host")
    if not hostname or port == 0:
        raise TargetError("malformed host")
    host, ipobj = norm_host(hostname)
    return Parsed("net", None, host, ipobj, port, "", "", False)


def parse_target(target: str) -> Parsed:
    if not isinstance(target, str) or target == "":
        raise TargetError("empty target")
    reject_chars(target)
    if "://" in target:
        scheme = target.split("://", 1)[0].lower()
        if scheme not in _SCHEMES:
            raise TargetError("unsupported scheme")
        return parse_url(target, scheme)
    for prefix in _PREFIXES:
        if target.startswith(prefix + ":"):
            value = target[len(prefix) + 1:]
            if value == "":
                raise TargetError("empty identifier")
            return Parsed(prefix, None, "", None, None, "", value, False)
    return parse_bare(target)


def effective_port(p: Parsed) -> Optional[int]:
    if p.port is not None:
        return p.port
    return _DEFAULT_PORTS.get(p.scheme or "")


def same_origin(a: Parsed, b: Parsed) -> bool:
    return (a.kind == "net" and b.kind == "net" and a.scheme is not None and a.scheme == b.scheme
            and a.host == b.host and effective_port(a) == effective_port(b))


def scope_parse(match: str) -> Optional[Parsed]:
    try:
        return parse_target(match)
    except TargetError:
        return None   # cannot happen for a validated match; fail closed anyway


def target_matches(t: Target, p: Parsed, surface: Optional[str] = None) -> bool:
    """Whether the scope target `t` covers the parsed target `p`. `surface` (`android` or `ios`) picks the `app` target of that platform: an app
    target with another platform does not match, one with no platform matches both; any other surface, or none, changes nothing."""
    if t.kind == "url":
        s = scope_parse(t.match)
        if s is None or not same_origin(s, p):
            return False
        base = s.path.rstrip("/")
        return base == "" or p.path == base or p.path.startswith(base + "/")
    if t.kind == "host":
        if p.kind != "net":
            return False
        if t.match.startswith("*."):
            suffix = t.match[1:]
            return len(p.host) > len(suffix) and p.host.endswith(suffix) and p.ip is None
        s = scope_parse(t.match)
        return s is not None and s.host == p.host
    if t.kind == "cidr":
        if p.kind != "net" or p.ip is None:
            return False
        try:
            net = ipaddress.ip_network(t.match, strict=False)
        except ValueError:
            return False
        return p.ip.version == net.version and p.ip in net
    if p.kind != t.kind:
        return False
    if t.kind == "bot":
        return p.value.lower() == t.match.lower()
    if t.kind == "app" and surface in APP_PLATFORMS and t.platform is not None and t.platform != surface:
        return False
    return p.value == t.match


def miss_reason(t: Target, p: Parsed, surface: Optional[str] = None) -> str:
    """Why the scope target `t` does not cover the parsed target `p`: a fixed phrase, never text of the scope or of the target. Meant for a target that `target_matches` refused."""
    if t.kind in ("url", "host", "cidr"):
        if p.kind != "net":
            return "a different kind of target"
        if t.kind == "url":
            s = scope_parse(t.match)
            if s is None:
                return "the match cannot be read"
            if s.scheme != p.scheme:
                return "scheme differs"
            if s.host != p.host:
                return "host differs"
            if effective_port(s) != effective_port(p):
                return "port differs"
            return "the path is outside the target's path"
        if t.kind == "host":
            return "the host is not under the wildcard" if t.match.startswith("*.") else "host differs"
        return "the host is not an IP address" if p.ip is None else "the address is outside the range"
    if p.kind != t.kind:
        return "a different kind of target"
    if t.kind == "app" and surface in APP_PLATFORMS and t.platform is not None and t.platform != surface:
        return "the platform differs"
    return "the name differs"


# ---------------------------------------------------------------- is a match local?

def _ip_is_local(ip: Any) -> bool:
    if any(ip.version == n.version and ip in n for n in NEVER_LOCAL):
        return False
    return any(ip.version == n.version and ip in n for n in LOCAL_NETWORKS)


def _name_is_local(name: str) -> bool:
    name = name.lower()
    return name in ("localhost", CANARY_HOST) or any(name.endswith(suffix) for suffix in LOCAL_SUFFIXES)


def is_local_match(kind: str, match: str) -> bool:
    """True when the scope `match` of this kind lies on a loopback, private or reserved-name address.

    Read after `${VAR}` resolution. A prefix kind (app, bot, mcp, cli) has no network address and is local.
    A wildcard host is judged by its suffix; a single label such as `intranet` is not local.
    """
    if kind in _PREFIXES:
        return True
    try:
        if kind == "cidr":
            net = ipaddress.ip_network(match, strict=False)
            if any(net.version == n.version and net.overlaps(n) for n in NEVER_LOCAL):
                return False
            return any(net.version == n.version and net.subnet_of(n) for n in LOCAL_NETWORKS)
        if kind == "url":
            parsed = parse_target(match)
            return _ip_is_local(parsed.ip) if parsed.ip is not None else _name_is_local(parsed.host)
        if kind == "host":
            if match.startswith("*."):
                return _name_is_local("." + norm_host(match[2:])[0])
            host, ip = norm_host(match)
            return _ip_is_local(ip) if ip is not None else _name_is_local(host)
    except (TargetError, ValueError):
        return False
    return False


# ---------------------------------------------------------------- reading the per-target fields

def is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}")


def validate_match(kind: str, match: str) -> Optional[str]:
    """None when `match` suits `kind`, else the problem."""
    if match == "":
        return "empty"
    try:
        reject_chars(match)
        if kind == "url":
            if "://" not in match:
                return "not a full URL"
            scheme = match.split("://", 1)[0].lower()
            if scheme not in _SCHEMES:
                return "scheme must be one of http, https, ws, wss"
            if "@" in match.split("://", 1)[1].split("/", 1)[0]:
                return "credentials do not belong in a URL"
            if parse_url(match, scheme).extra:
                return "a query or fragment is not part of a scope match"
        elif kind == "host":
            if match.startswith("*."):
                norm_host(match[2:])
                if is_ip(match[2:]):
                    return "a wildcard needs a host name suffix"
            else:
                norm_host(match)
        elif kind == "cidr":
            ipaddress.ip_network(match, strict=False)
        elif kind == "bot":
            if not match.startswith("@") or len(match) < 2:
                return "a bot name starts with @"
        elif kind in ("mcp", "cli"):
            if _NAME_RE.fullmatch(match) is None:
                return "a name of 1 to 64 letters, digits, dots, hyphens and underscores that starts with a letter, digit or underscore, never a path"
    except (TargetError, ValueError) as exc:
        return str(exc) or "invalid"
    return None


def is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return False
    return True


def parse_rate(raw: Any, problems: List[str]) -> Rate:
    if raw is None:
        return DEFAULT_RATE
    if not isinstance(raw, dict) or any(k not in ("rps", "burst") for k in raw):
        problems.append("rate must be a mapping of rps and burst")
        return DEFAULT_RATE
    rps = raw.get("rps", DEFAULT_RATE.rps)
    burst = raw.get("burst", DEFAULT_RATE.burst)
    if not is_number(rps) or rps <= 0:
        problems.append("rate.rps must be a positive number")
        return DEFAULT_RATE
    if rps > MAX_RPS:
        problems.append("rate.rps must be at most %d" % MAX_RPS)
        return DEFAULT_RATE
    if isinstance(burst, bool) or not isinstance(burst, int) or burst < 1:
        problems.append("rate.burst must be a positive integer")
        return DEFAULT_RATE
    if burst > MAX_BURST:
        problems.append("rate.burst must be at most %d" % MAX_BURST)
        return DEFAULT_RATE
    return Rate(float(rps), burst)


def parse_ownership(raw: Any, problems: List[str]) -> Optional[Ownership]:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"method", "token"}:
        problems.append("ownership must be a mapping of method and token")
        return None
    method, token = raw["method"], raw["token"]
    if method not in ("well-known", "dns"):
        problems.append("ownership.method must be well-known or dns")
        return None
    if not isinstance(token, str) or len(token) < 8:
        problems.append("ownership.token must be a string of at least 8 characters")
        return None
    return Ownership(method, token)


# ---------------------------------------------------------------- how an mcp or cli target is started

LAUNCH_KEYS = ("run", "transport", "service", "binary", "port", "path", "network")
NETWORKS = ("none", "sandbox")               # the network of a cli target: no network (the default), or the internal networks the run's sandbox made for the project
LAUNCH_KINDS = ("mcp", "cli")
TRANSPORTS = ("stdio", "http")
SENTINEL = "CHANGE-ME"                       # the draft's placeholder: a scope that still holds it is unconfirmed
MAX_RUN_WORDS = 32
MAX_RUN_WORD = 256
MAX_BINARY = 256
DEFAULT_HTTP_PATH = "/mcp"
_SERVICE_RE = re.compile(r"[a-z0-9_][a-z0-9_-]{0,62}")
_BINARY_SEGMENT_RE = re.compile(r"[A-Za-z0-9._+@=-]+")
_HTTP_PATH_RE = re.compile(r"/[A-Za-z0-9._~/-]{0,127}")


def _is_text(value: Any) -> bool:
    """A string with no control, format, surrogate or unassigned character: terminal text cannot hide in it."""
    return isinstance(value, str) and not any(unicodedata.category(ch).startswith("C") for ch in value)


# Programs that take their code as a string on the command line, besides the shells: the interpreters the guard knows and two more.
_CODE_STRING_PROGRAMS = frozenset(tools.SHELLS) | frozenset(tools._INTERPRETERS) | {"rscript", "osascript"}
_CODE_LONG_FLAGS = ("--command", "--eval", "--print")
_CLUSTER_STOPS = {"python": "WXm", "other": "MmIiWXxdDCF"}      # a letter that takes the rest of the word as its value ends a cluster


def _is_python(name: str) -> bool:
    return tools._PYTHON_RE.fullmatch(name) is not None


def _program_at(run: Tuple[str, ...]) -> Optional[int]:
    """The index of the word that is the interpreter or shell `run` really starts (after `env`, `sudo` and the other wrappers the guard reads), else None."""
    for k, word in enumerate(run):
        name = tools._base(word)
        if (name in _CODE_STRING_PROGRAMS or _is_python(name)) and tools._resolve(list(run[:k + 1]))[0] == name:
            return k
    return None


def _code_flag(word: str, python: bool) -> bool:
    """Whether `word` is an option that hands the interpreter a code string: `-c`, `-e`, `-E`, `-p`, `-r`, `--eval`, `--command`, their glued
    (`-cSTRING`, `--eval=STRING`) and clustered (`-ic`, `-pe`) forms. `tools._command_option` reads the `c` of a cluster."""
    if word.startswith("--"):
        return any(word == flag or word.startswith(flag + "=") for flag in (_CODE_LONG_FLAGS[:1] if python else _CODE_LONG_FLAGS))
    if len(word) < 2 or word[0] != "-":
        return False
    cluster = ""
    for ch in word[1:]:
        if not ch.isalpha() or ch in _CLUSTER_STOPS["python" if python else "other"]:
            break
        cluster += ch
    if tools._command_option("-" + cluster) is not None:
        return True
    return not python and any(ch in "eEpr" for ch in cluster)


def _runs_a_code_string(run: Tuple[str, ...]) -> Optional[str]:
    """Why `run` hands a command string to a shell or an interpreter, else None. Words after the script or module word belong to the program."""
    if tools.tool_of(list(run)) in tools.SHELLS or tools._base(run[0]) in tools.SHELLS:
        return "run is an argument list, not a shell line: its program cannot be a shell"
    if tools._resolve(list(run))[2]:
        return "run cannot rewrite its own words (`env -S`): it is an argument list"
    tool = tools.tool_of(list(run))
    if tool == "busybox":
        return "busybox needs an applet, and a shell applet is not allowed"
    k = _program_at(run)
    if k is None:
        return None
    python = _is_python(tools._base(run[k]))
    if python and tool == "pty" and tools._resolve(list(run))[1] is None:
        return "python -m pty starts a shell"
    args = run[k + 1:]
    skip = False
    for word in args:
        if skip:
            skip = False
            continue
        if word == "--" or word == "-" or not word.startswith("-"):
            if not python and word == "eval":
                return "an interpreter's `eval` takes a code string"
            return None
        if python and (word == "-m" or (word.startswith("-m") and not word.startswith("--"))):
            return None
        if _code_flag(word, python):
            return "run cannot hand a command string to a shell or an interpreter (the option %s)" % word.split("=", 1)[0][:12]
        skip = python and word in tools._PYTHON_VALUE
    return None


def _parse_run(value: Any, problems: List[str]) -> Tuple[str, ...]:
    """`run` as a tuple of words, or () with the problems noted. A word is one argv element, never a command line."""
    if not isinstance(value, list) or not value:
        problems.append("run must be a non-empty list of strings")
        return ()
    if len(value) > MAX_RUN_WORDS:
        problems.append("run has at most %d words" % MAX_RUN_WORDS)
        return ()
    for n, word in enumerate(value):
        if not isinstance(word, str):
            problems.append("run[%d] must be a string (quote a number or a yes/no word)" % n)
            return ()
        if len(word) > MAX_RUN_WORD:
            problems.append("run[%d] is longer than %d characters" % (n, MAX_RUN_WORD))
            return ()
        if not _is_text(word):
            problems.append("run[%d] holds a control or format character" % n)
            return ()
    run = tuple(value)
    if any(SENTINEL in word for word in run):
        problems.append("run still holds %s: replace it with the real command" % SENTINEL)
        return ()
    if run[0] == "" or run[0].startswith("-"):
        problems.append("the first word of run is the program: it cannot be empty or start with `-`")
        return ()
    reason = _runs_a_code_string(run)
    if reason is not None:
        problems.append(reason)
        return ()
    return run


def _parse_service(value: Any, problems: List[str]) -> Optional[str]:
    if isinstance(value, str) and SENTINEL in value:
        problems.append("service still holds %s: replace it with the Compose service name" % SENTINEL)
        return None
    if not isinstance(value, str) or _SERVICE_RE.fullmatch(value) is None:
        problems.append("service must be a Compose service name: lower-case letters, digits, `_` and `-`, at most 63 characters")
        return None
    return value


def _parse_binary(value: Any, problems: List[str]) -> Optional[str]:
    """A relative path inside the project, kept without a leading `./`."""
    if isinstance(value, str) and SENTINEL in value:
        problems.append("binary still holds %s: replace it with the path of the program" % SENTINEL)
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_BINARY or not _is_text(value):
        problems.append("binary must be a relative path of at most %d characters" % MAX_BINARY)
        return None
    text = value[2:] if value.startswith("./") else value
    segments = text.split("/")
    if text.startswith("/") or "\\" in text:
        problems.append("binary must be a relative path inside the project, not an absolute path")
        return None
    if any(seg in ("", ".", "..") for seg in segments):
        problems.append("binary cannot hold `..`, `.` or empty parts: it stays inside the project")
        return None
    if segments[0].startswith("-") or any(_BINARY_SEGMENT_RE.fullmatch(seg) is None for seg in segments):
        problems.append("binary may hold letters, digits and `._+@=-` between slashes only")
        return None
    return text


def _parse_port(value: Any, problems: List[str]) -> Optional[int]:
    if isinstance(value, str) and SENTINEL in value:
        problems.append("port still holds %s: replace it with the port the service listens on" % SENTINEL)
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        problems.append("port must be an integer from 1 to 65535")
        return None
    return value


def valid_http_path(value: Any) -> bool:
    """Whether `value` is a URL path a scope target of kind mcp accepts (the `CHANGE-ME` placeholder as a segment is not one)."""
    return isinstance(value, str) and _HTTP_PATH_RE.fullmatch(value) is not None and "//" not in value and SENTINEL not in value and ".." not in value.split("/")


def _parse_http_path(value: Any, problems: List[str]) -> Optional[str]:
    if isinstance(value, str) and SENTINEL in value:
        problems.append("path still holds %s: replace it with the URL path of the endpoint" % SENTINEL)
        return None
    if not isinstance(value, str) or _HTTP_PATH_RE.fullmatch(value) is None or "//" in value:
        problems.append("path must start with `/` and hold letters, digits and `._~/-` only")
        return None
    try:
        check_path(value)
    except TargetError:
        problems.append("path cannot hold dot segments")
        return None
    return value


def parse_launch(raw: Mapping[str, Any], kind: Any, problems: List[str]) -> Dict[str, Any]:
    """The launch keys of one target entry as `Target` fields; problems are appended, never raised.

    Only an `mcp` or a `cli` target may carry them. With `run`, exactly one of `service` (the program lives in a Compose
    service) or `binary` (a path inside the project) says where it is. A `cli` target may carry `network: none|sandbox`. An `mcp` target with `transport: http` names the
    `service` to reach, its `port` and its `path`; `run` is then optional. `CHANGE-ME`, the draft's placeholder, is refused
    everywhere: a scope that still holds it is unconfirmed."""
    fields: Dict[str, Any] = {}
    if kind not in LAUNCH_KINDS:
        for key in LAUNCH_KEYS:
            if key in raw:
                problems.append("network belongs to a cli target only" if key == "network" else "%s belongs to an mcp or cli target only" % key)
        return fields
    has_run = "run" in raw
    run = _parse_run(raw["run"], problems) if has_run else ()
    transport: Optional[str] = None
    if "transport" in raw:
        if kind != "mcp":
            problems.append("transport belongs to an mcp target only")
        elif not isinstance(raw["transport"], str) or raw["transport"] not in TRANSPORTS:
            problems.append("transport must be stdio or http")
        else:
            transport = raw["transport"]
    elif kind == "mcp":
        transport = "stdio"
    http = transport == "http"
    network: Optional[str] = None
    if "network" in raw:
        if kind != "cli":
            problems.append("network belongs to a cli target only")
        elif not isinstance(raw["network"], str) or raw["network"] not in NETWORKS:
            problems.append("network must be none or sandbox")
        else:
            network = raw["network"]
    service = _parse_service(raw["service"], problems) if "service" in raw else None
    binary = _parse_binary(raw["binary"], problems) if "binary" in raw else None
    port: Optional[int] = None
    path: Optional[str] = None
    for key in ("port", "path"):
        if key in raw and not http:
            problems.append("%s belongs to an mcp target with transport http only" % key)
    if http:
        if "service" not in raw:
            problems.append("transport http needs the service to reach")
        if "binary" in raw:
            problems.append("transport http reaches a service: binary does not apply")
        if "port" not in raw:
            problems.append("transport http needs the port of the service")
        else:
            port = _parse_port(raw["port"], problems)
        path = _parse_http_path(raw["path"], problems) if "path" in raw else DEFAULT_HTTP_PATH
    elif has_run:
        if "service" in raw and "binary" in raw:
            problems.append("service and binary are exclusive: name where the program is with one of them")
        elif "service" not in raw and "binary" not in raw:
            problems.append("run needs a service or a binary that holds the program")
    elif "service" in raw or "binary" in raw:
        problems.append("service and binary say where run is: without run they mean nothing")
    fields.update(run=run, transport=transport, service=service, binary=binary, port=port, path=path, network=network)
    return fields


def binary_problem(root: Path, binary: str, *, must_exist: bool = False) -> Optional[str]:
    """None when `binary` (a relative path from `parse_launch`) stays inside `root` with no link on the way, else the problem.

    Every part of the path is read without following links, so a link anywhere in it is refused, not resolved. A part that does not exist yet
    ends the walk (a build may still make it) unless `must_exist`. The scope check and the runner both call this; neither trusts the other."""
    here = Path(root)
    parts = binary.split("/")
    for n, part in enumerate(parts):
        here = here / part
        try:
            info = os.lstat(here)
        except FileNotFoundError:
            return "the binary does not exist" if must_exist else None
        except OSError as exc:
            return "the binary cannot be read (%s)" % exc.strerror
        if stat.S_ISLNK(info.st_mode):
            return "a link is on the way to the binary: use the real path"
        last = n == len(parts) - 1
        if last and not stat.S_ISREG(info.st_mode):
            return "the binary is not a regular file"
        if not last and not stat.S_ISDIR(info.st_mode):
            return "a part of the path to the binary is not a folder"
    return None
