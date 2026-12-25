"""The app model of deep-qa: one graph of pages, forms and API operations, filled from several sources.

The model is `<project>/.deep-qa/app-model.json`: `nodes` keyed by node id and `edges`. Static extractors fill it
from the source (Noir, an OpenAPI document, the routes of a Next.js app, the plugin's own ast-grep rules for
Payload, Directus and React Navigation); dynamic sightings fill it from a HAR file and from exploration (`add`). A node seen both
ways has source `both`. Every importer reads at most 16 MiB of strict UTF-8 JSON, nested at most 64 levels, with
at most 20000 entries; an entry without the fields it needs is skipped and counted, and every text field is
masked and cut to 300 characters. Writes hold a lock and replace the file atomically.

Android: `import-android-manifest` reads a manifest (the project's source one, or a merged one from a build): every activity is a `page` node
`android:/<ActivityName>` that records whether it is exported and which deep links it takes, and `usesCleartextTraffic` and `debuggable` are kept
as facts of the package under `android`. `import-hierarchy` reads a `uiautomator dump` into the page `android:/<screen>` (the resource id, the
class and the boolean flags of its elements) and, when the screen has an editable field, the form `android:/<screen>#form`; the dump's `text` and
`content-desc` are never kept, because they can hold what a user typed. Both XML files are read with `xmlsafe` (no document type, bounded).

MCP: `import-mcp-tools` reads what `mcp_cmd.py inventory` left (or an Inspector list result): every tool, prompt and resource becomes the `operation` node `mcp:ANY:/tools/<name>`, `mcp:ANY:/prompts/<name>` or
`mcp:ANY:/resources/<sha8>` (the URI is the node's `facts`), a tool or prompt with its `params`. A file that is marked incomplete, records failures or holds no list is exit 5, never an empty server.

CLI: `import-cli-tree` reads `runs/<run>/cli/tree.json` (`cli_discover.py tree`, `schema: deep-qa/cli-tree@1`): every command becomes the `operation` node `cli:ANY:/<command path>` (the root is `cli:ANY:/`), its flags and
positional arguments are its `params`, and how it was found (`static`, `probe`, `help`, `code`), whether the CLI hides it and its words are its `facts`. A command name is a path part only when it is a plain word; any other
is eight hex digits of its hash and the name is a fact, so a name the CLI printed cannot bend a node id. A tree that says nothing (not complete, only a root with no flags, arguments or usage) is exit 5, never an empty CLI.

Export: `export-openapi --run R [--out FILE] [--secure-all] [--public REGEX]...` writes the `api` operations of the model as an OpenAPI 3.0.3 skeleton, `runs/<run>/api/openapi-from-model.json`: paths and methods, every
operation `responses: {"default": {"description": "not described"}}` and nothing else, no schema, body or example ever invented, `ANY` operations skipped and counted, and the marker `x-deep-qa-draft` so that every result that
used it says "spec: drafted". Security is the tester's claim: none without `--secure-all`, `bearerAuth` on every operation but the `--public` routes (`--public 'GET ^/api/health$'` names one method, a bare pattern every method) and the operations whose node has the role `public` with it.

Exit codes: 0 ok, 2 usage (`export-openapi`: a refused `--out`, `--public` without `--secure-all`), 4 unavailable (a tool that was asked for by name, no valid scope for `import-har`, or no api operation in the model for
`export-openapi`), 5 bad input file or invalid state (`export-openapi` also: a route that holds a secret value).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import re
import stat
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import MAX_JSON_BYTES, OUT_REFUSED_NAMES, confine_out, loads_bounded, paths, read_bounded_json, read_json, write_json_atomic  # noqa: E402
import compose_read  # noqa: E402
import importkit  # noqa: E402
from locking import LockTimeout, locked  # noqa: E402
from masking import mask_text  # noqa: E402
import provision  # noqa: E402
import secret_file  # noqa: E402
import secrets_scrub  # noqa: E402
import xmlsafe  # noqa: E402

SCHEMA = "deep-qa/app-model@1"
EXTRACT_SCHEMA = "deep-qa/extract@1"
MODEL_FILE = ".deep-qa/app-model.json"
NODE_KINDS = ("page", "form", "operation")
EDGE_KINDS = ("links", "submits", "calls", "reads", "writes", "requires-role")
RISKS = ("auth", "payment", "data", "admin")
SOURCES = ("static", "dynamic", "both")
HTTP_METHODS = ("GET", "PUT", "POST", "DELETE", "OPTIONS", "HEAD", "PATCH", "TRACE")
OPERATION_METHODS = HTTP_METHODS + ("ANY",)
LABEL_EDGES = ("reads", "writes", "requires-role")     # the `to` of these is a name, not a node
MAX_ENTRIES = 20000
MAX_NODES = 20000
MAX_EDGES = 50000
MAX_TEXT = 300
MAX_PATH = 500
MAX_ARGUMENT = 65536
MAX_SOURCE_FILE = 1024 * 1024
MAX_SPEC_BYTES = 8 * 1024 * 1024        # an OpenAPI document read through yq
TOOL_TIMEOUT_S = 600.0
MAX_XML_BYTES = 2 * 1024 * 1024         # an Android manifest or a `uiautomator dump`
MAX_XML_DEPTH = 64
MAX_XML_ELEMENTS = MAX_ENTRIES
MAX_ELEMENTS = 300                      # elements and fields of one screen that the model keeps
MAX_LINKS = 50                          # deep links of one activity
FACT_KEYS = ("exported", "links", "package", "elements", "fields", "params", "facts")      # what an importer states about a node (Android, MCP): the later sighting replaces it
MAX_PARAMS = 64                         # parameters of one MCP tool or prompt that the model keeps
MAX_FACTS = 8                           # keys of the `facts` of one node
MCP_METHOD = "ANY"                      # an MCP tool, resource or prompt is called by name, not by an HTTP method
MCP_LISTS = ("tools", "resources", "resourceTemplates", "prompts")
_MCP_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", re.ASCII)
CLI_METHOD = "ANY"                      # a command is run by name, not by an HTTP method
CLI_TREE_SCHEMA = "deep-qa/cli-tree@1"
CLI_HOWS = ("static", "probe", "help", "code")
MAX_CLI_DEPTH = 6
_CLI_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", re.ASCII)
DRAFT_OPENAPI = "3.0.3"
DRAFT_FILE = "openapi-from-model.json"             # `runs/<run>/api/`: the skeleton `export-openapi` writes
DRAFT_MARKER = "x-deep-qa-draft"                   # what `api_cmd.py`, `api_results.py` and `role_matrix.py` read to say "drafted"
DRAFT_SECURITY_TESTER = "declared by the tester"
DRAFT_SECURITY_NONE = "none"
DRAFT_SCHEME = "bearerAuth"
DRAFT_METHODS = tuple(m.lower() for m in HTTP_METHODS)
COVERAGE_NOTE = "covered means a flow step names the node; a page a spec only visits is not counted: add a step for it"
MAX_SCRIPT_FILES = 5000                            # script files that `extract` reads for an `endpoints` array
MAX_PUBLIC_PATTERNS = 20
MAX_PUBLIC_PATTERN = 200
PUBLIC_ROLE = "public"                             # a role on an `api` operation node that marks the route as open to everyone
ANDROID_NS = "{http://schemas.android.com/apk/res/android}"
RULES_DIR = Path(__file__).resolve().parents[1] / "assets" / "ast-grep"
PAYLOAD_METHODS = (("GET", ""), ("POST", ""), ("GET", "/{id}"), ("PATCH", "/{id}"), ("DELETE", "/{id}"))

# patchable seam, as in provision.py and sandbox.py: runner(argv, *, cwd, timeout) -> (code, stdout, stderr)
RUNNER = provision.RUNNER

_RISK_WORDS = (
    ("auth", re.compile(r"login|logout|auth|token|password|session|signup|register|otp|2fa", re.IGNORECASE)),
    ("payment", re.compile(r"pay|checkout|order|invoice|billing|cart|subscription|refund", re.IGNORECASE)),
    ("admin", re.compile(r"admin|manage|staff|internal", re.IGNORECASE)),
)
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_UUID_SEGMENT = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", re.ASCII)
_SEGMENTS = (
    (re.compile(r"\[\[\.\.\.(%s)\]\]" % _NAME), "{%s*}"),     # Next.js optional catch-all
    (re.compile(r"\[\.\.\.(%s)\]" % _NAME), "{%s*}"),         # Next.js catch-all
    (re.compile(r"\[(%s)\]" % _NAME), "{%s}"),                # Next.js
    (re.compile(r":(%s)[*+]" % _NAME), "{%s*}"),              # Express repeated parameter
    (re.compile(r":(%s)\??" % _NAME), "{%s}"),                # Express
    (re.compile(r"<(?:[A-Za-z_]+:)?(%s)>" % _NAME), "{%s}"),  # Flask and Django, with or without a converter
)
_TEMPLATE_SEGMENT = re.compile(r"\{[^{}/]+\}")
_DRAFT_VARIABLE = re.compile(r"\{([^{}/]*)\}")
_DRAFT_NAME_CHARS = re.compile(r"[^A-Za-z0-9_.-]")
_PUBLIC_METHOD = re.compile(r"(%s)[ \t]+(.*)" % "|".join(HTTP_METHODS), re.IGNORECASE | re.DOTALL)
_FORM_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_FOLDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SCREEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,63}")
_PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", re.ASCII)
_CLASS_PATH_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", re.ASCII)
_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]{0,39}", re.ASCII)
_HOST_RE = re.compile(r"[a-z0-9*][a-z0-9.*-]{0,252}", re.ASCII)
_RESOURCE_ID_RE = re.compile(r"[A-Za-z0-9_.:/$-]{1,200}", re.ASCII)
_VIEW_CLASS_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.$]{0,199}", re.ASCII)
_VIEW_ACTION = "android.intent.action.VIEW"
_HIERARCHY_FLAGS = ("checkable", "checked", "clickable", "enabled", "focusable", "focused", "long-clickable", "password", "scrollable", "selected")
_ISO_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.\d{1,9})?(Z|[+-]\d\d:?\d\d)?", re.ASCII)
_ROUTE_FILE = re.compile(r"(page|route)\.(tsx|ts|jsx|js|mdx)")
_PAGE_FILE = re.compile(r"(.+)\.(tsx|ts|jsx|js|mdx)")
_EXPORT_METHOD = re.compile(
    r"export\s+(?:async\s+)?function\s+(%s)\b|export\s+const\s+(%s)\b" % ("|".join(HTTP_METHODS), "|".join(HTTP_METHODS)))
_DIRECTUS_ID = re.compile(r"""\bid\s*:\s*(['"`])([A-Za-z0-9_-]{1,64})\1""")
_GROUP_SEGMENT = re.compile(r"\([^.()][^()]*\)")
_PAGES_SKIPPED = frozenset(("_app", "_document", "_error", "404", "500"))
_STATIC_SUFFIXES = frozenset((
    ".js", ".mjs", ".css", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico", ".woff",
    ".woff2", ".ttf", ".otf", ".eot", ".mp4", ".webm", ".mp3", ".wasm"))
_STATIC_TYPES = frozenset(("image", "stylesheet", "font", "script", "media", "manifest", "texttrack"))
_SKIP_DIRS = frozenset(("node_modules", ".git", ".next", "dist", "build"))
_SCRIPT_SUFFIXES = frozenset((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"))
_ENDPOINTS_ARRAY = re.compile(r"\bendpoints['\"]?\s*:\s*\[")
_ENTRY_FOLDERS_SKIPPED = frozenset(("src", "dist", "lib", "build", "endpoints", "api"))


class Exit(Exception):
    """Stop with this exit code; the message, if any, goes to stderr."""

    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _warn(text: str) -> None:
    sys.stderr.write("app_model: %s\n" % mask_text(text)[:500])


def _say(obj: object) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")


def _brief(text: str) -> str:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return mask_text(first)[:MAX_TEXT]


# ---------------------------------------------------------------- ids, paths and risk

def _segment(seg: str) -> str:
    seg = seg.split(";", 1)[0]                                  # a matrix parameter is not part of the route
    if _TEMPLATE_SEGMENT.fullmatch(seg):
        return seg
    for pattern, template in _SEGMENTS:
        found = pattern.fullmatch(seg)
        if found:
            return template % found.group(1)
    if seg in ("*", "**"):
        return "{path*}"
    if seg.isascii() and seg.isdigit():
        return "{id}"
    if _UUID_SEGMENT.fullmatch(seg):
        return "{id}"
    return seg


def norm_path(path: str) -> str:
    """The route in one spelling: `:id`, `[id]` and `<id>` become `{id}`, a catch-all `{name*}`, a segment made only
    of digits (the whole segment) or a UUID segment `{id}`; no query, no trailing slash, always a leading slash."""
    if not isinstance(path, str):
        raise ValueError("a path is text")
    if "://" in path:
        path = urlsplit(path).path
    path = path.split("?", 1)[0].split("#", 1)[0]
    parts = [_segment(seg) for seg in path.split("/") if seg != ""]
    return "/" + "/".join(parts)


def risk_of(method: Optional[str], path: str) -> List[str]:
    """The risks a route carries, sorted: by keywords in the path, and `data` for a method that writes."""
    found = {name for name, pattern in _RISK_WORDS if pattern.search(path)}
    if isinstance(method, str) and method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        found.add("data")
    return sorted(found)


def risk_rank(risk: Sequence[str]) -> int:
    """Position of the highest risk in RISKS (0 is first); a node without risk ranks after all."""
    ranks = [RISKS.index(r) for r in risk if r in RISKS]
    return min(ranks) if ranks else len(RISKS)


def node_id(surface: str, kind: str, *, method: Optional[str] = None, path: str, form: Optional[str] = None) -> str:
    """`api:GET:/orders/{id}`, `web:/checkout` or `web:/checkout#payment`; ValueError for an invalid part."""
    if surface not in paths.SURFACES:
        raise ValueError("surface must be one of %s" % ", ".join(paths.SURFACES))
    if kind not in NODE_KINDS:
        raise ValueError("kind must be one of %s" % ", ".join(NODE_KINDS))
    route = norm_path(path)
    if len(route) > MAX_PATH or any(ord(c) < 32 or ord(c) == 127 for c in route):
        raise ValueError("a path is at most %d printable characters" % MAX_PATH)
    if kind == "operation":
        if method is not None and not isinstance(method, str):
            raise ValueError("a method is text")
        verb = (method or "").upper()
        if verb not in OPERATION_METHODS:
            raise ValueError("an operation has a method: %s" % ", ".join(OPERATION_METHODS))
        return "%s:%s:%s" % (surface, verb, route)
    if kind == "form":
        if not isinstance(form, str) or not _FORM_RE.fullmatch(form):
            raise ValueError("a form has a name of letters, digits, '.', '_' and '-'")
        return "%s:%s#%s" % (surface, route, form)
    return "%s:%s" % (surface, route)


def _text(value: object) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("text expected")
    return mask_text(value)[:MAX_TEXT]


def _fact_problem(node: Mapping[str, Any]) -> Optional[str]:
    """Why the Android facts of `node` (`FACT_KEYS`) are not valid, or None."""
    if node.get("exported") is not None and not isinstance(node["exported"], bool):
        return "exported is true or false"
    package = node.get("package")
    if package is not None and (not isinstance(package, str) or len(package) > 200):
        return "package is text"
    links = node.get("links")
    if links is not None and (not isinstance(links, list) or len(links) > MAX_LINKS or not all(
            isinstance(link, dict) and isinstance(link.get("scheme"), str) and (link.get("host") is None or isinstance(link.get("host"), str))
            for link in links)):
        return "links is a list of {scheme, host}"
    params = node.get("params")
    if params is not None and (not isinstance(params, list) or len(params) > MAX_PARAMS or not all(
            isinstance(p, dict) and isinstance(p.get("name"), str) and (p.get("type") is None or isinstance(p.get("type"), str)) and isinstance(p.get("required"), bool) for p in params)):
        return "params is a list of {name, type, required}"
    facts = node.get("facts")
    if facts is not None and (not isinstance(facts, dict) or len(facts) > MAX_FACTS or not all(
            isinstance(k, str) and (v is None or isinstance(v, (str, bool)) and (not isinstance(v, str) or len(v) <= 500)) for k, v in facts.items())):
        return "facts is an object of at most %d short texts, flags and nulls" % MAX_FACTS
    for key, flag in (("elements", "flags"), ("fields", "password")):
        found = node.get(key)
        if found is None:
            continue
        if not isinstance(found, list) or len(found) > MAX_ELEMENTS or not all(
                isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("class"), str) for item in found):
            return "%s is a list of {id, class, ...}" % key
        if key == "elements" and not all(isinstance(i.get(flag), list) and all(isinstance(f, str) for f in i[flag]) for i in found):
            return "elements carry a list of flags"
        if key == "fields" and not all(isinstance(i.get(flag), bool) for i in found):
            return "fields say whether they are password fields"
    return None


def make_node(kind: str, surface: str, path: str, *, method: Optional[str] = None, form: Optional[str] = None,
              source: str = "dynamic", roles: Iterable[str] = (), risk: Optional[Iterable[str]] = None,
              seen: Optional[str] = None, where: Optional[str] = None, extra: Optional[Mapping[str, Any]] = None) -> Tuple[str, dict]:
    """`(id, node)` for one sighting; ValueError when a field is invalid. `risk` defaults to `risk_of`. `extra` holds Android facts (`FACT_KEYS`)."""
    nid = node_id(surface, kind, method=method, path=path, form=form)
    if source not in SOURCES:
        raise ValueError("source must be one of %s" % ", ".join(SOURCES))
    role_list = []
    for role in roles:
        masked = _text(role)
        if not masked or not _ROLE_RE.fullmatch(masked):
            raise ValueError("a role is a short name of letters, digits, '.', '_' and '-'")
        role_list.append(masked)
    route = norm_path(path)
    risk_list = risk_of(method, route) if risk is None else list(risk)
    if any(r not in RISKS for r in risk_list):
        raise ValueError("risk must be a list of %s" % ", ".join(RISKS))
    if seen is not None and (not isinstance(seen, str) or len(seen) > 40):
        raise ValueError("seen is a UTC timestamp")
    node: Dict[str, Any] = {"kind": kind, "surface": surface, "path": route, "source": source,
                            "roles": sorted(set(role_list)), "risk": sorted(set(risk_list)), "seen": seen,
                            "where": _text(where)}
    if kind == "operation":
        node["method"] = method.upper() if isinstance(method, str) else "ANY"
    if kind == "form":
        node["form"] = form
    if extra:
        if set(extra) - set(FACT_KEYS):
            raise ValueError("unknown node fact")
        node.update(extra)
        problem = _fact_problem(node)
        if problem:
            raise ValueError(problem)
    return nid, node


def merge_node(old: dict, new: dict) -> dict:
    """Two sightings of one node: the union of `roles` and of `risk` (sorted), the later `seen`, the first
    non-null `where`; a node seen statically and dynamically has source `both`."""
    merged = dict(old)
    for key, value in new.items():
        if merged.get(key) is None:
            merged[key] = value
    pair = (old.get("source"), new.get("source"))
    merged["source"] = pair[0] if pair[0] == pair[1] and pair[0] != "both" else "both"
    merged["roles"] = sorted(set(old.get("roles") or []) | set(new.get("roles") or []))
    merged["risk"] = sorted(set(old.get("risk") or []) | set(new.get("risk") or []))
    seen = [s for s in (old.get("seen"), new.get("seen")) if s]
    merged["seen"] = max(seen) if seen else None
    merged["where"] = old.get("where") if old.get("where") is not None else new.get("where")
    for key in FACT_KEYS:                                       # what a manifest or a screen says now replaces what it said before
        if new.get(key) is not None:
            merged[key] = new[key]
    return merged


# ---------------------------------------------------------------- the model file

def empty_model() -> dict:
    return {"schema": SCHEMA, "nodes": {}, "edges": []}


def model_file(root: Path) -> Path:
    return Path(root) / MODEL_FILE


def check_model(model: object) -> List[str]:
    """Every reason `model` is not a valid app model; an empty list when it is."""
    if not isinstance(model, dict) or model.get("schema") != SCHEMA:
        return ["the file is not %s" % SCHEMA]
    nodes, edges = model.get("nodes"), model.get("edges")
    if not isinstance(nodes, dict) or not isinstance(edges, list):
        return ["nodes is an object and edges a list"]
    problems: List[str] = []
    for key, node in nodes.items():
        if not isinstance(node, dict):
            problems.append("%s: not an object" % str(key)[:80])
            continue
        try:
            expected = node_id(node.get("surface"), node.get("kind"), method=node.get("method"),  # type: ignore[arg-type]
                               path=node.get("path"), form=node.get("form"))  # type: ignore[arg-type]
        except ValueError as exc:
            problems.append("%s: %s" % (str(key)[:80], exc))
            continue
        if key != expected:
            problems.append("%s: the id does not match the node (%s)" % (str(key)[:80], expected))
        if node.get("path") != norm_path(node.get("path")):
            problems.append("%s: the path is not normalised" % key)
        if node.get("source") not in SOURCES:
            problems.append("%s: bad source" % key)
        for field in ("roles", "risk"):
            if not isinstance(node.get(field), list) or not all(isinstance(v, str) for v in node[field]):
                problems.append("%s: %s is a list of text" % (key, field))
        if isinstance(node.get("risk"), list) and any(r not in RISKS for r in node["risk"]):
            problems.append("%s: unknown risk" % key)
        for field in ("seen", "where"):
            if node.get(field) is not None and not isinstance(node.get(field), str):
                problems.append("%s: %s is text or null" % (key, field))
        problem = _fact_problem(node)
        if problem:
            problems.append("%s: %s" % (str(key)[:80], problem))
    facts = model.get("android")
    if facts is not None and (not isinstance(facts, dict) or not all(
            isinstance(name, str) and isinstance(record, dict) and set(record) == {"usesCleartextTraffic", "debuggable"}
            and all(value is None or isinstance(value, bool) for value in record.values()) for name, record in facts.items())):
        problems.append("android is {package: {usesCleartextTraffic, debuggable}}")
    for i, edge in enumerate(edges):
        if (not isinstance(edge, dict) or edge.get("kind") not in EDGE_KINDS or not isinstance(edge.get("from"), str)
                or not isinstance(edge.get("to"), str)):
            problems.append("edges[%d]: bad shape" % i)
        elif edge["from"] not in nodes or (edge["kind"] not in LABEL_EDGES and edge["to"] not in nodes):
            problems.append("edges[%d]: names a node that does not exist" % i)
    return problems[:50]


def load(root: Path) -> dict:
    """The app model of the project; an empty one when there is no file; ValueError when the file is not a model."""
    data = read_json(model_file(root), None)
    if data is None:
        return empty_model()
    problems = check_model(data)
    if problems:
        raise ValueError("app-model.json is not a valid app model: %s" % problems[0])
    return data  # type: ignore[return-value]


def _write(root: Path, model: dict) -> None:
    problems = check_model(model)
    if problems:
        raise ValueError("refusing to write an invalid app model: %s" % problems[0])
    if len(model["nodes"]) > MAX_NODES or len(model["edges"]) > MAX_EDGES:
        raise Exit(5, "the app model is full (%d nodes, %d edges at most)" % (MAX_NODES, MAX_EDGES))
    path = model_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, model)


def save(root: Path, model: dict) -> None:
    """Write `model` atomically, under the model's lock."""
    with locked(model_file(root)):
        _write(root, model)


def _update(root: Path, change: Callable[[dict], None]) -> None:
    """Read, change and write the model while holding its lock, so parallel writers never lose each other."""
    with locked(model_file(root)):
        model = load(root)
        change(model)
        _write(root, model)


def _apply(root: Path, found: Mapping[str, dict], skipped: int, facts: Optional[Tuple[str, dict]] = None) -> Dict[str, int]:
    counts = {"added": 0, "updated": 0, "skipped": skipped}

    def change(model: dict) -> None:
        if facts is not None:
            model.setdefault("android", {})[facts[0]] = facts[1]
        for nid, node in found.items():
            old = model["nodes"].get(nid)
            if old is None:
                model["nodes"][nid] = node
                counts["added"] += 1
                continue
            merged = merge_node(old, node)
            if merged != old:
                model["nodes"][nid] = merged
                counts["updated"] += 1

    _update(root, change)
    return counts


class Batch:
    """The nodes one import found: sightings of one node inside the import merge before they reach the model."""

    def __init__(self) -> None:
        self.nodes: Dict[str, dict] = {}
        self.skipped = 0

    def add(self, *args: Any, **kwargs: Any) -> None:
        try:
            nid, node = make_node(*args, **kwargs)
        except ValueError:
            self.skipped += 1
            return
        self.nodes[nid] = merge_node(self.nodes[nid], node) if nid in self.nodes else node

    def skip(self) -> None:
        self.skipped += 1

    def __len__(self) -> int:
        return len(self.nodes) + self.skipped


def _entries(items: object, label: str) -> list:
    if not isinstance(items, list):
        raise Exit(5, "%s: a list was expected" % label)
    if len(items) > MAX_ENTRIES:
        raise Exit(5, "%s holds more than %d entries" % (label, MAX_ENTRIES))
    return items


def _read_input(path: str) -> object:
    try:
        return read_bounded_json(Path(path))
    except FileNotFoundError:
        raise Exit(2, "no such file: %s" % mask_text(path)[:200])
    except ValueError as exc:
        raise Exit(5, str(exc))
    except OSError as exc:
        raise Exit(2, "cannot read the file: %s" % (exc.strerror or type(exc).__name__))


def _url_path(url: str) -> str:
    return urlsplit(url).path or "/" if "://" in url else url


# ---------------------------------------------------------------- Noir

def noir_nodes(data: object) -> Batch:
    """Nodes from the JSON of `noir scan -f json`: a list of `{url, method, params, details}`, or `{"endpoints": [...]}`."""
    items = data.get("endpoints") if isinstance(data, dict) else data
    batch = Batch()
    for item in _entries(items, "the Noir output"):
        url = item.get("url") if isinstance(item, dict) else None
        method = item.get("method") if isinstance(item, dict) else None
        if not isinstance(url, str) or not url or not isinstance(method, str) or method.upper() not in HTTP_METHODS:
            batch.skip()
            continue
        where = None
        details = item.get("details")
        code_paths = details.get("code_paths") if isinstance(details, dict) else None
        if isinstance(code_paths, list) and code_paths and isinstance(code_paths[0], dict):
            file, line = code_paths[0].get("path"), code_paths[0].get("line")
            if isinstance(file, str) and file:
                where = (file[5:] if file.startswith("/src/") else file) + (":%d" % line if isinstance(line, int) else "")
        try:
            route = _url_path(url)
        except ValueError:                      # a URL that cannot be parsed is one skipped entry, not a lost import
            batch.skip()
            continue
        batch.add("operation", "api", route, method=method, source="static", where=where)
    return batch


# ---------------------------------------------------------------- OpenAPI

def openapi_nodes(data: object, label: str) -> Batch:
    paths_object = data.get("paths") if isinstance(data, dict) else None
    if not isinstance(paths_object, dict):
        raise Exit(5, "the OpenAPI document has no paths object")
    batch = Batch()
    count = 0
    for route, item in paths_object.items():
        if not isinstance(route, str) or not route.startswith("/") or not isinstance(item, dict):
            batch.skip()
            continue
        for method in HTTP_METHODS:
            operation = item.get(method.lower())
            if operation is None:
                continue
            count += 1
            if count > MAX_ENTRIES:
                raise Exit(5, "the OpenAPI document holds more than %d operations" % MAX_ENTRIES)
            if not isinstance(operation, dict):
                batch.skip()
                continue
            op_id = operation.get("operationId")
            batch.add("operation", "api", route, method=method, source="static",
                      where="%s %s" % (label, op_id) if isinstance(op_id, str) else label)
    return batch


def _image_ready(tool: str, lock: dict) -> None:
    """NotInstalled unless the pinned image of `tool` is on this machine (or there is no docker)."""
    code, _out, _err = RUNNER(["docker", "image", "inspect", provision.image_ref(tool, lock)], timeout=60.0)
    if code != 0:
        raise provision.NotInstalled("%s: the image is missing: run provision.py install --tool %s (the human must agree)"
                                     % (tool, tool))


def _run_labels(run: Optional[str]) -> Dict[str, str]:
    """The run label of a helper container: the run's id, or `unscoped` when no run owns the call, so that
    `docker ps --filter label=<run label>` lists it either way."""
    return {provision.RUN_LABEL: run if run else provision.UNSCOPED_RUN}


def yaml_to_json(spec: Path, run: Optional[str] = None, *, max_documents: int = 1) -> object:
    """A YAML document as parsed JSON, through the plugin's one hardened yq reader (`compose_read.read_yaml`): no network, the
    file mounted read-only, anchors exploded, at most `MAX_SPEC_BYTES`, one document, the run label (`unscoped` without a run).
    `max_documents` above 1 (a Maestro flow has two: its header and its commands) answers with the list of the file's documents."""
    lock = provision.load_lock()
    _image_ready("yq", lock)
    try:
        return compose_read.read_yaml(spec, lock=lock, run_id=run, max_bytes=MAX_SPEC_BYTES, what="the YAML document",
                                      runner=RUNNER, max_documents=max_documents)
    except compose_read.ComposeReadError as exc:
        raise Exit(5, str(exc))


# ---------------------------------------------------------------- Next.js routes

def _route_segments(parts: Sequence[str]) -> Optional[List[str]]:
    """The URL segments of an `app/` folder path; None when the folder is not a route (a private or intercepting
    folder). Route groups and parallel-route slots leave no segment."""
    out: List[str] = []
    for part in parts:
        if part.startswith("(.") or part.startswith("_"):
            return None
        if part.startswith("@") or _GROUP_SEGMENT.fullmatch(part):
            continue
        out.append(part)
    return out


def _read_text(path: Path) -> str:
    with open(str(path), "rb") as handle:
        return handle.read(MAX_SOURCE_FILE).decode("utf-8", "replace")


def _walk(base: Path) -> Iterable[Tuple[Path, List[str]]]:
    """Every regular file under `base` that is not behind a symlink, with its folder parts below `base`."""
    for folder, dirs, files in os.walk(str(base), followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not os.path.islink(os.path.join(folder, d)))
        relative = Path(folder).relative_to(base).parts
        for name in sorted(files):
            full = Path(folder) / name
            if not full.is_symlink():
                yield full, list(relative)


def pages_nodes(root: Path) -> Batch:
    """Pages and API routes of the Next.js app in `root`: `app/` and `src/app/` (page and route files), `pages/` and
    `src/pages/` (a file is a page; under `pages/api` it is an operation with method ANY)."""
    root = Path(root)
    batch = Batch()
    count = 0
    for prefix in ("app", "src/app"):
        base = root / prefix
        if not base.is_dir() or base.is_symlink():
            continue
        for full, parts in _walk(base):
            found = _ROUTE_FILE.fullmatch(full.name)
            if not found:
                continue
            count += 1
            if count > MAX_ENTRIES:
                raise Exit(5, "more than %d route files" % MAX_ENTRIES)
            segments = _route_segments(parts)
            if segments is None:
                batch.skip()
                continue
            route = "/" + "/".join(segments)
            where = "%s/%s" % (prefix, "/".join(parts + [full.name]))
            if found.group(1) == "page":
                batch.add("page", "web", route, source="static", where=where)
                continue
            methods = sorted({m for pair in _EXPORT_METHOD.findall(_read_text(full)) for m in pair if m})
            if not methods:
                batch.skip()
            for method in methods:
                batch.add("operation", "api", route, method=method, source="static", where=where)
    for prefix in ("pages", "src/pages"):
        base = root / prefix
        if not base.is_dir() or base.is_symlink():
            continue
        for full, parts in _walk(base):
            found = _PAGE_FILE.fullmatch(full.name)
            if not found:
                continue
            stem = found.group(1)
            if stem in _PAGES_SKIPPED or stem.endswith((".d", ".test", ".spec")):
                continue
            count += 1
            if count > MAX_ENTRIES:
                raise Exit(5, "more than %d route files" % MAX_ENTRIES)
            segments = list(parts) + ([] if stem == "index" else [stem])
            route = "/" + "/".join(segments)
            where = "%s/%s" % (prefix, "/".join(parts + [full.name]))
            if segments[:1] == ["api"]:
                batch.add("operation", "api", route, method="ANY", source="static", where=where)
            else:
                batch.add("page", "web", route, source="static", where=where)
    return batch


# ---------------------------------------------------------------- ast-grep

def _string_literal(text: object) -> Optional[str]:
    """The content of a plain string literal, or None (a variable, a template with `${}`, a concatenation)."""
    if not isinstance(text, str) or len(text) < 2 or text[0] != text[-1] or text[0] not in "'\"`":
        return None
    inner = text[1:-1]
    return None if (text[0] in text[1:-1] or "\\" in inner or "${" in inner) else inner


def _directus_mount(file: str, src: Optional[Path]) -> Optional[str]:
    """The URL folder of a Directus endpoint file: the extension's own `id` when the file declares one, else the
    name of its folder."""
    if src is not None:
        candidate = src / file
        try:
            inside = os.path.realpath(str(candidate)).startswith(os.path.realpath(str(src)) + os.sep)
            if inside and candidate.is_file() and not candidate.is_symlink():
                found = _DIRECTUS_ID.search(_read_text(candidate))
                if found:
                    return found.group(2)
        except OSError:
            pass
    for part in reversed(Path(file).parts[:-1]):
        if part not in _ENTRY_FOLDERS_SKIPPED and _FOLDER_RE.fullmatch(part):
            return part
    return None


def astgrep_nodes(text: str, src: Optional[Path] = None) -> Batch:
    """Nodes from `ast-grep --json=stream` output of the plugin's rules, one JSON object per line (a JSON array
    is read too): Payload collections become their REST routes, Directus endpoints their router calls, the `name` of a React
    Navigation `Screen` an Android page `android:/<name>` (the rule captures no variable: the match is the string literal itself)."""
    stripped = text.lstrip()
    try:
        if stripped.startswith("["):
            lines: list = _entries(loads_bounded(text), "the ast-grep output")
        else:
            lines = [loads_bounded(line) for line in text.splitlines() if line.strip()]
            _entries(lines, "the ast-grep output")
    except ValueError as exc:
        raise Exit(5, "the ast-grep output: %s" % exc)
    batch = Batch()
    for item in lines:
        rule = item.get("ruleId") if isinstance(item, dict) else None
        file = item.get("file") if isinstance(item, dict) else None
        meta = item.get("metaVariables") if isinstance(item, dict) else None
        single = meta.get("single") if isinstance(meta, dict) else None
        if rule == "react-navigation" and not isinstance(single, dict):          # a rule with no metavariable may leave them out
            single = {}
        if not isinstance(file, str) or not file or not isinstance(single, dict):
            batch.skip()
            continue
        file = file[5:] if file.startswith("/src/") else file
        rng = item.get("range")
        start = rng.get("start") if isinstance(rng, dict) else None
        line = start.get("line") if isinstance(start, dict) else None
        where = "%s:%d" % (file, line + 1) if isinstance(line, int) and not isinstance(line, bool) else file

        def captured(name: str) -> Optional[str]:
            value = single.get(name)
            return value.get("text") if isinstance(value, dict) else None

        if rule == "payload-collection":
            slug = _string_literal(captured("SLUG"))
            if slug is None or not _SLUG_RE.fullmatch(slug):
                batch.skip()
                continue
            for method, suffix in PAYLOAD_METHODS:
                batch.add("operation", "api", "/api/%s%s" % (slug, suffix), method=method, source="static", where=where)
        elif rule == "react-navigation":
            name = _string_literal(item.get("text"))
            if name is None or not _SCREEN_RE.fullmatch(name):
                batch.skip()
                continue
            batch.add("page", "android", "/" + name, source="static", where=where)
        elif rule == "directus-endpoint":
            method, route = captured("METHOD"), _string_literal(captured("PATH"))
            verb = {"all": "ANY", "use": "ANY"}.get(method or "", (method or "").upper())
            mount = _directus_mount(file, src)
            if route is None or verb not in OPERATION_METHODS or mount is None:
                batch.skip()
                continue
            batch.add("operation", "api", "/%s/%s" % (mount, route.lstrip("/")), method=verb, source="static",
                      where=where)
        else:
            batch.skip()
    return batch


# ---------------------------------------------------------------- HAR

def _iso_utc(text: object) -> Optional[str]:
    found = _ISO_RE.fullmatch(text) if isinstance(text, str) else None
    if not found:
        return None
    y, mo, d, h, mi, s, zone = found.groups()
    try:
        moment = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s))
    except ValueError:
        return None
    if zone and zone != "Z":
        offset = timedelta(hours=int(zone[1:3]), minutes=int(zone[-2:]))
        moment = moment - offset if zone[0] == "+" else moment + offset
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def har_nodes(data: object, in_scope: Callable[[str], bool]) -> Batch:
    """Dynamic nodes from a HAR 1.2 file: the entries whose URL `in_scope` accepts. An HTML document is a page,
    anything else an operation; static assets are skipped."""
    log = data.get("log") if isinstance(data, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    batch = Batch()
    for entry in _entries(entries, "the HAR file"):
        request = entry.get("request") if isinstance(entry, dict) else None
        url = request.get("url") if isinstance(request, dict) else None
        method = request.get("method") if isinstance(request, dict) else None
        if not isinstance(url, str) or not isinstance(method, str) or method.upper() not in HTTP_METHODS:
            batch.skip()
            continue
        if not in_scope(url):
            batch.skip()
            continue
        try:
            route = urlsplit(url).path or "/"
        except ValueError:
            batch.skip()
            continue
        if Path(route).suffix.lower() in _STATIC_SUFFIXES or entry.get("_resourceType") in _STATIC_TYPES:
            batch.skip()
            continue
        response = entry.get("response")
        content = response.get("content") if isinstance(response, dict) else None
        mime = content.get("mimeType") if isinstance(content, dict) else None
        seen = _iso_utc(entry.get("startedDateTime"))
        if method.upper() == "GET" and isinstance(mime, str) and mime.lower().startswith("text/html"):
            batch.add("page", "web", route, source="dynamic", seen=seen)
        else:
            batch.add("operation", "api", route, method=method, source="dynamic", seen=seen)
    return batch


# ---------------------------------------------------------------- Android: the manifest and the view hierarchy

def _read_xml_text(path: str) -> str:
    """The text of an XML file the caller names: a regular file that is not a link, at most `MAX_XML_BYTES`. Exit 2 for a file that is missing, a link or
    not regular, exit 5 for one that is too big. Bytes that are not UTF-8 are replaced: the values that matter are ASCII names, and the rest is dropped."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        raise Exit(2, "no such file: %s" % mask_text(path)[:200])
    except OSError:
        raise Exit(2, "cannot read the file as a plain file (a link, or no permission)") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Exit(2, "the file is not a regular file")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(MAX_XML_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > MAX_XML_BYTES:
        raise Exit(5, "the file is larger than %d bytes" % MAX_XML_BYTES)
    return data.decode("utf-8", "replace")


def _xml_root(text: str, tag: str, what: str):
    try:
        root = xmlsafe.parse(text, max_depth=MAX_XML_DEPTH, max_elements=MAX_XML_ELEMENTS)
    except xmlsafe.XmlRefused as exc:
        raise Exit(5, "%s: %s" % (what, exc))
    if xmlsafe.local(root.tag) != tag:
        raise Exit(5, "%s is not an Android %s: its root element is not <%s>" % (what, what, tag))
    return root


def _bool_attribute(value: Optional[str]) -> Optional[bool]:
    return {"true": True, "false": False}.get((value or "").strip().lower())


def _class_path(name: str, package: str) -> str:
    """The class an activity names, as the app model spells it: relative to the package when it is in it (`.ui.Login` and `Login` and the full
    name give `ui.Login` and `Login`), the full name otherwise."""
    full = package + name if name.startswith(".") else (name if "." in name else package + "." + name)
    return full[len(package) + 1:] if full.startswith(package + ".") else full


def _filter_links(intent_filter: Any) -> List[Tuple[str, Optional[str]]]:
    """The `(scheme, host)` pairs one intent filter takes as deep links: it must accept the VIEW action and name a scheme. A host or a scheme that is a
    placeholder or not a name makes the whole filter unknowable, and an unknown filter takes no link. Without a host every host of the scheme is taken."""
    children = list(intent_filter)
    if not any(xmlsafe.local(c.tag) == "action" and c.get(ANDROID_NS + "name") == _VIEW_ACTION for c in children):
        return []
    schemes: set = set()
    hosts: set = set()
    for data in (c for c in children if xmlsafe.local(c.tag) == "data"):
        scheme, host = data.get(ANDROID_NS + "scheme"), data.get(ANDROID_NS + "host")
        if scheme is not None:
            if _SCHEME_RE.fullmatch(scheme.lower()) is None:
                return []
            schemes.add(scheme.lower())
        if host is not None:
            if _HOST_RE.fullmatch(host.lower()) is None:
                return []
            hosts.add(host.lower())
    return [(scheme, host) for scheme in sorted(schemes) for host in (sorted(hosts) or [None])]


def manifest_nodes(text: str, name: str, package: Optional[str] = None) -> Tuple[Batch, str, dict]:
    """`(batch, package, facts)` of an `AndroidManifest.xml` (a source one or a merged one). Every `activity` and `activity-alias` is a `page` node
    `android:/<class>`, `exported` as the manifest says (an activity with an intent filter and no attribute is exported, as before Android 12) and its
    deep links; `facts` is `{usesCleartextTraffic, debuggable}` of the `application`, None where the manifest does not say. The package is the manifest's
    own; a source manifest of a Gradle project has none, so `package` names it, and a name that contradicts the manifest's is an error (exit 2)."""
    root = _xml_root(text, "manifest", "manifest")
    declared = root.get("package")
    if package is not None and _PACKAGE_RE.fullmatch(package) is None:
        raise Exit(2, "--package is a package name such as com.example.shop")
    if declared is not None and _PACKAGE_RE.fullmatch(declared) is None:
        raise Exit(5, "the manifest's package is not a package name")
    if declared is not None and package is not None and declared != package:
        raise Exit(2, "--package is not the package the manifest names")
    found = declared or package
    if found is None:
        raise Exit(2, "the manifest names no package (the source manifest of a Gradle project has none): pass --package")
    batch = Batch()
    facts = {"usesCleartextTraffic": None, "debuggable": None}
    count = 0
    for application in (c for c in root if xmlsafe.local(c.tag) == "application"):
        facts = {"usesCleartextTraffic": _bool_attribute(application.get(ANDROID_NS + "usesCleartextTraffic")),
                 "debuggable": _bool_attribute(application.get(ANDROID_NS + "debuggable"))}
        for activity in (c for c in application if xmlsafe.local(c.tag) in ("activity", "activity-alias")):
            count += 1
            if count > MAX_ENTRIES:
                raise Exit(5, "the manifest holds more than %d activities" % MAX_ENTRIES)
            raw = activity.get(ANDROID_NS + "name")
            short = _class_path(raw, found) if isinstance(raw, str) and raw else ""
            if not short or _CLASS_PATH_RE.fullmatch(short) is None:
                batch.skip()
                continue
            filters = [c for c in activity if xmlsafe.local(c.tag) == "intent-filter"]
            exported = _bool_attribute(activity.get(ANDROID_NS + "exported"))
            links = sorted({pair for f in filters for pair in _filter_links(f)}, key=lambda pair: (pair[0], pair[1] or ""))[:MAX_LINKS]
            batch.add("page", "android", "/" + short, source="static", where=name[:80],
                      extra={"exported": bool(filters) if exported is None else exported, "package": found,
                             "links": [{"scheme": scheme, "host": host} for scheme, host in links]})
    return batch, found, facts


def deep_links(model: Mapping[str, Any], package: str) -> List[Tuple[str, Optional[str]]]:
    """The `(scheme, host)` deep links that the activities of `package` take, as an imported manifest recorded them: sorted, no repeat, a host of
    None where the filter names none. Empty when no manifest of that package was imported."""
    found = set()
    for node in model.get("nodes", {}).values():
        if isinstance(node, dict) and node.get("surface") == "android" and node.get("kind") == "page" and node.get("package") == package:
            for link in node.get("links") or []:
                found.add((link["scheme"], link["host"]))
    return sorted(found, key=lambda pair: (pair[0], pair[1] or ""))


def import_manifest(root: Path, text: str, name: str, package: Optional[str] = None) -> Dict[str, int]:
    """Read a manifest and merge its activities and facts into the model; `{added, updated, skipped}`."""
    batch, found, facts = manifest_nodes(text, name, package)
    return _apply(root, batch.nodes, batch.skipped, (found, facts))


def _editable(view_class: str) -> bool:
    last = view_class.rsplit(".", 1)[-1]
    return last.endswith("EditText") or last in ("AutoCompleteTextView", "MultiAutoCompleteTextView")


def hierarchy_nodes(text: str, screen: str) -> Batch:
    """The page `android:/<screen>` and, when a field on it is editable, the form `android:/<screen>#form`, from a `uiautomator dump`. What is kept of an
    element is its `resource-id`, its `class` and its boolean flags (`password` among them); `text`, `content-desc` and everything else are dropped, as
    they can hold what a user typed. At most `MAX_ELEMENTS` elements with a resource id and as many editable fields are kept; the rest is counted as skipped."""
    root = _xml_root(text, "hierarchy", "hierarchy")
    batch = Batch()
    elements: Dict[Tuple[str, str], set] = {}
    fields: List[dict] = []
    for element in root.iter("node"):
        view_class = element.get("class") or ""
        resource = element.get("resource-id") or ""
        flags = {name for name in _HIERARCHY_FLAGS if _bool_attribute(element.get(name))}
        if _VIEW_CLASS_RE.fullmatch(view_class) is None:
            batch.skip()
            continue
        valid_id = _RESOURCE_ID_RE.fullmatch(resource) is not None
        if resource and valid_id:
            key = (resource, view_class)
            if key in elements or len(elements) < MAX_ELEMENTS:
                elements.setdefault(key, set()).update(flags)
            else:
                batch.skip()
        elif resource:
            batch.skip()
        if _editable(view_class):
            if len(fields) < MAX_ELEMENTS:
                fields.append({"id": resource if valid_id else "", "class": view_class, "password": "password" in flags})
            else:
                batch.skip()
    seen, where = _now(), "uiautomator dump"
    path = "/" + screen
    batch.add("page", "android", path, source="dynamic", seen=seen, where=where,
              extra={"elements": [{"id": rid, "class": cls, "flags": sorted(flags)} for (rid, cls), flags in elements.items()]})
    if fields:
        risk = sorted(set(risk_of(None, path)) | ({"auth"} if any(f["password"] for f in fields) else set()))
        batch.add("form", "android", path, form="form", source="dynamic", seen=seen, where=where, risk=risk, extra={"fields": fields})
    return batch


def screen_name(screen: object) -> str:
    """`screen` when it is a screen name (it becomes the page `android:/<screen>`); Exit 2 otherwise."""
    if not isinstance(screen, str) or _SCREEN_RE.fullmatch(screen) is None:
        raise Exit(2, "--screen is a short name that starts with a letter: letters, digits, '.', '_' and '-'")
    return screen


def import_hierarchy(root: Path, text: str, screen: str) -> Dict[str, int]:
    """Read a `uiautomator dump` (its text) and merge the screen into the model; `{added, updated, skipped}`. `Exit` as the commands raise it."""
    screen_name(screen)
    if len(text.encode("utf-8")) > MAX_XML_BYTES:
        raise Exit(5, "the hierarchy is larger than %d bytes" % MAX_XML_BYTES)
    batch = hierarchy_nodes(text, screen)
    return _apply(root, batch.nodes, batch.skipped)


# ---------------------------------------------------------------- MCP

def _sha8(text: str) -> str:
    """Eight hex digits of the SHA-256 of `text`: the first eight of its digest, or, when those are all digits (`norm_path` reads a segment of digits as `{id}`, so every such resource would share one
    id), the first window of eight that holds a letter."""
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()
    return next(digest[i:i + 8] for i in range(len(digest) - 7) if not digest[i:i + 8].isdigit())


def _mcp_name(name: str) -> str:
    """The path segment of a tool or prompt: its name when that is a plain identifier, else eight hex digits of the name's hash (the name is then a fact), so that a hostile name cannot bend a node id."""
    return name if _MCP_NAME_RE.fullmatch(name) else _sha8(name)


def _mcp_list_doc(data: object) -> Dict[str, Any]:
    """The listing object of an MCP file: the Inspector's `{result: {...}}` envelope is opened, an inventory file or a plain listing is taken as it is. Exit 5 when the file says it is not a complete
    list (`complete: false`, or a non-empty `failures`) and when it holds none of the four lists: an incomplete or empty reply is not an empty server."""
    doc = importkit.unwrap(data)                          # one definition of the Inspector's envelope, in the core, shared with the importers of the mcp surface
    if not isinstance(doc, dict):
        raise Exit(5, "an MCP listing is an object with tools, resources, resourceTemplates or prompts")
    if "complete" in doc and doc.get("complete") is not True:
        raise Exit(5, "the listing is marked incomplete: run mcp_cmd.py inventory again (an incomplete list is not an empty server)")
    if isinstance(doc.get("failures"), list) and doc["failures"]:
        raise Exit(5, "the listing records %d failure(s): run mcp_cmd.py inventory again" % len(doc["failures"]))
    if not any(isinstance(doc.get(key), list) for key in MCP_LISTS):
        raise Exit(5, "the file holds no tools, resources, resourceTemplates or prompts list: a reply with no list is not an empty server")
    return doc


def _mcp_params(entries: object, *, schema: bool) -> List[dict]:
    """`[{name, type, required}]` of a tool's `inputSchema.properties` (`schema`) or of a prompt's `arguments`; only names, JSON types and the required flag: no description, default or enum value."""
    out: List[dict] = []
    if schema:
        props = entries.get("properties") if isinstance(entries, dict) else None
        required = entries.get("required") if isinstance(entries, dict) and isinstance(entries.get("required"), list) else []
        for name, spec in (props.items() if isinstance(props, dict) else []):
            if isinstance(name, str):
                kind = spec.get("type") if isinstance(spec, dict) and isinstance(spec.get("type"), str) else None
                out.append({"name": _text(name) or "", "type": (kind or "")[:40] or None, "required": name in required})
    else:
        for item in entries if isinstance(entries, list) else []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                out.append({"name": _text(item["name"]) or "", "type": None, "required": item.get("required") is True})
    return out[:MAX_PARAMS]


def mcp_nodes(data: object) -> Batch:
    """The `operation` nodes of an MCP listing, all with the method `ANY`: `mcp:ANY:/tools/<name>`, `mcp:ANY:/prompts/<name>` and `mcp:ANY:/resources/<sha8>` (PF-32: the URI is read from the server and
    can be anything, so the id holds eight hex digits of it and the URI itself is the node's `facts`, with `kind` `resource` or `template`). A tool or prompt carries `params` from its schema. An item
    that is not an object or has no name or URI is skipped and counted. A tool that declares `destructiveHint` gets the risk `data`. The data is the server's: mask it with `importkit.mask_parsed` first."""
    doc = _mcp_list_doc(data)
    batch = Batch()
    seen, where = _now(), "MCP listing"
    for key in MCP_LISTS:
        items = doc.get(key)
        if items is None:
            continue
        if not isinstance(items, list):
            raise Exit(5, "%s is not a list" % key)
        if len(items) > MAX_ENTRIES:
            raise Exit(5, "%s holds more than %d entries" % (key, MAX_ENTRIES))
        for item in items:
            if not isinstance(item, dict):
                batch.skip()
                continue
            if key in ("tools", "prompts"):
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    batch.skip()
                    continue
                segment = _mcp_name(name)
                extra: Dict[str, Any] = {"params": _mcp_params(item.get("inputSchema") if key == "tools" else item.get("arguments"), schema=key == "tools")}
                if segment != name:
                    extra["facts"] = {"name": _text(name) or ""}
                annotations = item.get("annotations") if isinstance(item.get("annotations"), dict) else {}
                path = "/%s/%s" % (key, segment)
                risk = sorted(set(risk_of(None, path)) | ({"data"} if annotations.get("destructiveHint") is True else set()))
                batch.add("operation", "mcp", path, method=MCP_METHOD, source="dynamic", seen=seen, where="%s/list" % key, risk=risk, extra=extra)
            else:
                uri = item.get("uri") if key == "resources" else item.get("uriTemplate")
                if not isinstance(uri, str) or not uri:
                    batch.skip()
                    continue
                facts: Dict[str, Any] = {"uri": _text(uri) or "", "kind": "resource" if key == "resources" else "template"}
                if isinstance(item.get("mimeType"), str):
                    facts["mimeType"] = _text(item["mimeType"]) or ""
                batch.add("operation", "mcp", "/resources/" + _sha8(uri), method=MCP_METHOD, source="dynamic", seen=seen, where="%s/list" % ("resources/templates" if key == "resourceTemplates" else key),
                          extra={"facts": facts})
    return batch


# ---------------------------------------------------------------- CLI

def _cli_segment(word: str) -> str:
    """The path part of a command word: the word itself when it is a plain word that `norm_path` would leave as it is, else eight hex digits of its hash (a digits-only word would read as `{id}`, a
    word with a bracket as a template, anything else is not a plain name)."""
    return word if _CLI_WORD_RE.fullmatch(word) and _segment(word) == word else _sha8(word)


def _cli_params(node: Mapping[str, Any]) -> Tuple[List[dict], bool]:
    """`([{name, type, required}], cut)` of a command: its flags (the first name of each, with the value type) and then its positional arguments; names and types are masked text."""
    out: List[dict] = []
    for flag in node.get("flags") if isinstance(node.get("flags"), list) else []:
        names = flag.get("names") if isinstance(flag, dict) else None
        if isinstance(names, list) and names and isinstance(names[0], str):
            value = flag.get("value")
            out.append({"name": _text(names[0]) or "", "type": (value[:40] if isinstance(value, str) and value else None), "required": False})
    for arg in node.get("args") if isinstance(node.get("args"), list) else []:
        if isinstance(arg, dict) and isinstance(arg.get("name"), str):
            out.append({"name": _text(arg["name"]) or "", "type": None, "required": arg.get("required") is True})
    return out[:MAX_PARAMS], len(out) > MAX_PARAMS


def cli_nodes(data: object) -> Batch:
    """The `operation` nodes of a `cli_discover.py` tree, all with the method `ANY`: `cli:ANY:/<word>/<word>`. A node without a path of at most six words, with a `how` outside `CLI_HOWS`, or that is
    not an object is skipped and counted. Exit 5 for a document that is not a `deep-qa/cli-tree@1` tree, and for a tree that says nothing: not complete and only a root with no flag, argument or usage (an
    unanswered question is not an empty CLI). The data is the CLI's: mask it with `importkit.mask_parsed` first."""
    if not isinstance(data, dict) or data.get("schema") != CLI_TREE_SCHEMA or not isinstance(data.get("nodes"), list):
        raise Exit(5, "a CLI tree is a %s document with a list of nodes (cli_discover.py tree writes one)" % CLI_TREE_SCHEMA)
    items = data["nodes"]
    if len(items) > MAX_ENTRIES:
        raise Exit(5, "the tree holds more than %d nodes" % MAX_ENTRIES)
    informative = len(items) > 1 or any(isinstance(n, dict) and (n.get("flags") or n.get("args") or n.get("usage")) for n in items)
    if not informative and data.get("complete") is not True:
        raise Exit(5, "the tree is incomplete and holds nothing but a root: the discovery did not answer, it is not an empty CLI (run cli_discover.py tree again)")
    batch = Batch()
    seen = _now()
    for item in items:
        words = item.get("path") if isinstance(item, dict) else None
        if (not isinstance(words, list) or len(words) > MAX_CLI_DEPTH or not all(isinstance(w, str) and 0 < len(w) <= 200 for w in words)
                or item.get("how") not in CLI_HOWS):
            batch.skip()
            continue
        route = "/" + "/".join(_cli_segment(w) for w in words)
        params, cut = _cli_params(item)
        facts: Dict[str, Any] = {"how": item["how"], "hidden": item.get("hidden") is True}
        if words:
            facts["command"] = (_text(" ".join(words)) or "")[:300]
        if isinstance(item.get("desc"), str) and item["desc"]:
            facts["desc"] = (_text(item["desc"]) or "")[:300]
        if cut:
            facts["params_cut"] = True
        batch.add("operation", "cli", route, method=CLI_METHOD, source="static" if item["how"] in ("static", "code") else "dynamic",
                  seen=seen if item["how"] not in ("static", "code") else None, where="cli tree/%s" % item["how"], extra={"params": params, "facts": facts})
    return batch


# ---------------------------------------------------------------- commands

def _root(args: argparse.Namespace) -> Path:
    root = Path(os.path.abspath(args.root or "."))
    if not root.is_dir():
        raise Exit(2, "--root is not a directory")
    try:
        paths.check_state_dir(root)
    except paths.StateDirError as exc:
        raise Exit(5, str(exc))
    return root


def need_run(root: Path, value: str) -> Path:
    try:
        directory = paths.run_dir(root, value)
    except ValueError:
        raise Exit(2, "invalid run id")
    if not directory.is_dir():
        raise Exit(2, "no such run")
    return directory


def _report(counts: Mapping[str, int]) -> int:
    _say(dict(counts))
    return 0


def cmd_import_noir(args: argparse.Namespace) -> int:
    root = _root(args)
    return _report(_apply(root, *_found(noir_nodes(_read_input(args.file)))))


def _found(batch: Batch) -> Tuple[Dict[str, dict], int]:
    return batch.nodes, batch.skipped


def cmd_import_openapi(args: argparse.Namespace) -> int:
    root = _root(args)
    if args.run is not None and paths.RUN_ID_RE.fullmatch(args.run) is None:
        raise Exit(2, "invalid run id")
    path = Path(os.path.abspath(args.file))
    if not path.is_file():
        raise Exit(2, "no such file: %s" % mask_text(args.file)[:200])
    if path.suffix.lower() in (".yml", ".yaml"):
        try:
            data = yaml_to_json(path, getattr(args, "run", None))
        except ValueError as exc:
            raise Exit(2, str(exc))
        except provision.NotInstalled as exc:      # an IntegrityError (a bad lock file) is exit 5, as everywhere
            raise Exit(4, str(exc))
    else:
        data = _read_input(args.file)
    return _report(_apply(root, *_found(openapi_nodes(data, path.name[:80]))))


def cmd_import_pages(args: argparse.Namespace) -> int:
    root = _root(args)
    if not Path(args.dir).is_dir():
        raise Exit(2, "not a folder: %s" % mask_text(args.dir)[:200])
    folder = Path(args.dir)
    batch = pages_nodes(folder)
    counts = _apply(root, *_found(batch))
    if not batch.nodes and not batch.skipped:                       # what the folder held, not what changed: a second import of the same folder adds nothing and is right
        sys.stderr.write(_no_pages_note(folder) + "\n")
    return _report(counts)


_PAGE_FOLDERS = ("app", "src/app", "pages", "src/pages")


def _no_pages_note(folder: Path) -> str:
    """The warning of an `import-pages` that found no page and no route: it names the folder that probably holds them (the parent of an
    `app/` or `pages/` folder that was passed itself, or the sub-folders of a monorepo that have one)."""
    shown = mask_text(str(folder))[:200]
    note = "import-pages: %s found no page or route; pass the folder that holds app/ or pages/ (or src/app, src/pages)" % shown
    options = []
    if folder.name in ("app", "pages") and any((folder.parent / name).is_dir() for name in ("app", "pages")):
        options.append(str(folder.parent))
    try:
        for child in sorted(folder.iterdir()):
            if child.is_dir() and not child.is_symlink() and any((child / name).is_dir() for name in _PAGE_FOLDERS) and len(options) < 5:
                options.append(str(child))
    except OSError:
        pass
    if options:
        note += ": " + ", ".join(mask_text(option)[:200] for option in options)
    return note


def _read_text_input(path: str) -> str:
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_JSON_BYTES + 1)
    except FileNotFoundError:
        raise Exit(2, "no such file: %s" % mask_text(path)[:200])
    except OSError as exc:
        raise Exit(2, "cannot read the file: %s" % (exc.strerror or type(exc).__name__))
    if len(data) > MAX_JSON_BYTES:
        raise Exit(5, "the file is larger than %d bytes" % MAX_JSON_BYTES)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Exit(5, "the file is not UTF-8")


