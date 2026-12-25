"""The target runner (R3): the one place that turns a launch spec of the confirmed scope into a `docker run` command.

A stdio MCP server, a CLI, a completion probe and a fuzz harness are the project's own code. They run only here: in a container with a read-only root,
no capability, no new privilege, limits on processes, CPUs (at most 4) and memory (at most 8 GB), the run's label, a private memory folder as `HOME`,
`--network none` by default and the project mounted read-only. Nothing goes through a shell: `run` is an argument list, and a `command` that replaces it
is held to the same rule as `run` (no command string handed to a shell or an interpreter). The program is the image of the Compose service that the
sandbox started (`service_image`) or a `binary` of the project that is copied into the run's own folder and mounted read-only into the plain `debian-slim`.

`argv` builds the command and runs nothing. `start` runs it detached for a bridge (`qa-<run>-mcp`: `mcp-proxy` inside the target's namespace, which the
Node tools of `provision.node_argv` then join by name). `cleanup` removes a run's target and Node tool containers by label, never by prune.
`name(run, role)` is the container name a second container uses to share a target's namespace.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import paths  # noqa: E402
import importkit  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
import publish  # noqa: E402
import sandbox  # noqa: E402
import targets  # noqa: E402
from provision import Mount  # noqa: E402

EUID = os.geteuid                     # patchable: who owns the folders this process makes (a test that fakes the uid of a hand-over leaves this one real)
RUNNER = provision.RUNNER             # patchable, as in provision.py and sandbox.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)
LABEL = provision.RUN_LABEL
TOOL_LABEL = provision.TOOL_LABEL
TARGET_TOOL = "target"                # the value of `deep-qa.tool` on a target container
TARGET_LABEL = "deep-qa" + ".target"  # the target's name from the scope (joined here for the same reason as the others)
PROJECT_DIR = "/project"              # the project, read-only
SCRATCH_DIR = "/scratch"              # a run's own folder for one surface, read-write
TESTS_DIR = "/qa/tests"               # generated tests the plugin staged for the run, read-only, beside the project (the Telegram seam runs)
BIN_DIR = "/qa/bin"                   # where a `binary` target is mounted; first on PATH
HOME_DIR = "/qa/home"
STATE_COVER = "ro,noexec,nosuid,size=1m"
SEARCH_PATH = "/usr" "/local/sbin:/usr/local/bin:/usr" "/sbin:/usr/bin:/sbin:/bin"
MAX_CPUS = provision.MAX_CPUS
MAX_MEMORY = "8g"
DEFAULT_CPUS = "2"
DEFAULT_MEMORY = provision.DEFAULT_MEMORY
MAX_COMMAND_WORDS = 96                # a `command` may carry the whole `run` behind a bridge's own words, so it is longer than `run` may be
MAX_WORD = 1024
START_TIMEOUT = 120.0
BIN_STORE = "targets"                 # runs/<run>/targets/<name>/: the run-owned copy of a binary target (0700), outside the project
MAX_BINARY_BYTES = 512 * 1024 ** 2
COPY_CHUNK = 1024 * 1024
BIN_HASH_LIMIT = 32 * 1024 ** 2       # a source up to this size is hashed on every call, so a same-size, same-mtime change is still seen; a bigger one is judged by device, inode, size and mtime
STAMP_PREFIX = ".stamp-"
MAX_STAMP_BYTES = 4096

_ROLE_RE = re.compile(r"[a-z][a-z0-9-]{0,30}", re.ASCII)
_RESERVED_ROLES = frozenset(("fwd", "egress", "mobsf", "tgrelay", "canary", "authproxy"))      # containers that other modules name and find by name
_RESERVED_ROLE_PREFIXES = ("pub", "node-")
CANARY_TOOL = "canary"                  # the `deep-qa.tool` label value of the MCP probes' listener (`mcp_probe.py`), removed with the target
AUTHPROXY_TOOL = "authproxy"            # the label value of the header forwarder of a call that presents a role's token (`mcp_cmd.py`), removed with the target
_RUN_PART = paths.RUN_ID_RE.pattern.strip("^$")
_NAME_RE = re.compile(r"qa-(%s)-([a-z][a-z0-9-]{0,30})" % _RUN_PART, re.ASCII)
_FWD_NET_RE = re.compile(r"container:qa-(%s)-fwd" % _RUN_PART, re.ASCII)
_MCP_NET_RE = re.compile(r"container:qa-(%s)-mcp" % _RUN_PART, re.ASCII)
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{12,64}", re.ASCII)
_BIN_NAME_RE = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]{0,127}", re.ASCII)
_TOOL_MOUNT_RE = re.compile(r"/opt/[a-z0-9][a-z0-9-]{0,40}", re.ASCII)


class Refused(Exception):
    """A launch spec that cannot be run: the confirmed scope does not name the target, or what it names is missing, a placeholder or unsafe."""


class StartFailed(Exception):
    """`docker run` of a target container answered with an error."""


# ---------------------------------------------------------------- the launch spec

@dataclass(frozen=True)
class Launch:
    """How one `mcp` or `cli` target of the confirmed scope is started. Built by `launch_of`, or directly by a caller that has no scope target (the
    Telegram driver): either way the same checks run, the ones the scope applies to its launch keys (`targets.parse_launch`).

    `run` is the argument list of the program (empty for an `http` server that the Compose service already serves), `transport` is `stdio` or `http` for
    an MCP server and None for a CLI, `service` is the Compose service whose image holds the program, `binary` a file of the project that is mounted
    read-only into a plain image, `port` and `path` the endpoint of an `http` server, `network` (a CLI only) `none` or `sandbox` (`sandbox_networks`)."""
    name: str
    run: Sequence[str] = ()
    transport: Optional[str] = None
    service: Optional[str] = None
    binary: Optional[str] = None
    port: Optional[int] = None
    path: Optional[str] = None
    network: Optional[str] = None

    def __post_init__(self) -> None:
        kind = "cli" if self.transport is None else "mcp"
        if not isinstance(self.name, str):
            raise Refused("a target name is a string")
        problem = targets.validate_match(kind, self.name)
        if problem is not None:
            raise Refused("the target name is not usable: %s" % problem)
        if isinstance(self.run, (str, bytes)):
            raise Refused("run is a list of words, never a command line")
        raw: dict = {}
        if list(self.run):
            raw["run"] = list(self.run)
        for key in ("transport", "service", "binary", "port", "path", "network"):
            value = getattr(self, key)
            if value is not None:
                raw[key] = value
        if self.transport is None and kind == "cli" and (self.port is not None or self.path is not None):
            raw["transport"] = None          # a cli target has no endpoint: parse_launch names the key
        problems: List[str] = []
        fields = targets.parse_launch(raw, kind, problems)
        if problems:
            raise Refused("; ".join(problems))
        http = fields.get("transport") == "http"
        if not http and not fields.get("run"):
            raise Refused("nothing can start %s: it has no run" % plain_text(self.name, 64))
        if http and not fields.get("service"):
            raise Refused("an http server needs the service to reach")
        for key in ("run", "transport", "service", "binary", "port", "path", "network"):
            object.__setattr__(self, key, fields.get(key) if key != "run" else tuple(fields.get("run") or ()))

    @property
    def http(self) -> bool:
        return self.transport == "http"


def launch_of(scope: Any, match: str, *, root: Optional[Path] = None) -> Launch:
    """The `Launch` of the `mcp` or `cli` target of `scope` whose `match` is `match` (or `mcp:<match>` and `cli:<match>`, when both kinds share a name).

    Refused when no target or more than one fits, when `run` or the service or the binary is missing, or when one of them still holds the draft's
    placeholder. A `binary` is checked here, against the project `root`, with `targets.binary_problem(..., must_exist=True)`: the scope check lets a
    file that does not exist yet pass, because a build may make it, and a link or a missing file must be refused at launch, before any start."""
    if not isinstance(match, str):
        raise Refused("a target is named by a string")
    found = [t for t in getattr(scope, "targets", ()) if t.kind in targets.LAUNCH_KINDS and match in (t.match, "%s:%s" % (t.kind, t.match))]
    if not found:
        raise Refused("the confirmed scope has no mcp or cli target %s" % plain_text(match, 64))
    if len(found) > 1:
        raise Refused("%s names more than one target: use mcp:%s or cli:%s" % (plain_text(match, 64), match, match))
    target = found[0]
    launch = Launch(name=target.match, run=target.run, transport=target.transport, service=target.service, binary=target.binary,
                    port=target.port, path=target.path, network=target.network)
    if launch.binary is not None:
        if root is None:
            raise Refused("the binary of %s cannot be checked without the project root" % plain_text(target.match, 64))
        problem = targets.binary_problem(Path(root), launch.binary, must_exist=True)
        if problem is not None:
            raise Refused("%s: %s" % (plain_text(launch.binary, 80), problem))
    return launch


def name(run_id: str, role: str) -> str:
    """`qa-<run>-<role>`: the name of a run's container for a role (`mcp` is the target behind a bridge), by which a second container joins its namespace
    (`container:qa-<run>-mcp`). ValueError for a run id that was not generated, a role that is not lower-case letters, digits and `-` starting with a
    letter, and the roles other modules own: the forwarder, the egress proxy, MobSF, the relay, a publisher (`pub...`) and a Node tool (`node-...`)."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    if not isinstance(role, str) or _ROLE_RE.fullmatch(role) is None or role.endswith("-"):
        raise ValueError("a role is lower-case letters, digits and '-', and starts with a letter: %r" % (role,))
    if role in _RESERVED_ROLES or role.startswith(_RESERVED_ROLE_PREFIXES):
        raise ValueError("the role %s belongs to another container of the run" % role)
    return "qa-%s-%s" % (run_id, role)


