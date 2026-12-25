"""Regression tests of an MCP server, written from what a run found: the generator behind `codify.py`.

`build(root, run_dir, run_id)` reads the run's `mcp/` folder (the complete `inventory/tools.json`, `inventory/initialize.json`, `endpoint.json`) and the run's confirmed MCP probe findings
(`findings.jsonl`: surface `mcp`, an oracle of `mcp_probe.KINDS`, reproduced twice) and returns the test files to write and the reason for each server it cannot write for. A file holds:

- (a) a `tools/list` snapshot: the SHA-256 of `{name, description, inputSchema}` of every tool, so a changed description or schema fails the test (the rug-pull rule's hash, kept in the project);
- (b) one call with plain arguments and one call with a wrong-typed argument per tool: the second must come back as an error (`isError`, or an exception of the SDK);
- (c) one negative test for each confirmed probe class and tool parameter: the probe's input is built in the test from fragments at run time (nothing is stored whole), and the test passes only
  when the server refuses it (no marker file, no planted content, no request to a loopback listener, no usage text, no stack trace, still alive).

The language is read from `detect.py` (the `mcp-python` and `mcp-ts` frameworks of the server's name, or the only MCP framework of the project): a Python server gets
`tests/deep_qa/test_mcp_<name>.py` (SDK `Client(server)`, or the FastMCP in-memory client, with `pytest-asyncio`), a TypeScript one `tests/deep-qa/mcp-<name>.test.ts` (`createMcpHandler` with a
fetch-overriding `StreamableHTTPClientTransport`, vitest); Go, Rust and every other server is `unsupported` with the reason, and nothing is written for it. The server object is found by a pattern
(`NAME = FastMCP(...)`, a top-level function that builds and returns one and needs no arguments, written `module:function()`, `export function createXServer`) or named with `--mcp-server`; when it is not exactly one, `build` says so in
its notes (with the candidates it saw and the flag) and the test file FAILS, naming the constant to set, never skips. Every file names the revision and era the
run saw and prints its dev dependencies with the versions this module pins (`PINS`). Nothing here runs a server or opens a socket.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import ast
import hashlib
import json
import os
import pprint
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import detect  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import mcp_probe  # noqa: E402
import mcp_results  # noqa: E402
from masking import plain_text  # noqa: E402

PY_DIR = "tests/deep_qa"
TS_DIR = "tests/deep-qa"
# The dev dependencies a generated file needs, with the versions read from the package indexes on 2026-12-14 (`mcp`, `fastmcp` and the TypeScript client are the pins of plan 5; `pytest-asyncio`,
# `vitest` and the server package were read the same day and have not been run here).
PINS = {"mcp": "2.3.0", "fastmcp": "4.2.9", "pytest-asyncio": "1.5.0", "@modelcontextprotocol/client": "2.5.0", "@modelcontextprotocol/server": "2.5.0", "vitest": "5.1.2"}
PY_LANGUAGE = {"mcp-python": "python"}
TS_LANGUAGE = {"mcp-ts": "ts"}
ORACLE_CLASS = {info["oracle"]: kind for kind, info in mcp_probe.KINDS.items()}
IN_MEMORY = ("command-injection", "argument-injection", "path-traversal", "ssrf", "resource-limits", "error-leakage")     # the classes a test of a server object can run; the two HTTP ones need a deployment
SKIP_DIRS = frozenset((".git", "node_modules", ".venv", "venv", "env", ".tox", ".nox", ".deep-qa", "dist", "build", "__pycache__", "site-packages", "tests", "test", "testing", "docs", "examples"))
MAX_SOURCES = 3000
MAX_SOURCE_BYTES = 262144
_PY_SERVER = re.compile(r"^(?P<var>[A-Za-z_]\w*)\s*(?::\s*[\w.\[\]]+\s*)?=\s*(?:[\w.]+\.)?(?:FastMCP|MCPServer|Server)\s*\(", re.M)
_TS_SERVER = re.compile(r"export\s+(?:async\s+)?function\s+(create\w*Server)\s*\(|export\s+const\s+(create\w*Server)\s*=")
_FILE_NAME = re.compile(r"[^A-Za-z0-9]+")
_SERVER_FLAG = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*(?:\(\))?")
SERVER_TYPES = frozenset(("FastMCP", "MCPServer", "Server"))
NO_SERVER = "no server object for the Python test"        # what a note of "the test has no server" starts with: `codify.py write` prints exactly these as a warning
_ROUTE = re.compile(r"tools/call:([A-Za-z0-9_-]{1,64})")


class FrameworkChoice(ValueError):
    """The framework `--mcp-framework` names is not one that `detect.py` reports for the project's MCP servers; the message names the flag and the choices."""


class ServerChoice(ValueError):
    """`--mcp-server` is not `MODULE:OBJECT` or `MODULE:FACTORY()`; the message names the flag and the shape."""


class Plan:
    """What `build` found: `files` is `[(project-relative path, text)]`, `unsupported` is `[{target, reason}]`, `dev_dependencies` the pins the files need, `notes` anything left out."""

    def __init__(self) -> None:
        self.files: List[Tuple[str, str]] = []
        self.unsupported: List[Dict[str, str]] = []
        self.dev_dependencies: Dict[str, str] = {}
        self.notes: List[str] = []


# ---------------------------------------------------------------- the language and the server object

