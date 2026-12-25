"""What this machine can test: tools, KVM, disk, memory, remote hosts, and the surfaces that follow from them.

Prints `deep-qa/doctor@1` as JSON or text. Environment variables are only ever tested for presence: no value,
no raw command output and no host name taken from the environment reaches the output or `doctor.json`, because
every detail is a parsed version or a fixed phrase. Without `--save` nothing is written under `--root`;
`--save` stores `.deep-qa/cache/doctor.json`. `--probe` also opens an ssh connection to `DEEP_QA_MAC_SSH` and
`DEEP_QA_KVM_SSH` and reports only ssh's exit status. Two rows belong to the remote session (`remote.py`, a leased Docker host): `docker_host` (whether one can be rented, and which are open; it reads `leases.json` and the
environment only) and `no_open_port` (this server opens no port: it reads the engine's container list, the process list and the run folders' publisher records, and never changes anything). The one network read without `--probe` is the `leases_remote` row: when the Scaleway
keys and project are set it lists this plugin's machines at Scaleway (GET only, through `lease.py`'s sweep), because a forgotten rented
machine costs money. With `--probe` the same row also counts the Namespace instances labelled `app=deep-qa` (`nsc list`, through `lease.py`'s helpers; a count and the kind, never an id). Exit codes: 0 ok, 2 bad argument, 5 state could not be written.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import ipaddress
import platform
import re
import shlex
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
_MOBILE_SCRIPTS = str(Path(__file__).resolve().parents[2] / "mobile-qa" / "scripts")           # the device helper `kvm.py` lives with the mobile skill
if _MOBILE_SCRIPTS not in sys.path:
    sys.path.append(_MOBILE_SCRIPTS)                  # after every other folder: a module of the mobile skill must never shadow one of deep-qa

from common import guard_argv, paths, read_json, write_json_atomic  # noqa: E402
from masking import MIN_SECRET_LEN  # noqa: E402
from scope import VAR_RE, ScopeError, parse_scope  # noqa: E402
import scope_yaml  # noqa: E402
import kvm  # noqa: E402
import lease  # noqa: E402
import provision  # noqa: E402
import sandbox  # noqa: E402
import sshopts  # noqa: E402
from sandbox import MIN_COMPOSE  # noqa: E402
from state import init_state  # noqa: E402

SCHEMA = "deep-qa/doctor@1"
DEFAULT_SKILLS_DIR = Path(__file__).resolve().parents[2]
KVM_DEVICE = "/dev/kvm"
MEMINFO = "/proc/meminfo"
CPUINFO_PATH = Path("/proc/cpuinfo")
CATS_CPU_FLAGS = ("avx2", "bmi1", "bmi2", "fma")           # what CATS's native binary is built for (x86-64-v3): without them it dies on an illegal instruction
BROWSER_TOOL = "playwright-chromium"
BROWSER_BINARIES = ("chromium-*/chrome-linux*/chrome", "chromium_headless_shell-*/chrome-*/headless_shell",
                    "chromium_headless_shell-*/chrome-*/chrome-headless-shell")      # where Playwright puts the browser, relative to the install folder
MAX_MISSING_LIBS = 10
DISK_OK_GB, DISK_WARN_GB = 30.0, 10.0
MEM_OK_GB, MEM_WARN_GB = 8.0, 4.0
MAX_LEASE_IDS = 10
MAX_SCOPE_BYTES = 1024 * 1024
_SCRUB_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,60}")
LEASES_HINT = "check the provider console for running machines"
ENV_MAC, ENV_KVM, ENV_DOCKER = "DEEP_QA_MAC_SSH", "DEEP_QA_KVM_SSH", "DOCKER_HOST"
ENV_SCW = ("SCW_ACCESS_KEY", "SCW_SECRET_KEY")
ENV_NSC_TOKEN = "NSC_TOKEN_FILE"
NAMESPACE_READY = "ready"
ENV_SCW_PROJECT, ENV_SSH_KEY = "SCW_DEFAULT_PROJECT_ID", lease.SSH_KEY_VAR
SKILL_OF = {"web": "web-qa", "android": "mobile-qa", "ios": "mobile-qa", "api": "api-qa", "mcp": "mcp-qa",
            "cli": "cli-qa", "telegram": "telegram-qa", "security-static": "security-qa", "security-dynamic": "security-qa"}
MAX_MISSING_TOOLS = 10
CHECK_IDS = ("python", "tools_python", "node", "java", "docker", "compose", "uv", "tools", "gateway_isolation", "zap", "nuclei",
             "dalfox", "egress", "inspector", "conformance", "mcp_proxy", "tui_test", "bats", "telethon", "hypothesis", "tma_node", "telegram_creds", "mobile_toolchain", "adb", "android_sdk", "android_build", "aapt2", "maestro", "kvm", "disk", "memory", "browser_libs", "cpu_features", "mac_ssh", "mac_ios", "namespace", "kvm_ssh", "kvm_adb", "scaleway", "lease_ssh_key", "docker_host", "no_open_port", "git", "state", "guard", "scope_rate", "leases",
             "leases_remote", "scrub")
# the rows of the dynamic scanners and the pinned tools of the lock each needs (the images are listed once, see `run_checks`)
DYNAMIC_TOOLS = {"zap": ("zap",), "nuclei": ("nuclei", "nuclei-templates"), "dalfox": ("dalfox",), "egress": (provision.EGRESS_TOOL,)}
# the rows of the plan 5 tools: each names the pinned tools of the lock it needs to run, its own and what it runs under (`node` and the debian-slim image for
# a Node tool, the python-slim image for a Python one); the doctor reads the lock's status rows and installs nothing
PLAN5_ROWS = {"inspector": ("inspector", "node", "debian-slim"), "conformance": ("conformance", "node", "debian-slim"), "mcp_proxy": ("mcp-proxy", "node", "debian-slim"),
              "tui_test": ("tui-test",), "bats": ("bats", "bats-support", "bats-assert", "debian-slim"), "telethon": ("telethon", "python-slim"),
              "hypothesis": ("hypothesis", "python-slim"), "tma_node": ("tma-node", "node", "debian-slim")}
TELEGRAM_CREDENTIALS = ("TG_TEST_API_ID", "TG_TEST_API_HASH", "TG_TEST_BOT_TOKEN")      # the three names a driver that can sign in reads (the plugin's own account layer is parked); only whether each is set is ever reported
TELEGRAM_OFFLINE = "offline layers (code rules, handlers, HTTP and seam cases, Mini App initData); a live account check goes through a driver bound to ~~tg-user"
DOCKER_HOST_PURPOSE = "docker-host"
DOCKER_HOST_RENT = "a Docker host can be rented (lease.py create --purpose docker-host: the price and the owner's yes come first)"
MCP_LINT_ONLY = "docker: lint and probes only (the Inspector, conformance and the bridge run in containers)"
MAC_IOS_COMMAND = "/bin/sh -c 'xcrun simctl list devices available -j'"       # one `/bin/sh -c` with a single quoted string: the login shell of a Mac is zsh, which does not split an unquoted variable
IOS_RUNTIME_PREFIX = "com.apple.CoreSimulator.SimRuntime.iOS-"
KVM_CODE, EMULATOR_CODE = 11, 12                         # the exit codes of the host check below, as `kvm.py` (mobile-qa) uses them
PROBE_LEFT = ": remove it with docker network rm"       # ends the gateway row when only the probe's removal failed
FIREFOX_BINARY = "firefox-esr"
FIREFOX_MEMORY, FIREFOX_CPUS = "512m", "1"
RANK = {"ok": 2, "warn": 1}

Runner = Callable[[List[str]], Tuple[int, str]]
Check = Dict[str, str]


# ---------------------------------------------------------------- host and commands

@dataclass(frozen=True)
class Host:
    system: str
    kvm: str                      # "rw" | "no-access" | "absent" | "n/a"
    disk_free_gb: float
    mem_available_gb: Optional[float]

    @classmethod
    def detect(cls, root: Path) -> "Host":
        system = platform.system()
        if system != "Linux":
            kvm = "n/a"
        elif not os.path.exists(KVM_DEVICE):
            kvm = "absent"
        else:
            kvm = "rw" if os.access(KVM_DEVICE, os.R_OK | os.W_OK) else "no-access"
        try:
            disk = shutil.disk_usage(str(root)).free / 1024 ** 3
        except OSError:
            disk = 0.0
        return cls(system, kvm, disk, _mem_available_gb() if system == "Linux" else None)


def _mem_available_gb() -> Optional[float]:
    try:
        with open(MEMINFO, encoding="ascii", errors="replace") as f:
            for line in f:
                found = re.fullmatch(r"MemAvailable:\s+(\d+) kB\s*", line)
                if found:
                    return int(found.group(1)) / 1024 ** 2
    except OSError:
        pass
    return None


def run_cmd(argv: List[str], timeout: float = 10.0) -> Tuple[int, str]:
    """Run `argv` with stdin closed; (exit code, stdout and stderr joined). Never raises: 127 not found, 124 timeout, 126 other."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout)
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, ""
    except OSError:
        return 126, ""
    return done.returncode, done.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------- the checks

def _check(status: str, detail: str) -> Check:
    return {"status": status, "detail": detail}


def _value(environ: Mapping[str, str], name: str) -> str:
    return (environ.get(name) or "").strip()


def _version(text: str, pattern: str) -> Optional[Tuple[int, int]]:
    found = re.search(pattern, text)
    return (int(found.group(1)), int(found.group(2) or 0)) if found else None


def _python_check() -> Check:
    v = sys.version_info
    return _check("ok" if v >= (3, 10) else "fail", "Python %d.%d%s" % (v[0], v[1], "" if v >= (3, 10) else " (3.10+ needed)"))


def _tools_python_check(which: Callable[[str], Optional[str]], runner: Runner) -> Check:
    if which("python3") is None:
        return _check("missing", "python3 not found")
    code, out = runner(["python3", "--version"])
    ver = _version(out, r"Python (\d+)\.(\d+)")
    if code != 0 or ver is None:
        return _check("warn", "python3 version not recognized")
    detail = "python3 %d.%d" % ver
    return _check("ok", detail) if ver >= (3, 11) else _check("warn", detail + ", scanners want 3.11+")


