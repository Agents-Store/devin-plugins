"""Maestro flows on the run's device: install the APK, check a flow, run flows. `maestro_cmd.py install`, `check` and `test`. On an iOS simulator (`device.py up --backend mac-ssh`) the same three
commands act on the Mac: `install` puts the `.app` that `build_app.py build-ios-simulator` left there onto the simulator (`simctl install`, after its bundle id was read again on the Mac), and `test
[--where mac]` runs the pinned darwin-arm64 Maestro ON THE MAC against the simulator's UDID (`maestro --device <udid> test ...`, a checked private copy of the flows shipped to a folder of the Mac,
the role's values in a mode-0600 file there that is sourced and removed, never on a command line), then fetches the JUnit report and the artifacts back (`macssh.safe_untar`) and removes the folder.
A custom-scheme `openLink` is refused on iOS (no Info.plist is imported into the app model), and the on-device driver of an iOS run is not stopped by name (UNVERIFIED).

Every command that touches the app goes through `qa_guard.py run --target app:<package> --surface android --class <class>`: the install and the
logcat capture through `adbtool.guarded` (the class is the guard's own: `mutate` and `observe`), the Maestro run through the guard at class `mutate`
with the pinned `maestro` of the lock, the pinned JDK 17 and nothing else. Maestro never installs, updates or reports anything: its environment is an
allow-list (`maestro_env`), its telemetry switches are the ones of the plan's Global Constraints (`MAESTRO_CLI_NO_ANALYTICS=1`, never `0` or `false`:
any value disables it), and no flag of it that sends a screenshot to a cloud is ever passed (`--analyze`; the `*WithAI` commands are refused in a flow).

- `install` re-reads the package of the APK (`build_app.package_of`) before `adb -s S install -r -t`, with no `-g`: another package than the scope's app
  is exit 4 and installs nothing. The default APK is `runs/<run>/mobile/app.apk` and its sha256 must be the one `build.json` holds (exit 5 otherwise); an
  `--apk PATH` is read the way `build_app.py` reads it. What is installed is a private copy of the file that was checked, not the file.
- `check` and `test` first read every flow (`check_flow`): through the pinned yq as two YAML documents, a header and its commands. The header's `appId` is the
  scope's app, its `name` is the file's stem, the commands are a closed list, and `runScript`, `evalScript`, every `*WithAI`, an `openLink` outside the scope, a
  `runFlow` outside the flow's folder, any `${...}` that is not a `${MAESTRO_<NAME>}` variable, and an `appId` of another app are refused. An `openLink` is an
  http(s) URL of a scope target, or a deep link: a custom scheme that a deep-link intent filter of the scope's app declares in the manifest that
  `app_model.py import-android-manifest` put in the app model (and, where the filter names a host, that host). Without an imported manifest a custom
  scheme is refused, and `intent:`, `market:`, `tel:`, `sms:`, `mailto:`, `file:`, `content:` and `javascript:` are always refused. A flow that puts a role
  variable into any command (`inputText`, a `launchApp` argument, a selector, an `env`) has typed a role value: its images are deleted after the run and never kept as evidence (`typed.json`, read by `mobile_results.py`).
- `test` reads every flow file once (regular files only, no link) and runs Maestro on a checked private copy of them in `<out>/flows/` (`Snapshot`).
- `test` runs `maestro --device S test --format junit --output <out>/report.xml --test-output-dir <out>/artifacts --debug-output <out>/debug FLOW` into
  `runs/<run>/mobile/maestro/<n>/`, then captures `adb logcat -d` (masked, bounded) and writes the ledger note of scanner `maestro`. A role's values reach Maestro
  only as `MAESTRO_<NAME>` environment variables (`role_env`; the role's `token` is not one of them), never in a command line. `--dry-run` prints the guarded commands and runs none.

A driver that did not start (Maestro on an API 35 emulator is UNVERIFIED) is a failed run with a hint, never a finding. Exit codes: 0 ok, 2 usage, 4 refused or
unavailable, 5 bad state or a checksum mismatch, 124 to 127 as the guard reports them.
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
import shlex
import shutil
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import adbtool  # noqa: E402
import app_model  # noqa: E402
import build_app  # noqa: E402
import cmdkit  # noqa: E402
import importkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
import common  # noqa: E402
from common import paths, write_json_atomic  # noqa: E402
import devstate  # noqa: E402
from devstate import Device, DeviceStateError  # noqa: E402
import kvm  # noqa: E402
import macssh  # noqa: E402
import mobile_results  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
import scanrun  # noqa: E402
import secrets_scrub  # noqa: E402
from scope import TargetError, match_targets  # noqa: E402

SURFACE = "android"
IOS_SURFACE = macssh.SURFACE
TOOL = "maestro"
DRY_SCHEMA = "deep-qa/maestro-dry-run@1"
FOLDER = ("mobile", "maestro")
FLOWS_COPY = "flows"                      # the checked copy of the flows that a run executes, inside its output folder
TEST_TIMEOUT_S = 1800.0
INSTALL_TIMEOUT_S = 300.0
LOGCAT_TIMEOUT_S = 120.0
LOGCAT_ARGS = ("logcat", "-d", "-v", "threadtime", "-t", "20000")
LOGCAT_LIMIT = 4 * 1024 ** 2
LOG_LIMIT = 1024 ** 2
FLOW_LIMIT = 256 * 1024
MAX_FLOWS = 50
MAX_FILES = 50                            # flow files one check reads, the subflows included
MAX_COMMANDS = 2000
MAX_DEPTH = 12
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
TELEMETRY = ("DO_NOT_TRACK", "MAESTRO_CLI_NO_ANALYTICS", "MAESTRO_DISABLE_UPDATE_CHECK", "MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED")
ROLE_FIELDS_NOT_PASSED = ("name", "token")                         # the role's name is no value; a bearer token is for the API tools, and its variable may be unset by design
RESERVED_ROLE_FIELDS = ("cli_", "disable_", "driver_")          # `MAESTRO_CLI_*`, `MAESTRO_DISABLE_*` and `MAESTRO_DRIVER_*` are Maestro's own switches
DRIVER_HINT = "try an API 34 emulator: device.py up --api 34"
IOS_DRIVER_HINT = "check the Mac: the Xcode licence and first-launch tasks (xcodebuild -runFirstLaunch), Java 17, the pinned Maestro and a booted simulator (Maestro builds its iOS driver on first use)"
LOST_HINT = "check the device (device.py status; device.py down then up if it does not answer, and then maestro_cmd.py install again: a restarted device may not hold the app) and run the flow once more through the guard; the plugin never re-runs it itself: the failure is the infrastructure's, never a finding"
DRIVER_PACKAGES = ("dev.mobile.maestro", "dev.mobile.maestro.test")     # Maestro's on-device driver and its instrumentation: still running after a run (live run of 2026-12-12)
STOP_TIMEOUT_S = 60.0

# The closed list of commands a flow may use (TOOLS 2.3 minus what runs code, reaches the cloud or leaves the app); a live check may widen it.
COMMANDS = frozenset((
    "launchApp", "stopApp", "killApp", "clearState", "tapOn", "doubleTapOn", "longPressOn", "inputText", "inputRandomText", "inputRandomNumber",
    "inputRandomEmail", "inputRandomPersonName", "eraseText", "hideKeyboard", "pressKey", "back", "scroll", "scrollUntilVisible", "swipe", "assertVisible",
    "assertNotVisible", "takeScreenshot", "waitForAnimationToEnd", "extendedWaitUntil", "openLink", "runFlow", "repeat", "retry"))
APP_COMMANDS = ("launchApp", "stopApp", "killApp", "clearState")           # their `appId` (or their one string) names the app they act on
HEADER_KEYS = frozenset(("appId", "name", "tags", "properties", "env"))
NESTED_KEYS = {"runFlow": ("file", "commands", "when", "env", "label"), "repeat": ("times", "while", "commands", "file", "label"),
               "retry": ("maxRetries", "commands", "file", "label")}
CONDITION_KEYS = frozenset(("visible", "notVisible", "platform"))
_VARIABLE = re.compile(r"\$\{([^}]*)\}")
_ROLE_VARIABLE = re.compile(r"MAESTRO_[A-Z][A-Z0-9_]*", re.ASCII)
_ANY_ROLE_REFERENCE = re.compile(r"\$\{MAESTRO_[A-Z][A-Z0-9_]*\}", re.ASCII)
_SCREENSHOT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,99}", re.ASCII)
_TAGS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}(?:,[A-Za-z0-9][A-Za-z0-9._-]{0,39}){0,9}", re.ASCII)
_FIELD = re.compile(r"[a-z][a-z0-9_]{0,39}", re.ASCII)
_VAR_REFERENCE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
_DRIVER_FAILURE = re.compile(r"driver\b.{0,60}\bdid not start|failed to start\b.{0,40}\bdriver|unable to launch\b.{0,40}\bdriver", re.I | re.S)
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):", re.ASCII)
REFUSED_SCHEMES = frozenset(("intent", "market", "tel", "sms", "mailto", "file", "content", "javascript"))      # they leave the app or run code: no manifest makes them a deep link
WEB_SCHEMES = ("http", "https", "ftp")        # judged by the scope's hosts and by nothing else, spelled with `://` in any case: never a deep link, whatever a manifest declares
_FLOW_SUFFIXES = (".yaml", ".yml")
_CONFIG_NAMES = ("config.yaml", "config.yml")

# ---------------------------------------------------------------- the seams (a test never runs Maestro, adb, docker or ssh)

RUN: Callable[[Sequence[str], Mapping[str, str], str, float, Path], int] = build_app._step       # the same step runner as the build's: no stdin, a private log, its own process group
CLOCK: Callable[[], float] = time.monotonic


class Refused(Exception):
    """A flow that the plugin does not run: the reason names the file's command and never a value."""