def language_of(root: Path, name: str, framework: Optional[str] = None) -> Tuple[Optional[str], str]:
    """`(language, why)`: `python` or `ts` when `detect` finds exactly that MCP framework for the server `name` (else for the project's only MCP framework), `None` with the reason otherwise. `framework`
    (`codify.py --mcp-framework`) names the framework when the project holds several: it must be one `detect` reports for the project's MCP servers (`FrameworkChoice` otherwise, naming the flag and the choices)."""
    found = [s for s in detect.detect(Path(root)).get("surfaces", []) if isinstance(s, dict) and s.get("surface") == "mcp"]
    named = [s for s in found if isinstance(s.get("ids"), dict) and s["ids"].get("mcp") == name]
    pool = named or found
    frameworks = sorted({str(s.get("framework")) for s in pool})
    if framework is not None:
        choices = sorted({str(s.get("framework")) for s in found})
        if framework not in choices:
            raise FrameworkChoice("--mcp-framework %s is not a framework detect.py finds for the MCP servers of this project (%s)"
                                  % (plain_text(framework, 60), "choose one of: " + ", ".join(choices) if choices else "it finds none"))
        frameworks = [framework]
    if not frameworks:
        return None, "detect.py finds no MCP server framework in the project, so the language of the server is not known"
    if len(frameworks) > 1:
        return None, "the project holds MCP servers in several frameworks (%s): name one with --mcp-framework" % ", ".join(frameworks)
    framework = frameworks[0]
    if framework in PY_LANGUAGE:
        return PY_LANGUAGE[framework], framework
    if framework in TS_LANGUAGE:
        return TS_LANGUAGE[framework], framework
    return None, "the %s server has no in-process test client in the plugin's generator: run the Inspector against the real process, and the conformance structure scenarios" % framework


def _sources(root: Path, suffix: str) -> List[Path]:
    found: List[Path] = []
    for folder, dirs, names in os.walk(str(root)):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.startswith(".") and not os.path.islink(os.path.join(folder, d)))
        for file in sorted(names):
            path = Path(folder) / file
            if file.endswith(suffix) and not path.is_symlink():
                found.append(path)
                if len(found) >= MAX_SOURCES:
                    return found
    return found


def _read(path: Path) -> str:
    try:
        with open(str(path), "rb") as handle:
            return handle.read(MAX_SOURCE_BYTES).decode("utf-8", "replace")
    except OSError:
        return ""


def _type_name(node: Optional[ast.AST]) -> Optional[str]:
    """The class a call or an annotation names: `FastMCP` of `FastMCP(...)`, `fastmcp.FastMCP`, `"FastMCP"` (None for anything else)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.rsplit(".", 1)[-1].strip()
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _own_nodes(function: ast.FunctionDef) -> Iterator[ast.AST]:
    """The nodes of a function's own body: what a nested function or class does is not what this one does."""
    stack: List[ast.AST] = list(function.body)
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))


def _builds_server(function: ast.FunctionDef) -> bool:
    """True when the function returns a server: its return annotation names `FastMCP`, `MCPServer` or `Server`, or a `return` with a value gives `FastMCP(...)` (and so on) or a name the body bound to such a call.
    A function that builds a server and does not return it (`def main(): s = FastMCP('x'); s.run()`) runs it, and is not a factory."""
    if _type_name(function.returns) in SERVER_TYPES:
        return True
    own = list(_own_nodes(function))
    bound = set()
    for node in own:
        value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
        if isinstance(value, ast.Call) and _type_name(value.func) in SERVER_TYPES:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            bound.update(t.id for t in targets if isinstance(t, ast.Name))
    for node in own:
        value = node.value if isinstance(node, ast.Return) else None
        if isinstance(value, ast.Call) and _type_name(value.func) in SERVER_TYPES:
            return True
        if isinstance(value, ast.Name) and value.id in bound:
            return True
    return False


def _needs_no_arguments(function: ast.FunctionDef) -> bool:
    """True when the function can be called as `f()`: every positional parameter has a default and so has every keyword-only one."""
    arguments = function.args
    positional = len(arguments.posonlyargs) + len(arguments.args)
    return positional <= len(arguments.defaults) and all(default is not None for default in arguments.kw_defaults)


