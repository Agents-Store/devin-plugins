"""The command layer of the mcp-qa surface: the bridge to the server under test, the Inspector inventory, a single call, the conformance suite and the teardown.

`up --run R --target mcp:NAME` brings the target of the confirmed scope up:

- a `stdio` server is started in its own container (`qa-<run>-mcp`, the image of its Compose service or the project's binary, `--network none`, the runner of `target_run`) with the
  pinned Node and `mcp-proxy` mounted read-only. `mcp-proxy --host <loopback> --port <BRIDGE_PORT> --server stream --upstreamProtocol <legacy|modern> -- <the target's own run>`
  serves it as Streamable HTTP on the loopback of THAT container's own network namespace, so the bridge is reachable from nowhere else. The Node tools (the Inspector, the
  conformance suite) run in their own containers that share that namespace (`--network container:qa-<run>-mcp`; `provision.node_argv`). An image with no glibc loader (musl, Alpine)
  cannot run the pinned Node: `up` says so and exits 4 (`unsupported`); the server is then reached through a transport `http` target, never by spawning it from the Inspector.
- an `http` server (a Compose service of the run's sandbox) is reached at a loopback port of the run's sandbox (the one `env.json` records), through the run's forwarder; nothing is started.

`runs/<run>/mcp/endpoint.json` is `{url, transport, container}`: the URL the tools are given and the container whose namespace they join.

`--role NAME` (`inventory`, `call`, `conformance`, and `mcp_probe.py run`; an http target only) presents the token of the scope role NAME (`token: ${VAR}`), read as every tool reads it (`common.role_token`: the environment first, the token the run's `api_cmd.py login` stored second), with the scheme word of the role's login recipe (`Bearer` without one). The Inspector's own `--header` is a word of its
command line, which every process of the machine can read, so the token never goes there: `role_session` starts `header_proxy.py` in `python-slim` as `qa-<run>-authproxy` in the endpoint's namespace
(`docker run -e VAR`, the name only; Docker takes the value from the environment of the guard child, where `bind_role` has put a token read from the store) and `--scheme WORD`, points the Inspector at its loopback port (`Ctx.call_url`) and removes it when the command ends.
Exit 2 for a stdio target, a role the scope lacks, a role with no `token`, a variable that is neither set nor stored and a value that cannot be a bearer token (the message names the role and the variable, never the value).

`inventory` asks the Inspector `initialize` once with `--protocol-era auto`, reads the protocol version that came back (`era_of`), and pins that era for every call after it, never `auto`
again (on a stdio server `auto` spawns the target a second time): `tools/list`, `resources/list`, `resources/templates/list` and `prompts/list`, each with `--format json`, following
`nextCursor`. `call` is one Inspector call (`tools/call` is `mutate`, a list or read method `observe`: the class is read from the real guard reader, `tools.inspector_class`). Every call
writes `runs/<run>/mcp/calls/<n>.json` (argv without values, exit, the sanitized result and counts); the raw bytes go only to `runs/<run>/mcp/quarantine/` (mode 0600). The inventory is
`runs/<run>/mcp/inventory/{initialize,tools,resources,prompts}.json`. `conformance --requirements 2026-07-28|2025-11-25` runs the official suite against the endpoint
(active-scan; one requirement set per run, the wire is chosen by it) and leaves `checks.json` files under `runs/<run>/mcp/conformance/<n>/`. `down` removes the run's target and Node
tool containers by label. `mcp_results.py` turns all of it into `MCP-` candidates.

Every action is `qa_guard.py run --target mcp:NAME --surface mcp --class <class>`: ownership, approvals and the scope's classes are the guard's decision. Classes: the start of the
target and the bridge `mutate`, the glibc probe and Inspector `initialize` and list calls `observe`, `tools/call` `mutate`, conformance `active-scan`. `--dry-run` prints the guard command
(one JSON list per line) and starts nothing; it creates the empty folders the mounts need (and, for a `binary` target, the run's copy of the file).

Exit codes: 0 ok, 2 usage, 3 / 4 / 124 / 125 / 126 / 127 the guard did not run the tool (4 also: a tool or image that is not installed, a target with no route, an unsupported image, a
server that cannot be reached or an era that does not fit it), 5 bad state. `call` exits 4 when it has no answer to read (`unparsed`, `output_too_large`, `era_mismatch`, `misspelled_flag`) and 0 otherwise:
exit 0 means a call file was written, not that the call worked, so its `status` must be read (`unreachable`, `stdio_down`, `auth` and `rate_limited` are data about the server that the probes read, and
`call` prints a hint for each on stderr).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import DEFAULT_SCHEME, GUARD_CODES, auth_scheme, guarded, image_present, loads_bounded, paths, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
import common  # noqa: E402
import header_proxy  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import importkit  # noqa: E402
import mcp_results  # noqa: E402
from masking import mask_text, plain_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import sandbox  # noqa: E402
import scanrun  # noqa: E402
import secrets_scrub  # noqa: E402
import target_run  # noqa: E402
import targets  # noqa: E402
import termtext  # noqa: E402
import tools  # noqa: E402

RUNNER = provision.RUNNER            # patchable, as in the other wrappers: runner(argv, *, env, cwd, timeout) -> (code, out, err)
SLEEP = time.sleep                   # patchable: the waits of the bridge's start and of the first call

SURFACE = "mcp"
BRIDGE_PORT = 6280                   # the port `mcp-proxy` listens on, on the loopback of the target's own network namespace
BRIDGE_PATH = "/mcp"
AUTHPROXY_PORT = 6282                # the header forwarder's loopback port in the endpoint's namespace (the bridge is BRIDGE_PORT, the canary listener 6281)
AUTHPROXY_POLLS = 3
AUTHPROXY_SCRIPT = "header_proxy.py"
_VAR_REF_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
TARGET_ROLE = "mcp"                  # the target's container is `qa-<run>-mcp` (`target_run.name`)
FORWARDER_ROLE = "fwd"
INSPECTOR, CONFORMANCE, PROXY = "inspector", "conformance", "mcp-proxy"
CONNECT_TIMEOUT_MS = 15000
INSPECTOR_TIMEOUT = 240.0
PROBE_TIMEOUT = 180.0
CONFORMANCE_TIMEOUT = 1800.0
START_TIMEOUT = target_run.START_TIMEOUT
CONNECT_RETRIES = 3                  # the first call of an inventory is repeated this many times while the bridge is not yet listening
BRIDGE_POLLS = 3
MAX_PAGES = 50
MAX_STDOUT_BYTES = importkit.JSON_BYTES
MAX_LOG_BYTES = 262144
MAX_ARGS_JSON = 65536
EXCERPT_CHARS = 2000
EXCERPT_WINDOW = 65536
INVENTORY_SCHEMA = "deep-qa/mcp-inventory@1"
CALL_SCHEMA = "deep-qa/mcp-call@1"
ENDPOINT_SCHEMA = "deep-qa/mcp-endpoint@1"
INVOCATION_SCHEMA = "deep-qa/mcp-invocation@1"
MODERN_REVISION = "2026-07-28"
REQUIREMENTS = (MODERN_REVISION, "2025-11-25")
RESULTS_DIR = "/out/results"         # the suite writes `checks.json` only when it is given `--output-dir` (`server --help`, 0.2.0-alpha.12; `--output json` does not exist), and `/out` is the numbered folder it runs in
ERA_CHOICES = ("auto", "legacy", "modern")
UPSTREAM_CHOICES = ("legacy", "modern")      # never `auto`: it may spawn a stdio target twice (PF-34)
INVENTORY_DEADLINE = 900.0               # seconds for every call of one inventory together: MAX_PAGES of slow pages cannot run for hours
INCOMPLETE = ("unparsed", "output_too_large", "incomplete")      # an answer that cannot be read as complete: a failure of the inventory, never an empty list
LIST_METHODS = ("tools/list", "resources/list", "resources/templates/list", "prompts/list")
INSPECTOR_METHODS = ("initialize",) + LIST_METHODS + ("tools/call", "resources/read", "prompts/get")
INVENTORY_FILES = {"initialize": "initialize.json", "tools": "tools.json", "resources": "resources.json", "prompts": "prompts.json"}
CAPABILITY_OF = {"tools/list": "tools", "resources/list": "resources", "resources/templates/list": "resources", "prompts/list": "prompts"}
ITEMS_OF = {"tools/list": ("tools", "tools"), "resources/list": ("resources", "resources"), "resources/templates/list": ("resources", "resourceTemplates"),
            "prompts/list": ("prompts", "prompts")}       # method -> (inventory file, the key of the items in the Inspector's result and in the file)
# The value flags of the Inspector whose value is data of the call, never recorded in a call file.
VALUE_FLAGS = frozenset(("--server-url", "--tool-args-json", "--tool-arg", "--prompt-args", "--uri", "--cursor", "--header", "--metadata", "--tool-metadata"))

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@-]{0,127}", re.ASCII)
_CURSOR_RE = re.compile(r"[A-Za-z0-9_=.:+/-]{1,512}", re.ASCII)
_PROMPT_ARG_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}=[^\s;|&<>$`()]{0,512}")
_URI_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,30}:[^\s;|&<>$`()\"'\\]{0,1000}")
_CONTAINER_RE = re.compile(r"qa-(%s)-(mcp|fwd)" % paths.RUN_ID_RE.pattern.strip("^$"), re.ASCII)
_BRIEF_RE = re.compile(r"\s+")
_ROLE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", re.ASCII)
AUTHPROXY_CLASS = "active-scan"                              # the class the guard reads for a detached `docker run` of the forwarder image in another container's namespace (as the canary listener's)
_HEADER_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]{0,63}: [A-Za-z0-9._~:/+=-]{1,300}(?: [A-Za-z0-9._~:/+=-]{1,300})?", re.ASCII)       # one `--header` word: `Name: value` (a value of one or two words: `Bearer abc`), none of `; | & < > $ ( )`
MAX_HEADERS = 4
_MISSPELLED = "was passed to the server; did you mean"


# ---------------------------------------------------------------- the pure builders

def era_of(protocol_version: str) -> str:
    """`modern` for the revision `2026-07-28` (no `initialize` handshake, per-request `_meta`), `legacy` for every other dated revision. ValueError for anything that is not a date."""
    if not isinstance(protocol_version, str) or _DATE_RE.fullmatch(protocol_version) is None:
        raise ValueError("a protocol version is a date such as 2025-11-25")
    return "modern" if protocol_version == MODERN_REVISION else "legacy"


def _check_text(value: object, pattern: "re.Pattern[str]", what: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError("%s has characters the Inspector command line cannot carry" % what)
    return value


def inspector_argv(url: str, method: str, *, era: str, tool: Optional[str] = None, args_json: Optional[str] = None, strict: bool = False,
                   cursor: Optional[str] = None, uri: Optional[str] = None, prompt: Optional[str] = None, prompt_args: Sequence[str] = (),
                   headers: Sequence[str] = ()) -> List[str]:
    """The words after the Inspector's program: `--cli --transport http --server-url URL --method M --protocol-era E --format json --connect-timeout 15000`, then the method's own flags
    (`--tool-name`, `--tool-args-json`, `--uri`, `--prompt-name` and `--prompt-args`, `--cursor`, `--header` once per entry of `headers`, `--strict`). `--cli` is first: the launcher's default is the web interface, and the guard
    reads the command as the CLI only then. ValueError for a method the plugin does not drive, an era that is not `auto`, `legacy` or `modern`, a URL that is not a plain http(s) URL and
    a value the command line cannot carry (the guard reads `; | & < > $` and a few more as a second command)."""
    if method not in INSPECTOR_METHODS:
        raise ValueError("the Inspector method is one of %s" % ", ".join(INSPECTOR_METHODS))
    if era not in ERA_CHOICES:
        raise ValueError("the era is one of %s" % ", ".join(ERA_CHOICES))
    cmdkit.split_url(url, "the server URL")
    words = ["--cli", "--transport", "http", "--server-url", url, "--method", method, "--protocol-era", era, "--format", "json", "--connect-timeout", str(CONNECT_TIMEOUT_MS)]
    if tool is not None:
        words += ["--tool-name", _check_text(tool, _TOOL_NAME_RE, "the tool name")]
    if args_json is not None:
        if not isinstance(args_json, str) or len(args_json) > MAX_ARGS_JSON or re.search(r"[;|&<>$`()\n\r]", args_json):
            raise ValueError("the tool arguments are a JSON text of at most %d characters without `; | & < > $ ( )` or a backtick or a line break" % MAX_ARGS_JSON)
        try:
            if not isinstance(json.loads(args_json), dict):
                raise ValueError
        except ValueError:
            raise ValueError("the tool arguments are a JSON object") from None
        words += ["--tool-args-json", args_json]
    if uri is not None:
        words += ["--uri", _check_text(uri, _URI_RE, "the resource URI")]
    if prompt is not None:
        words += ["--prompt-name", _check_text(prompt, _TOOL_NAME_RE, "the prompt name")]
    if prompt_args:
        words += ["--prompt-args"] + [_check_text(item, _PROMPT_ARG_RE, "a prompt argument") for item in prompt_args]
    if cursor is not None:
        words += ["--cursor", _check_text(cursor, _CURSOR_RE, "the cursor")]
    if len(headers) > MAX_HEADERS:
        raise ValueError("at most %d headers" % MAX_HEADERS)
    for header in headers:
        words += ["--header", _check_text(header, _HEADER_RE, "a header (`Name: value`)")]
    if strict:
        words.append("--strict")
    return words


def inspector_env(scratch: str) -> Dict[str, str]:
    """The Inspector's environment, all inside `scratch` (the container's memory folder): the secret store is `memory` (without it a host with no keychain keeps a plaintext
    `secrets.json`), the storage folder and the OAuth state file are set (an inherited `MCP_INSPECTOR_OAUTH_STATE_PATH` is read first and would defeat the storage folder), tokens are
    never persisted, no browser is ever opened, `HOME` is the scratch folder and telemetry switches that exist are off. Seven names."""
    folder = cmdkit.container_path(scratch, "the Inspector's scratch folder")
    return {"MCP_INSPECTOR_SECRET_STORE": "memory", "MCP_STORAGE_DIR": folder + "/storage", "MCP_INSPECTOR_OAUTH_STATE_PATH": folder + "/oauth-state.json",
            "MCP_INSPECTOR_PERSIST_TOKENS": "none", "MCP_AUTO_OPEN_ENABLED": "false", "HOME": folder, "DO_NOT_TRACK": "1"}


def split_env(env: Mapping[str, str]) -> Tuple[Dict[str, str], Dict[str, str]]:
    """`(fixed, by_name)` for `provision.node_argv`: `HOME` and `DO_NOT_TRACK` are set by the runner and dropped; a name with a secret-like part (`MCP_INSPECTOR_SECRET_STORE` holds `SECRET`) cannot
    be a fixed value of the runner, so it goes by NAME and its value reaches the container through the environment of the guard child; every other name is a fixed `-e NAME=VALUE`."""
    fixed: Dict[str, str] = {}
    named: Dict[str, str] = {}
    for key, value in env.items():
        if key in provision._PROTECTED_ENV:
            continue
        (named if provision._SECRET_NAME_PARTS & set(key.split("_")) else fixed)[key] = value
    return fixed, named


ERA_CODE = -32022                  # JSON-RPC UnsupportedProtocolVersion


def structured_code(found: Mapping[str, Any]) -> Optional[int]:
    """The integer JSON-RPC code of an error envelope: its own `code`, or the `code` of its `error` or `data` object. Text is never searched: a server writes the text."""
    for holder in (found, found.get("error"), found.get("data")):
        if isinstance(holder, dict):
            code = holder.get("code")
            if isinstance(code, int) and not isinstance(code, bool):
                return code
    return None


def envelope(stderr: str) -> Optional[Dict[str, Any]]:
    """The one-line `ErrorEnvelope` JSON of the Inspector's stderr: its LAST non-empty line, or None when that line is not a JSON object."""
    lines = [line for line in (stderr or "").splitlines() if line.strip()]
    if not lines:
        return None
    try:
        found = loads_bounded(lines[-1].strip(), 8)
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