# ---------------------------------------------------------------- reading a flow

@dataclass
class Context:
    """What the check of one flow needs: the scope's app, the scope, the reader of a YAML file (its documents), the folder that a `runFlow` may not leave."""
    app: str
    scope: Any
    read: Callable[[Path], List[object]]
    top: str                                    # the real path of the flow's own folder
    seen: Dict[str, bool] = field(default_factory=dict)       # real path of a file read -> whether it typed a role value
    commands: int = 0
    links: Tuple[Tuple[str, Optional[str]], ...] = ()          # the `(scheme, host)` deep links of the scope app that an imported manifest declares


def _taken(path: Path) -> bool:
    """Whether something stands at `path`; what cannot be checked counts as taken (the caller refuses to put a file there)."""
    try:
        return importkit.present(path)
    except importkit.Skip:
        return True


@dataclass
class FlowResult:
    name: str
    typed: bool                                  # a role variable goes into `inputText`, in the flow or in a subflow it runs
    files: List[str]                             # the names of the flow's file and of the subflows it runs
    subflows: List[str] = field(default_factory=list)     # the subflows, as paths below the flow's own folder ('/'-separated)


def _texts(node: object) -> Iterator[str]:
    """Every string of a parsed document, keys included, below `node` (a command list's nested commands too: they are checked as commands as well)."""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            yield current
        elif isinstance(current, dict):
            for key, value in current.items():
                stack.append(key)
                stack.append(value)
        elif isinstance(current, list):
            stack.extend(current)


def _check_text(text: str, where: str) -> None:
    """A `${...}` that is not one role variable is a JavaScript expression, which Maestro evaluates on this machine: refused everywhere."""
    for found in _VARIABLE.finditer(text):
        if _ROLE_VARIABLE.fullmatch(found.group(1)) is None:
            raise Refused("%s holds a ${...} expression: only ${MAESTRO_<NAME>} role variables are allowed, never a script" % where)
    if "${" in _VARIABLE.sub("", text):
        raise Refused("%s holds an unfinished ${ expression" % where)


def _check_all_texts(node: object, where: str) -> None:
    for text in _texts(node):
        _check_text(text, where)


def _app_id(value: object, ctx: Context, where: str) -> None:
    if not isinstance(value, str) or value != ctx.app:
        raise Refused("%s names another app than the scope's: a flow acts on %s only" % (where, ctx.app))


def _host_taken(declared: str, host: str) -> bool:
    """Whether a filter's `android:host` takes `host`: the same name, or any subdomain for `*.name` (Android's one wildcard)."""
    if declared.startswith("*."):
        suffix = declared[1:]
        return len(host) > len(suffix) and host.endswith(suffix)
    return declared == host


def _deep_link(link: str, ctx: Context) -> None:
    """A link with a custom scheme: refused unless a deep-link filter of the scope app, recorded from its manifest, declares the scheme and (when it
    names hosts) takes this link's host."""
    found = _SCHEME.match(link)
    if found is None or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in link):
        raise Refused("openLink takes a link that starts with a scheme and a colon, with no space or control character in it")
    scheme = found.group(1).lower()
    if scheme in WEB_SCHEMES:                       # `_open_link` sends a well-formed web link to the scope; this is what is left, and no filter takes it
        raise Refused("openLink to a %s link needs %s://, and is then judged by the scope's hosts, never by a manifest's filter" % (scheme, scheme))
    if scheme in REFUSED_SCHEMES:
        raise Refused("openLink to a %s: link is never allowed: that scheme leaves the app or runs code, whatever the manifest declares" % scheme)
    try:
        host = (urlsplit(link).hostname or "").lower()
    except ValueError:
        raise Refused("openLink names a link that cannot be read") from None
    if not ctx.links:
        raise Refused("openLink takes an http(s) URL of a scope target, or a deep link of the app's own manifest: no manifest of %s is in the app model, so a link "
                      "of another scheme cannot be judged (run app_model.py import-android-manifest first)" % ctx.app)
    declared = [declared_host for declared_scheme, declared_host in ctx.links if declared_scheme == scheme]
    if not declared:
        raise Refused("no deep-link intent filter of %s declares the scheme %s: a flow opens the app's own deep links only" % (ctx.app, plain_text(scheme, 40)))
    if not any(declared_host is None or _host_taken(declared_host, host) for declared_host in declared):
        raise Refused("the deep-link filters of %s for the scheme %s do not take this host" % (ctx.app, plain_text(scheme, 40)))


def _open_link(argument: object, ctx: Context) -> None:
    link = argument.get("link") if isinstance(argument, dict) else argument
    if not isinstance(link, str):
        raise Refused("openLink takes a link")
    if "${" in link:
        raise Refused("openLink takes a link with no variable in it")
    web = _SCHEME.match(link)
    if web is None or web.group(1).lower() not in WEB_SCHEMES:
        _deep_link(link, ctx)
        return
    if not link[web.end():].startswith("//"):              # `https:host` has no authority: the scope cannot judge it, and nothing else may
        raise Refused("openLink takes %s://host/..., with the two slashes: a link without them cannot be judged against the scope" % web.group(1).lower())
    try:
        found = match_targets(ctx.scope, link)
    except TargetError:
        raise Refused("openLink names a URL the scope cannot judge") from None
    if not found:
        raise Refused("openLink goes to an origin outside the scope: add it to scope.yml first, with the human's agreement")


def _flow_file(raw: object, folder: Path, ctx: Context) -> Path:
    """The subflow file `raw` names, as Maestro resolves it from `folder`: a plain relative path of a regular file inside the flow's own folder."""
    if not isinstance(raw, str) or not raw or "${" in raw or raw.startswith(("/", "~")) or "\\" in raw or "\x00" in raw \
            or any(part in ("", "..") for part in raw.split("/")) or not raw.lower().endswith(_FLOW_SUFFIXES):
        raise Refused("runFlow names a file that is not a plain relative path of a .yaml or .yml file")
    lexical = os.path.normpath(str(folder / raw))
    real = os.path.realpath(lexical)
    if not (real == ctx.top or real.startswith(ctx.top + os.sep)) or real != lexical:
        raise Refused("runFlow names a file outside the flow's folder, or through a link: a subflow is a regular file of that folder")
    path = Path(real)
    if not path.is_file():
        raise Refused("runFlow names a file that does not exist: %s" % plain_text(raw, 80))
    return path


