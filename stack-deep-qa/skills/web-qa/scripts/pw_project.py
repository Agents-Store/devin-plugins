"""The Playwright spec project of one run: `runs/<run>/web/project/` with `specs/` and `results/`.

`init` writes the browser policy, copies the fixture, the policy module and the config from `assets/` and links
`node_modules` to the provisioned `web-node` install (it warns when it replaces another base URL of the run, and names the skipped scope targets when it refuses `--base`). `test` runs one flow's spec through the guard at the
flow's class, up to N attempts. The attempts of a flow above observe share the sandbox's state and it warns; only `--reset-between` runs
`sandbox.py reset` between them (it removes every tool container of the run, which the orchestrator owns), and it refuses with exit 4 while a
heavy scanner of the run holds `scanner.lock`, before it resets or runs anything, and otherwise holds that lock itself for the whole series
(named `pw-project-reset`; released on every exit path). It prints
`{"attempts": [{"n", "exit", "report", "log"}]}`. The exit code is the verdict when the attempts ran: 0 when every attempt passed, 1 when at
least one failed (a `verdict:` line says which, on stderr). The attempts are numbered after the newest result of the flow (`results/<flow>-<n>.json`, `.log`
and `test-results/<flow>-<n>/`), so a second call never overwrites the first; `--first-attempt N` names the first number (a number that has a result is
refused), and `--reset-between` resets before every attempt after the first of the call. `--timeout SECONDS` is passed to Playwright (its own default is 30 s
a test). Before it
runs anything it refuses (exit 2) a spec, or a helper under `specs/`, whose code reaches around the browser
policy: it takes `request`, `browser` or `playwright` from the test arguments, or uses `.request`, `.browser()`,
`newContext(`, `launch(`, `launchPersistentContext(` or `connectOverCDP(`; it imports anything but the deep-qa
fixture, a helper inside `specs/` or a Node builtin that cannot reach the network (`@playwright/test` included;
`import type` is allowed), loads a module with a non-literal `require(` or `import(`, or calls Node's global `fetch`,
`XMLHttpRequest` or `new WebSocket(` outside the first argument of `page.evaluate` and its relatives, or names `process`
(other than `process.env`), `module`, `eval`, `Function`, `getBuiltinModule`, `binding`, `createRequire` or `import.meta`; it uses `require`
or `fetch` as a value, a computed member of `globalThis` or `global`, or `globalThis` or `global` as a value, or takes a builtin that
reaches a file, a process or a socket whole (`import * as`, a default import, `require('fs')`, `import('node:fs')` of `fs`, `child_process`,
`net`, `http`, `https`, `dgram`, `worker_threads`, `vm`). The spec filter given to Playwright is the exact path, anchored. The scan
skips comments and string text; it is a small scanner, not a parser, and a lint for honest mistakes, not a boundary: a spec runs as Node on
the controller host. What limits it is its environment, built by `spec_environment` (`PATH`, `LANG`, `LC_ALL`, `TZ`, a fresh `HOME` under
the run's `web/home/`, `PLAYWRIGHT_BROWSERS_PATH`, the `DEEP_QA_*` names a spec reads, the `DEEP_QA_DATA_*` hand-over names, and the
`${VAR}` names `scope.yml` references, as the file stands on disk, confirmed or not (on Claude Code the guard hook asks the human before any change to it; on other agents nothing asks): nothing else of the controller's, and never a name only a flow's step carries), and a target you do not trust belongs on a rented Docker host. After the scan
`test` also refuses (exit 2, naming the file) a project whose copied files (`ASSET_FILES`, `package.json`) differ from `assets/` by SHA-256, whose
`node_modules` is not the link to the provisioned install, that holds a link under `specs/` or a file outside `specs/`, `results/`,
`test-results/` and `heal/`; `init` restores the copies. Before the first attempt it writes one ledger note on the web surface,
`{"spec_files": {"<path under the project>": "<SHA-256 of the bytes the scan read>"}}`, for the spec and every helper it read. After each attempt
the fixture's `network.har` loses the values of its Authorization, Proxy-Authorization, Cookie and Set-Cookie headers (and a few other
credential headers) and of every cookie. When the guard asks for an approval or refuses to start the spec, the loop stops and that exit code (3, 4 or 125) is
returned. Other exit codes: 1 an attempt failed, 2 usage, 4 a tool is not installed or the base URL is outside the scope, 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import base64
import binascii
import hashlib
import json
import os
import posixpath
import re
import shutil
import stat
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import LedgerNoteError, guard_argv, note, paths, read_json, write_json_atomic  # noqa: E402
import flows  # noqa: E402
import origins  # noqa: E402
import provision  # noqa: E402
import qa_guard  # noqa: E402
import scanrun  # noqa: E402
import scope as scope_module  # noqa: E402
import secrets_scrub  # noqa: E402

ASSETS = _HERE.parent / "assets"
ASSET_FILES = ("playwright.config.ts", "deep-qa-fixture.ts", "policy.ts")
PACKAGE_JSON = {"private": True}
PACKAGE_JSON_TEXT = json.dumps(PACKAGE_JSON, indent=2) + "\n"        # the bytes `init` writes (write_json_atomic's format) and `test` expects
PROJECT_FOLDERS = ("specs", "results", "test-results", "heal")      # the only folders of the spec project besides the node_modules link
META_SCHEMA = "deep-qa/web-project@1"
META_FILE = "project.json"
DEFAULT_ATTEMPTS = 3
MAX_ATTEMPTS = 10
MAX_ATTEMPT_NUMBER = 99                     # the highest number an attempt is given (`--first-attempt` is 1 to this)
MAX_TIMEOUT_SECONDS = 1800
RESET_HOLDER = "pw-project-reset"           # what the scanner lock names while `test --reset-between` runs (a tool name in the shape `scanrun` shows)
ATTEMPT_TIMEOUT = 1800.0
MAX_LOG_BYTES = 262144
MAX_SPEC_BYTES = 2097152
MAX_HAR_BYTES = 64 * 1024 * 1024
MAX_SCOPE_READ = 1024 * 1024
# the environment of the spec child (ruling C1): these names of the controller's, the few `DEEP_QA_*` names a spec reads, the hand-over
# names under `SPEC_ENV_PREFIX`, and the `${VAR}` names the scope file references as it stands on disk (`pw_project.py` does not check that the owner confirmed it); nothing else of the controller's
# environment reaches a spec. The `DEEP_QA_*` names are an allow-list, not a deny-list: the plugin's own secrets and key paths
# (`DEEP_QA_LEASE*`, `DEEP_QA_KVM_SSH`, `DEEP_QA_MAC_SSH`, `DEEP_QA_MAC_SUDO_PASSWORD`, `DEEP_QA_SSH_KEY`, ...) never match it, and a name the
# plugin adds later is withheld until it is listed here. Data the agent writes (a flow's steps) names nothing: it never widens the list.
SPEC_ENV_NAMES = ("PATH", "LANG", "LC_ALL", "TZ")
SPEC_ENV_DEEP_QA = ("DEEP_QA_POLICY", "DEEP_QA_BASE_URL", "DEEP_QA_ACTION_TIMEOUT_MS", "DEEP_QA_MAIL_LINK_FILE")
SPEC_ENV_PREFIX = "DEEP_QA_DATA_"           # the one prefix an id or a path is handed to a spec under: `DEEP_QA_DATA_ORDER_ID`
HAR_SECRET_HEADERS = frozenset(("authorization", "proxy-authorization", "cookie", "set-cookie",
                                "x-csrf-token", "x-xsrf-token", "x-api-key", "x-auth-token"))
SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
PW_EXIT_CODES = (3, 4, 125)                  # the guard's ask (3), deny or unavailable (4) and refusal (125), as a wrapped Playwright run ends
NODE_TOOL, BROWSER_TOOL = "web-node", "playwright-chromium"
NODE_BIN = Path("node_modules") / ".bin" / "playwright"

RUNNER = provision.RUNNER            # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)


class Refused(Exception):
    """A command that cannot run: carries the exit code."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