_EXIT_NAMES = {0: "ok", 1: "error", 2: "no_app", 3: "auth", 4: "unreachable", 5: "tool_error", 6: "strict", 7: "verdict", 8: "verdict", 9: "verdict", 10: "verdict",
               11: "rate_limited", 12: "guard_refused", 13: "nothing_to_verify", 14: "stdio_down"}


def classify_exit(code: int, stderr: str) -> str:
    """What an Inspector exit code means (TOOLS5 3.2): 0 `ok`, 1 `error` (usage or unexpected), 2 `no_app`, 3 `auth`, 4 `unreachable`, 5 `tool_error` (`isError` or a JSON-RPC error), 6 `strict`,
    7 to 10 `verdict`, 11 `rate_limited`, 12 `guard_refused` (the Inspector's OAuth destination guard), 13 `nothing_to_verify`, 14 `stdio_down`; anything else `unknown`. Two things read the stderr
    first: a misspelled Inspector flag is forwarded to the server, the Inspector warns and exits 0 (`misspelled_flag`, a failure of the step), and an error envelope that says the
    protocol version is not supported on a non-zero exit is `era_mismatch`: the wrong era was asked for. It is read from the STRUCTURED code only (`code == -32022` in the envelope, its
    `error` or its `data`), never from words in a message: a server writes the words."""
    text = stderr or ""
    if _MISSPELLED in text:
        return "misspelled_flag"
    if code != 0:
        found = envelope(text)
        if found is not None and code in (1, 4, 5) and structured_code(found) == ERA_CODE:
            return "era_mismatch"
    return _EXIT_NAMES.get(code, "unknown") if isinstance(code, int) else "unknown"


def conformance_argv(url: str, requirements: str, scenario: Optional[str] = None) -> List[str]:
    """The words after the conformance program: `server --url URL --requirements REV --output-dir /out/results`. The wire follows the requirement set (a dated revision up to 2025-11-25 is the
    stateful lifecycle, 2026-07-28 the stateless one), so one run says nothing about the other. The suite writes `checks.json` only when it is given `--output-dir`. ValueError for a revision that is
    not one of `REQUIREMENTS`, and for a `scenario`: the suite refuses `--requirements` together with `--scenario` ("a requirement set already fixes which scenarios run", recorded live, task 19)."""
    if requirements not in REQUIREMENTS:
        raise ValueError("--requirements is one of %s" % ", ".join(REQUIREMENTS))
    if scenario is not None:
        raise ValueError("--scenario cannot be combined with --requirements: the suite refuses it (a requirement set already fixes which scenarios run). Run the whole set; every scenario leaves its own result folder")
    cmdkit.split_url(url, "the server URL")
    return ["server", "--url", url, "--requirements", requirements, "--output-dir", RESULTS_DIR]


def bridge_command(launch: "target_run.Launch", lock: dict, *, upstream: str = "legacy") -> List[str]:
    """The command the bridge container runs: the pinned node, `mcp-proxy` bound to the loopback of its own namespace on `BRIDGE_PORT` as Streamable HTTP, speaking `upstream` to the target
    (`legacy` or `modern`: `auto` may spawn the target twice and is never passed), then `--` and the target's own `run` words."""
    if upstream not in UPSTREAM_CHOICES:
        raise ValueError("--upstream is one of %s" % ", ".join(UPSTREAM_CHOICES))
    if not launch.run:
        raise ValueError("a stdio server has a run")
    node = "%s/%s/bin/%s" % (provision.OPT_DIR, provision.NODE_RUNTIME, provision.NODE_RUNTIME)
    script = "%s/%s/%s" % (provision.OPT_DIR, PROXY, provision.node_script(PROXY, lock))
    return [node, script, "--host", sandbox.LOOPBACK, "--port", str(BRIDGE_PORT), "--server", "stream", "--upstreamProtocol", upstream, "--", *launch.run]