def _check_name(run_id: str, given: object) -> str:
    found = _NAME_RE.fullmatch(given) if isinstance(given, str) else None
    if found is None or found.group(1) != run_id:
        raise ValueError("a target container is named qa-<this run's id>-<role> (target_run.name): %r" % (given,))
    name(run_id, found.group(2))            # the role rules
    return given  # type: ignore[return-value]


SANDBOX = "sandbox"                    # the `network` of a cli target that reaches the run's sandbox
_NO_NETWORKS = frozenset(("bridge", "host", "none", "default"))
_OTHER_RUN_NETS = tuple(re.compile(r"qa-(%s)_%s" % (_RUN_PART, provision.NETWORK_SUFFIXES[key]), re.ASCII) for key in provision.NETWORK_SUFFIXES if key != "scan")   # publish, egress, MobSF, probe, Telegram
_RUN_NET_RE = provision._RUN_NET_RE


def _check_sandbox_network(run_id: str, network: object) -> str:
    """One internal network of this run's sandbox, by name: the run's scan network, a network of the Compose project (`qa-<run>_<name>`, or a plain name from an explicit `name:`).
    Never the default bridge, the host or `none`, a `container:` namespace, the publish network (the publisher's plain bridge), the egress, MobSF, probe or Telegram networks, or a network of another run
    (the name rule of `provision.connect_argv`). That a network of a plain name really is internal and this run's is checked by `sandbox_networks`, which inspects it."""
    if not isinstance(network, str) or provision._CUSTOM_NET_RE.fullmatch(network) is None or network.lower() in _NO_NETWORKS:
        raise ValueError("a sandbox network is a plain Docker network name that is not bridge, host, none or default: %r" % (network,))
    owned = _RUN_NET_RE.fullmatch(network)
    if owned is not None:
        if owned.group(1) != run_id or any(p.fullmatch(network) for p in _OTHER_RUN_NETS):
            raise ValueError("a target joins the run's own internal networks only, never another run's, the publish or the egress network: %r" % (network,))
        return network
    if network.startswith("qa-"):
        raise ValueError("a network named qa-... that is not of this run is never joined: %r" % (network,))
    return network


