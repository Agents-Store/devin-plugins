"""The iOS simulator of a run on a Mac reached over ssh (`--backend mac-ssh`): the Mac, the remote command forms, the simulator's own command line, the choice of the simulator, the one
reverse tunnel, and what is fetched back from the Mac.

The Mac is a `kvm.Host` like the host of `remote-kvm` (one ssh model: `DEEP_QA_MAC_SSH` is read like `DEEP_QA_KVM_SSH`, a lease record gives an alias in a run-private ssh
configuration, the same pinned options, the same refusal of a user configuration that forwards ports). Every process goes through the seams of `kvm.py` (`kvm.RUNNER`, `kvm.SPAWN`,
`kvm.KILL`, `kvm.CLOCK`, `kvm.SLEEP`, `kvm.PROC_ROOT`), so a test starts nothing.

Rules this module keeps:

- **The remote login shell is zsh** (macOS), where an unquoted `$VAR` is not split into words. So nothing here relies on word splitting. A command is one `argv` whose words are each `shlex.quote`d
  and joined into one line, and the line travels as the single quoted argument of `/bin/sh -c` (`sh_command`: zsh sees three words and no metacharacter of its own); a script of several lines is
  sent as `/bin/bash -s` with the text on standard input (`BASH_STDIN`). A unit test pins both forms.
- **A simulator is named by its UDID only.** `simctl_argv` refuses `booted`, `all` and a name: another simulator on the Mac is not this run's. Every call but `list` names the UDID.
- **An existing simulator is used, never created.** `choose_simulator` takes an available iPhone of the newest iOS runtime that is shut down; no runtime or no iPhone is a refusal that names the
  step that fixes it (`xcodebuild -downloadPlatform iOS`, which belongs to the prepare step of a Mac lease). `simctl create` is UNVERIFIED and never used.
- **The simulator shares the Mac's network**, so `localhost` on it is the Mac. The only thing that reaches back to this machine is one `ssh -N` with an `-R 127.0.0.1:P:127.0.0.1:P` for each
  published sandbox port P (`Host.tunnel(ports, adb=False)`), and each of them must listen on the Mac's loopback address only (`check_listeners`).
- **A sandbox on a Docker-host lease is reached by the Mac, never by this machine** (`hop_up`): the Mac makes its own ed25519 key, `remote.py authorize-hop` puts the public half on the lease as ONE restricted line, and one `ssh -N -f -L 127.0.0.1:P:127.0.0.1:P`
  runs ON THE MAC (the host key of the lease pinned, only the hop key, no agent). The only listener is on the Mac's loopback; this machine opens no tunnel and no socket. Every script that holds the lease's address or login goes to the Mac on standard input; the key stays in the
  Mac's folder `deepqa-hop-<run>` (mode 0700). `hop_down` kills that one ssh (recorded pid, command line checked), removes the folder and runs `revoke-hop`.
- Paths on the Mac are relative to the login's home (the folder an ssh command starts in), so the login's name is never on a command line, in the ledger or in a file here.
- The Mac is used and never shown: no message, file or ledger entry holds its address or login, and the text an ssh command printed is never repeated.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import re
import shlex
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
import cmdline  # noqa: E402
import common  # noqa: E402
from common import paths  # noqa: E402
import devstate  # noqa: E402
import kvm  # noqa: E402
import lease  # noqa: E402
import provision  # noqa: E402
import remote as remote_mod  # noqa: E402
import tools as guard_tools  # noqa: E402

ENV_VAR = "DEEP_QA_MAC_SSH"
SURFACE = "ios"
REMOTE_PLATFORM = "darwin-arm64"                    # the tools of a Mac are the pinned darwin-arm64 builds, whatever this machine is
LOOPBACK = kvm.LOOPBACK
SH = "/bin/sh"
BASH_STDIN = "/bin/bash -s"                         # the form of a script of several lines: the text goes on standard input
SIMCTL = ("xcrun", "simctl")
RUNTIME_PREFIX = "com.apple.CoreSimulator.SimRuntime.iOS-"
SSH_TIMEOUT_S = 120.0
BOOT_TIMEOUT_S = 600.0                              # `bootstatus -b` took 20 s on a Mac of 2026-12-12; a cold one may take minutes
LIST_TIMEOUT_S = 60.0
LISTEN_WAIT_S = 15.0
LISTEN_POLL_S = 1.0
TUNNEL_WAIT_S = 30.0
HOP_FOLDER = "deepqa-hop-%s"                         # the hop's folder on the Mac: its own key, the lease's host key line, the address and login, the ssh's pid; mode 0700, removed by `down`
HOP_SSH_PORT = 22                                   # the lease's ssh port (`lease.ssh_options` names no other)
HOP_REACH_S = 10                                    # `nc -z -w`: the Mac's own look at the lease's ssh port
HOP_START_CODE, HOP_PID_CODE = 71, 72               # the exit codes of the start script
HOP_KEY_TYPES = re.compile(r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521))", re.ASCII)
HOP_KEY_BLOB = re.compile(r"[A-Za-z0-9+/]{16,2048}={0,2}", re.ASCII)
MAX_HOP_HOST_KEYS = 8
FOLDER = "deepqa-ios-%s"                            # the run's folder on the Mac: the built `.app` and the screenshots, removed by `down`
MAESTRO_FOLDER = "deepqa-maestro-%s-%d"             # one Maestro run's work folder on the Mac
FETCH_LIMIT = 256 * 1024 ** 2
FETCH_MEMBERS = 5000
DOWNLOAD_PLATFORM = "xcodebuild -downloadPlatform iOS (a step of the Mac's preparation, never run by this plugin's device wrapper)"
_UDID_RE = devstate.UDID_RE
_RUN_RE = paths.RUN_ID_RE
_SUBCOMMANDS_WITHOUT_UDID = frozenset(("list",))
_SUBCOMMANDS = frozenset(("list", "boot", "bootstatus", "shutdown", "install", "uninstall", "launch", "terminate", "openurl", "io", "keychain", "get_app_container"))
_NAME_RE = re.compile(r"iPhone (\d{1,3})(.*)")
_NETSTAT_RE = re.compile(r"^tcp[46]?\s+\d+\s+\d+\s+(\S+)\s+\S+\s+LISTEN\s*$")


# ---------------------------------------------------------------- the remote command forms (zsh is the login shell)

def sh_line(argv: Sequence[str]) -> str:
    """`argv` as one line of `/bin/sh`: every word `shlex.quote`d, so that no word is ever split, expanded or read as a metacharacter."""
    words = [str(word) for word in argv]
    if not words or any("\x00" in word or "\n" in word for word in words):
        raise ValueError("a remote command is words without a line break or a NUL")
    return " ".join(shlex.quote(word) for word in words)


def sh_command(argv: Sequence[str]) -> str:
    """The remote command of `argv` for an ssh call to a Mac: `/bin/sh -c '<the quoted line>'`. The login shell (zsh) sees three words and one single-quoted string, and `/bin/sh` reads the line
    with word splitting the way POSIX has it. The quoting is always on, so the form never depends on what the line holds."""
    return sh_command_line(sh_line(argv))


def sh_command_line(line: str) -> str:
    """`/bin/sh -c '<line>'` for a line the caller built (words quoted by `sh_line`, joined by its own `&&`): the same three words and one quoted string for the login shell."""
    if not isinstance(line, str) or not line or "\x00" in line or "\n" in line:
        raise ValueError("a remote command line is one line without a NUL")
    return "%s -c '%s'" % (SH, line.replace("'", "'\"'\"'"))


def script_command() -> str:
    """The remote command of a script that goes on standard input: `/bin/bash -s`."""
    return BASH_STDIN


# ---------------------------------------------------------------- the simulator's command line

def simctl_argv(*args: str) -> List[str]:
    """`xcrun simctl ARGS`: a known subcommand, and for every one but `list` the UDID of a simulator right after it (`booted`, `all`, a name and a missing id are ValueError)."""
    words = [str(word) for word in args]
    if not words or words[0] not in _SUBCOMMANDS:
        raise ValueError("an unknown simctl subcommand")
    if words[0] not in _SUBCOMMANDS_WITHOUT_UDID and (len(words) < 2 or _UDID_RE.fullmatch(words[1]) is None):
        raise ValueError("every simctl call names the simulator by its UDID: booted, all and a name are other simulators")
    return list(SIMCTL) + words


def list_argv() -> List[str]:
    return simctl_argv("list", "devices", "available", "-j")


def guarded_class(argv: Sequence[str]) -> str:
    """The class the guard gives a command that is run on the Mac (`mutate` for what it does not know)."""
    found = guard_tools.required_class(list(argv))
    return found if found is not None else "mutate"


# ---------------------------------------------------------------- choosing the simulator

@dataclass(frozen=True)
class Simulator:
    udid: str
    name: str
    runtime: str                  # the runtime identifier, `com.apple.CoreSimulator.SimRuntime.iOS-26-2`
    state: str

    @property
    def version(self) -> Tuple[int, ...]:
        return runtime_version(self.runtime) or ()

    @property
    def major(self) -> int:
        return self.version[0]


def runtime_version(identifier: str) -> Optional[Tuple[int, ...]]:
    """`(26, 2)` for `com.apple.CoreSimulator.SimRuntime.iOS-26-2`; None for another system (watchOS, tvOS, visionOS) or a name that is no runtime."""
    if not isinstance(identifier, str) or not identifier.startswith(RUNTIME_PREFIX):
        return None
    found = re.fullmatch(r"(\d{1,3})(?:-(\d{1,3}))*", identifier[len(RUNTIME_PREFIX):])
    if found is None:
        return None
    return tuple(int(part) for part in identifier[len(RUNTIME_PREFIX):].split("-"))


def parse_devices(text: str) -> List[Simulator]:
    """The simulators of `xcrun simctl list devices available -j`: a mapping keyed by runtime identifier whose values are lists of devices with a `name` and a `udid` (the real output
    wraps the mapping in an object under `devices`; both are read). A simulator of a system other than iOS is left out. Stop 4 for text that is no such list."""
    try:
        data = json.loads(text)
    except ValueError:
        raise Stop(4, "the list of simulators on the Mac is not JSON (xcrun simctl list devices available -j)") from None
    mapping = data.get("devices") if isinstance(data, dict) and isinstance(data.get("devices"), dict) else data
    if not isinstance(mapping, dict):
        raise Stop(4, "the list of simulators on the Mac has an unexpected shape")
    found: List[Simulator] = []
    for runtime, devices in mapping.items():
        if runtime_version(runtime) is None or not isinstance(devices, list):
            continue
        for device in devices:
            if not isinstance(device, dict) or device.get("isAvailable") is False:
                continue
            udid, name = device.get("udid"), device.get("name")
            if isinstance(udid, str) and _UDID_RE.fullmatch(udid) and isinstance(name, str) and 0 < len(name) <= 80:
                found.append(Simulator(udid, name, runtime, str(device.get("state") or "")))
    return found


def _model_rank(name: str) -> Tuple[int, int]:
    """Which iPhone of a runtime to take: the plain model of the highest number first (`iPhone 17`), then another variant (`iPhone 17 Pro`, `iPhone 16e`), the `SE` last."""
    found = _NAME_RE.fullmatch(name)
    if found is None:
        return (0, 0)
    return (1 if found.group(2).strip() else 2, int(found.group(1)))


def choose_simulator(simulators: Sequence[Simulator]) -> Simulator:
    """An existing, shut down iPhone of the newest iOS runtime that has one. Stop 4 with the step that fixes it when the Mac has no iOS runtime, or no iPhone that is free: nothing is created."""
    runtimes = {sim.runtime for sim in simulators}
    if not runtimes:
        raise Stop(4, "the Mac has no iOS simulator runtime: install one first (%s)" % DOWNLOAD_PLATFORM)
    iphones = [sim for sim in simulators if sim.name.startswith("iPhone")]
    if not iphones:
        raise Stop(4, "the Mac has an iOS runtime but no iPhone simulator for it: nothing is created here (%s, or create one yourself)" % DOWNLOAD_PLATFORM)
    free = [sim for sim in iphones if sim.state in ("Shutdown", "")]
    if not free:
        raise Stop(4, "every iPhone simulator of the Mac is already booted by someone else: shut one down, this plugin boots only a simulator that was off")
    newest = max(sim.version for sim in free)
    candidates = [sim for sim in free if sim.version == newest]
    return sorted(candidates, key=lambda sim: (tuple(-n for n in _model_rank(sim.name)), sim.name, sim.udid))[0]


_SDK_RE = re.compile(r"-sdk iphonesimulator(\d+(?:\.\d+)*)\s*$", re.M)


def simulator_sdk(text: str) -> Optional[str]:
    """The version of the iOS Simulator SDK in the output of `xcodebuild -showsdks` (`-sdk iphonesimulator26.1`), or None when there is none (no Xcode, or one without the iOS platform)."""
    found = _SDK_RE.findall(text or "")
    return max(found, key=lambda v: tuple(int(part) for part in v.split("."))) if found else None


# ---------------------------------------------------------------- the Mac

def host_from_env(root: Path, run_id: str, environ: Mapping[str, str]) -> kvm.Host:
    """The Mac in `DEEP_QA_MAC_SSH`, read like `DEEP_QA_KVM_SSH`. A bare IP address is refused: the guard reads an address on a command line as a target of its own."""
    host = kvm.host_from_env(root, run_id, environ, ENV_VAR)
    if cmdline.is_ip_literal(host.target):
        raise Stop(4, "the Mac is named by a bare IP address: the guard reads an address on a command line as a target of its own and refuses it; name the Mac as login@address or by a name "
                      "of your ssh configuration (%s)" % ENV_VAR)
    return host


def host_from_lease(root: Path, run_id: str, lease_id: str, environ: Mapping[str, str]) -> kvm.Host:
    """The Mac of a lease record (its alias goes into a run-private ssh configuration, so no address is on a guarded command line). A record of another kind is refused, and so is a Scaleway Mac whose address and login
    the lease's key file in the state home does not vouch for (`lease.vouch_record`). A Namespace Mac is reached through the gateway by its instance id and has no such file."""
    rec = lease.get_record(root, lease_id, need_server=True)
    if rec.get("run_id") != run_id:
        raise Stop(4, "that lease belongs to another run")
    if rec.get("deleted_at"):
        raise Stop(4, "that lease is already deleted")
    if rec.get("kind") == lease.KIND_NS:
        if not rec.get("prepared_at"):
            raise Stop(4, "that lease is not prepared: run lease.py prepare first (it switches the Mac's sshd on and installs the pinned tools)")
        facts = lease.ns_facts(rec, environ, root)                  # validated: the instance id, the cluster and every path of the ProxyCommand
        return kvm.Host("lease", lease_id, [], kvm.LOOPBACK, {"user": facts["user"], "key": facts["key"], "known_hosts": facts["known_hosts"]}, gateway=facts)
    if rec.get("kind") != lease.KIND_APPLE:
        raise Stop(4, "a simulator runs on a Mac lease (apple-silicon or namespace-macos)")
    if not rec.get("ip") or not rec.get("ssh_user"):
        raise Stop(4, "that lease has no address yet: its machine is not ready")
    facts = lease.ssh_facts(rec, environ, root)
    lease.vouch_record(root, rec, environ)                          # `leases.json` is the project's: the address and login are the key file's in the state home, or the lease is refused (exit 4) before any ssh
    options = lease.ssh_options(facts, keepalive=15, clear_forwards=False)
    return kvm.Host("lease", lease_id, options, facts["address"], {"user": facts["user"], "key": facts["key"], "known_hosts": facts["known_hosts"]})