def bridge_url() -> str:
    return "http://%s:%d%s" % (sandbox.LOOPBACK, BRIDGE_PORT, BRIDGE_PATH)


def redact_argv(words: Sequence[str]) -> List[str]:
    """The Inspector's words without the values of data flags (`VALUE_FLAGS`): the call file records which flags a call used, never their values."""
    shown: List[str] = []
    hide = False
    for word in words:
        word = str(word)
        if word.startswith("--"):
            name, equals, _value = word.partition("=")
            hide = name in VALUE_FLAGS and not equals
            shown.append(name + "=<value>" if name in VALUE_FLAGS and equals else name)
        elif hide:
            shown.append("<value>")
        else:
            shown.append(word)
    return [plain_text(w, 200) for w in shown]


# ---------------------------------------------------------------- the endpoint of a run

@dataclass(frozen=True)
class Endpoint:
    url: str
    transport: str
    container: str
    target: Optional[str] = None          # `mcp:NAME`, the scope target `up` was started for: the later commands default to it
    upstream: Optional[str] = None        # the era the bridge speaks to a stdio server (`legacy` or `modern`)

    @property
    def netns(self) -> str:
        return "container:" + self.container


def endpoint_path(run_dir: Path) -> Path:
    return Path(run_dir) / SURFACE / "endpoint.json"


def read_endpoint(run_dir: Path, run_id: str) -> Endpoint:
    """The endpoint `up` wrote; Stop 4 when there is none (the server is not up), Stop 5 when the file is not what `up` writes."""
    path = endpoint_path(run_dir)
    try:
        document = importkit.read_json(path, base=Path(run_dir))
    except importkit.Skip:
        if not path.exists():
            raise Stop(4, "the server is not up: runs/%s/mcp/endpoint.json is missing, and mcp_cmd.py up writes it (for an http target `up` starts nothing and only records the address of the "
                          "sandbox's forwarder, so a running forwarder or sandbox does not make the server up until `up` has been run)" % run_id)
        raise Stop(5, "endpoint.json is not readable")
    if not isinstance(document, dict) or document.get("transport") not in ("stdio", "http") or not isinstance(document.get("url"), str):
        raise Stop(5, "endpoint.json is damaged: run mcp_cmd.py down and up again")
    found = _CONTAINER_RE.fullmatch(document.get("container") if isinstance(document.get("container"), str) else "")
    if found is None or found.group(1) != run_id:
        raise Stop(5, "endpoint.json names a container that is not this run's: run mcp_cmd.py down and up again")
    try:
        cmdkit.split_url(document["url"], "the endpoint")
    except ValueError:
        raise Stop(5, "endpoint.json holds a URL the tools cannot be given")
    target = document.get("target")
    upstream = document.get("upstream")
    return Endpoint(document["url"], document["transport"], document["container"], target if isinstance(target, str) and target.startswith("mcp:") else None,
                    upstream if upstream in UPSTREAM_CHOICES else None)


def write_endpoint(run_dir: Path, endpoint: Endpoint) -> None:
    folder = Path(run_dir) / SURFACE
    folder.mkdir(parents=True, exist_ok=True)
    write_json_atomic(endpoint_path(run_dir), {"schema": ENDPOINT_SCHEMA, "url": endpoint.url, "transport": endpoint.transport, "container": endpoint.container,
                                                   "target": endpoint.target, "upstream": endpoint.upstream})


# ---------------------------------------------------------------- one prepared run

@dataclass
class Ctx:
    """What every command of one run shares: the paths, the scope's launch spec, the lock, and where the Node tools go."""
    root: Path
    run_id: str
    run_dir: Path
    launch: "target_run.Launch"
    lock: dict
    environ: Mapping[str, str]
    flow: Optional[str] = None
    dry: bool = False
    endpoint: Optional[Endpoint] = None
    role: Optional[str] = None            # `--role NAME`: the scope role whose bearer token the calls present (`bind_role`)
    role_var: Optional[str] = None        # the NAME of the variable that holds that token, never its value
    role_scheme: str = DEFAULT_SCHEME     # the word before the token in the header: the role's login recipe holds it, `Bearer` without one
    foreign: Optional[str] = None         # the nonce of a `dns-rebinding` probe: the header forwarder is started with `--foreign NONCE` (with no role it adds no Authorization), every call goes through it

    @property
    def target(self) -> str:
        return "mcp:%s" % self.launch.name

    @property
    def call_url(self) -> str:
        """The URL the Inspector is given: the endpoint's own, or the header forwarder's when a role is bound or a foreign value is to be delivered (same path, the forwarder's loopback port)."""
        assert self.endpoint is not None
        if self.role is None and self.foreign is None:
            return self.endpoint.url
        parts = urlsplit(self.endpoint.url)
        return "http://%s:%d%s%s" % (header_proxy.LISTEN_HOST, AUTHPROXY_PORT, parts.path or "/", ("?" + parts.query) if parts.query else "")

    @property
    def surface_dir(self) -> Path:
        return self.run_dir / SURFACE


def _prepare(args: argparse.Namespace, root: Path, environ: Mapping[str, str], *, need_endpoint: bool = True) -> Ctx:
    run_dir = cmdkit.need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    scope = cmdkit.need_scope(root)
    value = getattr(args, "target", None)
    if value is not None and not (isinstance(value, str) and value.startswith("mcp:")):
        raise Stop(2, "--target is mcp:NAME, the name of an mcp target of the confirmed scope")
    endpoint = read_endpoint(run_dir, args.run) if need_endpoint else None
    ctx = Ctx(root, args.run, run_dir, _launch(scope, value or (endpoint.target if endpoint else None), root), lock, environ, cmdkit.flow_arg(getattr(args, "flow", None)),
              bool(getattr(args, "dry_run", False)))
    ctx.endpoint = endpoint
    role = getattr(args, "role", None)
    if isinstance(role, str):
        bind_role(ctx, scope, role)
    return ctx


def bind_role(ctx: Ctx, scope: Any, role: str) -> None:
    """`--role NAME`: the calls of this command present the bearer token of the scope role NAME. Stop 2 (a refusal of the input, before anything starts) for a stdio target (it is
    bridged: there is no HTTP request of ours to carry a header), a role the scope does not hold, a role with no `token` entry, a variable that is not set in this process's environment
    and a value that cannot be a bearer token. The messages name the role and the variable, never the value. Sets `ctx.role` and `ctx.role_var`."""
    assert ctx.endpoint is not None
    if not isinstance(role, str) or _ROLE_NAME_RE.fullmatch(role) is None:
        raise Stop(2, "--role names a role of the scope (letters, digits, `.`, `_` and `-`)")
    if ctx.endpoint.transport != "http":
        raise Stop(2, "--role presents a bearer token to an http target: the run's server is a stdio one behind the bridge")
    entry = next((r for r in getattr(scope, "roles", ()) if isinstance(r, Mapping) and r.get("name") == role), None)
    if entry is None:
        raise Stop(2, "the scope has no role named %s" % plain_text(role, 64))
    ref = entry.get("token")
    found = _VAR_REF_RE.fullmatch(ref) if isinstance(ref, str) else None
    if found is None:
        if isinstance(ref, str) and "${" in ref:                  # a reference that is there but not in the form the whole scope reads (`${NAME}`, upper case)
            raise Stop(2, "the role %s's `token` must be `${NAME}` with an upper-case name (letters, digits and `_`)" % plain_text(role, 64))
        raise Stop(2, "the role %s has no `token` entry: add `token: ${VAR}` to it in the scope (the variable holds the bearer token)" % plain_text(role, 64))
    var = found.group(1)
    try:
        value = common.role_token(scope, role, ctx.environ, ctx.root, ctx.run_id)              # the environment first, the token this run's login stored second
        header_proxy.token_from({var: value}, var)
    except ValueError as exc:                                  # the message names the role and the variable, never the value
        raise Stop(2, "the token of the role %s: %s" % (plain_text(role, 64), plain_text(str(exc), 200)))
    environ = dict(ctx.environ)
    environ[var] = value                                       # what the forwarder's `docker run -e VAR` and the scrub (`hide`) read: the token actually used
    ctx.environ = environ
    ctx.role, ctx.role_var, ctx.role_scheme = role, var, auth_scheme(ctx.run_dir, role)


def authproxy_folder(ctx: Ctx) -> Path:
    return ctx.surface_dir / "authproxy"


def _prepare_authproxy(ctx: Ctx) -> Path:
    """`runs/<run>/mcp/authproxy/` with a copy of `header_proxy.py` (mode 0644, folder 0755): what the forwarder container mounts read-only. It holds no token."""
    folder = authproxy_folder(ctx)
    folder.mkdir(mode=0o755, parents=True, exist_ok=True)
    script = folder / AUTHPROXY_SCRIPT
    shutil.copyfile(str(_HERE / AUTHPROXY_SCRIPT), str(script))
    os.chmod(str(script), 0o644)
    return folder


def authproxy_argv(ctx: Ctx, folder: Path, dry_run: bool = False) -> List[str]:
    """The `docker run` command of the header forwarder: `python-slim` as `qa-<run>-authproxy` in the endpoint's namespace (the run's forwarder), never root, read-only, with the folder of
    its one script mounted read-only, labelled with the run and `authproxy`, no published port. The token is NOT in it: `-e NAME` names the role's variable and Docker takes the value
    from the environment of the process that runs `docker` (the guard child, `_guard_env`); the script reads it from its own environment. `--env NAME` tells the script which one. Without a role there is no
    `-e`, no `--env` and no `--scheme`. `--foreign NONCE` (a `dns-rebinding` probe) is the nonce only: the foreign name is built inside the script, so no address-like word is on this command line."""
    assert ctx.endpoint is not None and (ctx.role_var is not None or ctx.foreign is not None)
    upstream = urlsplit(ctx.endpoint.url).port
    if upstream is None:
        raise Stop(5, "endpoint.json holds a URL without a port: run mcp_cmd.py down and up again")
    args = ["-B", "/proxy/" + AUTHPROXY_SCRIPT, "--port", str(AUTHPROXY_PORT), "--upstream-port", str(upstream)]
    if ctx.role_var is not None:
        args += ["--env", ctx.role_var, "--scheme", ctx.role_scheme]
    if ctx.foreign is not None:
        args += ["--foreign", ctx.foreign]
    try:
        return provision.docker_argv(provision.FORWARDER_TOOL, args, lock=ctx.lock, network=ctx.endpoint.netns, mounts=[Mount(folder.resolve(), "/proxy", "ro")], entrypoint="python3",
                                     user=provision.unprivileged_user(), name=provision.authproxy_name(ctx.run_id), env_names=[ctx.role_var] if ctx.role_var else [],
                                     labels={provision.RUN_LABEL: ctx.run_id, provision.TOOL_LABEL: target_run.AUTHPROXY_TOOL}, detach=True, memory="256m", cpus="1", dry_run=dry_run)
    except ValueError as exc:
        raise Stop(2, plain_text(str(exc), 300))