def cmd_import_astgrep(args: argparse.Namespace) -> int:
    root = _root(args)
    src = Path(os.path.abspath(args.src)) if args.src else None
    if src is not None and not src.is_dir():
        raise Exit(2, "--src is not a folder")
    return _report(_apply(root, *_found(astgrep_nodes(_read_text_input(args.file), src))))


def cmd_import_android_manifest(args: argparse.Namespace) -> int:
    root = _root(args)
    return _report(import_manifest(root, _read_xml_text(args.file), Path(args.file).name, args.package))


def cmd_import_hierarchy(args: argparse.Namespace) -> int:
    root = _root(args)
    return _report(import_hierarchy(root, _read_xml_text(args.file), args.screen))


def cmd_import_mcp_tools(args: argparse.Namespace) -> int:
    root = _root(args)
    data = _read_input(args.file)
    try:
        data = importkit.mask_parsed(data, root)            # what a server lists is the server's: cleaned of terminal controls and masked on the parsed form
    except ValueError as exc:
        raise Exit(5, str(exc))
    return _report(_apply(root, *_found(mcp_nodes(data))))


def cmd_import_cli_tree(args: argparse.Namespace) -> int:
    root = _root(args)
    data = _read_input(args.file)
    try:
        data = importkit.mask_parsed(data, root)            # what a CLI prints is the CLI's: cleaned of terminal controls and masked on the parsed form
    except ValueError as exc:
        raise Exit(5, str(exc))
    if isinstance(data, dict) and data.get("complete") is not True:
        _warn("the CLI tree is incomplete: commands that are not in it may exist (read its notes)")
    return _report(_apply(root, *_found(cli_nodes(data))))