def host_of(root: Path, run_id: str, dev_or_lease: Any, environ: Mapping[str, str]) -> kvm.Host:
    """The Mac of a device record, of a lease id, or of `DEEP_QA_MAC_SSH` (None)."""
    if isinstance(dev_or_lease, devstate.Device):
        return host_from_lease(root, run_id, str(dev_or_lease.lease), environ) if dev_or_lease.ssh == "lease" else host_from_env(root, run_id, environ)
    return host_from_lease(root, run_id, dev_or_lease, environ) if dev_or_lease is not None else host_from_env(root, run_id, environ)


CONFIG_FILE = "ssh_config"


def write_alias_config(host: kvm.Host, folder: Path) -> Optional[str]:
    """For a lease's Mac: the run-private ssh configuration (mode 0600) in `folder`, so that a guarded command line names an alias and never the address. None for a Mac the user named."""
    if host.alias is None:
        return None
    path = Path(folder) / CONFIG_FILE
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(host.alias_config().encode("utf-8"))
    os.chmod(str(path), 0o600)
    return str(path)


def forget_alias_config(folder: Path) -> None:
    """Remove the run-private ssh configuration (it holds a lease's address); a file that is not there is fine."""
    try:
        os.unlink(str(Path(folder) / CONFIG_FILE))
    except OSError:
        pass