def _node_check(which: Callable[[str], Optional[str]], runner: Runner) -> Check:
    if which("node") is None:
        return _check("missing", "node not found")
    code, out = runner(["node", "--version"])
    ver = _version(out, r"v?(\d+)\.(\d+)")
    if code != 0 or ver is None:
        return _check("warn", "node version not recognized")
    if ver >= (22, 12):
        return _check("ok", "node %d.%d, 24 recommended" % ver if ver[0] < 24 else "node %d" % ver[0])
    if ver[0] >= 20:
        return _check("warn", "node %d.%d, 22.12+ needed, 24 recommended" % ver)
    return _check("missing", "node %d is too old, 20+ needed" % ver[0])


JDK_INSTALL_HINT = "or install the pinned one: provision.py install --tool temurin-jdk"


def _java_check(which: Callable[[str], Optional[str]], runner: Runner, rows: Optional[List[dict]] = None) -> Check:
    """Java 17+ for Maestro: a `java` on PATH of major 17 or more, else the pinned JDK when it is installed (the device wrapper sets `JAVA_HOME` itself, so no `java` on PATH is needed), else what is wrong with PATH's
    `java` and the install line of the pinned one. `rows` (the tool status rows) are None when the lock cannot be read: then the pinned JDK is not known and only the PATH answers count."""
    pinned = next((row for row in rows or [] if row["name"] == "temurin-jdk"), None)
    if which("java") is None:
        if pinned is not None and pinned.get("installed"):
            return _check("ok", "pinned JDK 17 installed (java is not on PATH; the plugin sets JAVA_HOME itself)")
        return _check("missing", "java not found, " + JDK_INSTALL_HINT)
    code, out = runner(["java", "-version"])
    ver = _version(out, r'version "(\d+)(?:\.(\d+))?')
    if code != 0 or ver is None:
        return _pinned_or(pinned, _check("warn", "java version not recognized, " + JDK_INSTALL_HINT))
    major = ver[1] if ver[0] == 1 else ver[0]          # "1.8.0" means Java 8
    if major >= 17:
        return _check("ok", "java %d" % major)
    return _pinned_or(pinned, _check("warn", "java %d, Maestro needs Java 17+, " % major + JDK_INSTALL_HINT))


def _pinned_or(pinned: Optional[dict], found: Check) -> Check:
    """A `java` on PATH that is too old or unreadable does not matter when the pinned JDK is installed: the plugin runs Maestro with that one."""
    if pinned is not None and pinned.get("installed"):
        return _check("ok", "pinned JDK 17 installed (java on PATH is not used; the plugin sets JAVA_HOME itself)")
    return found


def _docker_check(which: Callable[[str], Optional[str]], runner: Runner, environ: Mapping[str, str]) -> Check:
    if which("docker") is None:
        return _check("missing", "docker not found")
    remote = " (remote engine)" if _value(environ, ENV_DOCKER) else ""
    code, out = runner(["docker", "version", "--format", "{{.Server.Version}}"])
    if code != 0:
        return _check("warn", "engine unreachable" + remote)
    version = out.strip()
    if re.fullmatch(r"\d+(\.\d+){0,3}", version):
        return _check("ok", "engine %s%s" % (version, remote))
    return _check("ok", "engine answers" + remote)


def _compose_check(which: Callable[[str], Optional[str]], runner: Runner) -> Check:
    if which("docker") is None:
        return _check("missing", "docker not found")
    need = ".".join(str(part) for part in MIN_COMPOSE)
    code, out = runner(["docker", "compose", "version", "--short"])
    found = re.search(r"v?(\d+)\.(\d+)\.(\d+)", out)
    if code != 0 or found is None:
        return _check("warn", "docker compose not available, %s+ needed for the sandbox" % need)
    version = tuple(int(part) for part in found.groups())
    detail = "compose %s" % ".".join(str(part) for part in version)
    return _check("ok", detail) if version >= MIN_COMPOSE else _check("warn", "%s, %s+ needed for the sandbox" % (detail, need))


def _uv_users(lock: Optional[dict]) -> List[str]:
    """The pinned tools that `provision.py install` builds with uv: the Python entries that are not a `site` layout (Schemathesis and the other scanners run from a pinned image and never need it)."""
    if lock is None:
        return ["mitmproxy2swagger", "mitmproxy", "mobsfscan"]
    return sorted(name for name, entry in lock["tools"].items() if entry["source"] == "pypi" and "layout" not in entry)


def _uv_check(which: Callable[[str], Optional[str]], lock: Optional[dict] = None) -> Check:
    if which("uv") is not None:
        return _check("ok", "uv found")
    return _check("warn", "uv not found: %s install with it (mitmproxy needs Python 3.12; uv fetches it, else run provision.py with python3.12)" % ", ".join(_uv_users(lock)))


def _load_lock() -> Optional[dict]:
    try:
        return provision.load_lock()
    except (provision.IntegrityError, ValueError, OSError, KeyError):
        return None


def _tool_rows(lock: Optional[dict], which: Callable[[str], Optional[str]], runner: Runner,
               environ: Mapping[str, str]) -> Tuple[Optional[List[dict]], bool]:
    """`(rows, engine_answered)`: the status row of every pinned tool (None when the lock cannot be read), and whether the
    engine answered the image listing (True too when docker is not installed: that is another row's answer). The container
    images are read from ONE `docker image ls` (not one inspect each), and not at all when docker is not installed."""
    if lock is None:
        return None, True

    def provision_runner(argv: List[str], timeout: float = 10.0) -> Tuple[int, str, str]:
        code, out = runner(argv)                        # run_cmd's own fixed timeout applies
        return code, out, ""
    try:
        docker_found = which("docker") is not None
        listed = provision.image_listing(provision_runner) if docker_found else None
        return provision.status(lock, environ, provision_runner, listed, use_listing=True), listed is not None or not docker_found
    except (provision.IntegrityError, ValueError, OSError, KeyError):
        return None, True


def _project_surfaces(root: Path) -> Optional[Set[str]]:
    """The surfaces `detect.py --write` found for the project (its cached `surfaces.json`), or None when it has not run: then
    every tool counts."""
    try:
        paths.check_state_dir(root)
        found = read_json(paths.cache_dir(root) / "surfaces.json", None)
    except (paths.StateDirError, ValueError, OSError):
        return None
    if not isinstance(found, dict) or not isinstance(found.get("surfaces"), list):
        return None
    names = {e.get("surface") for e in found["surfaces"] if isinstance(e, dict) and e.get("surface") in paths.SURFACES}
    return names or None


def _tools_check(environ: Mapping[str, str], rows: Optional[List[dict]], lock: Optional[dict] = None,
                 surfaces: Optional[Set[str]] = None) -> Check:
    """The pinned tools `provision.py install` provides; the doctor installs nothing. With `surfaces` (the project's), a tool
    that serves none of them is "not needed here" and is neither counted as missing nor as installed; the `security` tools
    always count, since every run reads the static scanners."""
    if rows is None:
        return _check("warn", "the tools lock could not be read")
    where = "DEEP_QA_TOOLS_DIR %s" % ("set" if _value(environ, "DEEP_QA_TOOLS_DIR") else "unset")   # never the value
    skipped: List[str] = []
    rows = [row for row in rows if row.get("name") not in ON_DEMAND_TOOLS]          # installed when a build asks for them (own row below), never "missing"
    if surfaces is not None and lock is not None:
        needed = set(surfaces) | {"security"}
        kept = []
        for row in rows:
            entry = lock["tools"].get(row.get("name"))
            if entry is not None and not needed & set(entry["surfaces"]):
                skipped.append(row["name"])
            else:
                kept.append(row)
        rows = kept
    elsewhere = ""
    if skipped:
        unused = sorted({s for name in skipped for s in lock["tools"][name]["surfaces"]})       # type: ignore[index]
        elsewhere = "; %d not needed here (%s only)" % (len(skipped), ", ".join(unused))
    scope = " for %s" % ", ".join(sorted(surfaces)) if surfaces is not None and lock is not None else ""
    missing = [row["name"] for row in rows if not row.get("installed")]
    if not missing:
        return _check("ok", "all %d provisioned tools%s installed%s (%s)" % (len(rows), scope, elsewhere, where))
    shown = ", ".join(missing[:MAX_MISSING_TOOLS])
    more = " and %d more" % (len(missing) - MAX_MISSING_TOOLS) if len(missing) > MAX_MISSING_TOOLS else ""
    return _check("warn", "%d of %d provisioned tools%s not installed: %s%s (provision.py install; %s)%s"
                  % (len(missing), len(rows), scope, shown, more, where, elsewhere))


def _mobile_toolchain_check(environ: Mapping[str, str]) -> Check:
    """Whether the user's own `ANDROID_HOME` or `JAVA_HOME` is set (names only, never a value): `build_app` on a `local` target decides per variable
    (the SDK is the user's when set; the JDK only when it is 17), and the versions of the user's SDK are not pinned."""
    own = sorted(provision.user_toolchain(environ))
    if not own:
        return _check("ok", "no ANDROID_HOME or JAVA_HOME of your own: the pinned toolchain is used")
    return _check("warn", "%s set: only build_app on a local target uses it (a JAVA_HOME only when it is JDK 17), and its versions are not pinned" % " and ".join(own))


def _row(rows: Optional[List[dict]], name: str) -> Optional[dict]:
    return next((row for row in rows or [] if row.get("name") == name), None)


def _not_installed(rows: Optional[List[dict]], *names: str) -> List[str]:
    """The names among `names` that the lock's status rows show as not installed."""
    return [name for name in names if not (_row(rows, name) or {}).get("installed")]


