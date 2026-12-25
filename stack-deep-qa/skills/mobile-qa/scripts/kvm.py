"""The infrastructure under `device.py`: the emulator on this machine or on a host reached over ssh, the one ssh tunnel, the checks
before either, and the checks of a process id before it is signalled.

None of it is an action on the app under test, so none of it goes through the guard (`adbtool.guarded` is for that). Every process
the module starts or stops goes through one seam, patched by the tests: `RUNNER` (a command, with its output), `SPAWN` (a detached
process: the emulator, the tunnel), `PORT_FREE`, `KILL`, `SLEEP`, `CLOCK`, `PROC_ROOT` (a stand-in for `/proc`), `HOST_FACTS` and
`KVM_DEVICE`.

Rules this module keeps:

- The adb server of `remote-kvm` lives on the host. One `ssh -N` forwards this machine's loopback adb port to it, so no adb server may
  run here (`require_no_local_adb_server`); a serial is always `emulator-5554`.
- The only thing that reaches back from the device to this machine is `adb reverse tcp:P tcp:P` for a published sandbox port P, over an
  `ssh -R` of the same port number. The emulator's host alias is never used.
- A process id read from `device.json` is signalled only after its command line, read from `PROC_ROOT`, shows it is the process this plugin
  started (`is_our_tunnel`, `is_our_emulator`); the emulator on a host is stopped by a script that makes the same check there.
- The host of a remote run (`DEEP_QA_KVM_SSH`, or the address of a lease) is used and never shown: no message, file or ledger entry holds
  it, and the text an ssh command printed is never repeated.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from cmdkit import Stop  # noqa: E402
from common import paths  # noqa: E402
import sshopts  # noqa: E402
from devstate import check_serial  # noqa: E402
import lease  # noqa: E402
import provision  # noqa: E402
import tools as guard_tools  # noqa: E402

LOOPBACK = "127.0.0.1"
ADB_PORT = 5037
CONSOLE_PORT = 5554
AVD_NAME = "deepqa"
SERIAL = "emulator-%d" % CONSOLE_PORT
SNAPSHOT = "clean"
IMAGE = "system-images;android-%d;google_apis;x86_64"
IMAGE_PACKAGES = {35: ("android-sdk", "system-image-35"), 34: ("android-image-34", "system-image-34")}
EMULATOR_FLAGS = ("-no-window", "-no-audio", "-no-boot-anim", "-gpu", "swiftshader_indirect", "-accel", "on", "-port", str(CONSOLE_PORT))
GPU_MODES = ("swiftshader_indirect", "swangle_indirect", "guest")      # the software renderers of a headless machine (`-gpu host` needs a display and a GPU)
MEMORY_MB_RANGE = (1536, 16384)
CORES_RANGE = (1, 16)
# The AVD's own RAM and cores lost the device under Maestro in 9 of 10 runs; 4096 MB and 6 cores lost it in none of 10 (fourth live session, fixtures/maestro/live/loss-rates.json), and another renderer
# or `adb reconnect offline` changed nothing. So these are the defaults; a machine with fewer cores gets all it has.
DEFAULT_MEMORY_MB = 4096
DEFAULT_CORES = 6


def emulator_flags(gpu: Optional[str] = None, memory_mb: Optional[int] = None, cores: Optional[int] = None, available_cores: Optional[int] = None) -> Tuple[str, ...]:
    """The emulator's command line flags: the defaults (`DEFAULT_MEMORY_MB`, `DEFAULT_CORES`, or the cores the machine has when it has fewer: `available_cores`), with the renderer, the RAM (`-memory`, MB)
    and the cores (`-cores`) changed when asked. Stop 2 for a value out of its list or range."""
    flags = list(EMULATOR_FLAGS)
    if gpu is not None:
        if gpu not in GPU_MODES:
            raise Stop(2, "--gpu is one of %s" % ", ".join(GPU_MODES))
        flags[flags.index("-gpu") + 1] = gpu
    fallback_cores = DEFAULT_CORES if not available_cores else max(CORES_RANGE[0], min(DEFAULT_CORES, available_cores))
    for flag, value, default, (low, high) in (("-memory", memory_mb, DEFAULT_MEMORY_MB, MEMORY_MB_RANGE), ("-cores", cores, fallback_cores, CORES_RANGE)):
        chosen = default if value is None else value
        if not isinstance(chosen, int) or isinstance(chosen, bool) or not low <= chosen <= high:
            raise Stop(2, "%s is a whole number from %d to %d" % (flag, low, high))
        flags += [flag, str(chosen)]
    return tuple(flags)


BOOT_TIMEOUT_S = 600.0
BOOT_POLL_S = 3.0
TUNNEL_WAIT_S = 30.0
STOP_WAIT_S = 10.0
MIN_MEM_GB, MIN_DISK_GB = 6.0, 10.0                 # the emulator's 4 GB of RAM and the host's own needs
STEP_TIMEOUT_S = 900.0                   # avdmanager and the emulator's first start may be slow on a cold machine
ADB_ENV = ("ANDROID_ADB_SERVER_PORT", "ANDROID_ADB_SERVER_ADDRESS", "ADB_SERVER_SOCKET", "ANDROID_SERIAL")
HOME_MARK = "/__home__"                  # a home folder that the remote shell fills in
REMOTE_PLATFORM = "linux-x86_64"         # every remote host is a KVM machine running an x86_64 system image: its tools are the linux x86_64 ones, whatever this machine is
KVM_CODE, EMULATOR_CODE, IMAGE_CODE, AVDMANAGER_CODE = 11, 12, 13, 14
SSH_TIMEOUT_S = 120.0
_HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@:+-]{0,200}", re.ASCII)
_RUN_RE = paths.RUN_ID_RE

# ---------------------------------------------------------------- the seams


def _run(argv: Sequence[str], *, env: Optional[Mapping[str, str]] = None, cwd: Optional[str] = None, timeout: float = 600.0,
         input: Optional[str] = None) -> Tuple[int, str, str]:
    return provision.run_command(argv, env=env, cwd=cwd, timeout=timeout, input=input)


def _spawn(argv: Sequence[str], *, env: Optional[Mapping[str, str]] = None, log: Optional[Path] = None) -> int:
    """Start `argv` detached (its own session, no stdin, its output in `log`) and return its process id."""
    sink = open(str(log), "ab") if log is not None else subprocess.DEVNULL
    try:
        proc = subprocess.Popen(list(argv), env=None if env is None else dict(env), stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
                                start_new_session=True)
    finally:
        if log is not None:
            sink.close()                                                 # type: ignore[union-attr]
    return proc.pid


def _port_free(port: int) -> bool:
    """True when nothing answers on this machine's loopback `port`."""
    try:
        with socket.create_connection((LOOPBACK, port), timeout=1.0):
            return False
    except OSError:
        return True