def _check_network(run_id: str, network: object) -> Any:
    """`none`, the forwarder's namespace or the MCP target's namespace of this run, or a list of the run's own internal networks (`sandbox_networks`): nothing else (no host, bridge or other container)."""
    if network == "none":
        return "none"
    if isinstance(network, (list, tuple)):
        if not network:
            raise ValueError("a list of sandbox networks is not empty")
        names = [_check_sandbox_network(run_id, n) for n in network]
        if len(set(names)) != len(names):
            raise ValueError("a network is named once")
        return names
    if isinstance(network, str):
        for pattern in (_FWD_NET_RE, _MCP_NET_RE):
            found = pattern.fullmatch(network)
            if found is not None and found.group(1) == run_id:
                return network
    raise ValueError("a target container's network is none, container:qa-<run>-fwd or container:qa-<run>-mcp of its own run, or the run's own internal networks: %r" % (network,))


def sandbox_networks(root: Path, run_id: str, *, runner: Any = None, dry_run: bool = False) -> List[str]:
    """The internal networks of this run's sandbox that a cli target with `network: sandbox` joins instead of `--network none`: the ones `sandbox.py up` recorded in `env.json` (the scan network
    first), the networks its publisher joins. Refused when the run has no sandbox or it is stopped, and when a recorded network is not internal, gateway-isolated and this run's (`publish.check_networks`,
    inspected now: a network with a route out is never joined). A dry run reads `env.json` only and inspects nothing."""
    try:
        env = sandbox.load_env(Path(root), run_id)
    except sandbox.SandboxError as exc:
        raise Refused("network: sandbox needs the run's sandbox, and it is not up: %s" % plain_text(str(exc), 160))
    if env.get("stopped_at"):
        raise Refused("network: sandbox needs the run's sandbox, and it is stopped: run sandbox.py up (or reset) first")
    recorded = env.get("networks")
    if recorded is None and isinstance(env.get("network"), str):
        recorded = [env["network"]]                      # a sandbox that an older `up` recorded: the scan network, which every service is on
    if not isinstance(recorded, list) or not recorded:
        raise Refused("network: sandbox found no network of the sandbox in env.json: run sandbox.py reset")
    try:
        names = _check_network(run_id, recorded)
    except ValueError as exc:
        raise Refused("network: sandbox refuses a recorded network: %s" % plain_text(str(exc), 200))
    if not dry_run:
        try:
            publish.check_networks(Path(root), run_id, names, runner if runner is not None else RUNNER)
        except publish.PublishError as exc:
            raise Refused("network: sandbox refuses a network: %s" % plain_text(str(exc), 300))
    return names


# ---------------------------------------------------------------- the image of a Compose service