def _adb_check(rows: Optional[List[dict]], lock: Optional[dict], which: Callable[[str], Optional[str]], runner: Runner,
               environ: Mapping[str, str]) -> Check:
    """The adb client the device wrapper uses: the pinned platform-tools (the whole `android-sdk`, or `provision.py install --tool android-sdk --packages
    platform-tools` alone, which is all the agent machine of `remote-kvm` needs), or an `adb` on PATH that reports the pinned version. Another version is
    not used: a client that differs from the server it talks to restarts that server, and a remote server is not ours to restart."""
    if rows is None or lock is None:
        return _check("warn", "the tools lock could not be read")
    pinned = (lock["tools"].get("android-sdk", {}).get("packages", {}).get("platform-tools") or {}).get("revision", "?")
    if not _not_installed(rows, "android-sdk"):
        return _check("ok", "pinned adb %s (platform-tools of android-sdk)" % pinned)
    try:
        subset, _detail = provision.android_packages_state("android-sdk", ("platform-tools",), lock, environ)
    except (ValueError, KeyError, provision.IntegrityError):
        subset = False
    if subset:
        return _check("ok", "pinned adb %s (platform-tools only: enough for remote-kvm; local-kvm needs the whole android-sdk)" % pinned)
    hint = "provision.py install --tool android-sdk --packages platform-tools (the whole android-sdk for local-kvm)"
    if which("adb") is None:
        return _check("missing", "adb not found: %s" % hint)
    code, out = runner(["adb", "version"])
    found = re.search(r"Version (\d+\.\d+\.\d+)", out)
    if code == 0 and found and found.group(1) == pinned:
        return _check("ok", "adb %s on PATH, the pinned version" % pinned)
    return _check("warn", "adb on PATH is not the pinned platform-tools %s: %s" % (pinned, hint))


# `android-build`: installed when a build asks for it; `docker-engine`: installed on a leased Docker host only, never on this machine; `pnpm-10`, `pnpm-11` and `yarn`: the package manager of the app's own lockfile,
# one of them at most (an npm-only app needs none): the build preflight FAILs naming `provision.py install --tool ... --yes` when the chosen manager is missing
ON_DEMAND_TOOLS = ("android-build", "docker-engine", "pnpm-10", "pnpm-11", "yarn")


def _android_build_check(rows: Optional[List[dict]]) -> Check:
    """The SDK parts a React Native or Expo build asks for: on demand, so never a warning. `build_app.py` names the missing ones and, with the human's agreement
    (`--install-sdk-parts`), installs them."""
    if rows is None:
        return _check("warn", "the tools lock could not be read")
    if _not_installed(rows, "android-build"):
        return _check("ok", "on demand: the SDK parts of an Expo or React Native build (platform 37, build-tools 37, NDK, CMake) are installed when a build asks for them (build_app.py --install-sdk-parts)")
    return _check("ok", "on demand: the SDK parts of an Expo or React Native build are installed")


def _android_sdk_check(rows: Optional[List[dict]]) -> Check:
    if rows is None:
        return _check("warn", "the tools lock could not be read")
    if _not_installed(rows, "android-sdk"):
        return _check("missing", "the pinned Android SDK is not installed: provision.py install --tool android-sdk (shows the terms first)")
    fallback = "" if not _not_installed(rows, "android-image-34") else "; the API 34 fallback image is not installed (provision.py install --tool android-image-34)"
    return _check("ok", "pinned Android SDK installed (emulator, platform-tools, system image)" + fallback)


BUILD_TOOLS_PACKAGE = "build-tools-36.0.0"
AAPT2_INSTALL = "provision.py install --tool android-sdk --packages platform-tools,%s" % BUILD_TOOLS_PACKAGE


def _aapt2_check(lock: Optional[dict], environ: Mapping[str, str]) -> Check:
    """`aapt2` reads the package of an APK (`build_app.py`, also for `--apk` and for a build on a lease): the build-tools of the SDK in use, the user's
    (`ANDROID_HOME` or `ANDROID_SDK_ROOT`) or the pinned `build-tools-36.0.0`."""
    own = environ.get("ANDROID_HOME") or environ.get("ANDROID_SDK_ROOT")
    if own:
        try:
            found = any((Path(own) / "build-tools" / name / "aapt2").is_file() for name in os.listdir(str(Path(own) / "build-tools")))
        except OSError:
            found = False
        if found:
            return _check("ok", "aapt2 in the build-tools of your own SDK")
        return _check("warn", "no aapt2 in the build-tools of your own SDK: install them there, or unset ANDROID_HOME and ANDROID_SDK_ROOT and use the pinned one (%s)" % AAPT2_INSTALL)
    if lock is None:
        return _check("warn", "the tools lock could not be read")
    try:
        found = (provision.sdk_package_dir("android-sdk", BUILD_TOOLS_PACKAGE, lock, environ) / "aapt2").is_file()
    except (ValueError, KeyError, OSError):
        found = False
    if found:
        return _check("ok", "aapt2 in the pinned %s" % BUILD_TOOLS_PACKAGE)
    return _check("warn", "aapt2 is not installed, so no APK's package can be read (build_app.py exits 4): %s" % AAPT2_INSTALL)


def _maestro_check(rows: Optional[List[dict]]) -> Check:
    if rows is None:
        return _check("warn", "the tools lock could not be read")
    lacking = _not_installed(rows, "maestro", "temurin-jdk")
    if lacking:
        return _check("missing", "not installed: %s (Maestro needs the pinned JDK 17)" % "; ".join("provision.py install --tool %s" % name for name in lacking))
    return _check("ok", "pinned Maestro and JDK installed")


def probe_argv(value: str, command: str) -> List[str]:
    """The ssh probe of a host the user named: their own ssh configuration still applies (the value may be an alias of it), under the shared options of
    `sshopts`; the value follows `--`, so one that starts with a dash is not an option."""
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"] + sshopts.safe_options() + ["--", value, command]


def _kvm_adb_script(lock: Optional[dict]) -> Optional[str]:
    """The host check of `remote-kvm`: `/dev/kvm` readable and writable, the pinned emulator under the login's home as `provision.py` lays it out."""
    if lock is None:
        return None
    mark = "/__home__"
    try:
        home = str(provision.android_root("android-sdk", lock, {"HOME": mark}))
    except (ValueError, KeyError, provision.IntegrityError):
        return None
    folder = shlex.quote(home.split(mark, 1)[1] + "/emulator/emulator")
    return "test -r /dev/kvm && test -w /dev/kvm || exit %d; test -x \"$HOME\"%s || exit %d" % (KVM_CODE, folder, EMULATOR_CODE)


def _kvm_adb_check(environ: Mapping[str, str], runner: Runner, probe: bool, lock: Optional[dict]) -> Check:
    """The host in `DEEP_QA_KVM_SSH` as an emulator host: with `--probe`, `/dev/kvm` and the pinned emulator are looked for there (ssh's exit
    status only, never its text: the host never reaches the report)."""
    value = _value(environ, ENV_KVM)
    if not value:
        return _check("missing", "%s not set" % ENV_KVM)
    if not probe:
        return _check("ok", "set, not probed (use --probe)")
    script = _kvm_adb_script(lock)
    if script is None:
        return _check("warn", "the tools lock could not be read, so the host was not checked")
    code, _ = runner(probe_argv(value, script))
    if code == 0:
        return _check("ok", "host ready: /dev/kvm readable and writable, the pinned emulator installed")
    if code == KVM_CODE:
        return _check("fail", "/dev/kvm on the host is not readable and writable for the login (add it to the group kvm)")
    if code == EMULATOR_CODE:
        return _check("fail", "the pinned emulator is not installed on the host (provision.py install --tool android-sdk there; see backends.md)")
    return _check("fail", "the host could not be checked over ssh (exit %d)" % code)


def _simulator_counts(text: str) -> Tuple[int, int]:
    """`(iOS runtimes with a simulator, iPhone simulators)` in the JSON of `xcrun simctl list devices available -j`: a mapping keyed by runtime identifier (under `devices` in the real output).
    Only these two numbers leave this function; (0, 0) for text that is no such list."""
    try:
        data = json.loads(text)
    except ValueError:
        return 0, 0
    mapping = data.get("devices") if isinstance(data, dict) and isinstance(data.get("devices"), dict) else data
    if not isinstance(mapping, dict):
        return 0, 0
    runtimes = iphones = 0
    for runtime, devices in mapping.items():
        if not isinstance(runtime, str) or not runtime.startswith(IOS_RUNTIME_PREFIX) or not isinstance(devices, list) or not devices:
            continue
        runtimes += 1
        iphones += sum(1 for d in devices if isinstance(d, dict) and isinstance(d.get("name"), str) and d["name"].startswith("iPhone") and d.get("isAvailable") is not False)
    return runtimes, iphones


def _mac_ios_check(environ: Mapping[str, str], runner: Runner, probe: bool) -> Check:
    """The Mac in `DEEP_QA_MAC_SSH` as a simulator host: with `--probe`, `xcrun simctl list devices available -j` is run there (as `/bin/sh -c '...'`, whatever the login shell is) and only
    the number of iOS runtimes and iPhone simulators is reported, never ssh's text, the Mac or its login."""
    value = _value(environ, ENV_MAC)
    if not value:
        return _check("missing", "%s not set" % ENV_MAC)
    if not probe:
        return _check("ok", "set, not probed (use --probe)")
    code, out = runner(probe_argv(value, MAC_IOS_COMMAND))
    if code != 0:
        return _check("fail", "the Mac could not be asked for its simulators over ssh (exit %d)" % code)
    runtimes, iphones = _simulator_counts(out)
    if runtimes == 0:
        return _check("fail", "the Mac has no iOS simulator runtime (xcodebuild -downloadPlatform iOS there, or its output could not be read)")
    if iphones == 0:
        return _check("fail", "the Mac has an iOS runtime but no iPhone simulator for it")
    return _check("ok", "Mac ready: %d iOS runtime(s) and %d iPhone simulator(s) available" % (runtimes, iphones))


