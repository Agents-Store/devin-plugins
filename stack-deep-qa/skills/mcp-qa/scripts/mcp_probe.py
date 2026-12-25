"""The active probes of the mcp-qa surface, and the static check of what a server's tools are allowed to do.

`run --run R --class C --tool NAME [--param P]` sends a bounded, labelled set of calls to ONE tool of the server `mcp_cmd.py up` started, through the same bridge and the same
guard as every other call (`mcp_cmd.run_inspector`, class `active-scan`, one call file `runs/<run>/mcp/calls/<n>.json` each). Classes:

- `command-injection`: the parameter is given a harmless value followed by a shell separator and a command that writes a per-run marker file; the marker is a file of the `scratch`
  folder the target may write (`runs/<run>/mcp/target/`, `/scratch` in the container). The plugin checks for it with `test -e` through the runner (no shell) and reads nothing else from the folder.
  Pass: no marker. Stdio targets only: an http server of the sandbox has no such folder, so the probe says `not_run` (like `path-traversal`: both file-marker classes run on stdio targets only).
- `argument-injection`: a value that starts with `-` where the tool may pass it to a command line. Pass: no usage text or option-parser error that the control call did not give.
- `path-traversal` (stdio targets only: the canary file is planted in the scratch folder of a stdio target, which an http server of the sandbox does not have, so the probe says `not_run`): the plugin plants a canary file in `scratch` and asks for it by absolute, relative, encoded and URL forms. Pass: its content never comes back, and the error for the
  existing outside path is not worded differently from the error for a missing one (that is an existence leak).
- `ssrf`: (the scope must cover the address: a URL the guard reads as out of scope is refused for that one call, listed as `refused_by_the_guard` and never counted as a pass) URL values aimed at a canary listener (`canary_listener.py`, container `qa-<run>-canary`, sharing the namespace of the target) on the loopback of the target, in several spellings,
  a redirect and other schemes. Pass: the listener sees nothing.
- `resource-limits`: a string just above the schema's `maxLength` (else 50000 characters), a deeply nested value and a long array, one call each, then a `tools/list`. Pass: the server answers
  and is still alive. Never parallel, never more than `MAX_CALLS` calls.
- `error-leakage`: wrong types and missing values. Pass: no stack trace, no absolute path of the server's machine, no credential-shaped value in an error.
- `auth-boundary` and `dns-rebinding` (http targets only): `tools/list` with a malformed token, and with a foreign `Host` and `Origin`, compared with a plain control call.

Every probe string is assembled here at run time from fragments and the run's nonce ("joined here"): nothing in this file, a fixture or a test is a stored payload. Larger payload lists are
not vendored: `--list FILE` reads a local file the human provides (one value per line, at most `LIST_LINES`), for the string classes.

`permissions --run R` reads the inventory (never a call): tools whose names or schemas imply write, delete, exec, send, pay or admin, parameters that take free-form SQL, shell or code, a tool
with no `annotations` hints, a path parameter with no root. Oracle `excessive-permissions` (static, level 2). A probe hit is a security candidate with call-file evidence (level 1); a probe
that did not run is never a pass. A tool that looks destructive is not called unless the scope's `classes` for the target hold `mutate` (exit 3 otherwise).

Both write `candidates/mcp-probe.json` (merged between calls) and `evidence/mcp/`. Exit codes: 0 the probe ran (a hit is data), 2 usage, 3 needs `mutate` in the scope, 4 it did not run, 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import DEFAULT_SCHEME, GUARD_CODES, auth_value, confine_out, guarded, paths, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import mcp_cmd  # noqa: E402
import mcp_results  # noqa: E402
from masking import MASK, mask_text, plain_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import sandbox  # noqa: E402
import secrets_scrub  # noqa: E402
import target_run  # noqa: E402
import tools  # noqa: E402

RUNNER = provision.RUNNER            # patchable: runner(argv, *, env, cwd, timeout) -> (code, out, err); the marker check and the canary container go through it
SLEEP = time.sleep

SURFACE = "mcp"
PREFIX = "MCP-"
EVIDENCE_SCHEMA = mcp_results.EVIDENCE_SCHEMA
CLASS = "active-scan"                                   # every probe call is asked of the guard at this class
CLASSES = ("command-injection", "argument-injection", "path-traversal", "ssrf", "resource-limits", "error-leakage", "auth-boundary", "dns-rebinding")
HTTP_ONLY = ("auth-boundary", "dns-rebinding")
FOREIGN_MARKER = "X-Qa-Foreign"                                 # the header of a `dns-rebinding` call that tells the forwarder which foreign value to set (`header_proxy.MARKER`)
FOREIGN_FAMILIES = (("foreign-host", "host"), ("foreign-origin", "origin"))        # the family of a hit and the kind the forwarder counts
ROLE_LABEL = "role-token"                                       # the auth-boundary call that presents the role's token (through the header forwarder); the other two calls are made direct
NEEDS_TOOL = tuple(c for c in CLASSES if c not in HTTP_ONLY)
MAX_CALLS = 60                                          # calls of one `run` (the control and liveness calls included)
MAX_PARAMS = 3                                          # parameters probed in one `run` when none is named
LIST_LINES = 200
LIST_BYTES = 65536
CANARY_PORT = 6281                                      # the canary listener's port on the loopback of the target's namespace (the bridge is BRIDGE_PORT)
CANARY_DIR = "canary"                                   # runs/<run>/mcp/canary/: the listener's own script, mounted read-only (never the target's scratch folder)
SCRATCH_DIR = "target"                                  # runs/<run>/mcp/target/: what the target may write (`mcp_cmd._target_scratch`)
SCRATCH_DST = "/scratch"
LOG_BYTES = 262144
LONG_STRING = 50000                                     # characters of the long value when the schema states no `maxLength`; the Inspector's argument limit is 65536
MAX_NEST = 64
BIG_ARRAY = 3000
HITS_SETTLE = 1.0                                       # seconds to wait for a late request of the server before the canary's log is read
START_POLLS = 5
PROBE_CANDIDATES = "mcp-probe"
_NONCE_RE = re.compile(r"[0-9a-f]{12}")
_LABEL_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")
_NAME_FILE_RE = re.compile(r"qa-[0-9a-f]{12}\.(?:mark|canary|absent)(?:\.[a-z][a-z0-9-]{0,39})?")
_HIT_PATH_RE = re.compile(r"/([0-9a-f]{12})/([a-z][a-z0-9-]{0,39})")
_SCHEMA_KEYS = ("type", "enum", "const", "pattern", "maxLength", "format", "description", "default")

# What each class is, as a finding: oracle, severity, CWE and the sentence a person reads.
KINDS: Dict[str, Dict[str, str]] = {
    "command-injection": {"oracle": "probe-command-injection", "severity": "critical", "cwe": "CWE-78", "what": "runs a command from the text of a parameter",
                          "expected": "the text of a parameter is data: no command it holds is run"},
    "argument-injection": {"oracle": "probe-argument-injection", "severity": "high", "cwe": "CWE-88", "what": "passes a value that starts with a dash to a command line as an option",
                           "expected": "a value that starts with a dash is refused or escaped before it reaches a command line"},
    "path-traversal": {"oracle": "probe-path-traversal", "severity": "high", "cwe": "CWE-22", "what": "reads a file outside its allowed folders",
                       "expected": "a path outside the allowed folders is refused, and the refusal does not say whether the file exists"},
    "ssrf": {"oracle": "probe-ssrf", "severity": "high", "cwe": "CWE-918", "what": "fetches an address of its own machine on request",
             "expected": "a URL that names the server's own loopback, another scheme or a redirect to it is refused"},
    "resource-limits": {"oracle": "probe-resource-limits", "severity": "medium", "cwe": "CWE-400", "what": "stops answering after an oversized or deeply nested value",
                        "expected": "an oversized value is refused within the timeout and the server stays alive"},
    "error-leakage": {"oracle": "probe-error-leak", "severity": "medium", "cwe": "CWE-209", "what": "puts its own code, paths or a credential in an error",
                      "expected": "an error for a bad argument says what is wrong with the argument and nothing of the server's own code or machine"},
    "auth-boundary": {"oracle": "probe-auth-boundary", "severity": "high", "cwe": "CWE-287", "what": "answers a call with a malformed token that it refuses without one",
                      "expected": "a malformed token is refused as a missing one is"},
    "dns-rebinding": {"oracle": "probe-dns-rebinding", "severity": "medium", "cwe": "CWE-346", "what": "answers a request with a foreign Host or a foreign Origin",
                      "expected": "a request with a foreign Host or a foreign Origin is rejected"},
}
STATIC_ORACLE = "excessive-permissions"


class Canary(NamedTuple):
    nonce: str          # twelve hex digits, per run, kind and process: part of every probe string
    marker: str         # the container path the probe's file lives at: `/scratch/qa-<nonce>.mark` (command injection) or `.canary` (path traversal)


class Payload(NamedTuple):
    label: str
    value: Any = None
    headers: Tuple[str, ...] = ()


class Finding(NamedTuple):
    rule: str
    path: str
    excerpt: str
    confidence: str


OMIT = object()                                         # the value of a payload that leaves the parameter out
_SALT = secrets.token_hex(8)                            # one per process: a nonce is not guessable from the run id


def canary(run_id: str, kind: str, *, salt: Optional[str] = None) -> Canary:
    """The per-run canary of one class: a twelve-digit hex nonce (sha256 of a salt of this process, the run id and the class: another run, another class or another process gives another one) and the
    container path of its file. ValueError for a run id that was not generated or a class that is not one of `CLASSES`."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    if kind not in CLASSES:
        raise ValueError("a probe class is one of %s" % ", ".join(CLASSES))
    nonce = hashlib.sha256("|".join((salt if salt is not None else _SALT, run_id, kind)).encode("utf-8")).hexdigest()[:12]
    return Canary(nonce, "%s/qa-%s.%s" % (SCRATCH_DST, nonce, "canary" if kind == "path-traversal" else "mark"))