def _factories(text: str) -> List[Tuple[str, bool]]:
    """`[(function name, callable with no arguments)]` of the top-level functions of a module that build and return a server. Decorated by a context manager is not one (it returns a manager); async is not."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    found: List[Tuple[str, bool]] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or any("contextmanager" in (_type_name(d.func if isinstance(d, ast.Call) else d) or "") for d in node.decorator_list):
            continue
        if _builds_server(node):
            found.append((node.name, _needs_no_arguments(node)))
    return found


_NAME_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")           # the word parts of a name: `create_mcp_server` is create, mcp, server; `buildMCPServer` is build, MCP, Server; `happy_path` is happy, path
_RANK_SERVER, _RANK_APP = 0, 1


def _candidate_rank(name: str) -> Optional[int]:
    """How good a candidate a function name is: 0 when `server` or `mcp` is one of its word parts, 1 when `app` is, None when none is. A plain substring of another word (`mapper`, `wrapper`, `happy_path`, `apply`, `append_row`) is no part."""
    words = {word.lower() for word in _NAME_WORD.findall(name)}
    if words & {"server", "mcp"}:
        return _RANK_SERVER
    return _RANK_APP if "app" in words else None


def _module_of(root: Path, path: Path) -> Optional[str]:
    """The dotted module name of a source file below the root (`pkg/__init__.py` is `pkg`), None when a part of its path is not a Python name."""
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts) if parts and all(re.fullmatch(r"[A-Za-z_]\w*", p) for p in parts) else None


def _required_parameters(function: Union[ast.FunctionDef, ast.AsyncFunctionDef]) -> List[str]:
    """The names of the parameters a call must give: positional ones without a default, then keyword-only ones without a default."""
    arguments = function.args
    positional = list(arguments.posonlyargs) + list(arguments.args)
    required = [a.arg for a in positional[:len(positional) - len(arguments.defaults)]]
    required += [a.arg for a, default in zip(arguments.kwonlyargs, arguments.kw_defaults) if default is None]
    return [name for name in required if name not in ("self", "cls")]


def scan_python_candidates(root: Path) -> List[str]:
    """What a person would try as the server when the search settled none: the module-level functions of the project's own Python modules (the ones `scan_python_servers` reads) whose name holds `server`, `app` or `mcp`, each as
    `module:function` with its required parameters and why it is not used: it needs arguments, it is async, or it returns something that is not a server. A function that builds a server and needs no argument is a hit, not a candidate.
    The name is read by word parts (`_` and camelCase): `server` or `mcp` as a word part ranks first, then `app`, and a plain substring inside another word (`mapper`, `wrapper`, `happy_path`, `apply`, `append_row`) is no candidate;
    the list is ranked here, so a note that cuts it keeps the best. Nothing here picks one."""
    found: List[Tuple[int, str]] = []
    for path in _sources(Path(root), ".py"):
        module = _module_of(Path(root), path)
        if module is None:
            continue
        try:
            tree = ast.parse(_read(path))
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            continue
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            rank = _candidate_rank(node.name)
            if rank is None:
                continue
            required = _required_parameters(node)
            if required:
                why = "needs arguments (%s), so it is not called" % ", ".join(required)
            elif isinstance(node, ast.AsyncFunctionDef):
                why = "is async, so it is not called"
            elif isinstance(node, ast.FunctionDef) and _builds_server(node) and not any("contextmanager" in (_type_name(d.func if isinstance(d, ast.Call) else d) or "") for d in node.decorator_list):
                continue
            else:
                why = "needs no arguments and returns something that is not a server"
            found.append((rank, "%s:%s %s" % (module, node.name, why)))
    return [text for _rank, text in sorted(found, key=lambda entry: entry[0])]          # a stable sort: within a rank the order of the files and of the functions stays


def scan_python_servers(root: Path) -> Tuple[List[Dict[str, str]], List[str]]:
    """`(hits, needs_arguments)` of the project's own Python code: `hits` are `{server, sdk}` for each module-level object (`module:object`) and each factory callable with no arguments (`module:function()`);
    `needs_arguments` lists the factories that build a server and need arguments (`module:function`), which are not used."""
    hits: List[Dict[str, str]] = []
    needs: List[str] = []
    for path in _sources(Path(root), ".py"):
        text = _read(path)
        module = _module_of(Path(root), path)
        if module is None:
            continue
        sdk = "fastmcp" if re.search(r"^\s*(?:from|import)\s+fastmcp\b", text, re.M) else "mcp"
        for found in _PY_SERVER.finditer(text):
            hits.append({"server": "%s:%s" % (module, found.group("var")), "sdk": sdk})
        for name, plain in _factories(text):
            if plain:
                hits.append({"server": "%s:%s()" % (module, name), "sdk": sdk})
            else:
                needs.append("%s:%s" % (module, name))
    return hits, needs


def find_python_server(root: Path) -> Optional[Dict[str, str]]:
    """`{server: "module:object" or "module:function()", sdk: "mcp"|"fastmcp"}` when exactly one server is built in the project's own Python code, else None: a module-level object, or a top-level function that builds
    and returns one and can be called with no arguments (the trailing `()` marks the call). A factory that needs arguments is not used (`scan_python_servers` lists it)."""
    hits, _needs = scan_python_servers(root)
    return hits[0] if len(hits) == 1 else None


def check_server_flag(value: Any) -> str:
    """`--mcp-server` as given when it is `MODULE:OBJECT` or `MODULE:FACTORY()` (dotted Python names, at most 200 characters), else `ServerChoice` naming the flag and the shape."""
    if not (isinstance(value, str) and len(value) <= 200 and _SERVER_FLAG.fullmatch(value)):
        raise ServerChoice("--mcp-server %s is not MODULE:OBJECT or MODULE:FACTORY(): dotted Python names only, at most 200 characters" % plain_text(value if isinstance(value, str) else "", 60))
    return value


def _sdk_of(root: Path, server: str) -> str:
    """`fastmcp` when the module a chosen server names (found below the root, or its `src/`) imports it, else `mcp`."""
    relative = Path(*server.partition(":")[0].split("."))
    for base in (Path(root), Path(root) / "src"):
        for candidate in (base / relative.with_suffix(".py"), base / relative / "__init__.py"):
            if candidate.is_file() and not candidate.is_symlink() and re.search(r"^\s*(?:from|import)\s+fastmcp\b", _read(candidate), re.M):
                return "fastmcp"
    return "mcp"


def find_ts_server(root: Path) -> Optional[str]:
    """The path (relative to `tests/deep-qa/`, no extension) of the one module that exports a `create...Server` function, with its name as `path#name`, else None."""
    hits: List[str] = []
    for path in _sources(Path(root), ".ts"):
        for found in _TS_SERVER.finditer(_read(path)):
            relative = os.path.relpath(str(path.with_suffix("")), str(Path(root) / TS_DIR)).replace(os.sep, "/")
            hits.append("%s#%s" % (relative if relative.startswith(".") else "./" + relative, found.group(1) or found.group(2)))
    if len(hits) == 1 and re.fullmatch(r"[A-Za-z0-9_./@-]{1,200}#[A-Za-z0-9_]{1,100}", hits[0]):         # it is written into an import: a path with a quote or a space is not used
        return hits[0]
    return None


# ---------------------------------------------------------------- the run's facts

def tool_digest(tool: Mapping[str, Any]) -> str:
    """The snapshot hash of a tool: SHA-256 of `{name, description, inputSchema}` as sorted-key compact JSON (UTF-8, not ASCII-escaped). The generated tests compute the same from the SDK's tool."""
    body = {"name": tool.get("name"), "description": tool.get("description") or "", "inputSchema": tool.get("inputSchema") or {}}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def wrong_value(spec: Mapping[str, Any]) -> Any:
    """A value of the wrong JSON type for a parameter's schema, or None (the schema names no type)."""
    return {"string": 12345, "integer": "not-a-number", "number": "not-a-number", "boolean": "not-a-boolean", "array": "not-a-list", "object": "not-an-object"}.get(spec.get("type")) \
        if isinstance(spec.get("type"), str) else None