def ssh_argv(host: kvm.Host, config: Optional[str], remote: str) -> List[str]:
    """The ssh command line for one remote command: through the alias of a lease, else with the options of the user's host."""
    return host.alias_command(config, remote) if host.alias is not None and config is not None else host.command(remote)


def ssh_env(environ: Mapping[str, str]) -> Dict[str, str]:
    return kvm.ssh_env(environ)


def remote_run(host: kvm.Host, argv: Sequence[str], environ: Mapping[str, str], timeout: float = SSH_TIMEOUT_S, config: Optional[str] = None) -> Tuple[int, str]:
    """One command on the Mac, unguarded (the run's infrastructure): `(exit code, standard output)`. What ssh printed on the error stream is dropped."""
    code, out, _err = kvm.run(ssh_argv(host, config, sh_command(argv)), ssh_env(environ), timeout)
    return code, out


def remote_script(host: kvm.Host, text: str, environ: Mapping[str, str], timeout: float = SSH_TIMEOUT_S, config: Optional[str] = None) -> Tuple[int, str]:
    """A script of several lines on the Mac, as `/bin/bash -s` with the text on standard input (never as a quoted argument): `(exit code, standard output)`."""
    code, out, _err = kvm.run(ssh_argv(host, config, script_command()), ssh_env(environ), timeout, text)
    return code, out