def _authproxy_logs(ctx: Ctx) -> str:
    _code, out, _err = RUNNER(["docker", "logs", provision.authproxy_name(ctx.run_id)], env=None, cwd=str(ctx.root), timeout=60.0)
    return out or ""


def forced_counts(ctx: Ctx) -> Dict[str, int]:
    """`{"host": N, "origin": M}`: how many requests the header forwarder says it gave a foreign Host or Origin (its log's `{"forced": KIND}` lines). Zero for a kind it never forced, and for a log that cannot be read."""
    counts = {"host": 0, "origin": 0}
    for line in _authproxy_logs(ctx).splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        kind = item.get("forced") if isinstance(item, dict) else None
        if kind in counts:
            counts[kind] += 1
    return counts


@contextlib.contextmanager
def role_session(ctx: Ctx) -> Iterator[None]:
    """Around the calls of a command that was given `--role` (or a `dns-rebinding` probe, `ctx.foreign`): start the header forwarder, wait until it reports that it listens, and remove it on every exit.
    With neither it does nothing. A dry run shows the forwarder's guard command and starts nothing. The forwarder is one container of the run, so the session holds an exclusive lock on
    `runs/<run>/mcp/authproxy.lock` for its whole length: a second command of the run that needs it waits for the first (at most `AUTHPROXY_LOCK_WAIT` seconds, then Stop 4)."""
    if ctx.role is None and ctx.foreign is None:
        yield
        return
    if ctx.dry:
        _show(guarded(ctx.root, ctx.target, AUTHPROXY_CLASS, ctx.run_id, SURFACE, START_TIMEOUT, authproxy_argv(ctx, authproxy_folder(ctx), dry_run=True), ctx.flow))
        yield
        return
    with _run_lock(ctx, AUTHPROXY_LOCK, AUTHPROXY_LOCK_WAIT,                          # the forwarder is one container of the run (`qa-<run>-authproxy`): a second command that needs it waits for the first
                   "another command of this run still holds the header forwarder after %d seconds: wait for it, or run mcp_cmd.py down"):
        command = authproxy_argv(ctx, _prepare_authproxy(ctx))
        sandbox.remove_tool_containers(ctx.root, ctx.run_id, RUNNER, tool=target_run.AUTHPROXY_TOOL)         # one left by a command that was killed
        try:
            with secrets_scrub.hide(ctx.environ.get(ctx.role_var or "", "")):
                code, _out, err, _s = _run_guarded(ctx, AUTHPROXY_CLASS, command, START_TIMEOUT, _guard_env(ctx))
                if code in GUARD_CODES:
                    raise _guard_stop(code, err, "the header forwarder")
                if code != 0:
                    raise Stop(4, "the header forwarder could not start: %s" % _brief(err))
                for _ in range(AUTHPROXY_POLLS):
                    SLEEP(1.0)
                    if any('"listening"' in line for line in _authproxy_logs(ctx).splitlines()):
                        break
                else:
                    raise Stop(4, "the header forwarder did not report that it was listening: no call went through it")
                yield
        finally:
            sandbox.remove_tool_containers(ctx.root, ctx.run_id, RUNNER, tool=target_run.AUTHPROXY_TOOL)


def _launch(scope: Any, target: Optional[str], root: Path) -> "target_run.Launch":
    """The launch spec of the `mcp` target: the one `--target` names; without `--target` (the later commands) the only `mcp` target of the confirmed scope."""
    if target is None:
        names = sorted({t.match for t in getattr(scope, "targets", ()) if t.kind == "mcp"})
        if len(names) != 1:
            raise Stop(2, "name the target with --target mcp:NAME (the confirmed scope has %d mcp targets)" % len(names))
        target = "mcp:" + names[0]
    try:
        launch = target_run.launch_of(scope, target, root=root)
    except target_run.Refused as exc:
        raise Stop(4, plain_text(str(exc), 300))
    if launch.transport is None:
        raise Stop(2, "%s is not an mcp target" % plain_text(target, 80))
    return launch


def _install_hint(exc: Exception, tool: str) -> str:
    """The command that fixes a `NotInstalled` of a Node tool: the pinned `node` when that is what the message names (the tool itself may be installed), else the tool; both are `provision.py install --tool NAME`."""
    missing = "node" if plain_text(str(exc), 200).startswith("node:") else tool
    return "run provision.py install --tool %s; the human must agree" % missing


def _image_missing(ctx: Ctx, tool: str) -> None:
    if not image_present(ctx.root, tool, ctx.lock, ctx.environ, RUNNER):
        raise Stop(4, "the %s image is missing: run provision.py install --tool %s (the human must agree)" % (tool, tool))


def _mounts_for(ctx: Ctx, wanted: Sequence[str]) -> List[Mount]:
    try:
        return provision.node_mounts(ctx.lock, ctx.environ, list(wanted))
    except provision.NotInstalled as exc:
        raise Stop(4, "%s (%s)" % (plain_text(str(exc), 200), _install_hint(exc, wanted[0] if wanted else INSPECTOR)))
    except (provision.IntegrityError, ValueError) as exc:
        raise Stop(5, "the pinned tools are not usable: %s" % plain_text(str(exc), 200))


def _guard_env(ctx: Ctx, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = scanrun.guard_env(ctx.environ)
    if extra:
        env.update(extra)
    return env


def _show(argv: Sequence[str]) -> None:
    sys.stdout.write(json.dumps(list(argv)) + "\n")


def _run_guarded(ctx: Ctx, cls: str, command: Sequence[str], timeout: float, env: Mapping[str, str]) -> Tuple[int, str, str, float]:
    """The guard command for `command` at class `cls` on the `mcp` surface, run through the patchable runner: `(exit, stdout, stderr, seconds)`."""
    guard = guarded(ctx.root, ctx.target, cls, ctx.run_id, SURFACE, timeout, command, ctx.flow)
    began = time.monotonic()
    code, out, err = RUNNER(guard, env=dict(env), cwd=str(ctx.root), timeout=timeout)
    return code, out or "", err or "", round(time.monotonic() - began, 3)


def _guard_stop(code: int, err: str, what: str) -> Stop:
    """The Stop for a guard answer (124 to 127 are the guard's own)."""
    tail = mask_text(_BRIEF_RE.sub(" ", termtext.visible(err)).strip()[-300:])
    if code == 125:
        return Stop(125, "%s did not run (exit 125): the guard refused it: %s" % (what, tail))
    if code == 124:
        return Stop(124, "%s timed out" % what)
    return Stop(code, "the guard did not run %s (exit %d): %s" % (what, code, tail))


# ---------------------------------------------------------------- the Inspector

@dataclass
class Call:
    """One Inspector call as its call file keeps it."""
    n: int
    method: str
    era: str
    cls: str
    exit: int
    status: str
    result: Any
    stderr: str
    counts: Dict[str, int]
    hidden: Dict[str, int]
    seconds: float
    argv: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def payload(self) -> Any:
        """The `result` of the Inspector's envelope (`{"result": ...}`) when `result` stands alone in it (`mcp_results.unwrap`), or the whole output when it does not: a reply that holds `result`
        next to a key of its own (`nextCursor`) is not the envelope, and a list method reports it as an incomplete failure instead of reading the inner list as the whole answer."""
        return mcp_results.unwrap(self.result)


def calls_dir(run_dir: Path) -> Path:
    return Path(run_dir) / SURFACE / "calls"


def _next_call_file(folder: Path) -> Tuple[int, Path]:
    """The next free `calls/<n>.json`, reserved with O_EXCL (so two writers never share a number)."""
    folder.mkdir(parents=True, exist_ok=True)
    taken = [int(p.stem) for p in folder.iterdir() if re.fullmatch(r"\d{1,9}\.json", p.name)]
    n = max(taken, default=0) + 1
    while True:
        path = folder / ("%d.json" % n)
        try:
            os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644))
            return n, path
        except FileExistsError:
            n += 1


def _walk_strings(value: Any, budget: List[int]) -> List[str]:
    found: List[str] = []
    stack = [value]
    while stack and budget[0] > 0:
        item = stack.pop()
        budget[0] -= 1
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            for key, child in item.items():
                if isinstance(key, str):
                    found.append(key)
                stack.append(child)
    return found


def hidden_counts(parsed: Any, *extra: str) -> Dict[str, int]:
    """What the sanitizer found in the strings of a parsed result (and in `extra` texts): the non-zero counts of `termtext.COUNT_KEYS`. They are evidence that a server sends terminal-active
    or hidden characters; the characters themselves are never stored."""
    total: Dict[str, int] = {}
    for text in _walk_strings(parsed, [importkit.MAX_TREE_NODES]) + list(extra):
        for key, count in termtext.clean(text).counts.items():
            if count:
                total[key] = total.get(key, 0) + count
    return total


def _counts_of(method: str, payload: Any) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    if isinstance(payload, dict):
        for key in ("tools", "resources", "resourceTemplates", "prompts", "content", "messages"):
            if isinstance(payload.get(key), list):
                counts[key] = len(payload[key])
        if "isError" in payload:
            counts["isError"] = 1 if payload["isError"] is True else 0
    return counts