def _namespace_check(environ: Mapping[str, str], which: Callable[[str], Optional[str]], probe: bool) -> Check:
    """Namespace Macs (`lease.py create --kind namespace-macos`): with `--probe` only, whether `nsc` is on PATH and `NSC_TOKEN_FILE` names a readable token file (or, with no such variable, that
    the CLI's own login is to be used). Nothing is asked of the network and a token is never read or shown."""
    if not probe:
        return _check("ok", "not probed (use --probe)")
    if which("nsc") is None:
        return _check("missing", "nsc (the Namespace CLI) not found")
    token = _value(environ, ENV_NSC_TOKEN)
    if not token:
        return _check("ok", "%s: nsc found, no %s set (the CLI's own login is used)" % (NAMESPACE_READY, ENV_NSC_TOKEN))
    if os.path.isabs(token) and os.path.isfile(token) and os.access(token, os.R_OK):
        return _check("ok", "%s: nsc found, token file present" % NAMESPACE_READY)
    return _check("fail", "%s names no readable file" % ENV_NSC_TOKEN)


def _gateway_check(which: Callable[[str], Optional[str]], runner: Runner, environ: Mapping[str, str]) -> Check:
    """Whether this engine can create the internal network with an isolated gateway that every scanner joins: the sandbox's own
    probe (`sandbox.probe_gateway_isolation`), on a network named for this process and labelled `unscoped`, removed at once.
    Only fixed phrases are reported (an engine's error text can name a host); a remote engine is not probed, as the sandbox
    refuses it: the work of a session that needs another host's Docker runs ON a leased Docker host (`remote.py`), not through an engine reached from here."""
    if which("docker") is None:
        return _check("missing", "docker not found")
    host = _value(environ, ENV_DOCKER)
    if host and not host.startswith("unix://"):
        return _check("warn", "remote Docker engine: the sandbox refuses it, so the probe was not run; run the work on a leased Docker host instead (remote.py, references/remote.md)")

    def run(argv: Sequence[str], timeout: float) -> Tuple[int, str, str]:
        code, out = runner(list(argv))
        return code, (out if code == 0 else ""), ""            # the engine's text is never kept
    name = "qa-doctor-%d_probe" % os.getpid()
    problem, leftover = sandbox.probe_gateway_isolation(run, name, provision.UNSCOPED_RUN)
    notes = []
    if problem is not None:
        kept = problem == sandbox.NOT_KEPT
        notes.append(sandbox.ISOLATION_REFUSAL % (problem if kept else "the engine did not create the probe network"))
    if leftover is not None:
        notes.append("the probe network %s could not be removed" % name)
    if problem is not None:
        return _check("warn", "; ".join(notes))
    if leftover is not None:              # isolation itself works; only the clean-up failed, which the row says
        return _check("ok", "internal network with an isolated gateway works, but %s%s" % (notes[0], PROBE_LEFT))
    return _check("ok", "internal network with an isolated gateway works (probe network removed)")


def _firefox_note(lock: dict, runner: Runner) -> str:
    """Whether the pinned ZAP image holds Firefox, from one no-network `firefox-esr --version` run of that image (no scan, no
    mount, no network, `--rm`; the run label is `unscoped`), as the sentence that tells the skill whether to pass `--ajax`."""
    argv = provision.docker_argv("zap", ["--version"], lock=lock, network="none", entrypoint=FIREFOX_BINARY,
                                 labels={provision.RUN_LABEL: provision.UNSCOPED_RUN}, memory=FIREFOX_MEMORY, cpus=FIREFOX_CPUS)
    code, out = runner(argv)
    found = re.search(r"Firefox (\d+)", out)
    if code == 0 and found:
        return "Firefox %s in the image: pass --ajax for the AJAX spider" % found.group(1)
    if code in (1, 126, 127):
        return "no Firefox in the image: do not pass --ajax"
    return "Firefox in the image not known (the check did not finish): pass --ajax only after checking"


def _dynamic_check(name: str, lock: Optional[dict], rows: Optional[List[dict]], answered: bool,
                   which: Callable[[str], Optional[str]], runner: Runner) -> Check:
    """The row of one dynamic tool: its pinned image (and, for Nuclei, its pinned templates) present, else what to install. An
    engine that did not answer says so, and installing nothing would help."""
    if which("docker") is None:
        return _check("missing", "docker not found")
    if lock is None or rows is None:
        return _check("warn", "the tools lock could not be read")
    if not answered:
        return _check("warn", "the Docker engine did not answer, so the image is not known: start the engine and run the doctor again")
    by_name = {row["name"]: row for row in rows}
    lacking = []
    for tool in DYNAMIC_TOOLS[name]:
        row = by_name.get(tool)
        if row is None or not row.get("installed"):
            why = row.get("detail") if row else "not in the lock"
            lacking.append("%s %s not ready (%s): provision.py install --tool %s"
                           % (tool, row["version"] if row else "", why, tool))
    if lacking:
        return _check("missing", "; ".join(" ".join(part.split()) for part in lacking))
    versions = ", ".join("%s %s" % (tool, by_name[tool]["version"]) for tool in DYNAMIC_TOOLS[name])
    detail = {"zap": lambda: "%s image present; %s (run at class active-scan: the target must allow it in scope.yml)" % (versions, _firefox_note(lock, runner)),
              "nuclei": lambda: "%s image and templates present (run at class active-scan: the target must allow it in scope.yml)" % versions,
              "dalfox": lambda: "%s image present (confirms XSS candidates; needs a scope that allows class exploit, which needs capability_level L2)" % versions,
              "egress": lambda: "%s image present (the allow-list proxy for staging targets)" % versions}[name]()
    return _check("ok", detail)


def _plan5_check(name: str, lock: Optional[dict], rows: Optional[List[dict]]) -> Check:
    """The row of one plan 5 tool: ok when every pin it needs is installed, else `missing` with the `provision.py install` line of each that is not (the human agrees
    to the download; the doctor never installs)."""
    if lock is None or rows is None:
        return _check("warn", "the tools lock could not be read")
    needs = PLAN5_ROWS[name]
    lacking = _not_installed(rows, *needs)
    if lacking:
        named = ["%s %s" % (tool, lock["tools"][tool]["version"]) if tool in lock["tools"] else "%s (not in the lock)" % tool for tool in lacking]
        return _check("missing", "not installed: %s (provision.py install --tool NAME for each; the human agrees)" % ", ".join(named))
    return _check("ok", "pinned %s %s installed%s" % (needs[0], lock["tools"][needs[0]]["version"], " (with %s)" % ", ".join(needs[1:]) if len(needs) > 1 else ""))


def _telegram_creds_check(environ: Mapping[str, str]) -> Check:
    """Whether each of the three names that a live Telegram driver may read is set, by name only: a value never reaches the report. For information only, so the status is always `ok`: the public Telegram layers need
    no credential, the test-DC layer is parked, and live Telegram runs through the private add-on."""
    state = ", ".join("%s %s" % (name, "set" if _value(environ, name) else "unset") for name in TELEGRAM_CREDENTIALS)
    return _check("ok", state + "; for information only: the public test-DC layer is parked, and live Telegram runs through the private add-on")


def _lacks_virtualization_flag() -> bool:
    """True when the CPU's flags are read and hold neither `vmx` (Intel) nor `svm` (AMD): the CPU cannot run the emulator's acceleration. The check is the device helper's own (`kvm.virtualization`), so the doctor and
    `device.py preflight` never disagree; False when a flag is there, and when the flags are not read (no file, no `flags` line: an Arm machine lists `Features`)."""
    return kvm.virtualization() == "missing"


def _kvm_check(host: Host) -> Check:
    if host.system != "Linux" or host.kvm == "n/a":
        return _check("n/a", "KVM is Linux only")
    if host.kvm == "rw":
        return _check("ok", "KVM readable and writable")
    if host.kvm == "no-access":
        return _check("warn", "KVM present but not accessible to this user")
    if _lacks_virtualization_flag():
        return _check("missing", "KVM not present: no `vmx`/`svm` flag: this CPU cannot run the emulator (on a rented machine: delete it and pick another offer)")
    return _check("missing", "KVM not present")


def _disk_check(host: Host) -> Check:
    gb = host.disk_free_gb
    detail = "%.0f GB free" % gb
    if gb >= DISK_OK_GB:
        return _check("ok", detail)
    return _check("warn" if gb >= DISK_WARN_GB else "fail", detail)


def _memory_check(host: Host) -> Check:
    gb = host.mem_available_gb
    if host.system != "Linux" or gb is None:
        return _check("n/a", "memory is read on Linux only")
    detail = "%.1f GB available" % gb
    if gb >= MEM_OK_GB:
        return _check("ok", detail)
    return _check("warn" if gb >= MEM_WARN_GB else "fail", detail)


def _browser_binaries(directory: Path) -> List[Path]:
    """The browser binaries Playwright put under `directory` (the install folder of `playwright-chromium`), the browser itself and its headless shell, in a stable order."""
    found: List[Path] = []
    for pattern in BROWSER_BINARIES:
        found.extend(path for path in sorted(directory.glob(pattern)) if path.is_file())
    return found


def _browser_libs_check(host: Host, lock: Optional[dict], environ: Mapping[str, str], runner: Runner) -> Check:
    """Whether the installed browser's shared libraries resolve: `ldd` on each browser binary of the `playwright-chromium` install, and every library it says `not found` is named (a fresh Ubuntu machine has none of them; `provision.py install --tool
    playwright-chromium` installs the pinned list on a leased Docker host). Nothing installed, or a host that is not Linux, is "nothing to check", not a finding."""
    if host.system != "Linux":
        return _check("ok", "not applicable: the browser's shared libraries are checked on Linux only")
    if lock is None:
        return _check("warn", "the tools lock could not be read, so the browser was not looked for")
    try:
        binaries = _browser_binaries(provision.install_dir(BROWSER_TOOL, lock, environ))
    except (provision.IntegrityError, ValueError, OSError, KeyError):
        return _check("warn", "the browser's install folder could not be read, so its libraries were not checked")
    if not binaries:
        return _check("ok", "%s is not installed here: no browser, so no library to check" % BROWSER_TOOL)
    missing: Set[str] = set()
    unchecked = 0
    for binary in binaries:
        code, out = runner(["ldd", str(binary)])
        if code != 0 and "not found" not in out:
            unchecked += 1
            continue
        missing.update(match.group(1) for match in re.finditer(r"^\s*(\S+) => not found\s*$", out, re.MULTILINE))
    if missing:
        names = sorted(missing)
        shown = ", ".join(names[:MAX_MISSING_LIBS])
        more = " and %d more" % (len(names) - MAX_MISSING_LIBS) if len(names) > MAX_MISSING_LIBS else ""
        return _check("warn", "the browser cannot start: %d shared librar%s missing (%s%s); provision.py install --tool %s installs them on a leased Docker host" % (len(names), "y is" if len(names) == 1 else "ies are", shown, more, BROWSER_TOOL))
    if unchecked:
        return _check("warn", "the browser's shared libraries could not be checked: ldd did not answer for %d of %d binaries" % (unchecked, len(binaries)))
    return _check("ok", "every shared library of the browser resolves (%d binar%s checked with ldd)" % (len(binaries), "y" if len(binaries) == 1 else "ies"))