SUDO_VAR = "DEEP_QA_MAC_SUDO_PASSWORD"


def sudo_password(environ: Mapping[str, str]) -> Optional[str]:
    """The sudo password of the Mac's login, when the user set `DEEP_QA_MAC_SUDO_PASSWORD` (a Mac that needs none, such as the one probed on 2026-12-12, leaves it unset). Stop 4 for one that holds a line
    break: it could not be one line of standard input."""
    value = environ.get(SUDO_VAR) or None
    if value is not None and any(c in value for c in "\r\n\x00"):
        raise Stop(4, "%s holds a line break, which a password on standard input cannot carry" % SUDO_VAR)
    return value


def remote_sudo(host: kvm.Host, argv: Sequence[str], environ: Mapping[str, str], timeout: float = SSH_TIMEOUT_S, config: Optional[str] = None) -> Tuple[int, str]:
    """`argv` as root on the Mac (unguarded: the Mac's own preparation, for instance `xcodebuild -runFirstLaunch`). The password goes on STANDARD INPUT only (`sudo -S -p ''`, one line); it is in no
    argument, no environment variable of a process here and no file. Without a password the command is `sudo -n`, which fails at once when the Mac asks for one."""
    password = sudo_password(environ)
    command = ["sudo", "-S", "-p", "", "--"] + list(argv) if password is not None else ["sudo", "-n", "--"] + list(argv)
    code, out, _err = kvm.run(ssh_argv(host, config, sh_command(command)), ssh_env(environ), timeout, None if password is None else password + "\n")
    return code, out


def ssh_failure(what: str, code: int) -> Stop:
    return kvm.ssh_failure(what, code)


def mac_of(root: Path, run_id: str, dev: devstate.Device, environ: Mapping[str, str]) -> Tuple[kvm.Host, Optional[str]]:
    """`(the Mac's host, the alias configuration of a lease or None)` of an iOS device; the configuration is written into the run's private `device` folder."""
    host = host_of(root, run_id, dev, environ)
    work = paths.run_dir(root, run_id) / "device"
    work.mkdir(mode=0o700, exist_ok=True)
    return host, write_alias_config(host, work)


def guarded_argv(root: Path, run_id: str, dev: devstate.Device, host: kvm.Host, config: Optional[str], argv: Sequence[str], *, timeout: float, cls: Optional[str] = None) -> List[str]:
    """The guard's command line for one command that acts on the app, run on the Mac: `qa_guard.py run --target app:<bundle> --surface ios --class <class> -- ssh ... /bin/sh -c '<argv>'`. The
    class is the guard's own reading of `argv` (`guarded_class`), so the wrapper and the gate always agree."""
    return common.guarded(Path(root), "app:" + dev.app, cls or guarded_class(argv), run_id, SURFACE, timeout, ssh_argv(host, config, sh_command(argv)))


# ---------------------------------------------------------------- the simulator: list, boot, shut down

def list_simulators(host: kvm.Host, environ: Mapping[str, str], config: Optional[str] = None) -> List[Simulator]:
    code, out = remote_run(host, list_argv(), environ, LIST_TIMEOUT_S, config)
    if code != 0:
        raise ssh_failure("xcrun simctl list", code)
    return parse_devices(out)


def boot_device(host: kvm.Host, udid: str, environ: Mapping[str, str], config: Optional[str] = None) -> None:
    """`simctl boot UDID` (infrastructure, not guarded). A failure leaves nothing for the caller to undo: the simulator is not this run's."""
    code, _out = remote_run(host, simctl_argv("boot", udid), environ, SSH_TIMEOUT_S, config)
    if code != 0:
        raise ssh_failure("xcrun simctl boot", code)


def wait_booted(host: kvm.Host, udid: str, environ: Mapping[str, str], config: Optional[str] = None) -> None:
    """`simctl bootstatus UDID -b`: it returns when the simulator is up (20 s on a Mac of 2026-12-12)."""
    code, _out = remote_run(host, simctl_argv("bootstatus", udid, "-b"), environ, BOOT_TIMEOUT_S, config)
    if code != 0:
        raise ssh_failure("xcrun simctl bootstatus", code)


def shutdown(host: kvm.Host, udid: str, environ: Mapping[str, str], config: Optional[str] = None) -> int:
    """`simctl shutdown UDID`; the exit code (a simulator that is off already is not a failure for `down`: the caller reads it as it likes)."""
    code, _out = remote_run(host, simctl_argv("shutdown", udid), environ, SSH_TIMEOUT_S, config)
    return code


def remove_folders(host: kvm.Host, run_id: str, environ: Mapping[str, str], config: Optional[str] = None) -> int:
    """Remove what this run put on the Mac: `deepqa-ios-<run>` and the `deepqa-maestro-<run>-<n>` folders. Nothing else is named, and the run id is checked first."""
    if _RUN_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    code, _out = remote_script(host, "cd \"$HOME\" && rm -rf -- %s %s\n" % (shlex.quote(FOLDER % run_id), shlex.quote("deepqa-maestro-%s-" % run_id) + "*"), environ, SSH_TIMEOUT_S, config)
    return code