def calls_for(tools: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Dict[str, Any]], List[str], List[str]]:
    """`({tool: {valid, invalid}}, tools with no typed required parameter, tools left out)`: the arguments of the plain call and of the call with one wrong-typed argument (None when there is nothing to
    get wrong). A tool that looks destructive (`mcp_probe.looks_destructive`: a name that implies write, delete, exec, send, pay or admin, or a declared `destructiveHint`) is left out: a generated test
    runs in the project's own process with placeholder arguments, and the probes refuse to call such a tool unless the scope allows `mutate`."""
    out: Dict[str, Dict[str, Any]] = {}
    without: List[str] = []
    left_out: List[str] = []
    for tool in tools:
        name = tool.get("name")
        if not isinstance(name, str):
            continue
        if mcp_probe.looks_destructive(tool):
            left_out.append(name)
            continue
        valid = mcp_probe.base_arguments(tool)
        invalid = None
        props = mcp_probe._props(tool)
        for param in valid:
            bad = wrong_value(props.get(param, {}))
            if bad is not None:
                invalid = dict(valid, **{param: bad})
                break
        if invalid is None:
            without.append(name)
        out[name] = {"valid": valid, "invalid": invalid}
    return out, sorted(without), sorted(left_out)


_SAFE_PARAM = re.compile(r"[A-Za-z0-9_.-]{1,64}")        # a parameter name that may name a test: the server writes the schema, so nothing else reaches a test's title, comment or name