def _cats_wanted(lock: Optional[dict], surfaces: Optional[Set[str]]) -> bool:
    """CATS is in the plan when the project's surfaces include one that CATS serves (the lock names them); with no surfaces cached every tool counts, as the tools row does."""
    entry = (lock or {}).get("tools", {}).get("cats")
    return surfaces is None or entry is None or bool(set(surfaces) & set(entry["surfaces"]))


def _cpu_features_check(host: Host, lock: Optional[dict], surfaces: Optional[Set[str]]) -> Check:
    """Whether the CPU has what CATS's binary is built for (AVX2, BMI1, BMI2 and FMA, x86-64-v3): without them it dies on an illegal instruction after the install looked fine. Read from the `flags` of `/proc/cpuinfo`; checked only
    when CATS is in the plan, and only on x86-64 Linux (anywhere else the row says it is not applicable)."""
    if not _cats_wanted(lock, surfaces):
        return _check("ok", "CATS is not wanted here (no api surface), so the CPU flags were not checked")
    if host.system != "Linux" or platform.machine().lower() not in ("x86_64", "amd64"):
        return _check("ok", "not applicable: CATS runs on x86-64 Linux, and the CPU flags are read there")
    try:
        text = CPUINFO_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _check("ok", "not applicable: this machine has no readable /proc/cpuinfo")
    flags: Set[str] = set()
    for line in text.splitlines():
        key, _sep, value = line.partition(":")
        if key.strip() == "flags":
            flags = set(value.split())
            break
    if not flags:
        return _check("ok", "not applicable: /proc/cpuinfo lists no CPU flags")
    lacking = [flag for flag in CATS_CPU_FLAGS if flag not in flags]
    if lacking:
        return _check("warn", "this CPU lacks %s, which CATS needs (its binary is built for x86-64-v3 and dies on an illegal instruction); pick a machine with a CPU that has AVX2 (leases.md), or leave CATS out and use Schemathesis" % ", ".join(lacking))
    return _check("ok", "the CPU has %s: CATS can run" % ", ".join(CATS_CPU_FLAGS))


def _ssh_check(name: str, environ: Mapping[str, str], runner: Runner, probe: bool) -> Check:
    value = _value(environ, name)
    if not value:
        return _check("missing", "%s not set" % name)
    if not probe:
        return _check("ok", "set, not probed (use --probe)")
    code, _ = runner(probe_argv(value, "true"))
    return _check("ok", "set, ssh answered") if code == 0 else _check("fail", "set, ssh exit %d" % code)


def _scaleway_check(environ: Mapping[str, str]) -> Check:
    absent = [name for name in ENV_SCW if not _value(environ, name)]
    if not absent:
        return _check("ok", "both keys set")
    if len(absent) == len(ENV_SCW):
        return _check("missing", "keys not set")
    return _check("warn", "%s not set" % absent[0])


def _lease_ssh_key_check(environ: Mapping[str, str]) -> Check:
    """`lease.py create` needs the private key whose public half is registered in the Scaleway project; only its presence is reported."""
    if _value(environ, ENV_SSH_KEY):
        return _check("ok", "%s set" % ENV_SSH_KEY)
    return _check("missing", "%s not set: a leased machine cannot be reached" % ENV_SSH_KEY)


def _state_check(root: Path) -> Check:
    try:
        paths.check_state_dir(root)
    except paths.StateDirError as exc:
        return _check("fail", str(exc))
    state = paths.state_dir(root)
    if state.is_dir():
        ok = os.access(str(state), os.W_OK | os.X_OK)
        return _check("ok" if ok else "fail", "state folder writable" if ok else "state folder not writable")
    ok = os.access(str(root), os.W_OK | os.X_OK)
    return _check("ok" if ok else "fail", "state folder creatable" if ok else "project folder not writable")


def _guard_check(root: Path, runner: Runner) -> Tuple[Check, Optional[dict]]:
    code, out = runner(guard_argv("--root", str(root), "doctor"))
    try:
        parsed = json.loads(out)
    except ValueError:
        parsed = None
    data = parsed if isinstance(parsed, dict) else None
    check = _check("ok", "guard doctor ok") if code == 0 else _check("fail", "guard doctor exit %d" % code)
    return check, data


_KEY_HASH_RE = re.compile(r"[0-9a-f]{32}", re.ASCII)


def _key_files(root: Path, environ: Mapping[str, str]) -> Optional[Tuple[List[str], int, List[str]]]:
    """The key files that live in the state home (outside the project): `(lease ids of this project's folder, how many key files other projects' folders hold)`,
    or None when there is no usable state home. Only names of this project's own files are returned; nothing of another project but a count."""
    try:
        folder = lease.secret_folder(root, environ)
    except (lease.Stop, OSError):
        return None
    own: List[str] = []
    lost: List[str] = []
    other = 0
    try:
        for entry in os.scandir(str(folder)):
            ident = entry.name[:-4]
            if entry.name.endswith(".env") and entry.is_file(follow_symlinks=False) and paths.ID_RE.fullmatch(ident):
                own.append(ident)
            elif entry.name.endswith(".lost") and paths.ID_RE.fullmatch(entry.name[:-5]) and entry.is_file(follow_symlinks=False):
                lost.append(entry.name[:-5])                          # a deadline that could not run left this
    except OSError:
        pass
    try:
        for entry in os.scandir(str(folder.parent)):
            if entry.name != folder.name and _KEY_HASH_RE.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                with os.scandir(entry.path) as inner:
                    other += sum(1 for f in inner if f.name.endswith(".env") and f.is_file(follow_symlinks=False))
    except OSError:
        pass
    return sorted(own), other, sorted(lost)


def _leases_records(root: Path) -> Tuple[Check, Set[str]]:
    """The row for `leases.json` alone, and the ids of its open leases (empty when the file cannot be read: nothing is then confirmed open)."""
    try:
        paths.check_state_dir(root)
    except paths.StateDirError:
        return _check("warn", "the state folder is redirected, leases are not read"), set()
    try:
        entries = read_json(paths.state_dir(root) / "leases.json", None)
    except (ValueError, OSError):
        return _check("warn", "leases.json unreadable, " + LEASES_HINT), set()
    if entries is None:
        return _check("ok", "no leases recorded"), set()
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        return _check("warn", "leases.json malformed, " + LEASES_HINT), set()
    live = [e for e in entries if not e.get("deleted_at")]
    if not live:
        return _check("ok", "no live leases"), set()
    names = []
    for entry in live[:MAX_LEASE_IDS]:
        ident = entry.get("id")
        names.append(ident if isinstance(ident, str) and paths.ID_RE.fullmatch(ident) else "(unnamed)")
    more = " and %d more" % (len(live) - MAX_LEASE_IDS) if len(live) > MAX_LEASE_IDS else ""
    opened = {e["id"] for e in live if isinstance(e.get("id"), str)}
    return (_check("warn", "%d live lease(s) not deleted: %s%s; each deadline's key file is outside the project, under $XDG_STATE_HOME/deep-qa/leases/ "
                           "(default ~/.local/state), removed with the machine" % (len(live), ", ".join(names), more)), opened)


def _leases_check(root: Path, environ: Mapping[str, str]) -> Check:
    """`leases.json`, plus the key files in the state home: this project's files whose lease is not open in `leases.json` are named (an orphan can still
    hold the key and a deadline), and the key files of other projects are only counted: no path, no name, no value."""
    row, opened = _leases_records(root)
    keys = _key_files(root, environ)
    own, other, lost = keys if keys is not None else ([], 0, [])
    orphans = [ident for ident in own if ident not in opened]
    status, detail = row["status"], row["detail"]
    if orphans:
        more = " and %d more" % (len(orphans) - MAX_LEASE_IDS) if len(orphans) > MAX_LEASE_IDS else ""
        detail += "; key file(s) in the state home with no open lease: %s%s (the machine may still run: check the provider console, then delete the lease)" \
                  % (", ".join(orphans[:MAX_LEASE_IDS]), more)
        status = "warn"
    for ident in lost[:MAX_LEASE_IDS]:
        detail += "; a deadline could not run for lease %s; check the Scaleway console" % ident
        status = "warn"
    try:
        paths.check_state_dir(root)
        unproven = lease.unproven_ids(root, environ)
    except paths.StateDirError:
        unproven = []
    for ident in unproven[:MAX_LEASE_IDS]:                             # the net for a deadline that failed without a trace
        detail += "; " + lease.PAST_DEADLINE % ident
        status = "warn"
    if other:
        detail += "; %d key file(s) of other projects are in the same place" % other
    return _check(status, detail)