def _subflow(path: Path, ctx: Context) -> bool:
    key = str(path)
    if key in ctx.seen:
        return ctx.seen[key]
    if len(ctx.seen) >= MAX_FILES:
        raise Refused("the flow runs more than %d files" % MAX_FILES)
    ctx.seen[key] = False                       # a flow that runs itself is read once
    typed = check_documents(ctx.read(path), ctx, stem=None, folder=path.parent)
    ctx.seen[key] = typed
    return typed


def _nested(name: str, argument: object, folder: Path, ctx: Context, depth: int) -> bool:
    """`runFlow`, `repeat` and `retry`: a file, inline commands, a condition. True when what they run typed a role value."""
    if isinstance(argument, str) and name == "runFlow":
        return _subflow(_flow_file(argument, folder, ctx), ctx)
    if not isinstance(argument, dict):
        raise Refused("%s takes a file or a mapping" % name)
    unknown = [key for key in argument if key not in NESTED_KEYS[name]]
    if unknown:
        raise Refused("%s has the key %s, which a flow may not use" % (name, plain_text(str(unknown[0]), 40)))
    typed = False
    for key in ("when", "while"):
        if key in argument:
            condition = argument[key]
            if not isinstance(condition, dict) or not set(condition) <= CONDITION_KEYS:
                raise Refused("%s.%s is a condition of visible, notVisible and platform only (a `true:` expression is a script)" % (name, key))
    if argument.get("file") is not None:
        typed = _subflow(_flow_file(argument["file"], folder, ctx), ctx) or typed
    if argument.get("commands") is not None:
        typed = _check_commands(argument["commands"], folder, ctx, depth + 1) or typed
    if argument.get("file") is None and argument.get("commands") is None and name != "runFlow":
        raise Refused("%s runs a file or commands" % name)
    return typed


def _check_commands(items: object, folder: Path, ctx: Context, depth: int) -> bool:
    if not isinstance(items, list) or depth > MAX_DEPTH:
        raise Refused("a flow's commands are a list nested at most %d deep" % MAX_DEPTH)
    typed = False
    for item in items:
        ctx.commands += 1
        if ctx.commands > MAX_COMMANDS:
            raise Refused("a flow of more than %d commands" % MAX_COMMANDS)
        if isinstance(item, str):
            name, argument = item, None
        elif isinstance(item, dict) and len(item) == 1:
            name, argument = next(iter(item.items()))
        else:
            raise Refused("a command is a name or a mapping of one name")
        if not isinstance(name, str) or name not in COMMANDS:
            reason = "that runs code or reaches a cloud" if name in ("runScript", "evalScript") or str(name).endswith("WithAI") else "that is not on the list"
            raise Refused("the command %s is not allowed (%s)" % (plain_text(str(name), 40), reason))
        if name in APP_COMMANDS:
            if isinstance(argument, str):
                _app_id(argument, ctx, name)
            elif isinstance(argument, dict) and "appId" in argument:
                _app_id(argument["appId"], ctx, name)
        elif name == "openLink":
            _open_link(argument, ctx)
        elif name == "takeScreenshot":
            label = argument.get("path") if isinstance(argument, dict) else argument
            if label is not None and (not isinstance(label, str) or _SCREENSHOT_NAME.fullmatch(label) is None):
                raise Refused("takeScreenshot names a picture by a plain name, never a path")
        elif name in NESTED_KEYS:
            typed = _nested(name, argument, folder, ctx, depth) or typed
        if any(_ANY_ROLE_REFERENCE.search(text) for text in _texts(argument)):
            typed = True                                              # any command whose text carries a role variable (`inputText`, a `launchApp` argument, a selector, an `env` of `runFlow`): its images are not kept
        if name in NESTED_KEYS:
            rest = {k: v for k, v in argument.items() if k != "commands"} if isinstance(argument, dict) else argument      # the nested commands were judged one by one
        elif isinstance(argument, dict) and "commands" in argument:
            raise Refused("the command %s has the key commands, which only runFlow, repeat and retry take" % name)
        else:
            rest = argument
        _check_all_texts(rest, "the command %s" % name)
    return typed


def check_documents(documents: Sequence[object], ctx: Context, *, stem: Optional[str], folder: Path) -> bool:
    """Judge the documents of one flow file: `[header, commands]`, or `[commands]` for a subflow without a header. `stem` is the file's stem for a flow that
    `test` runs itself (its header must name the scope's app and be named as its file is), None for a subflow. True when the flow typed a role value.
    Refused for everything a flow may not do."""
    docs = list(documents)
    if not docs or len(docs) > 2:
        raise Refused("a flow file is a header, ---, and its commands")
    header = commands = None
    if len(docs) == 2:
        header, commands = docs
    elif isinstance(docs[0], dict):
        header = docs[0]
    else:
        commands = docs[0]
    if stem is not None and header is None:
        raise Refused("a flow starts with a header: appId and name, then ---")
    if header is not None:
        if not isinstance(header, dict) or not set(header) <= HEADER_KEYS:
            unknown = [k for k in (header if isinstance(header, dict) else {}) if k not in HEADER_KEYS]
            raise Refused("the header of a flow holds %s: only %s are allowed (hooks and scripts are not)"
                          % (plain_text(str(unknown[0]), 40) if unknown else "something that is not a mapping", ", ".join(sorted(HEADER_KEYS))))
        _check_all_texts(header, "the header")
        if "appId" in header or stem is not None:
            _app_id(header.get("appId"), ctx, "the header")
        if stem is not None and header.get("name") != stem:
            raise Refused("the flow's name must be the file's stem (%s): the report names a flow by it" % plain_text(stem, 60))
    if commands is None:
        raise Refused("the flow has no commands after its header")
    return _check_commands(commands, folder, ctx, 0)


def check_flow(path: Path, *, root: Path, run_id: str, app: str, scope: Any,
               read: Optional[Callable[[Path], List[object]]] = None) -> FlowResult:
    """Read the flow file `path` (a header and its commands, as the pinned yq reads two documents) and judge it and the subflows it runs. Refused for
    everything the module docstring lists. `read` is a test's reader; the real one is `app_model.yaml_to_json` with `max_documents=2`."""
    path = Path(path)
    stem = path.stem
    if path.suffix.lower() not in _FLOW_SUFFIXES or paths.FLOW_RE.fullmatch(stem) is None:
        raise Refused("a flow file is <name>.yaml or <name>.yml, its name lower-case letters, digits, '.', '_' and '-' only: %s" % plain_text(path.name, 60))
    if path.is_symlink():
        raise Refused("a flow file is a regular file, not a link")
    reader = read if read is not None else _yaml_reader(run_id)
    real = Path(os.path.realpath(str(path)))
    ctx = Context(app, scope, reader, os.path.realpath(str(real.parent)), links=_deep_links(root, app))
    ctx.seen[str(real)] = False
    typed = check_documents(reader(real), ctx, stem=stem, folder=real.parent)
    subflows = sorted(os.path.relpath(p, ctx.top).replace(os.sep, "/") for p in ctx.seen if p != str(real))
    return FlowResult(stem, typed, sorted(str(Path(p).name) for p in ctx.seen), subflows)


def _deep_links(root: Path, app: str) -> Tuple[Tuple[str, Optional[str]], ...]:
    """The deep links of `app` that a manifest imported into the project's app model declares; none when the model holds no manifest of it or cannot be read."""
    try:
        return tuple(app_model.deep_links(app_model.load(Path(root)), app))
    except (ValueError, OSError):
        return ()


def _yaml_reader(run_id: str) -> Callable[[Path], List[object]]:
    def read(path: Path) -> List[object]:
        try:
            if path.stat().st_size > FLOW_LIMIT:
                raise Refused("a flow file is at most %d bytes: %s" % (FLOW_LIMIT, plain_text(path.name, 60)))
            found = app_model.yaml_to_json(path, run_id, max_documents=2)
        except provision.NotInstalled as exc:
            raise Stop(4, str(exc))
        except provision.IntegrityError as exc:
            raise Stop(5, "tools.lock.json: %s" % exc)
        except app_model.Exit as exc:
            raise Stop(exc.code, exc.message)
        except OSError:
            raise Refused("a flow file cannot be read: %s" % plain_text(path.name, 60)) from None
        return found if isinstance(found, list) else [found]
    return read