def _host_facts(path: Path) -> Tuple[Optional[float], float]:
    """`(available memory in GB or None, free disk in GB at path)`."""
    memory: Optional[float] = None
    try:
        with open("/proc/meminfo", encoding="ascii", errors="replace") as handle:
            for line in handle:
                found = re.fullmatch(r"MemAvailable:\s+(\d+) kB\s*", line)
                if found:
                    memory = int(found.group(1)) / 1024 ** 2
    except OSError:
        pass
    try:
        disk = shutil.disk_usage(str(path)).free / 1024 ** 3
    except OSError:
        disk = 0.0
    return memory, disk


RUNNER: Callable[..., Tuple[int, str, str]] = _run
SPAWN: Callable[..., int] = _spawn
PORT_FREE: Callable[[int], bool] = _port_free
KILL: Callable[[int, int], None] = os.kill
SLEEP: Callable[[float], None] = time.sleep
CLOCK: Callable[[], float] = time.monotonic
PROC_ROOT: Path = Path("/proc")
HOST_FACTS: Callable[[Path], Tuple[Optional[float], float]] = _host_facts
KVM_DEVICE = "/dev/kvm"
CPUINFO_PATH = Path("/proc/cpuinfo")                  # the CPU flags `virtualization` reads
SYSTEM: Callable[[], str] = platform.system
VIRTUALIZATION_FLAGS = ("vmx", "svm")                 # Intel VT-x and AMD-V: the emulator's acceleration (`-accel on`) needs one of them in the machine's own flags


def run(argv: Sequence[str], env: Mapping[str, str], timeout: float, input: Optional[str] = None) -> Tuple[int, str, str]:
    """One command through `RUNNER`: `(exit code, stdout, stderr)`."""
    extra = {} if input is None else {"input": input}
    return RUNNER(list(argv), env=dict(env), cwd=None, timeout=timeout, **extra)


# ---------------------------------------------------------------- the environment of the tools

def local_env(lock: dict, environ: Mapping[str, str]) -> Dict[str, str]:
    """The environment of the pinned tools on this machine: the allow-listed part of `environ`, the pinned `ANDROID_HOME`, `JAVA_HOME` and the
    state folders inside the tools folder, every telemetry switch, and the pinned tools first on `PATH`."""
    try:
        base = provision.mobile_env(lock, environ)
    except provision.NotInstalled as exc:
        raise Stop(4, "no pinned toolchain for this platform: %s" % exc)
    home = Path(base["ANDROID_HOME"])
    path = ":".join([str(home / "platform-tools"), str(home / "emulator"), str(home / "cmdline-tools" / "latest" / "bin"),
                     str(Path(base["JAVA_HOME"]) / "bin"), environ.get("PATH", "")])
    env = provision._env(environ, **{**base, "PATH": path})
    for name in ADB_ENV:                                              # nothing may point adb at another server or device than the run's own
        env.pop(name, None)
    return env


def _render(value: str) -> str:
    """`value` as a shell word, with the stand-in home folder replaced by the remote `$HOME`."""
    out = []
    for index, piece in enumerate(value.split(HOME_MARK)):
        if index:
            out.append('"$HOME"')
        if piece:
            out.append(shlex.quote(piece))
    return "".join(out) or "''"


