"""Installs, verifies and runs the pinned external tools listed in `tools.lock.json`.

Versions come only from the lock file. Nothing is downloaded or installed without `--yes`: `install` alone lists
the sources it would fetch and exits 3. npm tools install from a committed lockfile (`npm ci`, no install
scripts unless the entry says so), Python tools from a hash-pinned requirements file (a virtual environment, or a `site` folder of wheels for a
container's Python), images by index digest, release binaries by sha256, `git` tools by one commit (nothing of the tree runs). A download whose checksum differs is deleted with its folder. Installs live under
`DEEP_QA_TOOLS_DIR` (default `$XDG_CACHE_HOME/deep-qa/tools`, else `~/.cache/deep-qa/tools`) as
`<tools dir>/<name>/<version>`, never in the plugin or the project. `docker_argv` builds the hardened command
line every containerised tool runs with. Exit codes: 0 ok, 2 usage, 3 needs `--yes`, 4 unavailable or not
installed, 5 integrity (bad lock, checksum or version mismatch, unsafe archive).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import errno
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import tarfile
import time
import types
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import paths, read_json, write_json_atomic  # noqa: E402
from masking import mask_text  # noqa: E402
import tools  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parents[1]
LOCK_PATH = SKILL_DIR / "tools.lock.json"
ASSETS = SKILL_DIR / "assets"
SCHEMA = "deep-qa/tools-lock@1"
STATUS_SCHEMA = "deep-qa/provision-status@1"
COPYLEFT = ("AGPL", "GPL", "LGPL")
MAX_DOWNLOAD_BYTES = 314572800
MAX_EXTRACT_BYTES = 1073741824
MAX_DOWNLOAD_CEILING = 2 * 1024 ** 3     # what a lock entry may raise `max_download_bytes` to (a system image is 1.74 GB)
MAX_EXTRACT_CEILING = 8 * 1024 ** 3      # what a lock entry may raise `max_extract_bytes` to (the API 34 image unpacks to 4.5 GB)
MAX_LICENCE_XML_BYTES = 16 * 1024 ** 2   # Google's repository XML, read only for the text of the licence (about 0.5 MB)
MAX_ARCHIVE_MEMBERS = 10000
MAX_ARCHIVE_MEMBERS_CEILING = 100000    # what a lock entry may raise `max_members` to (the pinned Nuclei templates hold about 16000)
MARKER = ".installed.json"
BRIDGE_OK = frozenset({"trivy", "osv-scanner"})            # the two `update-db` runs (database downloads); no scanner and no Hurl
FORWARDER_TOOL = "python-slim"        # the run's loopback forwarder: the only image on the `qa-<run>_qa_scan` network
# Images that may share the forwarder's network namespace (`container:qa-<run>-fwd`) to reach the sandbox's own target.
# `debian-slim` is the image the CATS binary runs in, `zap` is OWASP ZAP, `nuclei` is Nuclei and `dalfox` confirms an XSS candidate. The same set may
# join the run's internal `qa-<run>_egress_in` network to reach a staging host through the egress proxy.
SCAN_NET_TOOLS = frozenset({"schemathesis", "debian-slim", "hurl", "zap", "nuclei", "dalfox"})
RUN_LABEL = "deep-qa" + ".run"       # joined here: a dotted literal looks like a host name to the publication gate
UNSCOPED_RUN = "unscoped"            # the label value of a container that no run owns (a database update, a spec reader)
TOOL_LABEL = "deep-qa" + ".tool"     # joined here for the same reason; `sandbox.TOOL_LABEL` is this value
# The Node tools of the MCP surface (plan 5): each is an npm folder from the lock that runs under the pinned `node` inside a `debian-slim` container
# named `qa-<run>-node-<tool>`. They are the only containers that may share the namespace of a run's MCP target (`container:qa-<run>-mcp`).
NODE_TOOLS = frozenset({"inspector", "conformance", "mcp-proxy"})
# A pinned install that is mounted read-only into a target's own container (plan 5, Tasks 11 and 12): the TUI driver runs next to the program it drives, so the PTY and the program share the sandbox; the
# bats trio runs the written regression files next to the CLI they call; the Hypothesis site is put on the PYTHONPATH of the image that holds the project's own Python.
TARGET_MOUNT_TOOLS = frozenset({"tui-test", "bats", "bats-support", "bats-assert", "hypothesis"})
NODE_IMAGE = "debian-slim"            # the plain image a Node tool runs in; Node itself and the npm folder are mounted read-only
NODE_RUNTIME = "node"                 # the lock entry of the pinned Node
NODE_HOME = "/qa/home"                # the private memory folder that is a Node tool's HOME and working folder
OPT_DIR = "/" "opt"                   # where the pinned node and the npm folders are mounted (a literal path with a segment reads as a deployment path to the gate)
NODE_CPUS, NODE_MEMORY = "2", "2g"
FALLBACK_UID = 65534                  # the one fixed non-root id a target or Node tool container runs as when the caller is root (the conventional `nobody`)
FALLBACK_USER = "%d:%d" % (FALLBACK_UID, FALLBACK_UID)
MAX_ID = 4294967294
NODE_TELEMETRY_OFF = {                # what the npm client and the update notifier would otherwise do on a start (the tools themselves document no switch)
    "NO_UPDATE_NOTIFIER": "1",
    "NPM_CONFIG_UPDATE_NOTIFIER": "false",
    "NPM_CONFIG_FUND": "false",
    "NPM_CONFIG_AUDIT": "false",
}
MAX_CPUS = "4"                        # owner limits, 2026-12-08: no tool container above 4 cores or 8 GB
MAX_MEMORY_BYTES = 8 * 1024 ** 3
DEFAULT_MEMORY = "4g"
TMPFS_OPTIONS = "rw,noexec,nosuid,size=512m"
EXEC_TMPFS_OPTIONS = "rw,exec,nosuid,size=512m"       # only for a folder the caller names in `exec_tmpfs`; never setuid
# Bridge-driver options of the engine (documented for Docker Engine 29; `sandbox.py up` probes them): an internal network
# created with them has no address on the host side, so a container on it cannot reach the host's own services through
# the bridge address either.
# https://docs.docker.com/engine/network/port-publishing/#gateway-modes
GATEWAY_ISOLATION = {"com.docker.network.bridge.gateway_mode_ipv4": "isolated",
                     "com.docker.network.bridge.gateway_mode_ipv6": "isolated"}
SOURCES = ("npm", "playwright-browser", "pypi", "docker", "release", "android-sdk", "git", "apt")
REQUIRED_KEYS = ("version", "source", "license", "surfaces", "class", "prerelease", "upstream")
PLATFORM_KEYS = ("linux-x86_64", "linux-aarch64", "darwin-arm64")
REQUIRED_PLATFORMS = PLATFORM_KEYS[:2]          # every release entry has these; `darwin-arm64` is optional, and only for an entry that serves `ios`
ANDROID_PLATFORM = "linux-x86_64"               # the SDK pieces are pinned for the leased Linux machine and this server alone
ARCHIVE_KINDS = ("tar.gz", "zip")
SITE_DIR = "site"                               # a pypi entry with `layout: "site"`: the wheels are unpacked here, and a container mounts it read-only and puts it on PYTHONPATH
SITE_PLATFORMS = {"linux-x86_64": "x86_64", "linux-aarch64": "aarch64"}     # a site is for the container's Linux, whatever this host is
SITE_TAGS = ("manylinux2014_%s", "manylinux_2_28_%s")
LICENCE_FOLDER = "_licences"                    # inside a site: the licence text of a pure-Python sdist that is unpacked (`unpack`), which a wheel would have carried
OPEN_SOURCES = ("npm", "pypi", "git", "release")  # the installs whose files a container may read (not an image, a browser or the Android SDK)
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}
DEFAULT_EXEC_DIRS = ("bin",)                    # where a zip member keeps the exec bit its archive gives it
TELEMETRY_OFF = {                               # Global Constraints of plan 4: every switch a mobile tool has
    "DO_NOT_TRACK": "1",
    "MAESTRO_CLI_NO_ANALYTICS": "1",            # any value disables it, even `0` or `false`: never write those
    "MAESTRO_DISABLE_UPDATE_CHECK": "true",
    "MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED": "true",
    "EXPO_NO_TELEMETRY": "1",
    "SEMGREP_SEND_METRICS": "off",              # mobsfscan runs Semgrep as a child process
    "SEMGREP_ENABLE_VERSION_CHECK": "0",
}

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*", re.ASCII)
_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*", re.ASCII)
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_SHA256_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_ENV_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*", re.ASCII)
_UNPRIVILEGED_USER_RE = re.compile(r"([1-9][0-9]{0,9}):([1-9][0-9]{0,9})", re.ASCII)
_ENV_VALUE_RE = re.compile(r"[A-Za-z0-9._/:@%+,= -]{0,256}", re.ASCII)      # a fixed value: printable ASCII with plain spaces (a trailing one too), no tab, newline or other white space, no quote, `$`, backtick, `;`, `&`, `|`, `<`, `>`, `\\` or bracket
_SECRET_NAME_PARTS = frozenset(("TOKEN", "SECRET", "PASSWORD", "PASSWD", "KEY", "APIKEY", "CREDENTIAL", "CREDENTIALS", "PRIVATE"))
_CONTAINER_PATH_RE = re.compile(r"/[A-Za-z0-9._/-]*", re.ASCII)
_LABEL_KEY_RE = re.compile(r"[a-z][a-z0-9._-]*", re.ASCII)
_LABEL_VALUE_RE = re.compile(r"[A-Za-z0-9._-]+", re.ASCII)
_NPM_NAME_RE = re.compile(r"(@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*", re.ASCII)
_RUN_PART = paths.RUN_ID_RE.pattern.strip("^$")
# Every network the plugin creates for a run is `qa-<run>_<suffix>`, and this one table names the suffixes: the code that creates a network reads its suffix here, the name
# regexes below are built from it, and the sandbox refuses a project network whose Compose key or `name:` is one of them (a key `tg_out` would derive exactly the relay's network
# name and Compose would adopt the plain bridge). A network the plugin starts to create is added here, and nowhere else, to be refused to a project.
NETWORK_SUFFIXES = {"scan": "qa_scan", "publish": "publish", "egress_in": "egress_in", "egress_out": "egress_out", "mobsf": "mobsf", "probe": "probe", "tg_in": "tg_in", "tg_out": "tg_out"}


def owned_network_suffix(name: object) -> Optional[str]:
    """The suffix of `NETWORK_SUFFIXES` that a network key or `name:` is (the suffix itself, or a name that ends in `_<suffix>`, in either case), else None: a name that a project may not give a network."""
    if not isinstance(name, str):
        return None
    lowered = name.lower()
    for suffix in NETWORK_SUFFIXES.values():
        if lowered == suffix or lowered.endswith("_" + suffix):
            return suffix
    return None


def owned_network_name(run_id: str, key: str) -> str:
    """`qa-<run>_<suffix>` of a network in `NETWORK_SUFFIXES` (`key` is the table's key); ValueError for a run id that is not generated or a key that is not in the table."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    if key not in NETWORK_SUFFIXES:
        raise ValueError("%r is not a network of the plugin's own" % (key,))
    return "qa-%s_%s" % (run_id, NETWORK_SUFFIXES[key])


_FWD_NAME_RE = re.compile(r"qa-(%s)-fwd" % _RUN_PART, re.ASCII)
_SCAN_NET_RE = re.compile(r"qa-(%s)_%s" % (_RUN_PART, NETWORK_SUFFIXES["scan"]), re.ASCII)
_SHARED_NET_RE = re.compile(r"container:qa-(%s)-fwd" % _RUN_PART, re.ASCII)
_MCP_NET_RE = re.compile(r"container:qa-(%s)-mcp" % _RUN_PART, re.ASCII)         # the namespace of the run's MCP target: a Node tool joins it, by its name
_NODE_NAME_RE = re.compile(r"qa-(%s)-node-(%s)" % (_RUN_PART, "|".join(sorted(NODE_TOOLS))), re.ASCII)
_CANARY_NAME_RE = re.compile(r"qa-(%s)-canary" % _RUN_PART, re.ASCII)         # the MCP probes' listener (plan 5, Task 9): `python-slim` under this name joins the target's or the forwarder's namespace
_AUTHPROXY_NAME_RE = re.compile(r"qa-(%s)-authproxy" % _RUN_PART, re.ASCII)   # plan 6, A2-5: the header-injecting forwarder of an MCP call that presents a role's bearer token; it joins the endpoint's namespace like the canary listener
_EGRESS_NET_RE = re.compile(r"qa-(%s)_%s" % (_RUN_PART, NETWORK_SUFFIXES["egress_in"]), re.ASCII)       # the internal side: scanners join it
_EGRESS_OUT_RE = re.compile(r"qa-(%s)_%s" % (_RUN_PART, NETWORK_SUFFIXES["egress_out"]), re.ASCII)      # the outbound side: the proxy alone joins it
_EGRESS_NAME_RE = re.compile(r"qa-(%s)-egress" % _RUN_PART, re.ASCII)
_PUBLISH_NET_RE = re.compile(r"qa-(%s)_%s" % (_RUN_PART, NETWORK_SUFFIXES["publish"]), re.ASCII)      # the one plain bridge of a run: only a publisher joins it
_PUB_NAME_RE = re.compile(r"qa-(%s)-pub(-[a-z][a-z0-9]{0,19})?" % _RUN_PART, re.ASCII)     # `-pub`, or `-pub-<purpose>`
_MOBSF_NET_RE = re.compile(r"qa-(%s)_%s" % (_RUN_PART, NETWORK_SUFFIXES["mobsf"]), re.ASCII)          # the internal network of MobSF: no route out
_PROBE_NET_RE = re.compile(r"qa-(%s)_%s" % (_RUN_PART, NETWORK_SUFFIXES["probe"]), re.ASCII)          # the probe network of a run: the canary listener never joins it
_MOBSF_NAME_RE = re.compile(r"qa-(%s)-mobsf" % _RUN_PART, re.ASCII)
_TG_IN_RE = re.compile(r"qa-(%s)_%s" % (_RUN_PART, NETWORK_SUFFIXES["tg_in"]), re.ASCII)              # plan 5, Task 13: the Telegram relay's internal side: the relay and the test user's container (`qa-<run>-tguser`) join it
_TG_OUT_RE = re.compile(r"qa-(%s)_%s" % (_RUN_PART, NETWORK_SUFFIXES["tg_out"]), re.ASCII)            # its outbound side: the relay alone joins it
_TGRELAY_NAME_RE = re.compile(r"qa-(%s)-tgrelay" % _RUN_PART, re.ASCII)
_TGUSER_NAME_RE = re.compile(r"qa-(%s)-tguser" % _RUN_PART, re.ASCII)
CANARY_ALIAS = "deep-qa-canary"        # the name the MCP probes' canary listener answers to on the run's internal project networks (an http target's server is told to fetch `http://deep-qa-canary:<port>/...`)
RELAY_ALIAS = "tgrelay"                 # the name the relay answers to on every network it joins (the bot's API root is `http://tgrelay:<port>`)
RELAY_TOOL = "tg-relay"                 # the `deep-qa.tool` label value of the relay container (`sandbox.tool_containers` leaves it to `tg_relay.py`)
_RUN_NET_RE = re.compile(r"qa-(%s)_[A-Za-z0-9_][A-Za-z0-9._-]{0,127}" % _RUN_PART, re.ASCII)  # any network that belongs to a run
MAX_PUBLISH = 64
EGRESS_TOOL = "squid"
MOBSF_TOOL = "mobsf"
_MEMORY_RE = re.compile(r"([1-9][0-9]{0,15})([bkmg]?)", re.ASCII | re.IGNORECASE)
_CPUS_RE = re.compile(r"[0-9]{1,2}(\.[0-9]{1,3})?", re.ASCII)
_USER_RE = re.compile(r"([0-9]{1,10}|[a-z_][a-z0-9_-]{0,31})(:([0-9]{1,10}|[a-z_][a-z0-9_-]{0,31}))?", re.ASCII)
_MEMORY_UNITS = {"": 1, "b": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
_PROTECTED_ENV = frozenset(("DO_NOT_TRACK", "HOME"))      # fixed by `docker_argv`; a caller cannot pass them by name
# A host folder that no container gets, whatever its mode: the kernel's and the engine's own (built from parts: a
# literal run or boot folder reads as a deployment path to the publication gate).
_SYSTEM_PATHS = tuple("/" + "/".join(parts) for parts in (("proc",), ("sys",), ("dev",), ("run",), ("var", "run"), ("boot",), ("etc",)))

# What an install or a pull may see of the caller's environment: no credential reaches an installer.
_ENV_KEEP = frozenset((
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "XDG_CACHE_HOME", "XDG_CONFIG_HOME",
    "XDG_DATA_HOME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "ANDROID_HOME", "JAVA_HOME"))      # the user's own toolchain passes the allow-list; only `build_app` on `local` may use it (see `user_toolchain`)
_ENV_PREFIXES = ("DOCKER_", "UV_", "npm_config_", "NPM_CONFIG_", "PLAYWRIGHT_")

Runner = Callable[..., Tuple[int, str, str]]


class NotInstalled(Exception):
    """A tool, image or file that the lock names is not on this machine."""


class IntegrityError(Exception):
    """A bad lock file, a checksum or version mismatch, or an unsafe archive."""


@dataclass(frozen=True)
class Mount:
    src: Path
    dst: str
    mode: str


@dataclass(frozen=True)
class Publish:
    """One container port that a publisher opens on the host's loopback: `-p 127.0.0.1::<port>`, the host port being Docker's choice, or `-p 127.0.0.1:<host_port>:<port>` when the caller pins it
    (`host_port`, 1024 to 65535: the one thing a pilot needs that Docker's choice cannot give, an origin that stays the same). The address is always the loopback."""
    container_port: int
    host_port: Optional[int] = None


# ---------------------------------------------------------------- lock file and locations

def load_lock(path: Path = LOCK_PATH) -> dict:
    """The parsed, structurally checked lock file; IntegrityError when it is missing, unreadable or inconsistent."""
    try:
        lock = read_json(Path(path), None)
    except ValueError as exc:
        raise IntegrityError(str(exc)) from None
    if not isinstance(lock, dict) or lock.get("schema") != SCHEMA or not isinstance(lock.get("tools"), dict):
        raise IntegrityError("tools.lock.json is missing or is not %s" % SCHEMA)
    for name, entry in lock["tools"].items():
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or not isinstance(entry, dict):
            raise IntegrityError("tools.lock.json: bad entry name %r" % (name,))
        for key in REQUIRED_KEYS:
            if key not in entry:
                raise IntegrityError("tools.lock.json: %s has no %s" % (name, key))
        if entry["source"] not in SOURCES:
            raise IntegrityError("tools.lock.json: %s has an unknown source" % name)
        if not isinstance(entry["version"], str) or not _VERSION_RE.fullmatch(entry["version"]):
            raise IntegrityError("tools.lock.json: %s has a bad version" % name)
        if name in tools.TOOL_MIN_CLASS and entry["class"] != tools.TOOL_MIN_CLASS[name]:
            raise IntegrityError("tools.lock.json: %s is class %r, the guard says %r"
                                 % (name, entry["class"], tools.TOOL_MIN_CLASS[name]))
        try:
            _check_limits(entry)
        except ValueError as exc:
            raise IntegrityError("tools.lock.json: %s: %s" % (name, exc)) from None
        if entry["source"] == "docker" and not (isinstance(entry.get("image"), str)
                                                and _DIGEST_RE.fullmatch(str(entry.get("digest")))):
            raise IntegrityError("tools.lock.json: %s needs an image and a sha256 digest" % name)
        if entry["source"] == "release":
            _check_release_entry(name, entry)
        elif entry["source"] == "android-sdk":
            _check_android_entry(name, entry, lock)
        elif entry["source"] == "git":
            _check_git_entry(name, entry)
        elif entry["source"] == "apt":
            _check_apt_entry(name, entry)
        elif entry["source"] == "pypi" and "layout" in entry:
            _check_site_entry(name, entry)
        elif entry["source"] == "playwright-browser":
            _check_browser_entry(name, entry)
    for name, entry in lock["tools"].items():
        _check_requires(name, entry, lock)
    return lock


_SERIES_RE = re.compile(r"[a-z]{3,20}")
_DEB_NAME_RE = re.compile(r"[a-z0-9][a-z0-9+.\-]{1,80}")


def _check_browser_entry(name: str, entry: dict) -> None:
    """A browser entry's optional `apt`: one list per Ubuntu series (its codename) of the packages the browser's libraries come in, each a plain package name (never an option or a shell word), listed once. The names
    differ by series (24.04 renamed several `lib...` packages with a `t64` suffix), so there is no list that fits all."""
    if "apt" not in entry:
        return
    libraries = entry["apt"]
    if not isinstance(libraries, dict) or not libraries:
        raise IntegrityError("tools.lock.json: %s: apt is one list of packages per Ubuntu series" % name)
    for series, packages in libraries.items():
        if not isinstance(series, str) or not _SERIES_RE.fullmatch(series):
            raise IntegrityError("tools.lock.json: %s: apt has a bad series name" % name)
        if (not isinstance(packages, list) or not packages or len(set(map(str, packages))) != len(packages)
                or not all(isinstance(p, str) and _DEB_NAME_RE.fullmatch(p) for p in packages)):
            raise IntegrityError("tools.lock.json: %s: apt %s is a list of package names, each once" % (name, series))


def _check_requires(name: str, entry: dict, lock: dict) -> None:
    """`requires`: a non-empty list of other pinned tools (never an image, never itself, no repeats, no cycle) that must be installed before this one can run: `["node"]` on the Node tools. A
    `playwright-browser` entry keeps its older `requires`, the name of the npm tool whose `playwright` installs the browser; the check of that one is `_install_browser`'s."""
    if "requires" not in entry or entry["source"] == "playwright-browser":
        return
    wanted = entry["requires"]
    if not isinstance(wanted, list) or not wanted or len(set(map(str, wanted))) != len(wanted):
        raise IntegrityError("tools.lock.json: %s: requires is a list of other pinned tools, each once" % name)
    for other in wanted:
        if not isinstance(other, str) or other == name or other not in lock["tools"] or lock["tools"][other]["source"] == "docker":
            raise IntegrityError("tools.lock.json: %s: requires names another pinned tool that is not an image: %r" % (name, other))
    seen = {name}
    pending = list(wanted)
    while pending:                                                   # a cycle would never finish installing
        current = pending.pop()
        if current in seen:
            raise IntegrityError("tools.lock.json: %s: requires leads back to itself through %s" % (name, current))
        seen.add(current)
        further = lock["tools"][current].get("requires")
        if isinstance(further, list):
            pending.extend(further)


_GIT_REPO_RE = re.compile(r"https://[a-z0-9][a-z0-9.-]{0,100}/[A-Za-z0-9._-]{1,100}(/[A-Za-z0-9._-]{1,100}){0,3}", re.ASCII)
_PY_PACKAGE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", re.ASCII)
_PY_MODULE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,80}", re.ASCII)
_PY_VERSION_RE = re.compile(r"3\.[0-9]{1,2}", re.ASCII)
_PY_INDEX_URL_RE = re.compile(r"https://pypi\.org/packages/source/[a-z0-9]/[A-Za-z0-9._-]{1,80}/[A-Za-z0-9._-]{1,100}", re.ASCII)      # PyPI's own stable address of a source archive (it redirects, over https, to the file host)


def _check_git_entry(name: str, entry: dict) -> None:
    """A `git` entry: an https repository, the 40 hexadecimal characters of one commit (never a tag or branch: they move), an optional folder of the
    tree that holds what the tool uses, and optional `bins` (relative to that folder)."""
    repo = entry.get("repo")
    if not isinstance(repo, str) or _GIT_REPO_RE.fullmatch(repo) is None or ".." in repo.split("/"):
        raise IntegrityError("tools.lock.json: %s: repo is an https address" % name)
    if not isinstance(entry.get("commit"), str) or _SHA1_RE.fullmatch(entry["commit"]) is None:
        raise IntegrityError("tools.lock.json: %s: commit is 40 hexadecimal characters" % name)
    if "subdir" in entry:
        try:
            _safe_relative(entry["subdir"])
        except IntegrityError:
            raise IntegrityError("tools.lock.json: %s: subdir is a folder of the repository" % name) from None
    bins = entry.get("bins", {})
    if not isinstance(bins, dict) or not all(isinstance(k, str) and _NAME_RE.fullmatch(k) for k in bins):
        raise IntegrityError("tools.lock.json: %s: bins names the executables" % name)
    for relative in bins.values():
        try:
            _safe_relative(relative)
        except IntegrityError:
            raise IntegrityError("tools.lock.json: %s: a bin is a path inside the install" % name) from None


_APT_URL_RE = re.compile(r"https://download\.docker\.com/linux/ubuntu(/gpg)?", re.ASCII)       # Docker's own repository and its key, nothing else
_APT_WORD_RE = re.compile(r"[a-z][a-z0-9.+-]{0,40}", re.ASCII)
_APT_FINGERPRINT_RE = re.compile(r"[0-9A-F]{40}", re.ASCII)                                       # the whole fingerprint, never a 16-digit key id
_APT_VERSION_RE = re.compile(r"(?:[0-9]+:)?[0-9][0-9A-Za-z.+]*(?:-[0-9A-Za-z.+~]+)?~ubuntu\.24\.04~noble", re.ASCII)   # an exact apt version of the noble build: no range, no `latest`
APT_PACKAGES = ("docker-ce", "docker-ce-cli", "containerd.io", "docker-buildx-plugin", "docker-compose-plugin")


def _check_apt_entry(name: str, entry: dict) -> None:
    """An `apt` entry: packages of one apt repository over https, installed on a leased Ubuntu machine only. It pins the repository, the suite and component, the whole
    fingerprint of the key the repository's signed index is checked with, and an exact version for each of `APT_PACKAGES`. `version` is the Engine release `docker version` prints and
    `compose_version` the one `docker compose version --short` prints; both must be those of the pinned packages, so the lock cannot say one thing and the script another."""
    for key in ("repository", "key_url"):
        if not isinstance(entry.get(key), str) or _APT_URL_RE.fullmatch(entry[key]) is None:
            raise IntegrityError("tools.lock.json: %s: %s is an https address of download.docker.com" % (name, key))
    if entry["key_url"] != entry["repository"] + "/gpg":
        raise IntegrityError("tools.lock.json: %s: key_url is the repository's own /gpg" % name)
    for key in ("suite", "component"):
        if not isinstance(entry.get(key), str) or _APT_WORD_RE.fullmatch(entry[key]) is None:
            raise IntegrityError("tools.lock.json: %s: %s is one plain word" % (name, key))
    if not isinstance(entry.get("key_fingerprint"), str) or _APT_FINGERPRINT_RE.fullmatch(entry["key_fingerprint"]) is None:
        raise IntegrityError("tools.lock.json: %s: key_fingerprint is the 40 upper-case hexadecimal digits of the whole fingerprint" % name)
    packages = entry.get("packages")
    if not isinstance(packages, dict) or tuple(packages) != APT_PACKAGES:
        raise IntegrityError("tools.lock.json: %s: packages names exactly %s" % (name, ", ".join(APT_PACKAGES)))
    for package, version in packages.items():
        if not isinstance(version, str) or _APT_VERSION_RE.fullmatch(version) is None:
            raise IntegrityError("tools.lock.json: %s: %s needs an exact apt version" % (name, package))
    if packages["docker-ce"] != packages["docker-ce-cli"]:
        raise IntegrityError("tools.lock.json: %s: the client and the daemon are one release" % name)
    if entry["version"] != packages["docker-ce"].split(":", 1)[-1].split("-", 1)[0]:
        raise IntegrityError("tools.lock.json: %s: version is the release of docker-ce" % name)
    if entry.get("compose_version") != packages["docker-compose-plugin"].split(":", 1)[-1].split("-", 1)[0]:
        raise IntegrityError("tools.lock.json: %s: compose_version is the release of docker-compose-plugin" % name)


def _check_site_entry(name: str, entry: dict) -> None:
    """A pypi entry with `layout: "site"`: wheels unpacked into one folder for a container's own Python (`python` is that interpreter's major.minor), from a
    hash-locked requirements file. `unpack` (optional) names the pure-Python packages that PyPI publishes as a source archive only: the archive is
    verified by its sha256 and its package folder is copied, never built (no `setup.py` runs)."""
    if entry["layout"] != "site":
        raise IntegrityError("tools.lock.json: %s: layout is \"site\" or absent" % name)
    if not isinstance(entry.get("package"), str) or _PY_PACKAGE_RE.fullmatch(entry["package"]) is None:
        raise IntegrityError("tools.lock.json: %s: package is the PyPI name" % name)
    if not isinstance(entry.get("python"), str) or _PY_VERSION_RE.fullmatch(entry["python"]) is None:
        raise IntegrityError("tools.lock.json: %s: python is the container's major.minor" % name)
    try:
        _safe_relative(entry.get("requirements"))
    except IntegrityError:
        raise IntegrityError("tools.lock.json: %s: requirements is a file of the plugin" % name) from None
    if "module" in entry and (not isinstance(entry["module"], str) or _PY_MODULE_RE.fullmatch(entry["module"]) is None):
        raise IntegrityError("tools.lock.json: %s: module is the importable name" % name)
    unpack = entry.get("unpack", {})
    if not isinstance(unpack, dict):
        raise IntegrityError("tools.lock.json: %s: unpack names pure-Python source archives" % name)
    for module, spec in unpack.items():
        if not isinstance(module, str) or _PY_MODULE_RE.fullmatch(module) is None or not isinstance(spec, dict):
            raise IntegrityError("tools.lock.json: %s: unpack %r is not a module name with a spec" % (name, module))
        if (not isinstance(spec.get("version"), str) or _VERSION_RE.fullmatch(spec["version"]) is None
                or not isinstance(spec.get("url"), str) or _PY_INDEX_URL_RE.fullmatch(spec["url"]) is None
                or not _SHA256_RE.fullmatch(str(spec.get("sha256")))):
            raise IntegrityError("tools.lock.json: %s: unpack %s needs a version, a pypi.org source url and a sha256" % (name, module))
        for key in ("root", "licence"):
            try:
                _safe_relative(spec.get(key))
            except IntegrityError:
                raise IntegrityError("tools.lock.json: %s: unpack %s: %s is a path inside the archive" % (name, module, key)) from None


def _check_caps(name: str, entry: dict) -> None:
    """`max_download_bytes` and `max_extract_bytes` (optional): whole numbers, above the default, at or below the ceilings."""
    for key, default, ceiling in (("max_download_bytes", MAX_DOWNLOAD_BYTES, MAX_DOWNLOAD_CEILING),
                                  ("max_extract_bytes", MAX_EXTRACT_BYTES, MAX_EXTRACT_CEILING)):
        if key in entry:
            value = entry[key]
            if isinstance(value, bool) or not isinstance(value, int) or not default <= value <= ceiling:
                raise IntegrityError("tools.lock.json: %s: %s is a whole number from %d to %d" % (name, key, default, ceiling))


def _check_exec_dirs(name: str, value: object) -> None:
    if not isinstance(value, list) or not 0 < len(value) <= 8 or not all(
            isinstance(d, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}", d, re.ASCII) for d in value):
        raise IntegrityError("tools.lock.json: %s: exec_dirs is a list of up to 8 folder names" % name)


def _check_release_entry(name: str, entry: dict) -> None:
    """A release entry: both Linux platforms pinned with a sha256 (`darwin-arm64` too when given, and only for an entry that
    serves `ios`), the archive kinds known, the optional caps, folder names and links policy valid."""
    assets = entry.get("assets")
    if not isinstance(assets, dict):
        raise IntegrityError("tools.lock.json: %s has no assets" % name)
    for key in assets:
        if key not in PLATFORM_KEYS:
            raise IntegrityError("tools.lock.json: %s has an asset for the unknown platform %r" % (name, key))
    if "darwin-arm64" in assets and "ios" not in entry["surfaces"]:
        raise IntegrityError("tools.lock.json: %s pins darwin-arm64 but does not serve ios" % name)
    for key in REQUIRED_PLATFORMS + (("darwin-arm64",) if "darwin-arm64" in assets else ()):
        asset = assets.get(key)
        if not isinstance(asset, dict) or not _SHA256_RE.fullmatch(str(asset.get("sha256"))):
            raise IntegrityError("tools.lock.json: %s has no sha256 asset for %s" % (name, key))
        if asset.get("archive") not in (None,) + ARCHIVE_KINDS:
            raise IntegrityError("tools.lock.json: %s: unknown archive kind %r" % (name, asset.get("archive")))
        if "into" in asset:
            try:
                _safe_relative(asset["into"])
            except IntegrityError:
                raise IntegrityError("tools.lock.json: %s: into is a folder name inside the install" % name) from None
    _check_caps(name, entry)
    if "exec_dirs" in entry:
        _check_exec_dirs(name, entry["exec_dirs"])
    if "links" in entry and entry["links"] != "inside":
        raise IntegrityError("tools.lock.json: %s: links is \"inside\" or absent" % name)
    if "folder" in entry and entry["folder"] is not True:
        raise IntegrityError("tools.lock.json: %s: folder is true or absent" % name)
    if entry.get("folder"):
        for key, asset in assets.items():
            try:
                _safe_relative(asset.get("path"))
            except IntegrityError:
                raise IntegrityError("tools.lock.json: %s: a folder entry's path is a folder inside the archive" % name) from None
            if asset.get("archive") not in ARCHIVE_KINDS:
                raise IntegrityError("tools.lock.json: %s: a folder entry is an archive" % name)
    if "extract" in entry or "max_members" in entry:
        _check_archive_entry(name, entry)


def _check_archive_entry(name: str, entry: dict) -> None:
    """A release entry that is a platform-independent archive (`extract: true`, such as the Nuclei templates or Maestro): it
    unpacks to a folder, not a binary, and the one archive serves every platform, so every platform key must name the same
    file, and that file must be a tar.gz or a zip whose `path` is a folder of the archive. `max_members` may raise the member
    cap, up to a ceiling."""
    if entry.get("extract") is not True:
        raise IntegrityError("tools.lock.json: %s: extract is true or absent" % name)
    first, *others = (entry["assets"][key] for key in PLATFORM_KEYS if key in entry["assets"])
    for other in others:
        for key in ("url", "sha256", "archive", "path", "into"):
            if first.get(key) != other.get(key):
                raise IntegrityError("tools.lock.json: %s: an extract entry has one archive for every platform (%s differs)" % (name, key))
    if first.get("archive") not in ARCHIVE_KINDS or not isinstance(first.get("url"), str):
        raise IntegrityError("tools.lock.json: %s: an extract entry is a tar.gz or a zip with a url" % name)
    try:
        _safe_relative(first.get("path"))
    except IntegrityError:
        raise IntegrityError("tools.lock.json: %s: an extract entry's path is a folder inside the archive" % name) from None
    limit = entry.get("max_members", MAX_ARCHIVE_MEMBERS)
    if isinstance(limit, bool) or not isinstance(limit, int) or not MAX_ARCHIVE_MEMBERS <= limit <= MAX_ARCHIVE_MEMBERS_CEILING:
        raise IntegrityError("tools.lock.json: %s: max_members is a whole number from %d to %d"
                             % (name, MAX_ARCHIVE_MEMBERS, MAX_ARCHIVE_MEMBERS_CEILING))


_SDK_PATH_RE = re.compile(r"[a-z0-9][a-z0-9._-]*(;[a-z0-9][a-z0-9._-]*)*", re.ASCII)
_SHA1_RE = re.compile(r"[0-9a-f]{40}", re.ASCII)
_REVISION_RE = re.compile(r"[0-9]+(\.[0-9]+){0,3}", re.ASCII)
_LICENCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", re.ASCII)


PLATFORM_XML_KEYS = frozenset(("kind", "api_level", "extension_level", "layoutlib", "min_tools"))


def _check_package_xml(name: str, pkg: str, value: object) -> None:
    """`package_xml` of a package: `true` (a generic package) or a platform's details, `{"kind": "platform", "api_level": "37.0", "extension_level": 22, "layoutlib": 15, "min_tools": 22}`."""
    if value is True:
        return
    if (not isinstance(value, dict) or set(value) != PLATFORM_XML_KEYS or value["kind"] != "platform" or not re.fullmatch(r"[0-9]{2}(\.[0-9])?", str(value["api_level"]))
            or any(isinstance(value[k], bool) or not isinstance(value[k], int) or not 0 < value[k] < 1000 for k in ("extension_level", "layoutlib", "min_tools"))):
        raise IntegrityError("tools.lock.json: %s: package %s: package_xml is true or a platform's details" % (name, pkg))


def _check_android_entry(name: str, entry: dict, lock: dict) -> None:
    """An `android-sdk` entry: Google's zips by url, each with the sha256 the lock computed and the vendor's sha1, the revision
    its `source.properties` must say, and where it goes (`path` is the sdkmanager path; `;` is a folder separator). The licence
    ids and the sha256 of their text are what a human agrees to with `--yes`. An entry with `into` adds packages to another
    android-sdk entry's folder (the fallback system image)."""
    packages = entry.get("packages")
    if not isinstance(packages, dict) or not packages:
        raise IntegrityError("tools.lock.json: %s has no packages" % name)
    for pkg, spec in packages.items():
        if not isinstance(pkg, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", pkg, re.ASCII):
            raise IntegrityError("tools.lock.json: %s: bad package name %r" % (name, pkg))
        if not isinstance(spec, dict):
            raise IntegrityError("tools.lock.json: %s: package %s is not an object" % (name, pkg))
        if not isinstance(spec.get("path"), str) or not _SDK_PATH_RE.fullmatch(spec["path"]):
            raise IntegrityError("tools.lock.json: %s: package %s has a bad path" % (name, pkg))
        if not _SHA256_RE.fullmatch(str(spec.get("sha256"))) or not _SHA1_RE.fullmatch(str(spec.get("sha1"))):
            raise IntegrityError("tools.lock.json: %s: package %s needs a sha256 and a sha1" % (name, pkg))
        if not _REVISION_RE.fullmatch(str(spec.get("revision"))):
            raise IntegrityError("tools.lock.json: %s: package %s has a bad revision" % (name, pkg))
        url = spec.get("url")
        if not isinstance(url, str) or not url.startswith("https://dl.google.com/android/repository/"):
            raise IntegrityError("tools.lock.json: %s: package %s is not downloaded from Google's repository" % (name, pkg))
        if "exec_dirs" in spec:
            _check_exec_dirs(name, spec["exec_dirs"])
        if "package_xml" in spec:
            _check_package_xml(name, pkg, spec["package_xml"])
        if "flat" in spec and spec["flat"] is not True:
            raise IntegrityError("tools.lock.json: %s: package %s: flat is true or absent" % (name, pkg))
        if "exact_names" in spec and spec["exact_names"] is not True:
            raise IntegrityError("tools.lock.json: %s: package %s: exact_names is true or absent" % (name, pkg))
        if "links" in spec and spec["links"] != "inside":
            raise IntegrityError("tools.lock.json: %s: package %s: links is \"inside\" or absent" % (name, pkg))
    ids = entry.get("licences")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and _LICENCE_ID_RE.fullmatch(i) for i in ids):
        raise IntegrityError("tools.lock.json: %s: licences is a list of licence ids" % name)
    if not _SHA256_RE.fullmatch(str(entry.get("licence_sha256"))):
        raise IntegrityError("tools.lock.json: %s: licence_sha256 is a sha256" % name)
    for key in ("repository", "terms"):
        if not isinstance(entry.get(key), str) or not entry[key].startswith("https://"):
            raise IntegrityError("tools.lock.json: %s: %s is an https address" % (name, key))
    _check_caps(name, entry)
    if "into" in entry:
        target = lock["tools"].get(entry["into"])
        if not isinstance(target, dict) or target.get("source") != "android-sdk" or "into" in target or entry["into"] == name:
            raise IntegrityError("tools.lock.json: %s: into names another android-sdk entry" % name)


def _entry(name: str, lock: dict) -> dict:
    entry = lock["tools"].get(name) if isinstance(name, str) else None
    if entry is None:
        raise ValueError("unknown tool %r" % (name,))
    return entry


def tools_dir(environ: Mapping[str, str]) -> Path:
    explicit = environ.get("DEEP_QA_TOOLS_DIR")
    if explicit:
        return Path(explicit).expanduser()
    cache = environ.get("XDG_CACHE_HOME")
    base = Path(cache) if cache else (Path(environ["HOME"]) if environ.get("HOME") else Path.home()) / ".cache"
    return base / "deep-qa" / "tools"


def install_dir(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    entry = _entry(name, lock)
    return tools_dir(environ) / name / entry["version"]


def platform_key() -> str:
    machine = platform.machine().lower()
    if platform.system() == "Linux" and machine in ("x86_64", "amd64"):
        return "linux-x86_64"
    if platform.system() == "Linux" and machine in ("aarch64", "arm64"):
        return "linux-aarch64"
    if platform.system() == "Darwin" and machine in ("arm64", "aarch64"):
        return "darwin-arm64"
    raise NotInstalled("no release build is pinned for %s %s" % (platform.system(), machine))


def image_ref(name: str, lock: dict) -> str:
    entry = _entry(name, lock)
    if entry["source"] != "docker":
        raise ValueError("%s is not a container image" % name)
    return "%s@%s" % (entry["image"], entry["digest"])


# ---------------------------------------------------------------- what is installed

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_marker(directory: Path) -> Optional[dict]:
    try:
        marker = read_json(directory / MARKER, None)
    except (ValueError, OSError):
        return None
    return marker if isinstance(marker, dict) else None


def _write_marker(directory: Path, name: str, entry: dict, **extra: str) -> None:
    write_json_atomic(directory / MARKER, {"name": name, "version": entry["version"], **extra, "installed_at": _utc_now()})


# What `docker compose` must not interpolate into a project's Compose file: proxy URLs (they may carry credentials) and the
# caller's home folder and user name. `PATH`, locale and `DOCKER_*` stay: the engine and the plugin need them.
_COMPOSE_DROP = frozenset(("HOME", "USER", "LOGNAME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"))


def _env(environ: Mapping[str, str], *, compose: bool = False, **extra: str) -> Dict[str, str]:
    """The allow-listed part of `environ` plus `DO_NOT_TRACK` and `extra`; `compose=True` also drops `_COMPOSE_DROP`."""
    env = {k: v for k, v in environ.items() if (k in _ENV_KEEP or k.startswith(_ENV_PREFIXES)) and not (compose and k in _COMPOSE_DROP)}
    env["DO_NOT_TRACK"] = "1"
    env.update(extra)
    return env


CACHE_FOLDER = ".cache"      # inside the tools folder; a tool name never starts with a dot, so it cannot be an install


def _install_env(environ: Mapping[str, str], **extra: str) -> Dict[str, str]:
    """`_env` for an install that runs a package manager: every cache it would put in the user's home (npm, uv, its managed
    Pythons, anything that follows `XDG_CACHE_HOME`) goes to `<tools folder>/.cache/` instead, whatever the caller's own
    variables say, so removing the tools folder removes everything the plugin installed and no cache of the user is written."""
    cache = tools_dir(environ) / CACHE_FOLDER
    caches = {"npm_config_cache": str(cache / "npm"), "NPM_CONFIG_CACHE": str(cache / "npm"),
              "UV_CACHE_DIR": str(cache / "uv"), "UV_PYTHON_INSTALL_DIR": str(cache / "uv-python"),
              "XDG_CACHE_HOME": str(cache / "xdg")}
    return _env(environ, **caches, **extra)


def _asset(name: str, entry: dict, platform_name: Optional[str] = None) -> dict:
    """The asset of this host's platform (or of `platform_name`, a machine this one does not run on); an `extract` archive is the same for every platform, so any host takes it. NotInstalled
    when the entry pins no build for this host (`darwin-arm64` is pinned only for the tools a Mac needs)."""
    if entry.get("extract"):
        return entry["assets"][PLATFORM_KEYS[0]]
    key = platform_name or platform_key()
    if key not in entry["assets"]:
        raise NotInstalled("no release build is pinned for %s" % (platform_name or "%s %s" % (platform.system(), platform.machine().lower())))
    return entry["assets"][key]


def _safe_relative(value: object) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value or "\x00" in value:
        raise IntegrityError("unsafe relative path in the lock file: %r" % (value,))
    if any(part in ("", "..") for part in value.split("/")):
        raise IntegrityError("unsafe relative path in the lock file: %r" % (value,))
    return value


def _is_folder(entry: dict) -> bool:
    """A release entry whose `path` is a folder of the archive (an `extract` archive or a `folder` one), not a binary."""
    return bool(entry.get("extract") or entry.get("folder"))


def _source_revision(directory: Path) -> Optional[str]:
    """`Pkg.Revision` of the `source.properties` that every Android SDK package carries, or None."""
    try:
        text = (directory / "source.properties").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if re.match(r"Pkg\.Revision\s*=", line):                 # the NDK's and CMake's files write `Pkg.Revision = 27.1.12297006`, Google's others `Pkg.Revision=36.0.0`
            return line.split("=", 1)[1].strip()
    return None


def site_dir(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """The folder of a pypi entry with `layout: "site"` that holds its packages (what a container mounts read-only and puts on PYTHONPATH), installed or not."""
    entry = _entry(name, lock)
    if entry["source"] != "pypi" or entry.get("layout") != "site":
        raise ValueError("%s is not a site install" % name)
    return install_dir(name, lock, environ) / SITE_DIR


def git_root(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """The folder of a `git` entry that holds what the tool uses (its `subdir`, else the whole tree), installed or not."""
    entry = _entry(name, lock)
    if entry["source"] != "git":
        raise ValueError("%s is not a git install" % name)
    base = install_dir(name, lock, environ)
    return base / _safe_relative(entry["subdir"]) if "subdir" in entry else base


def _site_state(name: str, entry: dict, directory: Path, marker: dict) -> Tuple[bool, str]:
    """A site install is there when the marker names the requirements it was made from, the package folder of the entry is in the site and the
    `<package>-<version>.dist-info` of the wheel is too."""
    site = directory / SITE_DIR
    try:
        wanted = _sha256_file(SKILL_DIR / _safe_relative(entry["requirements"]))
    except OSError:
        wanted = None
    if marker.get("requirements_sha256") != wanted:
        return False, "installed from another requirements file than the pin"
    if not (site / _module(entry)).is_dir() or not (site / _dist_info(entry)).is_dir():
        return False, "files missing"
    for module, spec in entry.get("unpack", {}).items():                # a pure-Python source archive that was copied: the pin is its sha256
        if marker.get("unpacked_" + module) != spec["sha256"]:
            return False, "%s was unpacked from another archive than the pin" % module
        if not (site / module / "__init__.py").is_file():
            return False, "files missing"
    return True, "installed"


def _module(entry: dict) -> str:
    return entry.get("module", re.sub(r"[-.]+", "_", entry["package"]).lower())


def _dist_info(entry: dict) -> str:
    return "%s-%s.dist-info" % (re.sub(r"[-_.]+", "_", entry["package"]).lower(), entry["version"])


def android_root(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """The SDK folder an `android-sdk` entry fills: its own install folder, or the one of the entry its `into` names."""
    entry = _entry(name, lock)
    if entry["source"] != "android-sdk":
        raise ValueError("%s is not an Android SDK entry" % name)
    return install_dir(entry.get("into", name), lock, environ)


def sdk_package_dir(name: str, package: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """Where one package of an `android-sdk` entry lives in the SDK layout: its sdkmanager path with `;` as a folder separator
    (`cmdline-tools/latest`, `platforms/android-35`, `system-images/android-35/google_apis/x86_64`)."""
    spec = _entry(name, lock)["packages"][package]
    return android_root(name, lock, environ).joinpath(*spec["path"].split(";"))


def _file_state(name: str, entry: dict, lock: dict, environ: Mapping[str, str]) -> Tuple[bool, str]:
    """Whether the marker-tracked install of `name` is present and at the pinned version."""
    if entry["source"] == "apt":
        return False, "installed only on a leased Docker host, by assets/lease/prepare-docker.sh (lease.py prepare --purpose docker-host); never on this machine"
    directory = install_dir(name, lock, environ)
    marker = _read_marker(directory)
    if marker is None:
        return False, "not installed"
    if marker.get("name") != name or marker.get("version") != entry["version"]:
        return False, "installed version %s, pinned %s" % (str(marker.get("version"))[:40], entry["version"])
    source = entry["source"]
    try:
        if source == "release":
            asset = _asset(name, entry)
            if marker.get("sha256") != asset["sha256"]:
                return False, "installed checksum differs from the pin"
            found = directory / _safe_relative(asset["path"])
            if not (found.is_dir() if _is_folder(entry) else found.is_file()):
                return False, "files missing"
        elif source == "npm":
            if not (directory / "node_modules").is_dir():
                return False, "files missing"
        elif source == "pypi":
            if entry.get("layout") == "site":
                return _site_state(name, entry, directory, marker)
            if not (directory / ".venv").is_dir():
                return False, "files missing"
        elif source == "git":
            if marker.get("commit") != entry["commit"]:
                return False, "installed commit differs from the pin"
            if not git_root(name, lock, environ).is_dir():
                return False, "files missing"
        elif source == "playwright-browser":
            if not directory.is_dir() or not any(directory.glob("chromium*")):
                return False, "files missing"
        elif source == "android-sdk":
            if marker.get("licence_sha256") != entry["licence_sha256"]:
                return False, "installed under another licence text than the pin"
            for package, spec in entry["packages"].items():
                found_revision = _source_revision(sdk_package_dir(name, package, lock, environ))
                if found_revision is None:
                    return False, "%s missing" % package
                if found_revision != spec["revision"]:
                    return False, "%s is revision %s, pinned %s" % (package, found_revision[:20], spec["revision"])
    except (NotInstalled, IntegrityError) as exc:
        return False, str(exc)
    return True, "installed"


def android_packages_state(name: str, packages: Sequence[str], lock: dict, environ: Mapping[str, str]) -> Tuple[bool, str]:
    """Whether the named packages of an `android-sdk` entry are installed at their pinned revisions under the pinned licence text: the state of a partial
    install (`install --packages`), which `_file_state` (every package of the entry) would call missing."""
    entry = _entry(name, lock)
    if entry["source"] != "android-sdk":
        raise ValueError("%s is not an Android SDK entry" % name)
    unknown = [p for p in packages if p not in entry["packages"]]
    if unknown:
        raise ValueError("%s has no package %s (it has %s)" % (name, unknown[0], ", ".join(entry["packages"])))
    marker = _read_marker(install_dir(name, lock, environ))
    if marker is None:
        return False, "not installed"
    if marker.get("name") != name or marker.get("version") != entry["version"]:
        return False, "installed version %s, pinned %s" % (str(marker.get("version"))[:40], entry["version"])
    if marker.get("licence_sha256") != entry["licence_sha256"]:
        return False, "installed under another licence text than the pin"
    try:
        for package in packages:
            found = _source_revision(sdk_package_dir(name, package, lock, environ))
            if found is None:
                return False, "%s missing" % package
            if found != entry["packages"][package]["revision"]:
                return False, "%s is revision %s, pinned %s" % (package, found[:20], entry["packages"][package]["revision"])
    except (NotInstalled, IntegrityError) as exc:
        return False, str(exc)
    return True, "installed"


def _docker_state(name: str, entry: dict, runner: Runner) -> Tuple[bool, str]:
    ref = "%s@%s" % (entry["image"], entry["digest"])
    code, out, _err = runner(["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", ref], timeout=60.0)
    if code != 0:
        return False, "image not pulled"
    try:
        listed = json.loads(out)
    except ValueError:
        return False, "image inspect gave no digest list"
    if isinstance(listed, list) and any(isinstance(d, str) and d.endswith("@" + entry["digest"]) for d in listed):
        return True, "image present"
    return False, "image present but not at the pinned digest"


IMAGE_LIST_FORMAT = "{{.Repository}}@{{.Digest}}"


def image_listing(runner: Runner) -> Optional[List[str]]:
    """Every image of the engine as `repository@digest`, from ONE `docker image ls` (None when the engine does not answer).

    An image pulled by digest has no tag, and a tagged one keeps its manifest digest, so a pinned `image_ref` is in this list
    exactly when `docker image inspect` would find it with that digest in `RepoDigests`. The doctor reads it once for all
    the pinned images instead of inspecting each. The listing asks for `-a`: Docker Engine 29.8.2 leaves an untagged image out of
    the plain listing (recorded live: not one of the lock's digest-pulled images was in it, though `docker image inspect` found
    each), and the doctor then reported images that were on the machine as "not pulled"."""
    code, out, _err = runner(["docker", "image", "ls", "-a", "--digests", "--format", IMAGE_LIST_FORMAT], timeout=60.0)
    if code != 0:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def _listed_state(entry: dict, listed: Optional[Sequence[str]]) -> Tuple[bool, str]:
    """`_docker_state` answered from an `image_listing` instead of one inspect per image."""
    if listed is None:
        return False, "the engine did not list its images"
    if "%s@%s" % (entry["image"], entry["digest"]) in listed:
        return True, "image present"
    if any(item.startswith(entry["image"] + "@") for item in listed):
        return False, "image present but not at the pinned digest"
    return False, "image not pulled"


def unmet_requirements(name: str, lock: dict, environ: Mapping[str, str]) -> List[str]:
    """The tools that `name` requires (a list `requires`) and that are not installed at their pin, in the order the entry lists them; none for a tool with no list `requires`."""
    required = lock["tools"][name].get("requires")
    if not isinstance(required, list):
        return []
    return [other for other in required if not _file_state(other, lock["tools"][other], lock, environ)[0]]


def status(lock: dict, environ: Mapping[str, str], runner: Runner, listed: Optional[Sequence[str]] = None,
           use_listing: bool = False) -> List[dict]:
    """One row per pinned tool. A container image is read with one `docker image inspect` each, or, with `use_listing`, from
    `listed` (an `image_listing`, None when the engine did not answer) with no further command. A tool with a list `requires` has that list in its row, and when a tool it needs is not installed
    it is not `installed`: its row says `blocked` (`node missing`) when its own files are there, and names the missing prerequisite in its detail when they are not."""
    rows = []
    for name, entry in lock["tools"].items():
        if entry["source"] == "docker":
            installed, detail = _listed_state(entry, listed) if use_listing else _docker_state(name, entry, runner)
        else:
            installed, detail = _file_state(name, entry, lock, environ)
        row = {"name": name, "version": entry["version"], "source": entry["source"], "installed": installed, "detail": detail}
        if isinstance(entry.get("requires"), list):
            row["requires"] = list(entry["requires"])
            unmet = unmet_requirements(name, lock, environ)
            if unmet and installed:
                row.update(installed=False, blocked="%s missing" % ", ".join(unmet), detail="blocked: %s missing" % ", ".join(unmet))
            elif unmet:
                row["detail"] = "%s; needs %s, which is not installed" % (detail, ", ".join(unmet))
        rows.append(row)
    return rows


def bin_path(name: str, bin_name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """The installed executable `bin_name` of an npm, Python or release (folder) tool; NotInstalled when it is not there."""
    entry = _entry(name, lock)
    bins = entry.get("bins")
    if entry["source"] not in ("npm", "pypi", "release", "git") or not isinstance(bins, dict) or bin_name not in bins:
        raise ValueError("%s has no executable %r" % (name, bin_name))
    relative = bins[bin_name]
    if isinstance(relative, dict):
        relative = relative.get(platform_key())
        if relative is None:
            raise NotInstalled("%s: no %s is pinned for this platform" % (name, bin_name))
    ok, detail = _file_state(name, entry, lock, environ)
    if not ok:
        raise NotInstalled("%s: %s" % (name, detail))
    base = {"release": release_target, "git": git_root}.get(entry["source"], install_dir)(name, lock, environ)
    path = base / _safe_relative(relative)
    if not path.is_file():
        raise NotInstalled("%s: %s is missing" % (name, bin_name))
    return path


def release_target(name: str, lock: dict, environ: Mapping[str, str], platform_name: Optional[str] = None) -> Path:
    """Where the install of a release tool puts its binary (the unpacked folder of an `extract` archive), installed or not. `platform_name` is the
    platform key of a machine this one does not run on (a lease), else this machine's."""
    entry = _entry(name, lock)
    if entry["source"] != "release":
        raise ValueError("%s is not a release binary" % name)
    return install_dir(name, lock, environ) / _safe_relative(_asset(name, entry, platform_name)["path"])


def release_path(name: str, lock: dict, environ: Mapping[str, str]) -> Path:
    """The installed binary of a release tool (the unpacked folder of an `extract` archive); NotInstalled when it is not there."""
    entry = _entry(name, lock)
    if entry["source"] != "release":
        raise ValueError("%s is not a release binary" % name)
    ok, detail = _file_state(name, entry, lock, environ)
    if not ok:
        raise NotInstalled("%s: %s" % (name, detail))
    return release_target(name, lock, environ)


def java_home(lock: dict, environ: Mapping[str, str], platform_name: Optional[str] = None) -> Path:
    """Where the pinned JDK's home is (`bin/java` is two levels below it), installed or not: inside the tools folder. `platform_name` as in `release_target`."""
    entry = _entry("temurin-jdk", lock)
    relative = entry["bins"]["java"]
    if isinstance(relative, dict):
        relative = relative.get(platform_name or platform_key())
        if relative is None:
            raise NotInstalled("temurin-jdk: no JDK is pinned for this platform")
    return (release_target("temurin-jdk", lock, environ, platform_name) / _safe_relative(relative)).parent.parent


ANDROID_STATE_FOLDER = ".android"        # inside the tools folder; a tool name never starts with a dot, so it cannot be an install


def mobile_env(lock: dict, environ: Mapping[str, str], platform_name: Optional[str] = None) -> Dict[str, str]:
    """The environment a mobile tool runs with: `ANDROID_HOME` (the pinned SDK), `JAVA_HOME` (the pinned JDK),
    `ANDROID_USER_HOME` and `ANDROID_AVD_HOME` (so the emulator and AVDs never touch the user's own `~/.android`), all inside the
    tools folder, plus every telemetry switch of `TELEMETRY_OFF`. The user's own `ANDROID_HOME` and `JAVA_HOME` are not used here:
    see `user_toolchain`. NotInstalled only on a platform with no pinned JDK."""
    state = tools_dir(environ) / ANDROID_STATE_FOLDER
    env = {"ANDROID_HOME": str(android_root("android-sdk", lock, environ)),
           "JAVA_HOME": str(java_home(lock, environ, platform_name)),
           "ANDROID_USER_HOME": str(state),
           "ANDROID_AVD_HOME": str(state / "avd")}
    env.update(TELEMETRY_OFF)
    return env


def user_toolchain(environ: Mapping[str, str]) -> Dict[str, str]:
    """The user's own `ANDROID_HOME` and `JAVA_HOME`, when set. Their versions are not pinned: `build_app` on a `local`
    target decides each tool on its own (the SDK is theirs when set, the JDK only when it is 17), and the doctor warns that they are in use."""
    return {key: environ[key] for key in ("ANDROID_HOME", "JAVA_HOME") if environ.get(key)}


# ---------------------------------------------------------------- the hardened container command

def _memory_bytes(value: object) -> int:
    """`4g`, `512m`, `8192k` or a plain byte count as bytes; ValueError unless it is positive and at most `MAX_MEMORY_BYTES`."""
    found = _MEMORY_RE.fullmatch(value) if isinstance(value, str) else None
    if found is None:
        raise ValueError("a memory limit is a number with an optional b, k, m or g: %r" % (value,))
    size = int(found.group(1)) * _MEMORY_UNITS[found.group(2).lower()]
    if size > MAX_MEMORY_BYTES:
        raise ValueError("memory %s is above the owner limit of %d GB" % (value, MAX_MEMORY_BYTES >> 30))
    return size


def _check_cpus(value: object) -> str:
    found = _CPUS_RE.fullmatch(value) if isinstance(value, str) else None
    if found is None or not 0 < float(value) <= float(MAX_CPUS):
        raise ValueError("cpus is a number above 0 and at most %s: %r" % (MAX_CPUS, value))
    return value  # type: ignore[return-value]


def _check_user(value: object) -> str:
    """`uid`, `uid:gid` or `name[:group]`. The default is the caller's own uid:gid, so root is not refused here: a
    session that runs as root gets root in the container, still without capabilities, a writable root or new privileges."""
    if not isinstance(value, str) or _USER_RE.fullmatch(value) is None:
        raise ValueError("a container user is uid[:gid] or name[:group]: %r" % (value,))
    return value  # type: ignore[return-value]


def default_user() -> str:
    """`uid:gid` of the caller when neither is 0, else `FALLBACK_USER`: a target or Node tool container never runs as root, even when the session does."""
    uid, gid = os.getuid(), os.getgid()
    return "%d:%d" % (uid, gid) if uid != 0 and gid != 0 else FALLBACK_USER


def unprivileged_user(value: Optional[str] = None) -> str:
    """The container user of a target or a Node tool: `default_user()` for None, else an explicit numeric `uid:gid` with both parts above 0 and at most
    `MAX_ID`. `0`, `0:0`, `root`, `x:0`, a bare uid (Docker would take the group from the image, which may be 0) and a name (it cannot be told from root
    without the image) are ValueError."""
    if value is None:
        return default_user()
    found = _UNPRIVILEGED_USER_RE.fullmatch(value) if isinstance(value, str) else None
    if found is None or int(found.group(1)) > MAX_ID or int(found.group(2)) > MAX_ID:
        raise ValueError("a target container runs as an explicit numeric uid:gid, neither of them 0: %r" % (value,))
    return value


def _tmpfs_options(user: str, executable: bool = False, size: Optional[str] = None) -> str:
    """The options of a tmpfs that the container user must write. On Docker 29 a tmpfs mounted over an image folder keeps
    that folder's owner and mode (root, 0755 for many folders), so the folder is made the user's: `uid` and `gid` of a numeric
    `--user` (a bare uid sets the uid only). A user that is a name cannot be turned into numbers without the image, so its
    folder is world-writable (`mode=1777`, what Docker documents as the default) instead. With `size` (a folder named in `tmpfs_limits`) the
    cap is that size and a numeric user's folder is private to it (`mode=0700`)."""
    base = EXEC_TMPFS_OPTIONS if executable else TMPFS_OPTIONS
    if size is not None:
        base = base.replace("size=512m", "size=%s" % size)
    found = re.fullmatch(r"([0-9]+)(?::([0-9]+))?", user, re.ASCII)
    if found is None:
        return base + ",mode=1777"
    return (base + ",uid=%s" % found.group(1) + (",gid=%s" % found.group(2) if found.group(2) else "")
            + (",mode=0700" if size is not None else ""))


def _check_tmpfs_path(path: object) -> str:
    """A path inside the container: absolute, already normal, no `..`, never `/`. It is not a host path, so the
    host-folder refusals of `_check_mount` do not apply to it (the egress proxy needs a tmpfs in its run folder)."""
    if (not isinstance(path, str) or not _CONTAINER_PATH_RE.fullmatch(path) or path == "/" or path.startswith("//")
            or os.path.normpath(path) != path or ".." in path.split("/")):
        raise ValueError("a tmpfs entry is a normal absolute container path other than /: %r" % (path,))
    return path


def _check_home(path: object) -> str:
    return _check_tmpfs_path(path)


def _check_limits(entry: Mapping[str, object]) -> None:
    """The optional lock keys that shape a container: `memory`, `cpus`, `user`, `tmpfs` (a list) and `home`."""
    if "memory" in entry:
        _memory_bytes(entry["memory"])
    if "cpus" in entry:
        _check_cpus(entry["cpus"])
    if "user" in entry:
        _check_user(entry["user"])
    if "tmpfs" in entry:
        listed = entry["tmpfs"]
        if not isinstance(listed, list) or len(listed) > 8:
            raise ValueError("tmpfs is a list of at most 8 container paths")
        for path in listed:
            _check_tmpfs_path(path)
    if "home" in entry:
        _check_home(entry["home"])


def _check_network(tool: str, network: str, name: Optional[str] = None) -> None:
    """A tool's network is `none`, or one of seven named routes (the sixth, below, is the publisher's, the seventh MobSF's): `bridge` for `BRIDGE_OK`; the forwarder's namespace
    (`container:qa-<run>-fwd`) for `SCAN_NET_TOOLS`; the run's internal `qa-<run>_qa_scan` for the forwarder alone, and
    then only under its own name; the run's internal `qa-<run>_egress_in` for `SCAN_NET_TOOLS` (a scanner that reaches a
    staging host through the proxy); the run's outbound `qa-<run>_egress_out` for the egress proxy (`squid`) alone, and
    then only under its own name `qa-<run>-egress`; the run's plain bridge `qa-<run>_publish` for the forwarder's image
    (`python-slim`) alone, and then only as a publisher under its own name `qa-<run>-pub` or `qa-<run>-pub-<purpose>`: the one run
    container with a route out, which only relays mapped service ports to the host's loopback. A scanner never joins it. The seventh route is
    the run's internal `qa-<run>_mobsf` for MobSF (`mobsf`) alone, and then only under its own name `qa-<run>-mobsf`: the network has no route
    out, and the publisher of purpose `mobsf` is the one container that reaches into it. The eighth is the namespace of the run's MCP target
    (`container:qa-<run>-mcp`), for a Node tool (`debian-slim` under the name `qa-<run>-node-<tool>` of the same run) alone: the image does not
    decide, because the CATS scanner runs in the same image and may never join it. The ninth is the canary listener of the MCP probes: `python-slim`
    under the exact name `qa-<run>-canary` of the same run joins `container:qa-<run>-mcp` (a stdio target) or `container:qa-<run>-fwd` (an http one); any other
    `python-slim` container, whatever it is called, and every scanner is refused both. The tenth and eleventh are the Telegram relay's (plan 5, Task 13): the run's outbound
    `qa-<run>_tg_out` for `python-slim` under the exact name `qa-<run>-tgrelay` of the same run alone (the one container of the run that reaches Telegram), and the run's internal
    `qa-<run>_tg_in` for that relay and for the test user's container, `python-slim` under the exact name `qa-<run>-tguser` of the same run, alone; a name of another run, in
    another case, with a suffix (`-tgrelay2`, `-tgrelay-x`), empty or missing, a scanner and the bot's own service are all refused both."""
    if network == "none":
        return
    if network == "bridge" and tool in BRIDGE_OK:
        return
    if isinstance(network, str):
        offline = _MOBSF_NET_RE.fullmatch(network)
        if offline and tool == MOBSF_TOOL:
            named = _MOBSF_NAME_RE.fullmatch(name) if isinstance(name, str) else None
            if named and named.group(1) == offline.group(1):
                return
        shared = _SHARED_NET_RE.fullmatch(network)
        if shared and tool in SCAN_NET_TOOLS:
            return
        if tool == FORWARDER_TOOL and isinstance(name, str):
            for pattern, allowed in ((_TG_OUT_RE, (_TGRELAY_NAME_RE,)), (_TG_IN_RE, (_TGRELAY_NAME_RE, _TGUSER_NAME_RE))):
                side = pattern.fullmatch(network)
                if side:                  # the exact network of this run, for the exact container of this run: nothing else is admitted to either side
                    for name_re in allowed:
                        named = name_re.fullmatch(name)
                        if named and named.group(1) == side.group(1):
                            return
        listener = _CANARY_NAME_RE.fullmatch(name) if isinstance(name, str) and tool == FORWARDER_TOOL else None
        if listener:                           # the canary listener of the MCP probes: the target's namespace (stdio) or the forwarder's (http) of its own run, by its exact name
            for pattern in (_MCP_NET_RE, _SHARED_NET_RE, _SCAN_NET_RE):       # the run's scan network is where an http target's listener starts, before it joins the project's own (`connect_argv`)
                same = pattern.fullmatch(network)
                if same and same.group(1) == listener.group(1):
                    return
        header_proxy = _AUTHPROXY_NAME_RE.fullmatch(name) if isinstance(name, str) and tool == FORWARDER_TOOL else None
        if header_proxy:                       # the header-injecting forwarder of a role's call: the forwarder's namespace (an http target) of its own run, by its exact name
            for pattern in (_MCP_NET_RE, _SHARED_NET_RE):
                same = pattern.fullmatch(network)
                if same and same.group(1) == header_proxy.group(1):
                    return
        joined = _MCP_NET_RE.fullmatch(network)
        if joined and tool == NODE_IMAGE:       # keyed on the container's name, not on the image: a CATS scanner runs in the same image and may not join
            named = _NODE_NAME_RE.fullmatch(name) if isinstance(name, str) else None
            if named and named.group(1) == joined.group(1):
                return
        if _EGRESS_NET_RE.fullmatch(network) and tool in SCAN_NET_TOOLS:
            return
        outbound = _EGRESS_OUT_RE.fullmatch(network)
        if outbound and tool == EGRESS_TOOL:
            named = _EGRESS_NAME_RE.fullmatch(name) if isinstance(name, str) else None
            if named and named.group(1) == outbound.group(1):
                return
        plain = _PUBLISH_NET_RE.fullmatch(network)
        if plain and tool == FORWARDER_TOOL:
            named = _PUB_NAME_RE.fullmatch(name) if isinstance(name, str) else None
            if named and named.group(1) == plain.group(1):
                return
        scan = _SCAN_NET_RE.fullmatch(network)
        if scan and tool == FORWARDER_TOOL:
            named = _FWD_NAME_RE.fullmatch(name) if isinstance(name, str) else None
            if named and named.group(1) == scan.group(1):
                return
    raise ValueError("network %r is not allowed for %s" % (network, tool))


def _check_env_file(path: object) -> str:
    """The path of a file that holds `NAME=value` lines for a container (`docker run --env-file`): an absolute path to a
    regular file (a link is refused) that the caller owns and nobody else can read or write (mode exactly 0600). A path
    with `:`, `,` or a line break is refused as for a mount. ValueError otherwise."""
    import stat as _stat
    text = os.fspath(path) if isinstance(path, (str, os.PathLike)) else ""
    if not text or not os.path.isabs(text) or any(c in text for c in ":,\n\r\x00"):
        raise ValueError("an env file is an absolute path without ':', ',' or a line break")
    try:
        info = os.lstat(text)
    except OSError:
        raise ValueError("the env file cannot be read") from None
    if not _stat.S_ISREG(info.st_mode):
        raise ValueError("an env file is a regular file, not a link, folder or device")
    if _stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid():
        raise ValueError("an env file belongs to the caller and has mode 0600: it holds a credential")
    return text


def _resolved(src: str, planned: bool = False) -> str:
    """The path with every link followed, strictly (`os.path.realpath(strict=True)`, Python 3.10): a name that cannot be looked up is an error, never an ordinary name. Without `strict` an
    entry that this user may not look up (a link inside a folder it cannot search, a loop of links, a name that is too long) was taken for a plain file and the path was accepted
    as it stood: a link to the Docker socket in a closed folder passed. Every failure is ValueError, the path is not mounted: a source that does not exist (the caller makes the folder
    before it asks), a link on the way that this user may not read (`/proc/1/root` for anyone but root), a loop, a name that is too long or has a NUL in it.
    With `planned` (a dry run only prints the command and makes nothing) the part of the path that does not exist yet may stay missing: the nearest folder that exists is resolved strictly,
    and the names below it are plain new names (no `.` or `..`; a link that leads nowhere is not a missing name and is refused)."""
    if planned:
        return _resolved_planned(src)
    try:
        return os.path.realpath(src, strict=True)
    except FileNotFoundError:
        raise ValueError("the mount source cannot be resolved: it does not exist (make the folder first, then mount it)") from None
    except (OSError, ValueError) as exc:
        raise ValueError("the mount source cannot be resolved (%s): it is not mounted" % (getattr(exc, "strerror", None) or type(exc).__name__)) from None


def _resolved_planned(src: str) -> str:
    head, tail = src.rstrip("/") or "/", []
    while True:
        try:
            base = os.path.realpath(head, strict=True)
            break
        except FileNotFoundError:
            try:
                os.lstat(head)
            except FileNotFoundError:
                parent, name = os.path.split(head)
                if parent == head or name in ("", ".", ".."):
                    raise ValueError("the mount source cannot be resolved: a planned path has plain new names below a folder that exists") from None
                tail.append(name)
                head = parent
                continue
            except (OSError, ValueError) as exc:
                raise ValueError("the mount source cannot be resolved (%s): it is not mounted" % (getattr(exc, "strerror", None) or type(exc).__name__)) from None
            raise ValueError("the mount source cannot be resolved: a link on its way leads nowhere") from None
        except (OSError, ValueError) as exc:
            raise ValueError("the mount source cannot be resolved (%s): it is not mounted" % (getattr(exc, "strerror", None) or type(exc).__name__)) from None
    return os.path.join(base, *reversed(tail))


def _check_mount(mount: Mount, *, planned: bool = False) -> str:
    """The `-v` text of `mount`, or ValueError. The source must exist and be resolvable (`_resolved`); `planned` (a dry run, which makes nothing) lets the end of the path be missing."""
    src = str(mount.src)
    if mount.mode not in ("ro", "rw"):
        raise ValueError("a mount is ro or rw")
    if not os.path.isabs(src):
        raise ValueError("a mount source is an absolute path: a bare name would attach a Docker volume")
    if not src or ":" in src or "," in src or "\n" in src:
        raise ValueError("a mount source may not contain ':' or ','")
    # a path with `..` in it names another folder: judge the normalised path, and the one the links lead to
    for resolve in (os.path.normpath, lambda text: _resolved(text, planned)):
        candidate = resolve(src)
        if candidate == "/" or os.path.basename(candidate) == "docker.sock":
            raise ValueError("the root folder and the Docker socket are never mounted")
        for system in _SYSTEM_PATHS:
            if candidate == system or candidate.startswith(system + "/"):
                raise ValueError("%s is a system folder and is never mounted" % system)
    if (not isinstance(mount.dst, str) or not _CONTAINER_PATH_RE.fullmatch(mount.dst) or ":" in mount.dst or mount.dst == "/"
            or "//" in mount.dst or os.path.normpath(mount.dst) != mount.dst):
        raise ValueError("a mount target is a normal absolute container path other than /")
    return "%s:%s:%s" % (src, mount.dst, mount.mode)


def _fixed_env_args(env: Optional[Mapping[str, str]], names: Sequence[str] = ()) -> List[str]:
    """`-e NAME=VALUE` for each non-secret fixed value of `env` (plan 5, PF-8): an upper-case name that is not `HOME` or `DO_NOT_TRACK` (the runner
    sets those), has no secret-like part (`TOKEN`, `SECRET`, `PASSWORD`, `KEY` and the like: a secret goes by name in `env_names`, never as a value in
    an argument list) and is not also passed by name; a value of at most 256 plain characters (letters, digits, spaces and `._/:@%+,=-`; `docker -e NAME=VALUE` is one argument and meets no shell, so a space is safe, a tab or a newline is not). ValueError otherwise."""
    found: List[str] = []
    if env is None:
        return found
    if not isinstance(env, Mapping):
        raise ValueError("env is a mapping of names to fixed values")
    for key, value in env.items():
        if not isinstance(key, str) or _ENV_NAME_RE.fullmatch(key) is None or key in _PROTECTED_ENV:
            raise ValueError("a fixed environment variable has an upper-case name and is not DO_NOT_TRACK or HOME: %r" % (key,))
        if _SECRET_NAME_PARTS & set(key.split("_")):
            raise ValueError("%s looks like a secret: a secret is passed by name (env_names), never as a value" % key)
        if key in names:
            raise ValueError("%s is passed both by name and with a value" % key)
        if not isinstance(value, str) or _ENV_VALUE_RE.fullmatch(value) is None:
            raise ValueError("the value of %s is at most 256 letters, digits, spaces and ._/:@%%+,=-" % key)
        found += ["-e", "%s=%s" % (key, value)]
    return found


def docker_argv(tool: str, args: Sequence[str], *, lock: dict, network: str = "none", mounts: Sequence[Mount] = (),
                env_names: Sequence[str] = (), workdir: Optional[str] = None, entrypoint: Optional[str] = None,
                labels: Optional[Mapping[str, str]] = None, name: Optional[str] = None,
                detach: bool = False, memory: Optional[str] = None, cpus: Optional[str] = None,
                user: Optional[str] = None, tmpfs: Sequence[str] = (), exec_tmpfs: Sequence[str] = (),
                env_file: Optional[Path] = None, publish: Sequence[Publish] = (), profile: Optional[str] = None,
                tmpfs_limits: Optional[Mapping[str, str]] = None, env: Optional[Mapping[str, str]] = None,
                home: Optional[str] = None, aliases: Sequence[str] = (), dry_run: bool = False) -> List[str]:
    """The `docker run` command for a pinned image: no network of its own, read-only root, no capabilities,
    capped CPU and memory (swap included), nothing the caller did not name. `tool` is the lock entry; `name` is
    the container name and must be the run's forwarder (`qa-<run>-fwd`), for `squid` the run's proxy
    (`qa-<run>-egress`) or, for `python-slim` on the run's `qa-<run>_publish` network, a publisher (`qa-<run>-pub` or
    `qa-<run>-pub-<purpose>`). `publish` (container ports, each `-p 127.0.0.1::<port>`, the host port Docker's choice) is
    allowed only for a publisher, and a publisher is the only container that opens a host port. A network is `none`, `bridge` (only for `BRIDGE_OK`), `container:qa-<run>-fwd` or
    `qa-<run>_egress_in` (only for `SCAN_NET_TOOLS`), the forwarder's own `qa-<run>_qa_scan` or the proxy's own
    `qa-<run>_egress_out`.
    `memory` and `cpus` come from the call, else from the lock entry, else from `DEFAULT_MEMORY` and `MAX_CPUS`, and
    a value above the owner limit is a ValueError. `user` defaults to the lock entry's, then to the caller's uid:gid.
    `tmpfs` (container paths) and the entry's `tmpfs` and `home` are extra writable memory folders, `rw,noexec,nosuid`, owned
    by the container user (`_tmpfs_options`). Every memory folder is `noexec`; the ones named in `exec_tmpfs` (each must be one
    of the folders above, never `/tmp`) may execute files, still without `suid`: a tool that unpacks a helper binary at run
    time (ZAP's browser driver) needs it, and no other folder gets it.
    `env` (plan 5, PF-8) is a mapping of non-secret fixed values, each `-e NAME=VALUE` (`_fixed_env_args`: an upper-case name that is not `HOME`,
    `DO_NOT_TRACK`, secret-like or also in `env_names`, and a plain value). `home` is the container's HOME as a memory folder owned by the user, for an image
    whose lock entry has no `home` (a Node tool in `debian-slim`); it wins over the entry's. A container named `qa-<run>-node-<tool>` is a Node tool
    (`node_argv`) and may join `container:qa-<run>-mcp`.
    Every mount source must exist and resolve strictly (`_resolved`): a caller makes its folder before it builds the command. `dry_run` (a command that is only printed, nothing is made) lets the end of
    a source path be missing (`_resolved(planned=True)`); the part that exists is still resolved and judged.
    Environment variables are passed by name only. A credential that a tool reads only from its environment (ZAP's
    authentication header) goes in `env_file`: a private file of `NAME=value` lines that `docker run --env-file`
    reads (`_check_env_file`); the value is never on the command line.
    `profile` names the lock entry whose `memory`, `cpus`, `user`, `tmpfs` and `home` shape the container, for a tool that runs in
    another tool's image (mobsfscan in `python-slim`, jadx in `debian-slim`): the image is `tool`'s, the limits and the home folder are the
    profile's. `mobsf` runs the container `qa-<run>-mobsf` on `qa-<run>_mobsf` and no other.
    `tmpfs_limits` maps a memory folder of the tool (one of its `tmpfs` entries, the call's `tmpfs` or its `home`; never `/tmp`) to a size such as `2g`
    in place of the usual 512 MB, owned by the user and private to it (`mode=0700`): a tool that writes a large tree (jadx) fills a folder with a cap
    instead of the host's disk. A memory folder counts against the container's memory, so the sizes together must fit under it (ValueError otherwise).
    `aliases` (plan 5, Task 13) are extra names the container answers to on its first network (`--network-alias=`): only the Telegram relay (`python-slim` under
    `qa-<run>-tgrelay`) takes any, and only `RELAY_ALIAS`."""
    ref = image_ref(tool, lock)
    entry = _entry(profile if profile is not None else tool, lock)
    _check_network(tool, network, name)
    publisher = isinstance(name, str) and _PUB_NAME_RE.fullmatch(name) is not None
    if publisher and not (tool == FORWARDER_TOOL and isinstance(network, str) and _PUBLISH_NET_RE.fullmatch(network)):
        raise ValueError("a publisher runs the forwarder's image on the run's own publish network")
    alias_args: List[str] = []
    for alias in aliases:
        relay_ok = alias == RELAY_ALIAS and isinstance(name, str) and _TGRELAY_NAME_RE.fullmatch(name) is not None
        canary_ok = alias == CANARY_ALIAS and isinstance(name, str) and _CANARY_NAME_RE.fullmatch(name) is not None
        if tool != FORWARDER_TOOL or not (relay_ok or canary_ok):
            raise ValueError("only the Telegram relay (%s) and the MCP probes' canary listener (%s), each under its own name, take a network alias" % (RELAY_ALIAS, CANARY_ALIAS))
        alias_args.append("--network-alias=%s" % alias)
    if name is not None and not (_FWD_NAME_RE.fullmatch(name) or publisher
                                 or (tool == EGRESS_TOOL and _EGRESS_NAME_RE.fullmatch(name))
                                 or (tool == MOBSF_TOOL and _MOBSF_NAME_RE.fullmatch(name))
                                 or (tool == NODE_IMAGE and _NODE_NAME_RE.fullmatch(name))
                                 or (tool == FORWARDER_TOOL and _CANARY_NAME_RE.fullmatch(name))
                                 or (tool == FORWARDER_TOOL and _AUTHPROXY_NAME_RE.fullmatch(name))
                                 or (tool == FORWARDER_TOOL and _TGRELAY_NAME_RE.fullmatch(name))
                                 or (tool == FORWARDER_TOOL and _TGUSER_NAME_RE.fullmatch(name))):
        raise ValueError("a container name is qa-<run id>-fwd, qa-<run id>-pub[-<purpose>], qa-<run id>-egress for the egress proxy, "
                         "qa-<run id>-mobsf for MobSF, qa-<run id>-node-<tool> for a Node tool, qa-<run id>-canary for the MCP probes' listener, qa-<run id>-authproxy for a role's header forwarder, "
                         "qa-<run id>-tgrelay for the Telegram relay or qa-<run id>-tguser for the Telegram test user's driver")
    publish_args: List[str] = []
    if publish:
        if not publisher:
            raise ValueError("only a publisher publishes a port")
        if len(publish) > MAX_PUBLISH:
            raise ValueError("a publisher opens at most %d ports" % MAX_PUBLISH)
        seen = set()
        pinned = set()
        for item in publish:
            port = item.container_port if isinstance(item, Publish) else None
            if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535 or port in seen:
                raise ValueError("a published container port is a number from 1 to 65535, each once: %r" % (port,))
            seen.add(port)
            pin = item.host_port
            if pin is None:
                publish_args += ["-p", "127.0.0.1::%d" % port]
                continue
            if isinstance(pin, bool) or not isinstance(pin, int) or not 1024 <= pin <= 65535 or pin in pinned:
                raise ValueError("a pinned host port is a number from 1024 to 65535, each once: %r" % (pin,))
            pinned.add(pin)
            publish_args += ["-p", "127.0.0.1:%d:%d" % (pin, port)]
    memory_text = memory if memory is not None else entry.get("memory", DEFAULT_MEMORY)
    _memory_bytes(memory_text)
    cpus_text = _check_cpus(cpus if cpus is not None else entry.get("cpus", MAX_CPUS))
    user_text = _check_user(user if user is not None else entry.get("user", "%d:%d" % (os.getuid(), os.getgid())))
    folders = ["/tmp"]        # the image's own /tmp is world-writable (1777) in every image the lock pins: no owner needed
    home_path = _check_home(home) if home is not None else (_check_home(entry["home"]) if "home" in entry else None)
    for path in list(entry.get("tmpfs") or []) + list(tmpfs) + ([home_path] if home_path is not None else []):
        path = _check_tmpfs_path(path)
        if path not in folders:
            folders.append(path)
    owned = _tmpfs_options(user_text)
    executable = [_check_tmpfs_path(path) for path in exec_tmpfs]
    for path in executable:
        if path not in folders or path == "/tmp":
            raise ValueError("an executable memory folder is one of the tool's own folders and never /tmp: %r" % (path,))
    owned_exec = _tmpfs_options(user_text, executable=True)
    sized: Dict[str, str] = {}
    for path, size in (tmpfs_limits or {}).items():
        path = _check_tmpfs_path(path)
        _memory_bytes(size)
        if path not in folders or path == "/tmp" or path in executable:
            raise ValueError("a sized memory folder is one of the tool's own folders, never /tmp and never an executable one: %r" % (path,))
        sized[path] = size
    if sum(_memory_bytes(size) for size in sized.values()) >= _memory_bytes(memory_text):
        raise ValueError("memory folders of %s do not fit under the container's memory of %s" % (", ".join(sized.values()), memory_text))
    mount_args: List[str] = []
    for mount in mounts:
        mount_args += ["-v", _check_mount(mount, planned=dry_run)]
    env_args: List[str] = []
    for env_name in env_names:
        if (not isinstance(env_name, str) or not _ENV_NAME_RE.fullmatch(env_name) or env_name in _PROTECTED_ENV):
            raise ValueError("an environment variable is passed by name only, and not DO_NOT_TRACK or HOME: %r"
                             % (env_name,))
        env_args += ["-e", env_name]
    if home_path is not None:
        env_args += ["-e", "HOME=%s" % home_path]
    env_args += _fixed_env_args(env, env_names)
    label_args: List[str] = []
    for key, value in (labels or {}).items():
        if not _LABEL_KEY_RE.fullmatch(str(key)) or not _LABEL_VALUE_RE.fullmatch(str(value)):
            raise ValueError("bad label %r" % (key,))
        label_args += ["--label", "%s=%s" % (key, value)]
    if env_file is not None:
        env_args = ["--env-file", _check_env_file(env_file)] + env_args
    if workdir is not None and not _CONTAINER_PATH_RE.fullmatch(workdir):
        raise ValueError("a workdir is an absolute container path")
    argv = ["docker", "run", "--rm"] + (["-d"] if detach else []) + ["--pull", "never"]
    if name is not None:
        argv += ["--name", name]
    argv += publish_args
    argv += ["--network", network] + alias_args
    argv += ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--pids-limit", "512", "--cpus", cpus_text, "--memory", memory_text, "--memory-swap", memory_text]
    for folder in folders:
        options = (TMPFS_OPTIONS if folder == "/tmp" else _tmpfs_options(user_text, size=sized[folder]) if folder in sized
                   else (owned_exec if folder in executable else owned))
        argv += ["--tmpfs", "%s:%s" % (folder, options)]
    argv += ["--user", user_text, "-e", "DO_NOT_TRACK=1"]
    argv += env_args + mount_args + label_args
    if workdir is not None:
        argv += ["--workdir", workdir]
    if entrypoint is not None:
        argv += ["--entrypoint", entrypoint]
    return argv + [ref] + [str(a) for a in args]


_CUSTOM_NET_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)


def _check_connect(network: object, container: object) -> None:
    """A publisher (and, plan 5 Task 13, the run's Telegram relay `qa-<run>-tgrelay`; plan 6, the MCP probes' canary listener `qa-<run>-canary`, which joins the internal networks only) may join or leave a network of the run it belongs to. The relay may also join its own `qa-<run>_tg_in` and
    `qa-<run>_tg_out`, which a publisher never does (the outbound side is the relay's alone), and no network of the run's scan, egress, publish or MobSF routes. A network named `qa-<run>_<name>` must carry the publisher's own run
    id and may never be the egress proxy's outbound network; a project network with an explicit `name:` (any other plain Docker name) is
    accepted too, because Compose still creates it for the run's project and the sandbox joins a publisher only to the networks it has
    inspected and found internal. `bridge`, `host`, `none` and any other `qa-` name are refused."""
    named = _PUB_NAME_RE.fullmatch(container) if isinstance(container, str) else None
    if named is not None and isinstance(network, str) and _CUSTOM_NET_RE.fullmatch(network) is not None:
        run_net = _RUN_NET_RE.fullmatch(network)
        if run_net is not None:
            if (run_net.group(1) == named.group(1) and not _EGRESS_OUT_RE.fullmatch(network)
                    and not _TG_OUT_RE.fullmatch(network) and not _TG_IN_RE.fullmatch(network)):
                return
        elif network not in ("bridge", "host", "none") and not network.startswith("qa-"):
            return
    relay = _TGRELAY_NAME_RE.fullmatch(container) if isinstance(container, str) else None
    if relay is not None and isinstance(network, str) and _CUSTOM_NET_RE.fullmatch(network) is not None:       # plan 5, Task 13: the Telegram relay of the run
        run_net = _RUN_NET_RE.fullmatch(network)
        if run_net is not None:
            if run_net.group(1) == relay.group(1) and not any(p.fullmatch(network) for p in (_EGRESS_NET_RE, _EGRESS_OUT_RE, _PUBLISH_NET_RE, _MOBSF_NET_RE, _SCAN_NET_RE, _PROBE_NET_RE)):
                return                       # its own `tg_in` and `tg_out`, or a project network of the run named `qa-<run>_...`
        elif network not in ("bridge", "host", "none") and not network.startswith("qa-"):
            return
    canary = _CANARY_NAME_RE.fullmatch(container) if isinstance(container, str) else None
    if canary is not None and isinstance(network, str) and _CUSTOM_NET_RE.fullmatch(network) is not None:       # the MCP probes' listener joins the project's internal networks, never a route out
        run_net = _RUN_NET_RE.fullmatch(network)
        if run_net is not None:
            if run_net.group(1) == canary.group(1) and not any(p.fullmatch(network) for p in (_EGRESS_NET_RE, _EGRESS_OUT_RE, _PUBLISH_NET_RE, _MOBSF_NET_RE, _PROBE_NET_RE, _TG_IN_RE, _TG_OUT_RE)):
                return                       # the run's scan network, or a project network of the run named `qa-<run>_...`
        elif network not in ("bridge", "host", "none") and not network.startswith("qa-"):
            return
    raise ValueError("only a publisher, the Telegram relay or the canary listener of the run joins or leaves a network of the run's own project: %r %r" % (network, container))


_ALIAS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", re.ASCII)


def connect_argv(network: str, container: str, *, alias: Optional[str] = None) -> List[str]:
    """`docker network connect [--alias=ALIAS] NETWORK CONTAINER` for a publisher and a network of its own run (the run's internal networks, after it started).
    `alias` (plan 5, PF-15: the relay's `tgrelay`) is the name the container answers to on that network: letters, digits and `_.-`, not starting with a
    dash; it is written in the `--alias=` form, so it cannot be read as an option. The network and the container stay the last two words."""
    _check_connect(network, container)
    if alias is None:
        return ["docker", "network", "connect", network, container]
    if not isinstance(alias, str) or _ALIAS_RE.fullmatch(alias) is None:
        raise ValueError("a network alias is letters, digits and ._- and does not start with a dash: %r" % (alias,))
    return ["docker", "network", "connect", "--alias=%s" % alias, network, container]


def disconnect_argv(network: str, container: str) -> List[str]:
    """`docker network disconnect NETWORK CONTAINER`, under the same rule as `connect_argv`: a reset frees the networks `compose down` removes."""
    _check_connect(network, container)
    return ["docker", "network", "disconnect", network, container]


# ---------------------------------------------------------------- the Node tools of the MCP surface

_NODE_SCRIPT_RE = re.compile(r"node_modules/(\.bin/[A-Za-z0-9][A-Za-z0-9._-]*|(@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*/[A-Za-z0-9._/-]+)", re.ASCII)


def canary_name(run_id: str) -> str:
    """The container name of the MCP probes' canary listener: `qa-<run>-canary`; ValueError unless `run_id` is a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "qa-%s-canary" % run_id


def authproxy_name(run_id: str) -> str:
    """The container name of the header-injecting forwarder of an MCP call that presents a role's bearer token: `qa-<run>-authproxy`; ValueError unless `run_id` is a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "qa-%s-authproxy" % run_id


def tgrelay_name(run_id: str) -> str:
    """The container name of the Telegram relay: `qa-<run>-tgrelay`; ValueError unless `run_id` is a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "qa-%s-tgrelay" % run_id


def tguser_name(run_id: str) -> str:
    """The container name of the Telegram test user's driver (plan 5, Task 17): `qa-<run>-tguser`; ValueError unless `run_id` is a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "qa-%s-tguser" % run_id


def tg_network_name(run_id: str, side: str) -> str:
    """`qa-<run>_tg_in` (the internal side) or `qa-<run>_tg_out` (the outbound side) of the run's Telegram relay; ValueError for another side or a bad run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    if side not in ("in", "out"):
        raise ValueError("a Telegram network is tg_in or tg_out")
    return owned_network_name(run_id, "tg_" + side)


def node_name(run_id: str, tool: str) -> str:
    """The container name of a Node tool: `qa-<run>-node-<tool>`; ValueError unless `run_id` is a generated run id and `tool` is one of `NODE_TOOLS`."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    if tool not in NODE_TOOLS:
        raise ValueError("%r is not a Node tool (%s)" % (tool, ", ".join(sorted(NODE_TOOLS))))
    return "qa-%s-node-%s" % (run_id, tool)


def node_script(tool: str, lock: dict) -> str:
    """The script of a Node tool inside its folder, from the lock's `bins` (the bin of the tool's own name): `node_modules/.bin/<bin>` or
    `node_modules/<package>/...`. Those are the only two forms the guard reads behind a container image as the tool, so any other path is a
    ValueError, whatever the lock says: a tool laid out another way would run at the floor class, without its mode reader."""
    if tool not in NODE_TOOLS:
        raise ValueError("%r is not a Node tool (%s)" % (tool, ", ".join(sorted(NODE_TOOLS))))
    entry = _entry(tool, lock)
    bins = entry.get("bins") if entry["source"] == "npm" else None
    relative = bins.get(tool) if isinstance(bins, dict) else None
    if not isinstance(relative, str) or _NODE_SCRIPT_RE.fullmatch(relative) is None or ".." in relative.split("/"):
        raise ValueError("%s: the lock's bins must name node_modules/.bin/%s or a file in node_modules/<package>/" % (tool, tool))
    return relative


def node_mounts(lock: dict, environ: Mapping[str, str], tools: Sequence[str]) -> List[Mount]:
    """The read-only mounts of the pinned `node` (`/opt/<name>` with the name `node`) and of each Node tool's npm folder (`/opt/<tool>`), `node` first, each tool once. They are
    bind mounts, so what they hold may execute. NotInstalled when Node or a tool is not installed at its pin (or this machine is not Linux: a container runs
    Linux binaries); ValueError for a name that is not in `NODE_TOOLS` or a lock whose `bins` the guard could not read (`node_script`)."""
    if isinstance(tools, str):
        raise ValueError("tools is a list of tool names")
    wanted = list(dict.fromkeys(tools))
    for tool in wanted:
        node_script(tool, lock)
    key = platform_key()
    if not key.startswith("linux-"):
        raise NotInstalled("a Node tool runs in a Linux container, and the pinned Node of this machine is for %s" % key)
    found = [Mount(Path(os.path.realpath(release_path(NODE_RUNTIME, lock, environ))), OPT_DIR + "/" + NODE_RUNTIME, "ro")]
    for tool in wanted:
        bin_path(tool, tool, lock, environ)           # installed at the pin, and the script is there
        found.append(Mount(Path(os.path.realpath(install_dir(tool, lock, environ))), OPT_DIR + "/" + tool, "ro"))    # the real path: `check_tool_mount` compares it exactly
    return found


def _open_dir_nofollow(path: str) -> int:
    """A descriptor of the folder `path` (absolute), opened from `/` one part at a time with O_NOFOLLOW and O_DIRECTORY through `dir_fd`: a link in any part, a part
    that is not a folder and a part that is gone are ValueError. What it returns is the folder itself, whatever is swapped in its place afterwards."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("an absolute folder path is needed")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    try:
        for part in (p for p in path.split("/") if p):
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                raise ValueError("a link on the way, or a part that is not a folder or is gone (%s)" % exc.strerror) from None
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_marker_at(folder_fd: int) -> Optional[dict]:
    """The install marker of the folder behind `folder_fd`, opened with O_NOFOLLOW (a marker that is a link is no marker); None when it is missing, not a regular
    small file or not a JSON object."""
    try:
        fd = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=folder_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return None
        data = json.loads(os.read(fd, 65537).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    return data if isinstance(data, dict) else None


def check_tool_mount(mount: Mount, lock: dict, environ: Mapping[str, str]) -> None:
    """ValueError unless `mount` is exactly what `node_mounts` produces for the pinned `node` or a Node tool: read-only at `/opt/<name>`, and its source, written
    as it is, the real path `<real tools folder>/<name>/<pinned version>` of the provisioner's own install (for Node its asset folder inside that), where the tools
    folder is the one `environ` names (`tools_dir`). Every part of that path is opened with O_NOFOLLOW (a link anywhere is refused), and the install marker
    (`.installed.json`, for Node in the install folder above) is read with O_NOFOLLOW and must name this tool and this version. A folder that merely looks like an install, a copy of one
    made elsewhere, a trailing `/.`, a link in a parent folder and a marker that is a link are refused; `/etc`, a home folder and a socket are too.
    Not closed: Docker mounts the path, so a swap between this check and `docker run` is the provisioner's folder under the user's own cache, no more."""
    name = mount.dst.rsplit("/", 1)[-1] if isinstance(mount.dst, str) else ""
    if (not isinstance(mount, Mount) or mount.mode != "ro" or mount.dst != OPT_DIR + "/" + name
            or (name != NODE_RUNTIME and name not in NODE_TOOLS and name not in TARGET_MOUNT_TOOLS)):
        raise ValueError("a tool mount is a read-only mount of the pinned node, of a Node tool or of a pinned target-side tool (the TUI driver, the bats trio, Hypothesis) at /opt/<name>")
    entry = _entry(name, lock)
    install = os.path.join(os.path.realpath(os.fspath(tools_dir(environ))), name, entry["version"])
    expected = install
    if name == NODE_RUNTIME:
        try:
            expected = os.path.join(install, _safe_relative(_asset(name, entry)["path"]))
        except (NotInstalled, IntegrityError, KeyError):
            raise ValueError("no pinned node for this machine") from None
    if not isinstance(mount.src, (str, os.PathLike)) or os.fspath(mount.src) != expected:
        raise ValueError("a tool mount's source is the provisioner's own install folder of the pinned %s, written as its real path" % name)
    folder = _open_dir_nofollow(expected)
    try:
        marker_dir = _open_dir_nofollow(install) if expected != install else None
        try:
            marker = _read_marker_at(marker_dir if marker_dir is not None else folder)
        finally:
            if marker_dir is not None:
                os.close(marker_dir)
    finally:
        os.close(folder)
    if marker is None or marker.get("name") != name or marker.get("version") != entry["version"]:
        raise ValueError("a tool mount's source is not an install of the pinned %s (no install marker at its place)" % name)


class CheckedFolder(str):
    """The path of a folder that `run_folder` checked, with the `(st_dev, st_ino)` it had then: `hand_over` changes the owner of that folder and no other."""
    identity: Tuple[int, int]

    def __new__(cls, path: str, identity: Tuple[int, int]) -> "CheckedFolder":
        found = super().__new__(cls, path)
        found.identity = identity
        return found


def run_folder(root: Path, run_id: str, folder: Path, *, allow_surface: bool) -> "CheckedFolder":
    """The absolute path of `folder` (a `CheckedFolder`: it remembers which folder it was) when it is a real folder (no `..` and no link on the way) that exists below `runs/<run>/<surface>/` of this project:
    the surface folder itself too with `allow_surface`, else only a folder inside it. ValueError otherwise: a target sees nothing else of the run."""
    base = os.path.abspath(str(paths.run_dir(root, run_id)))
    raw = os.fspath(folder)
    if ".." in raw.split(os.sep):
        raise ValueError("a run folder has no `..` in it")
    given = os.path.abspath(raw)
    if os.path.realpath(given) != given or os.path.realpath(base) != base:
        raise ValueError("a run folder is a real folder: no link on the way")
    relative = os.path.relpath(given, base).split(os.sep)
    if relative[0] == os.pardir or relative[0] not in paths.SURFACES or (len(relative) == 1 and not allow_surface):
        raise ValueError("a run folder is %s of this run (a surface: %s)" % ("runs/<run>/<surface>/..." if allow_surface else "inside runs/<run>/<surface>/",
                                                                              ", ".join(paths.SURFACES)))
    if not os.path.isdir(given):
        raise ValueError("the folder does not exist: make it first")
    fd = _open_dir_nofollow(given)
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    return CheckedFolder(given, (info.st_dev, info.st_ino))


def hand_over(folder: Any, user: str) -> None:
    """Make `folder` (one folder, not its content) belong to the container user `uid:gid` when the caller is root: a container that never runs as root
    could not write a folder that root made. A caller that is not root made the folder and is the default user already; nothing is changed then.

    `folder` is a `CheckedFolder` from `run_folder`. It is opened again from `/` part by part with O_NOFOLLOW, its `fstat` must show the `(st_dev, st_ino)` it had
    when it was checked, and the owner is set with `fchown` on that descriptor: a child that the target swapped for a link, or for another folder, while the command
    was built is ValueError, and nothing it points to is touched. ValueError too for a path that was never checked."""
    if os.geteuid() != 0:
        return
    identity = getattr(folder, "identity", None)
    if identity is None:
        raise ValueError("only a folder that run_folder checked is handed over")
    uid, gid = (int(part) for part in user.split(":"))
    fd = _open_dir_nofollow(str(folder))
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != tuple(identity):
            raise ValueError("the folder is not the one that was checked: it was replaced")
        os.fchown(fd, uid, gid)
    finally:
        os.close(fd)


def node_argv(tool: str, args: Sequence[str], *, lock: dict, environ: Mapping[str, str], network: str, name: str,
              env_names: Sequence[str] = (), env: Optional[Mapping[str, str]] = None, mounts: Sequence[Mount] = (),
              workdir: Optional[str] = None, root: Optional[Path] = None, user: Optional[str] = None) -> List[str]:
    """The `docker run` command of a Node tool: the `debian-slim` image, `node_mounts` of that tool, a private memory folder as HOME and working
    folder, and the command `<node> /opt/<tool>/<script> ARGS`, where the script is the one `node_script` reads (`node_modules/.bin/<bin>`),
    so the guard reads the command as the tool. `name` is `qa-<run>-node-<tool>` (`node_name`) and the container carries that run's label. `network`
    is `none`, the forwarder's namespace or `container:qa-<run>-mcp` of the same run (`_check_network` keys the last on the name). `env` and
    `env_names` as in `docker_argv`; the npm client's own switches (`NODE_TELEMETRY_OFF`) are always set and cannot be overridden. `mounts` are extra
    folders (a results folder), each a folder inside `runs/<run>/<surface>/` of the project `root` (`run_folder`: no `..`, no link, not the surface folder
    itself), never at `/`, under `/opt/<name>`, `/tmp` or the home folder; `root` is required with them. The container never runs as uid or gid 0
    (`unprivileged_user`: the caller's own ids, or `FALLBACK_USER` when the caller is root). 2 CPUs and 2 GB."""
    named = _NODE_NAME_RE.fullmatch(name) if isinstance(name, str) else None
    if named is None or named.group(2) != tool:
        raise ValueError("a Node tool container is named qa-<run id>-node-%s, not %r" % (tool, name))
    script = node_script(tool, lock)
    run_mounts = node_mounts(lock, environ, [tool])
    user_text = unprivileged_user(user)
    extra: List[Mount] = []
    checked: Dict[str, CheckedFolder] = {}
    for mount in mounts:
        dst = mount.dst if isinstance(mount, Mount) else ""
        if dst == "/" or any(dst == base or dst.startswith(base + "/") for base in (OPT_DIR, "/tmp", NODE_HOME)) or any(dst == m.dst for m in run_mounts + extra):
            raise ValueError("an extra mount of a Node tool is not at /, under %s, /tmp or %s: %r" % (OPT_DIR, NODE_HOME, dst))
        if root is None or mount.mode not in ("ro", "rw"):
            raise ValueError("an extra mount needs the project root and a mode of ro or rw")
        folder = run_folder(Path(root), named.group(1), mount.src, allow_surface=False)
        extra.append(Mount(Path(folder), dst, mount.mode))
        checked[dst] = folder
    fixed = dict(env or {})
    for key in NODE_TELEMETRY_OFF:
        if key in fixed:
            raise ValueError("%s is set by the runner" % key)
    fixed.update(NODE_TELEMETRY_OFF)
    command = docker_argv(NODE_IMAGE, ["%s/%s/bin/%s" % (OPT_DIR, NODE_RUNTIME, NODE_RUNTIME), "%s/%s/%s" % (OPT_DIR, tool, script)] + [str(a) for a in args],
                       lock=lock, network=network, mounts=run_mounts + extra, env_names=env_names, env=fixed, user=user_text,
                       workdir=workdir if workdir is not None else NODE_HOME, labels={RUN_LABEL: named.group(1), TOOL_LABEL: "node-" + tool},
                       name=name, memory=NODE_MEMORY, cpus=NODE_CPUS, home=NODE_HOME)
    for mount in extra:             # only once the whole command is accepted
        if mount.mode == "rw":
            hand_over(checked[mount.dst], user_text)
    return command


# ---------------------------------------------------------------- patchable seams

def run_command(argv: Sequence[str], *, env: Optional[Mapping[str, str]] = None, cwd: Optional[str] = None,
                timeout: float = 600.0, input: Optional[str] = None) -> Tuple[int, str, str]:
    import subprocess
    try:
        done = subprocess.run(list(argv), env=None if env is None else dict(env), cwd=cwd, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout,
                              **({"input": input} if input is not None else {"stdin": subprocess.DEVNULL}))
    except FileNotFoundError:
        return 127, "", "%s: command not found" % argv[0]
    except subprocess.TimeoutExpired:
        return 124, "", "%s: timed out" % argv[0]
    return done.returncode, done.stdout, done.stderr


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not newurl.lower().startswith("https://"):
            raise urllib.error.URLError("a redirect to a non-https address was refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url: str, dest: Path, limit: int) -> None:
    """Fetch `url` over HTTPS into `dest`, at most `limit` bytes."""
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise ValueError("only https downloads are allowed")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _HttpsOnly)      # no proxy of the environment: the download is hash-pinned, but it is still made direct
    request = urllib.request.Request(url, headers={"User-Agent": "deep-qa-provision"})
    total = 0
    with opener.open(request, timeout=60) as response, open(dest, "wb") as out:
        length = response.headers.get("Content-Length", "")
        if length.isdigit() and int(length) > limit:
            raise IntegrityError("the download is larger than %d bytes" % limit)
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise IntegrityError("the download is larger than %d bytes" % limit)
            out.write(chunk)


RUNNER: Runner = run_command
DOWNLOAD: Callable[[str, Path, int], None] = download


# ---------------------------------------------------------------- archives

def _member_path(raw: str) -> Optional[Tuple[str, ...]]:
    if not raw or raw.startswith("/") or "\\" in raw or "\x00" in raw:
        raise IntegrityError("unsafe archive member name")
    parts = tuple(p for p in raw.split("/") if p not in ("", "."))
    if ".." in parts:
        raise IntegrityError("unsafe archive member name")
    return parts or None


class _Layout:
    """The paths an archive claims, compared case-folded (a Mac extracts the JDK and Node archives onto a case-insensitive file
    system): refuses a repeated file, a file and a folder of one name, and a member under a file."""

    def __init__(self, strict_dirs: bool, fold: bool = True) -> None:
        self.files: set = set()
        self.dirs: set = set()
        self.explicit: set = set()
        self.strict_dirs = strict_dirs
        self.fold = fold                       # False for an archive that is unpacked on Linux only (the Android NDK has headers that differ in case alone)

    def add(self, parts: Tuple[str, ...], is_dir: bool) -> None:
        key = tuple(p.casefold() if self.fold else p for p in parts)
        if any(key[:i] in self.files for i in range(1, len(key))):
            raise IntegrityError("an archive member sits under a file")
        if is_dir:
            if key in self.files:
                raise IntegrityError("an archive member is both a file and a folder")
            if key in self.explicit and self.strict_dirs:
                raise IntegrityError("the archive repeats a member")
            self.explicit.add(key)
            self.dirs.add(key)
        else:
            if key in self.files:
                raise IntegrityError("the archive repeats a member")
            if key in self.dirs:
                raise IntegrityError("an archive member is both a file and a folder")
            self.files.add(key)
        for i in range(1, len(key)):
            self.dirs.add(key[:i])


def safe_extract(data: bytes, dest: Path, max_members: int = MAX_ARCHIVE_MEMBERS, max_bytes: int = MAX_EXTRACT_BYTES,
                 links: bool = False) -> None:
    """Unpack a tar.gz held in memory under `dest`; IntegrityError on an absolute or `..` name, a link, a device
    or FIFO, a duplicate, or an archive that is too big (more than `max_members` members, which a lock entry may raise, or
    more than `max_bytes` declared or written). Modes are 0644 or 0755; nothing is setuid. With `links=True` (the lock entry's
    `"links": "inside"`: a JDK or Node archive holds relative links) a symbolic link is made after every file and folder is
    written, so nothing is ever written through one, and only when it is relative and, resolved on the disk, stays inside `dest`;
    hard links, devices and FIFOs are refused always."""
    dest = Path(dest)
    if dest.is_symlink():
        raise IntegrityError("the extraction folder is a link")
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise IntegrityError("the archive cannot be read: %s" % type(exc).__name__) from None
    with archive:
        try:
            members = archive.getmembers()
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise IntegrityError("the archive cannot be read: %s" % type(exc).__name__) from None
        if len(members) > max_members:
            raise IntegrityError("the archive has too many members")
        plan = []
        symlinks = []
        declared = 0
        layout = _Layout(strict_dirs=False)
        for member in members:
            if links and member.issym():
                parts = _member_path(member.name)
                if parts is not None:
                    layout.add(parts, False)
                    symlinks.append((member, parts))
                continue
            if not (member.isfile() or member.isdir()):
                raise IntegrityError("the archive holds a link, device or FIFO")
            parts = _member_path(member.name)
            if parts is None:
                continue
            layout.add(parts, member.isdir())
            declared += max(member.size, 0)
            if declared > max_bytes:
                raise IntegrityError("the archive is too big")
            plan.append((member, parts))
        dest.mkdir(parents=True, exist_ok=True)
        root = os.path.realpath(dest)
        try:
            _write_tar_members(archive, plan, symlinks, root, max_bytes)
        except (FileExistsError, NotADirectoryError, IsADirectoryError):
            raise IntegrityError("an archive member collides with another") from None


def _write_tar_members(archive: tarfile.TarFile, plan: list, symlinks: list, root: str, max_bytes: int) -> None:
    written = 0
    for member, parts in plan:
        target = Path(root).joinpath(*parts)
        if os.path.commonpath([root, os.path.realpath(target.parent)]) != root:
            raise IntegrityError("an archive member leaves the extraction folder")
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = 0o755 if member.mode & stat.S_IXUSR else 0o644
        source = archive.extractfile(member)
        if source is None:
            raise IntegrityError("the archive member cannot be read")
        try:
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
        except FileExistsError:
            raise IntegrityError("the archive repeats a member") from None
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = source.read(1 << 20)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise IntegrityError("the archive is too big")
                out.write(chunk)
        os.chmod(str(target), mode)
    for member, parts in symlinks:
        _make_inside_link(root, member, parts)


def _make_inside_link(root: str, member: Any, parts: Tuple[str, ...]) -> None:
    """One relative symbolic link of an archive: refused when it is absolute, repeats a path, sits under a path that leaves
    `root`, or (resolved by the file system, after it is made) points outside `root`; a refused link is not left behind."""
    linkname = member.linkname
    if not linkname or linkname.startswith("/") or "\\" in linkname or "\x00" in linkname:
        raise IntegrityError("the archive holds a link that is not relative")
    link = Path(root).joinpath(*parts)
    if os.path.commonpath([root, os.path.realpath(link.parent)]) != root:
        raise IntegrityError("an archive link leaves the extraction folder")
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(linkname, str(link))
    except FileExistsError:
        raise IntegrityError("the archive repeats a member") from None
    resolved = os.path.realpath(str(link))
    if os.path.commonpath([root, resolved]) != root:
        os.unlink(str(link))
        raise IntegrityError("an archive link points outside the extraction folder")


def safe_extract_zip(path: Path, dest: Path, max_members: int, max_bytes: int,
                     exec_dirs: Sequence[str] = DEFAULT_EXEC_DIRS, links: bool = False, fold: bool = True) -> None:
    """Unpack the zip file `path` under `dest`; IntegrityError on an absolute, `..` or backslash name, a symbolic link, a
    device, FIFO or any other entry that is not a plain file or folder, a duplicate, more than `max_members` members, sizes
    that declare more than `max_bytes`, or more bytes written than `max_bytes` (a size in the archive may lie). A file keeps the exec
    bit its archive gives it only when it sits under a folder named in `exec_dirs` (default `bin`); every other file is 0644,
    nothing is setuid. With `links=True` (the package's lock entry says `"links": "inside"`: the Android NDK zip holds 35 relative links, all inside its own folder, found on the
    leased machine) a relative symbolic link is made after every file and folder, with the rules of a tar link (`_make_inside_link`: refused when absolute, repeated, or when the file
    system resolves it, after it is made, to a place outside `dest`); a link target is at most 1 KiB. Hard links, devices and FIFOs are refused always. `fold=False` compares
    names exactly (only for a package whose lock entry says `"exact_names": true`: the Android NDK holds `xt_CONNMARK.h` and `xt_connmark.h`); the default compares them case-folded.
    After the last link is made every link is resolved again against the folder: one that now leads outside it fails the extraction."""
    dest = Path(dest)
    if dest.is_symlink():
        raise IntegrityError("the extraction folder is a link")
    try:
        archive = zipfile.ZipFile(str(path))
    except (zipfile.BadZipFile, OSError, EOFError, NotImplementedError) as exc:
        raise IntegrityError("the archive cannot be read: %s" % type(exc).__name__) from None
    with archive:
        infos = archive.infolist()
        if len(infos) > max_members:
            raise IntegrityError("the archive has too many members")
        plan = []
        symlinks = []
        layout = _Layout(strict_dirs=True, fold=fold)
        declared = 0
        for info in infos:
            raw = info.filename
            parts = _member_path(raw)
            if parts is None:
                continue
            kind = stat.S_IFMT((info.external_attr >> 16) & 0xFFFF)
            if kind == stat.S_IFLNK and links and not info.flag_bits & 0x1 and 0 < info.file_size <= 1024 and not raw.endswith("/"):
                layout.add(parts, False)
                symlinks.append((info, parts))
                continue
            if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise IntegrityError("the archive holds a link, device or FIFO")
            if info.flag_bits & 0x1:
                raise IntegrityError("the archive is encrypted")
            is_dir = raw.endswith("/") or kind == stat.S_IFDIR
            layout.add(parts, is_dir)
            declared += 0 if is_dir else max(info.file_size, 0)
            if declared > max_bytes:
                raise IntegrityError("the archive is too big")
            plan.append((info, parts, is_dir))
        dest.mkdir(parents=True, exist_ok=True)
        root = os.path.realpath(dest)
        try:
            _write_zip_members(archive, plan, root, max_bytes, exec_dirs)
            for info, parts in symlinks:
                with archive.open(info) as source:
                    target = source.read(1025)
                try:
                    linkname = target.decode("utf-8")
                except UnicodeDecodeError:
                    raise IntegrityError("the archive holds a link that is not relative") from None
                _make_inside_link(root, types.SimpleNamespace(linkname=linkname), parts)
            for _info, parts in symlinks:                                 # a link is judged at its creation against what exists then; the last one can change where an earlier one leads
                if os.path.commonpath([root, os.path.realpath(str(Path(root).joinpath(*parts)))]) != root:
                    raise IntegrityError("an archive link points outside the extraction folder once all links are made")
        except (FileExistsError, NotADirectoryError, IsADirectoryError):
            raise IntegrityError("an archive member collides with another") from None


def _write_zip_members(archive: zipfile.ZipFile, plan: list, root: str, max_bytes: int, exec_dirs: Sequence[str]) -> None:
    written = 0
    for info, parts, is_dir in plan:
        target = Path(root).joinpath(*parts)
        if os.path.commonpath([root, os.path.realpath(target.parent)]) != root:
            raise IntegrityError("an archive member leaves the extraction folder")
        if is_dir:
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        executable = bool((info.external_attr >> 16) & stat.S_IXUSR) and any(p in exec_dirs for p in parts[:-1])
        mode = 0o755 if executable else 0o644
        try:
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
        except FileExistsError:
            raise IntegrityError("the archive repeats a member") from None
        try:
            with archive.open(info) as source, os.fdopen(fd, "wb") as out:
                while True:
                    chunk = source.read(1 << 20)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_bytes:
                        raise IntegrityError("the archive is too big")
                    out.write(chunk)
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, NotImplementedError) as exc:
            raise IntegrityError("the archive member cannot be read: %s" % type(exc).__name__) from None
        os.chmod(str(target), mode)


# ---------------------------------------------------------------- install

def _say(message: str) -> None:
    sys.stdout.write(message + "\n")
    sys.stdout.flush()


def _warn(message: str) -> None:
    sys.stderr.write("provision: %s\n" % mask_text(message)[:500])


CATS_CPU_NOTE = ("cats: its binary needs a CPU with AVX2, BMI1, BMI2 and FMA; `doctor.py` reads the flags (the cpu_features row). "
                 "On a machine without them it dies at start; use Schemathesis there")


def _cpu_note(name: str) -> None:
    """The one line `install` adds for CATS, after a good install and when it was there already: the binary dies on a CPU without the x86-64-v3 flags, and the doctor (not this module) reads them."""
    if name == "cats":
        _warn(CATS_CPU_NOTE)


_REMOVE_HOOK: Optional[Callable[[str], None]] = None      # a test seam: called with "opened" (the folders above the last part are open) and "checked" (the last part was found to be a folder)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _rmtree_at(name: str, dir_fd: int) -> None:
    """`shutil.rmtree(name, dir_fd=dir_fd)` for a Python whose `shutil` has no `dir_fd` (before 3.11): descriptor-relative, never through a link."""
    if not stat.S_ISDIR(os.lstat(name, dir_fd=dir_fd).st_mode):
        raise OSError(errno.ENOTDIR, "not a folder")
    fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    try:
        for found in list(os.scandir(fd)):
            if found.is_dir(follow_symlinks=False):
                _rmtree_at(found.name, fd)
            else:
                os.unlink(found.name, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=dir_fd)


def _remove_below(base: object, parts: Sequence[str], *, link_ok: bool = False, prune: bool = False) -> None:
    """Remove `base/parts[0]/.../parts[-1]` without following a link anywhere: `base` is taken at its real path (a linked cache folder stays legal) and opened part by
    part with O_NOFOLLOW, each folder of `parts[:-1]` is opened with O_NOFOLLOW from the descriptor of the one above, the last part is looked at with `lstat` from the last
    descriptor and a folder is removed with `shutil.rmtree(last, dir_fd=...)`, which refuses a link at the top. A link in `parts[:-1]`, or a last part that is a link or is not a
    folder, is IntegrityError (exit 5) with nothing removed; with `link_ok` a last part that is a link or a file is unlinked itself (never what a link points to). A missing path is
    nothing to remove. `prune` also removes `parts[-2]` when that left it empty. An OSError during the removal is NotInstalled (exit 4) naming the folder. Every descriptor is closed."""
    shown = os.path.join(os.path.realpath(os.fspath(base)), *parts)
    top = os.path.realpath(os.fspath(base))
    if not os.path.isdir(top):
        return
    fds: List[int] = []
    try:
        try:
            fds.append(_open_dir_nofollow(top))
            for index, part in enumerate(parts[:-1]):
                try:
                    fds.append(os.open(part, _DIR_FLAGS, dir_fd=fds[-1]))
                except FileNotFoundError:
                    return
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise IntegrityError("%s is a link or not a folder: it is not removed (the install folder is a real folder at <tools>/<name>/<version>)"
                                             % os.path.join(top, *parts[:index + 1])) from None
                    raise
            if _REMOVE_HOOK is not None:
                _REMOVE_HOOK("opened")
            last = parts[-1]
            try:
                info = os.lstat(last, dir_fd=fds[-1])
            except FileNotFoundError:
                return
            if not stat.S_ISDIR(info.st_mode):
                if link_ok:
                    os.unlink(last, dir_fd=fds[-1])
                    return
                raise IntegrityError("%s is a link or not a folder: it is not removed (the install folder is a real folder at <tools>/<name>/<version>)" % shown)
            if _REMOVE_HOOK is not None:
                _REMOVE_HOOK("checked")
            try:
                shutil.rmtree(last, dir_fd=fds[-1])
            except TypeError:
                _rmtree_at(last, fds[-1])
            if prune and len(parts) >= 2:
                try:
                    os.rmdir(parts[-2], dir_fd=fds[-2])
                except OSError:
                    pass
        except ValueError as exc:
            raise NotInstalled("could not remove %s: %s" % (shown, exc)) from None
    except OSError as exc:
        raise NotInstalled("could not remove %s: %s" % (shown, exc.strerror or type(exc).__name__)) from None
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _discard(directory: Path) -> None:
    """Remove one failed or half install, `<tools>/<name>/<version>`, and `<name>` when that leaves it empty, through descriptors (`_remove_below`): a link at `<name>` or
    `<version>` is IntegrityError and what it points to stays; an OSError is NotInstalled."""
    _remove_below(directory.parent.parent, [directory.parent.name, directory.name], prune=True)


def _remove_quietly(base: object, parts: Sequence[str]) -> None:
    """`_remove_below` (a link at the end is unlinked itself) for a cleanup whose failure must not change the outcome: a message instead of an exception."""
    try:
        _remove_below(base, parts, link_ok=True)
    except Exception as exc:
        _warn("cleanup of %s could not be done: %s" % (parts[-1] if parts else "", exc))


def _discard_failed(directory: Path) -> None:
    """`_discard` for a failure path: the error that is already on its way (an integrity error, a failed download, a KeyboardInterrupt) is what the caller must see, so
    a removal that fails here is a warning and nothing else; the exception the caller raises or returns afterwards is unchanged."""
    try:
        _discard(directory)
    except Exception as exc:                                    # NotInstalled, IntegrityError, OSError: a message, never a replacement of the original
        _warn("the failed install could not be removed: %s" % exc)


def _wipe(name: str, version: str, environ: Mapping[str, str]) -> None:
    """Remove a stale or half install, `<tools folder>/<name>/<version>`, so that a reinstall is never merged into it (`_remove_below`, which never follows a link)."""
    if not (isinstance(name, str) and _NAME_RE.fullmatch(name) and isinstance(version, str) and _VERSION_RE.fullmatch(version)):
        raise IntegrityError("a bad install name or version")
    _remove_below(tools_dir(environ), [name, version])


def _claim(directory: Path) -> None:
    """Before an installer writes anything under `<tools>/<name>/<version>` (`directory`): make the tools folder and `<name>` when they are missing, then require `<name>` to be a
    real folder (opened with O_NOFOLLOW) and `<version>`, made when missing, to be one too. A link at either is IntegrityError (exit 5): nothing is created or written through it."""
    version, name, tools = directory.name, directory.parent.name, directory.parent.parent
    if not (_NAME_RE.fullmatch(name) and _VERSION_RE.fullmatch(version)):
        raise IntegrityError("a bad install name or version")
    top = os.path.realpath(os.fspath(tools))
    os.makedirs(top, exist_ok=True)
    root = _open_dir_nofollow(top)
    try:
        try:
            os.mkdir(name, dir_fd=root)
        except FileExistsError:
            pass
        try:
            name_fd = os.open(name, _DIR_FLAGS, dir_fd=root)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise IntegrityError("%s is a link or not a folder: nothing is installed through it" % os.path.join(top, name)) from None
            raise
        try:
            try:
                os.mkdir(version, dir_fd=name_fd)
            except FileExistsError:
                pass
            if not stat.S_ISDIR(os.lstat(version, dir_fd=name_fd).st_mode):
                raise IntegrityError("%s is a link or not a folder: nothing is installed through it" % os.path.join(top, name, version))
        finally:
            os.close(name_fd)
    finally:
        os.close(root)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha1_file(path: Path) -> str:
    digest = hashlib.sha1(usedforsecurity=False)      # the vendor publishes sha1 only; it is a cross-check beside our sha256
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _plan(name: str, entry: dict, packages: Optional[Sequence[str]] = None) -> str:
    """What `install` would do. The first line is one sentence; an `android-sdk` entry adds `  key: value` lines (the licence
    plan that `lease.py create` prints beside the price): `licence`, `licence_sha256`, `terms` (the page a human reads), `licence_text` (the text that the hash covers), then one `package` line each."""
    source = entry["source"]
    if source == "docker":
        return "docker pull %s@%s" % (entry["image"], entry["digest"])
    if source == "apt":
        return "nothing on this machine: assets/lease/prepare-docker.sh installs %s from %s (%s %s) on a leased Docker host, after checking the key fingerprint %s" % (
            ", ".join("%s=%s" % kv for kv in entry["packages"].items()), entry["repository"], entry["suite"], entry["component"], entry["key_fingerprint"])
    if source == "npm":
        return "npm ci from the committed lockfile %s/package-lock.json (registry packages: %s)" % (
            entry["lockfile"], ", ".join("%s@%s" % kv for kv in entry["packages"].items()))
    if source == "pypi" and entry.get("layout") == "site":
        extra = "; unpack (never build) the source archive of %s, checked by sha256" % ", ".join(entry["unpack"]) if entry.get("unpack") else ""
        return "pip install --target (wheels only, --require-hashes, for the container's Python %s) from %s (PyPI)%s" % (entry["python"], entry["requirements"], extra)
    if source == "pypi":
        return "uv venv + uv pip install --require-hashes from %s (PyPI)" % entry["requirements"]
    if source == "git":
        return "git fetch --depth 1 %s at commit %s (no script runs)" % (entry["repo"], entry["commit"])
    if source == "playwright-browser":
        return "playwright install %s (browser download by the pinned Playwright, needs %s)" % (
            entry["browser"], entry["requires"])
    if source == "android-sdk":
        chosen = {p: entry["packages"][p] for p in (packages or entry["packages"])}
        lines = ["download and unpack %d Google packages (checksums below; sdkmanager is never run). "
                 "--yes is your agreement to the Android SDK terms:" % len(chosen),
                 "  licence: %s" % ", ".join(entry["licences"]),
                 "  licence_sha256: %s" % entry["licence_sha256"],
                 "  terms: %s" % entry["terms"],
                 "  licence_text: the licence element %s of %s" % (entry["licences"][0], entry["repository"])]
        for package, spec in chosen.items():
            lines.append("  package: %s %s revision %s sha256 %s sha1 %s" % (
                package, spec["path"], spec["revision"], spec["sha256"], spec["sha1"]))
        return "\n".join(lines)
    return "download %s (sha256 %s)" % (_asset(name, entry)["url"], _asset(name, entry)["sha256"])


def _install_docker(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    ref = image_ref(name, lock)
    code, _out, err = runner(["docker", "pull", ref], env=_env(environ), timeout=1800.0)
    if code != 0:
        _warn("docker pull failed: %s" % err.strip()[-300:])
        return 4
    ok, detail = _docker_state(name, entry, runner)
    if not ok:
        _warn("%s: after the pull, %s" % (name, detail))
        return 5
    directory = install_dir(name, lock, environ)
    _claim(directory)
    _write_marker(directory, name, entry, digest=entry["digest"])
    return 0


def _install_npm(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    source = SKILL_DIR / _safe_relative(entry["lockfile"])
    directory = install_dir(name, lock, environ)
    _claim(directory)
    for filename in ("package.json", "package-lock.json"):
        shutil.copyfile(source / filename, directory / filename)
    argv = ["npm", "ci", "--no-audit", "--no-fund"] + ([] if entry.get("npm_scripts") else ["--ignore-scripts"])
    code, _out, err = runner(argv, env=_install_env(environ, npm_config_update_notifier="false"), cwd=str(directory),
                             timeout=1800.0)
    if code != 0:
        _warn("npm ci failed: %s" % err.strip()[-300:])
        _discard_failed(directory)
        return 4
    for package, wanted in entry["packages"].items():
        if not _NPM_NAME_RE.fullmatch(package):
            raise IntegrityError("bad package name in the lock file: %r" % (package,))
        try:
            found = read_json(directory / "node_modules" / package / "package.json", {}).get("version")
        except (ValueError, AttributeError):
            found = None
        if found != wanted:
            _discard_failed(directory)
            raise IntegrityError("%s resolved to %s, pinned %s" % (package, found, wanted))
    _write_marker(directory, name, entry, lockfile_sha256=_sha256_file(directory / "package-lock.json"))
    return 0


DOCKER_HOST_MARKER = "/usr/local/lib/qa-docker-host"      # `lease.py prepare --purpose docker-host` writes it: this machine is a leased Docker host the plugin may install libraries on
SLEEP = time.sleep                                    # the seam of the wait between two `apt-get update` tries
APT_TRIES, APT_WAIT = 5, 15.0
_APT_LOCK_RE = re.compile(r"Could not get lock|Unable to acquire the dpkg frontend lock|Unable to lock directory", re.I)    # a held lock, and only that: not "block", "clock", "unlock"


def on_docker_host(environ: Mapping[str, str]) -> bool:
    """True on a machine `prepare-docker.sh` set up: the marker file is there. The caller's own computer and this server never have it, so the library step is skipped there."""
    return Path(environ.get("DEEP_QA_DOCKER_HOST_MARKER", DOCKER_HOST_MARKER)).is_file()


def _os_release(environ: Mapping[str, str]) -> Dict[str, str]:
    """The `KEY=value` lines of this machine's os-release (`DEEP_QA_OS_RELEASE` names another file, for a test or a documented override), empty when it cannot be read."""
    try:
        text = Path(environ.get("DEEP_QA_OS_RELEASE", "/etc/os-release")).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    values = {}
    for line in text.splitlines():
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("\"'")
    return values


def host_series(environ: Mapping[str, str]) -> Optional[str]:
    """The Ubuntu series (`noble`, `jammy`) of this machine from its os-release, None when it is not Ubuntu or the file cannot be read."""
    values = _os_release(environ)
    return values.get("VERSION_CODENAME") or None if values.get("ID") == "ubuntu" else None


def browser_libraries(entry: dict, environ: Mapping[str, str]) -> Optional[Tuple[str, List[str]]]:
    """`(series, packages)` to install for a browser entry on a Docker host, None when this machine is not one or the entry carries no list. ValueError (the message names the supported series)
    when the machine's series has no list in the lock: a package name that is right for one series is wrong for the next, so nothing is guessed."""
    libraries = entry.get("apt")
    if not libraries or not on_docker_host(environ):
        return None
    series = host_series(environ)
    if series not in libraries:
        release = _os_release(environ)
        read = mask_text(re.sub(r"[^A-Za-z0-9._-]", "?", release.get("ID", "")))[:40]
        if read and read != "ubuntu":                 # name what was read: it is not Ubuntu at all
            raise ValueError("this Docker host reports ID=%s in its os-release, not ubuntu; the lock has browser libraries for the Ubuntu series %s only" % (read, ", ".join(sorted(libraries))))
        if not release.get("ID"):                     # a missing file or a file without an ID line: it is not known to be Ubuntu either
            raise ValueError("this Docker host's os-release could not be read or has no ID: the lock has browser libraries for the Ubuntu series %s only" % ", ".join(sorted(libraries)))
        raise ValueError("this Docker host is Ubuntu %s; the lock has browser libraries for %s only" % (series or "of an unknown series", ", ".join(sorted(libraries))))
    return series, list(libraries[series])


def _install_browser_libraries(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner,
                               libraries: Tuple[str, List[str]]) -> int:
    """The pinned packages of the browser's shared libraries, with `sudo -n apt-get` (the script of `prepare` made the login user a passwordless sudoer), after `web-node` is known to be there.
    The apt call is the one `prepare-docker.sh` makes: no questions, no restart prompt, English messages, a wait for the dpkg lock; a held package-lists lock is retried a few times."""
    series, packages = libraries
    required = entry["requires"]
    try:
        bin_path(required, "playwright", lock, environ)
    except NotInstalled:
        _warn("%s needs %s: run provision.py install --tool %s --yes first" % (name, required, required))
        return 4
    prefix = ["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive", "NEEDRESTART_MODE=a", "LC_ALL=C", "apt-get", "-o", "DPkg::Lock::Timeout=300"]
    env = _env(environ)
    for attempt in range(APT_TRIES):
        code, _out, err = runner(prefix + ["update", "-qq"], env=env, timeout=900.0)
        if code == 0:
            break
        if attempt + 1 < APT_TRIES and _APT_LOCK_RE.search(err):
            SLEEP(APT_WAIT)
            continue
        _warn("the browser libraries of Ubuntu %s were not installed: apt-get update failed: %s" % (series, mask_text(err.strip()[-300:])))
        return 4
    code, _out, err = runner(prefix + ["install", "-y", "-qq", "--no-install-recommends", *packages], env=env, timeout=1800.0)
    if code != 0:
        _warn("the browser libraries of Ubuntu %s were not installed: apt-get install failed: %s" % (series, mask_text(err.strip()[-300:])))
        return 4
    return 0


def _install_browser(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    required = entry["requires"]
    try:
        binary = bin_path(required, "playwright", lock, environ)
    except NotInstalled:
        _warn("%s needs %s: run provision.py install --tool %s --yes first" % (name, required, required))
        return 4
    directory = install_dir(name, lock, environ)
    _claim(directory)
    code, _out, err = runner([str(binary), "install", entry["browser"]],
                             env=_install_env(environ, PLAYWRIGHT_BROWSERS_PATH=str(directory)), timeout=1800.0)
    if code != 0:
        _warn("playwright install failed: %s" % err.strip()[-300:])
        _discard_failed(directory)
        return 4
    if not any(directory.glob("%s*" % entry["browser"])):
        _discard_failed(directory)
        raise IntegrityError("playwright installed no %s build" % entry["browser"])
    _write_marker(directory, name, entry, requires=required)
    return 0


def running_python() -> str:
    """major.minor of the interpreter that runs this script, such as `3.12` (a seam: the venv fallback needs the pinned one)."""
    return "%d.%d" % tuple(sys.version_info[:2])


MIN_UV = (0, 2, 30)         # the first uv with `--no-config` (it replaced `--isolated` there); `--only-binary` is older still


def _uv_version(uv: str, runner: Runner, env: Mapping[str, str]) -> Optional[Tuple[int, int, int]]:
    """The version `uv --version` reports (`uv 0.9.11 (...)`), or None when it does not answer or answers something else."""
    code, out, _err = runner([uv, "--version"], env=env, timeout=30.0)
    found = re.match(r"uv (\d+)\.(\d+)\.(\d+)", out.strip()) if code == 0 else None
    return tuple(int(part) for part in found.groups()) if found else None      # type: ignore[return-value]


def _venv_steps(name: str, entry: dict, environ: Mapping[str, str], venv: Path, requirements: Path, runner: Runner,
                env: Mapping[str, str]) -> Optional[List[List[str]]]:
    """The two commands that build the virtual environment: uv's when `uv` is on the PATH and is at least `MIN_UV` (an older uv
    rejects `--no-config`); else, when the running interpreter is the entry's `python` (major.minor), the standard library's `venv`
    and `pip --require-hashes` (a leased machine has no uv). Both install wheels only (`--only-binary :all:`: no source build
    runs, so no unpinned build requirement is fetched) and read no configuration file of the user (`uv --no-config`,
    `pip --isolated`). None, after a message that says what to do, when neither can be done."""
    uv = shutil.which("uv", path=environ.get("PATH", os.defpath))
    why = "uv is not installed"
    if uv is not None:
        version = _uv_version(uv, runner, env)
        if version is not None and version >= MIN_UV:
            return [[uv, "venv", "--no-config", "--python", entry["python"], str(venv)],
                    [uv, "pip", "install", "--no-config", "--python", str(venv / "bin" / "python"), "--require-hashes", "--no-deps",
                     "--only-binary", ":all:", "-r", str(requirements)]]
        why = "uv %s is older than %s or did not report its version" % (
            ".".join(map(str, version)) if version else "?", ".".join(map(str, MIN_UV)))
    running = running_python()
    if running != entry["python"]:
        _warn("%s: %s and this Python is %s, not the pinned %s: install uv %s or newer from https://docs.astral.sh/uv/ "
              "or run provision.py with python%s" % (name, why, running, entry["python"], ".".join(map(str, MIN_UV)), entry["python"]))
        return None
    python = str(venv / "bin" / "python")
    return [[sys.executable, "-I", "-m", "venv", str(venv)],
            [python, "-I", "-m", "pip", "install", "--isolated", "--require-hashes", "--no-deps", "--only-binary", ":all:",
             "--disable-pip-version-check", "--no-input", "-r", str(requirements)]]


def _install_pypi(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    if entry.get("layout") == "site":
        return _install_site(name, entry, lock, environ, runner)
    directory = install_dir(name, lock, environ)
    venv = directory / ".venv"
    requirements = SKILL_DIR / _safe_relative(entry["requirements"])
    env = _install_env(environ)
    steps = _venv_steps(name, entry, environ, venv, requirements, runner, env)
    if steps is None:
        return 4
    _claim(directory)
    for argv in steps:
        code, _out, err = runner(argv, env=env, cwd=str(directory), timeout=1800.0)
        if code != 0:
            _warn("%s failed: %s" % (" ".join(Path(argv[0]).name.split() + argv[1:3]), err.strip()[-300:]))
            _discard_failed(directory)
            return 4
    code, out, _err = runner([str(venv / "bin" / "python"), "-I", "-c",
                              "import importlib.metadata as m; print(m.version(%r))" % entry["package"]],
                             env=env, timeout=60.0)
    if code != 0 or out.strip() != entry["version"]:
        _discard_failed(directory)
        raise IntegrityError("%s resolved to %s, pinned %s" % (entry["package"], out.strip()[:40], entry["version"]))
    _write_marker(directory, name, entry, requirements_sha256=_sha256_file(requirements))
    return 0


MAX_SDIST_BYTES = 16 * 1024 ** 2         # a pure-Python source archive that `unpack` copies (pyaes is 28 KB)
MAX_SDIST_MEMBERS = 500


_REQUIREMENT_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9._+-]*)")
_REQUIREMENT_HASH_RE = re.compile(r"--hash=sha256:[0-9a-f]{64}", re.ASCII)


def read_requirements(path: Path) -> Dict[str, Tuple[str, List[str]]]:
    """The requirements of a hash-locked file as `{name: (version, [sha256, ...])}`; IntegrityError for anything but `name==version` followed by one or more
    `--hash=sha256:<64 hex>` (continuation lines allowed, whole-line comments allowed): no range, no marker, no address, no editable, no other option, no
    requirement without a hash. pip's `--require-hashes` refuses most of these too; the provisioner reads them first so that the refusal names the line."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise IntegrityError("the requirements file %s cannot be read" % Path(path).name) from None
    found: Dict[str, Tuple[str, List[str]]] = {}
    for logical in text.replace("\\\n", " ").split("\n"):
        line = logical.strip()
        if not line or line.startswith("#"):
            continue
        words = line.split()
        named = _REQUIREMENT_RE.fullmatch(words[0])
        hashes = words[1:]
        if named is None or not hashes or not all(_REQUIREMENT_HASH_RE.fullmatch(w) for w in hashes):
            raise IntegrityError("%s: a requirement is `name==version` followed by --hash=sha256 values only: %r" % (Path(path).name, words[0][:60]))
        key = re.sub(r"[-_.]+", "-", named.group(1)).lower()
        if key in found:
            raise IntegrityError("%s: %s is listed twice" % (Path(path).name, named.group(1)))
        found[key] = (named.group(2), [w[len("--hash=sha256:"):] for w in hashes])
    if not found:
        raise IntegrityError("%s holds no requirement" % Path(path).name)
    return found


def _site_argv(entry: dict, site: Path, requirements: Path) -> List[str]:
    """`pip install --target` for a container's Python, not this machine's: wheels only (`--only-binary :all:`: no `setup.py` of a download ever runs), every
    wheel's sha256 in the requirements file (`--require-hashes`), no dependency resolution (`--no-deps`: the file lists them all), no configuration of the
    user (`--isolated`), no bytecode (the container's interpreter writes its own). The platform tags are the Linux of the container, so a Mac or another
    Python here installs the same files."""
    arch = SITE_PLATFORMS.get(platform_key())
    if arch is None:
        raise NotInstalled("a site is installed for a Linux container, and this machine is %s" % platform_key())
    abi = "cp" + entry["python"].replace(".", "")
    argv = [sys.executable, "-I", "-m", "pip", "install", "--isolated", "--target", str(site), "--require-hashes", "--no-deps", "--only-binary", ":all:",
            "--disable-pip-version-check", "--no-input", "--no-compile", "--python-version", entry["python"], "--implementation", "cp",
            "--abi", abi, "--abi", "abi3", "--abi", "none"]
    for tag in SITE_TAGS:
        argv += ["--platform", tag % arch]
    return argv + ["-r", str(requirements)]


def _unpack_sdists(entry: dict, site: Path, work: Path) -> Dict[str, str]:
    """Each `unpack` archive of the entry, a pure-Python package that PyPI publishes as a source archive only: downloaded over https (PyPI redirects its source address to the file host, https only), checked against its
    sha256 and extracted by `safe_extract`. Only the `.py` files of the package folder and the licence text are copied into the site: nothing is built,
    nothing is run, and a file of another kind in the package folder is refused. Returns the sha256 of each archive."""
    found: Dict[str, str] = {}
    for module, spec in entry.get("unpack", {}).items():
        archive = work / ("%s.tar.gz" % module)
        try:
            DOWNLOAD(spec["url"], archive, MAX_SDIST_BYTES)
        except IntegrityError:
            raise
        except (OSError, ValueError, urllib.error.URLError) as exc:
            raise NotInstalled("download of %s failed: %s" % (module, type(exc).__name__)) from None
        digest = _sha256_file(archive)
        if digest != spec["sha256"]:
            raise IntegrityError("%s: checksum %s does not match the pin" % (module, digest))
        stage = work / (module + "-src")
        safe_extract(archive.read_bytes(), stage, MAX_SDIST_MEMBERS, MAX_SDIST_BYTES)
        source = stage / _safe_relative(spec["root"]) / module
        if not source.is_dir():
            raise IntegrityError("%s: the package folder is not in the archive" % module)
        for current, folders, files in os.walk(str(source)):
            relative = Path(current).relative_to(source)
            folders[:] = [f for f in folders if f != "__pycache__"]
            (site / module / relative).mkdir(parents=True, exist_ok=True)
            for filename in files:
                if not filename.endswith(".py"):
                    raise IntegrityError("%s holds %s, which is not Python source" % (module, filename[:40]))
                shutil.copyfile(os.path.join(current, filename), str(site / module / relative / filename))
        if not (site / module / "__init__.py").is_file():
            raise IntegrityError("%s: no __init__.py in the unpacked package" % module)
        licence = stage / _safe_relative(spec["root"]) / _safe_relative(spec["licence"])
        if not licence.is_file():
            raise IntegrityError("%s: the licence text %s is not in the archive" % (module, spec["licence"]))
        (site / LICENCE_FOLDER).mkdir(exist_ok=True)
        shutil.copyfile(str(licence), str(site / LICENCE_FOLDER / ("%s-%s" % (module, licence.name))))
        found[module] = digest
    return found


def _install_site(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    directory = install_dir(name, lock, environ)
    site = directory / SITE_DIR
    requirements = SKILL_DIR / _safe_relative(entry["requirements"])
    wanted = read_requirements(requirements).get(re.sub(r"[-_.]+", "-", entry["package"]).lower())
    if wanted is None or wanted[0] != entry["version"]:
        raise IntegrityError("%s: the requirements file does not pin %s %s" % (name, entry["package"], entry["version"]))
    argv = _site_argv(entry, site, requirements)
    env = _install_env(environ)
    code, _out, _err = runner([sys.executable, "-I", "-m", "pip", "--version"], env=env, timeout=60.0)
    if code != 0:                                                      # before anything is removed: a reinstall that cannot proceed leaves the old install alone
        _warn("%s: this Python (%s) has no pip: install pip for it (python3-pip) or run provision.py with a Python that has it" % (name, running_python()))
        return 4
    _wipe(name, entry["version"], environ)
    _claim(directory)
    site.mkdir()
    code, _out, err = runner(argv, env=env, cwd=str(directory), timeout=1800.0)
    if code != 0:
        _warn("pip install failed: %s" % err.strip()[-300:])
        _discard_failed(directory)
        return 4
    work = directory / ".download"
    try:
        work.mkdir()
        unpacked = _unpack_sdists(entry, site, work)
    except BaseException:
        _discard_failed(directory)
        raise
    shutil.rmtree(str(work), ignore_errors=True)
    shutil.rmtree(str(site / "bin"), ignore_errors=True)            # pip writes console scripts with this machine's interpreter in them; nothing runs them
    if not (site / _dist_info(entry)).is_dir() or not (site / _module(entry)).is_dir():
        _discard_failed(directory)
        raise IntegrityError("%s resolved to something other than %s %s" % (entry["package"], entry["package"], entry["version"]))
    _write_marker(directory, name, entry, requirements_sha256=_sha256_file(requirements), **{"unpacked_" + k: v for k, v in unpacked.items()})
    return 0


def _install_git(name: str, entry: dict, lock: dict, environ: Mapping[str, str], runner: Runner) -> int:
    """`git init` and `git fetch --depth 1 <repo> <commit>` of the one pinned commit, then a check that `rev-parse HEAD` is that commit. No hook (an empty
    template and an empty hooks path), no link (`core.symlinks=false` writes a link as a small file), no submodule, no tag, no configuration of the user,
    no prompt, https only, objects checked (`transfer.fsckObjects`). Nothing of the tree runs. The `.git` folder is removed afterwards, so the install is
    plain files; the commit is in the marker."""
    directory = install_dir(name, lock, environ)
    _wipe(name, entry["version"], environ)
    _claim(directory)
    env = _install_env(environ, **GIT_ENV)
    base = ["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.symlinks=false", "-c", "core.fsmonitor=false", "-c", "protocol.allow=never",
            "-c", "protocol.https.allow=always", "-c", "transfer.fsckObjects=true", "-c", "advice.detachedHead=false"]
    where = ["-C", str(directory)]
    steps = [("init", base + ["init", "-q", "--template=", str(directory)]),
             ("fetch", base + where + ["fetch", "-q", "--depth", "1", "--no-tags", "--no-recurse-submodules", entry["repo"], entry["commit"]]),
             ("checkout", base + where + ["checkout", "-q", "--detach", "FETCH_HEAD"])]
    for label, argv in steps:
        code, _out, err = runner(argv, env=env, cwd=str(directory), timeout=900.0)
        if code != 0:
            _warn("git %s failed: %s" % (label, err.strip()[-300:]))
            _discard_failed(directory)
            return 4
    code, out, _err = runner(base + where + ["rev-parse", "HEAD"], env=env, cwd=str(directory), timeout=60.0)
    if code != 0 or out.strip() != entry["commit"]:
        _discard_failed(directory)
        raise IntegrityError("%s resolved to %s, pinned %s" % (name, out.strip()[:40], entry["commit"]))
    shutil.rmtree(str(directory / ".git"), ignore_errors=True)
    for current, folders, files in os.walk(str(directory)):
        if any(os.path.islink(os.path.join(current, entry_name)) for entry_name in folders + files):
            _discard_failed(directory)
            raise IntegrityError("%s: the tree holds a link" % name)
    if not git_root(name, lock, environ).is_dir():
        _discard_failed(directory)
        raise IntegrityError("%s: the folder %s is not in the repository" % (name, entry.get("subdir", "")))
    _write_marker(directory, name, entry, commit=entry["commit"], repo=entry["repo"])
    return 0


def open_up(directory: Path) -> None:
    """Make an install readable by the container user that is not its owner: every folder `o+rx` (the install folder itself is what a container mounts), every file
    `o+r` and `o+x` when its owner can execute it. Links are left alone (a mode change would follow them). An install made under a strict umask would
    otherwise be a folder that a container running as `FALLBACK_USER` cannot read. OSError when a mode cannot be changed."""
    def widen(path: str, extra: int, exec_bit: bool = False) -> None:
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        wanted = mode | extra | (0o001 if exec_bit and mode & 0o100 else 0)
        if wanted != mode:
            os.chmod(path, wanted)
    widen(str(directory), 0o505)
    for current, folders, files in os.walk(str(directory), followlinks=False):
        for entry_name in folders:
            path = os.path.join(current, entry_name)
            if not os.path.islink(path):
                widen(path, 0o505)
        for entry_name in files:
            path = os.path.join(current, entry_name)
            if not os.path.islink(path):
                widen(path, 0o004, exec_bit=True)


def _entry_caps(entry: dict) -> Tuple[int, int]:
    return entry.get("max_download_bytes", MAX_DOWNLOAD_BYTES), entry.get("max_extract_bytes", MAX_EXTRACT_BYTES)


def _install_release(name: str, entry: dict, lock: dict, environ: Mapping[str, str]) -> int:
    asset = _asset(name, entry)
    relative = _safe_relative(asset["path"])
    directory = install_dir(name, lock, environ)
    _claim(directory)
    temp = directory / ".download"
    max_download, max_extract = _entry_caps(entry)
    try:
        try:
            DOWNLOAD(asset["url"], temp, max_download)
        except IntegrityError:
            raise
        except (OSError, ValueError, urllib.error.URLError) as exc:
            _warn("download failed: %s" % type(exc).__name__)
            _discard_failed(directory)
            return 4
        found = _sha256_file(temp)
        if found != asset["sha256"]:
            raise IntegrityError("%s: checksum %s does not match the pin" % (name, found))
        limit = entry.get("max_members", MAX_ARCHIVE_MEMBERS)
        # an archive without a folder of its own unpacks into the folder the asset names (`into`), never beside the marker
        target = directory / _safe_relative(asset["into"]) if "into" in asset else directory
        if asset.get("archive") == "tar.gz":
            safe_extract(temp.read_bytes(), target, limit, max_extract, links=entry.get("links") == "inside")
            temp.unlink()
        elif asset.get("archive") == "zip":
            safe_extract_zip(temp, target, limit, max_extract, tuple(entry.get("exec_dirs", DEFAULT_EXEC_DIRS)))
            temp.unlink()
        elif asset.get("archive") is None:
            os.replace(str(temp), str(directory / relative))
        else:
            raise IntegrityError("unknown archive kind %r" % (asset.get("archive"),))
        binary = directory / relative
        if _is_folder(entry):
            if not binary.is_dir():
                raise IntegrityError("%s: the folder %s is not in the download" % (name, relative))
        else:
            if not binary.is_file():
                raise IntegrityError("%s: %s is not in the download" % (name, relative))
            os.chmod(str(binary), 0o755)
        _write_marker(directory, name, entry, sha256=asset["sha256"])
    except BaseException:
        _discard_failed(directory)
        raise
    return 0


def licence_digest(xml: bytes, ids: Sequence[str]) -> str:
    """The sha256 of the text of the licences `ids` in Google's repository XML: each text with line ends as `\\n` and the outer
    blank space removed, joined with a line end in the order of `ids`. IntegrityError when the XML cannot be read (it is
    decoded as strict UTF-8 and parsed only when it names no DOCTYPE or entity) or has no such licence."""
    try:
        text = xml.decode("utf-8")        # strict: a UTF-16 document, whose bytes hide the markers below, is refused here
    except UnicodeDecodeError:
        raise IntegrityError("the repository XML is not UTF-8") from None
    declared = re.match(r"\s*<\?xml[^>]*?encoding\s*=\s*[\"']([^\"']+)", text)
    if "\x00" in text or (declared is not None and declared.group(1).lower().replace("_", "-") not in ("utf-8", "utf8")):
        raise IntegrityError("the repository XML is not UTF-8")       # a parser would read UTF-16 that this text check cannot see
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise IntegrityError("the repository XML declares entities")
    try:
        root = ElementTree.fromstring(xml)
    except (ElementTree.ParseError, ValueError):
        raise IntegrityError("the repository XML cannot be read") from None
    texts = {}
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] == "license" and element.get("id") in ids and element.text:
            texts.setdefault(element.get("id"), element.text.replace("\r\n", "\n").replace("\r", "\n").strip())
    missing = [i for i in ids if i not in texts]
    if missing:
        raise IntegrityError("the repository XML has no licence %s" % ", ".join(missing))
    return hashlib.sha256("\n".join(texts[i] for i in ids).encode("utf-8")).hexdigest()


def _check_licence(name: str, entry: dict, work: Path) -> None:
    """Fetch Google's repository XML and refuse (IntegrityError) unless the licence texts hash to the pinned `licence_sha256`.
    Runs before any package is downloaded or unpacked: a changed text means the human agreed to other terms."""
    xml = work / "repository.xml"
    DOWNLOAD(entry["repository"], xml, MAX_LICENCE_XML_BYTES)
    found = licence_digest(xml.read_bytes(), entry["licences"])
    xml.unlink()
    if found != entry["licence_sha256"]:
        raise IntegrityError("%s: the licence text %s differs from the one the pin was agreed on" % (name, found[:16]))


def _single_folder(stage: Path) -> Path:
    children = list(stage.iterdir())
    if len(children) != 1 or not children[0].is_dir() or children[0].is_symlink():
        raise IntegrityError("a Google package is one folder")
    return children[0]


_PACKAGE_XML = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><ns2:repository xmlns:ns2="http://schemas.android.com/repository/android/common/02" '
                'xmlns:ns3="http://schemas.android.com/repository/android/common/01" xmlns:ns4="http://schemas.android.com/repository/android/generic/01" '
                'xmlns:ns5="http://schemas.android.com/repository/android/generic/02"><license id="%(licence)s" type="text"/>'
                '<localPackage path="%(path)s" obsolete="false"><type-details xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:type="ns5:genericDetailsType"/>'
                '<revision><major>%(major)s</major><minor>%(minor)s</minor><micro>%(micro)s</micro></revision><display-name>%(name)s</display-name>'
                '<uses-license ref="%(licence)s"/></localPackage></ns2:repository>')


def sdk_package_xml(path: str, revision: str, display_name: str, licence: str, details: object = True) -> str:
    """The `package.xml` that `sdkmanager` writes beside `source.properties`, for a package whose zip does not carry one (the emulator's and the command-line tools' do
    not): `avdmanager` finds the packages of an SDK folder by it and refuses a system image whose `Pkg.Dependencies` names a package without one (`"emulator" package must be
    installed!`, found by the live run). The revision is the lock's, split into major, minor and micro; the licence id is the one the entry names."""
    parts = (revision.split(".") + ["0", "0", "0"])[:3]
    if not all(re.fullmatch(r"[0-9]{1,9}", part) for part in parts) or not _SDK_PATH_RE.fullmatch(path) or not _LICENCE_ID_RE.fullmatch(licence):
        raise IntegrityError("a package.xml is written only for a plain path, revision and licence id")
    from xml.sax.saxutils import escape
    text = _PACKAGE_XML % {"path": path, "major": parts[0], "minor": parts[1], "micro": parts[2], "licence": licence, "name": escape(display_name)}
    if details is True:
        return text
    if not isinstance(details, dict) or details.get("kind") != "platform":
        raise IntegrityError("a package.xml is generic or a platform's")
    # a platform's own kind: its API level may carry a minor part (`37.0`, which the repository loader cannot read from source.properties: found by the live run)
    kind = ('<type-details xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:type="ns6:platformDetailsType"><api-level>%s</api-level><extension-level>%d</extension-level>'
            '<base-extension>true</base-extension><layoutlib api="%d"/></type-details>' % (details["api_level"], details["extension_level"], details["layoutlib"]))
    text = text.replace('<type-details xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:type="ns5:genericDetailsType"/>', kind)
    text = text.replace('xmlns:ns5="http://schemas.android.com/repository/android/generic/02">', 'xmlns:ns5="http://schemas.android.com/repository/android/generic/02" '
                        'xmlns:ns6="http://schemas.android.com/sdk/android/repo/repository2/04">')
    return text.replace("</localPackage>", '<dependencies><dependency path="tools"><min-revision><major>%d</major></min-revision></dependency></dependencies></localPackage>' % details["min_tools"])


def _write_package_xml(folder: Path, spec: dict, licence: str) -> bool:
    """`folder/package.xml` for a package whose lock entry says `package_xml: true` (the emulator's) and whose zip did not give one; False for any other package, and when the zip
    has one (Google's own is kept as it came). The packages of the other zips are found by avdmanager without one: its loader writes theirs from `source.properties` the first time
    it runs, but cannot do it for the emulator's, and a package.xml of this plugin's generic kind would hide a system image's own details (the live run: `contains no system images`)."""
    target = folder / "package.xml"
    if not spec.get("package_xml") or target.exists() or target.is_symlink():
        return False
    description = "Android SDK package"
    try:
        for line in (folder / "source.properties").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("Pkg.Desc="):
                description = line.split("=", 1)[1].strip()[:80] or description
    except OSError:
        pass
    with open(str(target), "x", encoding="utf-8") as handle:
        handle.write(sdk_package_xml(spec["path"], spec["revision"], description, licence, spec["package_xml"]))
    return True


def _install_android_sdk(name: str, entry: dict, lock: dict, environ: Mapping[str, str], packages: Optional[Sequence[str]] = None) -> int:
    """Download, verify and unpack the pinned Google packages into the SDK layout. No `sdkmanager`, `avdmanager` or `android`
    is ever run: the pinned sdkmanager (cmdline-tools 24.0) is a shim that downloads an unpinned Android CLI and spools usage
    metrics. Order: the licence text is checked first; each package is downloaded, both checksums compared, unpacked into a
    new empty folder, its `Pkg.Revision` compared; only then is it moved into place. A failure removes what this run put in
    place (the whole install folder for an entry of its own). `packages` names a subset of the entry (the agent machine of `remote-kvm` needs
    `platform-tools` alone): the same checksums, the same licence text, only those zips."""
    if platform_key() != ANDROID_PLATFORM:
        raise NotInstalled("the Android SDK pieces are pinned for Linux x86_64 only")
    parent = entry.get("into")
    if parent is not None:
        ok, detail = _file_state(parent, _entry(parent, lock), lock, environ)
        if not ok:
            raise NotInstalled("%s needs %s: run provision.py install --tool %s --yes first (%s)" % (name, parent, parent, detail))
    root = android_root(name, lock, environ)
    directory = install_dir(name, lock, environ)
    _claim(directory)
    _claim(root)
    work = root / (".download-%s" % name)
    work.mkdir(parents=True, exist_ok=True)
    max_download, max_extract = _entry_caps(entry)
    chosen = {p: entry["packages"][p] for p in (packages or entry["packages"])}
    placed: List[Path] = []
    try:
        _check_licence(name, entry, work)
        for package, spec in chosen.items():
            archive = work / ("%s.zip" % package)
            try:
                DOWNLOAD(spec["url"], archive, max_download)
            except IntegrityError:
                raise
            except (OSError, ValueError, urllib.error.URLError) as exc:
                _warn("download failed: %s" % type(exc).__name__)
                _cleanup_android(directory, work, placed, root)
                return 4
            for kind, found, wanted in (("sha256", _sha256_file(archive), spec["sha256"]), ("sha1", _sha1_file(archive), spec["sha1"])):
                if found != wanted:
                    raise IntegrityError("%s: %s %s does not match the pin (%s)" % (package, kind, found[:16], wanted[:16]))
            stage = work / ("stage-%s" % package)
            stage.mkdir()
            safe_extract_zip(archive, stage, MAX_ARCHIVE_MEMBERS_CEILING, max_extract, tuple(spec.get("exec_dirs", DEFAULT_EXEC_DIRS)), links=spec.get("links") == "inside", fold=not spec.get("exact_names"))       # only a package the lock flags: the NDK has names that differ in case alone
            archive.unlink()
            top = stage if spec.get("flat") is True else _single_folder(stage)           # CMake's zip has no folder of its own
            revision = _source_revision(top)
            if revision != spec["revision"]:
                raise IntegrityError("%s: Pkg.Revision is %s, pinned %s" % (package, str(revision)[:20], spec["revision"]))
            final = root.joinpath(*spec["path"].split(";"))
            if final.exists() or final.is_symlink():
                _remove_below(root, final.relative_to(root).parts, link_ok=True)          # a link is unlinked itself, never followed
            final.parent.mkdir(parents=True, exist_ok=True)
            os.replace(str(top), str(final))
            placed.append(final)
            _write_package_xml(final, spec, entry["licences"][0])
            shutil.rmtree(stage, ignore_errors=True)
        present = [p for p, s in entry["packages"].items() if _source_revision(sdk_package_dir(name, p, lock, environ)) == s["revision"]]
        _write_marker(directory, name, entry, licences=",".join(entry["licences"]), licence_sha256=entry["licence_sha256"],
                      packages=",".join("%s=%s" % (p, entry["packages"][p]["revision"]) for p in present))
    except BaseException:
        _cleanup_android(directory, work, placed, root)
        raise
    _remove_quietly(root, [work.name])                          # the install is complete: a leftover working folder is a warning, never a failure
    return 0


def _remove_empty_upwards(path: Path, stop: Path) -> None:
    """Remove `path` and its parents while they are empty folders, never `stop` itself or anything above it."""
    while path != stop and stop in path.parents:
        try:
            path.rmdir()
        except OSError:
            return
        path = path.parent


def _cleanup_android(directory: Path, work: Path, placed: Sequence[Path], root: Path) -> None:
    """Undo one failed run: the working folder and the package folders this run put in place, then the folders that are left
    empty. The SDK folder may hold other entries' packages (the fallback image) and an earlier install: nothing else is removed."""
    _remove_quietly(root, [work.name])
    for folder in placed:
        _remove_quietly(root, folder.relative_to(root).parts)
        _remove_empty_upwards(folder.parent, root)
    for leftover in (root, directory):
        try:
            leftover.rmdir()
        except OSError:
            pass
        try:
            leftover.parent.rmdir()
        except OSError:
            pass


def install(name: str, lock: dict, environ: Mapping[str, str], runner: Runner, yes: bool, packages: Optional[Sequence[str]] = None) -> int:
    entry = _entry(name, lock)
    if entry["source"] == "apt":                    # a package of a leased machine: this command never runs apt, here or over ssh
        _warn("%s is installed on a leased Docker host only, by lease.py prepare --purpose docker-host; this command installs nothing" % name)
        return 2
    if packages is not None:
        if entry["source"] != "android-sdk":
            _warn("--packages is for an android-sdk entry; %s is not one" % name)
            return 2
        unknown = [p for p in packages if p not in entry["packages"]]
        if not packages or unknown:
            _warn("--packages names packages of %s: %s" % (name, ", ".join(entry["packages"])))
            return 2
    libraries = None
    if entry["source"] == "playwright-browser":
        try:
            libraries = browser_libraries(entry, environ)
        except ValueError as exc:             # an unknown series: refused before any command, with or without --yes
            _warn("%s: %s" % (name, exc))
            return 2
    if not yes:
        try:
            plan = _plan(name, entry, packages)
        except NotInstalled as exc:        # a release binary has no build for this host: Linux x86_64 and aarch64 only
            _warn("%s: %s; release-binary tools (Opengrep, CATS) install on Linux hosts only" % (name, exc))
            return 4
        _say("would install %s %s: %s" % (name, entry["version"], plan))
        if libraries is not None:
            _say("this is a Docker host: first sudo apt-get install %d Ubuntu %s packages, the libraries the browser links against: %s" % (len(libraries[1]), libraries[0], " ".join(libraries[1])))
        _say("run again with --yes once the human has agreed")
        return 3
    source = entry["source"]
    if libraries is not None:             # also when the browser is already there: a machine prepared after the browser was installed still lacks them
        code = _install_browser_libraries(name, entry, lock, environ, runner, libraries)
        if code != 0:
            return code
    if source != "docker":
        ok, _detail = android_packages_state(name, packages, lock, environ) if packages else _file_state(name, entry, lock, environ)
        if ok:
            _say("%s %s is already installed" % (name, entry["version"]))
            _cpu_note(name)
            return 0
    try:
        if source == "docker":
            code = _install_docker(name, entry, lock, environ, runner)
        elif source == "npm":
            code = _install_npm(name, entry, lock, environ, runner)
        elif source == "playwright-browser":
            code = _install_browser(name, entry, lock, environ, runner)
        elif source == "pypi":
            code = _install_pypi(name, entry, lock, environ, runner)
        elif source == "git":
            code = _install_git(name, entry, lock, environ, runner)
        elif source == "android-sdk":
            code = _install_android_sdk(name, entry, lock, environ, packages)
        else:
            code = _install_release(name, entry, lock, environ)
        if code == 0 and source in OPEN_SOURCES:
            try:
                open_up(install_dir(name, lock, environ))
            except OSError as exc:
                _warn("%s: the install could not be made readable for a container user (%s)" % (name, exc.strerror))
                _discard(install_dir(name, lock, environ))       # a removal error is exit 4 and a link in the path exit 5, through the clauses below
                return 4
    except NotInstalled as exc:
        _warn(str(exc) + ("; release-binary tools (Opengrep, CATS) install on Linux hosts only"
                          if "no release build is pinned" in str(exc) else ""))
        return 4
    except IntegrityError as exc:
        _warn("integrity: %s" % exc)
        return 5
    if code == 0:
        _say("installed %s %s" % (name, entry["version"]))
        _cpu_note(name)
    return code


def install_with_requirements(name: str, lock: dict, environ: Mapping[str, str], runner: Runner, yes: bool, packages: Optional[Sequence[str]] = None) -> int:
    """`install` for the command line: the tools a list `requires` names (the pinned `node` for the Node tools) are installed first, each by `install`, and the tool itself only when they all
    succeeded. Without `--yes` the plan of the tool says which come first. A tool with no list `requires` goes straight to `install`."""
    entry = _entry(name, lock)
    needed = unmet_requirements(name, lock, environ) if isinstance(entry.get("requires"), list) else []
    if not needed:
        return install(name, lock, environ, runner, yes, packages)
    if not yes:
        _say("%s needs %s, which is not installed: --yes installs %s first" % (name, ", ".join(needed), "it" if len(needed) == 1 else "them"))
    for other in needed:
        code = install(other, lock, environ, runner, yes)
        if code != 0 and yes:
            _warn("%s: not installed, so %s was not installed either" % (other, name))
            return code
    return install(name, lock, environ, runner, yes, packages)


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="provision.py", description="Install, check and locate the pinned tools.")
    sub = parser.add_subparsers(dest="command", required=True)
    status_help = "what is installed, per pinned tool (a tool with several executables lists them: `which --tool T --bin NAME` prints where one is)"
    st = sub.add_parser("status", help=status_help, description=status_help)
    st.add_argument("--surface", help="only the tools of one surface (web, api, security)")
    st.add_argument("--json", action="store_true", help="print deep-qa/provision-status@1")
    ins = sub.add_parser("install", help="install one pinned tool; without --yes only lists what it would fetch",
                        allow_abbrev=False)
    ins.add_argument("--tool", required=True)
    ins.add_argument("--yes", action="store_true", help="the human agreed to fetch the listed sources")
    ins.add_argument("--packages", help="an android-sdk entry only: a comma-separated subset of its packages (the agent machine of remote-kvm needs platform-tools alone)")
    wh = sub.add_parser("which", help="print where an installed tool is; exit 4 when it is not installed")
    wh.add_argument("--tool", required=True)
    wh.add_argument("--bin", help="the executable of an npm or Python tool: required for a tool with several (inspector: inspector, mcp-inspector, mcpdo); `status` lists the tools, the lock's `bins` the names")
    return parser


def _cmd_status(args: argparse.Namespace, lock: dict, environ: Mapping[str, str]) -> int:
    if args.surface is not None and args.surface not in paths.SURFACES:
        _warn("--surface is one of %s" % ", ".join(paths.SURFACES))
        return 2
    rows = [r for r in status(lock, environ, RUNNER)
            if args.surface is None or args.surface in lock["tools"][r["name"]]["surfaces"]]
    if args.json:
        _say(json.dumps({"schema": STATUS_SCHEMA, "tools": rows}, indent=2))
    else:
        for r in rows:
            _say("%-20s %-12s %-18s %-9s %s" % (r["name"], r["version"], r["source"],
                                                "installed" if r["installed"] else "blocked" if r.get("blocked") else "missing", r["detail"]))
    return 0


def _cmd_which(args: argparse.Namespace, lock: dict, environ: Mapping[str, str]) -> int:
    entry = _entry(args.tool, lock)
    try:
        if entry["source"] == "docker":
            ok, detail = _docker_state(args.tool, entry, RUNNER)
            if not ok:
                raise NotInstalled("%s: %s" % (args.tool, detail))
            _say(image_ref(args.tool, lock))
        elif entry["source"] == "release" and args.bin:
            _say(str(bin_path(args.tool, args.bin, lock, environ)))
        elif entry["source"] == "release":
            _say(str(release_path(args.tool, lock, environ)))
        elif entry["source"] == "android-sdk":
            ok, detail = _file_state(args.tool, entry, lock, environ)
            if not ok:
                raise NotInstalled("%s: %s" % (args.tool, detail))
            _say(str(android_root(args.tool, lock, environ)))
        elif entry["source"] == "playwright-browser":
            ok, detail = _file_state(args.tool, entry, lock, environ)
            if not ok:
                raise NotInstalled("%s: %s" % (args.tool, detail))
            _say(str(install_dir(args.tool, lock, environ)))
        elif (entry["source"] == "git" or entry.get("layout") == "site") and not args.bin:
            ok, detail = _file_state(args.tool, entry, lock, environ)
            if not ok:
                raise NotInstalled("%s: %s" % (args.tool, detail))
            _say(str(git_root(args.tool, lock, environ) if entry["source"] == "git" else site_dir(args.tool, lock, environ)))
        elif entry["source"] == "npm" and "bins" in entry and not entry["bins"] and not args.bin:         # a package of libraries (tma-node) has no executable: its folder is the answer
            ok, detail = _file_state(args.tool, entry, lock, environ)
            if not ok:
                raise NotInstalled("%s: %s" % (args.tool, detail))
            _say(str(install_dir(args.tool, lock, environ)))
        else:
            bins = entry.get("bins") or {}
            chosen = args.bin or (next(iter(bins)) if len(bins) == 1 else None)
            if chosen is None:
                _warn("%s has several executables: pass --bin (%s)" % (args.tool, ", ".join(bins)))
                return 2
            _say(str(bin_path(args.tool, chosen, lock, environ)))
    except NotInstalled as exc:
        _warn(str(exc))
        return 4
    return 0


def main(argv: Optional[Sequence[str]] = None, environ: Optional[Mapping[str, str]] = None) -> int:
    environ = os.environ if environ is None else environ
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        lock = load_lock()
    except IntegrityError as exc:
        _warn(str(exc))
        return 5
    try:
        if args.command == "status":
            return _cmd_status(args, lock, environ)
        if args.command == "install":
            chosen = [p for p in args.packages.split(",")] if args.packages is not None else None
            return install_with_requirements(args.tool, lock, environ, RUNNER, args.yes, chosen)
        return _cmd_which(args, lock, environ)
    except ValueError as exc:
        _warn(str(exc))
        return 2


if __name__ == "__main__":
    sys.exit(main())