def _read_regular(top: Path, path: Path) -> bytes:
    """The bytes of a flow file, read once: below `top` with no link on the way, opened without following a link, a regular file of at most `FLOW_LIMIT` bytes."""
    try:
        relative = path.relative_to(top)
        here = top
        for part in relative.parts:
            here = here / part
            if stat.S_ISLNK(os.lstat(str(here)).st_mode):
                raise Refused("%s is a link: a flow is a regular file" % plain_text(str(relative), 80))
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except (OSError, ValueError):
        raise Refused("a flow file cannot be read as a regular file: %s" % plain_text(path.name, 60)) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > FLOW_LIMIT:
            raise Refused("a flow file is a regular file of at most %d bytes: %s" % (FLOW_LIMIT, plain_text(path.name, 60)))
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(FLOW_LIMIT + 1)
    finally:
        if fd >= 0:
            os.close(fd)


class Snapshot:
    """The flows a run executes: each file (and each subflow) is read once, checked, and written with the same relative layout into a fresh private folder, and Maestro
    is run on that copy. What was judged is what runs: a link that appears later, or an edit made after the check, changes nothing. `verify` compares the copy with
    what was read just before the run."""

    def __init__(self, run_id: str, src: Path, dst: Path) -> None:
        self.src, self.dst, self.digests = src, dst, {}                       # type: ignore[var-annotated]
        self.parse = _yaml_reader(run_id)

    def read(self, path: Path) -> List[object]:
        data = _read_regular(self.src, path)
        relative = path.relative_to(self.src)
        digest = hashlib.sha256(data).hexdigest()
        target = self.dst / relative
        if self.digests.get(str(relative), digest) != digest:
            raise Stop(5, "%s changed while it was being checked" % plain_text(str(relative), 80))
        if str(relative) not in self.digests:
            folder = self.dst
            for part in relative.parts[:-1]:
                folder = folder / part
                try:
                    os.mkdir(str(folder), 0o700)
                except FileExistsError:
                    pass
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            self.digests[str(relative)] = digest
        return self.parse(target)

    def verify(self) -> None:
        """Stop 5 unless every file of the copy is still what was read, and the copy holds nothing else."""
        found = {}
        for here, dirs, files in os.walk(str(self.dst), followlinks=False):
            for name in files + [d for d in dirs if os.path.islink(os.path.join(here, d))]:
                found[os.path.relpath(os.path.join(here, name), str(self.dst))] = os.path.join(here, name)
        try:
            same = set(found) == set(self.digests) and all(hashlib.sha256(Path(found[k]).read_bytes()).hexdigest() == v for k, v in self.digests.items())
        except OSError:
            same = False
        if not same:
            raise Stop(5, "the copy of the flows changed after it was checked: nothing was run")


# ---------------------------------------------------------------- the role's values and Maestro's environment

def role_env(scope: Any, role: str, environ: Mapping[str, str]) -> Dict[str, str]:
    """The role's values as the `MAESTRO_<NAME>` variables a flow reads as `${MAESTRO_<NAME>}`: one per field of the role but its `name` and its `token` (a
    role with `username` and `password` gives `MAESTRO_USERNAME` and `MAESTRO_PASSWORD`). The `token` field never becomes a variable, set or not: a UI flow types
    the role's credentials and has no use for a bearer token, and a role that logs in at run time (`api_cmd.py login`) names a `token` variable that is unset
    by design. The value comes from the variable the scope names; a value never goes into a command line. ValueError (a usage error) names the role and the variable, never a value. Whether Maestro 2.13.0 exposes such variables is UNVERIFIED;
    the fallback is a mode-0600 copy of the flow with the values written in, removed after the run."""
    found = next((r for r in getattr(scope, "roles", ()) if isinstance(r, dict) and r.get("name") == role), None)
    if found is None:
        raise ValueError("scope.yml has no role %s" % plain_text(str(role), 60))
    out: Dict[str, str] = {}
    for key, reference in found.items():
        if key in ROLE_FIELDS_NOT_PASSED:
            continue
        match = _VAR_REFERENCE.fullmatch(reference) if isinstance(reference, str) else None
        if _FIELD.fullmatch(key) is None or key.startswith(RESERVED_ROLE_FIELDS) or match is None:
            raise ValueError("role %s: the field %s cannot become a MAESTRO_ variable" % (plain_text(str(role), 60), plain_text(str(key), 40)))
        value = environ.get(match.group(1), "")
        if not value:
            raise ValueError("role %s: the environment variable %s is not set" % (plain_text(str(role), 60), match.group(1)))
        if any(c in value for c in "\r\n\x00"):
            raise ValueError("role %s: %s holds a line break, which no environment variable can carry safely" % (plain_text(str(role), 60), match.group(1)))
        out["MAESTRO_" + key.upper()] = value
    if not out:
        raise ValueError("role %s has no value to pass" % plain_text(str(role), 60))
    return out