def remote_env(lock: dict) -> str:
    """`export NAME=value; ...` for the pinned toolchain as it sits under the home folder of the login on the host (the same layout `provision.py`
    gives any machine that has no `DEEP_QA_TOOLS_DIR`), for the host's platform (`REMOTE_PLATFORM`, never this machine's), with the pinned tools first
    on the host's `PATH`."""
    try:
        base = provision.mobile_env(lock, {"HOME": HOME_MARK}, REMOTE_PLATFORM)
    except provision.NotInstalled as exc:
        raise Stop(4, "no pinned toolchain for this platform: %s" % exc)
    home = base["ANDROID_HOME"]
    java = base["JAVA_HOME"]
    parts = []
    for key in sorted(base):
        parts.append("export %s=%s;" % (key, _render(base[key])))
    path = ":".join([home + "/platform-tools", home + "/emulator", home + "/cmdline-tools/latest/bin", java + "/bin"])
    parts.append("export PATH=%s:\"$PATH\";" % _render(path))
    return " ".join(parts)


# ---------------------------------------------------------------- the adb client

def pinned_adb_revision(lock: dict) -> str:
    return str(lock["tools"]["android-sdk"]["packages"]["platform-tools"]["revision"])


def check_adb(lock: dict, env: Mapping[str, str]) -> None:
    """The adb client of this machine must be the pinned platform-tools: a client of another version restarts the server it talks to, and the
    server of `remote-kvm` is on the host."""
    code, out, _err = run(["adb", "version"], env, 30.0)
    found = re.search(r"Version (\d+\.\d+\.\d+)", out)
    pinned = pinned_adb_revision(lock)
    if code != 0 or found is None or found.group(1) != pinned:
        raise Stop(4, "adb %s (the pinned platform-tools) is needed on this machine: provision.py install --tool android-sdk --packages platform-tools" % pinned)


# ---------------------------------------------------------------- local preflight

def virtualization() -> str:
    """The CPU's virtualization flag from the `flags` line of `/proc/cpuinfo`: `vmx` or `svm` when one is there, `missing` when the flags are read and neither is, and `n/a` off Linux, or when the
    file or its `flags` line is not there to read (an Arm machine lists `Features`): then nothing is known, and no problem is named."""
    if SYSTEM() != "Linux":
        return "n/a"
    try:
        text = Path(CPUINFO_PATH).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "n/a"
    for line in text.splitlines():
        key, _sep, value = line.partition(":")
        if key.strip() == "flags":
            words = set(value.split())
            return next((flag for flag in VIRTUALIZATION_FLAGS if flag in words), "missing")
    return "n/a"


def image_dir(api: int, lock: dict, environ: Mapping[str, str]) -> Path:
    entry, package = IMAGE_PACKAGES[api]
    return provision.sdk_package_dir(entry, package, lock, environ)


def local_preflight(api: int, lock: dict, environ: Mapping[str, str], env: Mapping[str, str], root: Path) -> None:
    """Everything `local-kvm` needs, checked before anything starts; Stop 4 names every part that is missing (never a value)."""
    problems: List[str] = []
    if virtualization() == "missing":
        problems.append("no `vmx`/`svm` flag in /proc/cpuinfo: this CPU cannot run the emulator (delete this machine and pick another offer)")
    if not os.access(KVM_DEVICE, os.R_OK | os.W_OK):
        problems.append("/dev/kvm is not readable and writable for this user (add the user to the group kvm and log in again)")
    code, _out, _err = run(["emulator", "-accel-check"], env, 60.0)
    if code != 0:
        problems.append("emulator -accel-check failed (exit %d): the emulator is not installed or KVM is not usable" % code)
    for port in (CONSOLE_PORT, CONSOLE_PORT + 1):
        if not PORT_FREE(port):
            problems.append("port %d is taken: an emulator or another process holds it" % port)
    memory, disk = HOST_FACTS(root)
    if memory is not None and memory < MIN_MEM_GB:
        problems.append("not enough free memory: the emulator needs %.0f GB" % MIN_MEM_GB)
    if disk < MIN_DISK_GB:
        problems.append("not enough free disk: the emulator needs %.0f GB" % MIN_DISK_GB)
    if not image_dir(api, lock, environ).is_dir():
        problems.append("the system image of API %d is not installed: provision.py install --tool %s" % (api, IMAGE_PACKAGES[api][0]))
    if problems:
        raise Stop(4, "local-kvm preflight: " + "; ".join(problems))


def require_no_local_adb_server() -> None:
    """`remote-kvm` forwards this machine's adb port to the host: an adb server here (the user's own, a phone attached) would take the port and
    hand every command to the wrong devices."""
    if not PORT_FREE(ADB_PORT):
        raise Stop(4, "port %d is taken: no local adb server may run while remote-kvm is up (stop it with adb kill-server, or use local-kvm)" % ADB_PORT)


# ---------------------------------------------------------------- the host of remote-kvm