def _excerpt(text: str, limit: int = EXCERPT_CHARS, *, tail: bool = False) -> str:
    """A short text of what a server or the Inspector printed, cleaned and masked in every form a layer could have hidden a secret in (`importkit.mask_string`: the same fixed point
    `mask_parsed` uses for every string), white space folded. Only the first (or last, with `tail`) `EXCERPT_WINDOW` characters are read; a secret at the edge of the window is not in the part shown."""
    window = text[-EXCERPT_WINDOW:] if tail else text[:EXCERPT_WINDOW]
    shown = _BRIEF_RE.sub(" ", importkit.mask_string(window)).strip()
    return shown[-limit:] if tail else shown[:limit]


def _stderr_text(err: str) -> str:
    return _excerpt(err, tail=True)


INSPECTOR_LOCK = "inspector.lock"
INSPECTOR_LOCK_WAIT = INSPECTOR_TIMEOUT + 30.0      # how long a call waits for another Inspector call of the same run (which may itself last up to `INSPECTOR_TIMEOUT`)
AUTHPROXY_LOCK = "authproxy.lock"
AUTHPROXY_LOCK_WAIT = 900.0      # how long a command that needs the run's header forwarder waits for another one (a probe or a suite holds it for all of its calls)


@contextlib.contextmanager
def _run_lock(ctx: Ctx, name: str, wait: float, refusal: str) -> Iterator[None]:
    """An exclusive `flock` on `runs/<run>/mcp/<name>` (polled, at most `wait` seconds, then Stop 4 with `refusal`). The lock file holds nothing and the kernel drops the lock with the process."""
    import fcntl
    ctx.surface_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(ctx.surface_dir / name), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o644)
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise Stop(4, refusal % wait)
                SLEEP(0.1)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _inspector_slot(ctx: Ctx) -> Iterator[None]:
    """One Inspector container of a run at a time. The container is named `qa-<run>-node-inspector` (`provision.node_name`, a name the guard and the cleanup know), so two calls of one
    run at once would end in a Docker name conflict. The lock on `runs/<run>/mcp/inspector.lock` makes the second call wait for the first (at most `INSPECTOR_LOCK_WAIT` seconds)."""
    with _run_lock(ctx, INSPECTOR_LOCK, INSPECTOR_LOCK_WAIT,
                   "another Inspector call of this run still holds the Inspector's container name after %d seconds: wait for it, or run mcp_cmd.py down"):
        yield


def run_inspector(ctx: Ctx, words: Sequence[str], *, era: str, method: str, cls: Optional[str] = None) -> Call:
    """One guarded Inspector call: the command is `provision.node_argv` of the pinned Inspector in the endpoint's network namespace, judged by the real reader (`tools.inspector_class`), run
    through `qa_guard.py run`, its raw bytes put in quarantine, its output parsed and sanitized on the PARSED form, and a call file written. Stop for a guard refusal and for a tool
    that is not installed; everything else is in the returned `Call` (its `status` is `classify_exit`). `cls` is the class the guard is asked for: by default the one the reader gives, and a
    caller (a probe asks for `active-scan`) may pass a higher one, never a lower one (ValueError)."""
    assert ctx.endpoint is not None
    fixed, named = split_env(inspector_env(provision.NODE_HOME))
    read = tools.inspector_class(words)
    cls = read if cls is None else cls
    if tools.CLASS_RANK.get(cls, -1) < tools.CLASS_RANK[read]:           # a caller may declare a higher class than the reader needs (a probe is `active-scan`), never a lower one
        raise ValueError("the command reads %s: it cannot be run as %s" % (read, cls))
    try:
        command = provision.node_argv(INSPECTOR, list(words), lock=ctx.lock, environ=ctx.environ, network=ctx.endpoint.netns,
                                      name=provision.node_name(ctx.run_id, INSPECTOR), env=fixed, env_names=sorted(named))
    except provision.NotInstalled as exc:
        raise Stop(4, "%s (%s)" % (plain_text(str(exc), 200), _install_hint(exc, INSPECTOR)))
    with _inspector_slot(ctx):
        code, out, err, seconds = _run_guarded(ctx, cls, command, INSPECTOR_TIMEOUT, _guard_env(ctx, named))
    if code in GUARD_CODES:
        if code == 124:                                      # timed out: the Inspector's container may still stand
            sandbox.remove_tool_containers(ctx.root, ctx.run_id, RUNNER, tool="node-" + INSPECTOR)
        raise _guard_stop(code, err, "the Inspector")
    n, path = _next_call_file(calls_dir(ctx.run_dir))
    quarantine = ctx.surface_dir / "quarantine"
    termtext.quarantine(quarantine, "call-%d.stdout" % n, secrets_scrub.scrub_values(out).encode("utf-8", "surrogatepass"))       # raw, but never with a secret value of the scope in it
    termtext.quarantine(quarantine, "call-%d.stderr" % n, secrets_scrub.scrub_values(err).encode("utf-8", "surrogatepass"))
    status = classify_exit(code, err)
    parsed: Any = None
    too_big = len(out) > MAX_STDOUT_BYTES
    if out.strip() and not too_big:
        try:
            parsed = loads_bounded(out, importkit.JSON_DEPTH)
        except ValueError:
            parsed = None
    hidden = hidden_counts(parsed, err) if parsed is not None else hidden_counts(None, out[:EXCERPT_WINDOW], err[-EXCERPT_WINDOW:])
    result: Any = None
    if parsed is not None:
        try:
            result = importkit.mask_parsed(parsed, ctx.root)
        except ValueError:                                  # more nodes than a tree may hold: the server's size, never a usage error of ours
            result = {"too_large": True}
            status = "output_too_large" if status == "ok" else status
    elif out.strip():
        result = {"unparsed": _excerpt(out)}                # not JSON within the limits: a short cleaned and masked excerpt, never the bytes
        if too_big:
            result["too_large"] = True
        status = "unparsed" if status == "ok" else status
    elif status == "ok":
        status = "unparsed"                                 # an answer of nothing is not an answer: it is never an empty list
    call = Call(n, method, era, cls, code, status, result, _stderr_text(err), {}, hidden, seconds, redact_argv(words))
    call.counts = _counts_of(method, call.payload())
    write_json_atomic(path, {"schema": CALL_SCHEMA, "n": n, "method": method, "era": era, "class": cls, "target": ctx.target, "transport": ctx.endpoint.transport,
                             "argv": call.argv, "exit": code, "status": status, "result": result, "stderr": call.stderr, "counts": call.counts, "hidden": hidden,
                             "seconds": seconds})
    return call


def _initialize(ctx: Ctx, era: str, retries: int) -> Call:
    """`initialize` with `era` (`auto` by default); a server that is not answering yet (the bridge starts listening a moment after its container does) is asked again."""
    assert ctx.endpoint is not None
    call = run_inspector(ctx, inspector_argv(ctx.call_url, "initialize", era=era), era=era, method="initialize")
    attempt = 1
    while call.status in ("unreachable", "stdio_down") and attempt < retries:
        SLEEP(1.0)
        call = run_inspector(ctx, inspector_argv(ctx.call_url, "initialize", era=era), era=era, method="initialize")
        attempt += 1
    return call


def inventory_dir(run_dir: Path) -> Path:
    return Path(run_dir) / SURFACE / "inventory"


def read_found_era(run_dir: Path) -> Optional[Dict[str, str]]:
    """`{era, protocol_version}` of `inventory/initialize.json` when an inventory ran; None otherwise (or when the file is not readable)."""
    try:
        document = importkit.read_json(inventory_dir(run_dir) / INVENTORY_FILES["initialize"], base=Path(run_dir))
    except importkit.Skip:
        return None
    if isinstance(document, dict) and document.get("era") in ("legacy", "modern") and isinstance(document.get("protocol_version"), str):
        return {"era": document["era"], "protocol_version": document["protocol_version"]}
    return None


def _write_inventory(ctx: Ctx, kind: str, document: Mapping[str, Any]) -> None:
    folder = inventory_dir(ctx.run_dir)
    folder.mkdir(parents=True, exist_ok=True)
    write_json_atomic(folder / INVENTORY_FILES[kind], {"schema": INVENTORY_SCHEMA, "kind": kind, **document})


def _list_problem(payload: Any, key: str) -> Optional[str]:
    """Why a reply to a list method is not a list, else None: no object, no `key`, a `key` that is not a list, an item that is not an object. An explicit empty list is a list."""
    if not isinstance(payload, dict) or key not in payload:
        return "no %s list in the reply" % key
    if not isinstance(payload[key], list):
        return "the reply's %s is not a list" % key
    if any(not isinstance(item, dict) for item in payload[key]):
        return "an item of %s is not an object" % key
    return None


def _list_all(ctx: Ctx, method: str, era: str, deadline: float) -> Tuple[Dict[str, List[Any]], int, Optional[Dict[str, Any]]]:
    """Every page of one list method: `({key: items}, pages, failure or None)`. `nextCursor` is followed up to `MAX_PAGES` and until `deadline` (a `time.monotonic` value). A list that ends any
    other way than by a page with no cursor is a failure, never a complete list: a failing call (its status), an answer that could not be read, a cursor that cannot be followed
    (`unusable cursor`: not what `_CURSOR_RE` allows; `repeated cursor`), the page limit and the deadline."""
    assert ctx.endpoint is not None
    _file, key = ITEMS_OF[method]
    items: List[Any] = []
    cursor: Optional[str] = None
    seen: set = set()
    pages = 0

    def failure(status: str, reason: str, call: Optional[Call] = None) -> Dict[str, Any]:
        return {"method": method, "status": status, "exit": call.exit if call is not None else 0, "call": call.n if call is not None else None, "reason": reason}
    while pages < MAX_PAGES:
        if time.monotonic() > deadline:
            return {key: items}, pages, failure("incomplete", "inventory deadline: %d seconds for every call together" % INVENTORY_DEADLINE)
        call = run_inspector(ctx, inspector_argv(ctx.call_url, method, era=era, cursor=cursor), era=era, method=method)
        if not call.ok:
            return {key: items}, pages, failure(call.status, "the call did not answer (%s)" % call.status, call)
        pages += 1
        payload = call.payload()
        problem = _list_problem(payload, key)
        if problem is not None:                              # a reply that parses but holds no list is not an empty list
            return {key: items}, pages, failure("incomplete", problem, call)
        items += payload[key]
        cursor = payload.get("nextCursor")
        if cursor is None or cursor == "":
            return {key: items}, pages, None
        if not isinstance(cursor, str) or _CURSOR_RE.fullmatch(cursor) is None:
            return {key: items}, pages, failure("incomplete", "unusable cursor: the server's nextCursor cannot be passed on the command line", call)
        if cursor in seen:
            return {key: items}, pages, failure("incomplete", "repeated cursor: the server's pages go round in a circle", call)
        seen.add(cursor)
    return {key: items}, pages, failure("incomplete", "page limit: more than %d pages" % MAX_PAGES)