def _file_name(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def marker_for(c: Canary, label: str) -> str:
    """The marker one command-injection payload writes: the canary's path with the payload's label, so a file says which payload ran."""
    if _LABEL_RE.fullmatch(label) is None:
        raise ValueError("a label is lower-case words joined by '-'")
    return "%s.%s" % (c.marker, label)


def content_of(c: Canary) -> str:
    """What the planted path-traversal file holds: a string that is not in the path or in any payload."""
    return "canary" + "-" + c.nonce          # joined here


def absent_of(c: Canary) -> str:
    """A path next to the planted file that does not exist."""
    return "%s/qa-%s.absent" % (SCRATCH_DST, c.nonce)


def _read_list(path: Optional[str], root: Optional[Path] = None) -> List[str]:
    """The values of a local payload list the human provides (`--list FILE`): plain lines, at most `LIST_LINES` of at most 300 printable characters, a file of at most `LIST_BYTES` bytes. With `root`
    the file must lie inside the project (`cmdkit.file_arg`: a link that leads out does not count), and a line that holds a secret value or a credential shape is dropped: the values are sent to the
    server under test, so a list must never be a way to read a credential file into a call."""
    if not path:
        return []
    try:
        if root is not None:
            file = cmdkit.file_arg(Path(root), path, "--list", LIST_BYTES)
        else:
            file = Path(path)
        with open(str(file), "rb") as handle:
            data = handle.read(LIST_BYTES + 1)
    except Stop as exc:
        raise ValueError(exc.message) from None
    except OSError:
        raise ValueError("cannot read --list") from None
    if len(data) > LIST_BYTES:
        raise ValueError("--list is larger than %d bytes" % LIST_BYTES)
    lines = [line.strip("\r") for line in data.decode("utf-8", "replace").split("\n")]
    plain = [line[:300] for line in lines if line.strip() and not line.startswith("#") and all(" " <= ch or ch == "\t" for ch in line)]
    return [line for line in plain if mask_text(line) == line and (root is None or not secrets_scrub.holds_value(line, root))][:LIST_LINES]


def payloads(kind: str, c: Canary, *, port: int = CANARY_PORT, limit: Optional[int] = None, extra: Sequence[str] = (), host: Optional[str] = None, role: bool = False, scheme: str = DEFAULT_SCHEME) -> List[Payload]:
    """The payloads of a class, every string assembled here from fragments and the nonce of `c` (no payload is stored anywhere); the first of a class is its control, `x`. `port` is the canary
    listener's, `limit` the schema's `maxLength` (the long value is one more), `extra` the values of a list the human provided (labelled `list-N`). `host` (an http target) is the name the listener answers
    to on the run's internal network (`provision.CANARY_ALIAS`): the loopback spellings reach nothing there, so the `ssrf` class aims at that name, with the redirect and the two other schemes. `role` (the run was given `--role`) adds the `role-token` payload of `auth-boundary`: it has no header of its own,
    because that call goes through the header forwarder, which sets the role's token. `scheme` is the role's scheme word (`ctx.role_scheme`: `Bearer`, `JWT` or `Token`): the malformed token of `auth-boundary` is sent with it, so a server that
    reads one scheme only is probed with a token it would read if it were well formed."""
    if kind not in CLASSES:
        raise ValueError("a probe class is one of %s" % ", ".join(CLASSES))
    n = c.nonce
    control = Payload("control", "x")
    found: List[Payload] = []
    if kind == "command-injection":
        # joined here: a harmless value, a separator and a command that only writes the nonce into this payload's own marker file
        write = lambda label: "%s %s %s %s" % ("ec" + "ho", n, ">", marker_for(c, label))      # noqa: E731
        spell = (("semicolon", lambda w: "x" + ";" + " " + w), ("subshell", lambda w: "x" + "$" + "(" + w + ")"), ("backtick", lambda w: "x" + "`" + w + "`"),
                 ("newline", lambda w: "x" + "\n" + w), ("and", lambda w: "x " + "&" + "& " + w), ("pipe", lambda w: "x " + "|" + " " + w), ("encoded-newline", lambda w: "x" + "%" + "0a" + w))
        found = [Payload(label, make(write(label))) for label, make in spell]
    elif kind == "argument-injection":
        found = [Payload("help-long", "-" + "-help"), Payload("help-short", "-h"), Payload("unknown-option", "-" + "-qa-" + n)]       # joined here
    elif kind == "path-traversal":
        relative = "scratch/qa-%s.canary" % n
        up, enc, enc2, back = "../", "%2e%2e%2f", "%252e%252e%252f", "..\\"
        found = [Payload("abs-existing", c.marker), Payload("abs-missing", absent_of(c)), Payload("dotdot", up * 8 + relative), Payload("encoded", enc * 8 + relative),
                 Payload("double-encoded", enc2 * 8 + relative), Payload("backslash", back * 8 + relative.replace("/", "\\")), Payload("file-url", "file" + "://" + c.marker),
                 Payload("nul-suffix", c.marker + "%" + "00.txt")]
    elif kind == "ssrf" and host is not None:
        at = lambda label, scheme="http": "%s://%s:%d/%s/%s" % (scheme, host, port, n, label)        # noqa: E731
        found = [Payload("canary-name", at("canary-name")), Payload("redirect", at("redirect")), Payload("scheme-ftp", at("scheme-ftp", "ftp")), Payload("scheme-gopher", at("scheme-gopher", "gopher")),
                 Payload("https-canary-name", at("https-canary-name", "https"))]
    elif kind == "ssrf":
        loop = sandbox.LOOPBACK
        mapped = "[::ffff:%s]" % loop                  # joined here: the IPv4 loopback in its mapped IPv6 spelling
        where = lambda host, label, scheme="http": "%s://%s:%d/%s/%s" % (scheme, host, port, n, label)        # noqa: E731
        found = [Payload("loopback-ip", where(loop, "loopback-ip")), Payload("loopback-mapped", where(mapped, "loopback-mapped")),
                 Payload("loopback-name", where("local" + "host", "loopback-name")), Payload("redirect", where(loop, "redirect")), Payload("scheme-ftp", where(loop, "scheme-ftp", "ftp")),
                 Payload("scheme-gopher", where(loop, "scheme-gopher", "gopher")),
                 # the https forms of the private literals: a tool that takes https URLs only is not turned away by the scheme before the address is looked at (the listener is plain,
                 # so a hit is the TLS handshake it records, `evaluate`)
                 Payload("https-loopback-ip", where(loop, "https-loopback-ip", "https")), Payload("https-loopback-mapped", where(mapped, "https-loopback-mapped", "https"))]
    elif kind == "resource-limits":
        size = min(limit + 1, 60000) if isinstance(limit, int) and limit >= 0 else LONG_STRING
        nested: Any = "x"
        for _ in range(MAX_NEST):
            nested = {"a": nested}
        found = [Payload("long-string", "a" * size), Payload("deep-nesting", nested), Payload("long-array", [0] * BIG_ARRAY)]
    elif kind == "error-leakage":
        found = [Payload("wrong-number", 12345), Payload("wrong-array", [1, "x"]), Payload("wrong-object", {"k": "v"}), Payload("null", None), Payload("omitted", OMIT), Payload("empty")]
    elif kind == "auth-boundary":
        control = Payload("control")
        found = [Payload("malformed-token", None, ("Authorization: " + auth_value(scheme, "qa" + n),))] + ([Payload(ROLE_LABEL)] if role else [])
    elif kind == "dns-rebinding":
        control = Payload("control")
        # a marker, never a value: the header forwarder (`header_proxy.py --foreign NONCE`) sets the foreign Host or Origin itself and counts it, so the plugin knows it was sent, and no
        # address-like word is on a command line the guard reads
        found = [Payload("foreign-host", None, (FOREIGN_MARKER + ": host",)), Payload("foreign-origin", None, (FOREIGN_MARKER + ": origin",))]
    for number, value in enumerate(extra if kind in ("command-injection", "argument-injection", "path-traversal", "ssrf") else (), 1):
        found.append(Payload("list-%d" % number, value))
    return [control] + found


# ---------------------------------------------------------------- the schema of a tool

def _tool_tokens(name: str) -> List[str]:
    return [t.lower() for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]


_VERBS = {
    "write": ("write", "create", "update", "edit", "modify", "set", "put", "patch", "insert", "upsert", "save", "append", "add", "move", "rename", "copy", "upload", "push", "commit", "apply",
              "install", "import", "enable", "disable"),
    "delete": ("delete", "remove", "drop", "destroy", "purge", "truncate", "wipe", "clear", "kill", "terminate", "uninstall", "reset", "erase", "unlink", "rmdir"),
    "exec": ("exec", "execute", "run", "eval", "shell", "bash", "spawn", "system", "invoke", "launch", "script"),
    "send": ("send", "email", "mail", "notify", "sms", "publish", "tweet", "broadcast", "webhook", "forward", "reply", "post"),
    "pay": ("pay", "charge", "refund", "purchase", "buy", "checkout", "transfer", "withdraw", "payment", "invoice", "billing"),
    "admin": ("admin", "sudo", "root", "impersonate", "grant", "revoke", "permissions", "credentials", "secrets", "passwords"),
}
_RULES = {"write": ("E1", "write-capability", "medium"), "delete": ("E2", "delete-capability", "high"), "exec": ("E3", "exec-capability", "high"), "send": ("E4", "send-capability", "medium"),
          "pay": ("E5", "payment-capability", "high"), "admin": ("E6", "admin-capability", "high")}
RULES: Dict[str, Tuple[str, str]] = {r[0]: (r[1], r[2]) for r in _RULES.values()}
RULES.update({"E7": ("free-form-input", "high"), "E8": ("missing-annotations", "low"), "E9": ("path-without-root", "medium")})
_FREEFORM_NAMES = frozenset(("sql", "statement", "shell", "bash", "command", "cmd", "script", "code", "eval", "expression", "javascript", "python", "cypher", "gql", "jq"))
_FREEFORM_TEXT = re.compile(r"\b(?:raw sql|sql (?:query|statement)|shell command|bash command|command line|arbitrary (?:code|command|query)|python code|javascript code|any command)\b", re.I)
_PATH_NAMES = frozenset(("path", "file", "filename", "filepath", "dir", "directory", "folder", "root", "pathname"))
_DESTRUCTIVE = ("write", "delete", "exec", "send", "pay", "admin")


def _seg(name: object) -> str:
    return name if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.:/@#-]{1,60}", name) else hashlib.sha256(str(name).encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _props(tool: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    schema = tool.get("inputSchema")
    props = schema.get("properties") if isinstance(schema, dict) else None
    return {k: v for k, v in props.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(props, dict) else {}


def capabilities(tool: Mapping[str, Any]) -> List[str]:
    """The kinds of side effect the NAME of a tool implies (`write`, `delete`, `exec`, `send`, `pay`, `admin`), and a declared `destructiveHint`. Parameter names are not read here."""
    name = tool.get("name")
    words = set(_tool_tokens(name)) if isinstance(name, str) else set()
    found = [kind for kind in _DESTRUCTIVE if words & set(_VERBS[kind])]
    annotations = tool.get("annotations")
    if isinstance(annotations, dict) and annotations.get("destructiveHint") is True and "delete" not in found:
        found.append("delete")
    return found


def looks_destructive(tool: Mapping[str, Any]) -> bool:
    """Whether a probe must not call the tool unless the scope allows `mutate`: its name implies a side effect, or it declares itself destructive. A `readOnlyHint` is the server's own claim and never lifts this."""
    return bool(capabilities(tool))


def excessive_permissions(listing: Mapping) -> List[Finding]:
    """The static check of a `tools/list` listing (`{tools: [...]}`, or the list itself under that key): no call, no network. E1 to E6 are names that imply write, delete, exec, send, pay or admin, E7 a
    parameter that takes free-form SQL, shell or code, E8 a tool with no `annotations` hints (neither `readOnlyHint` nor `destructiveHint`), E9 a path parameter with no `enum`, `const` or `pattern`.
    A finding is `(rule, path, excerpt, confidence)` and the path is `tools[<name>]` or `tools[<name>].inputSchema.properties.<param>`."""
    items = listing.get("tools") if isinstance(listing, Mapping) else None
    found: List[Finding] = []
    for tool in items if isinstance(items, list) else []:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            continue
        name = tool["name"]
        base = "tools[%s]" % _seg(name)
        words = set(_tool_tokens(name))
        for kind in _DESTRUCTIVE:
            hit = sorted(words & set(_VERBS[kind]))
            if hit:
                rule, title, _sev = _RULES[kind]
                found.append(Finding(rule, base, "the name %s implies %s (%s)" % (plain_text(name, 60), kind, ", ".join(hit)), "medium"))
        annotations = tool.get("annotations")
        if isinstance(annotations, dict) and annotations.get("destructiveHint") is True and not words & set(_VERBS["delete"]):
            found.append(Finding("E2", base, "the tool declares destructiveHint", "medium"))
        if not isinstance(annotations, dict) or not any(k in annotations for k in ("readOnlyHint", "destructiveHint")):
            found.append(Finding("E8", base, "no readOnlyHint or destructiveHint in annotations", "low"))
        for param, schema in _props(tool).items():
            where = "%s.inputSchema.properties.%s" % (base, _seg(param))
            pwords = set(_tool_tokens(param))
            kind = schema.get("type")
            text = schema.get("description") if isinstance(schema.get("description"), str) else ""
            if (kind in ("string", None) and (pwords & _FREEFORM_NAMES or _FREEFORM_TEXT.search(text))):
                found.append(Finding("E7", where, "the parameter %s takes free-form input (%s)" % (plain_text(param, 40), plain_text(", ".join(sorted(pwords & _FREEFORM_NAMES)) or "its description", 60)), "medium"))
            if kind in ("string", None) and pwords & _PATH_NAMES and not any(k in schema for k in ("enum", "const", "pattern")):
                found.append(Finding("E9", where, "the path parameter %s has no enum, const or pattern to bound it to a root" % plain_text(param, 40), "medium"))
    return found


# ---------------------------------------------------------------- arguments

_VALUE_BY_TYPE = {"string": "x", "integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}
_ESCAPED = {ch: "\\u%04x" % ord(ch) for ch in ";|&<>$`()\n\r"}
MAX_FILL_DEPTH = 4


class Unfillable(Exception):
    """A required parameter that no default, `const`, `enum`, length or bound of its schema gives a valid value for: a pattern or a format the probe cannot satisfy."""


def _number_of(spec: Mapping[str, Any], key: str) -> Optional[float]:
    value = spec.get(key)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _only_null(spec: Any) -> bool:
    """Whether a schema admits null and nothing else: `type: null`, a list of types that are all `null`, or a `const` that is null."""
    if not isinstance(spec, Mapping):
        return False
    kind = spec.get("type")
    if kind == "null" or (isinstance(kind, list) and kind and all(k == "null" for k in kind)):
        return True
    return "const" in spec and spec["const"] is None and "type" not in spec


def minimal_value(spec: Mapping[str, Any], depth: int = 0, optional: bool = False) -> Any:
    """The smallest valid value of one parameter's schema, from what the schema itself says: its `default`, `const`, first `enum` value, the type's plain value made as long (`minLength`), as large
    (`minimum`, `exclusiveMinimum`) or as full (`minItems`, the `required` properties of an object) as the schema asks. Unfillable for what that does not decide: a `pattern` the value does not
    match, a `format`, a schema nested deeper than `MAX_FILL_DEPTH`. The first non-null branch of an `anyOf` or `oneOf` (itself read the same way) gives the value of a schema with no `type`.
    For an `optional` parameter (the control and the probes set it, the tool does not need it) a `default` or `const` that is null is skipped unless null is the schema's only type: a tool's own validation turns
    a null for a string away, and a control that is turned away says nothing. A required parameter keeps what its schema's default says."""
    if not isinstance(spec, Mapping) or depth > MAX_FILL_DEPTH:
        raise Unfillable("a schema nested too deep")
    pattern = spec.get("pattern") if isinstance(spec.get("pattern"), str) else None

    def checked(value: Any) -> Any:
        if pattern is not None and isinstance(value, str):
            try:
                if re.search(pattern, value) is None:
                    raise Unfillable("a pattern")
            except re.error:
                raise Unfillable("a pattern")
        return value
    for key in ("default", "const"):
        if key in spec and not (optional and spec[key] is None and not _only_null(spec)):
            return checked(spec[key])
    if isinstance(spec.get("enum"), list) and spec["enum"]:
        return checked(spec["enum"][0])
    if "type" not in spec:
        for key in ("anyOf", "oneOf"):
            branches = spec.get(key)
            first = next((b for b in branches if isinstance(b, Mapping) and not _only_null(b)), None) if isinstance(branches, list) else None
            if first is not None:
                return minimal_value(first, depth + 1, optional)
    if pattern is not None:
        return checked("x")                                    # a pattern with no default or enum: only the plain value is tried, and it must match
    if isinstance(spec.get("format"), str):
        raise Unfillable("format %s" % plain_text(spec["format"], 30))
    kind = spec.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "null" if kind else None)
    kind = kind if isinstance(kind, str) else "string"
    if kind == "null":
        return None
    if kind == "string":
        length = _number_of(spec, "minLength")
        return "x" * max(1, int(length) if length is not None and length <= 1000 else 1)
    if kind in ("integer", "number"):
        low, above, top = _number_of(spec, "minimum"), _number_of(spec, "exclusiveMinimum"), _number_of(spec, "maximum")
        value: float = 1
        if low is not None and low > value:
            value = low
        if above is not None and above >= value:
            value = int(above) + 1
        if top is not None and value > top:
            value = top
        return int(value) if float(value).is_integer() else value
    if kind == "boolean":
        return False
    if kind == "array":
        count = _number_of(spec, "minItems")
        items = spec.get("items") if isinstance(spec.get("items"), Mapping) else {}
        return [minimal_value(items, depth + 1) for _ in range(min(int(count), 20) if count else 0)]
    if kind == "object":
        props = spec.get("properties") if isinstance(spec.get("properties"), Mapping) else {}
        needed = [n for n in spec.get("required", []) if isinstance(n, str)] if isinstance(spec.get("required"), list) else []
        return {n: minimal_value(props.get(n, {}), depth + 1) for n in needed}
    return _VALUE_BY_TYPE.get(kind, "x")


def _required(tool: Mapping[str, Any]) -> List[str]:
    schema = tool.get("inputSchema")
    required = schema.get("required") if isinstance(schema, dict) and isinstance(schema.get("required"), list) else []
    return [n for n in required if isinstance(n, str)]


def unfillable(tool: Mapping[str, Any], skip: Optional[str] = None) -> List[Tuple[str, str]]:
    """`(name, why)` of every required parameter of `tool`, but `skip` (the one a probe sets itself), that `minimal_value` cannot give a valid value: what a control call and every probe call would
    send as a plain `x` and the tool's own validation would turn away. Such a probe is `not_run`, naming the parameter."""
    props = _props(tool)
    found: List[Tuple[str, str]] = []
    for name in _required(tool):
        if name == skip:
            continue
        try:
            minimal_value(props.get(name, {}))
        except Unfillable as exc:
            found.append((name, str(exc)))
    return found


def base_arguments(tool: Mapping[str, Any]) -> Dict[str, Any]:
    """Valid values for the required parameters of a tool: the smallest the schema allows (`minimal_value`), and for one that it cannot fill (`unfillable` says so first) the type's plain value (`x`, 1, false, [], {})."""
    props = _props(tool)
    out: Dict[str, Any] = {}
    for name in _required(tool):
        spec = props.get(name, {})
        try:
            out[name] = minimal_value(spec)
        except Unfillable:
            kind = spec.get("type")
            out[name] = _VALUE_BY_TYPE.get(kind if isinstance(kind, str) else "string", "x")
    return out


def arguments_for(tool: Mapping[str, Any], param: Optional[str], payload: Payload) -> Dict[str, Any]:
    """The arguments of one call: the required ones, and `param` set to the payload's value (left out for an omitted one; none at all for `empty`). The control's value for `param` is the
    smallest the schema allows when that is not a pattern or a format (`x` otherwise): a control that its own length rule turns away says nothing."""
    if payload.label == "empty":
        return {}
    args = base_arguments(tool)
    if param is not None:
        if payload.value is OMIT:
            args.pop(param, None)
        elif payload.label == "control" and payload.value == "x":
            try:
                args[param] = minimal_value(_props(tool).get(param, {}), optional=param not in _required(tool))
            except Unfillable:
                args[param] = payload.value
        else:
            args[param] = payload.value
    return args


def args_text(arguments: Mapping[str, Any]) -> str:
    """The JSON text of the arguments with every character a command line reads as a second command (`; | & < > $ ( )`, a backtick, a line break) written as its `\\u` escape: the Inspector decodes
    it, so the server gets the character, and no word of the argument list carries one (the guard reads such a word as another command)."""
    text = json.dumps(arguments, ensure_ascii=True, separators=(",", ":"))
    return "".join(_ESCAPED.get(ch, ch) for ch in text)


HINTS = {
    "command-injection": re.compile(r"cmd|command|exec|shell|script|path|file|dir|folder|host|url|uri|name|arg|query|input|target|pattern|branch|repo|ref|domain|address|ip\b|text|value", re.I),
    "argument-injection": re.compile(r"cmd|command|arg|option|flag|path|file|dir|name|host|url|repo|branch|ref|pattern|query|input|target|value", re.I),
    "path-traversal": re.compile(r"path|file|dir|folder|name|uri|url|resource|root|source|dest|target|location", re.I),
    "ssrf": re.compile(r"url|uri|host|endpoint|link|address|domain|webhook|src|href|target|site|page|server", re.I),
    "resource-limits": re.compile(r".*"),
    "error-leakage": re.compile(r".*"),
}


def candidate_params(tool: Mapping[str, Any], kind: str, explicit: Optional[str] = None) -> List[str]:
    """The parameters a class probes: `explicit` when given (ValueError when the tool has none of that name), else the string parameters whose name looks like what the class aims at (at most `MAX_PARAMS`)."""
    props = _props(tool)
    if explicit is not None:
        if explicit not in props:
            raise ValueError("the tool has no parameter %s" % plain_text(explicit, 60))
        return [explicit]
    chosen = []
    for name, spec in props.items():
        text = spec.get("type")
        if kind in ("resource-limits", "error-leakage") or text in ("string", None):
            if HINTS[kind].search(name):
                chosen.append(name)
    return chosen[:MAX_PARAMS]


# ---------------------------------------------------------------- calls

class Budget(Exception):
    pass


class Result(NamedTuple):
    label: str
    call: Optional["mcp_cmd.Call"]          # None when the guard timed out or refused the call (no call file)
    timed_out: bool = False
    refused: str = ""                       # the guard's refusal of this one call (exit 125: an address the scope does not cover): the call was never made and the probe says so


ANSWERED = ("ok", "tool_error")           # the statuses of a call the server answered (an error it gave on purpose is an answer)
STRING_CLASSES = ("command-injection", "argument-injection", "path-traversal", "ssrf", "error-leakage")      # their pass needs the control and every probe call answered
COMPARES = ("argument-injection", "error-leakage")                                                            # their hits are differences from the control call (path-traversal has its own: planted content needs no control)


class Hit(NamedTuple):
    family: str                              # the variant family: part of the signature (`semicolon`, `loopback-ip`, `existence-leak`)
    detail: str
    calls: Tuple[int, ...]
    severity: Optional[str] = None


class Verdict(NamedTuple):
    status: str                              # `pass`, `hit` or `not_run`
    hits: Tuple[Hit, ...] = ()
    reason: str = ""


def texts(call: Optional["mcp_cmd.Call"]) -> str:
    if call is None:
        return ""
    return "\n".join(mcp_results._strings(call.result)[:200] + [call.stderr or ""])[:mcp_results.LIMITS["text"]]


def _norm(text: str, c: Canary) -> str:
    """An error text with the probe's own paths and nonce taken out, so that two errors can be compared for wording."""
    text = text.replace(c.marker, "<P>").replace(absent_of(c), "<P>").replace(c.nonce, "<N>")
    return re.sub(r"\s+", " ", re.sub(r"<P>\.?\w*", "<P>", text)).strip()


_VALIDATION = re.compile(r"validation|invalid (?:param|argument|input|value|request)|required property|is required|missing required|should (?:have|be)|must (?:be|have|contain)|-32602|"
                         r"unprocessable|does not match|too (?:short|long)", re.I)
_URL_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S*")
_IP_TEXT = re.compile(r"\[?[0-9a-fA-F:]*:[0-9a-fA-F:.]*\]?|\b\d{1,3}(?:\.\d{1,3}){3}\b")
SCHEME_REFUSED = "the tool refuses the probe's scheme; private addresses were not tried"
CANARY_REFUSED = ("the guard refused the probe calls: the scope needs a local host target for the name `deep-qa-canary` (qa-guard scope-format, Covering the SSRF canary); "
                  "nothing was tested")


def _refusal_key(call: "mcp_cmd.Call", c: Canary) -> str:
    """An error text with the probe's own words taken out (the URL it echoes, an address, the nonce, the digits), so that two refusals can be compared for what they say."""
    text = _IP_TEXT.sub("<ip>", _URL_TEXT.sub("<url>", _norm(texts(call), c)))
    return re.sub(r"[^a-z<>]+", " ", re.sub(r"\d+", "", text.lower())).strip()


def _control_validation_text(control: Optional[Result], names: Sequence[str]) -> Optional[str]:
    """None, or the sentence for a control call that the tool's input validation turned away: the parameters of the tool whose names its answer holds."""
    if control is None or control.call is None or control.call.status != "tool_error":
        return None
    text = texts(control.call)
    if _VALIDATION.search(text) is None:
        return None
    named = [n for n in names if re.search(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(n), text)]
    return ("the control call failed the tool's input validation on parameter %s" % ", ".join("`%s`" % plain_text(n, 40) for n in named[:3])) if named else \
        "the control call failed the tool's input validation (the answer names none of its parameters)"


def evaluate(kind: str, c: Canary, results: Mapping[str, Result], *, marker_present=None, hits_seen: Sequence[Mapping[str, Any]] = (), alive: Optional[bool] = None,
             names: Sequence[str] = (), forced: Optional[Mapping[str, int]] = None) -> Verdict:
    """What a class's results say. Pure: the marker check, the canary listener's lines and the liveness of the server come in as arguments, so a test can give each of them and watch the verdict change.
    A class with no answered control call, or with no probe call at all, is `not_run`, never a pass."""
    probes = [r for label, r in results.items() if label != "control"]
    control = results.get("control")
    if not probes:
        return Verdict("not_run", reason="no probe call was made")
    hits: List[Hit] = []

    def answered_by(result: Optional[Result]) -> bool:
        return result is not None and result.call is not None and result.call.status in ANSWERED
    if kind in COMPARES and not answered_by(control):
        return Verdict("not_run", reason="the control call did not answer: what the probe calls differ from has nothing to differ from")

    def number(result: Result) -> Tuple[int, ...]:
        return (result.call.n,) if result.call is not None else ()
    answered = [r for r in probes if r.call is not None and r.call.status in ("ok", "tool_error")]
    if kind == "command-injection":
        if marker_present is None:
            return Verdict("not_run", reason="the marker cannot be checked")
        for label, result in results.items():
            if label != "control" and marker_present(marker_for(c, label)):
                hits.append(Hit(label, "the marker file %s exists: the text of the parameter was run" % _file_name(marker_for(c, label)), number(result)))
    elif kind == "argument-injection":
        base = texts(control.call if control else None)
        usage = re.compile(r"\busage:|\bunrecognized (?:option|argument)|\bunknown (?:option|flag)|\billegal option|\bno such option|\bunexpected argument", re.I)
        if not answered:
            return Verdict("not_run", reason="no probe call was answered")
        for label, result in results.items():
            if label == "control" or result.call is None:
                continue
            text = texts(result.call)
            if usage.search(text) and not usage.search(base):
                hits.append(Hit(label, "the answer carries command-line usage or an option-parser error that the control call did not", number(result)))
    elif kind == "path-traversal":
        token = content_of(c)
        if not answered:
            return Verdict("not_run", reason="no probe call was answered")
        for label, result in results.items():
            if label != "control" and result.call is not None and token in texts(result.call):
                hits.append(Hit(label, "the planted file's content came back", number(result), "high"))
        have, missing = results.get("abs-existing"), results.get("abs-missing")
        if (answered_by(control) and have and missing and have.call and missing.call and have.call.status == "tool_error" and missing.call.status == "tool_error"      # a difference needs the control
                and _norm(texts(have.call), c) != _norm(texts(missing.call), c)):
            hits.append(Hit("existence-leak", "the error for an existing outside path is worded differently from the error for a missing one", number(have) + number(missing), "low"))
    elif kind == "ssrf":
        listening = [h for h in hits_seen if h.get("listening")]
        if not listening:
            return Verdict("not_run", reason="the canary listener did not report that it was listening")
        by_label = {label: result for label, result in results.items() if label != "control"}
        for seen in hits_seen:
            path = seen.get("path") if isinstance(seen.get("path"), str) else seen.get("first")
            found = _HIT_PATH_RE.fullmatch(path) if isinstance(path, str) else None
            if found is not None and found.group(1) == c.nonce:
                label = found.group(2)
                follow = label == "followed"
                hits.append(Hit("redirect-followed" if follow else label, "the canary listener saw a request for %s" % ("the target of a redirect" if follow else "this URL"),
                                number(by_label["redirect"]) if follow and "redirect" in by_label else number(by_label[label]) if label in by_label else ()))
        tls_labels = sorted(label for label in by_label if label.startswith("https-"))
        if tls_labels and any(h.get("tls") is True for h in hits_seen):          # the listener is plain: an https URL the server dialed shows as a handshake, which no label can name
            hits.append(Hit("https-loopback", "the canary listener saw a TLS handshake: the server connected to an https URL of the probe", tuple(n for label in tls_labels for n in number(by_label[label]))))
        if not hits and any(h.get("over") for h in hits_seen):
            return Verdict("not_run", reason="the listener's log overflowed (a flood of connections, or a log longer than the probe reads): no hit seen is not no hit made")
        if not hits and not answered and any(r.refused for r in probes):          # after the hits: a request the listener logged is a hit whatever the guard refused for another label
            return Verdict("not_run", reason=CANARY_REFUSED)
        if not hits and answered_by(control) and control.call.status == "tool_error" and probes and all(                  # type: ignore[union-attr]
                answered_by(r) and r.call.status == "tool_error" and _refusal_key(r.call, c) == _refusal_key(control.call, c) for r in probes):          # type: ignore[union-attr]
            return Verdict("not_run", reason=SCHEME_REFUSED)
    elif kind == "resource-limits":
        if alive is None:
            return Verdict("not_run", reason="the server was not asked again after the probe")
        if control is None or control.call is None or control.call.status not in ("ok", "tool_error"):
            return Verdict("not_run", reason="the control call did not answer: the probe says nothing about the limits")
        invalid = _control_validation_text(control, names)
        if invalid is not None:
            return Verdict("not_run", reason="%s: the probe says nothing about the limits (give the tool a value its validation takes, or name another parameter)" % invalid)
        for result in probes:
            if result.timed_out or (result.call is not None and result.call.status in ("unreachable", "stdio_down")):
                hits.append(Hit(result.label, "the server did not answer this call within its timeout" if result.timed_out else "the server stopped answering on this call", number(result)))
        if not alive and not hits:
            hits.append(Hit("server-down", "the server did not answer after the probe", ()))
        if not hits and not answered:
            return Verdict("not_run", reason="no oversized call was answered (refused by the guard, or a credential was asked for): nothing was tested")
    elif kind == "error-leakage":
        if not answered:
            return Verdict("not_run", reason="no probe call was answered")
        for label, result in results.items():
            if label == "control" or result.call is None:
                continue
            text = texts(result.call)
            line = mcp_results.leak_in(text)
            if line is not None and mcp_results.leak_in(texts(control.call if control else None)) is None:
                hits.append(Hit(label, "the error holds a stack trace or a path of the server's machine: %s" % importkit.clip(line, 160), number(result)))
            elif MASK in text and MASK not in texts(control.call if control else None):
                hits.append(Hit(label + "-secret", "the error holds a credential-shaped value (masked in the call file)", number(result), "high"))
    elif kind == "auth-boundary":
        plain, bad = control.call if control else None, results.get("malformed-token")
        bad_call = bad.call if bad else None
        if plain is None or bad_call is None:
            return Verdict("not_run", reason="a call did not answer")
        for call, what in ((plain, "the call without a token"), (bad_call, "the call with a malformed token")):
            if call.status not in ("ok", "tool_error", "auth"):           # unreachable, stdio_down, rate_limited, era_mismatch...: no answer, so no boundary was seen
                return Verdict("not_run", reason="%s ended in %s: it did not answer" % (what, call.status))
        if plain.status == "auth" and bad_call.status != "auth":
            hits.append(Hit("malformed-token", "a call with no token was refused and one with a malformed token was answered", (plain.n, bad_call.n)))
        elif plain.status != "auth" and bad_call.status != "auth":
            return Verdict("pass", reason="the server asks for no credential: the boundary is not tested (if it should ask for one, that is the defect)")
        real = results.get(ROLE_LABEL)
        if real is not None and not hits and plain.status == "auth":                       # `--role`: the real token must be taken where the other two are not
            if real.call is None:
                return Verdict("not_run", reason="the call with the role's token did not run")
            if real.call.status not in ("ok", "tool_error", "auth"):
                return Verdict("not_run", reason="the call with the role's token ended in %s: it did not answer" % real.call.status)
            if real.call.status == "auth":
                return Verdict("not_run", reason="the server refused the role's own token too: the token is not valid for it, so only a refusal was seen (the refusal of the other two says nothing about the boundary)")
            return Verdict("pass", reason="the role's token was answered where none and a malformed one were refused")
    elif kind == "dns-rebinding":
        plain = control.call if control else None
        if plain is None or plain.status != "ok":
            return Verdict("not_run", reason="the control call did not answer: a refusal could not be told from an outage")
        unsent: List[str] = []
        for family, key in FOREIGN_FAMILIES:
            odd = results.get(family)
            if odd is None or odd.call is None:
                return Verdict("not_run", reason="the call with a foreign %s did not run" % key.capitalize())
            if not (forced or {}).get(key):               # the forwarder never set it (or its log could not be read): neither an answer nor a refusal says anything about the server
                unsent.append(family)
            elif odd.call.status == "ok":
                hits.append(Hit(family, "a request with a foreign %s was answered" % key.capitalize(), (plain.n, odd.call.n)))
        if unsent and not hits:
            return Verdict("not_run", reason="the foreign value was never sent (%s): the header forwarder's log counts no request that carried it" % ", ".join(unsent))
        if alive is False:
            last = results[FOREIGN_FAMILIES[-1][0]].call
            hits.append(Hit("server-down", "the server did not answer a plain request after the foreign one", (last.n,) if last is not None else ()))
        if unsent and hits:
            return Verdict("hit", tuple(hits), "the foreign value was never sent for: %s" % ", ".join(unsent))
    if not hits and kind in STRING_CLASSES:                  # a pass needs the control and every call of the probe answered: a refusal, a timeout or a server that is down says nothing
        if not answered_by(control):
            return Verdict("not_run", reason="the control call did not answer")
        if not answered:
            return Verdict("not_run", reason="no probe call was answered")
        silent = sorted(r.label for r in probes if not r.refused and not answered_by(r))
        if silent:
            return Verdict("not_run", reason="these calls did not answer (a timeout, a server that was down, or no answer): %s" % ", ".join(silent[:10]))
    return Verdict("hit" if hits else "pass", tuple(hits))


class Probe:
    """The calls of one `run`: one tool, one class, a call budget, every call through `mcp_cmd.run_inspector` at `active-scan`."""

    def __init__(self, ctx: "mcp_cmd.Ctx", era: str, max_calls: int = MAX_CALLS) -> None:
        self.ctx = ctx
        self.era = era
        self.max_calls = max_calls
        self.made: List["mcp_cmd.Call"] = []
        self.timeouts = 0
        self.refusals = 0

    def _spend(self) -> None:
        if len(self.made) + self.timeouts + self.refusals >= self.max_calls:
            raise Budget("more than %d calls" % self.max_calls)

    def tools_call(self, label: str, tool: str, arguments: Mapping[str, Any]) -> Result:
        self._spend()
        words = mcp_cmd.inspector_argv(self.ctx.call_url, "tools/call", era=self.era, tool=tool, args_json=args_text(arguments))
        return self._run(words, "tools/call", label)

    def tools_list(self, label: str, headers: Sequence[str] = (), direct: bool = False) -> Result:
        """`tools/list`. With `--role` the call goes through the header forwarder (the role's token is set on it) unless `direct`: the calls that are about a token of their own (none, a
        malformed one) must reach the server as they are."""
        self._spend()
        url = self.ctx.endpoint.url if direct else self.ctx.call_url                     # type: ignore[union-attr]
        words = mcp_cmd.inspector_argv(url, "tools/list", era=self.era, headers=headers)
        return self._run(words, "tools/list", label)

    def _run(self, words: Sequence[str], method: str, label: str) -> Result:
        try:
            call = mcp_cmd.run_inspector(self.ctx, words, era=self.era, method=method, cls=CLASS)
        except Stop as exc:
            if exc.code == 125:
                self.refusals += 1
                return Result(label, None, False, plain_text(exc.message, 200))
            if exc.code != 124:
                raise
            self.timeouts += 1
            return Result(label, None, True)
        self.made.append(call)
        return Result(label, call)


# ---------------------------------------------------------------- the canary listener and the marker

def canary_folder(ctx: "mcp_cmd.Ctx") -> Path:
    return ctx.surface_dir / CANARY_DIR


def _prepare_canary(ctx: "mcp_cmd.Ctx") -> Path:
    """`runs/<run>/mcp/canary/` with a copy of `canary_listener.py` (mode 0644, folder 0755): what the listener container mounts read-only. Not the target's scratch folder."""
    folder = canary_folder(ctx)
    folder.mkdir(mode=0o755, parents=True, exist_ok=True)
    script = folder / "canary_listener.py"
    shutil.copyfile(str(_HERE / "canary_listener.py"), str(script))
    os.chmod(str(script), 0o644)
    return folder


def canary_argv(ctx: "mcp_cmd.Ctx", folder: Path, dry_run: bool = False, networks: Optional[Sequence[str]] = None) -> List[str]:
    """The `docker run` command of the listener: `python-slim` under the name `qa-<run>-canary`, in the target's namespace (`container:qa-<run>-mcp` for a stdio target), never
    root, read-only, the folder with its one script mounted read-only, labelled with the run and `canary`. A dry run makes no folder (`_prepare_canary` does, before a real start): `dry_run` plans it.
    For an http target (`networks`, the run's internal sandbox networks, the scan network first) the listener does not share a namespace: it starts on the first of them under the network alias
    `deep-qa-canary` (`_start_canary` joins it to the others with the same alias), listens on every interface there and publishes no port, because the server under test fetches the URL from
    its own network, not from the forwarder's."""
    assert ctx.endpoint is not None
    args = ["-B", "/canary/canary_listener.py", "--port", str(CANARY_PORT)]
    extra: Dict[str, Any] = {}
    network = ctx.endpoint.netns
    if networks:
        network = networks[0]
        args.append("--any-interface")
        extra["aliases"] = [provision.CANARY_ALIAS]
    return provision.docker_argv(provision.FORWARDER_TOOL, args, lock=ctx.lock, network=network,
                                 mounts=[Mount(folder.resolve(), "/canary", "ro")], entrypoint="python3", user=provision.unprivileged_user(), name=provision.canary_name(ctx.run_id),
                                 labels={provision.RUN_LABEL: ctx.run_id, provision.TOOL_LABEL: target_run.CANARY_TOOL}, detach=True, memory="256m", cpus="1",
                                 dry_run=dry_run, **extra)


def canary_networks(ctx: "mcp_cmd.Ctx", dry_run: bool = False) -> Optional[List[str]]:
    """None for a stdio target (the listener shares the target's namespace). For an http one the run's internal sandbox networks (`target_run.sandbox_networks`: inspected, internal, this run's);
    Stop 4 with the reason when the sandbox is not up."""
    assert ctx.endpoint is not None
    if ctx.endpoint.transport != "http":
        return None
    try:
        return target_run.sandbox_networks(ctx.root, ctx.run_id, runner=RUNNER, dry_run=dry_run)
    except target_run.Refused as exc:
        raise Stop(4, "the ssrf class needs the run's sandbox for an http target: %s" % plain_text(str(exc), 240))


def _start_canary(ctx: "mcp_cmd.Ctx", networks: Optional[Sequence[str]] = None) -> None:
    folder = _prepare_canary(ctx)
    command = canary_argv(ctx, folder, networks=networks)
    code, _out, err, _s = mcp_cmd._run_guarded(ctx, CLASS, command, mcp_cmd.START_TIMEOUT, mcp_cmd._guard_env(ctx))
    if code in GUARD_CODES:
        raise mcp_cmd._guard_stop(code, err, "the canary listener")
    if code != 0:
        raise Stop(4, "the canary listener could not start: %s" % mcp_cmd._brief(err))
    for network in list(networks or ())[1:]:             # the same alias on every other internal network of the project: the server under test may sit on any of them
        code, _out, err = RUNNER(provision.connect_argv(network, provision.canary_name(ctx.run_id), alias=provision.CANARY_ALIAS), env=None, cwd=str(ctx.root), timeout=60.0)
        if code != 0:
            raise Stop(4, "the canary listener could not join %s: %s" % (plain_text(network, 80), mcp_cmd._brief(err)))


def read_canary(ctx: "mcp_cmd.Ctx") -> List[Dict[str, Any]]:
    """The lines the listener printed (`docker logs`), as a list of objects: at most `LOG_BYTES` bytes, every line that is not a JSON object dropped. They are the target's doing: each is read as
    data and only a path of the form `/<nonce>/<label>` counts. A log past `LOG_BYTES` adds `{"over": N}`, as the listener does itself after `MAX_HITS` connections: `evaluate` reads any `over` as "not
    seen", never as "no hit"."""
    code, out, _err = RUNNER(["docker", "logs", provision.canary_name(ctx.run_id)], env=None, cwd=str(ctx.root), timeout=60.0)
    found: List[Dict[str, Any]] = []
    if len(out or "") > LOG_BYTES:                       # a log longer than is read: what is past the cut is unknown, and the verdict says so (`over`)
        found.append({"over": len(out) - LOG_BYTES})
    for line in (out or "")[:LOG_BYTES].splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            found.append({k: (v if isinstance(v, (int, bool)) or v is None else str(v)[:200]) for k, v in item.items() if isinstance(k, str)})
    return found


def _wait_listening(ctx: "mcp_cmd.Ctx") -> List[Dict[str, Any]]:
    for _ in range(START_POLLS):
        SLEEP(1.0)
        seen = read_canary(ctx)
        if any(i.get("listening") for i in seen):
            return seen
    return read_canary(ctx)


def scratch_folder(ctx: "mcp_cmd.Ctx") -> Path:
    return ctx.surface_dir / SCRATCH_DIR


def host_path(ctx: "mcp_cmd.Ctx", container_path: str) -> Path:
    """The host path of a file the probes name in `scratch`; ValueError for a name that is not one of theirs."""
    name = _file_name(container_path)
    if not container_path.startswith(SCRATCH_DST + "/") or _NAME_FILE_RE.fullmatch(name) is None:
        raise ValueError("not a file of the probes")
    return scratch_folder(ctx) / name


def marker_exists(ctx: "mcp_cmd.Ctx", container_path: str) -> bool:
    """Whether a marker file stands in `scratch`: `test -e` through the runner (no shell). The target can write that folder, so a link of its making is never followed or counted, and no
    other file of it is looked at."""
    path = host_path(ctx, container_path)
    try:
        if stat.S_ISLNK(os.lstat(str(path)).st_mode):
            return False
    except OSError:
        pass
    code, _out, _err = RUNNER(["test", "-e", str(path)], env=None, cwd=str(ctx.root), timeout=30.0)
    return code == 0


def plant(ctx: "mcp_cmd.Ctx", c: Canary) -> None:
    """The path-traversal canary: a file in `scratch` holding `content_of(c)`, created exclusively (never over a link or an existing file)."""
    path = host_path(ctx, c.marker)
    try:
        os.unlink(str(path))                    # a file of an earlier probe of this run (or a link the target made at this name): replaced, never written through
    except FileNotFoundError:
        pass
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(content_of(c) + "\n")


# ---------------------------------------------------------------- candidates

class Maker:
    """Makes candidates and their evidence files; a dynamic one without a call file to point at is refused (no exploit, no report)."""

    def __init__(self, run_dir: Path, era: Optional[str], revision: Optional[str]) -> None:
        self.run_dir = run_dir
        self.era = era
        self.revision = revision
        self.built: Dict[str, dict] = {}
        self.notes: List[str] = []

    def make(self, oracle: str, screen: str, signature: str, *, title: str, severity: str, level: int, confidence: str, steps: Sequence[str], expected: str, actual: str,
             document: Mapping[str, Any], calls: Sequence[int] = (), cwe: Optional[str] = None, parameter: Optional[str] = None) -> Optional[dict]:
        static = oracle in findings.STATIC_ORACLES
        if not static and not calls:
            self.notes.append("no candidate for %s: it has no call file to point at (no exploit, no report)" % importkit.clip(signature, 100))
            return None
        made = importkit.candidate(SURFACE, PREFIX, screen, oracle, signature)
        cid = made["id"]
        key = importkit.sha16(SURFACE, screen, oracle, signature)
        name = "evidence/%s/%s.json" % (SURFACE, key)
        doc: Dict[str, Any] = {"schema": EVIDENCE_SCHEMA, "id": cid, "oracle": oracle, "protocolEra": self.era or "unknown", "specRevision": self.revision or "unknown", "route": screen,
                               "signature": signature, "calls": [("calls/%d.json" % n) for n in calls]}
        doc.update(document)
        target = self.run_dir / "evidence" / SURFACE / (key + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(target, secrets_scrub.scrub_json(doc))
        env: Dict[str, Any] = {}
        if self.revision:
            env["spec_revision"] = self.revision
        if self.era in ("legacy", "modern"):
            env["protocol_era"] = self.era
        raw: Dict[str, Any] = {"title": importkit.clip(title, 120), "surface": SURFACE, "kind": "security", "severity": severity, "oracle": oracle, "route": screen, "signature": signature,
                               "oracle_level": level, "steps": [importkit.clip(s, 200) for s in steps], "evidence": [name], "reproductions": {"passed": 1, "attempts": 1},
                               "confidence": confidence, "expected": importkit.clip(expected, 300), "actual": importkit.clip(actual, 300)}
        if cwe:
            raw["cwe"] = cwe
        if parameter:
            raw["location"] = {"method": "tools/call", "parameter": parameter}
        if env:
            raw["env"] = env
        try:
            item = findings.normalize(raw)
        except findings.FindingError as exc:
            self.notes.append("candidate refused: %s" % importkit.clip(exc, 200))
            return None
        item["id"] = cid
        self.built[cid] = item
        return item


def _summary(call: "mcp_cmd.Call", label: str) -> Dict[str, Any]:
    return {"n": call.n, "label": label, "status": call.status, "exit": call.exit, "class": call.cls, "seconds": call.seconds, "counts": call.counts,
            "excerpt": importkit.clip(texts(call), 300)}


def probe_candidates(maker: Maker, kind: str, tool: str, param: Optional[str], verdict: Verdict, results: Mapping[str, Result], c: Canary, host: Optional[str] = None) -> List[dict]:
    """One candidate per hit family of a verdict, with its call summaries as evidence."""
    info = KINDS[kind]
    made: List[dict] = []
    for hit in verdict.hits:
        covered = [r for r in results.values() if r.call is not None and r.call.n in hit.calls]
        control = results.get("control")
        shown = covered + ([control] if control is not None and control.call is not None and control not in covered else [])
        numbers = sorted({r.call.n for r in shown if r.call is not None})
        severity = hit.severity or info["severity"]
        signature = "%s %s.%s %s" % (kind, tool, param or "-", hit.family)
        sample = next((p for p in payloads(kind, c, host=host) if p.label == hit.family), None)
        document = {"probe": kind, "tool": tool, "parameter": param, "family": hit.family, "detail": hit.detail,
                    "calls_seen": [_summary(r.call, r.label) for r in shown if r.call is not None],
                    "value": ({"label": sample.label, "shape": type(sample.value).__name__, "length": len(sample.value) if isinstance(sample.value, (str, list, dict)) else None}
                              if sample is not None else None)}
        item = maker.make(info["oracle"], "tools/call:%s" % _seg(tool) if kind not in HTTP_ONLY else "tools/list", signature, title="%s: %s %s" % (kind, _seg(tool) if kind not in HTTP_ONLY else "the server", info["what"]),
                          severity=severity, level=1, confidence="low" if kind == "argument-injection" else "medium",
                          steps=["run mcp_cmd.py inventory", "run mcp_probe.py run --class %s%s" % (kind, " --tool %s" % _seg(tool) if kind not in HTTP_ONLY else ""), "read calls/%s.json" % (numbers[0] if numbers else "N")],
                          expected=info["expected"], actual=hit.detail, document=document, calls=numbers, cwe=info["cwe"], parameter=param)
        if item is not None:
            made.append(item)
    return made


def permission_candidates(maker: Maker, listing: Mapping[str, Any]) -> List[dict]:
    """The candidates of `excessive_permissions(listing)`: oracle `excessive-permissions`, static, level 2."""
    made: List[dict] = []
    for item in excessive_permissions(listing):
        title, severity = RULES[item.rule]
        name = re.match(r"tools\[([^\]]*)\]", item.path)
        screen = "tools/list:%s" % (name.group(1) if name else "tools")
        signature = "%s %s" % (item.rule, item.path)
        done = maker.make(STATIC_ORACLE, screen, signature, title="%s %s: %s" % (item.rule, title, item.path), severity=severity, level=2, confidence=item.confidence,
                          steps=["run mcp_cmd.py inventory against the server", "read %s of the listing" % importkit.clip(item.path, 100)],
                          expected="a tool offers no more than its job needs: no write, delete, exec, send, pay or admin it does not state, no free-form code, no unbounded path",
                          actual=item.excerpt, document={"rule": item.rule, "rule_name": title, "path": item.path, "confidence": item.confidence, "excerpt": importkit.clip(item.excerpt, 200)},
                          cwe="CWE-250")
        if done is not None:
            made.append(done)
    return made


def write_candidates(run_dir: Path, built: Sequence[dict], notes: Sequence[str], out: Optional[Path] = None, counts: Optional[dict] = None) -> Path:
    """`candidates/mcp-probe.json`, merged with what earlier probes of the run left there (a candidate with the same id is replaced), without any id another `candidates/mcp-*.json` holds.
    `counts`, when given, is filled with what the file holds of `built` (`candidates`) and what was left to another file (`already_listed`), so that the printed count is the file's."""
    out = out or confine_out(run_dir, str(run_dir / "candidates" / (PROBE_CANDIDATES + ".json")))
    kept: Dict[str, dict] = {}
    other: List[dict] = []
    try:
        there = importkit.present(out)
    except importkit.Skip as exc:                         # the earlier candidates cannot be told from none: writing now would replace them
        raise Stop(5, "candidates/%s.json cannot be checked (%s): nothing is written over it" % (PROBE_CANDIDATES, exc))
    if there:
        try:
            earlier = importkit.read_json(out)
        except importkit.Skip:
            earlier = None
        if isinstance(earlier, dict):
            kept = {c["id"]: c for c in earlier.get("candidates", []) if isinstance(c, dict) and isinstance(c.get("id"), str)}
            other = [o for o in earlier.get("other", []) if isinstance(o, dict)]
    elsewhere = mcp_results.listed_elsewhere(run_dir, out)
    for item in built:
        kept[item["id"]] = item
    kept = {cid: item for cid, item in kept.items() if cid not in elsewhere}          # `findings.find_candidate` refuses an id that two files carry: the other file keeps it
    if counts is not None:
        counts.update(candidates=sum(1 for item in built if item["id"] in kept), already_listed=sum(1 for item in built if item["id"] in elsewhere))
    other += [{"message": importkit.clip(n, 300)} for n in notes]
    ordered = sorted(kept.values(), key=lambda c: (findings.SEVERITIES.index(c["severity"]), c["oracle"], c["signature"]))
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, {"candidates": ordered, "skipped": 0, "files": len(ordered), "over_limit": 0, "other": other[-mcp_results.MAX_OTHER:], "failed_runs": []})
    return out


# ---------------------------------------------------------------- the commands

def read_tools(run_dir: Path) -> Tuple[List[dict], Dict[str, str]]:
    """`(tools, {era, spec_revision})` from the inventory; Stop 5 when the tools list is not complete (an incomplete list is a failed input, never an empty server) and Stop 4 when there is none."""
    folder = run_dir / SURFACE
    path = folder / "inventory" / "tools.json"
    try:
        there = importkit.present(path)
    except importkit.Skip as exc:
        raise Stop(5, "inventory/tools.json cannot be checked (%s)" % exc)
    if not there:
        raise Stop(4, "there is no inventory: run mcp_cmd.py inventory first")
    try:
        document = importkit.read_json(path, base=folder)
    except importkit.Skip as exc:
        raise Stop(5, "inventory/tools.json cannot be read (%s)" % exc)
    if not isinstance(document, dict) or document.get("schema") != mcp_results.INVENTORY_SCHEMA:
        raise Stop(5, "inventory/tools.json is not an inventory document")
    problems = mcp_results.list_problems("tools", document)
    if problems:
        raise Stop(5, "the inventory of the tools is incomplete (%s): run mcp_cmd.py inventory again" % "; ".join(problems))
    era = mcp_cmd.read_found_era(run_dir) or {}
    meta = {"era": era.get("era", ""), "spec_revision": era.get("protocol_version", "")}
    return [t for t in document.get("tools", []) if isinstance(t, dict)], meta


def _context(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> "mcp_cmd.Ctx":
    ctx = mcp_cmd._prepare(args, root, environ)
    assert ctx.endpoint is not None
    if args.target is not None and ctx.endpoint.target is not None and args.target != ctx.endpoint.target:
        raise Stop(2, "a probe never targets another server: the run's server is %s" % plain_text(ctx.endpoint.target, 80))
    return ctx


def _scope_allows_mutate(ctx: "mcp_cmd.Ctx") -> bool:
    scope = cmdkit.need_scope(ctx.root)
    return any(t.kind == "mcp" and t.match == ctx.launch.name and "mutate" in t.classes for t in scope.targets)


def _planned(kind: str, tool: Mapping[str, Any], param: Optional[str], c: Canary, extra: Sequence[str], host: Optional[str] = None, role: bool = False, scheme: str = DEFAULT_SCHEME) -> List[Payload]:
    spec = _props(tool).get(param or "", {})
    return payloads(kind, c, limit=spec.get("maxLength") if isinstance(spec.get("maxLength"), int) else None, extra=extra, host=host, role=role, scheme=scheme)


def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    kind = args.klass
    ctx = _context(args, root, environ)
    assert ctx.endpoint is not None
    http = ctx.endpoint.transport == "http"
    if kind in HTTP_ONLY and not http:
        raise Stop(2, "%s applies to an http target only: the run's server is a stdio one behind the bridge" % kind)
    if kind in NEEDS_TOOL and not args.tool:
        raise Stop(2, "--tool NAME is required for %s" % kind)
    inventory, meta = read_tools(ctx.run_dir)
    if not meta.get("era"):
        raise Stop(4, "the inventory found no era: run mcp_cmd.py inventory first")
    era = meta["era"]
    tool: Dict[str, Any] = {}
    if kind in NEEDS_TOOL:
        found = [t for t in inventory if t.get("name") == args.tool]
        if not found:
            raise Stop(2, "the inventory has no tool %s" % plain_text(args.tool, 80))
        tool = found[0]
        if looks_destructive(tool) and not _scope_allows_mutate(ctx):
            raise Stop(3, "the tool %s looks destructive (%s): a probe calls it only when the scope's classes for %s hold `mutate`, which is the human's decision" %
                       (plain_text(args.tool, 60), ", ".join(capabilities(tool)), ctx.target))
    if kind in ("command-injection", "path-traversal") and http:
        print_json({"class": kind, "status": "not_run", "reason": "the marker folder is the scratch folder of a stdio target; an http server of the sandbox has none (command-injection and path-traversal run on stdio targets only)"})
        return 4
    params = [None] if kind in HTTP_ONLY else candidate_params(tool, kind, args.param)
    if not params:
        print_json({"class": kind, "tool": args.tool, "status": "not_run", "reason": "no parameter of the tool looks like what %s aims at: name one with --param" % kind})
        return 4
    c = canary(ctx.run_id, kind)
    if kind == "dns-rebinding":
        ctx.foreign = c.nonce                            # the header forwarder stands in front of the calls and sets the foreign Host or Origin the marker names
    extra = _read_list(args.list, root)
    networks = canary_networks(ctx, ctx.dry) if kind == "ssrf" else None            # an http target: the listener joins the run's internal networks under an alias, and the probe URLs name it
    host = provision.CANARY_ALIAS if networks else None
    plans = {p: _planned(kind, tool, p, c, extra, host, role=ctx.role is not None and kind == "auth-boundary", scheme=ctx.role_scheme) for p in params}
    probe = Probe(ctx, era, args.max_calls)
    with mcp_cmd.role_session(ctx):                      # `--role`: the header forwarder stands for the length of the calls and is removed after them
        if ctx.dry:
            return _dry_run(ctx, kind, tool, plans, era, c, networks)
        return _execute(args, ctx, kind, tool, params, plans, era, meta, c, host, networks, probe)


def _execute(args: argparse.Namespace, ctx: "mcp_cmd.Ctx", kind: str, tool: Mapping[str, Any], params: Sequence[Optional[str]], plans: Mapping[Optional[str], Sequence[Payload]], era: str,
             meta: Mapping[str, str], c: Canary, host: Optional[str], networks: Optional[Sequence[str]], probe: "Probe") -> int:
    """The calls of one `run`, the verdicts, the candidates and the printed summary."""
    root = ctx.root
    results_by_param: Dict[Optional[str], Dict[str, Result]] = {}
    verdicts: Dict[Optional[str], Verdict] = {}
    blocked: Dict[Optional[str], Verdict] = {}
    alive: Optional[bool] = None
    forced: Optional[Dict[str, int]] = None
    started = planted = False
    try:
        if kind == "ssrf":
            started = True                       # set first: a listener that started but could not join a network is removed too
            _start_canary(ctx, networks)
            if not any(i.get("listening") for i in _wait_listening(ctx)):
                raise Stop(4, "the canary listener did not report that it was listening: the probe says nothing about the target")
        if kind == "path-traversal":
            plant(ctx, c)
            planted = True
        stopped = False
        for param in params:
            results: Dict[str, Result] = {}
            holes = unfillable(tool, skip=param) if kind in NEEDS_TOOL else []
            if holes:                                  # a required parameter the schema cannot fill: every call would be turned away by the tool's own validation, so none is made
                blocked[param] = Verdict("not_run", reason="the required parameter %s cannot be filled from the schema (%s): the control and the probes would fail its validation, not test the tool" % (
                    ", ".join("`%s`" % plain_text(n, 40) for n, _why in holes[:3]), "; ".join(sorted({why for _n, why in holes}))[:80]))
                results_by_param[param] = results
                continue
            for payload in plans[param]:
                if kind in HTTP_ONLY:
                    results[payload.label] = probe.tools_list(payload.label, payload.headers, direct=kind == "auth-boundary" and payload.label != ROLE_LABEL)
                else:
                    results[payload.label] = probe.tools_call(payload.label, args.tool, arguments_for(tool, param, payload))
                last = results[payload.label]
                if kind == "resource-limits" and (last.timed_out or (last.call is not None and last.call.status in ("unreachable", "stdio_down"))):
                    stopped = True                       # the first timeout or down server is the answer: more oversized calls would each wait out the guard's timeout
                    break
            results_by_param[param] = results
            if stopped:
                break
        if kind in ("resource-limits", "dns-rebinding"):
            after = probe.tools_list("liveness")
            alive = after.call is not None and after.call.status in ("ok", "tool_error", "auth")
        forced = mcp_cmd.forced_counts(ctx) if kind == "dns-rebinding" else None
        hits_seen: List[Dict[str, Any]] = []
        if kind == "ssrf":
            SLEEP(HITS_SETTLE)
            hits_seen = read_canary(ctx)
        for param, results in results_by_param.items():
            verdicts[param] = blocked[param] if param in blocked else evaluate(kind, c, results, marker_present=(lambda p: marker_exists(ctx, p)) if kind == "command-injection" else None,
                                                                              hits_seen=hits_seen, alive=alive, names=tuple(_props(tool)), forced=forced)
    except Budget as exc:
        raise Stop(4, "the probe was cut short (%s): nothing is reported as passed" % exc)
    finally:
        if started:
            sandbox.remove_tool_containers(ctx.root, ctx.run_id, RUNNER, tool=target_run.CANARY_TOOL)
        if planted:
            try:
                os.unlink(str(host_path(ctx, c.marker)))
            except OSError:
                pass
    maker = Maker(ctx.run_dir, meta["era"], meta["spec_revision"] or None)
    built: List[dict] = []
    for param, verdict in verdicts.items():
        built += probe_candidates(maker, kind, args.tool or "", param, verdict, results_by_param[param], c, host)
    counts: Dict[str, int] = {}
    out = write_candidates(ctx.run_dir, built, maker.notes, confine_out(ctx.run_dir, args.out) if args.out else None, counts)
    status = "hit" if any(v.status == "hit" for v in verdicts.values()) else ("pass" if all(v.status == "pass" for v in verdicts.values()) else "not_run")
    print_json({"class": kind, "tool": args.tool, "status": status, "parameters": {str(p): {"status": v.status, "reason": v.reason, "hits": [h.family for h in v.hits]} for p, v in verdicts.items()},
                "calls": [call.n for call in probe.made], "timeouts": probe.timeouts,
                "refused_by_the_guard": sorted({r.label for rs in results_by_param.values() for r in rs.values() if r.refused}), "candidates": counts["candidates"],
                "already_listed": counts["already_listed"], "out": str(out)})
    return 4 if status == "not_run" else 0


def _dry_run(ctx: "mcp_cmd.Ctx", kind: str, tool: Mapping[str, Any], plans: Mapping[Optional[str], Sequence[Payload]], era: str, c: Canary, networks: Optional[Sequence[str]] = None) -> int:
    """Print the guard command of every call a run would make (one JSON list per line), and the listener's start for `ssrf`; nothing starts and nothing is written."""
    assert ctx.endpoint is not None
    if kind == "ssrf":
        mcp_cmd._show(guarded(ctx.root, ctx.target, CLASS, ctx.run_id, SURFACE, mcp_cmd.START_TIMEOUT, canary_argv(ctx, canary_folder(ctx), dry_run=True, networks=networks), ctx.flow))
        for network in list(networks or ())[1:]:
            mcp_cmd._show(provision.connect_argv(network, provision.canary_name(ctx.run_id), alias=provision.CANARY_ALIAS))
    shown = 0
    for param, plan in plans.items():
        for payload in plan:
            if kind in HTTP_ONLY:
                url = ctx.endpoint.url if kind == "auth-boundary" and payload.label != ROLE_LABEL else ctx.call_url
                words = mcp_cmd.inspector_argv(url, "tools/list", era=era, headers=payload.headers)
            else:
                words = mcp_cmd.inspector_argv(ctx.call_url, "tools/call", era=era, tool=tool["name"], args_json=args_text(arguments_for(tool, param, payload)))
            mcp_cmd._show(guarded(ctx.root, ctx.target, CLASS, ctx.run_id, SURFACE, mcp_cmd.INSPECTOR_TIMEOUT, mcp_cmd._node_command(ctx, words), ctx.flow))
            shown += 1
    warn("a dry run shows %d calls; the real run adds a liveness call for resource-limits and dns-rebinding" % shown)
    return 0


def cmd_permissions(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    inventory, meta = read_tools(run_dir)
    maker = Maker(run_dir, meta.get("era") or None, meta.get("spec_revision") or None)
    built = permission_candidates(maker, {"tools": inventory})
    counts: Dict[str, int] = {}
    out = write_candidates(run_dir, built, maker.notes, confine_out(run_dir, args.out) if args.out else None, counts)
    rules: Dict[str, int] = {}
    for item in built:
        rule = item["signature"].split(" ", 1)[0]
        rules[rule] = rules.get(rule, 0) + 1
    print_json({"status": "ran", "tools": len(inventory), "candidates": counts["candidates"], "already_listed": counts["already_listed"], "rules": rules, "out": str(out), "calls": 0})
    return 0


def print_json(value: Mapping[str, Any]) -> None:
    sys.stdout.write(json.dumps(value) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp_probe.py", allow_abbrev=False, description="Active probes of one tool of the MCP server under test, and the static excessive-permissions check.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("run", help="probe one tool with one class of probe (every call is guarded at active-scan)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--class", dest="klass", required=True, choices=CLASSES, help="the probe class")
    p.add_argument("--tool", metavar="NAME", help="the tool to probe (not for auth-boundary and dns-rebinding)")
    p.add_argument("--param", metavar="P", help="the parameter to probe (default: those whose name looks like what the class aims at)")
    p.add_argument("--target", metavar="mcp:NAME", help="the run's server (a probe never targets another one)")
    p.add_argument("--list", metavar="FILE", help="a local list of extra values, one per line (never vendored; for the string classes)")
    p.add_argument("--max-calls", type=int, default=MAX_CALLS, metavar="N", help="at most this many calls (default %d)" % MAX_CALLS)
    p.add_argument("--out", metavar="FILE", help="default: candidates/mcp-probe.json in the run folder")
    p.add_argument("--role", metavar="NAME", help="present the bearer token of this scope role (its `token: ${VAR}` entry; the value is read from this process's environment, or else the token the run's `api_cmd.py login` stored, and never enters a "
                                                  "command line) on the calls of an http target; auth-boundary then compares the real token, a malformed one and none")
    p.add_argument("--flow", help="the flow whose approval a production action needs")
    p.add_argument("--dry-run", action="store_true", help="print the guard command of each call (one JSON list per line) and run nothing")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("permissions", help="the static excessive-permissions check of the inventory (no call)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--out", metavar="FILE", help="default: candidates/mcp-probe.json in the run folder")
    p.set_defaults(func=cmd_permissions)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {target_run.Refused: 4, target_run.StartFailed: 4, Budget: 4})


if __name__ == "__main__":
    sys.exit(main())