def maestro_env(lock: dict, environ: Mapping[str, str], extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """The environment of the Maestro process: `PATH`, `HOME`, `LANG`, `LC_ALL` and `TMPDIR` of the caller, `JAVA_HOME` of the pinned JDK 17, the telemetry
    switches (`MAESTRO_CLI_NO_ANALYTICS=1`: any value, even `false`, disables it), and the role's `MAESTRO_<NAME>` variables. The adb server variables
    are dropped, so that nothing points the Maestro of this run at another server or device. Nothing else, no `SCW_*` and no `DEEP_QA_*`."""
    try:
        base = provision.mobile_env(lock, environ)
    except provision.NotInstalled as exc:
        raise Stop(4, "no pinned toolchain for this platform: %s" % exc)
    java = Path(base["JAVA_HOME"])
    if not (java / "bin" / "java").is_file():
        raise Stop(4, "the pinned JDK is not installed: run provision.py install --tool temurin-jdk (the human must agree)")
    env = {name: environ[name] for name in ENV_KEEP if environ.get(name)}
    env.update(extra or {})
    env["JAVA_HOME"] = str(java)
    platform_tools = Path(base["ANDROID_HOME"]) / "platform-tools"
    env["PATH"] = ":".join([str(java / "bin"), str(platform_tools), environ.get("PATH") or os.defpath])
    for name in TELEMETRY:
        env[name] = provision.TELEMETRY_OFF[name]
    for name in kvm.ADB_ENV:
        env.pop(name, None)
    return env


def maestro_path(lock: dict, environ: Mapping[str, str], dry: bool) -> str:
    """The pinned `maestro` of the lock. A dry run only shows the command, so it takes the place where the install would put it."""
    try:
        return str(provision.bin_path(TOOL, TOOL, lock, environ))
    except provision.NotInstalled as exc:
        if not dry:
            raise Stop(4, "maestro is not installed (%s): run provision.py install --tool %s --yes (the human must agree)" % (plain_text(str(exc), 120), TOOL))
    entry = lock["tools"][TOOL]
    return str(provision.release_target(TOOL, lock, environ) / entry["bins"][TOOL])


# ---------------------------------------------------------------- the device and the output folder

def _need_device(root: Path, run_id: str) -> Device:
    cmdkit.need_run(root, run_id)
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None:
        raise Stop(4, "this run has no device: run device.py up first")
    return dev


def _need_tunnel(dev: Device, root: Optional[Path] = None, run_id: Optional[str] = None, environ: Optional[Mapping[str, str]] = None) -> None:
    if dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        raise Stop(4, "the ssh tunnel to the host is not running: without it adb and Maestro would reach a server of their own here; run device.py down, then up again")
    if dev.backend == "mac-ssh" and dev.ports:
        if dev.hop is not None:                                   # the Mac's own ssh to a Docker host: the check is a call to the Mac
            if root is None or run_id is None or environ is None or not macssh.route_alive(root, run_id, dev, environ):
                raise Stop(4, "the Mac's ssh to the Docker host is not running: the simulator would not reach the sandbox; run device.py down, then up again")
        elif not macssh.tunnel_alive(dev.tunnels):
            raise Stop(4, "the ssh tunnel to the Mac is not running: the simulator would not reach the sandbox; run device.py down, then up again")


def _dry(commands: List[List[str]]) -> int:
    sys.stdout.write(json.dumps({"schema": DRY_SCHEMA, "commands": commands}, indent=2) + "\n")
    return 0


def _remove(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass


# ---------------------------------------------------------------- install

def _ios_build_record(run_dir: Path, run_id: str, dev: Device) -> Dict[str, Any]:
    """`mobile/ios-build.json` of this run: its bundle id is the device's app, and the place of the `.app` on the Mac is this run's own folder (nothing else is ever installed)."""
    try:
        record = common.read_json(run_dir / build_app.FOLDER / build_app.IOS_RESULT_FILE, None)
    except ValueError:
        raise Stop(5, "mobile/%s is not valid JSON" % build_app.IOS_RESULT_FILE)
    if not isinstance(record, dict) or record.get("schema") != build_app.IOS_SCHEMA:
        raise Stop(4, "this run has no simulator build: run build_app.py build-ios-simulator first")
    place = record.get("app_on_mac")
    folder = macssh.FOLDER % run_id
    if not isinstance(place, str) or not place.startswith(folder + "/") or build_app._APP_NAME_RE.fullmatch(place[len(folder) + 1:]) is None:
        raise Stop(5, "mobile/%s names a place that is not this run's folder on the Mac" % build_app.IOS_RESULT_FILE)
    if record.get("bundle_id") != dev.app:
        raise Stop(4, "the simulator build is of another app than the device's: nothing was installed")
    return record


def _install_ios(args: argparse.Namespace, root: Path, run_dir: Path, dev: Device, environ: Mapping[str, str]) -> int:
    if args.apk is not None:
        raise Stop(2, "--apk is Android's: the app of an iOS run is the one build_app.py build-ios-simulator left on the Mac")
    record = _ios_build_record(run_dir, args.run, dev)
    place = str(record["app_on_mac"])
    host, config = macssh.mac_of(root, args.run, dev, environ)
    step = macssh.simctl_argv("install", str(dev.udid), place)
    command = macssh.guarded_argv(root, args.run, dev, host, config, step, timeout=INSTALL_TIMEOUT_S)
    if args.dry_run:
        return _dry([command])
    _need_tunnel(dev, root, args.run, environ)
    code, out = macssh.remote_run(host, ["plutil", "-extract", "CFBundleIdentifier", "raw", "-o", "-", place + "/Info.plist"], environ, 60.0, config)      # the bundle id is read again, on the Mac, before anything is installed
    if code != 0 or out.strip() != dev.app:
        raise Stop(4, "the app on the Mac is not of the scope's app %s (plutil exit %d): nothing was installed" % (dev.app, code))
    code, out, err = kvm.run(command, macssh.ssh_env(environ), INSTALL_TIMEOUT_S)
    sys.stdout.write(secrets_scrub.scrub(out))
    sys.stderr.write(secrets_scrub.scrub(err))
    if code == 0:
        cmdkit.ledger_note(root, args.run, {"install": dev.app, "sha256": record.get("sha256"), "source": "build"}, surface=IOS_SURFACE)
    return code


def cmd_install(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    dev = _need_device(root, args.run)
    if dev.backend == "mac-ssh":
        return _install_ios(args, root, run_dir, dev, environ)
    lock = cmdkit.lock_or_stop()
    tc = build_app.toolchain(environ, lock)
    env = build_app.build_env(environ, tc)
    aapt2 = build_app.need_aapt2(tc)
    default = args.apk is None
    folder = run_dir / build_app.FOLDER
    if default:
        source = folder / build_app.APK_FILE
        try:
            record = common.read_json(folder / build_app.RESULT_FILE, None)
        except ValueError:
            raise Stop(5, "mobile/build.json is not valid JSON")
        expected = record.get("sha256") if isinstance(record, dict) else None
        if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
            raise Stop(4, "this run has no built APK: run build_app.py build-android-debug first, or name one with --apk")
    else:
        source = cmdkit.file_arg(root, args.apk, "--apk", build_app.APK_LIMIT)
        if build_app._inside(root / paths.STATE_DIR, source):
            raise Stop(2, "--apk is a file of the state folder (%s): that is never an APK" % paths.STATE_DIR)
        expected = None
    if args.dry_run:
        if not source.is_file():
            raise Stop(4, "the APK cannot be opened as a plain file (gone)")
        _check_apk(source, expected, dev, aapt2, env, sha=build_app._sha256_file(source))
        argv = adbtool.guarded(root, args.run, dev, ["install", "-r", "-t", str(source)], timeout=INSTALL_TIMEOUT_S)
        return _dry([argv])
    _need_tunnel(dev)
    temp, sha = build_app.stage(run_dir, source)
    installable = temp.with_name(".install-%s.apk" % secrets.token_hex(6))
    try:
        _check_apk(temp, expected, dev, aapt2, env, sha=sha)
        os.replace(str(temp), str(installable))              # adb installs a file that ends in .apk: the copy that was just read and checked
        argv = adbtool.guarded(root, args.run, dev, ["install", "-r", "-t", str(installable)], timeout=INSTALL_TIMEOUT_S)
        code, out, err = kvm.run(argv, kvm.local_env(lock, environ), INSTALL_TIMEOUT_S)
    finally:
        _remove(temp)
        _remove(installable)
    sys.stdout.write(secrets_scrub.scrub(out))
    sys.stderr.write(secrets_scrub.scrub(err))
    if code == 0:
        cmdkit.ledger_note(root, args.run, {"install": dev.app, "sha256": sha, "source": "build" if default else "supplied"}, surface=SURFACE)
    return code


def _check_apk(checked: Path, expected: Optional[str], dev: Device, aapt2: Path, env: Mapping[str, str], *, sha: str) -> None:
    """The checks before an install: the sha256 of the default APK is the one `build.json` holds (exit 5), and the package read again from the file is the
    scope's app (exit 4, nothing installed)."""
    if expected is not None and sha != expected:
        raise Stop(5, "mobile/app.apk is not the APK that build.json describes (its sha256 differs): build it again")
    found = build_app.package_of(checked, runner=build_app.RUNNER, aapt2=aapt2, env=env)
    if found != dev.app:
        raise Stop(4, "that APK is of package %s, not of the scope's app %s: nothing was installed" % (found, dev.app))


# ---------------------------------------------------------------- the flows of one command

def _flow_files(root: Path, value: str) -> Tuple[List[Path], Path]:
    """`(the flow files, what Maestro is given)`: the one file `--flow` names, or the `.yaml` and `.yml` files of the folder it names (its top level: what
    `maestro test FOLDER` runs). A folder with a `config.yaml` is refused: a workspace configuration can run hooks and scripts."""
    base = root.resolve()
    target = (base / value).resolve()
    if target.is_dir():
        try:
            target.relative_to(base)
        except ValueError:
            raise Stop(2, "--flow is outside the project (a link that leads out does not count)")
        names = sorted(n for n in os.listdir(str(target)) if n.lower().endswith(_FLOW_SUFFIXES))
        if any(n.lower() in _CONFIG_NAMES for n in names):
            raise Stop(4, "the folder holds a config.yaml: a workspace configuration can run hooks and scripts, so a folder of flows is run without one")
        for n in names:                                              # Maestro runs every such entry of the folder: each must be a plain file that is read here
            if not stat.S_ISREG(os.lstat(str(target / n)).st_mode):
                raise Stop(4, "the folder holds %s, which is not a regular file (a link or a folder): a flow is a regular file" % plain_text(n, 60))
        files = [target / n for n in names]
        if not files:
            raise Stop(2, "--flow names a folder with no .yaml or .yml flow in it")
        if len(files) > MAX_FLOWS:
            raise Stop(2, "--flow names a folder of more than %d flows" % MAX_FLOWS)
        return files, target
    single = cmdkit.file_arg(root, value, "--flow", FLOW_LIMIT)
    if os.path.islink(str(base / value)):
        raise Stop(4, "--flow is a link: a flow is a regular file")
    return [single], single


def _check_flows(root: Path, run_id: str, files: Sequence[Path], scope: Any, app: str,
                 read: Optional[Callable[[Path], List[object]]] = None) -> Tuple[List[FlowResult], Dict[str, bool]]:
    results: List[FlowResult] = []
    typed: Dict[str, bool] = {}
    for path in files:
        try:
            result = check_flow(path, root=root, run_id=run_id, app=app, scope=scope, read=read)
        except Refused as exc:
            raise Stop(4, "%s: %s" % (plain_text(path.name, 60), exc))
        if result.name in typed:
            raise Stop(2, "two flows are named %s" % plain_text(result.name, 60))
        typed[result.name] = result.typed
        results.append(result)
    return results, typed


def cmd_check(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    app = build_app.resolve_flow_app(root, args.run)                      # the device's app, else the scope's one Android (or, with no Android target, iOS) app: a flow can be checked before a device starts
    files, _flow = _flow_files(root, args.flow)
    if len(files) != 1 or not files[0].is_file() or Path(args.flow).suffix.lower() not in _FLOW_SUFFIXES:
        raise Stop(2, "--flow is one flow file")
    results, _typed = _check_flows(root, args.run, files, cmdkit.need_scope(root), app)
    sys.stdout.write(json.dumps({"flow": results[0].name, "typed_role": results[0].typed, "files": results[0].files}) + "\n")
    return 0


# ---------------------------------------------------------------- test

def test_argv(maestro: str, dev: Device, out: Path, flow: Path, tags: Optional[str]) -> List[str]:
    """`maestro --device S test --format junit ...`: the global `--device` goes before `test`; no `-e` (a value in argv), no `--analyze`."""
    argv = [maestro, "--device", dev.serial, "test", "--format", "junit", "--output", str(out / mobile_results.REPORT_FILE),
            "--test-output-dir", str(out / "artifacts"), "--debug-output", str(out / "debug")]
    if tags is not None:
        argv += ["--include-tags", tags]
    return argv + [str(flow)]


def _capture_logcat(root: Path, run_id: str, dev: Device, lock: dict, environ: Mapping[str, str], out: Path) -> bool:
    """`adb logcat -d` through the guard (class observe), masked, cut to its last `LOGCAT_LIMIT` bytes, written mode 0600 next to the report. False when it
    could not be taken (it is a second look, not a reason to fail a run)."""
    argv = adbtool.guarded(root, run_id, dev, LOGCAT_ARGS, timeout=LOGCAT_TIMEOUT_S)
    try:
        code, text, _err = kvm.run(argv, kvm.local_env(lock, environ), LOGCAT_TIMEOUT_S)
    except Stop:
        return False
    if code != 0:
        return False
    data = secrets_scrub.scrub(text).encode("utf-8", "replace")[-LOGCAT_LIMIT:]
    fd = os.open(str(out / mobile_results.LOGCAT_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return True


def _driver_stop_args(package: str) -> List[str]:
    return ["shell", "am", "force-stop", package]


def stop_driver(root: Path, run_id: str, dev: Device, lock: dict, environ: Mapping[str, str]) -> int:
    """Stop Maestro's on-device driver (`am force-stop` of its two packages, through the guard): the number that could not be stopped. Maestro leaves the driver running after a run, and the
    next run then often found the device offline. A failure here is a warning and nothing else."""
    failed = 0
    for package in DRIVER_PACKAGES:
        try:
            argv = adbtool.guarded(root, run_id, dev, _driver_stop_args(package), timeout=STOP_TIMEOUT_S)
            code, _out, _err = kvm.run(argv, kvm.local_env(lock, environ), STOP_TIMEOUT_S)
        except (Stop, OSError):
            code = 1
        failed += 1 if code != 0 else 0
    if failed:
        cmdkit.warn("Maestro's driver could not be stopped on the device (%d of %d commands failed)" % (failed, len(DRIVER_PACKAGES)))
    return failed


_LOST_PREFIX = r"(?:\d\d:\d\d:\d\d\.\d+ \[[ A-Z]{1,6}\] [\w.$]+: \[Command execution\] CommandFailed: |(?:Caused by: )?(?:java\.io\.)?IOException: )"


def _lost_shapes(serial: str) -> "re.Pattern[str]":
    """The two exact shapes in which Maestro's own console and logs say that the adb connection was lost, each alone on its line after Maestro's own prefix:
    `Command failed (host:transport:<serial>): device offline` and `maestro.android.DeviceServerDiedException: Device server died during '<call>' on <serial> (...)`.
    A word in a flow's assertion or in the report (text of the app under test) is never read, and a line that merely contains the words, as an assertion message does, does not match."""
    one = re.escape(serial)
    return re.compile(r"^(?:%s)?Command failed \(host:transport:%s\): device offline[ \t]*$|^(?:maestro\.android\.)?DeviceServerDiedException: Device server died during '[\w ]{1,40}' on %s \("
                      % (_LOST_PREFIX, one, one), re.M)


def device_lost(serial: str, *texts: str) -> bool:
    shapes = _lost_shapes(serial)
    return any(shapes.search(text or "") is not None for text in texts)


LOG_GLOBS = ("debug/.maestro/tests/*/maestro.log", "artifacts/*/*/logs/maestro.log")
LOG_FILES = 6
LOG_TAIL = 262144


def log_text(out: Path) -> str:
    """The tail of Maestro's own logs of one run (`debug/.maestro/tests/<time>/maestro.log`, `artifacts/<time>/<flow>/logs/maestro.log`): the live run found a report that says only
    `Unknown error` while these two say `device offline` and `Device server died`. Plain files only, at most six, the last 256 KiB of each."""
    found: List[str] = []
    for pattern in LOG_GLOBS:
        for path in sorted(out.glob(pattern))[:LOG_FILES]:
            if os.path.islink(str(path)) or not path.is_file():
                continue
            found.append(build_app.read_tail(path, LOG_TAIL))
    return "\n".join(found)


ALL_FAILED_HINT = ("every flow failed: if the app does not open, read the simulator log of the app (xcrun simctl spawn <udid> log show --last 10m) on the Mac")


def _failures(report: Path) -> Dict[str, Any]:
    """`{"failures": [{"flow", "why"}]}` for the failed cases of a report (at most 10, the message masked and cut: `mobile_results.failed_cases`), else `{}`: nothing failed, no report, or a report that cannot be read."""
    try:
        found = mobile_results.failed_cases(report) if report.is_file() else []
    except (ValueError, OSError):
        return {}
    return {"failures": [{"flow": name, "why": why} for name, why in found]} if found else {}


def _every_flow_failed(report: Path) -> bool:
    try:
        outcomes = mobile_results.flow_outcomes(report) if report.is_file() else {}
    except (ValueError, OSError):
        return False
    return bool(outcomes) and not any(outcomes.values())


def cmd_test(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    dev = _need_device(root, args.run)
    if args.where is not None and dev.backend != "mac-ssh":
        raise Stop(2, "--where mac runs Maestro on the Mac of an iOS simulator (device.py up --backend mac-ssh); an Android device runs it here")
    lock = cmdkit.lock_or_stop()
    if dev.backend == "mac-ssh":
        return _test_on_mac(args, root, environ, run_dir, dev, lock)
    tags = args.include_tags
    if tags is not None and _TAGS.fullmatch(tags) is None:
        raise Stop(2, "--include-tags is a comma-separated list of tags of letters, digits, '.', '_' and '-'")
    scope, app = cmdkit.need_scope(root), dev.app
    values = role_env(scope, args.role, environ) if args.role else {}
    files, flow = _flow_files(root, args.flow)
    maestro = maestro_path(lock, environ, args.dry_run)
    env = maestro_env(lock, environ, values)
    src = flow if flow.is_dir() else flow.parent
    _n, out = cmdkit.out_dir(run_dir.joinpath(*FOLDER), create=not args.dry_run)
    copy = out / FLOWS_COPY
    shown = copy if flow.is_dir() else copy / flow.name
    if args.dry_run:
        _check_flows(root, args.run, files, scope, app)
        command = test_argv(maestro, dev, out, shown, tags)
        guarded = common.guarded(root, "app:" + dev.app, "mutate", args.run, SURFACE, TEST_TIMEOUT_S, command)
        return _dry([guarded, adbtool.guarded(root, args.run, dev, LOGCAT_ARGS, timeout=LOGCAT_TIMEOUT_S)]
                    + [adbtool.guarded(root, args.run, dev, _driver_stop_args(package), timeout=STOP_TIMEOUT_S) for package in DRIVER_PACKAGES])
    os.chmod(str(out), 0o700)
    os.mkdir(str(copy), 0o700)
    snapshot = Snapshot(args.run, src, copy)
    try:
        results, typed = _check_flows(root, args.run, files, scope, app, snapshot.read)
        _need_tunnel(dev)
        snapshot.verify()                                                  # last thing before the run: the copy is what was read
    except BaseException:
        shutil.rmtree(str(out), ignore_errors=True)                       # nothing ran: the folder only holds what was copied
        raise
    command = test_argv(maestro, dev, out, shown, tags)
    guarded = common.guarded(root, "app:" + dev.app, "mutate", args.run, SURFACE, TEST_TIMEOUT_S, command)
    write_json_atomic(out / mobile_results.TYPED_FILE, {"schema": mobile_results.TYPED_SCHEMA, "flows": typed})
    raw = out / ".run.raw"
    stop_driver(root, args.run, dev, lock, environ)                       # a driver of an earlier run would answer in this run's place
    started = CLOCK()
    try:
        code = RUN(guarded, env, str(root), TEST_TIMEOUT_S, raw)
        text = build_app.read_tail(raw, LOG_LIMIT)
    finally:
        _remove(raw)
        mobile_results.purge_images(out)                                  # a picture of a flow that typed a role value is not kept on disk either
        stop_driver(root, args.run, dev, lock, environ)
    seconds = round(CLOCK() - started, 1)
    taken = _capture_logcat(root, args.run, dev, lock, environ, out)
    report = out / mobile_results.REPORT_FILE
    driver = _DRIVER_FAILURE.search(text) is not None and not report.is_file()       # a driver that never came up: no flow ran, no report was written
    lost = not driver and code != 0 and device_lost(dev.serial, text, log_text(out))      # the adb connection went away under Maestro (its own console and logs say so, never the report): a failed run, hint `device-lost`, no candidate
    if lost:
        (out / mobile_results.LOST_MARKER).write_text("device lost\n", encoding="utf-8")        # `mobile_results.candidates` builds nothing from this folder
    fact = "the Maestro driver did not start on the device (api %d)" % dev.api
    hint = "%s: %s" % (fact, DRIVER_HINT)
    if driver:
        cmdkit.warn(hint)
    if lost:
        cmdkit.warn("the device was lost during the run: %s" % LOST_HINT)
    return scanrun.finish(
        root, args.run, tool=TOOL, label="Maestro", surface=SURFACE, folder=out, code=code, out=text, err=adbtool.guard_reason(code, text), seconds=seconds, ok_codes=(0, 1),
        count=lambda: mobile_results.failed_count(report), reported=lambda folder, log: report.is_file() and not lost,
        missing_text=(fact if driver else "the device was lost during the run (adb offline, or the driver's connection died)" if lost
                      else "no %s: Maestro did not reach its report" % mobile_results.REPORT_FILE),
        timeout_note="maestro timed out (exit 124, the budget was %d minutes)" % int(TEST_TIMEOUT_S // 60),
        summary_extra={"flows": [r.name for r in results], "logcat": taken, **({"hint": hint} if driver else {"hint": LOST_HINT} if lost else {}), **({} if lost else _failures(report))},
        note_fields={"hint": "driver-start"} if driver else {"hint": "device-lost"} if lost else None)


# ---------------------------------------------------------------- test on the Mac (an iOS simulator)

MAC_TOOLS_TIMEOUT_S = 120.0
FETCH_TIMEOUT_S = 600.0
FETCH_NAME = ".fetched.tar"


def mac_paths(run_id: str, number: int) -> Dict[str, str]:
    """Where a Maestro run lives on the Mac, relative to the login's home: its folder, the flows copy, the report, the artifacts, the debug output and the environment file."""
    folder = macssh.MAESTRO_FOLDER % (run_id, number)
    return {"folder": folder, "flows": folder + "/flows", "report": folder + "/" + mobile_results.REPORT_FILE, "artifacts": folder + "/artifacts", "debug": folder + "/debug",
            "env": folder + "/env.sh"}


def mac_test_argv(maestro: str, dev: Device, where: Mapping[str, str], flow_name: Optional[str], tags: Optional[str]) -> List[str]:
    """`maestro --device <udid> test --format junit ...` for the Mac: the global `--device` (the simulator's UDID) goes before `test`, every path is the Mac's, no `-e`, no `--analyze`."""
    argv = [maestro, "--device", str(dev.udid), "test", "--format", "junit", "--output", where["report"], "--test-output-dir", where["artifacts"], "--debug-output", where["debug"]]
    if tags is not None:
        argv += ["--include-tags", tags]
    return argv + [where["flows"] + ("/" + flow_name if flow_name else "")]


def mac_command(maestro: str, dev: Device, where: Mapping[str, str], flow_name: Optional[str], tags: Optional[str]) -> str:
    """The line of the remote command: the environment file is sourced (the pinned JDK, the telemetry switches and the role's values), then Maestro replaces the shell."""
    return ". ./%s && exec %s" % (shlex.quote(where["env"]), macssh.sh_line(mac_test_argv(maestro, dev, where, flow_name, tags)))


def mac_maestro_path(lock: dict) -> str:
    """The pinned darwin-arm64 `maestro` as it sits under the login's home on the Mac, relative to that home."""
    env = macssh.tools_env(lock)
    return env["MAESTRO"].replace(kvm.HOME_MARK + "/", "")


def mac_env_text(lock: dict, values: Mapping[str, str]) -> str:
    """The environment file of a run on the Mac (mode 0600 there): `JAVA_HOME` of the pinned JDK 17, `PATH`, the telemetry switches of `TELEMETRY` and the role's `MAESTRO_<NAME>` values, each one
    `export NAME='value'`. A value holds no line break (`role_env` refuses one)."""
    java = macssh.tools_env(lock)["JAVA_HOME"].replace(kvm.HOME_MARK, "$HOME")
    lines = ['export JAVA_HOME="%s"' % java, 'export PATH="$JAVA_HOME/bin:%s"' % build_app.MAC_PATH]
    lines += ["export %s=%s" % (name, shlex.quote(provision.TELEMETRY_OFF[name])) for name in TELEMETRY]
    lines += ["export %s=%s" % (name, shlex.quote(value)) for name, value in sorted(values.items())]
    return "\n".join(lines) + "\n"


def _mac_ship(root: Path, host, config, environ: Mapping[str, str], where: Mapping[str, str], copy: Path, env_text: str) -> None:
    """The run's folder on the Mac (mode 0700), the environment file in it (mode 0600, written from standard input) and a tar of the checked copy of the flows."""
    line = "umask 077 && mkdir -m 0700 -- %s && mkdir -m 0700 -- %s && cat > %s" % (shlex.quote(where["folder"]), shlex.quote(where["flows"]), shlex.quote(where["env"]))
    code, _out, _err = kvm.run(macssh.ssh_argv(host, config, macssh.sh_command_line(line)), macssh.ssh_env(environ), MAC_TOOLS_TIMEOUT_S, env_text)
    if code != 0:
        raise macssh.ssh_failure("making the run's folder on the Mac", code)
    remote = macssh.sh_command(["tar", "-x", "--no-same-owner", "-f", "-", "-C", where["flows"]])
    code, message = build_app.PIPE(["tar", "-c", "-f", "-", "-C", str(copy), "."], macssh.ssh_argv(host, config, remote), macssh.ssh_env(environ), str(root), build_app.COPY_TIMEOUT_S)
    if code != 0:
        raise Stop(124 if code == 124 else 4, "copying the flows to the Mac failed: %s" % message)


UNPACKED = ".unpacked"                    # where a fetched tar is unpacked first: its entries join the run's folder only when the whole tar was good


def _mac_fetch(host, config, environ: Mapping[str, str], where: Mapping[str, str], out: Path) -> bool:
    """The report, the artifacts and the debug output of the run, as one tar of the Mac's run folder (the flows and the environment file left out), bounded on the Mac (`head -c`, one byte more than
    `macssh.FETCH_LIMIT`, so that a larger stream is seen and refused), checked for its size, unpacked by `macssh.safe_untar` into a new folder and moved into `out` only when every member was good: a
    truncated, empty or damaged tar, or one that fails mid-member, leaves nothing of it in `out`. False, with a warning that names the check that refused, when nothing could be used."""
    line = "%s | %s" % (macssh.sh_line(["tar", "-c", "-f", "-", "--exclude", "./env.sh", "--exclude", "./flows", "-C", where["folder"], "."]),
                        macssh.sh_line(["head", "-c", str(macssh.FETCH_LIMIT + 1)]))
    target = out / FETCH_NAME
    side = out / UNPACKED
    code = build_app.FETCH(macssh.ssh_argv(host, config, macssh.sh_command_line(line)), target, macssh.ssh_env(environ), FETCH_TIMEOUT_S)
    try:
        if code != 0:
            cmdkit.warn("what the Mac holds of the run could not be fetched (the transfer failed, exit %d): the report may be missing" % code)
            return False
        if os.path.getsize(str(target)) > macssh.FETCH_LIMIT:
            cmdkit.warn("what the Mac holds of the run is larger than %d bytes (the size limit of the fetch): nothing was kept" % macssh.FETCH_LIMIT)
            return False
        os.mkdir(str(side), 0o700)
        macssh.safe_untar(target, side)
        names = sorted(os.listdir(str(side)))
        if any(_taken(out / name) for name in names):
            cmdkit.warn("what the Mac sent back names a file or folder the run's folder has already (the unpack check): nothing was kept")
            return False
        for name in names:
            os.replace(str(side / name), str(out / name))
        return True
    except Stop as exc:
        cmdkit.warn("what the Mac holds of the run was refused by the unpack check: %s" % exc.message)
        return False
    except OSError:
        cmdkit.warn("what the Mac holds of the run could not be written here (the unpack check): the report may be missing")
        return False
    finally:
        _remove(target)
        shutil.rmtree(str(side), ignore_errors=True)


def _mac_remove(host, config, environ: Mapping[str, str], where: Mapping[str, str]) -> None:
    code, _out = macssh.remote_run(host, ["rm", "-rf", "--", where["folder"]], environ, 60.0, config)
    if code != 0:
        cmdkit.warn("the run's folder on the Mac (it holds the role's values) could not be removed (exit %d)" % code)


def _test_on_mac(args: argparse.Namespace, root: Path, environ: Mapping[str, str], run_dir: Path, dev: Device, lock: dict) -> int:
    tags = args.include_tags
    if tags is not None and _TAGS.fullmatch(tags) is None:
        raise Stop(2, "--include-tags is a comma-separated list of tags of letters, digits, '.', '_' and '-'")
    scope, app = cmdkit.need_scope(root), dev.app
    values = role_env(scope, args.role, environ) if args.role else {}
    files, flow = _flow_files(root, args.flow)
    host, config = macssh.mac_of(root, args.run, dev, environ)
    maestro = mac_maestro_path(lock)
    src = flow if flow.is_dir() else flow.parent
    number, out = cmdkit.out_dir(run_dir.joinpath(*FOLDER), create=not args.dry_run)
    where = mac_paths(args.run, number)
    name = None if flow.is_dir() else flow.name
    line = mac_command(maestro, dev, where, name, tags)
    guarded = common.guarded(root, "app:" + dev.app, "mutate", args.run, IOS_SURFACE, TEST_TIMEOUT_S, macssh.ssh_argv(host, config, macssh.sh_command_line(line)))
    if args.dry_run:
        _check_flows(root, args.run, files, scope, app)
        return _dry([guarded])
    copy = out / FLOWS_COPY
    os.chmod(str(out), 0o700)
    os.mkdir(str(copy), 0o700)
    snapshot = Snapshot(args.run, src, copy)
    try:
        results, typed = _check_flows(root, args.run, files, scope, app, snapshot.read)
        _need_tunnel(dev, root, args.run, environ)
        snapshot.verify()
    except BaseException:
        shutil.rmtree(str(out), ignore_errors=True)
        raise
    write_json_atomic(out / mobile_results.TYPED_FILE, {"schema": mobile_results.TYPED_SCHEMA, "flows": typed})
    raw = out / ".run.raw"
    started = CLOCK()
    sent = False
    try:
        sent = True                                                           # from here on the Mac holds a folder (and the role's values): it is removed whatever happens
        _mac_ship(root, host, config, environ, where, copy, mac_env_text(lock, values))
        code = RUN(guarded, macssh.ssh_env(environ), str(root), TEST_TIMEOUT_S, raw)
        text = build_app.read_tail(raw, LOG_LIMIT)
        fetched = _mac_fetch(host, config, environ, where, out)
    finally:
        _remove(raw)
        if sent:
            _mac_remove(host, config, environ, where)
        mobile_results.purge_images(out)                                      # a picture of a flow that typed a role value is not kept on disk either
    seconds = round(CLOCK() - started, 1)
    report = out / mobile_results.REPORT_FILE
    driver = _DRIVER_FAILURE.search(text) is not None and not report.is_file()
    fact = "the Maestro driver did not start on the simulator (iOS %d)" % dev.api
    hint = "%s: %s" % (fact, IOS_DRIVER_HINT)
    if driver:
        cmdkit.warn(hint)
    if _every_flow_failed(report):
        cmdkit.warn(ALL_FAILED_HINT)
    return scanrun.finish(
        root, args.run, tool=TOOL, label="Maestro", surface=IOS_SURFACE, folder=out, code=code, out=text, err=adbtool.guard_reason(code, text), seconds=seconds, ok_codes=(0, 1),
        count=lambda: mobile_results.failed_count(report), reported=lambda folder, log: report.is_file(),
        missing_text=(fact if driver else "no %s: Maestro did not reach its report%s" % (mobile_results.REPORT_FILE, "" if fetched else " (and nothing could be fetched from the Mac)")),
        timeout_note="maestro timed out (exit 124, the budget was %d minutes)" % int(TEST_TIMEOUT_S // 60),
        summary_extra={"flows": [r.name for r in results], "where": "mac", **({"hint": hint} if driver else {}), **_failures(report)},
        note_fields={"hint": "driver-start"} if driver else None)


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="maestro_cmd.py", allow_abbrev=False, description="Maestro flows on the run's device: install, check, test.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, func: Callable[..., int], text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.set_defaults(func=func)
        p.add_argument("--run", required=True)
        return p

    p = add("install", cmd_install, "install the run's APK on its device after its package was read again")
    p.add_argument("--apk", metavar="PATH", help="an APK inside the project instead of runs/<run>/mobile/app.apk")
    p.add_argument("--dry-run", action="store_true", help="print the guarded command and run nothing")
    p = add("check", cmd_check, "read a flow and say whether it may run")
    p.add_argument("--flow", required=True, metavar="FILE")
    p = add("test", cmd_test, "run a flow, or the flows of a folder, with Maestro")
    p.add_argument("--flow", required=True, metavar="FILE|DIR")
    p.add_argument("--include-tags", metavar="T", help="run only the flows with these tags (comma-separated)")
    p.add_argument("--role", metavar="NAME", help="pass this scope role's values to the flows as MAESTRO_<NAME> variables")
    p.add_argument("--where", choices=("mac",), help="mac: run Maestro on the Mac of an iOS simulator (the default there); an Android device runs it here")
    p.add_argument("--dry-run", action="store_true", help="print the guarded commands and run none")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {DeviceStateError: 5})


if __name__ == "__main__":
    sys.exit(main())