CALL_STEP_FAILED = ("unparsed", "output_too_large", "era_mismatch", "misspelled_flag")     # `call` exits 4: the answer cannot be read, the era was wrong or the command was
CALL_ANSWERS = ("ok", "tool_error")                         # an answer of the server, `isError` included: nothing to warn about. Every other status that `call` exits 0 for (`unreachable`, `stdio_down`,
                                                            # `auth`, `rate_limited`, ...) is DATA about the server that a probe reads, and a human is told on stderr
FATAL = ("unreachable", "stdio_down", "auth", "rate_limited", "misspelled_flag", "era_mismatch", "error", "unknown", "guard_refused")


def _other_upstream(ctx: Ctx) -> str:
    return "legacy" if ctx.endpoint is not None and ctx.endpoint.upstream == "modern" else "modern"


def _hint(status: str, era: str, ctx: Optional[Ctx] = None) -> str:
    stdio = ctx is not None and ctx.endpoint is not None and ctx.endpoint.transport == "stdio"
    step = ("; the bridge speaks %s to the server: run mcp_cmd.py down, then mcp_cmd.py up --upstream %s, then the inventory again (nothing restarts by itself)"
            % (ctx.endpoint.upstream or "legacy", _other_upstream(ctx))) if stdio and ctx is not None and ctx.endpoint is not None else ""
    hints = {"era_mismatch": "the server does not speak the era asked for (%s): run the inventory with --era auto, or --era %s%s" % (era, "legacy" if era == "modern" else "modern", step),
             "unreachable": "the server is not answering on the bridge: check `up`, and mcp_cmd.py down then up again%s" % (" (a modern-only server needs up --upstream modern)" if step else ""),
             "stdio_down": "the stdio server never came up or exited early: read the container's log",
             "auth": "the server wants authentication: give the command `--role NAME` (a scope role with `token: ${VAR}`, an http target); the server's own OAuth flow is not reached",
             "rate_limited": "the server answered 429: wait, then run again",
             "misspelled_flag": "the Inspector was given a flag it does not know (the command is wrong, not the server)",
             "unparsed": "the answer could not be read as JSON within the limits (size %d bytes, depth %d): the inventory is incomplete, not empty" % (MAX_STDOUT_BYTES, importkit.JSON_DEPTH),
             "output_too_large": "the answer holds more than %d values: the inventory is incomplete, not empty" % importkit.MAX_TREE_NODES,
             "incomplete": "the list stopped before its last page: the inventory is incomplete"}
    text = hints.get(status, "see the call file" + (step if status in ("error", "tool_error", "unknown") else ""))
    if status in ("unreachable", "error", "unknown") and ctx is not None and ctx.endpoint is not None and ctx.endpoint.transport == "http":
        port = urlsplit(ctx.endpoint.url).port
        if port is not None:
            text += ("; the plugin sends `Host: 127.0.0.1:%d` (a published loopback port of the sandbox); a server that allow-lists hosts refuses it with 421 or 403 until the test environment "
                     "allows that Host (a project setting for the run, never the plugin's)" % port)
    return text


def cmd_inventory(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    ctx = _prepare(args, root, environ)
    with role_session(ctx):
        return _inventory(args, ctx)


def _inventory(args: argparse.Namespace, ctx: Ctx) -> int:
    assert ctx.endpoint is not None
    root = ctx.root
    era = args.era
    if ctx.dry:
        listed = era if era != "auto" else "legacy"
        for method in ("initialize",) + LIST_METHODS:
            words = inspector_argv(ctx.call_url, method, era=era if method == "initialize" else listed)
            _show(guarded(root, ctx.target, "observe", ctx.run_id, SURFACE, INSPECTOR_TIMEOUT, _node_command(ctx, words), ctx.flow))
        warn("a dry run shows the list calls with the era %s; the real run pins the era `initialize` finds" % listed)
        return 0
    started = time.monotonic()
    first = _initialize(ctx, era, CONNECT_RETRIES)
    summary: Dict[str, Any] = {"tool": INSPECTOR, "calls": 1, "failed": []}
    if not first.ok:
        return _inventory_failed(ctx, first, era, started, summary)
    payload = first.payload() if isinstance(first.payload(), dict) else {}
    version = payload.get("protocolVersion")
    try:
        found = era_of(version)  # type: ignore[arg-type]
    except ValueError:
        first.status = "error"
        return _inventory_failed(ctx, first, era, started, {**summary, "reason": "the server answered no protocolVersion"})
    initialize = {"era": found, "asked_era": era, "protocol_version": version, "spec_revision": version, "server_info": payload.get("serverInfo"),
                  "capabilities": payload.get("capabilities"), "instructions": payload.get("instructions"), "call": first.n}
    _write_inventory(ctx, "initialize", initialize)
    capabilities = payload.get("capabilities")
    results: Dict[str, Dict[str, Any]] = {kind: {} for kind in ("tools", "resources", "prompts")}
    pages: Dict[str, Dict[str, int]] = {kind: {} for kind in results}
    skipped: Dict[str, str] = {}
    failures: List[Dict[str, Any]] = []
    deadline = started + INVENTORY_DEADLINE
    stopped: Optional[str] = None
    for method in LIST_METHODS:                              # what the server does not declare is settled first: a later stop never leaves it looking unread
        if isinstance(capabilities, dict) and CAPABILITY_OF[method] not in capabilities:
            skipped[method] = "the server does not declare the %s capability" % CAPABILITY_OF[method]
            results[ITEMS_OF[method][0]].setdefault(ITEMS_OF[method][1], [])
    for method in LIST_METHODS:
        kind, key = ITEMS_OF[method]
        if method in skipped:
            continue
        listed, count, bad = _list_all(ctx, method, found, deadline)
        summary["calls"] += count + (1 if bad is not None and bad.get("call") is not None and bad["status"] != "incomplete" else 0)
        results[kind].update(listed)
        pages[kind][key] = count
        if bad is not None:
            failures.append(bad)
            if bad["status"] in FATAL:
                stopped = "%s on %s" % (bad["status"], method)
                break
    if stopped is not None:                                  # what the run never reached is incomplete, not complete and empty
        for later in LIST_METHODS[LIST_METHODS.index(method) + 1:]:
            if later not in skipped:
                failures.append({"method": later, "status": "incomplete", "exit": 0, "call": None, "reason": "not reached: the inventory stopped at %s" % stopped})
    for kind in ("tools", "resources", "prompts"):
        mine = [f for f in failures if ITEMS_OF[f["method"]][0] == kind]
        _write_inventory(ctx, kind, {"era": found, "protocol_version": version, **results[kind], "pages": pages[kind], "complete": not mine,
                                     "skipped": {m: why for m, why in skipped.items() if ITEMS_OF[m][0] == kind}, "failures": mine})
    fatal = [f for f in failures if f["status"] in FATAL]
    broken = [f for f in failures if f["status"] in FATAL + INCOMPLETE]
    seconds = round(time.monotonic() - started, 3)
    note = {"scanner": INSPECTOR, "status": "failed" if broken else "ran", "exit": broken[0]["exit"] if broken else 0, "results": summary["calls"], "seconds": seconds}
    if broken:
        note["error"] = "%s on %s: %s" % (broken[0]["status"], broken[0]["method"], _hint(broken[0]["status"], found, ctx))
    cmdkit.ledger_note(root, ctx.run_id, note, surface=SURFACE)
    counts = {kind: sum(len(v) for v in results[kind].values() if isinstance(v, list)) for kind in results}
    sys.stdout.write(json.dumps({"tool": INSPECTOR, "out": str(inventory_dir(ctx.run_dir)), "era": found, "protocol_version": version, "calls": summary["calls"], "counts": counts,
                                 "skipped": skipped, "failures": failures, "status": note["status"]}) + "\n")
    return 4 if broken else 0


def _node_command(ctx: Ctx, words: Sequence[str]) -> List[str]:
    assert ctx.endpoint is not None
    fixed, named = split_env(inspector_env(provision.NODE_HOME))
    return provision.node_argv(INSPECTOR, list(words), lock=ctx.lock, environ=ctx.environ, network=ctx.endpoint.netns, name=provision.node_name(ctx.run_id, INSPECTOR),
                               env=fixed, env_names=sorted(named))


def _inventory_failed(ctx: Ctx, call: Call, era: str, started: float, summary: Mapping[str, Any]) -> int:
    """The inventory could not start: a failed run with a hint, no candidate (a first call that cannot be answered is not a defect of the server)."""
    hint = _hint(call.status, era, ctx)
    note = {"scanner": INSPECTOR, "status": "failed", "exit": call.exit, "results": 0, "seconds": round(time.monotonic() - started, 3),
            "error": "%s: %s" % (call.status, hint)}
    cmdkit.ledger_note(ctx.root, ctx.run_id, note, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": INSPECTOR, "status": "failed", "result": call.status, "exit": call.exit, "hint": hint, "call": call.n,
                                 **{k: v for k, v in summary.items() if k == "reason"}}) + "\n")
    warn("%s: %s" % (call.status, hint))
    return 4