# ---------------------------------------------------------------- the one reverse tunnel

def is_our_tunnel(words: Sequence[str]) -> bool:
    """The command line of the tunnel `Host.tunnel(ports, adb=False)` builds: `ssh`, `-N`, `ExitOnForwardFailure=yes`, at least one `-R` of a loopback port to the same port, and no `-L`."""
    words = list(words)
    if not words or os.path.basename(words[0]) != "ssh" or "-N" not in words or "ExitOnForwardFailure=yes" not in words:
        return False
    if "-L" in words or "-D" in words:
        return False
    remote = [words[i + 1] for i in range(len(words) - 1) if words[i] == "-R"]
    shape = re.compile(r"%s:(\d+):%s:(\d+)" % (re.escape(LOOPBACK), re.escape(LOOPBACK)))
    return bool(remote) and all(shape.fullmatch(value) is not None and shape.fullmatch(value).group(1) == shape.fullmatch(value).group(2) for value in remote)


def tunnel_alive(pids: Sequence[int]) -> bool:
    return bool(pids) and all(kvm.process_state(pid, is_our_tunnel) == "ours" for pid in pids)


def parse_listeners(text: str) -> Dict[int, List[str]]:
    """`{port: [address, ...]}` of the listening TCP sockets in the output of `netstat -an -p tcp` (macOS writes `127.0.0.1.3000`, `::1.3000`, `*.3000`)."""
    found: Dict[int, List[str]] = {}
    for line in text.splitlines():
        match = _NETSTAT_RE.match(line.strip())
        if match is None:
            continue
        address, _dot, port = match.group(1).rpartition(".")
        if port.isdigit() and address:
            found.setdefault(int(port), []).append(address)
    return found


def check_listeners(host: kvm.Host, ports: Sequence[int], environ: Mapping[str, str], config: Optional[str] = None, alive: Optional[Callable[[], bool]] = None, hop: bool = False) -> None:
    """Each `-R` port must listen on the Mac's loopback address only (a sshd with `GatewayPorts` would open it to the Mac's network). ssh asks for the remote forwards after it connects, so a
    port that is not listening yet is waited for (`LISTEN_WAIT_S`), unless the tunnel's process ended meanwhile (`alive` says so: the wait is then pointless); a listener on any other
    address fails at once. With `hop` the ports are the ones of the Mac's own ssh to the Docker host (`-L`), and the messages say so."""
    if not ports:
        return
    what = "the hop's ssh" if hop else "the ssh tunnel"
    deadline = kvm.CLOCK() + LISTEN_WAIT_S
    while True:
        if alive is not None and not alive():
            raise Stop(4, "%s ended before it was ready (a forward was refused or the login failed)" % what)
        code, out = remote_run(host, ["netstat", "-an", "-p", "tcp"], environ, 30.0, config)
        if code != 0:
            raise Stop(4, "the listeners on the Mac could not be read (netstat exit %d): the ports of %s are not proven to be loopback only" % (code, what))
        listening = parse_listeners(out)
        for port in ports:
            if any(address not in (LOOPBACK, "::1") for address in listening.get(port, ())):
                raise Stop(4, ("port %d listens beyond the Mac's loopback address: the hop is torn down" % port) if hop else "port %d listens beyond the Mac's loopback address (sshd GatewayPorts is on): the tunnel is torn down" % port)
        absent = [port for port in ports if port not in listening]
        if not absent:
            return
        if kvm.CLOCK() >= deadline:
            raise Stop(4, "port %d is not listening on the Mac after %s opened" % (absent[0], "the hop's ssh" if hop else "the tunnel"))
        kvm.SLEEP(LISTEN_POLL_S)


def start_tunnel(host: kvm.Host, ports: Sequence[int], environ: Mapping[str, str], config: Optional[str] = None) -> Optional[int]:
    """Open the one tunnel (`-R` per published port, no `-L`: a Mac has no adb server) and check that it stays up and listens on the loopback address only; None when no port is published.
    What ssh prints goes nowhere: it can name the Mac. The process is stopped when a check fails."""
    if not ports:
        return None
    pid = kvm.SPAWN(host.tunnel(sorted(ports), adb=False, config=config), env=dict(ssh_env(environ)), log=None)
    try:
        started = kvm.CLOCK()
        while kvm.process_state(pid, is_our_tunnel) == "ours" and kvm.CLOCK() - started < 1.0:
            kvm.SLEEP(0.5)
        if kvm.process_state(pid, is_our_tunnel) != "ours":
            raise Stop(4, "the ssh tunnel ended before it was ready (a forward was refused or the login failed)")
        check_listeners(host, ports, environ, config, alive=lambda: kvm.process_state(pid, is_our_tunnel) == "ours")
        if kvm.process_state(pid, is_our_tunnel) != "ours":
            raise Stop(4, "the ssh tunnel ended right after it opened")
    except BaseException:
        kvm.stop_process(pid, is_our_tunnel)
        raise
    return pid


# ---------------------------------------------------------------- the hop: the Mac dials the Docker host that runs the sandbox (plan 6, B7)