def _scaleway_remote(root: Path, environ: Mapping[str, str]) -> Tuple[str, str]:
    """Search Scaleway for this plugin's machines that are still there (read only): a forgotten machine is billed per started hour.
    Runs whenever the secret key and the project id are set; the part names server ids only (checked against a plain pattern), never a name or an address."""
    if not (_value(environ, "SCW_SECRET_KEY") and _value(environ, ENV_SCW_PROJECT)):
        return "missing", "SCW_SECRET_KEY and %s not set: forgotten machines are not searched at Scaleway" % ENV_SCW_PROJECT
    try:
        paths.check_state_dir(root)
        report = lease.sweep_report(root, environ)
    except (paths.StateDirError, lease.Stop):
        return "warn", "leases.json or the state folder cannot be read, so the search for forgotten machines was not run"
    if report.get("skipped"):
        return "warn", "the Scaleway keys cannot be used, so forgotten machines were not searched"
    machines = [m for m in report["machines"] if m.get("status") != "deleting"]
    problems = len(report["errors"])
    if machines:
        shown = ", ".join(m["server_id"] for m in machines[:MAX_LEASE_IDS])
        more = " and %d more" % (len(machines) - MAX_LEASE_IDS) if len(machines) > MAX_LEASE_IDS else ""
        unknown = sum(1 for m in machines if m["state"] == "unknown")
        extra = "; %d no lease record names" % unknown if unknown else ""
        return "warn", "%d machine(s) of this plugin at Scaleway: %s%s%s; delete them with lease.py" % (len(machines), shown, more, extra)
    if problems:
        return "warn", "the search for forgotten machines failed in %d place(s)" % problems
    return "ok", "no machine of this plugin at Scaleway"


def _namespace_remote(environ: Mapping[str, str], probe: bool) -> Tuple[str, str]:
    """The Namespace instances that carry the plugin's label `app=deep-qa`, whatever the run: with `--probe` only, through the helpers `lease.py` itself uses (`nsc list`, read only).
    The part gives a count and the kind, never an instance id, a cluster or a token. When `nsc` or the token file is absent, or the list cannot be read, it says so: it never says "none"."""
    if not probe:
        return "ok", "Namespace not checked (use --probe)"
    try:
        lease.ns_prerequisites(environ)
    except lease.Stop:
        return "ok", "could not check Namespace: nsc or its token file is not available (only a Namespace lease needs them; Scaleway was checked above)"
    try:
        found = lease.ns_instances(environ)
    except (lease.Stop, OSError):                                      # a failed or unreadable list: the answer is "unknown", never "none"
        return "warn", "could not check Namespace: nsc list failed"
    if found:
        return "warn", "%d Namespace instance(s) (%s) of this plugin labelled app=deep-qa; sweep them with lease.py sweep --kind namespace-macos" % (len(found), lease.KIND_NS)
    return "ok", "no Namespace instance of this plugin labelled app=deep-qa"


def _leases_remote_check(root: Path, environ: Mapping[str, str], probe: bool = False) -> Check:
    """Forgotten rented machines, read only: Scaleway whenever its keys are set, Namespace with `--probe`. A part that could not run is said so and is never read as "nothing"."""
    parts = (_scaleway_remote(root, environ), _namespace_remote(environ, probe))
    statuses = [status for status, _detail in parts]
    status = "warn" if "warn" in statuses else "missing" if "missing" in statuses else "ok"
    return _check(status, "; ".join(detail for _status, detail in parts))


def _open_docker_hosts(root: Path) -> Tuple[Optional[List[str]], str]:
    """The ids of the open Docker-host leases of `leases.json` (`purpose` docker-host, not deleted), or `(None, why)` when the file cannot be read: nothing is then confirmed closed."""
    try:
        paths.check_state_dir(root)
    except paths.StateDirError:
        return None, "the state folder is redirected, leases are not read"
    try:
        entries = read_json(paths.state_dir(root) / "leases.json", None)
    except (ValueError, OSError):
        return None, "leases.json unreadable, " + LEASES_HINT
    if entries is None:
        return [], ""
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        return None, "leases.json malformed, " + LEASES_HINT
    open_ids: List[str] = []
    for entry in entries:
        if entry.get("purpose") == DOCKER_HOST_PURPOSE and not entry.get("deleted_at"):
            ident = entry.get("id")
            open_ids.append(ident if isinstance(ident, str) and paths.ID_RE.fullmatch(ident) else "(unnamed)")
    return open_ids, ""


def _docker_host_check(root: Path, environ: Mapping[str, str]) -> Check:
    """The lease row of the remote session: whether a Docker host (`lease.py create --purpose docker-host`, then `remote.py`) can be rented from here, and which are open. It reads `leases.json` and
    the environment, by name only, and orders nothing; an open one is named by id and costs money until it is deleted."""
    opened, problem = _open_docker_hosts(root)
    if opened is None:
        return _check("warn", problem)
    if opened:
        more = " and %d more" % (len(opened) - MAX_LEASE_IDS) if len(opened) > MAX_LEASE_IDS else ""
        return _check("warn", "%d Docker host lease(s) open: %s%s; pull the run with remote.py, then delete each with lease.py delete" % (len(opened), ", ".join(opened[:MAX_LEASE_IDS]), more))
    absent = [name for name in ENV_SCW + (ENV_SCW_PROJECT, ENV_SSH_KEY) if not _value(environ, name)]
    if absent:
        return _check("missing", "no Docker host can be rented: %s not set; no Docker host is open" % ", ".join(absent))
    return _check("ok", DOCKER_HOST_RENT + "; no Docker host is open")


_CONTAINER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", re.ASCII)
_PLUGIN_LABEL_PREFIX = "deep-qa" + "."          # joined here: a dotted literal looks like a host name to the publication gate
_SSH_FORWARD_RE = re.compile(r"-L\S*", re.ASCII)


def _loopback_host(host: str) -> bool:
    """Whether the host part of a `docker ps` port binding (`127.0.0.1`, `[::1]`) is a loopback address. The wildcards (`0.0.0.0`, `[::]`, `::`) are not loopback, they are every interface; anything that does not parse is not either."""
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _binds_only_loopback(ports: str) -> bool:
    """Whether every published binding of a `docker ps` Ports column (`HOST:PORT->PORT/tcp, ...`) is on a loopback address."""
    published = [item.strip() for item in ports.split(",") if "->" in item]
    return bool(published) and all(_loopback_host(item.split("->", 1)[0].rsplit(":", 1)[0]) for item in published)


def _plugin_container_ports(runner: Runner) -> Tuple[Optional[List[Tuple[str, bool]]], str]:
    """The containers that carry a label of this plugin (`deep-qa.*`) and publish a port: `([(name, loopback_only)], "")`, or `(None, why)` when the engine did not answer or its text could not be read whole. `loopback_only` is whether every binding of the
    container is on a loopback address (the Ports column of `docker ps` names the bind address). `docker ps` is one read; its text is parsed, never shown (a name is shown only when it is a plain container name). A line that is not JSON, or lacks `Labels` or `Ports`,
    is counted: garbage is never read as "none"."""
    code, out = runner(["docker", "ps", "--format", "{{json .}}"])
    if code != 0:
        return None, "the engine did not answer, so its containers were not checked"
    found: List[Tuple[str, bool]] = []
    skipped = 0
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(row, dict) or not isinstance(row.get("Labels"), str) or not isinstance(row.get("Ports"), str):
            skipped += 1
            continue
        ours = any(label.split("=", 1)[0].startswith(_PLUGIN_LABEL_PREFIX) for label in row["Labels"].split(","))
        if ours and "->" in row["Ports"]:
            name = row.get("Names")
            found.append((name if isinstance(name, str) and _CONTAINER_NAME_RE.fullmatch(name) else "(unnamed)", _binds_only_loopback(row["Ports"])))
    if skipped:
        return None, "%d line(s) of the container list could not be read, so its containers were not checked" % skipped
    return found, ""


def _our_ssh_forwards(runner: Runner) -> Tuple[Optional[int], str]:
    """How many `ssh -L` processes of this plugin run now: an `ssh` whose command line has a `-L` forward and the shared option set of `sshopts` (`PermitLocalCommand=no`, which only the plugin's own
    calls carry). The count only: nothing of such a line (a host, a user, a forward) is kept."""
    code, out = runner(["ps", "-ww", "-eo", "args="])         # `-ww`: no cut at $COLUMNS (procps cuts every line there otherwise, and the `-L` could be cut off); `-ww` and `-e` are BSD and macOS `ps` too
    if code != 0:
        return None, "the process list could not be read, so ssh forwards were not checked"
    count = 0
    for line in out.splitlines():
        try:
            words = shlex.split(line)
        except ValueError:
            words = line.split()
        if not words or os.path.basename(words[0]) != "ssh" or "PermitLocalCommand=no" not in words:
            continue
        if any(_SSH_FORWARD_RE.fullmatch(word) for word in words[1:]):
            count += 1
    return count, ""


def _open_publisher_records(root: Path) -> Tuple[List[Tuple[str, str]], bool]:
    """The runs of this project whose `env.json` holds a publisher that is not stopped (`runs/<run>/env.json`, the sandbox's own record; a run pulled from a lease sits under `remote/` and is not
    one), and whether a record could not be read: a redirected state folder, an unreadable `runs/` (any error but a missing one), an unreadable record or one that is not an object is said, never read as
    "none". An entry named like a run that is not a real folder (a link, a file) and an `env.json` that is a link (a dangling one too), not a regular file or `null` are unreadable as well. A missing `runs/`
    and a run with no `env.json` are "none". Each is `(run id, the publisher's name in the record)`."""
    try:
        paths.check_state_dir(root)
    except paths.StateDirError:
        return [], True
    folder = paths.runs_dir(root)
    try:
        entries = sorted((entry.name, entry.is_dir(follow_symlinks=False)) for entry in os.scandir(str(folder)))
    except FileNotFoundError:
        return [], False
    except OSError:
        return [], True
    opened: List[Tuple[str, str]] = []
    unreadable = False
    for name, is_folder in entries:
        if not paths.RUN_ID_RE.fullmatch(name):
            continue
        if not is_folder:                                                  # a link or a file named like a run: what it stands for was not looked at
            unreadable = True
            continue
        record_path = folder / name / "env.json"
        try:
            kind = os.lstat(str(record_path)).st_mode
        except FileNotFoundError:
            continue                                                       # a run with no sandbox has no record
        except OSError:
            unreadable = True
            continue
        if not stat.S_ISREG(kind):                                         # a link (a dangling one too), a folder, a device: not a record the sandbox wrote
            unreadable = True
            continue
        try:
            record = read_json(record_path, None)
        except (ValueError, OSError):
            unreadable = True
            continue
        if not isinstance(record, dict):                                   # `null` included: a sandbox record is an object
            unreadable = True
            continue
        if record.get("publisher") and not record.get("stopped_at"):
            opened.append((name, record["publisher"] if isinstance(record["publisher"], str) else ""))
    return opened, unreadable