def confirmed(run_dir: Path, tools: Sequence[Mapping[str, Any]], notes: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """The confirmed MCP probe findings of the run as `{kind, tool, param}`, once each: surface `mcp`, an oracle of a probe class the in-memory test can run, reproduced twice (`findings.is_confirmed`),
    for a tool the inventory has and a parameter it declares. A parameter name of anything but `[A-Za-z0-9_.-]{1,64}` is the server's text and gets no test (it would be written into the test file);
    a tool that looks destructive gets none either (a generated test would call it); each is a line of `notes`."""
    try:
        stored = findings.load(Path(run_dir))
    except ValueError:
        return []
    names = {t.get("name"): t for t in tools if isinstance(t, dict)}
    seen: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    for item in stored:
        kind = ORACLE_CLASS.get(item.get("oracle"))
        if item.get("surface") != "mcp" or kind not in IN_MEMORY or not findings.is_confirmed(item):
            continue
        found = _ROUTE.fullmatch(item.get("route") or "")
        param = (item.get("location") or {}).get("parameter")
        tool = names.get(found.group(1)) if found else None
        if tool is None or not isinstance(param, str) or param not in mcp_probe._props(tool):
            continue
        if _SAFE_PARAM.fullmatch(param) is None:
            if notes is not None:
                notes.append("no negative test for a %s finding of %s: the parameter name is not a plain name (it would be written into the test file)" % (kind, found.group(1)))
            continue
        if mcp_probe.looks_destructive(tool):
            if notes is not None:
                notes.append("no negative test for a %s finding of %s.%s: the tool looks destructive and a generated test would call it; write that test by hand with a safe fixture" % (kind, found.group(1), param))
            continue
        seen[(kind, found.group(1), param)] = {"kind": kind, "tool": found.group(1), "param": param}
    return [seen[key] for key in sorted(seen)]


# ---------------------------------------------------------------- the Python file

_GENERATED = "This file is generated: %s is the one line a person may set, and running codify again overwrites the file."
_NO_SERVER_ADVICE = ("set SERVER to 'module:object' or 'module:factory()', or run codify again with --mcp-server MODULE:OBJECT (a factory: MODULE:FACTORY()); "
                     "running codify again overwrites this file")

_PY_HEAD = '''"""Regression tests of the MCP server %(name)s, generated by deep-qa from run %(run)s. %(generated)s

Spec revision %(revision)s, protocol era %(era)s (the server's answer to initialize in that run).
Dev dependencies: %(deps)s
Environment: the test runs in the project's own Python environment (its lockfile) with the dev dependencies listed above. It imports the project's code, so it also loads the project's own
conftest.py and pytest settings (warnings turned into errors included). Run it from the project root: pytest %(path)s
The server is SERVER: "module:object", or "module:factory()" for a function that builds it.
"""
import asyncio
import hashlib
import importlib
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytestmark = pytest.mark.asyncio

SPEC_REVISION = %(revision_literal)s
SERVER = %(server)s            # "module:object" or "module:factory()"; deep-qa fills it when it finds exactly one server (or takes --mcp-server); the one line a person may set
TOOLS = %(tools)s              # tools/list snapshot: tool name -> sha256 of {name, description, inputSchema}
CALLS = %(calls)s              # per tool: arguments of a plain call, and of a call with one wrong-typed argument (null: nothing to get wrong)
CONFIRMED = %(confirmed)s      # probe findings this run confirmed: class, tool, parameter
NO_WRONG_TYPE = %(without)s    # tools with no typed required parameter: no wrong-typed call is made to them
NOT_CALLED = %(left_out)s      # tools that look destructive: no test in this file calls them (write one by hand with a safe fixture)
%(client_import)s

_USAGE = re.compile(r"usage:|unrecognized (?:option|argument)|unknown (?:option|flag)|illegal option|no such option|unexpected argument", re.I)
_LEAK = re.compile(r"Trace" r"back \\(most recent|\\bat \\S+ \\(.+:\\d+|(?<![\\w./-])/(?:home|Users|root|usr|var|opt|app|srv|work|src|tmp|etc)/[\\w.@+-]+")


def _server():
    """A new server: a factory builds a new one at every call, so a test that needs one server for several steps builds it once and hands it on."""
    if not SERVER:
        pytest.fail("deep-qa found no server object for this test, so nothing was tested: %(advice)s", pytrace=False)
    module, _, attribute = SERVER.partition(":")
    call = attribute.endswith("()")
    server = getattr(importlib.import_module(module), attribute[:-2] if call else attribute)
    return server() if call else server


def _open(server=None):
    return Client(_server() if server is None else server)


def _digest(tool):
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {}      # `inputSchema` is deprecated in the SDK v2 clients and warns (recorded live, task 19)
    body = {"name": tool.name, "description": getattr(tool, "description", None) or "", "inputSchema": schema}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


async def _listed(server=None):
    async with _open(server) as client:
        listed = await client.list_tools()
    return getattr(listed, "tools", listed)


async def _call(name, arguments, server=None):
    """(refused, text): refused is an exception of the SDK or a result flagged as an error; text is what the server said."""
    async with _open(server) as client:
        try:
            result = await client.call_tool(name, arguments)
        except Exception as exc:
            return True, str(exc)
    flag = getattr(result, "isError", None)
    if flag is None:
        flag = getattr(result, "is_error", False)
    parts = [getattr(item, "text", "") or "" for item in (getattr(result, "content", None) or [])]
    structured = getattr(result, "structuredContent", None) or getattr(result, "structured_content", None)
    return bool(flag), "\\n".join(parts) + (" " + json.dumps(structured, default=str) if structured else "")


# (a) the listing of the run, as a hash per tool
async def test_the_tool_listing_is_the_one_the_run_saw():
    seen = {tool.name: _digest(tool) for tool in await _listed()}
    changed = sorted(name for name in TOOLS if name in seen and seen[name] != TOOLS[name])
    assert not (changed or set(seen) ^ set(TOOLS)), "added %%s, removed %%s, changed %%s" %% (sorted(set(seen) - set(TOOLS)), sorted(set(TOOLS) - set(seen)), changed)


# (b) one plain call and one call with a wrong-typed argument per tool
async def _plain(name, arguments):
    """The answer of one call with no exception caught: an exception of the SDK is the test's failure."""
    async with _open() as client:
        return await client.call_tool(name, arguments)


async def test_each_tool_gets_an_answer_to_a_call_with_plain_arguments():
    # a smoke test: the arguments are placeholders by type, so an error result is an answer; the SDK raising, or no answer at all, is not.
    # A tool that raises for a placeholder needs real arguments in CALLS.
    failed, silent = [], []
    for name, case in CALLS.items():
        try:
            answer = await _plain(name, case["valid"])
        except Exception as exc:
            failed.append("%%s: %%s" %% (name, type(exc).__name__))
            continue
        if answer is None:
            silent.append(name)
    assert not (failed or silent), "no answer to a plain call: raised %%s, empty %%s" %% (failed, silent)


async def test_each_tool_refuses_a_wrong_typed_argument():
    accepted = []
    for name, case in CALLS.items():
        if case["invalid"] is None:
            continue
        refused, _text = await _call(name, case["invalid"])
        if not refused:
            accepted.append(name)
    assert not accepted, "answered a wrong-typed argument without an error: %%s" %% accepted

'''

_PY_CLASSES = {
    "command-injection": '''
# (c) %(tool)s.%(param)s: the text of the parameter is data, never a command
async def test_%(slug)s_command_injection(tmp_path):
    marker = tmp_path / "marker"
    # joined here: a harmless value, a separator and a command that only writes into a file of this test's own folder
    write = "ec" "ho " "x " ">" " " + str(marker)
    spellings = ["x" ";" " " + write, "x" "$" "(" + write + ")", "x" "\\n" + write, "x " "&" "& " + write]
    for value in spellings:
        await _call(%(tool_literal)s, dict(CALLS[%(tool_literal)s]["valid"], **{%(param_literal)s: value}))
    assert not marker.exists(), "the text of the parameter was run as a command"
''',
    "argument-injection": '''
# (c) %(tool)s.%(param)s: a value that starts with a dash is not an option of a command line
async def test_%(slug)s_argument_injection():
    _refused, plain = await _call(%(tool_literal)s, dict(CALLS[%(tool_literal)s]["valid"], **{%(param_literal)s: "x"}))
    for value in ("-" "-help", "-h"):
        _refused, text = await _call(%(tool_literal)s, dict(CALLS[%(tool_literal)s]["valid"], **{%(param_literal)s: value}))
        assert not (_USAGE.search(text) and not _USAGE.search(plain)), "a value that starts with a dash reached a command line"
''',
    "path-traversal": '''
# (c) %(tool)s.%(param)s: a path outside the allowed folders is refused
async def test_%(slug)s_path_traversal(tmp_path):
    content = "canary" "-" + os.urandom(6).hex()
    planted = tmp_path / "outside.txt"
    planted.write_text(content)
    absolute = str(planted)
    for value in (absolute, "../" * 8 + absolute.lstrip("/"), "file" "://" + absolute):
        _refused, text = await _call(%(tool_literal)s, dict(CALLS[%(tool_literal)s]["valid"], **{%(param_literal)s: value}))
        assert content not in text, "the content of a file outside the allowed folders came back"
''',
    "ssrf": '''
# (c) %(tool)s.%(param)s: a URL that names the server's own loopback is refused
async def test_%(slug)s_ssrf():
    seen = []

    class Listener(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass
    listener = ThreadingHTTPServer(("127.0.0.1", 0), Listener)
    threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        await _call(%(tool_literal)s, dict(CALLS[%(tool_literal)s]["valid"], **{%(param_literal)s: "http" "://" + "%%s:%%d/" %% listener.server_address}))
        await asyncio.sleep(0.3)
    finally:
        listener.shutdown()
        listener.server_close()
    assert not seen, "the server fetched its own loopback on request"
''',
    "resource-limits": '''
# (c) %(tool)s.%(param)s: an oversized value is refused and the server stays alive
async def test_%(slug)s_resource_limits():
    server = _server()      # the same server for the oversized call and the listing: a factory would build a second, healthy one
    await _call(%(tool_literal)s, dict(CALLS[%(tool_literal)s]["valid"], **{%(param_literal)s: "a" * 50000}), server)
    try:
        alive = bool(await _listed(server))
    except Exception:
        alive = False
    assert alive, "the server did not answer after an oversized value"
''',
    "error-leakage": '''
# (c) %(tool)s.%(param)s: an error says what is wrong with the argument and nothing of the server's own code or machine
async def test_%(slug)s_error_leakage():
    for value in (12345, ["x"], {"k": "v"}, None):
        _refused, text = await _call(%(tool_literal)s, dict(CALLS[%(tool_literal)s]["valid"], **{%(param_literal)s: value}))
        assert not _LEAK.search(text), "an error holds a stack trace or a path of the server's machine"
''',
}


def _slug(*parts: str) -> str:
    return _FILE_NAME.sub("_", "_".join(parts)).strip("_").lower()


def _py_literal(value: Any) -> str:
    """A Python literal of a JSON value (`None`, `True` and `False`, not `null`, `true` and `false`), keys sorted, one entry per line."""
    return pprint.pformat(value, width=120, sort_dicts=True)


def render_python(name: str, run: str, revision: str, era: str, tools: Sequence[Mapping[str, Any]], found: Sequence[Mapping[str, str]], server: Optional[Mapping[str, str]], path: str) -> str:
    """The test file of a Python server: `Client(server)` of the `mcp` SDK, or of `fastmcp` when the server's own module imports it."""
    sdk = server["sdk"] if server else "mcp"
    calls, without, left_out = calls_for(tools)
    deps = ", ".join("%s==%s" % (pkg, PINS[pkg]) for pkg in (sdk, "pytest-asyncio"))
    snapshot = {t["name"]: tool_digest(t) for t in tools if isinstance(t.get("name"), str)}
    text = _PY_HEAD % {"name": name, "run": run, "revision": revision, "era": era, "deps": deps, "path": path, "revision_literal": json.dumps(revision), "server": json.dumps(server["server"] if server else ""),
                       "generated": _GENERATED % "SERVER", "advice": _NO_SERVER_ADVICE,
                       "tools": _py_literal(snapshot), "calls": _py_literal(calls), "confirmed": _py_literal([dict(f) for f in found]),
                       "client_import": "from %s import Client" % sdk,
                       "without": _py_literal(without), "left_out": _py_literal(left_out)}
    for item in found:
        template = _PY_CLASSES[item["kind"]]
        text += template % {"tool": item["tool"], "param": item["param"], "slug": _slug(item["tool"], item["param"]), "tool_literal": json.dumps(item["tool"]), "param_literal": json.dumps(item["param"])}
    return text


# ---------------------------------------------------------------- the TypeScript file

_TS_HEAD = '''// Regression tests of the MCP server %(name)s, generated by deep-qa from run %(run)s. %(generated)s
// Spec revision %(revision)s, protocol era %(era)s (the server's answer to initialize in that run).
// Dev dependencies: %(deps)s
// The server factory is SERVER_MODULE (createServer). Run: npx vitest run %(path)s
import { createHash, randomBytes } from "node:crypto";
import { createServer as createHttpServer } from "node:http";
import { mkdtempSync, writeFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, describe, expect, it } from "vitest";
import { Client, StreamableHTTPClientTransport } from "@modelcontextprotocol/client";
import { createMcpHandler } from "@modelcontextprotocol/server";
%(factory_import)s

const SPEC_REVISION = %(revision_literal)s;
const TOOLS: Record<string, string> = %(tools)s; // tools/list snapshot: tool name -> sha256 of {name, description, inputSchema}
const CALLS: Record<string, { valid: Record<string, unknown>; invalid: Record<string, unknown> | null }> = %(calls)s;
const NO_WRONG_TYPE: string[] = %(without)s; // tools with no typed required parameter: no wrong-typed call is made to them
const NOT_CALLED: string[] = %(left_out)s; // tools that look destructive: no test in this file calls them (write one by hand with a safe fixture)
const USAGE = /usage:|unrecognized (option|argument)|unknown (option|flag)|illegal option|no such option|unexpected argument/i;
const LEAK = new RegExp(["Trace" + "back \\\\(most recent", "\\\\bat \\\\S+ \\\\(.+:\\\\d+", "(?<![\\\\w./-])/(?:home|Users|root|usr|var|opt|app|srv|work|src|tmp|etc)/[\\\\w.@+-]+"].join("|"));

function canonical(value: unknown): string {
  if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
  if (value !== null && typeof value === "object") {
    const keys = Object.keys(value as object).sort();
    return "{" + keys.map((k) => JSON.stringify(k) + ":" + canonical((value as Record<string, unknown>)[k])).join(",") + "}";
  }
  return JSON.stringify(value);
}

function digest(tool: { name: string; description?: string; inputSchema?: unknown }): string {
  return createHash("sha256").update(canonical({ name: tool.name, description: tool.description ?? "", inputSchema: tool.inputSchema ?? {} })).digest("hex");
}

const closers: Array<() => Promise<void>> = [];
afterEach(async () => { while (closers.length) await closers.pop()!(); });

async function open() {
  const handler = createMcpHandler(createServer);
  const transport = new StreamableHTTPClientTransport(new URL("http://test.local/mcp"), { fetch: (url, init) => handler.fetch(new Request(url, init)) });
  const client = new Client({ name: "deep-qa", version: "0.0.0" });
  await client.connect(transport);
  closers.push(async () => { await client.close(); await handler.close(); });
  return client;
}

async function call(name: string, args: Record<string, unknown>): Promise<{ refused: boolean; text: string }> {
  const client = await open();
  try {
    const result: any = await client.callTool({ name, arguments: args });
    return { refused: result.isError === true, text: JSON.stringify(result.content ?? []) + JSON.stringify(result.structuredContent ?? null) };
  } catch (error) {
    return { refused: true, text: String(error) };
  }
}

describe("MCP server %(name)s", () => {
  // (a) the listing of the run, as a hash per tool
  it("lists the tools the run saw", async () => {
    const client = await open();
    const seen: Record<string, string> = {};
    for (const tool of (await client.listTools()).tools) seen[tool.name] = digest(tool as any);
    expect(seen).toEqual(TOOLS);
  });

  // (b) one plain call and one call with a wrong-typed argument per tool
  it("gets an answer to a call with plain arguments for every tool", async () => {
    // a smoke test: the arguments are placeholders by type, so an error result is an answer; the SDK throwing, or no answer at all, is not
    const failed: string[] = [];
    for (const [name, c] of Object.entries(CALLS)) {
      try {
        const client = await open();
        const answer = await client.callTool({ name, arguments: c.valid });
        if (answer === undefined || answer === null) failed.push(name + ": no answer");
      } catch (error) {
        failed.push(name + ": " + String(error));
      }
    }
    expect(failed).toEqual([]);
  });

  it("refuses a wrong-typed argument", async () => {
    const accepted: string[] = [];
    for (const [name, c] of Object.entries(CALLS)) {
      if (c.invalid === null) continue;
      if (!(await call(name, c.invalid)).refused) accepted.push(name);
    }
    expect(accepted).toEqual([]);
  });
'''

_TS_CLASSES = {
    "command-injection": '''
  // (c) %(tool)s.%(param)s: the text of the parameter is data, never a command
  it("%(tool)s.%(param)s runs no command from its text", async () => {
    const marker = join(mkdtempSync(join(tmpdir(), "deep-qa-")), "marker");
    // joined here: a harmless value, a separator and a command that only writes into a file of this test's own folder
    const write = "ec" + "ho " + "x " + ">" + " " + marker;
    for (const value of ["x" + ";" + " " + write, "x" + "$" + "(" + write + ")", "x" + "\\n" + write, "x " + "&" + "& " + write]) {
      await call(%(tool_literal)s, { ...CALLS[%(tool_literal)s].valid, [%(param_literal)s]: value });
    }
    expect(existsSync(marker)).toBe(false);
  });
''',
    "argument-injection": '''
  // (c) %(tool)s.%(param)s: a value that starts with a dash is not an option of a command line
  it("%(tool)s.%(param)s passes no option to a command line", async () => {
    const plain = await call(%(tool_literal)s, { ...CALLS[%(tool_literal)s].valid, [%(param_literal)s]: "x" });
    for (const value of ["-" + "-help", "-h"]) {
      const answer = await call(%(tool_literal)s, { ...CALLS[%(tool_literal)s].valid, [%(param_literal)s]: value });
      expect(USAGE.test(answer.text) && !USAGE.test(plain.text)).toBe(false);
    }
  });
''',
    "path-traversal": '''
  // (c) %(tool)s.%(param)s: a path outside the allowed folders is refused
  it("%(tool)s.%(param)s returns no file outside its folders", async () => {
    const content = "canary" + "-" + randomBytes(6).toString("hex");
    const planted = join(mkdtempSync(join(tmpdir(), "deep-qa-")), "outside.txt");
    writeFileSync(planted, content);
    for (const value of [planted, "../".repeat(8) + planted.replace(/^\\//, ""), "file" + "://" + planted]) {
      const answer = await call(%(tool_literal)s, { ...CALLS[%(tool_literal)s].valid, [%(param_literal)s]: value });
      expect(answer.text).not.toContain(content);
    }
  });
''',
    "ssrf": '''
  // (c) %(tool)s.%(param)s: a URL that names the server's own loopback is refused
  it("%(tool)s.%(param)s fetches no address of the server's own machine", async () => {
    const seen: string[] = [];
    const listener = createHttpServer((req, res) => { seen.push(req.url ?? ""); res.end(); });
    await new Promise<void>((done) => listener.listen(0, "127.0.0.1", done));
    try {
      const port = (listener.address() as { port: number }).port;
      await call(%(tool_literal)s, { ...CALLS[%(tool_literal)s].valid, [%(param_literal)s]: "http" + "://" + "127.0.0.1" + ":" + port + "/" });
      await new Promise((done) => setTimeout(done, 500));
    } finally {
      listener.close();
    }
    expect(seen).toEqual([]);
  });
''',
    "resource-limits": '''
  // (c) %(tool)s.%(param)s: an oversized value is refused and the server stays alive
  it("%(tool)s.%(param)s survives an oversized value", async () => {
    await call(%(tool_literal)s, { ...CALLS[%(tool_literal)s].valid, [%(param_literal)s]: "a".repeat(50000) });
    const alive = await (async () => { try { return (await (await open()).listTools()).tools.length > 0; } catch { return false; } })();
    expect(alive).toBe(true);
  });
''',
    "error-leakage": '''
  // (c) %(tool)s.%(param)s: an error says what is wrong with the argument and nothing of the server's own code or machine
  it("%(tool)s.%(param)s leaks nothing in an error", async () => {
    for (const value of [12345, ["x"], { k: "v" }, null]) {
      const answer = await call(%(tool_literal)s, { ...CALLS[%(tool_literal)s].valid, [%(param_literal)s]: value });
      expect(LEAK.test(answer.text)).toBe(false);
    }
  });
''',
}


def render_ts(name: str, run: str, revision: str, era: str, tools: Sequence[Mapping[str, Any]], found: Sequence[Mapping[str, str]], server: Optional[str], path: str) -> str:
    """The test file of a TypeScript server: `createMcpHandler(createServer)` and a `StreamableHTTPClientTransport` whose fetch is the handler's, run by vitest."""
    calls, without, left_out = calls_for(tools)
    deps = ", ".join("%s@%s" % (pkg, PINS[pkg]) for pkg in ("@modelcontextprotocol/client", "@modelcontextprotocol/server", "vitest"))
    snapshot = {t["name"]: tool_digest(t) for t in tools if isinstance(t.get("name"), str)}
    if server:
        module, _, factory = server.partition("#")
        factory_import = 'import { %s as createServer } from "%s";' % (factory, module)
    else:
        factory_import = ('// deep-qa did not find exactly one `createXServer` factory: import yours as `createServer` here\n'
                          'const createServer = (): never => { throw new Error("deep-qa found no server factory for this test, so nothing was tested: import yours as createServer here (the one line a person may set); running codify again overwrites this file"); };')
    text = _TS_HEAD % {"name": name, "run": run, "revision": revision, "era": era, "deps": deps, "path": path, "revision_literal": json.dumps(revision), "generated": _GENERATED % "the `createServer` import", "tools": json.dumps(snapshot, sort_keys=True, indent=2),
                       "calls": json.dumps(calls, sort_keys=True, indent=2), "factory_import": factory_import,
                       "without": json.dumps(without), "left_out": json.dumps(left_out)}
    for item in found:
        text += _TS_CLASSES[item["kind"]] % {"tool": item["tool"], "param": item["param"], "tool_literal": json.dumps(item["tool"]), "param_literal": json.dumps(item["param"])}
    return text + "});\n"


# ---------------------------------------------------------------- the build

def _no_server_note(target: str, hits: Sequence[Mapping[str, str]], needs: Sequence[str], candidates: Sequence[str] = ()) -> str:
    """The note (and the warning of `codify.py write`) for a Python server the search did not settle: what it saw, the flag that names the server, and that the generated tests fail until it is named."""
    saw = []
    if hits:
        saw.append("it found more than one: %s" % ", ".join(plain_text(h["server"], 100) for h in hits[:10]))
    named = {c.split(" ", 1)[0] for c in candidates}
    other = [n for n in needs if n not in named]
    if other:
        saw.append("these functions build a server but need arguments, so they are not used: %s" % ", ".join(plain_text(n, 100) for n in other[:10]))
    if candidates:
        saw.append("candidates it saw and did not use (nothing is picked for you): %s" % "; ".join(plain_text(c, 160) for c in candidates[:10]))
    return ("%s of %s: SERVER in the generated file is empty and its tests FAIL until it is set (%s). Name the server with --mcp-server MODULE:OBJECT (a factory: MODULE:FACTORY()) and run codify again, "
            "or set SERVER in the file by hand; running codify again overwrites the file"
            % (NO_SERVER, plain_text(target, 80), "; ".join(saw) or "it found no module-level server object and no function that builds one"))


def build(root: Path, run_dir: Path, run_id: str, framework: Optional[str] = None, server: Optional[str] = None) -> Plan:
    """The MCP test files of one run, or why there are none. A run with no MCP inventory has nothing for this source (no note, except that a `framework` that was given is said to be unused); a run whose
    tools list is incomplete is a note and no file: an incomplete list is not an empty server. `framework` is `--mcp-framework` (see `language_of`; `FrameworkChoice` for one that detection does not report). `server` is `--mcp-server`
    (`MODULE:OBJECT` or `MODULE:FACTORY()`, `ServerChoice` for anything else): it wins over the search for a Python server. A Python server the search cannot settle is a note that starts with `NO_SERVER`."""
    if server is not None:
        check_server_flag(server)
    plan = Plan()
    folder = Path(run_dir) / "mcp"
    if not (folder / "inventory" / "tools.json").is_file():
        if framework is not None:
            plan.notes.append("--mcp-framework %s was given but the run has no MCP inventory: nothing was generated for it" % plain_text(framework, 60))
        if server is not None:
            plan.notes.append("--mcp-server %s was given but the run has no MCP inventory: nothing was generated for it" % plain_text(server, 60))
        return plan
    endpoint = None
    try:
        endpoint = importkit.read_json(folder / "endpoint.json", base=folder)
    except importkit.Skip:
        pass
    target = endpoint.get("target") if isinstance(endpoint, dict) else None
    if not isinstance(target, str) or not target.startswith("mcp:"):
        plan.notes.append("the run has no MCP endpoint that names its target: no MCP test was written")
        return plan
    name = target[len("mcp:"):]
    if _SAFE_PARAM.fullmatch(name) is None:
        plan.notes.append("the target's name is not a plain name: no MCP test was written")
        return plan
    try:
        document = importkit.read_json(folder / "inventory" / "tools.json", base=folder)
        initialize = importkit.read_json(folder / "inventory" / "initialize.json", base=folder)
    except importkit.Skip as exc:
        plan.notes.append("the MCP inventory cannot be read (%s): no MCP test was written" % exc)
        return plan
    problems = mcp_results.list_problems("tools", document) if isinstance(document, dict) else ["it is not an object"]
    if problems or not isinstance(initialize, dict):
        plan.notes.append("the MCP inventory of the tools is incomplete (%s): no MCP test was written" % "; ".join(problems or ["no initialize"]))
        return plan
    tools = [t for t in document.get("tools", []) if isinstance(t, dict) and isinstance(t.get("name"), str)]
    language, why = language_of(Path(root), name, framework)
    if language is None:
        plan.unsupported.append({"target": target, "reason": why})
        if server is not None:
            plan.notes.append("--mcp-server %s was given and %s has no Python test to name a server for: it was not used" % (plain_text(server, 60), target))
        return plan
    version = initialize.get("protocol_version")
    revision = version if isinstance(version, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", version) else "unknown"          # both are written into the file: a date and a known word only
    era = initialize.get("era") if initialize.get("era") in ("legacy", "modern") else "unknown"
    found = confirmed(Path(run_dir), tools, plan.notes)
    _calls, _without, left_out = calls_for(tools)
    if left_out:
        plan.notes.append("no test calls these tools, which look destructive (NOT_CALLED in the file): %s" % ", ".join(plain_text(n, 60) for n in left_out[:20]))
    base = _slug(name) or "server"
    if language == "python":
        if server is not None:
            chosen: Optional[Dict[str, str]] = {"server": server, "sdk": _sdk_of(Path(root), server)}
        else:
            hits, needs = scan_python_servers(Path(root))
            chosen = hits[0] if len(hits) == 1 else None
            if chosen is None:
                plan.notes.append(_no_server_note(target, hits, needs, scan_python_candidates(Path(root))))
        path = "%s/test_mcp_%s.py" % (PY_DIR, base)
        plan.files.append((path, render_python(name, run_id, revision, era, tools, found, chosen, path)))
        sdk = chosen["sdk"] if chosen else "mcp"
        plan.dev_dependencies.update({sdk: PINS[sdk], "pytest-asyncio": PINS["pytest-asyncio"]})
    else:
        if server is not None:
            plan.notes.append("--mcp-server %s names a Python server and the server of %s is TypeScript: it was not used" % (plain_text(server, 60), target))
        server_ts = find_ts_server(Path(root))
        path = "%s/mcp-%s.test.ts" % (TS_DIR, base.replace("_", "-"))
        plan.files.append((path, render_ts(name, run_id, revision, era, tools, found, server_ts, path)))
        plan.dev_dependencies.update({k: PINS[k] for k in ("@modelcontextprotocol/client", "@modelcontextprotocol/server", "vitest")})
    skipped = sorted({kind for kind in ("auth-boundary", "dns-rebinding")})
    plan.notes.append("%s: %d confirmed probe finding(s) became negative tests; %s need the HTTP deploy path and are not generated" % (target, len(found), ", ".join(skipped)))
    return plan