def service_image(root: Path, run_id: str, service: str, *, runner: Any = None) -> str:
    """The image id (`sha256:...`) of the container that `sandbox.py up` made for the Compose `service` of this run, running or exited.

    It is the run-labelled container of that service in this run's Compose project, found with `docker ps -a --filter label=com.docker.compose.service=<s>
    --filter label=deep-qa.run=<run>` (a one-off container, `docker compose run`, is not one of the service's own and is filtered out), read with
    `docker inspect --format '{{.Image}}'`. Refused when there is none or the service's containers run different images. UNVERIFIED: how Compose names an
    image it built without an `image:` key; the id does not depend on it."""
    ask = runner if runner is not None else RUNNER
    project = sandbox.project_name(run_id)
    if not isinstance(service, str) or targets._SERVICE_RE.fullmatch(service) is None:
        raise Refused("a Compose service name is lower-case letters, digits, `_` and `-`")
    code, out, err = ask(["docker", "ps", "-a", "--filter", "label=com.docker.compose.service=%s" % service, "--filter", "label=%s=%s" % (LABEL, run_id),
                          "--filter", "label=com.docker.compose.project=%s" % project, "--filter", "label=%s=False" % sandbox.ONEOFF_LABEL,
                          "--format", "{{.ID}}"], cwd=str(root), timeout=60.0)
    if code != 0:
        raise Refused("cannot list the containers of the service %s: %s" % (plain_text(service, 64), sandbox._brief(err or "")))
    ids = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if not ids or any(_CONTAINER_ID_RE.fullmatch(ident) is None for ident in ids):
        raise Refused("no container of the service %s belongs to this run: bring the sandbox up first (sandbox.py up)" % plain_text(service, 64))
    code, out, err = ask(["docker", "inspect", "--format", "{{.Image}}", *ids], cwd=str(root), timeout=60.0)
    images = [line.strip() for line in (out or "").splitlines() if line.strip()]
    if code != 0 or len(images) != len(ids) or any(_IMAGE_ID_RE.fullmatch(image) is None for image in images):
        raise Refused("cannot read the image of the service %s%s" % (plain_text(service, 64), ": " + sandbox._brief(err or "") if code != 0 else ""))
    if len(set(images)) != 1:
        raise Refused("the containers of the service %s run different images" % plain_text(service, 64))
    return images[0]


# ---------------------------------------------------------------- the command