class Host:
    """How to reach the host: the ssh options, the login/key words and the target. Built from `DEEP_QA_KVM_SSH` or from a lease record; the
    target is only ever put in an argv, after `--`."""

    def __init__(self, source: str, lease_id: Optional[str], options: List[str], target: str, facts: Optional[Mapping[str, str]] = None,
                 gateway: Optional[Mapping[str, str]] = None) -> None:
        self.source, self.lease_id, self.options, self.target = source, lease_id, options, target
        self.facts = dict(facts) if facts else None            # a lease's login, key and known-hosts file, for `alias_config`: never printed or written outside a private folder
        self.gateway = dict(gateway) if gateway else None      # a Namespace Mac: the facts of its gateway hop (`lease.ns_facts`); such a host is reached through its alias configuration only

    def command(self, remote: str) -> List[str]:
        """A command-only call: whatever forward the user's ssh configuration holds is cleared, so only the tunnel opens ports."""
        if self.gateway is not None:
            raise Stop(4, "a Mac behind a gateway is reached through its ssh configuration (the alias of its lease), never by an address on a command line")
        return ["ssh"] + self.options + ["-o", sshopts.CLEAR_FORWARDINGS, "--", self.target, remote]

    @property
    def alias(self) -> Optional[str]:
        """The name a lease's machine has in the generated ssh configuration of `alias_config`; None for a host the user named."""
        return None if self.lease_id is None or self.facts is None else "deepqa-lease-%s" % self.lease_id

    def alias_config(self) -> str:
        """The text of a run-private ssh configuration (mode 0600, in a private folder, removed with it) that names a lease's machine by `alias`, so that a command line
        for the guard holds no address: `HostName`, `User`, `IdentityFile`, only that key (`IdentitiesOnly`), the lease's own known-hosts file with `accept-new`, and every option
        of `sshopts.safe_options()` (`ClearAllForwardings` included: these are command-only calls). Stop 4 for a host that is not a lease, or a value that a configuration file cannot carry."""
        if self.alias is None or self.facts is None:
            raise Stop(4, "only a lease's machine gets an ssh alias")
        lines = ["Host %s" % self.alias]
        for key, value in (("HostName", self.target), ("User", self.facts["user"]), ("IdentityFile", self.facts["key"]), ("UserKnownHostsFile", self.facts["known_hosts"])):
            if not value or any(ord(c) < 32 or ord(c) == 127 or c == '"' for c in value):
                raise Stop(4, "the lease's %s cannot be written into an ssh configuration" % key)
            lines.append("    %s %s" % (key, '"%s"' % value if " " in value else value))
        lines += ["    IdentitiesOnly yes", "    IdentityAgent none", "    StrictHostKeyChecking accept-new", "    BatchMode yes", "    ConnectTimeout 15", "    ServerAliveInterval 30",
                  "    LogLevel ERROR"]
        lines += ["    " + words[1].replace("=", " ", 1) for words in zip(*[iter(sshopts.safe_options())] * 2)]
        lines += ["    " + extra for extra in self.alias_extra()]
        return "\n".join(lines) + "\n"

    def alias_extra(self) -> List[str]:
        """Further lines of the alias block: none for a host that is reached directly. A Mac behind the Namespace gateway gets the `HostKeyAlias` of its lease (the inner sshd's key is kept
        under that name) and the `ProxyCommand` of the hop, built and validated by `lease.ns_proxy_command` (the instance id, the cluster and every path are checked there, and a `%`, quote,
        blank or control character in a path is refused)."""
        if self.gateway is None or self.alias is None:
            return []
        return ["HostKeyAlias %s" % self.alias, "ProxyCommand %s" % lease.ns_proxy_command(self.gateway)]

    def alias_command(self, config: str, remote: str) -> List[str]:
        """`ssh -F <config> -- <alias> <remote>`: a command-only call to a lease's machine whose command line holds neither its address nor its login."""
        if self.alias is None:
            raise Stop(4, "only a lease's machine gets an ssh alias")
        return ["ssh", "-F", config, "--", self.alias, remote]

    def config(self) -> List[str]:
        """`ssh -G`: the effective configuration for the host, printed, with nothing opened. The shared options are on it except `PermitLocalCommand=no`:
        pinned, it would hide a `PermitLocalCommand yes` of the user's configuration from the check that reads it."""
        options: List[str] = []
        index = 0
        while index < len(self.options):
            if self.options[index] == "-o" and self.options[index + 1] == "PermitLocalCommand=no":
                index += 2
                continue
            options.append(self.options[index])
            index += 1
        return ["ssh", "-G"] + options + ["--", self.target]

    def tunnel(self, ports: Sequence[int], adb: bool = True, config: Optional[str] = None) -> List[str]:
        """The one `ssh -N`: this machine's adb port to the host's (`adb`, remote-kvm) and one `-R` per published sandbox port. A Mac has no adb server: `adb=False` keeps the `-R` forwards alone.
        A Mac behind a gateway is reached through the alias of its run-private ssh configuration (`config`): the configuration clears every forward, so the tunnel turns that off for itself
        (`ClearAllForwardings=no` on the command line wins), and the `-R` goes through the Mac's own sshd, which the gateway's command channel leads to."""
        forwards: List[str] = ["-L", forward(ADB_PORT)] if adb else []
        for port in ports:
            forwards += ["-R", forward(port)]
        if self.gateway is not None:
            if adb or config is None or self.alias is None:
                raise Stop(4, "a Mac behind a gateway is reached through its ssh configuration, and has no adb server")
            return ["ssh", "-F", config, "-N", "-o", "ExitOnForwardFailure=yes", "-o", "ClearAllForwardings=no"] + forwards + ["--", self.alias]
        return ["ssh", "-N"] + self.options + ["-o", "ExitOnForwardFailure=yes"] + forwards + ["--", self.target]