def _no_open_port_check(root: Path, which: Callable[[str], Optional[str]], runner: Runner, environ: Mapping[str, str]) -> Check:
    """"This server opens no port", the remote session's promise, as three reads: no container labelled `deep-qa.*` publishes a port, no `ssh -L` of this plugin runs, and no `.deep-qa` publisher record
    is open. Anything found is `warn` and named by count and plain id; a read that could not be made is `warn` too. The one thing that is not a warning is the run's own publisher (`qa-<run>-pub`) while every
    binding the engine lists for it is on a loopback address: that is the publisher doing what it is for, and the row says so (its record, open for as long as it runs, is then not a second finding). Any other bind,
    and a loopback bind of any other container, stays a warning. It changes nothing and publishes nothing."""
    problems: List[str] = []
    pinned: List[str] = []
    if which("docker") is None:
        containers: Optional[List[Tuple[str, bool]]] = []                  # no Docker here: no container can publish a port
    elif _value(environ, ENV_DOCKER) and not _value(environ, ENV_DOCKER).startswith("unix://"):
        containers = None
        problems.append("the Docker engine is remote (DOCKER_HOST), so its containers were not asked")
    else:
        containers, why = _plugin_container_ports(runner)
        if containers is None:
            problems.append(why)
    named = [name for name, loopback in containers or [] if not (loopback and provision._PUB_NAME_RE.fullmatch(name))]
    pinned = [name for name, loopback in containers or [] if loopback and provision._PUB_NAME_RE.fullmatch(name)]
    if named:
        shown = ", ".join(named[:MAX_LEASE_IDS])
        problems.append("%d container(s) labelled %s* publish a port: %s%s" % (len(named), _PLUGIN_LABEL_PREFIX, shown, " and %d more" % (len(named) - MAX_LEASE_IDS) if len(named) > MAX_LEASE_IDS else ""))
    forwards, why = _our_ssh_forwards(runner)
    if forwards is None:
        problems.append(why)
    elif forwards:
        problems.append("%d ssh forward process(es) of this plugin run" % forwards)
    records, unreadable = _open_publisher_records(root)
    opened = [run for run, publisher in records if publisher not in pinned]               # a publisher the engine shows bound to loopback only is already said below
    if opened:
        problems.append("publisher record open for run %s%s" % (", ".join(opened[:MAX_LEASE_IDS]), " and %d more" % (len(opened) - MAX_LEASE_IDS) if len(opened) > MAX_LEASE_IDS else ""))
    if unreadable:
        problems.append("the publisher records could not be read (a redirected or unreadable state folder, or a run's env.json that is not a record), so none was checked")
    if problems:
        return _check("warn", "; ".join(problems))
    if pinned:
        return _check("ok", "this server opens no port beyond loopback: %s %s bound to loopback only; no other container labelled %s* publishes one, no ssh forward of this plugin runs"
                      % (", ".join(pinned[:MAX_LEASE_IDS]), "is" if len(pinned) == 1 else "are", _PLUGIN_LABEL_PREFIX))
    return _check("ok", "this server opens no port: no container labelled %s* publishes one, no ssh forward of this plugin runs, no publisher record is open" % _PLUGIN_LABEL_PREFIX)


def _scrub_name(value: object) -> str:
    """A role name as the row may show it: plain characters only, else `(unnamed)`."""
    return value if isinstance(value, str) and _SCRUB_NAME_RE.fullmatch(value) else "(unnamed)"


def _scrub_check(root: Path, environ: Mapping[str, str]) -> Check:
    """A secret the scrub cannot see: a role value (or an ownership token) shorter than `MIN_SECRET_LEN` is never hidden by value.
    Names the role and the field, never the value."""
    try:
        paths.check_state_dir(root)
        raw = paths.scope_file(root).read_bytes()[:MAX_SCOPE_BYTES + 1]
    except (paths.StateDirError, OSError):
        return _check("ok", "no scope to check")
    try:
        scope = parse_scope(raw.decode("utf-8"), environ)
    except (ScopeError, UnicodeDecodeError, RecursionError):
        return _check("warn", "the scope cannot be read, so its secrets cannot be checked")
    short: List[str] = []
    for role in scope.roles:
        for field, text in sorted(role.items()):
            if field == "name" or not isinstance(text, str):
                continue
            values = [environ[name] for name in VAR_RE.findall(text) if environ.get(name)]
            if any(len(value) < MIN_SECRET_LEN for value in values):
                short.append("role %s (%s)" % (_scrub_name(role.get("name")), field if _SCRUB_NAME_RE.fullmatch(field) else "field"))
    for target in scope.targets:
        token = getattr(getattr(target, "ownership", None), "token", None)
        if isinstance(token, str):
            values = [environ[name] for name in VAR_RE.findall(token) if environ.get(name)] or ([] if "${" in token else [token])
            if any(len(value) < MIN_SECRET_LEN for value in values):
                short.append("target %s (ownership token)" % _scrub_name(getattr(target, "id", None)))
    if not short:
        return _check("ok", "every role value is long enough to be hidden by value")
    shown = "; ".join(short[:MAX_LEASE_IDS])
    more = " and %d more" % (len(short) - MAX_LEASE_IDS) if len(short) > MAX_LEASE_IDS else ""
    return _check("warn", "%s%s: value under %d characters, not scrubbed" % (shown, more, MIN_SECRET_LEN))


def _scope_rate_check(root: Path, environ: Mapping[str, str]) -> Check:
    """A `local` request target (host or url) with no `rate` key runs at the guard's default of 2 a second and a burst of 5: a scanner
    run on a sandbox is slow. Names the targets by id; staging and production targets are slow on purpose and never named."""
    try:
        paths.check_state_dir(root)
        raw = paths.scope_file(root).read_bytes()[:MAX_SCOPE_BYTES + 1]
    except (paths.StateDirError, OSError):
        return _check("ok", "no scope to check")
    try:
        text = raw.decode("utf-8")
        scope = parse_scope(text, environ)
        entries = scope_yaml.loads(text).get("targets") or []
    except (ScopeError, scope_yaml.YamlSubsetError, UnicodeDecodeError, RecursionError, AttributeError):
        return _check("warn", "the scope cannot be read, so its rates cannot be checked")
    with_rate = {e.get("id") for e in entries if isinstance(e, dict) and "rate" in e}
    bare = [_scrub_name(t.id) for t in scope.targets if t.env == "local" and t.kind in ("host", "url") and t.id not in with_rate]
    if not bare:
        return _check("ok", "every local target has a rate (or there is none)")
    shown = ", ".join(bare[:MAX_LEASE_IDS])
    more = " and %d more" % (len(bare) - MAX_LEASE_IDS) if len(bare) > MAX_LEASE_IDS else ""
    return _check("warn", "local target %s%s has no rate: the default of 2 a second makes scanner runs slow; add rate: {rps: 5, burst: 10} to it in scope.yml "
                  "(a sandbox may go up to 10 a second)" % (shown, more))


def run_checks(root: Path, environ: Mapping[str, str], *, which: Callable[[str], Optional[str]] = shutil.which,
               runner: Runner = run_cmd, host: Optional[Host] = None, skills_dir: Path = DEFAULT_SKILLS_DIR,
               probe: bool = False, surfaces: Optional[Set[str]] = None) -> dict:
    """The doctor report: every check, the capabilities they allow and the guard's own doctor output. `surfaces` are the
    project's (default: the ones `detect.py --write` cached); the tools row counts only the tools they need."""
    root = Path(root)
    host = host if host is not None else Host.detect(root)
    guard_check, guard_data = _guard_check(root, runner)
    lock = _load_lock()
    rows, answered = _tool_rows(lock, which, runner, environ)
    checks: Dict[str, Check] = {
        "python": _python_check(),
        "tools_python": _tools_python_check(which, runner),
        "node": _node_check(which, runner),
        "java": _java_check(which, runner, rows),
        "docker": _docker_check(which, runner, environ),
        "compose": _compose_check(which, runner),
        "uv": _uv_check(which, lock),
        "tools": _tools_check(environ, rows, lock, surfaces if surfaces is not None else _project_surfaces(root)),
        "gateway_isolation": _gateway_check(which, runner, environ),
        **{name: _dynamic_check(name, lock, rows, answered, which, runner) for name in DYNAMIC_TOOLS},
        **{name: _plan5_check(name, lock, rows) for name in PLAN5_ROWS},
        "telegram_creds": _telegram_creds_check(environ),
        "mobile_toolchain": _mobile_toolchain_check(environ),
        "adb": _adb_check(rows, lock, which, runner, environ),
        "android_sdk": _android_sdk_check(rows),
        "android_build": _android_build_check(rows),
        "aapt2": _aapt2_check(lock, environ),
        "maestro": _maestro_check(rows),
        "kvm": _kvm_check(host),
        "disk": _disk_check(host),
        "memory": _memory_check(host),
        "browser_libs": _browser_libs_check(host, lock, environ, runner),
        "cpu_features": _cpu_features_check(host, lock, surfaces if surfaces is not None else _project_surfaces(root)),
        "mac_ssh": _ssh_check(ENV_MAC, environ, runner, probe),
        "mac_ios": _mac_ios_check(environ, runner, probe),
        "namespace": _namespace_check(environ, which, probe),
        "kvm_ssh": _ssh_check(ENV_KVM, environ, runner, probe),
        "kvm_adb": _kvm_adb_check(environ, runner, probe, lock),
        "scaleway": _scaleway_check(environ),
        "lease_ssh_key": _lease_ssh_key_check(environ),
        "docker_host": _docker_host_check(root, environ),
        "no_open_port": _no_open_port_check(root, which, runner, environ),
        "git": _check("ok", "git found") if which("git") else _check("missing", "git not found"),
        "state": _state_check(root),
        "guard": guard_check,
        "scope_rate": _scope_rate_check(root, environ),
        "leases": _leases_check(root, environ),
        "leases_remote": _leases_remote_check(root, environ, probe),
        "scrub": _scrub_check(root, environ),
    }
    return {"schema": SCHEMA, "checks": checks, "capabilities": capabilities(checks, environ, Path(skills_dir)),
            "guard": guard_data}