def _words(label: str, value: Any, *, first_is_program: bool) -> List[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError("%s is a list of words" % label)
    words = list(value)
    for word in words:
        if not isinstance(word, str) or "\x00" in word or len(word) > MAX_WORD:
            raise ValueError("%s holds a word that is not a string of at most %d characters without NUL" % (label, MAX_WORD))
    return words


def _check_command(command: Sequence[str]) -> List[str]:
    """A `command` (PF-9) that replaces `run`: the same rule as `run` (`targets`), with a longer limit. The first word is the program (not empty, not an option,
    no placeholder), no control or format character in any word, and no command string for a shell or an interpreter."""
    words = _words("command", command, first_is_program=True)
    if not words or len(words) > MAX_COMMAND_WORDS:
        raise ValueError("command is 1 to %d words" % MAX_COMMAND_WORDS)
    if not all(targets._is_text(word) for word in words):
        raise ValueError("command holds a control or format character")
    if any(targets.SENTINEL in word for word in words):
        raise ValueError("command still holds %s" % targets.SENTINEL)
    if words[0] == "" or words[0].startswith("-"):
        raise ValueError("the first word of command is the program: it cannot be empty or start with `-`")
    return words


def _check_effective(words: Sequence[str]) -> None:
    reason = targets._runs_a_code_string(tuple(words))
    if reason is not None:
        raise ValueError(reason)


def _check_entrypoint(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > targets.MAX_RUN_WORD or value.startswith("-") or not targets._is_text(value):
        raise ValueError("an entrypoint is a program: not empty, not an option, no control character")
    return value


def _planned_folder(root: Path, run_id: str, scratch: Path) -> Path:
    """A folder that does not exist yet, judged by its path alone (a dry run makes nothing): below `runs/<run>/<surface>/`, every part a plain word and no `..`, and the part of the path that
    does exist a real folder with no link on the way. ValueError otherwise."""
    base = os.path.abspath(str(paths.run_dir(root, run_id)))
    raw = os.fspath(scratch)
    if ".." in raw.split(os.sep):
        raise ValueError("a run folder has no `..` in it")
    given = os.path.abspath(raw)
    relative = os.path.relpath(given, base).split(os.sep)
    if relative[0] == os.pardir or relative[0] not in paths.SURFACES or not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", part) for part in relative):
        raise ValueError("a run folder is runs/<run>/<surface>/... of this run (a surface: %s) with plain names" % ", ".join(paths.SURFACES))
    if os.path.realpath(base) != base:
        raise ValueError("a run folder is a real folder: no link on the way")
    here = base
    for part in relative:
        here = os.path.join(here, part)
        try:
            there = importkit.present(Path(here))
        except importkit.Skip:
            raise ValueError("a run folder cannot be checked: it is not read as one that is not there") from None
        if there and (os.path.islink(here) or os.path.realpath(here) != here or not os.path.isdir(here)):
            raise ValueError("a run folder is a real folder: no link on the way")
    return Path(given)


def _scratch_mount(root: Path, run_id: str, scratch: Path, dry_run: bool = False) -> Tuple[Mount, Optional["provision.CheckedFolder"]]:
    """`runs/<run>/<surface>[/...]` of this project, read-write at `/scratch`: a real folder (no `..`, no link on the way) that exists, below the run's folder
    and one of its surfaces (`provision.run_folder`), so the target never sees the run's other files (`env.json`, the reports, the ledger). The folder comes back
    with the identity it had when it was checked, for `provision.hand_over`. With `dry_run` a folder that does not exist yet, and a surface folder that does not exist yet either (a fresh run has
    none before its first command), is accepted by its path (`_planned_folder`): nothing is made, nothing is handed over (the checked folder is None)."""
    try:
        folder = provision.run_folder(root, run_id, scratch, allow_surface=True)
    except ValueError:
        if not dry_run or os.path.isdir(os.fspath(scratch)):
            raise
        return Mount(_planned_folder(root, run_id, Path(scratch)), SCRATCH_DIR, "rw"), None
    return Mount(Path(folder), SCRATCH_DIR, "rw"), folder


def _tests_mount(root: Path, run_id: str, tests: Path, scratch: Optional[Path], dry_run: bool = False) -> Mount:
    """`runs/<run>/<surface>/<folder>` of this project, read-only at `TESTS_DIR`: the folder of generated test files that the plugin staged for the run. A real folder (no `..`, no link on the way) that exists
    inside a surface folder of this run (never the surface folder itself, which holds the state), and not the scratch folder, nothing inside it and nothing that holds it: the program under test can read the
    files and never change them. With `dry_run` a folder that does not exist yet is accepted by its path."""
    try:
        folder: Path = Path(provision.run_folder(root, run_id, tests, allow_surface=False))
    except ValueError:
        if not dry_run or os.path.isdir(os.fspath(tests)):
            raise
        folder = _planned_folder(root, run_id, Path(tests))
        if len(folder.relative_to(os.path.abspath(str(paths.run_dir(root, run_id)))).parts) < 2:
            raise ValueError("a tests folder is inside a surface folder of the run, never the surface folder itself")
    if scratch is not None:
        mine, theirs = os.path.abspath(os.fspath(folder)), os.path.abspath(os.fspath(scratch))
        if mine == theirs or mine.startswith(theirs + os.sep) or theirs.startswith(mine + os.sep):
            raise ValueError("the tests folder and the scratch folder are two folders that hold neither the other")
    return Mount(folder, TESTS_DIR, "ro")


def _tool_mounts(mounts: Sequence[Mount], lock: dict, environ: Mapping[str, str]) -> List[Mount]:
    """Read-only `/opt/<name>` mounts of what the provisioner installed at the pin and nothing else (`provision.check_tool_mount`)."""
    found: List[Mount] = []
    for mount in mounts:
        if not isinstance(mount, Mount) or mount.mode != "ro" or _TOOL_MOUNT_RE.fullmatch(mount.dst) is None:
            raise ValueError("a tool mount is a read-only Mount at /opt/<name>")
        provision.check_tool_mount(mount, lock, environ)
        if any(mount.dst == other.dst for other in found):
            raise ValueError("two tool mounts at %s" % mount.dst)
        found.append(mount)
    return found


def _private_dir(path: Path) -> None:
    """A folder of the run that only the caller may enter (0700): made if missing; one that is a link, not a folder or someone else's is ValueError. The folder is opened once with
    `O_NOFOLLOW | O_DIRECTORY`, and the owner check and the mode change are both made on that descriptor (`fstat`, `fchmod`): a path that is swapped for a link to somebody else's folder
    after the check cannot be chmodded, because no path is looked up a second time."""
    text = os.fspath(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        try:
            fd = os.open(text, flags)
        except FileNotFoundError:
            try:
                os.mkdir(text, 0o700)
            except FileExistsError:
                pass                                                    # made by someone between the two calls: it is opened, and judged, like any other
            fd = os.open(text, flags)
    except OSError:
        raise ValueError("%s is not a folder of this user" % plain_text(path.name, 64)) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != EUID():
            raise ValueError("%s is not a folder of this user" % plain_text(path.name, 64))
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _open_inside(root: Path, binary: str) -> int:
    """A read-only descriptor of the project file `binary`, opened one part at a time with O_NOFOLLOW from a descriptor of the folder before it, so a link
    swapped in after the scope check, anywhere on the way, is refused when it is opened and not followed. The file must be a regular one."""
    parts = binary.split("/")
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(os.fspath(root), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise ValueError("the project cannot be opened (%s)" % exc.strerror) from None
    try:
        for part in parts[:-1]:
            nxt = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = nxt
        final = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=fd)
    except OSError as exc:
        raise ValueError("the binary cannot be opened: a link on the way, or it is gone (%s)" % exc.strerror) from None
    finally:
        os.close(fd)
    if not stat.S_ISREG(os.fstat(final).st_mode):
        os.close(final)
        raise ValueError("the binary is not a regular file")
    return final


def binary_copy_path(root: Path, run_id: str, launch: "Launch") -> Path:
    """Where the run-owned copy of a binary target lives: `runs/<run>/targets/<name>/<file name>`, never inside the project."""
    return paths.run_dir(Path(root), run_id) / BIN_STORE / launch.name / (launch.binary or "").rsplit("/", 1)[-1]


def _read_stamp(path: Path) -> Optional[dict]:
    """The stamp beside a copy (what the source and the copy looked like when it was made), or None for a missing, linked, large or damaged one."""
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, MAX_STAMP_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_STAMP_BYTES:
        return None
    try:
        found = json.loads(data.decode("utf-8"))
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


def _source_state(fd: int, info: os.stat_result) -> dict:
    """Device, inode, size, mtime of the open source and, up to `BIN_HASH_LIMIT`, the sha256 of its bytes (read from the start; the offset is put back)."""
    state: dict = {"dev": info.st_dev, "ino": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns, "sha256": None}
    if info.st_size <= BIN_HASH_LIMIT:
        digest = hashlib.sha256()
        os.lseek(fd, 0, os.SEEK_SET)
        while True:
            block = os.read(fd, COPY_CHUNK)
            if not block:
                break
            digest.update(block)
        os.lseek(fd, 0, os.SEEK_SET)
        state["sha256"] = digest.hexdigest()
    return state


def _stream_copy(source: int, out: int) -> None:
    """The bytes of `source` to `out`, at most `MAX_BINARY_BYTES` (ValueError for more)."""
    copied = 0
    while True:
        block = os.read(source, COPY_CHUNK)
        if not block:
            return
        copied += len(block)
        if copied > MAX_BINARY_BYTES:
            raise ValueError("the binary is larger than %d MiB" % (MAX_BINARY_BYTES >> 20))
        view = memoryview(block)
        while view:
            view = view[os.write(out, view):]


def _copy_state(dest: Path) -> Optional[dict]:
    """What the run's copy looks like now (a regular file that is not a link), else None."""
    try:
        info = os.lstat(os.fspath(dest))
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return {"ino": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns, "mode": stat.S_IMODE(info.st_mode)}


def copy_binary(root: Path, run_id: str, launch: "Launch") -> Path:
    """The run's own copy of the `binary` of a launch (`binary_copy_path`, never inside the project): made once and kept while the source is the same.

    The copy is what a container mounts: the project path is followed at mount time by Docker, the copy is not. The source is opened with O_NOFOLLOW (`_open_inside`), `fstat`
    says it is a regular file of at most `MAX_BINARY_BYTES`, and its bytes are streamed to a private temporary file that replaces the copy atomically (a container that has the old copy
    mounted keeps it). The copy is 0755 when the source has an executable bit, else 0644: the container user is not the caller, and the 0700 folder keeps others out.

    A stamp beside the copy (`.stamp-<name>`, in the same 0700 folder) records the source's device, inode, size, mtime and (up to `BIN_HASH_LIMIT`) sha256, and what the copy looked like
    (inode, size, mtime, mode). The copy is reused, with no read of the source's bytes beyond the hash, while every one of those still matches; a source that changed, a copy that was
    replaced, a missing or damaged stamp: it is copied again."""
    dest = binary_copy_path(root, run_id, launch)
    run = paths.run_dir(Path(root), run_id)
    if not os.path.isdir(os.fspath(run)) or os.path.islink(os.fspath(run)):
        raise ValueError("the run has no folder")
    folder = dest.parent
    _private_dir(folder.parent)
    _private_dir(folder)
    source = _open_inside(Path(root), launch.binary or "")
    try:
        info = os.fstat(source)
        if info.st_size > MAX_BINARY_BYTES:
            raise ValueError("the binary is larger than %d MiB" % (MAX_BINARY_BYTES >> 20))
        state = _source_state(source, info)
        stamp_path = folder / (STAMP_PREFIX + dest.name)
        stamp = _read_stamp(stamp_path)
        have = _copy_state(dest)
        if stamp is not None and have is not None and stamp.get("source") == state and stamp.get("copy") == have:
            return dest
        tmp = folder / (".copy-" + os.urandom(6).hex())
        out = os.open(os.fspath(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            _stream_copy(source, out)
            os.fchmod(out, 0o755 if info.st_mode & 0o111 else 0o644)
        except BaseException:
            os.close(out)
            os.unlink(os.fspath(tmp))
            raise
        os.close(out)
        os.replace(os.fspath(tmp), os.fspath(dest))
        made = _copy_state(dest)
        if made is not None:
            note = folder / (".stamp-tmp-" + os.urandom(6).hex())
            handle = os.open(os.fspath(note), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            try:
                os.write(handle, json.dumps({"source": state, "copy": made}).encode("utf-8"))
            finally:
                os.close(handle)
            os.replace(os.fspath(note), os.fspath(stamp_path))
    finally:
        os.close(source)
    return dest


def _network_args(net: Any) -> List[str]:
    """`--network NAME` once for each network (Docker 25 and later takes several on one `docker run`)."""
    names = net if isinstance(net, list) else [net]
    return [word for n in names for word in ("--network", n)]


def argv(launch: Launch, args: Sequence[str] = (), *, root: Path, run_id: str, lock: dict, name: str, network: str = "none",
         interactive: bool = False, pty: bool = False, tool_mounts: Sequence[Mount] = (), env_names: Sequence[str] = (),
         workdir: Optional[str] = None, env: Optional[Mapping[str, str]] = None, command: Optional[Sequence[str]] = None,
         entrypoint: Optional[str] = None, scratch: Optional[Path] = None, tests: Optional[Path] = None, image: Optional[str] = None, memory: Optional[str] = None,
         cpus: Optional[str] = None, user: Optional[str] = None, detach: bool = False, environ: Optional[Mapping[str, str]] = None,
         dry_run: bool = False) -> List[str]:
    """The hardened `docker run` command of a target; ValueError for anything the runner does not allow. Nothing is run.

    - the container: `--rm --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 512`, `--cpus` (default 2, at most 4) and `--memory`
      (default 4g, at most 8g; swap equal), the run's label, a memory folder for `/tmp` and one owned by the user for `HOME`, the project read-only at
      `/project` with an empty folder over the guard's state folder (`.deep-qa`) inside it, `-i` only when `interactive`, `-t` only when `pty`, `-d` when `detach`.
      The container never runs as uid or gid 0 (`provision.unprivileged_user`: an explicit numeric `uid:gid` or the caller's ids, else `FALLBACK_USER`).
      Nothing else is ever added: no host or other network (only the run's internal ones, when a list names them), privilege, device, volume source outside the folders named below, docker socket or capability.
    - `name` is `qa-<run>-<role>` of this run (`name()`), `network` `none` or `container:qa-<run>-fwd` or `-mcp` of this run, or a list of the run's own internal networks (`sandbox_networks`, one `--network` each). `args` follow the command.
    - the program: with a `service`, its image (`image`, the id `service_image` read: required); with a `binary`, the pinned `debian-slim`, the run's copy of the file (`copy_binary`, opened with O_NOFOLLOW; never the project path) mounted
      read-only at `/qa/bin/<its name>` (first on PATH) and the working folder `/project`. `command` replaces `launch.run` (PF-9); `entrypoint` defaults to
      the first word of the command, so an image's own ENTRYPOINT never wraps it, and with an explicit one every word of the command is an argument.
      Every command is held to the rule of `run`: no command string handed to a shell or an interpreter. The words pass through unchanged, empty ones too.
    - `dry_run` builds the same command and changes nothing on disk: no copy of a binary, no hand-over of the scratch folder, and a scratch folder that does not exist yet is accepted when its parent passes the check.
    - `scratch` is a folder under `runs/<run>/<surface>/`, read-write at `/scratch`; `tests` is a folder inside a surface folder of the run, read-only at `/qa/tests` (generated test files staged by the
      caller: the program can read them, never change them); `tool_mounts` are read-only `/opt/<name>` folders (`provision.node_mounts`:
      the pinned node and an npm folder, which may execute; each is checked against the tools folder `environ` names, default `os.environ`); `env` is a mapping of non-secret fixed values and `env_names` the names of secrets, passed by name only."""
    if not isinstance(launch, Launch):
        raise ValueError("launch is a target_run.Launch")
    if isinstance(args, (str, bytes)):
        raise ValueError("args is a list of words")
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    given_name = _check_name(run_id, name)
    net = _check_network(run_id, network)
    root = Path(root)
    memory_text = memory if memory is not None else DEFAULT_MEMORY
    provision._memory_bytes(memory_text)
    cpus_text = provision._check_cpus(cpus if cpus is not None else DEFAULT_CPUS)
    user_text = provision.unprivileged_user(user)
    if workdir is not None and (not isinstance(workdir, str) or provision._CONTAINER_PATH_RE.fullmatch(workdir) is None or workdir == "/"):
        raise ValueError("a workdir is an absolute container path")
    try:
        paths.check_state_dir(root)
    except paths.StateDirError as exc:
        raise ValueError(str(exc)) from None

    # what runs, and in which image
    words = _check_command(command) if command is not None else list(launch.run)
    if not words:
        raise ValueError("nothing to run: the launch has no run and no command")
    rest_words = _words("args", list(args), first_is_program=False)
    full = words + rest_words
    explicit = _check_entrypoint(entrypoint) if entrypoint is not None else None
    _check_effective(([explicit] if explicit is not None else []) + full)
    if explicit is None:
        explicit, full = _check_entrypoint(full[0]), full[1:]
    mounts: List[Mount] = [Mount(root.resolve(), PROJECT_DIR, "ro")]
    fixed = dict(env or {})
    copying = False
    if launch.binary is not None:
        if image is not None:
            raise ValueError("a binary target runs in the pinned debian-slim: no image is given")
        problem = targets.binary_problem(root, launch.binary, must_exist=True)
        if problem is not None:
            raise ValueError("%s: %s" % (plain_text(launch.binary, 80), problem))
        file_name = launch.binary.rsplit("/", 1)[-1]
        if _BIN_NAME_RE.fullmatch(file_name) is None:
            raise ValueError("the file name of the binary is letters, digits and ._- only")
        mounts.append(Mount(binary_copy_path(root, run_id, launch), "%s/%s" % (BIN_DIR, file_name), "ro"))      # the run's own copy, never the project path
        copying = True
        if "PATH" in fixed:
            raise ValueError("PATH is set by the runner for a binary target")
        fixed["PATH"] = "%s:%s" % (BIN_DIR, SEARCH_PATH)
        ref = provision.image_ref("debian-slim", lock)
        workdir = workdir if workdir is not None else PROJECT_DIR
    else:
        if not isinstance(image, str) or _IMAGE_ID_RE.fullmatch(image) is None:
            raise ValueError("a service target needs the image id that service_image read (sha256:<64 hex>)")
        ref = image
    scratch_mount, scratch_checked = _scratch_mount(root, run_id, Path(scratch), dry_run) if scratch is not None else (None, None)
    if scratch_mount is not None:
        mounts.append(scratch_mount)
    if tests is not None:
        mounts.append(_tests_mount(root, run_id, Path(tests), scratch, dry_run))
    mounts += _tool_mounts(tool_mounts, lock, environ if environ is not None else os.environ)
    if len({m.dst for m in mounts}) != len(mounts):
        raise ValueError("two mounts at one path")
    mount_args: List[str] = []
    for mount in mounts:
        # the run's own copy of a binary is made below, once the whole command is accepted (a dry run makes nothing, and plans the scratch and tests folders too): its path is judged by its
        # nearest folder that exists, and judged again, strictly, when it is there. Every other source exists, or the command is refused.
        planned = mount.dst.startswith(BIN_DIR + "/") if copying else False
        planned = planned or (dry_run and mount.dst in (SCRATCH_DIR, TESTS_DIR))
        mount_args += ["-v", provision._check_mount(mount, planned=planned)]

    # environment, memory folders and labels
    env_args: List[str] = []
    for env_name in env_names:
        if not isinstance(env_name, str) or provision._ENV_NAME_RE.fullmatch(env_name) is None or env_name in provision._PROTECTED_ENV:
            raise ValueError("an environment variable is passed by name only, and not DO_NOT_TRACK or HOME: %r" % (env_name,))
        env_args += ["-e", env_name]
    env_args += ["-e", "HOME=%s" % HOME_DIR] + provision._fixed_env_args(fixed, env_names)
    label_args: List[str] = []
    for key, value in ((LABEL, run_id), (TOOL_LABEL, TARGET_TOOL), (TARGET_LABEL, launch.name)):
        if provision._LABEL_KEY_RE.fullmatch(key) is None or provision._LABEL_VALUE_RE.fullmatch(value) is None:
            raise ValueError("bad label %r" % (key,))
        label_args += ["--label", "%s=%s" % (key, value)]

    out = ["docker", "run", "--rm"] + (["-d"] if detach else []) + ["--pull", "never", "--name=%s" % given_name, *_network_args(net), "--read-only",
           "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "512", "--cpus", cpus_text, "--memory", memory_text,
           "--memory-swap", memory_text, "--tmpfs", "/tmp:%s" % provision.TMPFS_OPTIONS,
           "--tmpfs", "%s:%s" % (HOME_DIR, provision._tmpfs_options(user_text))]
    if os.path.isdir(os.path.join(os.fspath(root), paths.STATE_DIR)):
        out += ["--tmpfs", "%s/%s:%s" % (PROJECT_DIR, paths.STATE_DIR, STATE_COVER)]
    out += ["--user", user_text, "-e", "DO_NOT_TRACK=1"] + env_args + mount_args + label_args
    if workdir is not None:
        out += ["--workdir", workdir]
    if interactive:
        out.append("-i")
    if pty:
        out.append("-t")
    command_line = out + ["--entrypoint=%s" % explicit, ref] + full
    # side effects, only once the whole command is accepted: the run's copy of the binary, and the scratch folder handed to the container user
    if copying and not dry_run:
        made = copy_binary(root, run_id, launch)
        provision._check_mount(Mount(made, "%s/%s" % (BIN_DIR, launch.binary.rsplit("/", 1)[-1]), "ro"))        # the copy is there now: the strict check of what is mounted
    if scratch_mount is not None and not dry_run:
        provision.hand_over(scratch_checked, user_text)
    return command_line


# ---------------------------------------------------------------- start and clean up

def start(launch: Launch, args: Sequence[str] = (), *, root: Path, run_id: str, lock: dict, runner: Any = None, role: str = "mcp",
          network: str = "none", interactive: bool = False, tool_mounts: Sequence[Mount] = (), env_names: Sequence[str] = (),
          env: Optional[Mapping[str, str]] = None, command: Optional[Sequence[str]] = None, entrypoint: Optional[str] = None,
          scratch: Optional[Path] = None, workdir: Optional[str] = None, memory: Optional[str] = None, cpus: Optional[str] = None,
          environ: Optional[Mapping[str, str]] = None) -> str:
    """Start the target detached as `qa-<run>-<role>` (default `qa-<run>-mcp`) and return that name: the container a bridge runs in, whose namespace the
    Node tools join. `command` and `tool_mounts` carry the bridge (`node` and `mcp-proxy` mounted read-only, `mcp-proxy ... -- <run>`). The image of a
    `service` target is read first (`service_image`). StartFailed when Docker refuses; Refused when the service has no container."""
    ask = runner if runner is not None else RUNNER
    image = None if launch.binary is not None else service_image(root, run_id, launch.service or "", runner=ask)
    container = name(run_id, role)
    command_line = argv(launch, args, root=root, run_id=run_id, lock=lock, name=container, network=network, interactive=interactive, tool_mounts=tool_mounts,
                        env_names=env_names, env=env, command=command, entrypoint=entrypoint, scratch=scratch, workdir=workdir, image=image,
                        memory=memory, cpus=cpus, detach=True, environ=environ)
    code, _out, err = ask(command_line, cwd=str(root), timeout=START_TIMEOUT)
    if code != 0:
        raise StartFailed("cannot start %s: %s" % (container, sandbox._brief(err or "")))
    return container


def cleanup(root: Path, run_id: str, runner: Any = None) -> int:
    """Remove this run's target containers, Node tool containers, the probes' canary listener and the role header forwarder (each carries the run label and its own `deep-qa.tool` value), by label and
    one id at a time; the number removed. Nothing is pruned: no other container, image, network or volume is touched."""
    removed = sandbox.remove_tool_containers(root, run_id, runner, TARGET_TOOL)
    for tool in sorted(provision.NODE_TOOLS):
        removed += sandbox.remove_tool_containers(root, run_id, runner, "node-" + tool)
    removed += sandbox.remove_tool_containers(root, run_id, runner, CANARY_TOOL)
    return removed + sandbox.remove_tool_containers(root, run_id, runner, AUTHPROXY_TOOL)