def cmd_import_har(args: argparse.Namespace) -> int:
    root = _root(args)
    need_run(root, args.run)
    import qa_guard                      # the guard's own scope loading and target matching
    from scope import match_targets
    from targets import TargetError

    state = qa_guard.load_state(root)
    if state.status != "ok" or state.scope is None:
        raise Exit(4, "scope.yml is %s: nothing was imported" % state.status)
    scope = state.scope

    def in_scope(url: str) -> bool:
        try:
            return bool(match_targets(scope, url))
        except (TargetError, ValueError):
            return False

    return _report(_apply(root, *_found(har_nodes(_read_input(args.file), in_scope))))


def _json_argument(text: str, label: str) -> dict:
    if len(text) > MAX_ARGUMENT:
        raise Exit(2, "%s is longer than %d characters" % (label, MAX_ARGUMENT))
    try:
        value = loads_bounded(text)
    except ValueError as exc:
        raise Exit(2, "%s is not valid JSON: %s" % (label, exc))
    if not isinstance(value, dict):
        raise Exit(2, "%s is a JSON object" % label)
    return value


def _json_file(path: str, label: str) -> dict:
    """The JSON object in `path`, at most MAX_ARGUMENT bytes of UTF-8: the way to pass text that came from a page."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_ARGUMENT + 1)
    except OSError:
        raise Exit(2, "cannot read %s" % label) from None
    if len(data) > MAX_ARGUMENT:
        raise Exit(2, "%s is longer than %d bytes" % (label, MAX_ARGUMENT))
    try:
        return _json_argument(data.decode("utf-8"), label)
    except UnicodeDecodeError:
        raise Exit(2, "%s is not UTF-8" % label) from None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def cmd_add(args: argparse.Namespace) -> int:
    root = _root(args)
    if args.node is not None or args.node_file is not None:
        raw = _json_argument(args.node, "--node") if args.node is not None else _json_file(args.node_file, "--node-file")
        if "id" in raw:
            raise Exit(2, "a node has no id field: the id is made from surface, kind, path (and method or form)")
        unknown = sorted(set(raw) - {"kind", "surface", "path", "method", "form", "source", "roles", "risk", "seen", "where"})
        if unknown:
            raise Exit(2, "unknown node field %s" % ", ".join(mask_text(k)[:40] for k in unknown))
        roles = raw.get("roles", [])
        risk = raw.get("risk")
        if (not isinstance(roles, list) or (risk is not None and not isinstance(risk, list))
                or not isinstance(raw.get("path"), str)):
            raise Exit(2, "path is text; roles and risk are lists")
        source = raw.get("source", "dynamic")
        try:
            nid, node = make_node(str(raw.get("kind")), str(raw.get("surface")), raw["path"], method=raw.get("method"),
                                  form=raw.get("form"), source=source, roles=roles, risk=risk,
                                  seen=raw.get("seen") or (_now() if source != "static" else None), where=raw.get("where"))
        except (ValueError, TypeError) as exc:
            raise Exit(2, str(exc))
        counts = _apply(root, {nid: node}, 0)
        _say(dict(counts, id=nid))
        return 0
    raw = _json_argument(args.edge, "--edge") if args.edge is not None else _json_file(args.edge_file, "--edge-file")
    edge = {"from": raw.get("from"), "to": raw.get("to"), "kind": raw.get("kind")}
    if set(raw) != set(edge) or edge["kind"] not in EDGE_KINDS or not all(isinstance(edge[k], str) for k in ("from", "to")):
        raise Exit(2, "an edge is {from, to, kind} with kind one of %s" % ", ".join(EDGE_KINDS))
    if edge["kind"] in LABEL_EDGES:
        edge["to"] = mask_text(edge["to"])[:MAX_TEXT]
    added = [False]

    def change(model: dict) -> None:
        if edge["from"] not in model["nodes"] or (edge["kind"] not in LABEL_EDGES and edge["to"] not in model["nodes"]):
            raise Exit(2, "an edge joins nodes that exist")
        if edge not in model["edges"]:
            model["edges"].append(edge)
            added[0] = True

    _update(root, change)
    _say({"added": int(added[0])})
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    model = load(_root(args))
    if args.json:
        sys.stdout.write(json.dumps(model, indent=2) + "\n")
        return 0
    for nid in sorted(model["nodes"]):
        node = model["nodes"][nid]
        sys.stdout.write("%-48s %-8s %-18s %s\n" % (nid, node["source"], ",".join(node["risk"]) or "-",
                                                    ",".join(node["roles"]) or "-"))
    sys.stdout.write("%d nodes, %d edges\n" % (len(model["nodes"]), len(model["edges"])))
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    root = _root(args)
    try:
        data = read_json(model_file(root), None)
    except ValueError as exc:
        raise Exit(5, str(exc))
    problems = check_model(empty_model() if data is None else data)
    if problems:
        for problem in problems[:20]:
            _warn(problem)
        return 5
    nodes = 0 if data is None else len(data["nodes"])
    sys.stdout.write("ok: %d nodes\n" % nodes)
    return 0


def cmd_coverage(args: argparse.Namespace) -> int:
    import flows
    root = _root(args)
    run_dir = need_run(root, args.run)
    model = load(root)
    referenced = {step["node"] for flow in flows.load(run_dir)["flows"] for step in flow["steps"]}
    missing = sorted((nid for nid in model["nodes"] if nid not in referenced),
                     key=lambda nid: (risk_rank(model["nodes"][nid]["risk"]), nid))
    _say({"total": len(model["nodes"]), "covered": len(model["nodes"]) - len(missing),
          "uncovered": [{"id": nid, "kind": model["nodes"][nid]["kind"], "risk": model["nodes"][nid]["risk"]}
                        for nid in missing],
          "note": COVERAGE_NOTE})
    return 0


# ---------------------------------------------------------------- the drafted OpenAPI skeleton

def _draft_path(route: str) -> Optional[Tuple[str, List[str]]]:
    """`(OpenAPI path, parameter names)` of a model route, or None for a route that cannot be one. Every `{...}` becomes one
    `{name}`: `{slug*}` (a catch-all) and `{id:int}` lose what follows the name, and a name that repeats in the path gets `_2`, `_3`."""
    names: List[str] = []

    def one(found: "re.Match[str]") -> str:
        base = _DRAFT_NAME_CHARS.sub("", found.group(1).split(":", 1)[0])[:60] or "param"
        name, n = base, 1
        while name in names:
            n += 1
            name = "%s_%d" % (base, n)
        names.append(name)
        return "{%s}" % name

    path = _DRAFT_VARIABLE.sub(one, route)
    if "{" in _DRAFT_VARIABLE.sub("", route) or "}" in _DRAFT_VARIABLE.sub("", route):      # a brace that is no variable
        return None
    return path, names


def _named_public(patterns: Sequence[Any], path: str, method: str) -> bool:
    """Whether one of the `public` entries names the operation: a compiled pattern (every method of the path it matches with `re.search`)
    or a `(METHOD, pattern)` pair (that method only)."""
    for entry in patterns:
        only, pattern = entry if isinstance(entry, tuple) else (None, entry)
        if (only is None or only == method.upper()) and pattern.search(path):
            return True
    return False


def draft_openapi(model: Mapping[str, Any], *, secure_all: bool = False,
                  public: Sequence[Any] = ()) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """`(document, counts)`: an OpenAPI 3.0.3 skeleton of the `api` operation nodes of `model`, and what it holds (`operations`,
    `skipped`, `static`, `dynamic`, `secured`, `public`, `public_marked`).

    Paths and methods only. Every operation has `responses: {"default": {"description": "not described"}}` and nothing else, apart from
    the path's own required string parameters (declared once on the path item) and, with `secure_all`, `security: [{"bearerAuth": []}]`
    on every operation that no `public` entry names (a pattern: `re.search` on the path, every method; a `(METHOD, pattern)` pair: that
    method only) and that no node of the model marks public (the role `public`); `public_marked` counts the operations left open by
    that mark alone. No response schema, request body or example is ever
    invented, and security is the tester's claim, not the app's: without `secure_all` no operation declares any. A node whose method is
    `ANY` (a framework that does not name it) is skipped, not expanded into the eight methods; so is a route that cannot be a path.
    A node seen both ways counts in `static` and in `dynamic`."""
    found: Dict[Tuple[str, str], Dict[str, Any]] = {}
    skipped = 0
    for nid in sorted(model["nodes"]):
        node = model["nodes"][nid]
        if node.get("surface") != "api" or node.get("kind") != "operation":
            continue
        method = node.get("method")
        drawn = _draft_path(node["path"]) if method in HTTP_METHODS else None
        if drawn is None:
            skipped += 1
            continue
        entry = found.setdefault((drawn[0], method.lower()), {"names": drawn[1], "sources": set(), "marked": False})
        entry["sources"].add(node["source"])
        entry["marked"] = entry["marked"] or PUBLIC_ROLE in (node.get("roles") or ())
    paths_object: Dict[str, Dict[str, Any]] = {}
    secured = marked = 0
    for (path, method) in sorted(found, key=lambda key: (key[0], DRAFT_METHODS.index(key[1]))):
        item = paths_object.setdefault(path, {})
        if found[(path, method)]["names"] and "parameters" not in item:
            item["parameters"] = [{"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
                                  for name in found[(path, method)]["names"]]
        operation: Dict[str, Any] = {"responses": {"default": {"description": "not described"}}}
        if secure_all:
            if _named_public(public, path, method):
                pass
            elif found[(path, method)]["marked"]:
                marked += 1
            else:
                operation["security"] = [{DRAFT_SCHEME: []}]
                secured += 1
        item[method] = operation
    document: Dict[str, Any] = {
        "openapi": DRAFT_OPENAPI,
        "info": {"title": "API drafted from the app model", "version": "draft",
                 "description": "A skeleton drafted by deep-qa from the app model: paths and methods only, no response schema, no request "
                                "body and no sample. It is not a contract."},
        "paths": paths_object,
        DRAFT_MARKER: True,
        "x-deep-qa-sources": {"static": sum(1 for e in found.values() if e["sources"] & {"static", "both"}),
                              "dynamic": sum(1 for e in found.values() if e["sources"] & {"dynamic", "both"})},
        "x-deep-qa-security": DRAFT_SECURITY_TESTER if secure_all else DRAFT_SECURITY_NONE}
    if secure_all:
        document["components"] = {"securitySchemes": {DRAFT_SCHEME: {"type": "http", "scheme": "bearer"}}}
    counts = {"operations": len(found), "skipped": skipped, "static": document["x-deep-qa-sources"]["static"],
              "dynamic": document["x-deep-qa-sources"]["dynamic"], "secured": secured, "public": len(found) - secured if secure_all else 0,
              "public_marked": marked}
    return document, counts


def _is_earlier_draft(target: Path) -> bool:
    """True for a plain file whose JSON object carries the draft marker: an earlier skeleton of this command, the one that may be written over."""
    try:
        document = importkit.read_json(target)
    except importkit.Skip:
        return False
    return isinstance(document, dict) and document.get(DRAFT_MARKER) is True


def _draft_out(run_dir: Path, raw: Optional[str]) -> Path:
    """The file `export-openapi` writes: `runs/<run>/api/openapi-from-model.json`, or `--out` as the importers confine it (a new or plain
    file inside `candidates/` or `verify/`, never a state file of the run) with one more place, a file directly in `api/` (the
    folders below it hold the tool runs and the role matrix, which a skeleton must never replace): a new name, or a file that is itself an
    earlier draft (`x-deep-qa-draft: true`), never a capture or any other file that is already there. Exit 2 for any other path."""
    target = os.path.abspath(raw) if raw else os.path.join(str(run_dir), "api", DRAFT_FILE)
    parent = os.path.realpath(os.path.dirname(target))
    name = os.path.basename(target)
    if parent == os.path.join(os.path.realpath(str(run_dir)), "api"):
        if name and name not in OUT_REFUSED_NAMES and not os.path.islink(target) and not os.path.isdir(target):
            try:
                new_name = not importkit.present(Path(target))
            except importkit.Skip:                                    # a path that cannot be checked is no new name
                new_name = False
            if new_name or _is_earlier_draft(Path(target)):
                return Path(parent, name)
            raise Exit(2, "--out names a file in runs/<run>/api/ that is not an earlier draft of this command (its JSON has no `%s: true`): "
                          "a capture or another tool's file is never replaced; use a new name" % DRAFT_MARKER)
    else:
        try:
            return confine_out(run_dir, target)
        except ValueError:
            pass
    raise Exit(2, "--out must be a new or plain file directly in runs/<run>/api/, or inside runs/<run>/candidates/ or "
                  "runs/<run>/verify/ (never ledger.jsonl, env.json or flows.json, a symlink or a folder)")


def _public_patterns(values: Optional[Sequence[str]], secure_all: bool) -> List[Tuple[Optional[str], "re.Pattern[str]"]]:
    """The `--public` values as `(method or None, pattern)`: `GET ^/api/health$` names the method GET of the routes the regular expression
    matches, a bare regular expression every method."""
    found: List[Tuple[Optional[str], "re.Pattern[str]"]] = []
    if values and not secure_all:
        raise Exit(2, "--public goes with --secure-all: without it no operation declares a security requirement, so none is public")
    for value in values or ():
        if len(value) > MAX_PUBLIC_PATTERN or len(found) >= MAX_PUBLIC_PATTERNS:
            raise Exit(2, "--public is a regular expression of at most %d characters, at most %d of them" % (MAX_PUBLIC_PATTERN, MAX_PUBLIC_PATTERNS))
        method, text = None, value
        named = _PUBLIC_METHOD.fullmatch(value)
        if named:
            method, text = named.group(1).upper(), named.group(2)
            if not text.strip():
                raise Exit(2, "--public with a method needs a regular expression for the path after it, like 'GET ^/api/health$'")
        try:
            found.append((method, re.compile(text)))
        except re.error as exc:
            raise Exit(2, "--public is not a regular expression: %s" % mask_text(str(exc))[:100])
    return found


def _extract_notes(run_dir: Path) -> List[str]:
    """The `notes` of `runs/<run>/extract.json` (text only, masked and cut); none when the file is absent, damaged or has none."""
    try:
        data = read_json(run_dir / "extract.json", None)
    except (ValueError, OSError):
        return []
    found = data.get("notes") if isinstance(data, dict) else None
    return [mask_text(n)[:MAX_TEXT * 2] for n in found if isinstance(n, str)] if isinstance(found, list) else []


def cmd_export_openapi(args: argparse.Namespace) -> int:
    root = _root(args)
    run_dir = need_run(root, args.run)
    patterns = _public_patterns(args.public, args.secure_all)
    out = _draft_out(run_dir, args.out)
    document, counts = draft_openapi(load(root), secure_all=args.secure_all, public=patterns)
    if counts["operations"] == 0:
        raise Exit(4, "no api operation in the model: run the importers first" if counts["skipped"] == 0 else
                   "no api operation with an HTTP method in the model (%d ANY skipped): run the importers first" % counts["skipped"])
    if secrets_scrub.holds_value(json.dumps(document), root):
        raise Exit(5, "the draft would hold the value of a role or target secret (in a route): nothing was written")
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, document)
    notes = ["drafted: paths and methods only, no response schema, no request body, no sample: say \"spec: drafted\" in the report, "
             "and that responses are not checked",
             "an operation never seen is not tested: a route the importers cannot see (one registered at run time) is not in the draft"]
    if counts["skipped"]:
        notes.append("%d operation(s) with the method ANY (or no usable path) were skipped, not expanded into every method" % counts["skipped"])
    if counts["public_marked"]:
        notes.append("%d operation(s) the model marks public (the role `%s` on the node) were left without a security requirement, as if "
                     "--public named them" % (counts["public_marked"], PUBLIC_ROLE))
    if args.secure_all:
        notes.append("security is declared by the tester (bearerAuth on %d of %d operations), not read from the app: a leak the role matrix "
                     "reports is real, but that the route needs a credential is the tester's claim, and the report says so"
                     % (counts["secured"], counts["operations"]))
    else:
        notes.append("no operation declares a security requirement, so the role matrix expects every route to be served to everyone and can "
                     "find no leak: pass --secure-all (and --public for the routes that are open) to declare it as the tester's claim")
    notes.extend(_extract_notes(run_dir))
    _say(dict(counts, out=str(out), security=document["x-deep-qa-security"], spec="drafted", notes=notes))
    return 0


# ---------------------------------------------------------------- extract

def endpoints_note(src: Path) -> Optional[str]:
    """The note for a source folder whose TypeScript or JavaScript files declare `endpoints: [...]` (the custom routes of a CMS config),
    which no importer reads; None when no file does. Reads at most `MAX_SCRIPT_FILES` files, the first `MAX_SOURCE_FILE` bytes of each, with
    the skips of `_walk` (no symlink, no `node_modules`)."""
    read = found = 0
    for full, _parts in _walk(src):
        if full.suffix.lower() not in _SCRIPT_SUFFIXES:
            continue
        read += 1
        if read > MAX_SCRIPT_FILES:
            break
        try:
            if _ENDPOINTS_ARRAY.search(_read_text(full)):
                found += 1
        except OSError:
            continue
    if not found:
        return None
    return ("%d file(s) declare an endpoints array (custom routes of a CMS config) that no importer reads: add them with add --node-file, "
            "and treat the OpenAPI draft as incomplete" % found)


def _tool_failed(step: dict, code: int, err: str) -> None:
    step.update(status="failed", detail="exit %d: %s" % (code, _brief(err)))


def extract(root: Path, src: Path, run_dir: Path, environ: Mapping[str, str], notes: Optional[List[str]] = None) -> List[dict]:
    """Fill the model from the source folder `src`: Noir, the plugin's ast-grep rules, the Next.js routes. Both
    scanners run in containers with no network and the source mounted read-only, writing to a private folder
    outside the project; a tool that is not installed skips its step. A note about what no step reads (an `endpoints` array of a
    CMS config) goes to `extract.json`, to stderr and to the list `notes` when one is passed."""
    steps: List[dict] = []
    lock = provision.load_lock()
    src = Path(os.path.realpath(str(src)))
    labels = _run_labels(run_dir.name)

    def counts_of(batch: Batch) -> Dict[str, int]:
        return _apply(root, *_found(batch))

    step: Dict[str, Any] = {"tool": "noir"}
    steps.append(step)
    try:
        _image_ready("noir", lock)
        with secret_file.private_dir() as out:
            argv = provision.docker_argv(
                "noir", ["noir", "scan", "/src", "-f", "json", "-o", "/out/noir.json"], lock=lock,
                mounts=[provision.Mount(src, "/src", "ro"), provision.Mount(out, "/out", "rw")], labels=labels)
            code, _stdout, err = RUNNER(argv, cwd=str(root), timeout=TOOL_TIMEOUT_S)
            if code != 0:
                _tool_failed(step, code, err)
            else:
                try:
                    step.update(status="ok", **counts_of(noir_nodes(read_bounded_json(out / "noir.json"))))
                except FileNotFoundError:
                    step.update(status="failed", detail="Noir wrote no output")
                except ValueError as exc:
                    step.update(status="failed", detail=str(exc)[:MAX_TEXT])
    except provision.NotInstalled as exc:
        step.update(status="skipped", detail=_brief(str(exc)))

    step = {"tool": "ast-grep"}
    steps.append(step)
    try:
        _image_ready("debian-slim", lock)
        binary = provision.bin_path("ast-grep", "ast-grep", lock, environ)
        total = {"added": 0, "updated": 0, "skipped": 0}
        failure = None
        for rule in sorted(RULES_DIR.glob("*.yml")):
            argv = provision.docker_argv(
                "debian-slim", ["scan", "-r", "/rules/%s" % rule.name, "--json=stream", "/src"], lock=lock,
                mounts=[provision.Mount(binary, "/tools/ast-grep", "ro"), provision.Mount(RULES_DIR, "/rules", "ro"),
                        provision.Mount(src, "/src", "ro")],
                entrypoint="/tools/ast-grep", labels=labels)
            code, stdout, err = RUNNER(argv, cwd=str(root), timeout=TOOL_TIMEOUT_S)
            if code not in (0, 1):
                failure = "%s: exit %d: %s" % (rule.stem, code, _brief(err))
                break
            if len(stdout.encode("utf-8", "replace")) > MAX_JSON_BYTES:
                failure = "%s: the output is larger than %d bytes" % (rule.stem, MAX_JSON_BYTES)
                break
            try:
                done = counts_of(astgrep_nodes(stdout, src))
            except Exit as exc:
                failure = "%s: %s" % (rule.stem, exc.message)
                break
            for key in total:
                total[key] += done[key]
        step.update(total, status="failed" if failure else "ok", **({"detail": failure} if failure else {}))
    except provision.NotInstalled as exc:
        step.update(status="skipped", detail=_brief(str(exc)))

    step = {"tool": "next-routes"}
    steps.append(step)
    step.update(status="ok", **counts_of(pages_nodes(src)))

    for entry in steps:
        if entry["status"] != "ok":
            _warn("%s %s: %s" % (entry["tool"], entry["status"], entry.get("detail", "")))
    summary: Dict[str, Any] = {"schema": EXTRACT_SCHEMA, "steps": steps}
    note = endpoints_note(src)
    if note is not None:
        _warn(note)
        summary["notes"] = [note]
        if notes is not None:
            notes.append(note)
    write_json_atomic(run_dir / "extract.json", summary)
    return steps


def cmd_extract(args: argparse.Namespace) -> int:
    root = _root(args)
    run_dir = need_run(root, args.run)
    src = Path(os.path.abspath(args.src))
    if not src.is_dir():
        raise Exit(2, "--src is not a folder")
    notes: List[str] = []
    try:
        steps = extract(root, src, run_dir, os.environ, notes)
    except provision.IntegrityError as exc:
        raise Exit(5, str(exc))
    _say(dict(steps=steps, **({"notes": notes} if notes else {})))
    return 5 if any(s["status"] == "failed" for s in steps) else 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app_model.py", description="The app model: pages, forms and API operations.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("extract", help="fill the model from a source folder: Noir, the ast-grep rules, Next.js routes")
    p.add_argument("--src", required=True, help="the source folder; mounted read-only, never written")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("import-noir", help="import the JSON of `noir scan -f json`")
    p.add_argument("file")
    p.set_defaults(func=cmd_import_noir)

    p = sub.add_parser("import-openapi", help="import an OpenAPI document (JSON, or YAML through the yq image)")
    p.add_argument("file")
    p.add_argument("--run", help="the run that owns the yq container of a YAML document (label only)")
    p.set_defaults(func=cmd_import_openapi)

    p = sub.add_parser("import-pages", help="import the pages and API routes of a Next.js app")
    p.add_argument("dir")
    p.set_defaults(func=cmd_import_pages)

    p = sub.add_parser("import-astgrep", help="import `ast-grep --json=stream` output of the bundled rules")
    p.add_argument("file")
    p.add_argument("--src", help="the scanned source folder, to read a Directus extension's id")
    p.set_defaults(func=cmd_import_astgrep)

    p = sub.add_parser("import-android-manifest", help="import the activities, exposure and deep links of an AndroidManifest.xml (source or merged)")
    p.add_argument("--file", required=True)
    p.add_argument("--package", help="the app's package, when the manifest names none (a Gradle project's source manifest)")
    p.set_defaults(func=cmd_import_android_manifest)

    p = sub.add_parser("import-hierarchy", help="import a `uiautomator dump` as the page (and form) of one screen; no text value is kept")
    p.add_argument("--file", required=True)
    p.add_argument("--screen", required=True, help="the screen's name: it becomes the page android:/<screen>")
    p.set_defaults(func=cmd_import_hierarchy)

    p = sub.add_parser("import-mcp-tools", help="import the tools, resources, templates and prompts of an MCP listing as `mcp:ANY:` operation nodes")
    p.add_argument("--file", required=True, help="runs/<run>/mcp/inventory/tools.json (or resources.json, prompts.json), or an Inspector result of a list method")
    p.set_defaults(func=cmd_import_mcp_tools)
    p = sub.add_parser("import-cli-tree", help="import the command tree of a CLI (cli_discover.py tree) as `cli:ANY:` operation nodes")
    p.add_argument("--file", required=True, help="runs/<run>/cli/tree.json")
    p.set_defaults(func=cmd_import_cli_tree)

    p = sub.add_parser("import-har", help="import the in-scope entries of a HAR file as dynamic sightings")
    p.add_argument("file")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_import_har)

    p = sub.add_parser("export-openapi", help="write the model's api operations as a drafted OpenAPI skeleton (paths and methods, no schemas)")
    p.add_argument("--run", required=True)
    p.add_argument("--out", metavar="FILE", help="default: runs/<run>/api/openapi-from-model.json; a new name or an earlier draft directly in api/, or a file inside candidates/ or verify/ of the run")
    p.add_argument("--secure-all", action="store_true", help="declare bearerAuth on every operation: the tester's claim, not the app's")
    p.add_argument("--public", action="append", metavar="[METHOD] REGEX", help="a route that stays open under --secure-all (matched against the path; "
                   "'GET ^/api/health$' names the method too, a bare pattern every method); repeatable")
    p.set_defaults(func=cmd_export_openapi)

    p = sub.add_parser("add", help="add or merge one node (or one edge)")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--node", help="a node as a JSON object (never build it from text of a page or a target)")
    group.add_argument("--edge", help="an edge {from, to, kind} as a JSON object")
    group.add_argument("--node-file", help="a file holding the node as a JSON object (write it with a file tool)")
    group.add_argument("--edge-file", help="a file holding the edge as a JSON object")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("show", help="print the model")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)

    sub.add_parser("validate", help="check the model file; exit 5 when it is invalid").set_defaults(func=cmd_validate)

    p = sub.add_parser("coverage", help="the nodes no flow of the run refers to, highest risk first")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_coverage)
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
            _warn(exc.message)
        return exc.code
    except provision.IntegrityError as exc:
        _warn(str(exc))
        return 5
    except provision.NotInstalled as exc:
        _warn(str(exc))
        return 4
    except paths.StateDirError as exc:
        _warn(str(exc))
        return 5
    except LockTimeout as exc:
        _warn(str(exc))
        return 5
    except ValueError as exc:
        _warn(str(exc))
        return 5
    except OSError as exc:
        _warn("cannot read or write state: %s" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