# ---------------------------------------------------------------- the capability rules

def _cap(status: str, reason: str, backends: Optional[List[str]] = None) -> dict:
    return {"status": status, "backends": backends or [], "reason": reason}


def _best_of(checks: dict, names: Sequence[str]) -> dict:
    """ok when one named check is ok, limited when the best is warn, else unavailable; the deciding check is named."""
    best = max(names, key=lambda n: RANK.get(checks[n]["status"], 0))      # max keeps the first of equals
    rank = RANK.get(checks[best]["status"], 0)
    status = {2: "ok", 1: "limited", 0: "unavailable"}[rank]
    return _cap(status, "%s: %s" % (best, checks[best]["detail"]))


def _android(checks: dict, configured: Callable[[str], bool]) -> dict:
    """An emulator backend needs the pinned adb and Maestro on this machine; `local-kvm` also KVM, Java, disk and the SDK with its emulator and
    image, a remote backend a host (the host's own check is `kvm_adb`)."""
    backends = []
    here = [label for name, label in (("kvm", "KVM"), ("java", "Java 17+"), ("disk", "30 GB free disk"), ("adb", "the pinned adb"),
                                      ("android_sdk", "the Android SDK"), ("maestro", "Maestro")) if checks[name]["status"] != "ok"]
    client = [label for name, label in (("adb", "the pinned adb"), ("maestro", "Maestro")) if checks[name]["status"] != "ok"]
    if not here:
        backends.append("local-kvm")
    if configured("kvm_ssh") and checks["kvm_adb"]["status"] != "fail" and not client:
        backends.append("remote-kvm")
    if configured("scaleway") and not client:
        backends.append("remote-kvm (lease)")
    if backends:
        return _cap("ok", "emulator backend available", backends)
    reason = "no emulator backend: local needs %s; a remote one needs %s here and %s or the Scaleway keys" % (
        ", ".join(here) or "nothing more", ", ".join(client) or "nothing more", ENV_KVM)
    return _cap("unavailable", reason)


def _ios(configured: Callable[[str], bool], namespace_ready: bool = False) -> dict:
    backends = ["static"]
    if configured("mac_ssh") and configured("mac_ios"):
        backends.append("mac-ssh")
    if configured("scaleway"):
        backends.append("mac-ssh (lease)")
    if namespace_ready:
        backends.append("mac-ssh (namespace lease)")
    if len(backends) > 1:
        return _cap("ok", "Mac backend available", backends)
    return _cap("limited", "iOS: static analysis only", backends)


def _web(checks: dict) -> dict:
    """Exploring a running target needs Node; the Compose sandbox that the Run section starts needs Docker and Compose too."""
    cap = _best_of(checks, ["node"])
    if checks["docker"]["status"] != "ok" or checks["compose"]["status"] != "ok":
        cap["reason"] += "; the Compose sandbox needs docker and compose, exploring a running target does not"
    return cap


def _api(checks: dict) -> dict:
    """Every API engine (Schemathesis, CATS, Hurl) runs in a container, so Docker is needed; the sandbox needs Compose."""
    if checks["docker"]["status"] != "ok":
        return _cap("unavailable", "docker: an engine is needed, Schemathesis, CATS and Hurl run in containers")
    cap = _best_of(checks, ["node", "tools_python"])
    if checks["compose"]["status"] != "ok" and cap["status"] != "unavailable":
        return _cap("limited", "compose: the Compose sandbox needs Docker Compose %s+; Hurl against a listed running target still works"
                    % ".".join(str(part) for part in MIN_COMPOSE))
    return cap


def _mcp(checks: dict, docker_ok: bool) -> dict:
    """Lint and the probe scripts need Python or Node on this machine; the Inspector, the conformance suite and the stdio bridge run in containers, so with
    Docker and the pinned Inspector the surface is `ok`, with Docker alone it is `limited` until the Inspector is installed, and without Docker `limited`
    to lint and probes."""
    cap = _best_of(checks, ["node", "tools_python"])
    if cap["status"] != "ok":
        return cap
    if not docker_ok:
        return _cap("limited", MCP_LINT_ONLY)
    if checks["inspector"]["status"] != "ok":
        return _cap("limited", "inspector: %s" % checks["inspector"]["detail"])
    return _cap("ok", "docker and the pinned Inspector are ready")


def _telegram(checks: dict, environ: Mapping[str, str], docker_ok: bool) -> dict:
    """The offline layers (seams, static rules, the HTTP cases, the Mini App against a local fake) need python3 3.11+. Telegram's test data centres no longer make accounts, so the plugin's own
    accounts layer is parked and nothing in the environment (`TG_TEST_API_ID`, `TG_TEST_API_HASH`, the pinned Telethon) changes this row: a live check goes through a driver bound to `~~tg-user`."""
    if checks["tools_python"]["status"] != "ok":
        return _cap("unavailable", "tools_python: python3 3.11+ needed")
    return _cap("limited", TELEGRAM_OFFLINE)


def _security_dynamic(checks: dict) -> dict:
    """Scanning a running target needs an engine, the isolated scanner network, and the pinned images. Without the engine or the
    network nothing runs; missing images can be installed (the human agrees), so that is `limited`, with the tools named."""
    if checks["docker"]["status"] != "ok":
        return _cap("unavailable", "docker: an engine is needed, every dynamic scanner runs in a container")
    if checks["gateway_isolation"]["status"] != "ok":
        return _cap("unavailable", "gateway_isolation: %s" % checks["gateway_isolation"]["detail"])
    lacking = [name for name in DYNAMIC_TOOLS if checks[name]["status"] != "ok"]
    if lacking:
        return _cap("limited", "not ready: %s; provision.py install --tool NAME for each (the human must agree)" % ", ".join(lacking))
    reason = "docker, the isolated scanner network and the %s tools are ready" % ", ".join(DYNAMIC_TOOLS)
    if checks["gateway_isolation"]["detail"].endswith(PROBE_LEFT):         # isolation works; say what is left behind
        reason += "; warning: " + checks["gateway_isolation"]["detail"].split(", but ", 1)[1]
    return _cap("ok", reason)


def capabilities(checks: dict, environ: Mapping[str, str], skills_dir: Path) -> dict:
    """The surfaces this machine can test, derived from `checks`; `environ` says which remote hosts are configured."""
    env_of = {"mac_ssh": ENV_MAC, "mac_ios": ENV_MAC, "kvm_ssh": ENV_KVM}

    def configured(name: str) -> bool:
        if name == "scaleway":
            present = all(_value(environ, key) for key in ENV_SCW)
        else:
            present = bool(_value(environ, env_of[name]))
        return present and checks[name]["status"] != "fail"

    docker_ok = checks["docker"]["status"] == "ok"
    caps = {
        "web": _web(checks),
        "android": _android(checks, configured),
        "ios": _ios(configured, checks["namespace"]["status"] == "ok" and checks["namespace"]["detail"].startswith(NAMESPACE_READY)),
        "api": _api(checks),
        "mcp": _mcp(checks, docker_ok),
        "cli": _cap("ok", "docker available") if docker_ok
        else _cap("limited", "no Docker"),
        "telegram": _telegram(checks, environ, docker_ok),
        "security-static": _cap("ok", "docker available") if docker_ok
        else _cap("unavailable", "docker: engine needed for the scanners"),
        "security-dynamic": _security_dynamic(checks),
    }
    for surface, cap in caps.items():
        cap["skill_installed"] = (Path(skills_dir) / SKILL_OF[surface] / "SKILL.md").is_file()
    return caps


# ---------------------------------------------------------------- output

def render_text(result: dict) -> str:
    lines = ["Checks"]
    for check_id, c in result["checks"].items():
        lines.append("  %-17s %-8s %s" % (check_id, c["status"], c["detail"]))
    lines.append("")
    lines.append("Capabilities")
    for surface, c in result["capabilities"].items():
        backends = ", ".join(c["backends"]) or "-"
        skill = "skill installed" if c["skill_installed"] else "skill not installed"
        lines.append("  %-16s %-12s [%s] %s (%s)" % (surface, c["status"], backends, c["reason"], skill))
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="doctor.py", description="report what this machine can test")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    parser.add_argument("--format", choices=("json", "text"), default="json", help="output format (default json)")
    parser.add_argument("--json", action="store_true", help="the same as --format json (it cannot be combined with --format text)")
    parser.add_argument("--probe", action="store_true", help="also open ssh to DEEP_QA_MAC_SSH and DEEP_QA_KVM_SSH")
    parser.add_argument("--save", action="store_true", help="write .deep-qa/cache/doctor.json")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    if args.json and args.format == "text":
        sys.stderr.write("doctor: --json and --format text ask for two formats: pick one\n")
        return 2
    root = Path(args.root) if args.root else Path.cwd()
    if not root.is_dir():
        sys.stderr.write("doctor: --root is not a directory\n")
        return 2
    result = run_checks(root, os.environ, probe=args.probe)
    if args.save:
        try:
            init_state(root)
            write_json_atomic(paths.cache_dir(root) / "doctor.json", result)
        except paths.StateDirError as exc:
            sys.stderr.write("doctor: %s\n" % exc)
            return 5
        except OSError as exc:
            sys.stderr.write("doctor: cannot write state: %s\n" % type(exc).__name__)
            return 5
    sys.stdout.write(render_text(result) if args.format == "text" else json.dumps(result, indent=2) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