def forward(port: int) -> str:
    """One ssh forward of a loopback port to the same port on the other side, built at run time."""
    return "%s:%d:%s:%d" % (LOOPBACK, port, LOOPBACK, port)


def _pinned(known_hosts: str, key: Optional[str]) -> List[str]:
    options = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=%s" % known_hosts,
               "-o", "IdentitiesOnly=yes", "-o", "ServerAliveInterval=15", "-o", "LogLevel=ERROR"] + sshopts.safe_options(forwards=True)    # shared set, once
    if key is not None:
        options += ["-i", key]
    return options


def _private_file(path: Path) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    os.chmod(str(path), 0o600)


def host_from_env(root: Path, run_id: str, environ: Mapping[str, str], variable: str = "DEEP_QA_KVM_SSH") -> Host:
    """The host the user named in `variable`: `DEEP_QA_KVM_SSH` for an emulator host, `DEEP_QA_MAC_SSH` for a Mac (`macssh.py`). The two are read, checked and pinned alike."""
    value = (environ.get(variable) or "").strip()
    if not value:
        if variable == "DEEP_QA_KVM_SSH":
            raise Stop(4, "remote-kvm needs a host: set DEEP_QA_KVM_SSH to one you prepared, or rent one with lease.py create and pass --lease")
        raise Stop(4, "mac-ssh needs a Mac: set %s to one you prepared (a name of your ssh configuration or login@host)" % variable)
    if _HOST_RE.fullmatch(value) is None:
        raise Stop(4, "%s is not a host name, address or login@host (it must not start with a dash or hold a space)" % variable)
    known = paths.run_dir(root, run_id) / "device.known_hosts"
    _private_file(known)
    key = lease.ssh_key_path(environ) if environ.get(lease.SSH_KEY_VAR) else None
    return Host(variable, None, _pinned(str(known), key), value)


def host_from_lease(root: Path, run_id: str, lease_id: str, environ: Mapping[str, str]) -> Host:
    rec = lease.get_record(root, lease_id, need_server=True)
    if rec.get("run_id") != run_id:
        raise Stop(4, "that lease belongs to another run")
    if rec.get("deleted_at"):
        raise Stop(4, "that lease is already deleted")
    if not rec.get("ip") or not rec.get("ssh_user"):
        raise Stop(4, "that lease has no address yet: its machine is not ready")
    if not rec.get("prepared_at"):
        raise Stop(4, "that lease is not prepared: run lease.py prepare first (it installs the pinned SDK on the machine)")
    if rec.get("kind") != lease.KIND_METAL:
        raise Stop(4, "an Android emulator runs on an Elastic Metal lease")
    facts = lease.ssh_facts(rec, environ, root)
    lease.vouch_record(root, rec, environ)                                                  # `leases.json` is the project's: the address and login are the key file's in the state home, or the lease is refused (exit 4) before any ssh
    options = lease.ssh_options(facts, keepalive=15, clear_forwards=False)                  # the tunnel keeps the forwards it names; `Host.command` clears the rest
    return Host("lease", lease_id, options, facts["address"], {"user": facts["user"], "key": facts["key"], "known_hosts": facts["known_hosts"]})


def ssh_failure(what: str, code: int) -> Stop:
    """A failed remote step: what it was and the exit code, never the text ssh printed (it can hold the host)."""
    return Stop(4, "%s failed on the host (exit %d)" % (what, code))


_FORWARD_SETTINGS = {"localforward": "LocalForward", "remoteforward": "RemoteForward", "dynamicforward": "DynamicForward"}


def check_ssh_config(host: Host, environ: Mapping[str, str]) -> None:
    """The user's ssh configuration for `DEEP_QA_KVM_SSH` (or `DEEP_QA_MAC_SSH`) may add forwards or run a local command next to the tunnel's own: refuse it, naming the
    setting (never the host). `ProxyJump` and `ProxyCommand` are the user's way to reach the host and stay allowed. A lease ignores the configuration (`-F`)."""
    if host.source not in ("DEEP_QA_KVM_SSH", "DEEP_QA_MAC_SSH"):
        return
    code, out, _err = run(host.config(), ssh_env(environ), 30.0)
    if code != 0:
        raise ssh_failure("reading the ssh configuration", code)
    for line in out.splitlines():
        key, _space, value = line.strip().partition(" ")
        key, value = key.lower(), value.strip()
        if key in _FORWARD_SETTINGS and value and value.lower() != "none":
            raise Stop(4, "your ssh configuration for %s sets %s: the tunnel's own forwards are the only ones allowed (remove it for this host; "
                          "ProxyJump and ProxyCommand are fine)" % (host.source, _FORWARD_SETTINGS[key]))
        if key == "localcommand" and value and value.lower() != "none":
            raise Stop(4, "your ssh configuration for %s sets LocalCommand: remove it for this host" % host.source)
        if key == "permitlocalcommand" and value.lower() == "yes":
            raise Stop(4, "your ssh configuration for %s sets PermitLocalCommand yes: remove it for this host" % host.source)


LISTEN_WAIT_S = 10.0
LISTEN_POLL_S = 1.0