def cmd_call(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if args.expect_text == "":
        raise Stop(2, "--expect-text needs a non-empty text: an empty one is found in every answer")
    ctx = _prepare(args, root, environ)
    with role_session(ctx):
        return _call(args, ctx)


TEXT_CHARS = 4000


def result_text(call: Call) -> str:
    """The text a call's answer carries, for `call --print-text` and `--expect-text`: the `text` parts of `content` (the tool's own words; images and other parts are left out), the message of a
    JSON-RPC `error`, and, for a failed tool call, the error stream's message. Read from the masked, cleaned result the call file holds, never from the raw bytes; at most `TEXT_CHARS`."""
    parts: List[str] = []
    payload = call.payload()
    if isinstance(payload, dict):
        content = payload.get("content")
        for item in content if isinstance(content, list) else []:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            parts.append(error["message"])
        elif isinstance(error, str):
            parts.append(error)
    if call.status == "tool_error" and not parts and call.stderr:         # a JSON-RPC error that reached only the error stream
        parts.append(call.stderr)
    return importkit.clip("\n".join(parts), TEXT_CHARS)


def _call(args: argparse.Namespace, ctx: Ctx) -> int:
    assert ctx.endpoint is not None
    root = ctx.root
    era = args.era
    if era is None:
        known = read_found_era(ctx.run_dir)
        era = known["era"] if known else "auto"
    prompt_args = args.prompt_arg or ()
    words = inspector_argv(ctx.call_url, args.method, era=era, tool=args.tool_name, args_json=args.args_json, cursor=args.cursor, uri=args.uri, prompt=args.prompt_name,
                           prompt_args=prompt_args)
    if ctx.dry:
        _show(guarded(root, ctx.target, tools.inspector_class(words), ctx.run_id, SURFACE, INSPECTOR_TIMEOUT, _node_command(ctx, words), ctx.flow))
        return 0
    call = run_inspector(ctx, words, era=era, method=args.method)
    printed: Dict[str, Any] = {"tool": INSPECTOR, "call": call.n, "file": str(calls_dir(ctx.run_dir) / ("%d.json" % call.n)), "method": args.method, "class": call.cls,
                               "exit": call.exit, "status": call.status, "counts": call.counts, "hidden": call.hidden}
    text = result_text(call) if (args.print_text or args.expect_text is not None) else ""
    if args.print_text:
        printed["text"] = text
    missing = args.expect_text is not None and args.expect_text not in text
    expected = importkit.mask_string(args.expect_text, root) if args.expect_text is not None else ""         # the user's own text, masked as the answer's text is: a pasted token is never echoed
    if args.expect_text is not None:
        printed["expect"] = {"text": expected, "found": not missing}
    sys.stdout.write(json.dumps(printed) + "\n")
    if call.status in CALL_STEP_FAILED:                         # no answer to read: a failed step, never an empty result (as in `inventory`)
        warn("%s: %s" % (call.status, _hint(call.status, era, ctx)))
        return 4
    if call.status not in CALL_ANSWERS:                         # exit 0 means a call file was written, not that the call worked: its status is what the server did
        warn("%s: %s (exit 0 means the call file %d.json was written: read its status)" % (call.status, _hint(call.status, era, ctx), call.n))
    if missing:                                                 # the assertion failed; the call file is written all the same
        warn("the answer's text does not contain %s (call file %d.json)" % (plain_text(expected, 80), call.n))
        return 4
    return 0


# ---------------------------------------------------------------- the bridge

UNSUPPORTED = ("the image of %s cannot run the pinned Node, so it cannot be bridged: it has no glibc loader (a musl image such as Alpine is unsupported). Serve the server over HTTP "
               "from a Compose service of the sandbox and name it in the scope with `transport: http`")


def _http_url(ctx: Ctx, scope: Any) -> Tuple[str, "scanrun.Route"]:
    """The URL of an `http` MCP server of the run's sandbox and the route to it (`scanrun.choose_route`): the loopback port `env.json` publishes for the service, through the forwarder."""
    launch = ctx.launch
    try:
        env = sandbox.load_env(ctx.root, ctx.run_id)
    except sandbox.SandboxError as exc:
        raise Stop(5 if exc.code == 5 else 4, "the run has no usable sandbox for %s: %s" % (plain_text(launch.name, 64), plain_text(str(exc), 160)))
    services = env.get("services")
    host_port = services.get(launch.service, {}).get(str(launch.port)) if isinstance(services, dict) and isinstance(services.get(launch.service), dict) else None
    if env.get("stopped_at") or isinstance(host_port, bool) or not isinstance(host_port, int):
        raise Stop(4, "the run's sandbox publishes no port %s of the service %s (sandbox.py up, then sandbox.py ports)" % (launch.port, plain_text(str(launch.service), 64)))
    base = "http://%s:%d" % (sandbox.LOOPBACK, host_port)
    judge = scanrun.judge_for(ctx.root, ctx.run_id, ctx.flow)
    return base + (launch.path or BRIDGE_PATH), scanrun.choose_route(ctx.root, ctx.run_id, scope, [base + "/"], "observe", judge)


def _target_scratch(ctx: Ctx) -> Path:
    """`runs/<run>/mcp/target/`: the one place the target may write (read-write at /scratch). Never `runs/<run>/mcp` itself, and nothing of the plugin's own lives in it."""
    folder = ctx.surface_dir / "target"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _bridge_argv(ctx: Ctx, command: Sequence[str], image: Optional[str], detach: bool, mounts: Sequence[Mount]) -> List[str]:
    try:
        return target_run.argv(ctx.launch, [], root=ctx.root, run_id=ctx.run_id, lock=ctx.lock, name=target_run.name(ctx.run_id, TARGET_ROLE), network="none", tool_mounts=mounts,
                               command=list(command), scratch=_target_scratch(ctx), image=image, detach=detach, environ=ctx.environ)
    except ValueError as exc:
        raise Stop(4, "the target cannot be started: %s" % plain_text(str(exc), 300))


def _brief(text: str) -> str:
    return mask_text(_BRIEF_RE.sub(" ", termtext.visible(text)).strip()[:300])


def cmd_up(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    ctx = _prepare(args, root, environ, need_endpoint=False)
    launch = ctx.launch
    if launch.http:
        url, route = _http_url(ctx, cmdkit.need_scope(root))
        container = route.network.split(":", 1)[1]
        if not ctx.dry:
            write_endpoint(ctx.run_dir, Endpoint(url, "http", container, ctx.target))
        sys.stdout.write(json.dumps({"tool": "bridge", "url": url, "transport": "http", "container": container, "started": False}) + "\n")
        return 0
    mounts = _mounts_for(ctx, [PROXY])
    known = read_found_era(ctx.run_dir)
    upstream = args.upstream or (known["era"] if known else "legacy")           # never `auto`: it may spawn a stdio target twice
    image: Optional[str] = None
    if launch.binary is None:
        image = "sha256:" + "0" * 64 if ctx.dry else _service_image(ctx)
    node = "%s/%s/bin/%s" % (provision.OPT_DIR, provision.NODE_RUNTIME, provision.NODE_RUNTIME)
    probe = _bridge_argv(ctx, [node, "--version"], image, False, mounts)
    bridge = _bridge_argv(ctx, bridge_command(launch, ctx.lock, upstream=upstream), image, True, mounts)
    env = _guard_env(ctx)
    probe_guard = guarded(root, ctx.target, "observe", ctx.run_id, SURFACE, PROBE_TIMEOUT, probe, ctx.flow)
    start_guard = guarded(root, ctx.target, "mutate", ctx.run_id, SURFACE, START_TIMEOUT, bridge, ctx.flow)
    if ctx.dry:
        _show(probe_guard)
        _show(start_guard)
        return 0
    _image_missing(ctx, provision.NODE_IMAGE)
    code, _out, err = RUNNER(probe_guard, env=env, cwd=str(root), timeout=PROBE_TIMEOUT)
    if code in (124, 125, 126, 127):                      # the guard's own answers; docker's own 125 to 127 arrive as 123
        raise _guard_stop(code, err, "the bridge's glibc check")
    if code != 0:
        raise Stop(4, "%s (docker said: %s)" % (UNSUPPORTED % plain_text(launch.name, 64), _brief(err)))
    code, out, err = RUNNER(start_guard, env=env, cwd=str(root), timeout=START_TIMEOUT)
    if code in GUARD_CODES:
        raise _guard_stop(code, err, "the bridge")
    if code != 0:
        reason = _brief(err)
        if "already in use" in err:
            reason = "a container of this name stands: run mcp_cmd.py down first"
        raise Stop(4, "the bridge could not start: %s" % reason)
    container = target_run.name(ctx.run_id, TARGET_ROLE)
    _await_bridge(ctx, container)
    write_endpoint(ctx.run_dir, Endpoint(bridge_url(), "stdio", container, ctx.target, upstream))
    sys.stdout.write(json.dumps({"tool": "bridge", "url": bridge_url(), "transport": "stdio", "container": container, "started": True, "upstream": upstream}) + "\n")
    return 0


def _service_image(ctx: Ctx) -> str:
    try:
        return target_run.service_image(ctx.root, ctx.run_id, ctx.launch.service or "", runner=RUNNER)
    except target_run.Refused as exc:
        raise Stop(4, plain_text(str(exc), 300))


def _await_bridge(ctx: Ctx, container: str) -> None:
    """The container must still stand a moment after its start: a server that exits at once (a bad command, a missing file) is `unsupported` or failed, with its last log lines."""
    for _ in range(BRIDGE_POLLS):
        SLEEP(1.0)
        code, out, _err = RUNNER(["docker", "inspect", "--format", "{{.State.Running}} {{.State.ExitCode}}", container], env=None, cwd=str(ctx.root), timeout=60.0)
        state = (out or "").split()
        if code != 0 or state[:1] != ["true"]:
            _lcode, logs, lerr = RUNNER(["docker", "logs", "--tail", "20", container], env=None, cwd=str(ctx.root), timeout=60.0)
            tail = _brief((logs or "") + "\n" + (lerr or ""))
            raise Stop(4, "the bridge's container exited at once (%s): %s" % (state[1] if len(state) > 1 else "no state", tail or "no log"))


def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    removed = target_run.cleanup(root, args.run, RUNNER)
    try:
        endpoint_path(run_dir).unlink()
    except FileNotFoundError:
        pass
    sys.stdout.write(json.dumps({"tool": "bridge", "removed": removed}) + "\n")
    return 0


# ---------------------------------------------------------------- conformance

def _checks_files(folder: Path) -> List[Path]:
    found: List[Path] = []
    results = folder / "results"
    if not results.is_dir() or results.is_symlink():
        return found
    for entry in sorted(results.iterdir())[:2000]:
        path = entry / "checks.json"
        if entry.is_dir() and not entry.is_symlink() and path.is_file() and not path.is_symlink():
            found.append(path)
    return found


def _count_checks(folder: Path) -> int:
    total = 0
    for path in _checks_files(folder):
        document = importkit.read_json(path, base=folder)
        if not isinstance(document, list):
            raise ValueError("checks.json is not a list")
        total += len(document)
    return total


CONFORMANCE_NOTE = "exit is the suite's own code (1 = some check failed); only scored_failures can become candidates"


def _conformance_counts(folder: Path, bridged: bool) -> Dict[str, object]:
    """The failing checks of one suite run by what they are, for the printed summary: `scored_failures`, `informational_failures`, `harness_errors`, `rate_limited`, `transport_errors` and
    the `note` that says what the suite's `exit` means (`mcp_results.tally`: the importer's own classification, so the numbers agree with what `mcp_results.py` will score). A file that cannot be read adds nothing."""
    scenarios: List[Tuple[str, List[dict]]] = []
    for path in _checks_files(folder):
        try:
            document = importkit.read_json(path, base=folder)
        except (ValueError, OSError):
            continue
        if isinstance(document, list):
            scenarios.append((mcp_results.scenario_of(path.parent.name), [c for c in document if isinstance(c, dict)]))
    return {**mcp_results.tally(scenarios, bridged=bridged), "note": CONFORMANCE_NOTE}


NEEDS_CREDENTIAL = "the endpoint needs a credential: pass --role"


def cmd_conformance(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    ctx = _prepare(args, root, environ)
    with role_session(ctx):                                  # `--role`: the header forwarder stands for the length of the suite and is removed after it
        return _conformance(args, ctx)


def _conformance(args: argparse.Namespace, ctx: Ctx) -> int:
    assert ctx.endpoint is not None
    root = ctx.root
    run_dir = ctx.run_dir
    requirements = args.requirements
    try:
        words = conformance_argv(ctx.call_url, requirements, args.scenario)       # the endpoint's own URL, or the forwarder's when a role is bound: the suite sends the token without holding it
    except ValueError as exc:
        raise Stop(2, str(exc))
    if not ctx.dry and ctx.role is None and ctx.endpoint.transport == "http":
        started = time.monotonic()
        first = run_inspector(ctx, inspector_argv(ctx.call_url, "initialize", era=era_of(requirements)), era=era_of(requirements), method="initialize")
        if first.status == "auth":                           # a 401 on `initialize`: every check would be the suite's, not the server's, so the suite does not run
            cmdkit.ledger_note(root, ctx.run_id, {"scanner": CONFORMANCE, "status": "failed", "exit": first.exit, "results": 0, "seconds": round(time.monotonic() - started, 3),
                                                   "error": NEEDS_CREDENTIAL}, surface=SURFACE)
            sys.stdout.write(json.dumps({"tool": CONFORMANCE, "status": "not_run", "reason": NEEDS_CREDENTIAL, "call": first.n}) + "\n")
            warn(NEEDS_CREDENTIAL)
            return 4
    base = ctx.surface_dir / "conformance"
    base.mkdir(parents=True, exist_ok=True)
    number, folder = cmdkit.out_dir(base, create=not ctx.dry)
    mount_source = base if ctx.dry else folder             # a dry run has no numbered folder: the mount is shown with its parent
    mounts = [Mount(mount_source, "/out", "rw")]
    try:
        command = provision.node_argv(CONFORMANCE, words, lock=ctx.lock, environ=ctx.environ, network=ctx.endpoint.netns, name=provision.node_name(ctx.run_id, CONFORMANCE),
                                      mounts=mounts, workdir="/out", root=root)
    except provision.NotInstalled as exc:
        raise Stop(4, "%s (%s)" % (plain_text(str(exc), 200), _install_hint(exc, CONFORMANCE)))
    except ValueError as exc:
        raise Stop(2, plain_text(str(exc), 300))
    guard = guarded(root, ctx.target, "active-scan", ctx.run_id, SURFACE, CONFORMANCE_TIMEOUT, command, ctx.flow)
    if ctx.dry:
        _show(guard)
        return 0
    known = read_found_era(run_dir)
    if known is not None and era_of(requirements) != known["era"]:
        warn("the inventory found the %s era (%s); a run under %s can only be scored if the server speaks both" % (known["era"], known["protocol_version"], requirements))
    document = {"schema": INVOCATION_SCHEMA, "tool": CONFORMANCE, "requirements": requirements, "scenario": args.scenario, "era": era_of(requirements),
                "transport": ctx.endpoint.transport, "bridged": ctx.endpoint.transport == "stdio", "role": ctx.role}
    write_json_atomic(folder / "invocation.json", document)
    _image_missing(ctx, provision.NODE_IMAGE)
    tool_label = "node-" + CONFORMANCE
    code: Optional[int] = None
    try:
        code, out, err, seconds = _run_guarded(ctx, "active-scan", command, CONFORMANCE_TIMEOUT, _guard_env(ctx))
    finally:
        if code is None or code == 124:                      # the runner raised, or the guard timed out: the suite's container may still stand
            sandbox.remove_tool_containers(root, ctx.run_id, RUNNER, tool=tool_label)
    write_json_atomic(folder / "invocation.json", document)
    return scanrun.finish(root, ctx.run_id, tool=CONFORMANCE, label="the conformance suite", surface=SURFACE, folder=folder, code=code, out=out, err=err, seconds=seconds,
                          ok_codes=(0, 1), count=lambda: _count_checks(folder), reported=lambda _folder, _log: bool(_checks_files(folder)),
                          missing_text="the suite left no checks.json", timeout_note="the conformance suite timed out",
                          summary_extra={"requirements": requirements, "run": number},
                          after=lambda ran: _conformance_counts(folder, ctx.endpoint.transport == "stdio") if ran else {})


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp_cmd.py", allow_abbrev=False, description="The MCP server under test: bridge, inventory, calls and conformance, all through the guard.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def common_args(p: argparse.ArgumentParser, target: bool = False, role: bool = False) -> None:
        p.add_argument("--run", required=True)
        if target:
            p.add_argument("--target", required=True, metavar="mcp:NAME", help="the mcp target of the confirmed scope")
        if role:
            p.add_argument("--role", metavar="NAME", help="present the bearer token of this scope role (its `token: ${VAR}` entry; the value is read from this process's environment, or else the token the run's `api_cmd.py login` stored, and never "
                                                          "enters a command line) to an http target")
        p.add_argument("--flow", help="the flow whose approval a production action needs")
        p.add_argument("--dry-run", action="store_true", help="print the guard command (one JSON list per line) and start nothing")

    p = sub.add_parser("up", help="start the target behind the bridge (stdio) or find its loopback URL, a port of the run's sandbox (http)", allow_abbrev=False)
    common_args(p, target=True)
    p.add_argument("--upstream", choices=UPSTREAM_CHOICES, help="the era the bridge speaks to the server (default: the era an inventory found, else legacy; never auto)")
    p.set_defaults(func=cmd_up)
    p = sub.add_parser("inventory", help="initialize, then list the tools, resources, templates and prompts", allow_abbrev=False)
    common_args(p, role=True)
    p.add_argument("--target", metavar="mcp:NAME", help="the mcp target (default: the only one of the scope)")
    p.add_argument("--era", choices=ERA_CHOICES, default="auto", help="the era `initialize` asks for (default auto; the era it finds is pinned for the lists)")
    p.set_defaults(func=cmd_inventory)
    p = sub.add_parser("call", help="one Inspector call, recorded as runs/<run>/mcp/calls/<n>.json", allow_abbrev=False)
    common_args(p, role=True)
    p.add_argument("--target", metavar="mcp:NAME", help="the mcp target (default: the only one of the scope)")
    p.add_argument("--method", required=True, choices=INSPECTOR_METHODS)
    p.add_argument("--era", choices=ERA_CHOICES, help="default: the era the inventory found, else auto")
    p.add_argument("--tool-name")
    p.add_argument("--args-json", help="the arguments of tools/call, a JSON object")
    p.add_argument("--uri", help="the resource of resources/read")
    p.add_argument("--prompt-name")
    p.add_argument("--prompt-arg", action="append", metavar="K=V")
    p.add_argument("--cursor")
    p.add_argument("--print-text", action="store_true", help="add `text` to the printed line: the text parts of the answer (or the error's message), masked and cleaned like every output")
    p.add_argument("--expect-text", metavar="SUBSTR", help="assert that the answer's text (the same as --print-text) contains SUBSTR: the printed line gets `expect: {text, found}`, and exit 4 when it does not")
    p.set_defaults(func=cmd_call)
    p = sub.add_parser("conformance", help="run the official suite against the endpoint (active-scan)", allow_abbrev=False)
    common_args(p, role=True)
    p.add_argument("--target", metavar="mcp:NAME", help="the mcp target (default: the only one of the scope)")
    p.add_argument("--requirements", required=True, choices=REQUIREMENTS, help="the requirement set, which also fixes the wire")
    p.add_argument("--scenario", help="refused: the suite does not take one scenario together with a requirement set (kept so that the refusal has a name)")
    p.set_defaults(func=cmd_conformance)
    p = sub.add_parser("down", help="remove the run's target and Node tool containers", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_down)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {target_run.Refused: 4, target_run.StartFailed: 4})


if __name__ == "__main__":
    sys.exit(main())