def lease_host_keys(known_hosts: str, address: str) -> List[str]:
    """The lease's host keys as lines of a known-hosts file for the Mac (`<address> <type> <key>`), read from the lease's own private known-hosts file (its names are hashed): only an ed25519, ecdsa or rsa key of plain base64. Stop 4 for none: the
    controller has not reached that machine yet, so there is no host key to pin."""
    found: List[str] = []
    try:
        with open(known_hosts, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read(1024 * 1024).splitlines()
    except OSError:
        lines = []
    for line in lines:
        parts = line.split()
        if len(parts) < 3 or parts[0].startswith(("@", "#")):
            continue
        if HOP_KEY_TYPES.fullmatch(parts[1]) is None or HOP_KEY_BLOB.fullmatch(parts[2]) is None:
            continue
        entry = "%s %s %s" % (address, parts[1], parts[2])
        if entry not in found and len(found) < MAX_HOP_HOST_KEYS:
            found.append(entry)
    if not found:
        raise Stop(4, "no host key of the Docker host is known here yet: reach the machine once (remote.py push or status) before the Mac is sent to it")
    return found


def _hop_head(run_id: str, step: str) -> str:
    if _RUN_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "# deepqa-hop %s\nset -eu\numask 077\ncd \"$HOME\"\nD=%s\n" % (step, HOP_FOLDER % run_id)


def hop_reach_script(address: str) -> str:
    """The Mac's own look at the lease's ssh port (`nc -z`): it runs before anything is authorized, so a Mac that cannot reach the machine leaves nothing behind. The address is in the text of a script on standard input, never in an argument."""
    return "# deepqa-hop reach\nnc -z -w %d %s %d </dev/null >/dev/null 2>&1\n" % (HOP_REACH_S, shlex.quote(address), HOP_SSH_PORT)


# What the Mac does with a pid: it is ours only when its command line is an ssh with the hop's own key and a loopback forward, so a pid that another program reuses is never signalled. The pids are the recorded one and every process of this
# user whose command line holds the hop key's path (an ssh that started but whose pid was not written down is found that way).
_HOP_IS_OURS = ('is_ours() { local c; c=$(ps -ww -p "$1" -o command= 2>/dev/null </dev/null) || return 1; case "${c%% *}" in ssh|*/ssh) ;; *) return 1 ;; esac; '
                'case "$c" in *" -i $HOME/$D/key "*) ;; *) return 1 ;; esac; case "$c" in *" -L 127.0.0.1:"*) return 0 ;; esac; return 1; }\n')
_HOP_PIDS = 'pids=$(cat "$D/pid" 2>/dev/null; pgrep -u "$(id -u)" -f -- "$HOME/$D/key" 2>/dev/null </dev/null || true)\n'
_HOP_STOP_OURS = ('for p in $pids; do case "$p" in ""|*[!0-9]*) continue ;; esac; if is_ours "$p"; then kill "$p" 2>/dev/null; fi; done\n'
                  'n=0; while [ "$n" -lt 5 ]; do any=0; for p in $pids; do case "$p" in ""|*[!0-9]*) continue ;; esac; if is_ours "$p"; then any=1; fi; done; [ "$any" = 0 ] && break; sleep 1; n=$((n+1)); done\n'
                  'for p in $pids; do case "$p" in ""|*[!0-9]*) continue ;; esac; if is_ours "$p"; then kill -9 "$p" 2>/dev/null; fi; done\n')


def hop_keygen_script(run_id: str) -> str:
    """Make the hop's folder (0700) and the Mac's own ed25519 key in it; only the public line is printed. A hop folder that an earlier run left is cleaned first (its ssh is stopped only when it is ours)."""
    return (_hop_head(run_id, "keygen").replace("set -eu\n", "set -u\n") + _HOP_IS_OURS + _HOP_PIDS + _HOP_STOP_OURS + 'set -e\nrm -rf -- "$D"\nmkdir -m 700 "$D"\n'
            'ssh-keygen -q -t ed25519 -N "" -C "$D" -f "$D/key" </dev/null >/dev/null 2>&1\ncat "$D/key.pub"\n')


def hop_target_script(run_id: str, address: str, login: str, host_keys: Sequence[str]) -> str:
    """Put the lease's address, login and host key lines into the hop's folder (mode 0600), for the start script to read."""
    lines = "".join("printf '%%s\\n' %s >> \"$D/known_hosts\"\n" % shlex.quote(line) for line in host_keys)
    return (_hop_head(run_id, "target") + "printf '%%s\\n' %s > \"$D/address\"\nprintf '%%s\\n' %s > \"$D/login\"\n: > \"$D/known_hosts\"\n" % (shlex.quote(address), shlex.quote(login)) + lines)


def hop_start_script(run_id: str, ports: Sequence[int]) -> str:
    """ONE `ssh -N -f` with a `-L 127.0.0.1:P:127.0.0.1:P` per port, on the Mac: the lease's host key pinned (`StrictHostKeyChecking=yes`, the folder's known-hosts file), only the hop's key, no agent, no configuration file, a forward that fails ends it. Its pid (found
    by the hop key's path in the command line, exactly one) is written to the folder. Exit 71: ssh did not start; 72: its process was not found."""
    forwards = " ".join("-L 127.0.0.1:%d:127.0.0.1:%d" % (port, port) for port in sorted(ports))
    options = ("-N -f -F /dev/null -o ExitOnForwardFailure=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o \"UserKnownHostsFile=$HOME/$D/known_hosts\" -o IdentitiesOnly=yes "
               "-o IdentityAgent=none -o GatewayPorts=no -o ConnectTimeout=15 -o ServerAliveInterval=15 -o LogLevel=ERROR -i \"$HOME/$D/key\" -l \"$login\"")
    pid_part = ('pids=$(pgrep -u "$(id -u)" -f -- "$HOME/$D/key" </dev/null) || exit %d\n'
                'case "$pids" in ""|*[!0-9]*) exit %d ;; esac\n'
                'printf "%%s\\n" "$pids" > "$D/pid"\n') % (HOP_PID_CODE, HOP_PID_CODE)
    return (_hop_head(run_id, "start") + 'address=$(cat "$D/address"); login=$(cat "$D/login")\n'
            + 'ssh %s %s -- "$address" </dev/null || exit %d\n' % (options, forwards, HOP_START_CODE) + pid_part)


def hop_alive_script(run_id: str) -> str:
    """Exit 0 when the hop's recorded pid is an ssh of ours (see `_HOP_IS_OURS`), 1 when it is not."""
    return (_hop_head(run_id, "alive").replace("set -eu\n", "set -u\n") + _HOP_IS_OURS
            + 'p=$(cat "$D/pid" 2>/dev/null) || exit 1\ncase "$p" in ""|*[!0-9]*) exit 1 ;; esac\nis_ours "$p"\n')


def hop_stop_script(run_id: str) -> str:
    """Stop the hop's ssh when it is ours (TERM, then KILL after five seconds), then remove the folder with its key, address and login. A pid that is not ours is left alone."""
    return (_hop_head(run_id, "stop").replace("set -eu\n", "set -u\n") + _HOP_IS_OURS + _HOP_PIDS + _HOP_STOP_OURS + 'rm -rf -- "$D"\n[ ! -e "$D" ]\n')


def hop_alive(host: kvm.Host, run_id: str, environ: Mapping[str, str], config: Optional[str] = None) -> bool:
    """Whether the hop's ssh on the Mac is still ours and running (`status` shows it)."""
    code, _out = remote_script(host, hop_alive_script(run_id), environ, SSH_TIMEOUT_S, config)
    if code == 0:
        return True
    if code == 1:
        return False
    raise ssh_failure("the check of the hop's ssh", code)


def route_alive(root: Path, run_id: str, dev: devstate.Device, environ: Mapping[str, str]) -> bool:
    """Whether the way from the simulator to the sandbox is up: the Mac's own ssh to the Docker host for a hop device, the one reverse tunnel's process here for any other."""
    if dev.hop is None:
        return tunnel_alive(dev.tunnels)
    host, config = mac_of(root, run_id, dev, environ)
    return hop_alive(host, run_id, environ, config)


def hop_manual_step(lease_id: str, remote_run: str) -> str:
    """What to do when the key line could not be removed from the Docker host: the one line, found by its marker (a name, no address); it also dies with the machine."""
    return ("remove the line that ends in `%s` from ~/.ssh/authorized_keys on the Docker host, or run `remote.py revoke-hop --lease %s --run %s`; the line also dies with the machine"
            % (remote_mod.hop_marker(remote_run, lease_id), lease_id, remote_run))


def hop_down(root: Path, run_id: str, host: kvm.Host, lease_id: str, remote_run: str, environ: Mapping[str, str], config: Optional[str] = None) -> List[str]:
    """Take the hop away: stop its ssh on the Mac and remove its folder, then `revoke-hop` on the Docker host (a lease whose record says it is deleted has no line left to remove). Every step is tried, whatever the one before it raised (an error that is not a `Stop`
    is a problem too, `(unexpected error)`, never repeated); the list holds one plain sentence for each that failed (names only, never the address or the login)."""
    problems: List[str] = []
    try:
        code, _out = remote_script(host, hop_stop_script(run_id), environ, SSH_TIMEOUT_S + 15.0, config)
        if code != 0:
            problems.append("the hop's ssh or its folder on the Mac could not be removed (exit %d)" % code)
    except Stop:
        problems.append("the hop's ssh or its folder on the Mac could not be removed")
    except Exception:                                                  # an unexpected error is one problem like the others: the key line on the Docker host is still taken away (its own text is never repeated)
        problems.append("the hop's ssh or its folder on the Mac could not be removed (unexpected error)")
    try:
        rec = lease.get_record(Path(root), lease_id, need_server=True)
        if not rec.get("deleted_at"):
            lease.vouch_record(Path(root), rec, environ)               # a record the key file does not vouch for is not reached to take a line out: the manual step below is the way
            remote_mod.revoke_hop(Path(root), rec, environ, remote_run)
    except Stop as exc:
        cause = "no such lease" if exc.code == 2 else "the lease's key file does not vouch for it" if exc.code == 4 and exc.message.startswith("refused") else "the machine did not answer"       # `lease.vouch_record` is the one `refused` Stop of the try
        problems.append("the hop's key line was not removed from the Docker host (%s): %s" % (cause, hop_manual_step(lease_id, remote_run)))
    except Exception:
        problems.append("the hop's key line was not removed from the Docker host (unexpected error): %s" % hop_manual_step(lease_id, remote_run))
    return problems


def hop_up(root: Path, run_id: str, host: kvm.Host, rec: Mapping[str, Any], remote_run: str, ports: Sequence[int], environ: Mapping[str, str], config: Optional[str] = None) -> None:
    """Make the Mac dial the Docker host `rec` and forward `ports` to its loopback. Order: the Mac looks at the lease's ssh port (exit 4 "the Mac cannot reach the Docker host's ssh port", nothing authorized; a Mac with no `nc` is named); the lease's host keys are read first (none known is exit 4 before anything is made); the Mac makes its key; `remote.authorize_hop` puts the
    public half on the lease; the host key, address and login go into the Mac's folder; one `ssh -N -f` starts on the Mac; every port must listen on the Mac's loopback only. Any later failure takes it all away again (`hop_down`) and is raised."""
    if not ports:
        raise Stop(4, "there is no sandbox port to reach")
    facts = lease.ssh_facts(rec, environ, root)
    lease.vouch_record(root, rec, environ)                           # the Docker host's address is the key file's, not the record's: nothing is made, authorized or reached before this passes
    keys = lease_host_keys(facts["known_hosts"], facts["address"])   # read here, before the Mac makes a key and before anything is authorized: a lease with no known host key leaves nothing to clean up
    code, _out = remote_script(host, hop_reach_script(facts["address"]), environ, HOP_REACH_S + 30.0, config)
    if code == 255:
        raise ssh_failure("the Mac's look at the Docker host's ssh port", code)
    if code == 127:
        raise Stop(4, "the Mac has no `nc` to look at the Docker host's ssh port: install it (it ships with macOS) or put it on the Mac's PATH")
    if code != 0:
        raise Stop(4, "the Mac cannot reach the Docker host's ssh port")
    code, out = remote_script(host, hop_keygen_script(run_id), environ, SSH_TIMEOUT_S, config)
    if code != 0:
        raise ssh_failure("making the hop's key on the Mac", code)
    try:
        blob = remote_mod.parse_hop_key(out)
    except Stop:
        _clean_hop(root, run_id, host, str(rec["id"]), remote_run, environ, config, authorized=False)
        raise Stop(4, "the Mac made no usable ed25519 key") from None
    authorized = True                                                # set before the call: an authorize that failed after the line landed (the answer was lost) is still taken away, and `revoke-hop` with no line is a no-op
    try:
        remote_mod.authorize_hop(Path(root), rec, environ, remote_run, list(ports), blob)
        code, _out = remote_script(host, hop_target_script(run_id, facts["address"], facts["user"], keys), environ, SSH_TIMEOUT_S, config)
        if code != 0:
            raise ssh_failure("putting the Docker host's host key on the Mac", code)
        code, _out = remote_script(host, hop_start_script(run_id, ports), environ, SSH_TIMEOUT_S + 30.0, config)
        if code == HOP_START_CODE:
            raise Stop(4, "the Mac's ssh to the Docker host did not start (the host key, the key or a forward was refused)")
        if code == HOP_PID_CODE:
            raise Stop(4, "the Mac's ssh to the Docker host started but its process was not found")
        if code != 0:
            raise ssh_failure("starting the hop's ssh on the Mac", code)
        check_listeners(host, ports, environ, config, alive=lambda: hop_alive(host, run_id, environ, config), hop=True)
    except BaseException:
        _clean_hop(root, run_id, host, str(rec["id"]), remote_run, environ, config, authorized=authorized)
        raise


def _clean_hop(root: Path, run_id: str, host: kvm.Host, lease_id: str, remote_run: str, environ: Mapping[str, str], config: Optional[str], *, authorized: bool) -> None:
    """After a failed `hop_up`: the Mac's side always, the lease's line when it was written; a step that fails is a warning with the one manual step."""
    try:
        problems = hop_down(root, run_id, host, lease_id, remote_run, environ, config) if authorized else []
        if not authorized:
            code, _out = remote_script(host, hop_stop_script(run_id), environ, SSH_TIMEOUT_S + 15.0, config)
            if code != 0:
                problems.append("the hop's folder on the Mac could not be removed (exit %d)" % code)
    except Stop:
        problems = ["the hop could not be taken away again"]
    for problem in problems:
        cmdkit.warn("hop: %s" % problem)


# ---------------------------------------------------------------- what comes back from the Mac

def safe_untar(archive: Path, dest: Path, *, max_members: int = FETCH_MEMBERS, max_bytes: int = FETCH_LIMIT) -> int:
    """Unpack a tar that the Mac wrote into the new folder `dest`: regular files and folders only (a link, a device, a pipe or a hard link is refused), names that are relative paths of plain
    components, a bounded number and size, every file created new and without following a link. Stop 4 for anything else, and what was written is left to the caller to remove. The number of
    files."""
    count = total = 0
    base = os.path.realpath(str(dest))
    try:
        with tarfile.open(str(archive), "r:") as bundle:
            for member in bundle:
                count += 1
                if count > max_members:
                    raise Stop(4, "what the Mac sent back holds more than %d entries" % max_members)
                name = member.name
                parts = [part for part in name.split("/") if part not in ("", ".")]
                if not parts and member.isdir():
                    continue                                          # the folder's own entry (`./`)
                if not parts or name.startswith("/") or ".." in parts or any("\x00" in part or "\\" in part for part in parts):
                    raise Stop(4, "what the Mac sent back holds a name that leaves its folder")
                target = os.path.join(base, *parts)
                if os.path.commonpath([base, os.path.realpath(os.path.dirname(target))]) != base:
                    raise Stop(4, "what the Mac sent back would be written outside its folder")
                if member.isdir():
                    os.makedirs(target, mode=0o700, exist_ok=True)
                    continue
                if not member.isreg():
                    raise Stop(4, "what the Mac sent back holds something that is not a plain file or folder")
                total += member.size
                if total > max_bytes:
                    raise Stop(4, "what the Mac sent back is larger than %d bytes" % max_bytes)
                os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
                source = bundle.extractfile(member)
                if source is None:
                    raise Stop(4, "what the Mac sent back cannot be read")
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "wb") as out:
                    for block in iter(lambda: source.read(1 << 20), b""):
                        out.write(block)
    except (tarfile.TarError, EOFError):
        raise Stop(4, "what the Mac sent back is not a readable tar (it is empty, truncated or damaged)") from None
    return count


# ---------------------------------------------------------------- the toolchain on the Mac

def tools_env(lock: dict) -> Dict[str, str]:
    """The pinned darwin-arm64 JDK, Node and Maestro as they sit under the login's home on the Mac (`kvm.HOME_MARK` stands for it): `JAVA_HOME` and the folder of the `maestro` script, and the telemetry switches.
    NotInstalled becomes Stop 4."""
    try:
        home = {"HOME": kvm.HOME_MARK}
        java = provision.java_home(lock, home, REMOTE_PLATFORM)
        maestro = provision.release_target("maestro", lock, home, REMOTE_PLATFORM)
        bin_name = lock["tools"]["maestro"]["bins"]["maestro"]
    except (provision.NotInstalled, ValueError, KeyError) as exc:
        raise Stop(4, "no pinned toolchain for the Mac: %s" % exc)
    env = {"JAVA_HOME": str(java), "MAESTRO": str(maestro / bin_name)}
    env.update(provision.TELEMETRY_OFF)
    return env


def home_word(value: str) -> str:
    """`value` (with the stand-in home folder of `kvm`) as a word of a script on the Mac: the stand-in becomes `"$HOME"`, the rest is quoted."""
    return kvm._render(value)