def check_reverse_listeners(host: Host, ports: Sequence[int], lock: dict, environ: Mapping[str, str]) -> None:
    """Each `-R` port must listen on the host's loopback address only: with `GatewayPorts` set in sshd the forward would be open to the host's network.

    ssh opens its local forwards first and asks for the remote ones afterwards, so a port that is not listening yet is waited for (ten seconds at most,
    one `ss -ltn` a second). A listener on any other address fails the moment it is seen, without waiting for the rest."""
    if not ports:
        return
    deadline = CLOCK() + LISTEN_WAIT_S
    while True:
        code, out = remote(host, lock, "ss -ltn", 30.0, environ=environ)
        if code != 0:
            raise Stop(4, "the listeners on the host could not be read (ss exit %d): the tunnel's ports are not proven to be loopback only (the host needs ss, from iproute2)" % code)
        listening: Dict[int, List[str]] = {}
        for line in out.splitlines():
            columns = line.split()
            if len(columns) >= 5 and columns[0] == "LISTEN":
                address, _colon, port = columns[3].rpartition(":")
                if port.isdigit():
                    listening.setdefault(int(port), []).append(address)
        for port in ports:
            if any(address != LOOPBACK for address in listening.get(port, ())):
                raise Stop(4, "port %d listens beyond the host's loopback address (sshd GatewayPorts is on): the tunnel is torn down" % port)
        absent = [port for port in ports if port not in listening]
        if not absent:
            return
        if CLOCK() >= deadline:
            raise Stop(4, "port %d is not listening on the host after the tunnel opened" % absent[0])
        SLEEP(LISTEN_POLL_S)


def remote(host: Host, lock: dict, script: str, timeout: float = SSH_TIMEOUT_S, input: Optional[str] = None, environ: Optional[Mapping[str, str]] = None) -> Tuple[int, str]:
    """Run `script` on the host with the pinned toolchain exported; `(exit code, stdout)`."""
    command = remote_env(lock) + " " + script
    code, out, _err = run(host.command(command), ssh_env(environ or os.environ), timeout, input)
    return code, out