def _warn(text: str) -> None:
    sys.stderr.write("%s\n" % text)


def _web_dir(root: Path, run_id: str) -> Path:
    return paths.run_dir(root, run_id) / "web"


def _need_run(root: Path, run_id: str) -> Path:
    folder = paths.run_dir(root, run_id)
    if not folder.is_dir():
        raise Refused("no such run: %s" % run_id)
    return folder


def _node_install(environ: Mapping[str, str]) -> Path:
    try:
        lock = provision.load_lock()
        directory = provision.install_dir(NODE_TOOL, lock, environ)
    except (provision.IntegrityError, ValueError) as exc:
        raise Refused("tools.lock.json: %s" % exc, 5)
    if not (directory / NODE_BIN).is_file() or not (directory / "node_modules" / "@playwright" / "test").is_dir():
        raise Refused("%s is not installed: run provision.py install --tool %s --yes" % (NODE_TOOL, NODE_TOOL), 4)
    return directory


def _browsers_path(environ: Mapping[str, str]) -> Path:
    return provision.install_dir(BROWSER_TOOL, provision.load_lock(), environ)


# ---------------------------------------------------------------- init

def cmd_init(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    root = args.root_path
    _need_run(root, args.run)
    install = _node_install(environ)
    try:
        _policy_file, _config, policy = origins.write_policy(root, args.run, environ)
    except origins.StateError as exc:
        raise Refused(str(exc), 5)
    web = _web_dir(root, args.run)
    if not origins.allowed(policy, args.base):
        skipped = [str(item.get("target")) for item in policy.get("skipped", [])][:10]
        raise Refused("--base %s is outside the scope's browser origins%s" % (
            args.base, "; skipped scope targets: %s" % ", ".join(skipped) if skipped else ""), 4)
    try:
        earlier = read_json(web / META_FILE, None)
    except ValueError:
        earlier = None
    if isinstance(earlier, dict) and isinstance(earlier.get("base_url"), str) and earlier["base_url"] != args.base:
        _warn("warning: this run's spec project had base URL %s and now has %s: one spec project has one base URL; a spec for a second "
              "origin writes the absolute URL (the policy allows every scope origin)" % (earlier["base_url"], args.base))
    project = web / "project"
    (project / "specs").mkdir(parents=True, exist_ok=True)
    (project / "results").mkdir(exist_ok=True)
    for name in ASSET_FILES:
        shutil.copyfile(str(ASSETS / name), str(project / name))
    write_json_atomic(project / "package.json", PACKAGE_JSON)
    link = project / "node_modules"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(install / "node_modules")
    write_json_atomic(web / META_FILE, {"schema": META_SCHEMA, "base_url": args.base})
    sys.stdout.write("%s\n" % project)
    return 0


# ---------------------------------------------------------------- test

def _meta(web: Path) -> dict:
    try:
        meta = read_json(web / META_FILE, None)
    except ValueError:
        raise Refused("web/%s is unreadable" % META_FILE, 5)
    if meta is None:
        raise Refused("this run has no spec project: run pw_project.py init first")
    if not isinstance(meta, dict) or meta.get("schema") != META_SCHEMA or not isinstance(meta.get("base_url"), str):
        raise Refused("web/%s is not %s" % (META_FILE, META_SCHEMA), 5)
    return meta


def _find_flow(run_dir: Path, flow_id: str) -> dict:
    try:
        document = flows.load(run_dir)
    except ValueError as exc:
        raise Refused(str(exc), 5)
    for flow in document["flows"]:
        if flow["id"] == flow_id:
            return flow
    raise Refused("no such flow: %s" % flow_id)


def _spec_path(flow: dict) -> str:
    spec = flow.get("spec") or "specs/%s.spec.ts" % flow["id"]
    if not isinstance(spec, str) or spec.startswith("/") or "\\" in spec:
        raise Refused("the flow's spec must be a path under specs/")
    parts = spec.split("/")
    if ".." in parts or parts[0] != "specs":
        raise Refused("the flow's spec must be a path under specs/")
    return spec


# ---------------------------------------------------------------- the spec scan

_REGEX_AFTER = re.compile(r"(?:[(,=:\[!&|?{};]|\b(?:return|typeof|case|in|of|delete|void|throw|new|else|do))$")
_NAMES_BANNED = ("request", "browser", "playwright")
_KEYS_BANNED = ("request", "browser", "newContext", "launch", "launchPersistentContext", "connectOverCDP",
                "process", "module", "eval", "Function", "getBuiltinModule", "binding", "createRequire")
_CALLS_BANNED = ("newContext", "launch", "launchPersistentContext", "connectOverCDP")
# Node-side ways to a network or a process that the browser policy does not see (security review M3): the `process` global
# (except reading `process.env`), `module`, `eval`, `Function`, `getBuiltinModule`, `binding`, `createRequire` and `import.meta`
_NODE_ESCAPE_NAMES = ("module", "eval", "Function", "getBuiltinModule", "binding", "createRequire")
_PROCESS_NOT_ENV = re.compile(r"\bprocess\b(?!\s*\.\s*env\b)")
_IMPORT_META = re.compile(r"\bimport\s*\.\s*meta\b")
_PATTERN_ARGS = re.compile(r"[(,]\s*\{([^{}]*)\}\s*[):=,]")
_PATTERN_ASSIGNED = re.compile(r"\{([^{}]*)\}\s*=(?![=>])")


class _Code:
    """The code of a TypeScript or JavaScript file with comments and string text blanked out; template
    expressions (`${...}`) stay code. `keys` holds string literals written as `[...]` property keys. Each string
    or template leaves the marker `\\x01N\\x02` in the code; `strings[N]` is its text, or None for a template that
    has expressions."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.out: List[str] = []
        self.keys: List[str] = []
        self.strings: List[Optional[str]] = []
        self.end = self.run(0, False)

    def tail(self) -> str:
        return "".join(self.out[-24:]).rstrip()

    def run(self, i: int, in_expression: bool) -> int:
        text, n, depth = self.text, len(self.text), 0
        while i < n:
            c, nxt = text[i], text[i + 1:i + 2]
            if c == "/" and nxt == "/":
                i = text.find("\n", i)
                i = n if i < 0 else i
                self.out.append(" ")
            elif c == "/" and nxt == "*":
                i = text.find("*/", i + 2)
                i = n if i < 0 else i + 2
                self.out.append(" ")
            elif c in "'\"":
                j = i + 1
                while j < n and text[j] != c and text[j] != "\n":
                    j += 2 if text[j] == "\\" else 1
                if self.tail().endswith("["):
                    self.keys.append(text[i + 1:j])
                self.mark(text[i + 1:j])
                i = j + 1
            elif c == "`":
                i = self.template(i + 1)
            elif c == "/" and (not self.tail() or _REGEX_AFTER.search(self.tail())):
                j, in_class = i + 1, False
                while j < n and text[j] != "\n" and (in_class or text[j] != "/"):
                    if text[j] == "\\":
                        j += 1
                    elif text[j] == "[":
                        in_class = True
                    elif text[j] == "]":
                        in_class = False
                    j += 1
                self.out.append(" ")
                i = j + 1
            else:
                if in_expression and c == "}" and depth == 0:
                    return i + 1
                depth += 1 if c == "{" else -1 if c == "}" else 0
                self.out.append(c)
                i += 1
        return n

    def template(self, i: int) -> int:
        text, n, start = self.text, len(self.text), i
        plain = True
        while i < n and text[i] != "`":
            if text[i] == "\\":
                i += 2
            elif text[i] == "$" and text[i + 1:i + 2] == "{":
                plain = False
                self.out.append(" ( ")
                i = self.run(i + 2, True)
                self.out.append(" ) ")
            else:
                i += 1
        if plain and self.tail().endswith("["):
            self.keys.append(text[start:i])
        self.mark(text[start:i] if plain else None)
        return i + 1

    def mark(self, content: Optional[str]) -> None:
        self.out.append(" \x01%d\x02 " % len(self.strings))
        self.strings.append(content)


_MARKER = r"\x01(\d+)\x02"
_FROM = re.compile(r"\bfrom\s*" + _MARKER)
_SIDE_EFFECT = re.compile(r"\bimport\s*" + _MARKER)
_LOAD = re.compile(r"(?<![\w$.])(?:require|import)\s*\(")
_LITERAL_ARGUMENT = re.compile(r"\s*" + _MARKER + r"\s*[,)]")
_HEAD = re.compile(r"\b(?:import|export)\b")
_TYPE_ONLY = re.compile(r"(?:import|export)\s+type\s+(?:[{*]|(?!from\b)[A-Za-z_$])")
_IN_BROWSER = re.compile(r"\.\s*(?:evaluate|evaluateHandle|addInitScript|evaluateAll|\$eval|\$\$eval|waitForFunction)"
                         r"\s*(?:<[^()]*>)?\s*\(")
_NODE_GLOBALS = ((re.compile(r"(?<![\w$.])fetch\s*\("), "fetch("),
                 (re.compile(r"(?<![\w$.])fetch\b(?!\s*\()"), "fetch (used as a value)"),
                 (re.compile(r"\b(?:globalThis|global)\s*\.\s*fetch\b"), "globalThis.fetch"),
                 (re.compile(r"\bXMLHttpRequest\b"), "XMLHttpRequest"),
                 (re.compile(r"\bnew\s+WebSocket\s*\("), "new WebSocket("))
# Bypass forms of the literal-token checks (final review, ruling C2): `require` or `fetch` used as a value (`const r = require`,
# `(0, require)(...)`, `[require][0](...)`), computed member access on `globalThis` and `global` (`process[` is the `process` rule's) and a
# `globalThis` or `global` taken as a value; and the whole-module forms of the Node builtins that reach a file, a process or a socket
_REQUIRE_VALUE = re.compile(r"(?<![\w$.])require\b(?!\s*\()")
_GLOBAL_COMPUTED = re.compile(r"(?<![\w$.])(globalThis|global)\s*\[")
_GLOBAL_VALUE = re.compile(r"(?<![\w$.])(globalThis|global)\b(?!\s*(?:\.\s*[A-Za-z_$]|\[))")
_STAR_IMPORT = re.compile(r"\b(?:import|export)\s*\*(?:\s*as\s+[\w$]+)?\s*from\s*" + _MARKER)
_DEFAULT_IMPORT = re.compile(r"\bimport\s+(?!type\b)(?![{*])[A-Za-z_$][\w$]*\s*(?:,[^;]*?)?\s*from\s*" + _MARKER)
NAMESPACE_MODULES = frozenset(("fs", "child_process", "net", "http", "https", "dgram", "worker_threads", "vm"))
FIXTURE_MODULES = ("deep-qa-fixture", "deep-qa-fixture.ts", "deep-qa-fixture.js")
NODE_NETWORK = frozenset(("http", "https", "http2", "net", "tls", "dgram", "dns", "child_process", "worker_threads",
                          "cluster", "vm", "inspector", "module", "process", "v8"))
NODE_BUILTINS = frozenset((
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto", "dgram",
    "diagnostics_channel", "dns", "domain", "events", "fs", "http", "http2", "https", "inspector", "module", "net",
    "os", "path", "perf_hooks", "process", "punycode", "querystring", "readline", "repl", "stream", "string_decoder",
    "sys", "timers", "tls", "trace_events", "tty", "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib"))
NODE_PREFIXED_ONLY = frozenset(("test", "sea", "sqlite"))


def _clip(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text[:80])


def _module_problem(source: str, directory: str) -> Optional[str]:
    """Why a spec may not import `source` (None when it may). `directory` is the importing file's folder
    relative to the project, as posix text. Allowed: the deep-qa fixture, a relative path that stays inside
    specs/, and a Node builtin that cannot open a network connection or a process."""
    if source.startswith("./") or source.startswith("../") or source in (".", ".."):
        resolved = posixpath.normpath(posixpath.join(directory, source))
        if resolved in FIXTURE_MODULES or resolved == "specs" or resolved.startswith("specs/"):
            return None
        return "import of '%s' (a path outside specs/ that is not the deep-qa fixture)" % _clip(source)
    name = source[5:] if source.startswith("node:") else source
    base = name.split("/", 1)[0]
    if base in NODE_NETWORK:
        return "import of '%s' (a Node module that can reach the network or start a process)" % _clip(source)
    if base in NODE_BUILTINS or (source.startswith("node:") and base in NODE_PREFIXED_ONLY):
        return None
    return "import of '%s'" % _clip(source)


def _first_argument(code: str, start: int) -> Tuple[int, int]:
    """The span of the first call argument; `start` is just after the opening parenthesis."""
    depth, i = 0, start
    while i < len(code):
        c = code[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif c == "," and depth == 0:
            break
        i += 1
    return start, i


def _import_sources(scan: "_Code", code: str) -> Tuple[List[Tuple[int, str]], Optional[str]]:
    """The literal module names a file imports or requires, with their positions, and the first `require(` or `import(`
    whose argument is not a literal (its token, else None). `import type` and `export type` are erased before anything runs."""
    sources: List[Tuple[int, str]] = []
    for found in _FROM.finditer(code):
        heads = list(_HEAD.finditer(code, 0, found.start()))
        if heads and _TYPE_ONLY.match(code, heads[-1].start(), found.start() + 4):
            continue
        sources.append((found.start(), scan.strings[int(found.group(1))] or ""))
    for found in _SIDE_EFFECT.finditer(code):
        sources.append((found.start(), scan.strings[int(found.group(1))] or ""))
    for found in _LOAD.finditer(code):
        literal = _LITERAL_ARGUMENT.match(code, found.end())
        if literal is None or scan.strings[int(literal.group(1))] is None:
            return sources, "non-literal %s" % code[found.start():found.end()].replace(" ", "")
        sources.append((found.start(), scan.strings[int(literal.group(1))] or ""))
    return sources, None


def _namespace_module(source: str) -> bool:
    """Whether `source` is one of the Node builtins (`NAMESPACE_MODULES`) that a spec may use only by the names it needs."""
    name = source[5:] if source.startswith("node:") else source
    return name.split("/", 1)[0] in NAMESPACE_MODULES


def _namespace_token(scan: "_Code", code: str) -> Optional[str]:
    """The first whole-module use of a builtin in `NAMESPACE_MODULES`: `import * as x from`, `import x from`, `require('x')` or
    `import('x')`. A named import (`import { readFileSync } from 'node:fs'`) is the way to use one."""
    hits: List[Tuple[int, str]] = []
    for kind, pattern in (("namespace import", _STAR_IMPORT), ("default import", _DEFAULT_IMPORT)):
        for found in pattern.finditer(code):
            source = scan.strings[int(found.group(1))] or ""
            if _namespace_module(source):
                hits.append((found.start(), "%s of '%s' (name what you need: import { readFileSync } from '%s')" % (kind, _clip(source), _clip(source))))
    for found in _LOAD.finditer(code):
        literal = _LITERAL_ARGUMENT.match(code, found.end())
        source = "" if literal is None else scan.strings[int(literal.group(1))] or ""
        if source and _namespace_module(source):
            hits.append((found.start(), "%s of '%s'" % ("dynamic import" if code.startswith("import", found.start()) else "require", _clip(source))))
    return min(hits)[1] if hits else None


def _module_token(scan: "_Code", code: str, directory: str) -> Optional[str]:
    sources, nonliteral = _import_sources(scan, code)
    if nonliteral is not None:
        return nonliteral
    for _position, source in sorted(sources):
        problem = _module_problem(source, directory)
        if problem is not None:
            return problem
    return _namespace_token(scan, code)


def _node_global_token(code: str) -> Optional[str]:
    """A global that sends a request from Node, outside the browser: it skips the routes, the WebSocket handler
    and the resolver rule. Inside the first argument of page.evaluate and its relatives the call runs in the page."""
    spans = []
    for found in _IN_BROWSER.finditer(code):
        spans.append(_first_argument(code, found.end()))
    hits = []
    for pattern, token in _NODE_GLOBALS:
        for found in pattern.finditer(code):
            if not any(a <= found.start() < b for a, b in spans):
                hits.append((found.start(), token))
    return min(hits)[1] if hits else None


def refused_token(text: str, directory: str = "specs") -> Optional[str]:
    """The first way `text` reaches around the browser policy, or None. Not a parser: it reads code with
    comments and string text skipped, so a name built at run time (`page['req' + 'uest']`) is not seen. It is a lint for
    honest mistakes and not a boundary: a spec runs as Node on the controller host with only the allow-listed environment
    of `spec_environment`, and a target you do not trust is tested in a session on a rented Docker host. `directory` is the
    folder of the file, relative to the project, for judging relative imports."""
    scan = _Code(text)
    code = "".join(scan.out)
    for key in scan.keys:
        if key in _KEYS_BANNED:
            return "[%r]" % key
    if re.search(r"\.\s*request\b(?!\s*\()", code):
        return ".request"            # the APIRequestContext property; `route.request()` and `response.request()` are calls
    if re.search(r"\.\s*browser\s*\(", code):
        return ".browser()"
    for name in _CALLS_BANNED:
        if re.search(r"\b%s\s*\(" % name, code):
            return "%s(" % name
    for pattern in (_PATTERN_ARGS, _PATTERN_ASSIGNED):
        for found in pattern.finditer(code):
            for part in found.group(1).split(","):
                name = re.split(r"[:=]", part.strip().lstrip("."))[0].strip()
                if name in _NAMES_BANNED:
                    return "destructured %s" % name
    return _node_escape_token(code) or _module_token(scan, code, directory) or _node_global_token(code)


def _node_escape_token(code: str) -> Optional[str]:
    """A name through which Node-side code reaches the network or a process, or None: `process` unless it is
    `process.env`, `import.meta`, `_NODE_ESCAPE_NAMES`, `require` as a value and `globalThis` or `global` as a value or with a
    computed member. The scan reads code, not strings or comments."""
    found = [(m.start(), "process") for m in _PROCESS_NOT_ENV.finditer(code)]
    found += [(m.start(), "import.meta") for m in _IMPORT_META.finditer(code)]
    found += [(m.start(), "require (used as a value)") for m in _REQUIRE_VALUE.finditer(code)]
    found += [(m.start(), "%s[ (computed member access)" % m.group(1)) for m in _GLOBAL_COMPUTED.finditer(code)]
    found += [(m.start(), "%s (used as a value)" % m.group(1)) for m in _GLOBAL_VALUE.finditer(code)]
    for name in _NODE_ESCAPE_NAMES:
        found += [(m.start(), name) for m in re.finditer(r"(?<![\w$])%s(?![\w$])" % name, code)]
    return min(found)[1] if found else None


def _plain_file(project: Path, relative: str) -> bool:
    """Whether `relative` (posix, under `project`) is a regular file reached without a link on the way."""
    current = project
    try:
        parts = relative.split("/")
        for index, part in enumerate(parts):
            current = current / part
            mode = os.lstat(str(current)).st_mode
            if stat.S_ISLNK(mode) or not (stat.S_ISREG(mode) if index == len(parts) - 1 else stat.S_ISDIR(mode)):
                return False
    except OSError:
        return False
    return True


def _resolve_helper(project: Path, base: str) -> Optional[str]:
    """The source file a relative import stands for: the path as written, a `.js` name for its `.ts` source, the path with
    one of the source suffixes, or the folder's `index` file; None when none is a plain file."""
    names = [base]
    stem = base.rsplit(".", 1)[0] if base.endswith((".js", ".jsx", ".mjs", ".cjs")) else None
    if stem is not None:
        names += [stem + suffix for suffix in (".ts", ".tsx", ".mts", ".cts")]
    names += [base + suffix for suffix in SOURCE_SUFFIXES] + [base + "/index" + suffix for suffix in SOURCE_SUFFIXES]
    for name in names:
        if _plain_file(project, name):
            return name
    return None


def spec_helpers(project: Path, spec: str, limit: int = 100) -> List[str]:
    """The helper files a spec needs, as posix paths under the project: every file under `specs/` that the spec imports by a
    relative path, and every one those import in turn (at most `limit`). The deep-qa fixture and the policy module are not
    helpers (the project copies them itself); a path outside `specs/`, a link and a file that does not exist are left out. The
    spec itself is not in the list. Used by `codify.py`, so that a committed spec keeps what it imports."""
    project = Path(project)
    found: List[str] = []
    queue = [spec]
    seen = {spec}
    while queue and len(found) < limit:
        current = queue.pop(0)
        if not _plain_file(project, current):
            continue
        with open(str(project / current), "rb") as handle:
            text = handle.read(MAX_SPEC_BYTES + 1).decode("utf-8", "replace")
        scan = _Code(text)
        sources, _nonliteral = _import_sources(scan, "".join(scan.out))
        for _position, source in sorted(sources):
            if not source.startswith(("./", "../")) and source not in (".", ".."):
                continue
            resolved = posixpath.normpath(posixpath.join(posixpath.dirname(current), source))
            if resolved in FIXTURE_MODULES or not resolved.startswith("specs/"):
                continue
            target = _resolve_helper(project, resolved)
            if target is None or target in seen or not target.startswith("specs/"):
                continue
            seen.add(target)
            found.append(target)
            queue.append(target)
            if len(found) >= limit:
                return sorted(found)
    return sorted(found)


def _scan_files(project: Path, spec: str) -> List[Path]:
    """The spec and the helpers beside it: every source file under specs/ that is not another flow's spec."""
    chosen = [project / spec]
    for path in sorted((project / "specs").rglob("*")):
        if path.is_file() and path.suffix in SOURCE_SUFFIXES and ".spec." not in path.name and path not in chosen:
            chosen.append(path)
    return [p for p in chosen if p.is_file()]


def scan_spec(project: Path, spec: str) -> Dict[str, str]:
    """Refuse (Refused, code 2) when the spec or a helper reaches around the browser policy. Returns the SHA-256 (hex) of the bytes
    the scan read, for the spec and every helper it read, by path relative to the project (posix)."""
    digests: Dict[str, str] = {}
    for path in _scan_files(project, spec):
        if path.stat().st_size > MAX_SPEC_BYTES:
            raise Refused("%s is larger than %d bytes" % (path.name, MAX_SPEC_BYTES))
        relative = path.relative_to(project)
        data = path.read_bytes()
        token = refused_token(data.decode("utf-8", "replace"), relative.parent.as_posix())
        if token is not None:
            raise Refused("%s reaches around the browser policy (%s): import test and expect from the deep-qa "
                          "fixture (deep-qa-fixture.ts) and drive the app through the page" % (relative, token))
        digests[relative.as_posix()] = hashlib.sha256(data).hexdigest()
    return digests


def check_spec(project: Path, spec: str) -> None:
    """Refuse (Refused, code 2) when the spec or a helper reaches around the browser policy."""
    scan_spec(project, spec)


def _sha256_file(path: Path) -> Optional[str]:
    """The SHA-256 (hex) of a regular file reached without a link, or None when it is not one or cannot be read."""
    try:
        if not stat.S_ISREG(os.lstat(str(path)).st_mode):
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def check_project(project: Path, install: Path) -> None:
    """Refuse (Refused, code 2) a spec project that is not the one `init` made: a copied file (the `ASSET_FILES` and
    `package.json`) that differs from `assets/` or is missing, a `node_modules` that is not the link to the provisioned install, a
    link inside `specs/`, or anything in the project folder but `specs/`, `results/`, `test-results/`, `heal/` and those. Playwright
    runs the config, the fixture and `package.json` on the host without the spec scan, so they must be the plugin's own bytes. The
    message names the file; `init` restores the copied files."""
    expected = {name: hashlib.sha256((ASSETS / name).read_bytes()).hexdigest() for name in ASSET_FILES}
    expected["package.json"] = hashlib.sha256(PACKAGE_JSON_TEXT.encode("utf-8")).hexdigest()
    for name, digest in expected.items():
        if _sha256_file(project / name) != digest:
            raise Refused("%s differs from the plugin's copy (or is missing): run pw_project.py init to restore the copied files" % name)
    link = project / "node_modules"
    try:
        points_there = stat.S_ISLNK(os.lstat(str(link)).st_mode) and os.readlink(str(link)) == str(install / "node_modules")
    except OSError:
        points_there = False
    if not points_there:
        raise Refused("node_modules is not the link to the provisioned %s install: run pw_project.py init to restore it" % NODE_TOOL)
    allowed = set(expected) | set(PROJECT_FOLDERS) | {"node_modules"}
    for name in sorted(os.listdir(str(project))):
        if name not in allowed:
            raise Refused("%s is in the spec project but is not one of its files (specs/, results/, test-results/, heal/ and the copied "
                          "files): remove it" % _clip(name))
        if name in PROJECT_FOLDERS and not stat.S_ISDIR(os.lstat(str(project / name)).st_mode):
            raise Refused("%s must be a folder, not a file or a link" % name)
    for here, dirs, files in os.walk(str(project / "specs"), followlinks=False):
        for name in sorted(dirs + files):
            if os.path.islink(os.path.join(here, name)):
                raise Refused("%s is a link: a spec project holds no links under specs/" % Path(here, name).relative_to(project).as_posix())


def _spec_filter(spec: str) -> str:
    """The test-file filter Playwright takes for `spec`: it reads the argument as a regular expression and tests it
    against each file's path, so the bare path would also match `a.spec.tsx` for `a.spec.ts`. Anchored at both ends."""
    return "(^|/)%s$" % re.escape(spec)


def _save_log(path: Path, out: str, err: str) -> None:
    text = secrets_scrub.scrub("%s\n%s" % (out, err))
    path.write_bytes(text.encode("utf-8", "replace")[:MAX_LOG_BYTES])


MAX_REPORT_BYTES = 32 * 1024 * 1024


def _scrub_bodies(node: object, changed: List[bool]) -> object:
    """The JSON of a Playwright report with the value pass applied inside every base64 `body` (an attachment such as the
    fixture's `deep-qa-oracles` carries its JSON that way, so a value in it never matches in the report's own text)."""
    if isinstance(node, list):
        return [_scrub_bodies(item, changed) for item in node]
    if not isinstance(node, dict):
        return node
    out = {}
    for key, value in node.items():
        if key == "body" and isinstance(value, str) and value:
            try:
                text = base64.b64decode("".join(value.split()), validate=True).decode("utf-8")
            except (binascii.Error, ValueError):
                text = None
            if text is not None:
                hidden = secrets_scrub.scrub_values(text)
                if hidden != text:
                    changed.append(True)
                    value = base64.b64encode(hidden.encode("utf-8")).decode("ascii")
        out[key] = _scrub_bodies(value, changed)
    return out


def _redact_har(document: object) -> bool:
    """Empty, in place, the values of the secret headers (`HAR_SECRET_HEADERS`) and of every cookie in a parsed HAR, request and
    response; the names, the URLs, the statuses and the other headers stay. True when something changed."""
    changed = False
    log = document.get("log") if isinstance(document, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    for entry in entries if isinstance(entries, list) else ():
        for side in (entry.get(k) for k in ("request", "response")) if isinstance(entry, dict) else ():
            if not isinstance(side, dict):
                continue
            for header in side.get("headers") if isinstance(side.get("headers"), list) else ():
                if (isinstance(header, dict) and isinstance(header.get("name"), str) and header["name"].lower() in HAR_SECRET_HEADERS
                        and header.get("value")):
                    header["value"] = ""
                    changed = True
            for cookie in side.get("cookies") if isinstance(side.get("cookies"), list) else ():
                if isinstance(cookie, dict) and cookie.get("value"):
                    cookie["value"] = ""
                    changed = True
    return changed


def _redact_hars(folder: Path, done: "secrets_scrub.ScrubReport") -> None:
    """Remove the secret header and cookie values from every `*.har` below `folder` (the fixture records them with the headers: only the
    values of the scope are known by name, a session cookie the app set is not). A HAR that cannot be parsed or rewritten is removed,
    never kept."""
    if not folder.is_dir() or folder.is_symlink():
        return
    for here, dirs, files in os.walk(str(folder), followlinks=False):
        dirs.sort()
        for name in sorted(files):
            path = Path(here) / name
            if not name.endswith(".har") or path.is_symlink():
                continue
            label = path.relative_to(folder).as_posix()
            try:
                if path.stat().st_size > MAX_HAR_BYTES:
                    raise ValueError("larger than %d bytes" % MAX_HAR_BYTES)
                document = json.loads(path.read_text(encoding="utf-8"))
                if _redact_har(document):
                    write_json_atomic(path, document)
                    done.record(label, "scrubbed")
            except (ValueError, OSError, RecursionError):
                outcome, why = secrets_scrub.remove(path, "its header values could not be removed")
                done.record(label, outcome, why)


def scrub_attempt(project: Path, flow: str, n: int, root: Path, run_id: str) -> "secrets_scrub.ScrubReport":
    """Hide the role and target secret values in what attempt `n` of `flow` left in the spec project: the JSON report (also
    inside its base64 bodies), the other files of `results/` and the attempt's own `test-results/<flow>-<n>/` (screenshots, the
    HAR the fixture records: its Authorization, Proxy-Authorization, Cookie and Set-Cookie values and its cookies are emptied first,
    whatever the scope names). A text file that holds a value is rewritten with `***`; a binary file that holds one, or a file too
    large to scrub, is removed and recorded as a ledger note of the run. A report whose bodies cannot be scrubbed (not JSON,
    over `MAX_REPORT_BYTES`, or a rewrite that failed) is removed too, never kept: a value inside a base64 body is the one
    case the plain-text pass cannot reach. A file that cannot be removed is in `failed`, and the caller stops."""
    project = Path(project)
    with secrets_scrub.active(root):
        done = secrets_scrub.ScrubReport()
        report_file = project / "results" / ("%s-%d.json" % (flow, n))
        if secrets_scrub.values_for(root) and report_file.is_file() and not report_file.is_symlink():
            try:
                if report_file.stat().st_size > MAX_REPORT_BYTES:
                    raise ValueError("larger than %d bytes" % MAX_REPORT_BYTES)
                document = json.loads(report_file.read_text(encoding="utf-8"))
                changed: List[bool] = []
                document = _scrub_bodies(document, changed)
                if changed:
                    write_json_atomic(report_file, document)
                    done.record("results/%s" % report_file.name, "scrubbed")
            except (ValueError, OSError, RecursionError):
                outcome, why = secrets_scrub.remove(report_file, "its attachment bodies could not be scrubbed")
                done.record("results/%s" % report_file.name, outcome, why)
        _redact_hars(project / "test-results" / ("%s-%d" % (flow, n)), done)
        done.extend(secrets_scrub.scrub_tree(project / "results", root))
        done.extend(secrets_scrub.scrub_tree(project / "test-results" / ("%s-%d" % (flow, n)), root))
    secrets_scrub.note_removed(root, run_id, "web", "playwright %s attempt %d" % (flow, n), done)
    return done


def _used_numbers(project: Path, flow: str) -> set:
    """The attempt numbers of `flow` that already left a report, a log or an output folder in the spec project."""
    found = set()
    pattern = re.compile(re.escape(flow) + r"-([1-9]\d*)(?:\.json|\.log)?")
    for folder in (project / "results", project / "test-results"):
        try:
            names = os.listdir(str(folder))
        except OSError:
            continue
        for name in names:
            match = pattern.fullmatch(name)
            if match:
                found.add(int(match.group(1)))
    return found


def _read_scope_text(root: Path) -> str:
    try:
        with open(str(paths.scope_file(root)), "rb") as handle:
            return handle.read(MAX_SCOPE_READ).decode("utf-8", "replace")
    except OSError:
        return ""


def referenced_names(root: Path) -> Set[str]:
    """The `${VAR}` names a spec may read besides the `DEEP_QA_*` ones: every name the scope file references as it stands on disk, whether or not the owner confirmed it (the roles'
    and the targets' own: the guard resolves the targets' from its environment and fails without them) except one that only an ownership
    token holds. Never a name that only a flow's steps carry: the flows are written by the agent, and a name taken from them would let
    the agent widen what the spec can read (`${SCW_SECRET_KEY}` in a step). Names only, never values."""
    names = set(scope_module.VAR_RE.findall(_read_scope_text(root)))
    try:
        scope = qa_guard.load_state(root).scope
    except Exception:                                  # a damaged scope has no roles to name: the guard refuses the run itself
        scope = None
    if scope is not None:
        held = {n for role in scope.roles for value in role.values() if isinstance(value, str) for n in scope_module.VAR_RE.findall(value)}
        tokens = {n for t in scope.targets if t.ownership is not None for n in scope_module.VAR_RE.findall(t.ownership.token)}
        names -= tokens - held
    return names


def spec_environment(environ: Mapping[str, str], names: Iterable[str], home: Path) -> Dict[str, str]:
    """The environment the spec child gets (ruling C1): `SPEC_ENV_NAMES`, the `SPEC_ENV_DEEP_QA` names, every `SPEC_ENV_PREFIX` name, the
    variables `names` (the scope's references) and a `HOME` of its own. Nothing else of the controller's environment: a spec reads
    `process.env` and may send what it finds to the app under test."""
    env = {name: environ[name] for name in SPEC_ENV_NAMES + SPEC_ENV_DEEP_QA if name in environ}
    env.update({name: value for name, value in environ.items() if name.startswith(SPEC_ENV_PREFIX)})
    env.update({name: environ[name] for name in names if name in environ})
    env["HOME"] = str(home)
    return env


def cmd_test(args: argparse.Namespace, environ: Mapping[str, str]) -> int:
    root = args.root_path
    run_dir = _need_run(root, args.run)
    web = _web_dir(root, args.run)
    project = web / "project"
    meta = _meta(web)
    if not project.is_dir():
        raise Refused("this run has no spec project: run pw_project.py init first")
    flow = _find_flow(run_dir, args.flow)
    if flow["surface"] != "web":
        raise Refused("flow %s is a %s flow, not a web flow" % (args.flow, flow["surface"]))
    attempts = args.attempts
    if attempts < 1 or attempts > MAX_ATTEMPTS:
        raise Refused("--attempts must be between 1 and %d" % MAX_ATTEMPTS)
    if args.first_attempt is not None and not 1 <= args.first_attempt <= MAX_ATTEMPT_NUMBER:
        raise Refused("--first-attempt must be between 1 and %d" % MAX_ATTEMPT_NUMBER)
    if args.timeout is not None and not 1 <= args.timeout <= MAX_TIMEOUT_SECONDS:
        raise Refused("--timeout must be between 1 and %d seconds" % MAX_TIMEOUT_SECONDS)
    used = _used_numbers(project, args.flow)
    first = args.first_attempt if args.first_attempt is not None else max(used or {0}) + 1       # a result is never overwritten: number after the newest
    taken = sorted(n for n in range(first, first + attempts) if n in used)
    if taken:
        raise Refused("results/%s-%d.json (or its log or output folder) exists: a result is never overwritten; omit --first-attempt to number "
                      "the attempts after the newest, or pick a free number" % (args.flow, taken[0]))
    if first + attempts - 1 > MAX_ATTEMPT_NUMBER:
        raise Refused("attempt numbers go up to %d: this flow has used %d; start a fresh run or a new flow id" % (MAX_ATTEMPT_NUMBER, max(used or {0})))
    spec = _spec_path(flow)
    if not (project / spec).is_file():
        _warn("warning: %s does not exist yet" % spec)
    spec_files = scan_spec(project, spec)
    install = _node_install(environ)
    check_project(project, install)
    browsers = _browsers_path(environ)
    if not browsers.is_dir():
        _warn("warning: %s is not installed: run provision.py install --tool %s --yes" % (BROWSER_TOOL, BROWSER_TOOL))
    policy_file = web / origins.POLICY_FILE
    if not policy_file.is_file():
        raise Refused("this run has no browser policy: run pw_project.py init first")
    cls, base = flow["class"], meta["base_url"]
    sandboxed = (run_dir / "env.json").exists()
    shared = cls != "observe" and attempts > 1
    resetting = shared and args.reset_between and sandboxed
    held: Optional[int] = None
    if resetting:                                  # the series holds the run's scanner lock from before the first reset to the last attempt
        try:
            held = scanrun.hold_scanner(root, args.run, RESET_HOLDER)
        except scanrun.Stop as exc:                # a held lock, a missing run or a lock file that cannot be used: the message says which; nothing was reset or run
            raise Refused("%s (--reset-between needs this run's scanner lock: nothing was reset or run)" % exc.message, 4)
    names = referenced_names(root)
    try:                                           # open at once: whatever raises from here on, the lock is let go
        if shared and args.reset_between and not sandboxed:
            _warn("warning: --reset-between has nothing to reset: the run has no sandbox; the attempts do not start from a clean state")
        if shared and not resetting:
            _warn("warning: flow %s is %s: its attempts share state%s" % (
                args.flow, cls, "" if args.reset_between else " (the sandbox is not reset between them; add --reset-between to reset it)"))
        if resetting:
            _warn("warning: --reset-between runs sandbox.py reset before every attempt after the first: it removes every tool container of the run "
                  "(a scanner, a canary, a proxy: the orchestrator owns them) and brings the sandbox up again")
        reset = [sys.executable, "-B", str(Path(provision.__file__).resolve().with_name("sandbox.py")),
                 "--root", str(root), "reset", "--run", args.run]
        done: List[Dict[str, object]] = []
        code = 0
        try:                                       # what the scan read, before the spec runs: the interface `codify.py` reads
            note(root, args.run, {"spec_files": spec_files}, surface="web")
        except LedgerNoteError as exc:
            raise Refused(exc.message, exc.code)
        for n in range(first, first + attempts):
            if n > first and resetting:
                reset_code, _out, err = RUNNER(reset, env=dict(environ), cwd=str(root), timeout=ATTEMPT_TIMEOUT)
                if reset_code != 0:
                    _warn("sandbox reset failed (exit %d): %s" % (reset_code, secrets_scrub.scrub(err.strip()[-300:])))
                    code = 4
                    break
            report = project / "results" / ("%s-%d.json" % (args.flow, n))
            home = web / "home" / ("%s-%d" % (args.flow, n))
            home.mkdir(parents=True, exist_ok=True, mode=0o700)
            env = spec_environment(environ, names, home)
            env.update({"DEEP_QA_POLICY": str(policy_file), "DEEP_QA_BASE_URL": base,
                        "PLAYWRIGHT_BROWSERS_PATH": str(browsers), "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report)})
            argv = guard_argv("--root", str(root), "run", "--target", base, "--class", cls, "--run", args.run,
                              "--flow", args.flow, "--surface", "web", "--", str(install / NODE_BIN), "test", _spec_filter(spec),
                              *(("--timeout", str(args.timeout * 1000)) if args.timeout is not None else ()),
                              "--config", str(project / "playwright.config.ts"),
                              # Playwright empties its output folder at the start of a run: one folder per flow and attempt keeps
                              # the screenshot of a failed spec until `pw_results.py` has copied it
                              "--output", str(project / "test-results" / ("%s-%d" % (args.flow, n))))
            status, out, err = RUNNER(argv, env=env, cwd=str(project), timeout=ATTEMPT_TIMEOUT)
            log = project / "results" / ("%s-%d.log" % (args.flow, n))
            _save_log(log, out, err)
            cleaned = scrub_attempt(project, args.flow, n, root, args.run)
            done.append({"n": n, "exit": status, "report": str(report) if report.is_file() else None, "log": str(log),
                         **cleaned.to_json()})
            if not cleaned.ok:
                _warn("could not hide a secret value in %s: stopping" % ", ".join(cleaned.failed[:3]))
                code = 5
                break
            if status in PW_EXIT_CODES:
                _warn("the guard did not run the spec (exit %d): %s" % (status, secrets_scrub.scrub(err.strip()[-300:])))
                code = status
                break
        failed = [str(a["n"]) for a in done if a["exit"] != 0]
        if code == 0:                                  # the command ran: the exit code is the verdict, as the JSON has it
            _warn("verdict: failed (%d of %d attempts failed: %s)" % (len(failed), len(done), ", ".join(failed)) if failed
                  else "verdict: passed (%d attempt%s)" % (len(done), "" if len(done) == 1 else "s"))
            code = 1 if failed else 0
        sys.stdout.write(json.dumps({"attempts": done}, indent=2) + "\n")
        return code
    finally:
        if held is not None:
            scanrun.locking.release(held)


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pw_project.py", description="The Playwright spec project of a run.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("init", help="create the spec project of a run")
    p.add_argument("--run", required=True)
    p.add_argument("--base", required=True, metavar="URL", help="the app's base URL, inside the scope")
    p.set_defaults(func=cmd_init)
    p = sub.add_parser("test", help="run one flow's spec through the guard")
    p.add_argument("--run", required=True)
    p.add_argument("--flow", required=True)
    p.add_argument("--attempts", type=int, default=DEFAULT_ATTEMPTS, metavar="N")
    p.add_argument("--first-attempt", type=int, metavar="N",
                   help="number the attempts from N (1 to %d) instead of after the newest result of the flow; a number that has a result is refused: nothing is overwritten" % MAX_ATTEMPT_NUMBER)
    p.add_argument("--timeout", type=int, metavar="SECONDS",
                   help="the test timeout of Playwright in seconds (1 to %d); without it Playwright's own 30 s a test stays" % MAX_TIMEOUT_SECONDS)
    p.add_argument("--reset-between", action="store_true",
                   help="reset the run's sandbox between attempts of a flow above observe (sandbox.py reset: it removes every tool container "
                        "of the run, which the orchestrator owns); without it the attempts share state and it warns")
    p.set_defaults(func=cmd_test)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    try:
        if not root.is_dir():
            raise Refused("--root is not a directory")
        paths.check_state_dir(root)
        with secrets_scrub.active(root):
            return int(args.func(args, os.environ))
    except Refused as exc:
        _warn(str(exc))
        return exc.code
    except paths.StateDirError as exc:
        _warn(str(exc))
        return 5
    except ValueError as exc:
        _warn(str(exc))
        return 2
    except OSError as exc:
        _warn("cannot read or write state: %s" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