def ssh_env(environ: Mapping[str, str]) -> Dict[str, str]:
    return {k: environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL") if k in environ}


def remote_preflight(host: Host, api: int, lock: dict, environ: Mapping[str, str]) -> None:
    image = "/".join(provision._entry(IMAGE_PACKAGES[api][0], lock)["packages"][IMAGE_PACKAGES[api][1]]["path"].split(";"))
    script = ("test -r /dev/kvm && test -w /dev/kvm || exit %d; test -x \"$ANDROID_HOME/emulator/emulator\" || exit %d; "
              "test -d \"$ANDROID_HOME\"/%s || exit %d; test -x \"$ANDROID_HOME/cmdline-tools/latest/bin/avdmanager\" || exit %d"
              % (KVM_CODE, EMULATOR_CODE, shlex.quote(image), IMAGE_CODE, AVDMANAGER_CODE))
    code, _out = remote(host, lock, script, 60.0, environ=environ)
    if code == 0:
        return
    reason = {KVM_CODE: "/dev/kvm is not readable and writable for the login (add it to the group kvm)",
              EMULATOR_CODE: "the pinned emulator is not installed there (provision.py install --tool android-sdk on the host)",
              IMAGE_CODE: "the system image of API %d is not installed there (provision.py install --tool %s on the host)" % (api, IMAGE_PACKAGES[api][0]),
              AVDMANAGER_CODE: "avdmanager is not installed there (provision.py install --tool android-sdk on the host)"}.get(code)
    if reason is None:
        raise Stop(4, "the host did not pass the check (exit %d): it needs ssh access, a readable and writable /dev/kvm and the pinned SDK with its emulator" % code)
    raise Stop(4, "the host is not ready: " + reason)


def remote_create_avd(host: Host, api: int, lock: dict, environ: Mapping[str, str]) -> None:
    script = "avdmanager create avd -n %s -k %s -f" % (AVD_NAME, shlex.quote(IMAGE % api))
    code, _out = remote(host, lock, script, STEP_TIMEOUT_S, input="no\n", environ=environ)
    if code != 0:
        raise ssh_failure("avdmanager create avd", code)


# What the host says about its adb server before `up` starts one: `server=old` only on pgrep's answer "found" (exit 0), `server=new` only on its answer "none" (exit 1), and `server=unknown` for every other
# exit (2 for a bad option, 3 for a fatal error, 127 for a missing command, a signal): an adb server that cannot be proven absent is never credited to this run, so `down` never kills it.
SERVER_PROBE = ("if command -v pgrep >/dev/null 2>&1; then pgrep -u \"$(id -u)\" -x adb >/dev/null 2>&1; rc=$?; "
                "if [ \"$rc\" -eq 0 ]; then echo server=old; elif [ \"$rc\" -eq 1 ]; then echo server=new; else echo server=unknown; fi; else echo server=unknown; fi")


def remote_start_emulator(host: Host, run_id: str, lock: dict, environ: Mapping[str, str], flags: Optional[Sequence[str]] = None) -> Tuple[Optional[int], bool, int]:
    """Start the emulator on the host, detached: `(its process id there or None when the answer could not be read, whether this call started the host's adb
    server, the exit code of the ssh call)`. The three come back whatever the code is, so a caller that fails afterwards still knows what to stop: by process
    id, or by AVD name when the id is None. The server counts as started by this call only when `pgrep` there proved that none ran before it (no `pgrep`
    is `server=unknown`, and an adb server that cannot be proven ours is never killed)."""
    if _RUN_RE.fullmatch(run_id) is None:
        raise Stop(2, "invalid run id")
    log = '"$HOME"/.cache/deep-qa/emulator-%s.log' % run_id
    script = ("mkdir -p \"$HOME\"/.cache/deep-qa; " + SERVER_PROBE + "; "
              "adb start-server >/dev/null 2>&1; nohup emulator -avd %s %s </dev/null >%s 2>&1 & echo pid=$!"
              % (AVD_NAME, " ".join(shlex.quote(f) for f in (emulator_flags() if flags is None else flags)), log))
    code, out = remote(host, lock, script, 120.0, environ=environ)
    pid = re.search(r"^pid=([0-9]{2,7})\s*$", out or "", re.M)
    server = re.search(r"^server=(old|new|unknown)\s*$", out or "", re.M)
    return (int(pid.group(1)) if pid else None), (server is not None and server.group(1) == "new"), code


def remote_booted(host: Host, lock: dict, environ: Mapping[str, str], serial: str = SERIAL) -> bool:
    code, out = remote(host, lock, "adb -s %s shell getprop sys.boot_completed" % check_serial(serial), 60.0, environ=environ)
    return code == 0 and out.strip() == "1"


_OUR_EMULATOR = "'^([^ ]*/)?(emulator[A-Za-z0-9_.-]*|qemu-system-[A-Za-z0-9_.-]*) (.* )?-avd %s( |$)'" % AVD_NAME


def remote_stop_emulator(host: Host, pid: Optional[int], lock: dict, environ: Mapping[str, str], serial: str = SERIAL, adb_started: bool = False) -> int:
    """Stop the emulator on the host. A process is touched only when `/proc/<pid>/cmdline` there shows the emulator program started with `-avd deepqa`:
    its console is asked to quit first, then the process is signalled. With no process id (the start's answer was unreadable) every process of the
    login that passes the same test is stopped. The host's adb server is killed only when `up` started it."""
    serial = check_serial(serial)
    ours = "tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null | grep -q -E %s" % _OUR_EMULATOR
    pids = "%d" % int(pid) if pid is not None else "$(pgrep -u \"$(id -u)\" -f -- '-avd %s')" % AVD_NAME
    script = ("for p in %s; do if %s; then adb -s %s emu kill >/dev/null 2>&1; sleep 5; if %s; then kill $p; fi; fi; done" % (pids, ours, serial, ours))
    if adb_started:
        script += "; adb kill-server >/dev/null 2>&1"
    code, _out = remote(host, lock, script, 90.0, environ=environ)
    return code


# ---------------------------------------------------------------- local emulator

def local_create_avd(api: int, env: Mapping[str, str]) -> None:
    code, _out, _err = run(["avdmanager", "create", "avd", "-n", AVD_NAME, "-k", IMAGE % api, "-f"], env, STEP_TIMEOUT_S, input="no\n")
    if code != 0:
        raise Stop(4, "avdmanager create avd failed (exit %d)" % code)


def local_start_adb(env: Mapping[str, str]) -> bool:
    """`adb start-server`: True when this call started the daemon (adb says "daemon not running" and "daemon started successfully" then, and prints nothing
    when one already answered), so `down` stops only a server `up` started. Both streams are read: which one adb uses is not proven."""
    _code, out, err = run(["adb", "start-server"], env, 60.0)
    text = (out or "") + (err or "")
    return "daemon not running" in text or "daemon started successfully" in text


def local_spawn_emulator(env: Mapping[str, str], log: Path, flags: Optional[Sequence[str]] = None) -> int:
    return SPAWN(["emulator", "-avd", AVD_NAME] + list(emulator_flags(available_cores=os.cpu_count()) if flags is None else flags), env=dict(env), log=log)


def local_booted(env: Mapping[str, str], serial: str = SERIAL) -> bool:
    code, out, _err = run(["adb", "-s", check_serial(serial), "shell", "getprop", "sys.boot_completed"], env, 60.0)
    return code == 0 and out.strip() == "1"


def local_stop_emulator(pid: Optional[int], env: Mapping[str, str], serial: str = SERIAL, adb_started: bool = False) -> bool:
    """Stop the emulator of this machine, but only when its process id is known and still shows our emulator: its console first, then SIGTERM. A process that is
    another program is left alone (and its console is not asked to quit), and counts as gone. The adb server is killed only when `up` started it."""
    serial = check_serial(serial)
    state = process_state(pid, is_our_emulator) if pid is not None else "gone"      # no pid: nothing proves a console on this serial is ours, so it is not asked to quit
    if state == "ours":
        run(["adb", "-s", serial, "emu", "kill"], env, 30.0)
    done = True if pid is None or state != "ours" else stop_process(pid, is_our_emulator)
    if adb_started:
        run(["adb", "kill-server"], env, 30.0)
    return done


# ---------------------------------------------------------------- tunnel and processes

def cmdline(pid: int) -> Optional[List[str]]:
    """The words of `PROC_ROOT/<pid>/cmdline`, or None when there is no such process (or it cannot be read)."""
    try:
        raw = (Path(PROC_ROOT) / str(int(pid)) / "cmdline").read_bytes()
    except (OSError, ValueError):
        return None
    return [w.decode("utf-8", "replace") for w in raw.split(b"\0") if w]


def is_our_tunnel(words: Sequence[str]) -> bool:
    """The command line of the tunnel `Host.tunnel` builds: `ssh`, `-N`, `ExitOnForwardFailure=yes` and the forward of the adb port."""
    if not words or os.path.basename(words[0]) != "ssh" or "-N" not in words or "ExitOnForwardFailure=yes" not in words:
        return False
    return any(words[i] == "-L" and words[i + 1] == forward(ADB_PORT) for i in range(len(words) - 1))


def is_our_emulator(words: Sequence[str]) -> bool:
    """The emulator of this plugin: the emulator or its qemu process, started with `-avd deepqa`."""
    if not words or not (guard_tools.is_emulator_program(os.path.basename(words[0]))):
        return False
    return any(words[i] == "-avd" and words[i + 1] == AVD_NAME for i in range(len(words) - 1))


def process_state(pid: int, check: Callable[[Sequence[str]], bool]) -> str:
    """`gone` (no such process), `ours` (its command line passes `check`) or `foreign`."""
    words = cmdline(pid)
    if words is None:
        return "gone"
    return "ours" if check(words) else "foreign"


def process_owned(pid: int) -> bool:
    """Whether `PROC_ROOT/<pid>` belongs to the user that runs this script (a process of another user is never one this plugin started)."""
    try:
        return os.stat(str(Path(PROC_ROOT) / str(int(pid)))).st_uid == os.geteuid()
    except (OSError, ValueError):
        return False


def emulator_alive(pid: Optional[int]) -> bool:
    """Whether the recorded emulator process is still there: a process of this user whose command line is our emulator's (`is_our_emulator`). No signal is sent."""
    return pid is not None and process_state(pid, is_our_emulator) == "ours" and process_owned(pid)


def stop_process(pid: int, check: Callable[[Sequence[str]], bool]) -> bool:
    """Send SIGTERM to `pid` when it is ours, wait for it to end, SIGKILL if it does not. True when nothing of ours is left."""
    if process_state(pid, check) != "ours":
        return True
    try:
        KILL(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    deadline = CLOCK() + STOP_WAIT_S
    while process_state(pid, check) == "ours" and CLOCK() < deadline:
        SLEEP(0.5)
    if process_state(pid, check) == "ours":
        try:
            KILL(pid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except OSError:
            return False
    return process_state(pid, check) != "ours"


def start_tunnel(host: Host, ports: Sequence[int], env: Mapping[str, str]) -> int:
    """Open the one tunnel and wait until this machine's adb port is listening; the process is stopped and Stop 4 raised when it ends first. What ssh
    prints goes nowhere: it can name the host, and no file may."""
    pid = SPAWN(host.tunnel(ports), env=dict(ssh_env(env)), log=None)
    deadline = CLOCK() + TUNNEL_WAIT_S
    while PORT_FREE(ADB_PORT):
        if process_state(pid, is_our_tunnel) != "ours":
            raise Stop(4, "the ssh tunnel ended before it was ready (a forward was refused or the login failed)")
        if CLOCK() >= deadline:
            stop_process(pid, is_our_tunnel)
            raise Stop(4, "the ssh tunnel did not open its forwards in time")
        SLEEP(0.5)
    if process_state(pid, is_our_tunnel) != "ours":
        raise Stop(4, "the ssh tunnel ended right after it opened")
    return pid


def tunnel_alive(pids: Sequence[int]) -> bool:
    return bool(pids) and all(process_state(pid, is_our_tunnel) == "ours" for pid in pids)


# ---------------------------------------------------------------- adb on the device (infrastructure: not guarded)

def wait_booted(booted: Callable[[], bool], what: str) -> None:
    deadline = CLOCK() + BOOT_TIMEOUT_S
    while True:
        if booted():
            return
        if CLOCK() >= deadline:
            raise Stop(4, "the emulator did not finish its boot (sys.boot_completed) in %d seconds on %s" % (BOOT_TIMEOUT_S, what))
        SLEEP(BOOT_POLL_S)


def adb_state(env: Mapping[str, str], serial: str = SERIAL) -> str:
    code, out, _err = run(["adb", "-s", check_serial(serial), "get-state"], env, 30.0)
    return out.strip() if code == 0 and out.strip() else "unknown"


def reverse_ports(ports: Sequence[int], env: Mapping[str, str], serial: str = SERIAL) -> None:
    """`adb reverse tcp:P tcp:P` for each published sandbox port: the device's own loopback reaches the sandbox, and nothing else of this machine."""
    for port in ports:
        code, _out, _err = run(["adb", "-s", check_serial(serial), "reverse", "tcp:%d" % port, "tcp:%d" % port], env, 60.0)
        if code != 0:
            raise Stop(4, "adb reverse of port %d failed (exit %d)" % (port, code))
