"""An ephemeral Docker Compose environment per run: the project's own app, brought up under its own project name.

`up` reads each Compose file through the pinned yq (`compose_read.py`: full YAML semantics, every file it names must lie inside
the project), then reads the merged configuration with `docker compose config`, refuses what would give a service a hold on the host or on
the sandbox's own scan network (an allow-list over the merged configuration: bind mounts only inside the project, no added capability,
device, unconfined profile or host namespace, no host or external network, no network of the scan network's name or of the publish
network's; see `_refusals`; and a remote engine), writes an override that drops every port binding of the project, makes every
network of the project (the implicit `default` too) `internal` with the gateway-isolation options and joins every service to the
internal `qa_scan` network, brings the project up, checks that every network that exists is internal and has no gateway, starts a
publisher container (`publish.py`) that opens one loopback port per service port and relays it, and starts a forwarder container on the
scan network. The app services have no route out: an SSRF payload cannot make the app fetch from outside, and a service that needs an
outside host gets none (mock it, spec section 9). The publishers (`qa-<run>-pub`, `qa-<run>-pub-<purpose>`) are the only containers the sandbox itself creates on a non-internal network (the egress proxy of a staging session, on
`qa-<run>_egress_out`, is the other container of a run with a route out; it is started by `egress.py`, not here). It sits on a plain
`qa-<run>_publish` bridge (on this engine a container on an internal network gets no port mapping); it relays the mapped service
ports to the host's loopback and nothing else. The forwarder stays on the internal network, because scanner containers join its network
namespace, so they use the same loopback URL as the host browser. `reset` rebuilds the environment on the same ports (the publisher
keeps them) and replays the recorded seeds; `down` removes only what this run created. `up --pin SERVICE:TARGET=HOSTPORT` (repeatable, at most 8) publishes that service port on the loopback port HOSTPORT instead of one Docker chooses, as `127.0.0.1:HOST:SLOT` (the other ports stay `127.0.0.1::SLOT`; a pin
that is already in use on the machine is exit 4, and `env.json` records the pins). `seed --file PATH` runs a script of the project (a plain file inside it, at most `MAX_SEED_FILE_BYTES` of UTF-8 text) as `docker compose exec -T SERVICE sh -s`
with the file's bytes on standard input, so nothing of the script is on a command line; the path and sha256 are recorded, `reset` replays the file and refuses one that changed. `up --env-file FILE` gives the Compose app the values its file reads: a private file of `NAME=value` lines
(`envfile.py`: a regular file of this user, mode 0600, no link at its last component) whose values go into the environment of every `docker compose` command of the run and nowhere else (no command line, note,
`env.json` or stream: its path is recorded, and what the sandbox relays is scrubbed of the values by value; later commands read the file again). `up` and `reset` end the Compose `up` call with `--build` (the services that have a `build:` section are built again through the layer cache); `--no-build` keeps an existing image, and `up --no-build` records `no_build` in `env.json` so `reset` repeats it.
`seed --verify CMD` runs `sh -c CMD` in the seed's service after the seed (exit 0 is the proof; a failure is exit 4 and the seed is not recorded; the check is recorded with the seed and `reset` runs it after each replay, printing one line per seed and warning about a silent replay with no check),
and a failed seed or replay prints the masked tail of its output (`seed --show [N]` prints it for a good seed). When the Compose `up` fails, the log of up to three failed services is read before the teardown, saved in `runs/<run>/sandbox/failed-up.log` and its tail printed; a service that
exited 0 and printed nothing is warned about after a good `up`. `logs --run R --service S [--tail N]` prints a service's masked container log; `restart --run R --service S` restarts one service; `mail --list` also counts and lists the messages, and `mail --save-link PATH` writes the first link of the
newest mail to a new private file in the run folder when its host is the run's own. A run whose plan is bound to a leased Docker host (`state.bind_engine`) is exit 2 for `up`, `reset`, `down`, `seed`, `mail`, `logs` and `restart`: they run on the machine, through `remote.py exec`.
State is `runs/<run>/env.json`
(`deep-qa/env@1`) and the override under `runs/<run>/sandbox/`. The Compose `config` output holds environment
values: it is parsed in memory and never printed, logged or saved. Exit codes: 0 ok, 2 usage, 4 refused or
unavailable, 5 integrity (bad state, bad lock).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import json
import hashlib
import os
import posixpath
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import common  # noqa: E402
from common import guard_argv, paths, read_json, write_json_atomic  # noqa: E402
from masking import MIN_SECRET_LEN, SENSITIVE_NAME_RE, mask_text, plain_text  # noqa: E402
import compose_read  # noqa: E402
import egress  # noqa: E402
import envfile  # noqa: E402
import importkit  # noqa: E402
from compose_read import REMOTE_CONTEXT_RE, outside_project, read_problem  # noqa: E402
import provision  # noqa: E402
import publish  # noqa: E402
import secrets_scrub  # noqa: E402
import state  # noqa: E402
from provision import Mount  # noqa: E402

MIN_COMPOSE = (2, 24, 4)
ENV_SCHEMA = "deep-qa/env@1"
LOOPBACK = "127.0.0.1"
FORWARDER_TOOL = provision.FORWARDER_TOOL
SCAN_NETWORK = provision.NETWORK_SUFFIXES["scan"]
PUBLISH_NETWORK = provision.NETWORK_SUFFIXES["publish"]          # `qa-<run>_publish`: the publisher's plain bridge (`publish.py`); a project may not define a network of that name
LABEL = provision.RUN_LABEL
COMPOSE_DEFAULTS = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
MAX_CONFIG_BYTES = 8 * 1024 * 1024
MAX_PINS = 8                              # `up --pin`: the most host ports one run pins
MAX_SEED_FILE_BYTES = 1024 * 1024         # `seed --file`: a seed script is text, and one megabyte is far more than a seed needs
MAX_MAIL_BYTES = 2 * 1024 * 1024
SEED_TAIL = 15                            # a failed seed (or replay) shows the last lines of its output; `seed --show` without a number shows this many
MAX_SHOW = 100                            # `seed --show N`: at most this many lines
MAX_TAIL_INPUT = 256 * 1024               # `_tail_lines` reads the end of a text at most this long: the last lines of a huge log are all it keeps
LOGS_DEFAULT_TAIL, MAX_LOGS_TAIL = 50, 500   # `logs --tail N`
MAX_LOGS_LINE, MAX_LOGS_BYTES = 500, 64 * 1024   # `logs`: each line is cut at this many characters, the whole output at this many bytes
FAILED_SERVICES, FAILED_LOG_LINES, FAILED_SHOWN, BUILD_ERROR_LINES = 3, 40, 20, 6    # a failed `up`: services read, log lines each, lines printed, error lines of a failed build
MAIL_LIST = 20                            # `mail --list`: the most messages listed
UP_TIMEOUT = 900.0
MAX_LINKS, MAX_CODES = 20, 10

RUNNER = provision.RUNNER            # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

# a Compose service or network name is `[a-zA-Z0-9._-]+`; one that starts with a dot or a dash is left out (it would read as an option or a relative name)
_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*", re.ASCII)
_PIN_RE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9._-]*):(\d{1,5})=(\d{1,5})", re.ASCII)
_ADDRESS_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,255}", re.ASCII)
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_PUBLISHED_RE = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3}|\[[0-9A-Fa-f:]+\]):(\d{1,5})")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
# what `mail --save-link` trusts: printable ASCII with no backslash, and an authority of a plain host with an optional port
_PLAIN_LINK_RE = re.compile(r"https?://[\x21-\x5b\x5d-\x7e]+", re.ASCII)
# a saved link is one line of a file that a tool or a person may read into a shell: none of the characters that a shell reads as syntax is saved (`&`, `=`, `?`, `%` and `~` of an ordinary query string are not on the list)
_SHELL_META_RE = re.compile(r"[;$`{}|()<>\"'\\!]")
_PLAIN_AUTHORITY_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?::\d{1,5})?", re.ASCII)
_CODE_RE = re.compile(r"(?<![\w.@/-])\d{4,8}(?!\w|[.,]\d)")
_YAML_WORDS = frozenset(("y", "n", "yes", "no", "on", "off", "true", "false", "null", "~"))


class Exit(Exception):
    def __init__(self, code: int, message: str = "", detail: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = list(detail)            # lines printed on stderr after the message, already masked (`_tail_block`)


class SandboxError(Exception):
    """The run has no usable sandbox state."""

    def __init__(self, message: str, code: int = 2) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------- the env file of `up --env-file`

# Names that an env file may not set, besides `envfile.refused` (the one list of names that change how a command runs: `PATH`, `LD_*`, `DOCKER_*`, `COMPOSE_*`, `*_PROXY`, `SSL_*`, ...): the ones the Compose
# environment above is built from (`provision._ENV_KEEP` and its prefixes, which also covers `HOME`).
_ENV_FILE_OWN_NAMES = frozenset(name.upper() for name in provision._ENV_KEEP) | frozenset(("DO_NOT_TRACK",))


class _Active:
    """The values of the env file of the command that is running: put into the environment of every `docker compose` command (`_run`), hidden by value from everything the sandbox relays (`_relay`)."""
    values: Dict[str, str] = {}
    root: Optional[Path] = None
    stack: Optional["contextlib.ExitStack"] = None


def _env_file_refusal(name: str) -> Optional[str]:
    upper = name.upper()
    if envfile.refused(name):
        return "%s is a setting that changes how a command runs (shell, loader, interpreter, git, docker, ssh) and never comes from an env file" % name
    if upper in _ENV_FILE_OWN_NAMES or upper.startswith(provision._ENV_PREFIXES):
        return "%s is a name that the Compose environment sets or Compose itself reads; an env file does not set it" % name
    return None


def read_env_file(given: str, warn_short: bool = True) -> Dict[str, str]:
    """The values of the env file `given` (a path): a regular file opened without following a link at its last component, owned by the current user, with no group or other permission bit, at most
    `envfile.MAX_BYTES` bytes and `envfile.MAX_NAMES` names, in the `NAME=value` form `pilot_env.py` and `remote.py secrets` write. Exit 2, naming the file and the reason and never a value or a line."""
    absolute = os.path.abspath(given)
    try:
        values = envfile.read_private(absolute)
    except envfile.EnvFileError as exc:
        raise Exit(2, "the env file %s %s" % (plain_text(absolute, 200), exc))
    for name in values:
        problem = _env_file_refusal(name)
        if problem:
            raise Exit(2, "the env file %s holds a name it may not: %s" % (plain_text(absolute, 200), problem))
    short = sorted(name for name, value in values.items() if value and len(value) < MIN_SECRET_LEN and SENSITIVE_NAME_RE.search(name))
    if warn_short and short:                    # once, by name only: the value pass of `_relay` cannot hide a value this short from relayed Compose text
        _warn("%s under %d characters: %s cannot be hidden by value in Compose text" % (
            "%s is" % short[0] if len(short) == 1 else "%s are" % ", ".join(short), MIN_SECRET_LEN, "it" if len(short) == 1 else "they"))
    return values


def _activate(root: Path, values: Mapping[str, str]) -> None:
    _Active.values, _Active.root = dict(values), root
    if _Active.stack is not None:
        for value in values.values():
            _Active.stack.enter_context(secrets_scrub.hide(value))


def _use_recorded_env_file(root: Path, env: Mapping[str, Any], *, tolerant: bool = False) -> None:
    """Read again the env file that `up` recorded in `env.json` (a command that runs Compose needs its values again). A file that cannot be read now is Exit 2 naming it; `down` (`tolerant`) says so and goes on
    without the values."""
    given = env.get("env_file")
    if not given:
        return
    try:
        if not isinstance(given, str) or not os.path.isabs(given):
            raise Exit(2, "env.json names no usable env file")
        _activate(root, read_env_file(given, warn_short=False))          # the warning was given by `up`
    except Exit as exc:
        if not tolerant:
            raise Exit(2, "%s (this run's sandbox was brought up with it: put the file back, or run down)" % exc.message)
        _warn("%s (going on without its values)" % exc.message)


def _relay(text: str) -> str:
    """`text` with the values of the active env file hidden (the value pass of `secrets_scrub`, which also hides each value's URL-encoded, base64 and JSON-escaped forms). A no-op with no env file."""
    if not _Active.values or not text:
        return text
    return secrets_scrub.scrub_values(text, _Active.root)


# ---------------------------------------------------------------- names and state

def project_name(run_id: str) -> str:
    """The Compose project of a run: `qa-<run_id>`; ValueError unless `run_id` is a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "qa-" + run_id


def forwarder_name(run_id: str) -> str:
    return project_name(run_id) + "-fwd"


def publisher_name(run_id: str) -> str:
    """The sandbox's own publisher: `qa-<run>-pub` (`publish.py`)."""
    return publish.container_name(run_id, publish.SANDBOX)


def _scan_network(run_id: str) -> str:
    return "%s_%s" % (project_name(run_id), SCAN_NETWORK)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _need_run(root: Path, run_id: str) -> Path:
    directory = paths.run_dir(root, run_id)
    if not directory.is_dir():
        raise Exit(2, "no such run: start one with state.py new-run")
    return directory


def _refuse_bound_run(root: Path, run_id: str) -> None:
    """Exit 2 for a run whose plan is bound to a leased Docker host (`state.bind_engine`, written by `remote.py push`): this machine's engine holds none of its containers, so `down` or `reset` here would find
    nothing and report a clean state. The run that the same command makes on the machine has its own id and no binding, so it passes. A plan that is missing or unreadable changes nothing."""
    try:
        plan = state.load_plan(paths.run_dir(root, run_id))
    except (ValueError, OSError):
        return
    if plan.get("engine"):
        raise Exit(2, "run %s works on the Docker host of lease %s: run this command there, through remote.py exec (the run on the machine has its own id)"
                   % (run_id, plain_text(str(plan.get("lease") or "?"), 80)))


def _need_unbound_run(root: Path, run_id: str) -> Path:
    """`_need_run`, and the run is not bound to a leased Docker host (`_refuse_bound_run`): for every command that drives this machine's engine."""
    directory = _need_run(root, run_id)
    _refuse_bound_run(root, run_id)
    return directory


def _env_path(root: Path, run_id: str) -> Path:
    return paths.run_dir(root, run_id) / "env.json"


def load_env(root: Path, run_id: str) -> dict:
    """`runs/<run>/env.json`; SandboxError when the run has no sandbox (code 2) or the file is bad (code 5)."""
    try:
        env = read_json(_env_path(Path(root), run_id), None)
    except ValueError as exc:
        raise SandboxError("env.json is unreadable: %s" % exc, 5)
    if env is None:
        raise SandboxError("this run has no sandbox: run sandbox.py up first")
    if not isinstance(env, dict) or env.get("schema") != ENV_SCHEMA or not isinstance(env.get("services"), dict) \
            or not isinstance(env.get("seeds"), list) or not isinstance(env.get("compose_files"), list):
        raise SandboxError("env.json is not %s" % ENV_SCHEMA, 5)
    return env


def _write_env(root: Path, run_id: str, env: dict) -> None:
    write_json_atomic(_env_path(root, run_id), env)


def _sandbox_dir(root: Path, run_id: str) -> Path:
    directory = paths.run_dir(root, run_id) / "sandbox"
    directory.mkdir(mode=0o755, exist_ok=True)
    return directory


def _say(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _warn(text: str) -> None:
    sys.stderr.write("sandbox: %s\n" % mask_text(_relay(text))[:500])


def _brief(err: str) -> str:
    first = next((line.strip() for line in _relay(err).splitlines() if line.strip()), "")
    return mask_text(first)[:300]


def _hide_shapes(text: str) -> str:
    """`text` with every substring that has the shape of a live credential (`secrets_scrub.PRODUCTION_SHAPES`: a GitHub or Slack token, an AWS key id, a JWT, ...) replaced by `***`. `mask_text` hides a value by
    the name or flag in front of it; the output of a container has no such frame."""
    for pattern, _label in secrets_scrub.PRODUCTION_SHAPES:
        text = pattern.sub("***", text)
    return text


def _tail_lines(*texts: str, n: int, width: int = 300) -> List[str]:
    """The last `n` non-empty lines of `texts` (read in the order given), each hidden the way everything the sandbox relays is: the values of `up --env-file` by value (`_relay`), then the credential shapes of
    `masking.mask_text` and of `secrets_scrub.PRODUCTION_SHAPES`, control characters printed as escapes, a line longer than `width` characters cut. The one reader of a container's text: never print an unmasked line of one."""
    joined = "\n".join(text for text in texts if text)[-MAX_TAIL_INPUT:]
    masked = _hide_shapes(mask_text(_relay(joined)))
    lines = [line.replace("\t", " ").rstrip() for line in masked.splitlines()]
    return [plain_text(line, width) for line in [line for line in lines if line.strip()][-n:]]


def _count_lines(*texts: str) -> int:
    """How many non-empty lines `texts` hold (of the last `MAX_TAIL_INPUT` characters)."""
    return sum(1 for text in texts for line in (text or "")[-MAX_TAIL_INPUT:].splitlines() if line.strip())


def _tail_block(title: str, lines: Sequence[str]) -> List[str]:
    """The stderr lines of a tail: `sandbox: <title> (last N lines):` and the lines, each prefixed `  | `; none when there is nothing to show."""
    if not lines:
        return []
    return ["sandbox: %s (last %d line%s):" % (title, len(lines), "" if len(lines) == 1 else "s")] + ["  | " + line for line in lines]


# ---------------------------------------------------------------- docker commands

def _compose_env() -> Dict[str, str]:
    """The environment of every `docker compose` command: the allow-listed names only (`provision._env` in its `compose` mode:
    PATH, locale, `DOCKER_*` and the like; no proxy URL, `HOME`, `USER` or `LOGNAME`, which may carry credentials or a user
    name), so `${VAR}` in the project's Compose file is interpolated from the project's own `.env` and those names, never from
    the rest of the caller's environment."""
    return provision._env(os.environ, compose=True)


def _run(root: Path, argv: Sequence[str], timeout: float = 120.0, stdin: Optional[str] = None) -> Tuple[int, str, str]:
    extra: Dict[str, Any] = {} if stdin is None else {"input": stdin}
    if list(argv[:2]) == ["docker", "compose"]:
        env = _compose_env()
        env.update(_Active.values)            # the values of `up --env-file`, in the environment of Compose and nowhere else; the names were checked against this environment's own
        code, out, err = RUNNER(list(argv), env=env, cwd=str(root), timeout=timeout, **extra)
        return code, out, _relay(err)
    return RUNNER(list(argv), cwd=str(root), timeout=timeout, **extra)


def _why(err: str) -> str:
    """The reason in a failed `docker compose` run's stderr: the last line that reads as an error (Compose prints its progress first and the
    cause last), else the first line (`_brief`)."""
    lines = [line.strip() for line in _relay(err or "").splitlines() if line.strip()]
    cause = next((line for line in reversed(lines) if re.search(r"error|failed|refused|denied|conflict", line, re.IGNORECASE)), None)
    return mask_text(cause)[:300] if cause else _brief(err)


def _compose(project: str, *args: str, files: Sequence[str] = ()) -> List[str]:
    argv = ["docker", "compose", "-p", project]
    for name in files:
        argv += ["-f", str(name)]
    return argv + list(args)


def _preflight(root: Path) -> None:
    """Compose at or above MIN_COMPOSE, and an engine on this machine; Exit 4 otherwise."""
    code, out, _err = _run(root, ["docker", "compose", "version", "--short"], 60.0)
    found = _VERSION_RE.search(out or "") if code == 0 else None
    if found is None:
        raise Exit(4, "docker compose is not available")
    version = tuple(int(part) for part in found.groups())
    if version < MIN_COMPOSE:
        raise Exit(4, "Docker Compose %s or newer is needed; found %s"
                   % (".".join(map(str, MIN_COMPOSE)), ".".join(map(str, version))))
    try:
        publish.refuse_remote_engine(root, RUNNER)          # the one check, shared with `publish.start`
    except publish.PublishError as exc:
        raise Exit(4, str(exc))


def _probe_name(run_id: str) -> str:
    return provision.owned_network_name(run_id, "probe")


ISOLATION_REFUSAL = "this Docker engine cannot isolate the gateway of an internal network: %s"
NOT_KEPT = "the probe network did not keep the options"


def network_isolated(inspect_output: str) -> bool:
    """Whether the `docker network inspect` text describes an internal network that kept the gateway-isolation options and whose IPAM
    entries carry no gateway address. `Options` is what the caller passed in, and a driver may ignore a key it does not know: the effect is
    what counts, so no IPAM entry may carry a gateway address either. Anything else, an unreadable answer included, is no."""
    try:
        described = json.loads(inspect_output)[0]
        return bool(described.get("Internal")) and publish.isolation_problem(described) is None     # the one check, shared with `publish.start`
    except (ValueError, LookupError, TypeError, AttributeError):
        return False


def probe_gateway_isolation(run: Callable[[Sequence[str], float], Tuple[int, str, str]], name: str,
                            label: str) -> Tuple[Optional[str], Optional[str]]:
    """Whether the engine behind `run(argv, timeout) -> (code, out, err)` creates an internal network with the gateway-isolation
    options and keeps them: `(problem, leftover)`. When the create fails, one `network rm` of the probe name follows, in case the
    daemon made the network after the client gave up. `problem` is None when it does and the reason when it does not; `leftover` is
    None, or the text of the failure to remove the probe network `name` (then it is still there). The probe network carries the
    run label `label` and is removed at once, whatever the answer. The sandbox (`up`) and the doctor use this one probe."""
    argv = ["docker", "network", "create", "--internal"]
    for key, value in provision.GATEWAY_ISOLATION.items():
        argv += ["-o", "%s=%s" % (key, value)]
    argv += ["--label", "%s=%s" % (LABEL, label), name]
    code, _out, err = run(argv, 60.0)
    if code != 0:
        # a create that timed out on the client side may still have made the network in the daemon: one removal, best effort
        # (it fails harmlessly when there is nothing to remove)
        run(["docker", "network", "rm", name], 60.0)
        return _brief(err), None
    problem: Optional[str] = None
    leftover: Optional[str] = None
    try:
        code, out, _err = run(["docker", "network", "inspect", name], 60.0)
        if not network_isolated(out if code == 0 else ""):
            problem = NOT_KEPT
    finally:
        code, _out, err = run(["docker", "network", "rm", name], 60.0)
        if code != 0:
            leftover = "cannot remove the probe network %s: %s" % (name, _brief(err))
    return problem, leftover


def _check_gateway_isolation(root: Path, run_id: str) -> None:
    """Exit 4 unless this engine creates an internal network with the gateway-isolation options and keeps them (see
    `probe_gateway_isolation`); a probe network that could not be removed is warned about."""
    problem, leftover = probe_gateway_isolation(lambda argv, timeout: _run(root, argv, timeout), _probe_name(run_id), run_id)
    if leftover is not None:
        _warn(leftover)
    if problem is not None:
        raise Exit(4, ISOLATION_REFUSAL % problem)


def _check_scan_network(root: Path, run_id: str) -> None:
    """Exit 4 unless the run's real scan network (the one Compose made, merged over whatever the project said) is internal, kept the
    gateway-isolation options and carries no IPAM gateway: what the probe checks on a fresh network, checked on the one that counts."""
    name = _scan_network(run_id)
    code, out, err = _run(root, ["docker", "network", "inspect", name], 60.0)
    if code != 0 or not network_isolated(out):
        raise Exit(4, "refused: the scan network %s is not internal, did not keep the gateway-isolation options or has a gateway address%s"
                   % (name, "" if code == 0 else " (it could not be inspected: %s)" % _brief(err)))


def _expected_containers(config: Mapping[str, Any]) -> Dict[str, int]:
    """`{service: containers it should have after `up`}` from the merged configuration, which already leaves out a service whose profile is
    not enabled: `scale`, else `deploy.replicas`, else one; a service scaled to 0 has none, and none is expected of it."""
    found: Dict[str, int] = {}
    for name, service in config["services"].items():
        count = 1
        deploy = service.get("deploy") if isinstance(service.get("deploy"), dict) else {}
        for value in (service.get("scale"), deploy.get("replicas")):
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                count = value
                break
        found[name] = count
    return found


def _project_networks(root: Path, run_id: str, config: Mapping[str, Any]) -> List[str]:
    """Every network a container of this run's Compose project is on (read from `docker inspect` of the project's containers, found by the
    Compose label, so a network with an explicit `name:` is in the list and a name prefix decides nothing), the scan network first.
    Exit 4 when the containers cannot be listed or inspected, or when a service that should run has fewer containers than the configuration
    asks for (an empty or short list would otherwise let the check pass on what it did not see): a check that finds nothing must not pass."""
    project = project_name(run_id)
    code, out, err = _run(root, ["docker", "ps", "-a", "--filter", "label=%s%s" % (_COMPOSE_LABEL, project), "--format",
                                 "{{.ID}}\t{{.Label \"com.docker.compose.service\"}}\t{{.Label \"%s\"}}" % ONEOFF_LABEL], 60.0)
    if code != 0:
        raise Exit(4, "cannot list the containers of %s to check their networks: %s" % (project, _brief(err)))
    scan = _scan_network(run_id)
    names = [scan]
    seen: Dict[str, int] = {}
    for line in (out or "").splitlines():
        if not line.strip():
            continue
        ident, _tab, rest = line.strip().partition("\t")
        service, _tab, oneoff = rest.partition("\t")
        if _CONTAINER_ID_RE.fullmatch(ident) is None:
            raise Exit(4, "cannot list the containers of %s to check their networks: unexpected output" % project)
        if oneoff.strip().lower() != "true":          # a one-off container (`compose run`) is checked below like any other, but it is not one of the service's own
            seen[service] = seen.get(service, 0) + 1
        code, described, err = _run(root, ["docker", "inspect", ident], 60.0)
        try:
            joined = json.loads(described)[0]["NetworkSettings"]["Networks"] if code == 0 else None
        except (ValueError, LookupError, TypeError):
            joined = None
        if not isinstance(joined, dict):
            raise Exit(4, "cannot read the networks of a container of %s%s" % (project, ": " + _brief(err) if code != 0 else ""))
        names.extend(str(name) for name in joined if str(name) not in names)
    for service, wanted in _expected_containers(config).items():
        if seen.get(service, 0) < wanted:
            raise Exit(4, "cannot check the networks of %s: %d of %d containers of the service %s were listed"
                       % (project, seen.get(service, 0), wanted, plain_text(service, 60)))
    return names


def _check_project_networks(root: Path, run_id: str, config: Mapping[str, Any]) -> List[str]:
    """Exit 4 unless every network of the project, the default one included, is internal, kept the gateway-isolation options, carries no
    gateway and is this run's (`publish.network_problem`: this run's label or this run's Compose project label, so a network that Compose
    adopted from another project by its explicit `name:` is refused): what the override asks for, checked on the networks the containers
    are on (the scan network itself is `_check_scan_network`). The names, the scan network first; the publisher joins exactly these."""
    names = _project_networks(root, run_id, config)
    for name in names[1:]:
        code, out, err = _run(root, ["docker", "network", "inspect", "--", name], 60.0)
        if code != 0 or not network_isolated(out):
            raise Exit(4, "refused: the network %s is not internal, did not keep the gateway-isolation options or has a gateway address%s"
                       % (plain_text(name, 80), "" if code == 0 else " (it could not be inspected: %s)" % _brief(err)))
        try:
            described = json.loads(out)[0]
        except (ValueError, LookupError, TypeError):
            described = None
        problem = publish.network_problem(described, name, run_id)
        if problem is not None:
            raise Exit(4, "refused: the network %s %s" % (plain_text(name, 80), problem))
    return names


def _need_image(root: Path, tool: str) -> Tuple[dict, str]:
    lock = provision.load_lock()
    ref = provision.image_ref(tool, lock)
    code, _out, _err = _run(root, ["docker", "image", "inspect", ref], 60.0)
    if code != 0:
        raise Exit(4, "the %s image is missing: run provision.py install --tool %s (the human must agree)" % (tool, tool))
    return lock, ref


def _need_forwarder_image(root: Path) -> Tuple[dict, str]:
    return _need_image(root, FORWARDER_TOOL)


# ---------------------------------------------------------------- the project's Compose configuration

def _compose_files(root: Path, given: Sequence[str]) -> List[str]:
    base = root.resolve()
    chosen = list(given)
    if not chosen:
        chosen = [name for name in COMPOSE_DEFAULTS if (base / name).is_file()][:1]
    if not chosen:
        raise Exit(2, "no Compose file found: pass --compose FILE")
    files = []
    for item in chosen:
        resolved = (base / item).resolve()
        try:
            relative = resolved.relative_to(base)
        except ValueError:
            raise Exit(2, "a Compose file lies inside the project: %s" % plain_text(item, 80))
        if not resolved.is_file():
            raise Exit(2, "Compose file not found: %s" % plain_text(item, 80))
        files.append(relative.as_posix())
    return files


def _config_json(root: Path, files: Sequence[str], *flags: str) -> Any:
    argv = ["docker", "compose"] + [a for name in files for a in ("-f", name)] + ["config", *flags, "--format", "json"]
    code, out, err = _run(root, argv, 120.0)
    if code != 0:
        raise Exit(4, "docker compose config failed (exit %d): %s" % (code, _brief(err)))
    if len(out) > MAX_CONFIG_BYTES:
        raise Exit(5, "docker compose config output is too large")
    try:
        return json.loads(out)
    except (ValueError, RecursionError):
        raise Exit(5, "docker compose config gave no JSON")


def _read_config(root: Path, files: Sequence[str]) -> dict:
    """The merged configuration, in memory only (it holds interpolated values and is never printed, logged or saved).

    Two readings: `config` (interpolated, normalised) and `config --no-interpolate`. The first inlines every `env_file` into
    `environment` and every `label_file` into `labels` and drops the keys, so the files a service reads can only be judged
    from the second, which keeps both with absolute paths; they are copied onto the services of the first."""
    config = _config_json(root, files)
    if not isinstance(config, dict) or not isinstance(config.get("services"), dict) or not config["services"]:
        raise Exit(5, "docker compose config lists no services")
    raw = _config_json(root, files, "--no-interpolate")
    kept = raw.get("services") if isinstance(raw, dict) else None
    if not isinstance(kept, dict):
        raise Exit(5, "docker compose config --no-interpolate lists no services")
    for name, service in kept.items():
        target = config["services"].get(name)
        if isinstance(service, dict) and isinstance(target, dict):
            for key in ("env_file", "label_file"):
                if key in service:
                    target[key] = service[key]
    for name, service in config["services"].items():
        if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None or not isinstance(service, dict):
            raise Exit(5, "a service name is not supported: %s" % plain_text(name, 60))
    return config


_HOST_NETWORKS = frozenset(("host", "bridge", "none"))


def _is_path(source: str) -> bool:
    """Whether a volume source names a host path (a named volume is a bare name)."""
    return source.startswith(("/", ".", "~"))


def _bind_sources(service: Mapping[str, Any]) -> List[str]:
    """The host paths a service mounts: the source of every bind volume, in the long and the short syntax."""
    sources = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            source = str(volume.get("source") or "")
            if volume.get("type") == "bind" or _is_path(source):
                sources.append(source)
        elif isinstance(volume, str):
            source = volume.split(":", 1)[0]
            if _is_path(source):
                sources.append(source)
    return sources


def _set(value: Any) -> bool:
    return bool(value) and value != "false"


# ---------------------------------------------------------------- the guard's state folder is never the app's

STATE_NAME = compose_read.STATE_NAME         # `.deep-qa`: the scope, the approvals, the ledger, the lease record and the reports
MASK_BYTES = 1024 * 1024                     # the size of the empty memory folder laid over the state folder inside a container
COVER_PREFIX = "qa_cover_"                    # the name of the named volume that covers the state folder for a service that others take volumes from


_state_paths = compose_read.state_paths           # one definition of the state folder (the walk of the Compose files needs it too)
_resolved = compose_read.resolved
_under = compose_read.under
_inside_state = compose_read.inside_state


def _shown(root: Path, path: str, width: int = 80) -> str:
    """A host path as the project writes it: relative to the project root (`.deep-qa/scope.yml`), never the machine's absolute path."""
    base = os.path.realpath(str(root))
    joined = os.path.normpath(os.path.join(base, os.path.expanduser(str(path))))
    return plain_text(os.path.relpath(joined, base) if _under(joined, base) else str(path), width)


def _binds(service: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """`(host source, container target)` of every bind volume of a service, in the long and the short syntax."""
    found = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            source, target = str(volume.get("source") or ""), str(volume.get("target") or "")
            if volume.get("type") == "bind" or _is_path(source):
                found.append((source, target))
        elif isinstance(volume, str):
            parts = volume.split(":")
            if len(parts) >= 2 and _is_path(parts[0]):
                found.append((parts[0], parts[1]))
    return found


def _container_path(path: str) -> str:
    """A container path, normalised (`//` and `/./` and `..` gone, no trailing slash); a relative path is left as it is."""
    return "/" + posixpath.normpath(str(path)).lstrip("/") if str(path).startswith("/") else str(path)


def _targets(service: Mapping[str, Any]) -> List[str]:
    """Every container path a service mounts something at: its volumes (any kind), its `tmpfs` key."""
    found = []
    for volume in service.get("volumes") or []:
        if isinstance(volume, dict):
            found.append(str(volume.get("target") or ""))
        elif isinstance(volume, str):
            parts = volume.split(":")
            found.append(parts[1] if len(parts) >= 2 else parts[0])
    tmpfs = service.get("tmpfs")
    for entry in [tmpfs] if isinstance(tmpfs, str) else tmpfs if isinstance(tmpfs, list) else []:
        found.append(str(entry).split(":")[0])
    return [_container_path(path) for path in found if path]


def _volumes_from(service: Mapping[str, Any], services: Mapping[str, Any]) -> List[str]:
    """The services of the project whose volumes a service takes over (`volumes_from`; `name`, `name:ro` and `service:name`)."""
    found = []
    for entry in service.get("volumes_from") or []:
        parts = str(entry).split(":")
        name = parts[1] if parts[0] == "service" and len(parts) > 1 else parts[0]
        if parts[0] != "container" and name in services:
            found.append(name)
    return found


def _inherited(name: str, services: Mapping[str, Any]) -> List[str]:
    """Every service a service takes volumes from, through `volumes_from` of `volumes_from` too (a cycle ends)."""
    seen: List[str] = []
    queue = _volumes_from(services[name], services)
    while queue:
        item = queue.pop(0)
        if item != name and item not in seen:
            seen.append(item)
            queue.extend(_volumes_from(services[item], services))
    return seen


def _own_masks(root: Path, service: Mapping[str, Any]) -> List[str]:
    """The container paths of the state folder inside the bind mounts of a service that hold it: for a source that is the project root or a
    folder above the state folder inside the project, the mount's target plus the state folder's relative path (both spellings of a linked one)."""
    base = os.path.realpath(str(root))
    found: List[str] = []
    for source, target in _binds(service):
        if not target.startswith("/"):
            continue
        for host in _resolved(root, source):
            if not _under(host, base):
                continue
            for state in _state_paths(root):
                if state != host and _under(state, host):
                    rel = os.path.relpath(state, host).replace(os.sep, "/")
                    found.append(_container_path(posixpath.normpath(target + "/" + rel)))
    return list(dict.fromkeys(found))


def _state_masks(config: Mapping[str, Any], root: Path) -> Dict[str, List[str]]:
    """`{service: [container paths where the guard's state folder would show]}`: through a bind mount of the service's own, or one it takes
    over with `volumes_from` (the override covers its own with an empty folder; a service that takes volumes over gets the cover with them)."""
    services = config["services"]
    found: Dict[str, List[str]] = {}
    for name, service in services.items():
        masks = _own_masks(root, service)
        for other in _inherited(name, services):
            masks.extend(_own_masks(root, services[other]))
        masks = list(dict.fromkeys(masks))
        if masks:
            found[name] = masks
    return found


def _mask_conflicts(config: Mapping[str, Any], root: Path) -> List[str]:
    """Services that already mount something at a path the sandbox must cover (their own volumes and `tmpfs`, and the ones they take over)."""
    services = config["services"]
    problems = []
    for name, masks in _state_masks(config, root).items():
        taken = set(_targets(services[name]))
        for other in _inherited(name, services):
            taken.update(_targets(services[other]))
        for path in masks:
            if path in taken:
                problems.append("service %s already mounts %s, the path where the sandbox must cover the guard's state folder (%s) with an empty "
                                "folder; mount something else there or bind a smaller folder" % (name, plain_text(path, 80), STATE_NAME))
    return problems


# Whether a build of a service would put the guard's state folder in its image is not read from the ignore file. The ignore rules of the Docker
# engine are subtle (the verdict for a folder depends on the result for its parents, on `!` lines that come before the line that excludes it, on
# runs of stars, on escapes), and every static reader of them was found wrong by a real build. So the sandbox asks BuildKit itself: a probe build
# with the same context and the same ignore file as the service's build, `FROM scratch` and one `COPY` of the state folder's path. A build that
# fails because the path is not there ("not found") means the ignore file keeps it out; one that succeeds means it would be in the image; any other
# failure refuses (fail closed). Nothing of the project runs: BuildKit reads files for `FROM scratch` and exports them to a private temporary folder.
PROBE_TIMEOUT = 300.0
_NOT_FOUND_RE = re.compile(r'"/[^"\n]*": not found')
_DOCKERFILE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_PROBE_PATH_RE = re.compile(r"[A-Za-z0-9._/-]+")
_CONTEXT_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")            # the name of an additional context: it is written into the probe Dockerfile


class _Probe(NamedTuple):
    service: str
    label: str                  # "build context" or "build additional context NAME"
    directory: str              # the context folder (real path)
    dockerfile: Optional[str]   # the Dockerfile of the main context (a path in the project); None for an additional context or an inline one
    inline: bool
    named: Optional[str]        # the name of an additional context, or None for the main one
    held: Tuple[str, ...]       # the state paths inside the context, relative to it


def _probes(config: Mapping[str, Any], root: Path) -> List[_Probe]:
    """Every build context and additional context of a service that holds the state folder (lexically or by its real path)."""
    base = os.path.realpath(str(root))
    found: List[_Probe] = []
    seen = set()
    for name, service in config["services"].items():
        build = service.get("build")
        spec = {"context": build} if isinstance(build, str) else build if isinstance(build, dict) else None
        if not spec:
            continue
        context = str(spec.get("context") or ".")
        pairs: List[Tuple[Optional[str], str]] = []
        if not REMOTE_CONTEXT_RE.match(context) and "$" not in context:
            pairs.append((None, context))
        extra = spec.get("additional_contexts") or {}
        for item in ([str(i).split("=", 1) for i in extra] if isinstance(extra, list) else
                     [[str(k), str(v)] for k, v in extra.items()] if isinstance(extra, dict) else []):
            value = item[1] if len(item) > 1 else ""
            if value and not value.startswith("service:") and "://" not in value and not REMOTE_CONTEXT_RE.match(value) and "$" not in value:
                pairs.append((item[0], value))
        for named, value in pairs:
            directory = os.path.realpath(os.path.join(base, os.path.expanduser(value)))
            if not _under(directory, base):
                continue                                           # refused elsewhere (outside the project)
            held = tuple(os.path.relpath(state, directory).replace(os.sep, "/") for state in _state_paths(root)
                         if state != directory and _under(state, directory))
            if not held:
                continue
            dockerfile = None
            if named is None and not spec.get("dockerfile_inline"):
                dockerfile = os.path.join(directory, os.path.expanduser(str(spec.get("dockerfile") or "Dockerfile")))
            key = (directory, dockerfile, bool(spec.get("dockerfile_inline")) and named is None, named)
            if key in seen:
                continue
            seen.add(key)
            label = "build context" if named is None else "build additional context %s" % plain_text(named, 40)
            found.append(_Probe(name, label, directory, dockerfile, bool(spec.get("dockerfile_inline")) and named is None, named, held))
    return found


def _last_error(err: str) -> str:
    """The last `ERROR:` line of a build's output (BuildKit prints the cause last, after its progress), masked and cut; else the first line."""
    lines = [line.strip() for line in (err or "").splitlines() if "ERROR:" in line]
    return mask_text(lines[-1])[:300] if lines else _brief(err)


def _probe_build(root: Path, run_id: str, probe: _Probe, rel: str) -> Optional[str]:
    """Run one probe build for the state path `rel` of a context; None when the ignore file keeps it out of the image, else why not."""
    if _PROBE_PATH_RE.fullmatch(rel) is None:
        return "its path %s has characters the sandbox cannot probe: move it" % plain_text(rel, 60)
    if probe.named is not None and _CONTEXT_NAME_RE.fullmatch(probe.named) is None:
        return "the name of the additional context %s has characters the sandbox cannot probe: rename it" % plain_text(probe.named, 60)
    folder = tempfile.mkdtemp(prefix="deep-qa-probe-")               # mode 0700, outside the project; removed below whatever happens
    try:
        if probe.named is None:
            copy = 'COPY ["%s", "/probe/"]\n' % rel
            context = probe.directory
            name = os.path.basename(probe.dockerfile) if probe.dockerfile and _DOCKERFILE_NAME_RE.fullmatch(os.path.basename(probe.dockerfile)) else "Dockerfile"
        else:
            copy = 'COPY --from=%s ["%s", "/probe/"]\n' % (probe.named, rel)
            context = os.path.join(folder, "empty")
            os.mkdir(context)
            name = "Dockerfile"
        text = "FROM scratch\n" + copy
        # `--builder default`: the engine's own builder, whatever `BUILDX_BUILDER` or a context names (a remote builder would receive the state folder).
        # `--output type=cacheonly`: the build runs and exports nothing, so no copy of the state is ever written (an interrupted probe leaves none).
        argv = ["docker", "buildx", "build", "--builder", "default", "--no-cache", "--progress=plain", "--label", "%s=%s" % (LABEL, run_id)]
        stdin = None
        if probe.inline:
            argv += ["-f", "-"]                                     # an inline Dockerfile has no name: BuildKit reads `<context>/.dockerignore` only
            stdin = text
        else:
            with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
                handle.write(text)
            argv += ["-f", os.path.join(folder, name)]
            specific = probe.dockerfile + ".dockerignore" if probe.dockerfile else None
            try:
                has_specific = bool(specific) and importkit.present(Path(specific))
            except importkit.Skip as exc:                           # a name that cannot be checked is not read as one that is not there: the probe is not built
                return "the ignore file %s %s" % (plain_text(os.path.relpath(specific, str(root)), 80), plain_text(str(exc), 120))
            if has_specific:                                         # the Dockerfile-specific ignore file wins: it sits beside the probe Dockerfile
                problem = read_problem(root, specific, "file", "ignore file")
                if problem:
                    return problem
                shutil.copyfile(specific, os.path.join(folder, name + ".dockerignore"))
        if probe.named is not None:
            argv += ["--build-context", "%s=%s" % (probe.named, probe.directory)]
        argv += ["--output", "type=cacheonly", context]
        kwargs = {"cwd": str(root), "timeout": PROBE_TIMEOUT, "env": _compose_env()}              # the allow-listed environment Compose gets: no `BUILDX_*`
        if stdin is not None:
            kwargs["input"] = stdin
        code, _out, err = RUNNER(argv, **kwargs)
        if code == 0:
            return "a real build would copy it into the image"
        if _NOT_FOUND_RE.search(err or ""):
            return None
        return "the probe build failed, so nothing is known about it (%s)" % (_last_error(err) or "exit %d" % code)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _ignore_problems(config: Mapping[str, Any], root: Path, run_id: str) -> List[str]:
    """Why a build context that holds the guard's state folder may not be built (each is a probe build, see above). The line to add is the
    folder's path in the context plus a slash (`.deep-qa/`), as the last line of the ignore file BuildKit reads for that build:
    `<Dockerfile>.dockerignore` next to the Dockerfile when it exists, else `<context>/.dockerignore`."""
    problems: List[str] = []
    base = os.path.realpath(str(root))
    for probe in _probes(config, root):
        lines: List[str] = []
        failures: List[str] = []
        for rel in probe.held:
            why = _probe_build(root, run_id, probe, rel)
            if why is None:
                continue
            if why.startswith("a real build"):
                lines.append("`%s/`" % rel)
            else:
                failures.append("%s: %s" % (plain_text(rel, 60), why))
        shown = _shown(root, probe.directory)
        if failures:
            problems.append("service %s: the %s %s holds the guard's state folder, and it cannot be checked that the ignore file keeps it out of the "
                            "image: %s" % (probe.service, probe.label, shown, "; ".join(failures)))
        if lines:
            specific = probe.dockerfile + ".dockerignore" if probe.dockerfile else None
            try:
                chosen = specific if specific and importkit.present(Path(specific)) else os.path.join(probe.directory, ".dockerignore")
                exists = importkit.present(Path(chosen))
            except importkit.Skip as exc:
                problems.append("service %s: a real build of the %s %s would copy the guard's state folder into the image, and its ignore file %s: nothing can be said about where the line goes"
                                % (probe.service, probe.label, shown, plain_text(str(exc), 120)))
                continue
            problems.append("service %s: a real build of the %s %s would copy the guard's state folder into the image: %s the line%s %s as the last line "
                            "of %s%s (if a probe still finds it afterwards, a `!` line brings its files back: put `%s/**` after it, or narrow that line)" % (
                                probe.service, probe.label, shown, "add" if exists else "create it and add", "" if len(lines) == 1 else "s",
                                " and ".join(lines), _shown(root, chosen), "" if exists else " (there is no ignore file)", probe.held[0]))
    return problems


# The service keys of the Compose Specification (compose-spec/compose-spec, `05-services.md`, "Attributes") that the sandbox
# accepts. Keys with a check of their own below (`volumes`, `network_mode`, `pid`, `ipc`, `cgroup`, `security_opt`, `cap_add`,
# `devices`, `device_cgroup_rules`, `userns_mode`, `uts`, `privileged`, `volumes_from`, `build`, `env_file`, `deploy`, `logging`)
# are in the list so that check runs. Every other key is refused by name, `use_api_socket` (the Docker API socket) first among
# them; so are `provider` (a host plugin), `links` and `external_links` (containers outside the project), `gpus`, `runtime`,
# `group_add`, `cgroup_parent`, `sysctls`, `storage_opt`, `extends`, `develop`, `models` and the lifecycle hooks. A key that
# starts with `x-` is a specification extension field and is ignored by Compose.
SERVICE_KEYS = frozenset((
    "annotations", "attach", "blkio_config", "build", "cap_add", "cap_drop", "cgroup", "command", "configs", "container_name",
    "cpu_count", "cpu_percent", "cpu_period", "cpu_quota", "cpu_rt_period", "cpu_rt_runtime", "cpu_shares", "cpus", "cpuset",
    "depends_on", "deploy", "device_cgroup_rules", "devices", "dns", "dns_opt", "dns_search", "domainname", "entrypoint",
    "env_file", "environment", "expose", "extra_hosts", "healthcheck", "hostname", "image", "init", "ipc", "label_file",
    "labels", "logging", "mac_address", "mem_limit", "mem_reservation", "mem_swappiness", "memswap_limit", "network_mode",
    "networks", "oom_kill_disable", "oom_score_adj", "pid", "pids_limit", "platform", "ports", "privileged", "profiles",
    "pull_policy", "read_only", "restart", "scale", "secrets", "security_opt", "shm_size", "stdin_open", "stop_grace_period",
    "stop_signal", "tmpfs", "tty", "ulimits", "user", "userns_mode", "uts", "volumes", "volumes_from", "working_dir"))
# the `build` attributes accepted (Compose Specification `build.md`); `network`, `ssh`, `privileged` and `entitlements` are
# accepted only when empty or false, and `cache_from`, `cache_to`, `provenance` and `sbom` (registries) are not accepted at all
BUILD_KEYS = frozenset((
    "context", "dockerfile", "dockerfile_inline", "args", "labels", "target", "tags", "platforms", "no_cache", "pull",
    "shm_size", "extra_hosts", "ulimits", "isolation", "additional_contexts", "secrets", "network", "ssh", "privileged",
    "entitlements"))
TOP_KEYS = frozenset(("services", "networks", "volumes", "secrets", "configs", "name"))
NO_NEW_PRIVILEGES = frozenset(("no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"))
LOCAL_LOGGING = frozenset(("json-file", "local", "none"))


def _bind_option(value: Any) -> bool:
    """Whether a mount option string (`o`, comma separated) asks for a bind mount: `bind`, `rbind` or one with a value."""
    names = [part.strip().split("=", 1)[0].lower() for part in str(value or "").split(",")]
    return any(name in ("bind", "rbind") for name in names)


def _env_file_paths(value: Any) -> List[str]:
    entries = value if isinstance(value, list) else [value]
    return [str(e.get("path") if isinstance(e, dict) else e) for e in entries if e]


def _build_problems(build: Any, root: Path, services: Mapping[str, Any], secrets: Mapping[str, Any]) -> List[str]:
    """Why a service's `build` may not run: a context, a `dockerfile` or an additional context outside the project (or a remote
    one), `network`, `ssh`, `privileged` or `entitlements` set, a key outside `BUILD_KEYS`, a build secret that is not a
    file inside the project."""
    spec = {"context": build} if isinstance(build, str) else build
    if not isinstance(spec, dict):
        return ["has a build the sandbox cannot read"]
    why = ["build key %s is not allowed" % plain_text(key, 40) for key in spec if key not in BUILD_KEYS]
    context = str(spec.get("context") or ".")
    if REMOTE_CONTEXT_RE.match(context):
        why.append("build context %s is not inside the project" % plain_text(context, 80))
    else:
        problem = read_problem(root, context, "dir", "build context")
        if problem:
            why.append(problem)
        elif _inside_state(root, context):
            why.append("build context %s is inside the guard's state folder (%s): build from a folder outside it" % (_shown(root, context), STATE_NAME))
    dockerfile = str(spec.get("dockerfile") or "")
    if dockerfile and not REMOTE_CONTEXT_RE.match(context):
        problem = read_problem(root, os.path.join(os.path.expanduser(context), dockerfile), "file", "build dockerfile")
        if problem:
            why.append(problem)
        elif _inside_state(root, os.path.join(os.path.expanduser(context), dockerfile)):
            why.append("build dockerfile %s is inside the guard's state folder (%s): keep the Dockerfile outside it" % (
                _shown(root, os.path.join(os.path.expanduser(context), dockerfile)), STATE_NAME))
    extra = spec.get("additional_contexts") or {}
    pairs = [str(item).split("=", 1) for item in extra] if isinstance(extra, list) else \
        [[str(k), str(v)] for k, v in extra.items()] if isinstance(extra, dict) else [["?", "?"]]
    for pair in pairs:
        value = pair[1] if len(pair) > 1 else ""
        if value.startswith("service:") and value[len("service:"):] in services:
            continue
        if REMOTE_CONTEXT_RE.match(value) or "://" in value or not value or value.startswith("service:") \
                or outside_project(root, value):
            why.append("build additional context %s is not inside the project" % plain_text(pair[0], 40))
            continue
        if _inside_state(root, value):
            why.append("build additional context %s (%s) is inside the guard's state folder (%s): use a folder outside it" % (
                plain_text(pair[0], 40), _shown(root, value), STATE_NAME))
            continue
    for key in ("network", "ssh", "entitlements"):
        if _set(spec.get(key)):
            why.append("build sets %s" % key)
    if spec.get("privileged") in (True, "true"):
        why.append("build is privileged")
    for item in spec.get("secrets") or []:
        source = str(item.get("source") if isinstance(item, dict) else item)
        entry = secrets.get(source)
        path = str(entry.get("file") or "") if isinstance(entry, dict) else ""
        if not path or read_problem(root, path, "file", "build secret"):
            why.append("build secret %s is not a regular file inside the project" % plain_text(source, 40))
    return why


def _owned_network(name: str) -> Optional[str]:
    """The suffix of `provision.NETWORK_SUFFIXES` that a network key or `name:` is (`qa_scan`, `publish`, `egress_in`, `egress_out`, `mobsf`, `probe`, `tg_in`, `tg_out`: the suffix itself or a name
    that ends in `_<suffix>`, in either case), else None. Compose derives `<project>_<key>` from a key, so a key `tg_out` is the relay's `qa-<run>_tg_out`: only the plugin may define these."""
    return provision.owned_network_suffix(name)


NO_PRIVILEGE_HINT = ("(the sandbox adds no capability and no device: give up --compose a Compose file of your own without it, in .deep-qa/env/, "
                     "or test that service outside the sandbox)")       # what a user can do about `privileged`, `cap_add` and `devices`


def _refusals(config: Mapping[str, Any], root: Path) -> List[str]:
    """Why the project's Compose configuration may not run in the sandbox; an allow-list over `compose config`.

    A service may carry only the keys of `SERVICE_KEYS` (and `x-` extension fields); any other key is refused by name,
    `use_api_socket` included. `build` only inside the project (`_build_problems`); an `env_file` inside the project; a
    `logging` driver that is local; no devices reserved under `deploy.resources`.

    A bind source must resolve inside the project root and never to `docker.sock`; no `cap_add`, `devices`,
    `device_cgroup_rules`, `userns_mode`, `uts`, `cgroup` other than `private`, `security_opt` other than `no-new-privileges` true, `privileged`;
    `pid` and `ipc` never `host` or `container:`; `network_mode` empty or `service:` of a service of this project;
    `volumes_from` only a service of this project. Top level: no external network, none named or driven `host`, `bridge`,
    `none`, `macvlan` or `ipvlan`; a volume carries `driver_opts` only for tmpfs and uses the
    local driver; a secret or config `file` lies inside the project.
    """
    problems = ["the configuration has the top-level key %s, which is not on the sandbox's allow-list (services, networks, "
                "volumes, secrets, configs, name, x-*)" % plain_text(key, 40)
                for key in config if key not in TOP_KEYS and not str(key).startswith("x-")]
    services = config["services"]
    top_secrets = config.get("secrets") if isinstance(config.get("secrets"), dict) else {}
    for name, service in services.items():
        why = ["has the key %s, which is not on the sandbox's allow-list of Compose service keys" % plain_text(key, 40)
               for key in service if key not in SERVICE_KEYS and not str(key).startswith("x-")]
        if service.get("build"):
            why.extend(_build_problems(service["build"], root, services, top_secrets))
        for path in _env_file_paths(service.get("env_file")) + _env_file_paths(service.get("label_file")):
            problem = read_problem(root, path, "file", "reads the file")
            if problem:
                why.append(problem)
            elif _inside_state(root, path):
                why.append("reads %s, which is inside the guard's state folder (%s): move the file out of it" % (_shown(root, path), STATE_NAME))
        if _range_ports(service) > MAX_EXPOSE_RANGE_PORTS:
            why.append("exposes port ranges of %d ports together: at most %d ports per service may come from ranges of `expose` (name the ports you test)" % (_range_ports(service), MAX_EXPOSE_RANGE_PORTS))
        logging = service.get("logging")
        if isinstance(logging, dict) and logging.get("driver") and logging["driver"] not in LOCAL_LOGGING:
            why.append("logs through the %s driver" % plain_text(logging["driver"], 40))
        resources = ((service.get("deploy") or {}).get("resources") or {}) if isinstance(service.get("deploy"), dict) else {}
        if isinstance(resources, dict) and any(isinstance(part, dict) and part.get("devices") for part in resources.values()):
            why.append("reserves devices in deploy.resources")
        for source in _bind_sources(service):
            if os.path.basename(source.rstrip("/")) == "docker.sock" or \
                    os.path.basename(os.path.realpath(os.path.join(str(root), os.path.expanduser(source)))) == "docker.sock":
                why.append("mounts the Docker socket")
            elif outside_project(root, source):
                why.append("bind-mounts %s, which is outside the project" % plain_text(source, 80))
            elif _inside_state(root, source):
                why.append("bind-mounts %s, which is the guard's state folder (%s) or inside it: bind a folder of your own (or the project root, which the sandbox "
                           "covers)" % (_shown(root, source), STATE_NAME))
        if service.get("privileged") in (True, "true"):
            why.append("is privileged " + NO_PRIVILEGE_HINT)
        for key in ("cap_add", "devices", "device_cgroup_rules", "userns_mode", "uts"):
            if _set(service.get(key)):
                why.append("sets %s%s" % (key, " " + NO_PRIVILEGE_HINT if key in ("cap_add", "devices") else ""))
        if _set(service.get("cgroup")) and service.get("cgroup") != "private":
            why.append("sets cgroup %s" % plain_text(service.get("cgroup"), 40))
        options = service.get("security_opt")
        if options and (not isinstance(options, list) or any(
                str(option).strip().lower() not in NO_NEW_PRIVILEGES for option in options)):
            why.append("sets security_opt other than no-new-privileges true")
        for key in ("pid", "ipc"):
            value = str(service.get(key) or "")
            if value == "host" or value.startswith("container:"):
                why.append("shares the %s namespace of the host or another container" % key)
        mode = str(service.get("network_mode") or "")
        if mode and not (mode.startswith("service:") and mode[len("service:"):] in services):
            why.append("uses network mode %s" % plain_text(mode, 60))
        for entry in service.get("volumes_from") or []:
            parts = str(entry).split(":")
            target = parts[1] if parts[0] == "service" and len(parts) > 1 else parts[0]
            if parts[0] == "container" or target not in services:
                why.append("takes volumes from %s, which is not a service of this project" % plain_text(entry, 60))
        joined = service.get("networks")
        for member in (joined if isinstance(joined, (dict, list)) else []):
            if _owned_network(str(member)) is not None:
                why.append("joins the network %s, which only the sandbox may define" % _owned_network(str(member)))
        problems.extend("service %s %s" % (name, reason) for reason in why)
    for name, network in (config.get("networks") or {}).items():
        network = network if isinstance(network, dict) else {}
        called = str(network.get("name") or name).lower()
        owned = _owned_network(name) or _owned_network(called)
        if owned is not None:
            problems.append("network %s is named like the sandbox's own %s network, which only the sandbox may define" % (plain_text(name, 60), owned))
        elif _set(network.get("external")):
            problems.append("network %s is external" % name)
        elif name.lower() in _HOST_NETWORKS or called in _HOST_NETWORKS:
            problems.append("network %s is a host-level network" % name)
        elif str(network.get("driver") or "") in ("host", "macvlan", "ipvlan"):
            problems.append("network %s uses the %s driver" % (name, network.get("driver")))
    for name, volume in (config.get("volumes") or {}).items():
        volume = volume if isinstance(volume, dict) else {}
        if str(volume.get("driver") or "local") != "local":
            problems.append("volume %s uses the %s driver" % (name, plain_text(volume.get("driver"), 40)))
        options = volume.get("driver_opts")
        if options and not (isinstance(options, dict) and options.get("type") == "tmpfs"
                            and str(options.get("device") or "tmpfs") == "tmpfs"):
            # a local volume with a bind, nfs or device option reaches the host (a relative `device` is resolved by the engine)
            problems.append("volume %s has driver_opts that are not tmpfs" % name)
        elif isinstance(options, dict) and _bind_option(options.get("o")):
            problems.append("volume %s has a bind option, which makes a tmpfs volume a mount of a host path" % name)
    for kind in ("secrets", "configs"):
        for name, item in (config.get(kind) or {}).items():
            path = str(item.get("file") or "") if isinstance(item, dict) else ""
            problem = read_problem(root, path, "file", "%s %s reads" % (kind[:-1], name)) if path else None
            if problem:
                problems.append(problem)
            elif path and _inside_state(root, path):
                users = [svc for svc, entry in services.items() if any(
                    (ref.get("source") if isinstance(ref, dict) else ref) == name for ref in entry.get(kind) or [])]
                problems.extend("service %s uses the %s %s, whose file %s is inside the guard's state folder (%s): move the file out of it" % (
                    svc, kind[:-1], name, _shown(root, path), STATE_NAME) for svc in users)
                if not users:
                    problems.append("%s %s reads %s, a file inside the guard's state folder (%s): move the file out of it" % (
                        kind[:-1], name, _shown(root, path), STATE_NAME))
            if isinstance(item, dict) and item.get("environment"):          # a variable of the host's own environment
                problems.append("%s %s is read from an environment variable of the host" % (kind[:-1], name))
    problems.extend("volume %s has a name the sandbox keeps for its covers of the guard's state folder (%s...): rename it" % (name, COVER_PREFIX)
                    for name in (config.get("volumes") or {}) if str(name).startswith(COVER_PREFIX))
    problems.extend(_mask_conflicts(config, root))
    return problems


MAX_EXPOSE_RANGE_PORTS = 16        # the ports that the ranges of one service's `expose` may add together: a range is a convenience, not a way to open thousands of relays
_EXPOSE_RE = re.compile(r"(\d{1,5})(?:-(\d{1,5}))?(?:/([A-Za-z]+))?", re.ASCII)


def _expose_entries(service: Mapping[str, Any]) -> List[Tuple[int, int]]:
    """The `(first, last)` TCP port ranges of a service's `expose`: an integer, or a string `N`, `N/tcp`, `N-M` or `N-M/tcp`; `/udp` and `/sctp` are not TCP and an entry that does not read as a port
    range is left out (Compose validates the file itself). The image's own `EXPOSE` is not read: the configuration does not carry it."""
    found: List[Tuple[int, int]] = []
    for entry in service.get("expose") or []:
        if isinstance(entry, bool):
            continue
        if isinstance(entry, int):
            first, last, proto = entry, entry, "tcp"
        elif isinstance(entry, str):
            parsed = _EXPOSE_RE.fullmatch(entry.strip())
            if parsed is None:
                continue
            first, last, proto = int(parsed.group(1)), int(parsed.group(2) or parsed.group(1)), (parsed.group(3) or "tcp").lower()
        else:
            continue
        if proto == "tcp" and 1 <= first <= last <= 65535:
            found.append((first, last))
    return found


def _range_ports(service: Mapping[str, Any]) -> int:
    """How many ports the ranges (`N-M` with M above N) of `expose` add up to, counted without listing them."""
    return sum(last - first + 1 for first, last in _expose_entries(service) if last > first)


def _tcp_targets(service: Mapping[str, Any]) -> List[int]:
    """The TCP container ports the sandbox publishes for a service: every `ports` target and every `expose` port (a range expanded, at most `MAX_EXPOSE_RANGE_PORTS` of them: `_refusals` refuses more)."""
    found = set()
    for port in service.get("ports") or []:
        if isinstance(port, dict) and isinstance(port.get("target"), int) and port.get("protocol", "tcp") == "tcp":
            found.add(port["target"])
    if _range_ports(service) <= MAX_EXPOSE_RANGE_PORTS:
        for first, last in _expose_entries(service):
            found.update(range(first, last + 1))
    return sorted(found)


def _key(name: str) -> str:
    plain = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", name) is not None and name.lower() not in _YAML_WORDS
    return name if plain else json.dumps(name)


def _cover_volume(run_id: str, service: str, path: str) -> str:
    """The key of the named volume that covers the state folder at `path` in `service` (one per service and path)."""
    return COVER_PREFIX + hashlib.sha256(("%s\0%s\0%s" % (run_id, service, path)).encode()).hexdigest()[:12]


def _override_text(run_id: str, config: Mapping[str, Any], pinned: Optional[Mapping[str, Mapping[str, int]]] = None, *, root: Path) -> str:
    """The Compose override: no port binding at all, no fixed container names, every network of the project internal (with the
    gateway-isolation options), the internal scan network, a run label, no `SYS_ADMIN` (a container cannot unmount a cover), and an empty cover
    over the guard's state folder wherever a bind mount would show it. `root` is required: without it the covers cannot be found, and an override
    that leaves the state visible is never written. A publisher opens the ports (`publish.py`), so `pinned` is unused.

    `internal: true` is written for every network a service joins, the implicit `default` included, and for every network the project
    declares; an option the project set on a network stays, and the override only adds."""
    lines = ["# Written by deep-qa sandbox.py for run %s. Merged over the project's own Compose files." % run_id,
             "services:"]
    masks = {name: _own_masks(root, service) for name, service in config["services"].items()}
    shared = {other for service in config["services"].values() for other in _volumes_from(service, config["services"])}
    covers: List[str] = []
    joined_names: List[str] = []
    for name, service in config["services"].items():
        lines.append("  %s:" % _key(name))
        lines.append("    container_name: !reset null")
        lines.append("    labels:")
        lines.append("      %s: %s" % (LABEL, json.dumps(run_id)))
        lines += ["    cap_drop:", "      - SYS_ADMIN"]            # added to the project's own list: without it a container could unmount the cover
        if "ports" in service:
            lines.append("    ports: !override []")      # the project's own bindings never survive: the publisher opens the loopback ports
        if masks.get(name):
            # a bind mount that shows the project shows the guard's state folder: an empty memory folder is laid over it, inside this container.
            # Docker cannot hand a tmpfs mount to a container that takes this one's volumes (`volumes_from`: "no such volume"), so the cover of
            # a service that others take volumes from is an empty named volume (no copy-up from the image), one per path, that carries the run
            # label, which they take over with the rest; `down -v` removes it, and so does a clean-up by label.
            lines.append("    volumes:")
            for path in masks[name]:
                if name in shared:
                    key = _cover_volume(run_id, name, path)
                    covers.append(key)
                    lines += ["      - type: volume", "        source: %s" % key, "        target: %s" % json.dumps(path), "        volume:", "          nocopy: true"]
                else:
                    lines += ["      - type: tmpfs", "        target: %s" % json.dumps(path), "        tmpfs:", "          size: %d" % MASK_BYTES]
        if not service.get("network_mode"):
            joined = service.get("networks")
            names = [str(n) for n in joined] if isinstance(joined, (dict, list)) and joined else ["default"]
            lines.append("    networks:")
            for network in names:
                if _NAME_RE.fullmatch(network) is None:
                    raise Exit(5, "a network name is not supported: %s" % plain_text(network, 60))
                lines.append("      %s: {}" % _key(network))
                joined_names.append(network)
            lines.append("      %s: {}" % SCAN_NETWORK)
    declared = [str(n) for n in (config.get("networks") or {})]
    for network in declared:
        if _NAME_RE.fullmatch(network) is None:
            raise Exit(5, "a network name is not supported: %s" % plain_text(network, 60))
    # An internal network has no route out, but the host still holds an address on its bridge: with `isolated` gateway
    # modes the bridge has none, so a container on it cannot reach the host's own services either.
    lines.append("networks:")
    for network in list(dict.fromkeys(joined_names + declared)) + [SCAN_NETWORK]:
        # the run label on every network, so a cleanup by label covers an explicit `name:` too and `publish.network_problem` can tell a network
        # of this run from one that Compose adopted from another project (it keeps the labels of the project that made it)
        lines += ["  %s:" % _key(network), "    internal: true", "    labels:", "      %s: %s" % (LABEL, json.dumps(run_id)), "    driver_opts:"]
        for key, value in provision.GATEWAY_ISOLATION.items():
            lines.append("      %s: %s" % (_key(key), value))
    if covers:
        lines.append("volumes:")
        for key in covers:
            lines += ["  %s:" % key, "    labels:", "      %s: %s" % (LABEL, json.dumps(run_id))]
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------- the forwarder and clean-up

def _start_forwarder(root: Path, run_id: str, ports: Mapping[str, Mapping[str, int]]) -> Optional[str]:
    maps = ["%s:%d=%s:%d" % (LOOPBACK, host_port, service, int(target))
            for service, by_target in ports.items() for target, host_port in by_target.items()]
    if not maps:
        return None
    lock = provision.load_lock()
    folder = _sandbox_dir(root, run_id) / "fwd"
    folder.mkdir(mode=0o755, exist_ok=True)
    script = folder / "forwarder.py"
    shutil.copyfile(str(Path(__file__).resolve().with_name("forwarder.py")), str(script))
    os.chmod(str(script), 0o644)
    args = ["-B", "/fwd/forwarder.py"]
    for spec in maps:
        args += ["--map", spec]
    argv = provision.docker_argv(FORWARDER_TOOL, args, lock=lock, network=_scan_network(run_id),
                                 mounts=[Mount(folder.resolve(), "/fwd", "ro")], entrypoint="python3",
                                 labels={LABEL: run_id}, name=forwarder_name(run_id), detach=True)
    code, _out, err = _run(root, argv, 120.0)
    if code != 0:
        raise Exit(4, "cannot start the forwarder: %s" % _brief(err))
    return forwarder_name(run_id)


def _remove_forwarder(root: Path, run_id: str) -> None:
    """Remove this run's forwarder container, and only after its label says it is this run's."""
    name = forwarder_name(run_id)
    code, out, _err = _run(root, ["docker", "inspect", name], 60.0)
    if code != 0:
        return
    try:
        labels = json.loads(out)[0]["Config"]["Labels"] or {}
    except (ValueError, LookupError, TypeError):
        _warn("cannot read the labels of %s; it is left in place" % name)
        return
    if not isinstance(labels, dict) or labels.get(LABEL) != run_id:
        _warn("%s does not carry this run's label; it is left in place" % name)
        return
    code, _out, err = _run(root, ["docker", "rm", "-f", name], 60.0)
    if code != 0:
        _warn("cannot remove %s: %s" % (name, _brief(err)))


_COMPOSE_LABEL = "com.docker.compose.project="
ONEOFF_LABEL = "com.docker.compose.oneoff"          # `True` on a container that `docker compose run` made: it never counts toward a service's containers
_CONTAINER_ID_RE = re.compile(r"[0-9a-f]{12,64}", re.ASCII)


_TOOL_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}", re.ASCII)
TOOL_LABEL = provision.TOOL_LABEL        # `deep-qa.tool`: the tool that started a labelled container (a wrapper stops its own by it)


def _remove_relay(root: Path, run_id: str) -> None:
    """Remove this run's Telegram relay (`tg_relay.py`), stopped cleanly first so that it closes its logs, and only after its label says it is this run's."""
    name = provision.tgrelay_name(run_id)
    code, out, _err = _run(root, ["docker", "inspect", name], 60.0)
    if code != 0:
        return
    try:
        labels = json.loads(out)[0]["Config"]["Labels"] or {}
    except (ValueError, LookupError, TypeError):
        _warn("cannot read the labels of %s; it is left in place" % name)
        return
    if not isinstance(labels, dict) or labels.get(LABEL) != run_id:
        _warn("%s does not carry this run's label; it is left in place" % name)
        return
    _run(root, ["docker", "stop", "--time", "5", name], 40.0)
    code, _out, err = _run(root, ["docker", "rm", "-f", name], 60.0)
    if code != 0:
        _warn("cannot remove %s: %s" % (name, _brief(err)))


def _detach_relay(root: Path, run_id: str) -> None:
    """Take the run's Telegram relay off the networks `compose down` removes (the way `publish.detach` does for the publisher): a network with the relay on it cannot go. The relay keeps its own
    `tg_in` and `tg_out`; `tg_relay.py attach` joins it to the new networks after the reset."""
    name = provision.tgrelay_name(run_id)
    code, out, _err = _run(root, ["docker", "inspect", name], 60.0)
    if code != 0:
        return
    try:
        described = json.loads(out)[0]
        labels = described["Config"]["Labels"] or {}
    except (ValueError, LookupError, TypeError):
        raise Exit(4, "cannot read the labels of %s" % name)
    if not isinstance(labels, dict) or labels.get(LABEL) != run_id:
        return
    settings = described.get("NetworkSettings") if isinstance(described.get("NetworkSettings"), dict) else {}
    joined = settings.get("Networks") if isinstance(settings.get("Networks"), dict) else {}
    own = {provision.tg_network_name(run_id, "in"), provision.tg_network_name(run_id, "out")}
    for network in joined:
        if network in own:
            continue
        code, _out, err = _run(root, provision.disconnect_argv(str(network), name), 60.0)
        if code != 0:
            raise Exit(4, "cannot take %s off the network %s: %s" % (name, plain_text(str(network), 80), _brief(err)))


def _tool_filter(tool: Optional[str]) -> List[str]:
    if tool is None:
        return []
    if not isinstance(tool, str) or _TOOL_RE.fullmatch(tool) is None:
        raise ValueError("a tool label is lower-case letters, digits and '-'")
    return ["--filter", "label=%s=%s" % (TOOL_LABEL, tool)]


def tool_containers(root: Path, run_id: Optional[str] = None, runner: Any = None, tool: Optional[str] = None) -> List[dict]:
    """The `docker ps` rows of the tool containers that carry the run label: the scanner and fuzzer containers that
    `api_cmd.py`, `zap_cmd.py` and `static_scan.py` start (`provision.docker_argv` with `labels={LABEL: run}`). The Compose
    services (`compose down` removes those), the forwarder and the publishers (named, removed on their own) are not among them. With `run_id` only
    that run's rows; with `tool` only the containers that also carry `deep-qa.tool=<tool>` (a wrapper that stops its own
    container at a timeout asks for that tool alone). The label values are checked on every row, whatever the filter returned."""
    ask = runner if runner is not None else RUNNER
    label = LABEL if run_id is None else "%s=%s" % (LABEL, run_id)
    extra = _tool_filter(tool)
    code, out, _err = ask(["docker", "ps", "-a", "--filter", "label=" + label, *extra, "--format", "{{json .}}"],
                          cwd=str(root), timeout=60.0)
    rows = []
    for row in _json_rows(out) if code == 0 else []:
        labels = str(row.get("Labels") or "").split(",")
        marked = [item.split("=", 1)[1] for item in labels if item.startswith(LABEL + "=")]
        if not marked or (run_id is not None and marked[0] != run_id):
            continue
        if tool is not None and (TOOL_LABEL + "=" + tool) not in labels:
            continue
        name = str(row.get("Names") or "")
        if (any(item.startswith(_COMPOSE_LABEL) for item in labels) or name.endswith("-fwd") or provision._PUB_NAME_RE.fullmatch(name)
                or provision._TGRELAY_NAME_RE.fullmatch(name) or provision._TGUSER_NAME_RE.fullmatch(name)):           # the Telegram relay is `tg_relay.py`'s and the test user's driver `tg_accounts.py`'s: a scanner's clean-up never takes either
            continue
        rows.append(dict(row, _run=marked[0]))
    return rows


def remove_tool_containers(root: Path, run_id: str, runner: Any = None, tool: Optional[str] = None) -> int:
    """Remove this run's tool containers (see `tool_containers`); the number removed. An id that is not hex is skipped."""
    ask = runner if runner is not None else RUNNER
    removed = 0
    for row in tool_containers(root, run_id, ask, tool):
        ident = str(row.get("ID") or "")
        if _CONTAINER_ID_RE.fullmatch(ident) is None:
            continue
        code, _out, err = ask(["docker", "rm", "-f", ident], cwd=str(root), timeout=60.0)
        if code != 0:
            _warn("cannot remove the tool container %s: %s" % (ident, _brief(err)))
        else:
            removed += 1
    return removed


def published_ports(root: Path, run_id: str) -> Optional[frozenset]:
    """The host ports the run's running sandbox publishes (every service port of `env.json`), or None when the run has no
    sandbox or it is stopped. SandboxError (code 5) when `env.json` is damaged. A scanner that is told to reach a loopback
    port checks it against this set: only the sandbox's own ports are reachable through its forwarder."""
    try:
        env = load_env(root, run_id)
    except SandboxError as exc:
        if exc.code == 5:
            raise
        return None
    if env.get("stopped_at"):
        return None
    found = set()
    for ports in env["services"].values():
        if not isinstance(ports, dict):
            raise SandboxError("env.json: the ports of a service are not a mapping", 5)
        for host in ports.values():
            if isinstance(host, bool) or not isinstance(host, int) or not 0 < host < 65536:
                raise SandboxError("env.json: a published port is not a port number", 5)
            found.add(host)
    return frozenset(found)


def run_networks(root: Path, run_id: Optional[str] = None, runner: Any = None) -> List[dict]:
    """The `docker network ls` rows that carry the run label (every run's with no `run_id`): the egress networks, the publish network, a
    probe network that a killed `sandbox up` left and the project's own networks, which the override labels (an explicit `name:` included;
    `compose down` removes them first). The label value must be a run id, and is checked on every row."""
    ask = runner if runner is not None else RUNNER
    label = LABEL if run_id is None else "%s=%s" % (LABEL, run_id)
    code, out, _err = ask(["docker", "network", "ls", "--filter", "label=" + label, "--format", "{{json .}}"],
                          cwd=str(root), timeout=60.0)
    rows = []
    for row in _json_rows(out) if code == 0 else []:
        marked = [item.split("=", 1)[1] for item in str(row.get("Labels") or "").split(",") if item.startswith(LABEL + "=")]
        name = str(row.get("Name") or "")
        if not marked or paths.RUN_ID_RE.fullmatch(marked[0]) is None or not name or (run_id is not None and marked[0] != run_id):
            continue
        rows.append(dict(row, _run=marked[0]))
    return rows


def remove_run_networks(root: Path, run_id: str, runner: Any = None) -> int:
    """Remove every network that carries this run's label; the number removed. A network that cannot go is reported."""
    ask = runner if runner is not None else RUNNER
    removed = 0
    for row in run_networks(root, run_id, ask):
        code, _out, err = ask(["docker", "network", "rm", str(row["Name"])], cwd=str(root), timeout=60.0)
        if code != 0:
            _warn("cannot remove the network %s: %s" % (row["Name"], _brief(err)))
        else:
            removed += 1
    return removed


def remove_run_volumes(root: Path, run_id: str, runner: Any = None) -> int:
    """Remove every volume that carries this run's label (the covers of the guard's state folder; `compose down -v` takes them first); the
    number removed. A volume that cannot go is reported."""
    ask = runner if runner is not None else RUNNER
    code, out, _err = ask(["docker", "volume", "ls", "--filter", "label=%s=%s" % (LABEL, run_id), "--format", "{{.Name}}"], cwd=str(root), timeout=60.0)
    removed = 0
    for name in (out or "").split() if code == 0 else []:
        code, _out, err = ask(["docker", "volume", "rm", name], cwd=str(root), timeout=60.0)
        if code != 0:
            _warn("cannot remove the volume %s: %s" % (name, _brief(err)))
        else:
            removed += 1
    return removed


def _compose_down(root: Path, run_id: str) -> Tuple[int, str]:
    code, _out, err = _run(root, _compose(project_name(run_id), "down", "-v", "--remove-orphans"), 300.0)
    return code, err


def _remove_publish_network(root: Path, run_id: str) -> None:
    """Remove this run's publish network when it carries the run label (a failed `up` or `reset` leaves it; `down` takes every labelled network)."""
    name = publish.network_name(run_id)
    for row in run_networks(root, run_id):
        if row.get("Name") == name:
            code, _out, err = _run(root, ["docker", "network", "rm", name], 60.0)
            if code != 0:
                _warn("cannot remove the network %s: %s" % (name, _brief(err)))


def _remove_publishers(root: Path, run_id: str) -> int:
    """Remove every publisher of this run (each only after its label says it is this run's); the number removed."""
    try:
        return publish.stop_all(root, run_id, runner=RUNNER)
    except ValueError:
        return 0


def _teardown(root: Path, run_id: str) -> None:
    remove_tool_containers(root, run_id)
    _remove_forwarder(root, run_id)
    _remove_publishers(root, run_id)            # before `compose down`: an endpoint on a project network keeps it from being removed
    _compose_down(root, run_id)
    remove_run_volumes(root, run_id)
    _remove_publish_network(root, run_id)


def _note(root: Path, run_id: str, detail: Mapping[str, Any]) -> None:
    """The ledger note of a sandbox step, through `common.note` like every other note, on no surface (the sandbox serves every surface, and a note on `security` would count as one of its scans); a note
    the guard could not write is a warning."""
    try:
        common.note(root, run_id, dict(detail), surface=None)
    except common.LedgerNoteError:
        _warn("the ledger note could not be written")


# ---------------------------------------------------------------- up, reset, down

def _explicit_network_problems(root: Path, run_id: str, config: Mapping[str, Any]) -> List[str]:
    """Before `up`: why a network that the project names explicitly (a `name:` other than the one Compose derives, `<project>_<key>`, from the project's own name or the run's) may not be created: it exists already and is not this run's. Compose would
    adopt such a network (an idle network of another stack, a leftover of an earlier run) and `down` would remove it, and the sandbox never changes an object that a run did not create. A network that
    does not exist is fine (Compose makes it, with this run's labels); one that carries this run's label or Compose project label is this run's own (a retry after a failed `up`). Names only, no label values."""
    project = project_name(run_id)
    problems: List[str] = []
    for key, network in (config.get("networks") or {}).items():
        network = network if isinstance(network, dict) else {}
        called = str(network.get("name") or "")
        derived = {"%s_%s" % (project, key), "%s_%s" % (config.get("name"), key)}         # `config` was read without the run's project name: its own `name` derives the network names
        if _owned_network(called) is not None or _owned_network(str(key)) is not None:      # whatever its labels say: the relay's, the egress proxy's and the other routes of the run are never the project's own
            problems.append("the network %s that the project names is one of the sandbox's own (%s): the sandbox does not adopt it" % (plain_text(called or key, 80), _owned_network(called) or _owned_network(str(key))))
            continue
        if not called or called in derived or _set(network.get("external")):
            continue                                                  # a derived name (or an external one, refused elsewhere)
        if called.startswith("-"):
            problems.append("network %s has a name that starts with a dash" % plain_text(key, 40))
            continue
        code, out, _err = _run(root, ["docker", "network", "inspect", "--", called], 60.0)
        if code != 0:
            continue                                                  # it does not exist (or cannot be asked about: `up` will say)
        try:
            described = json.loads(out)[0]
        except (ValueError, LookupError, TypeError):
            described = None
        labels = described.get("Labels") if isinstance(described, dict) else None
        labels = labels if isinstance(labels, dict) else {}
        if labels.get(publish.LABEL) != run_id and labels.get(publish.COMPOSE_PROJECT_LABEL) != project:
            problems.append("the network %s that the project names explicitly exists already and is not this run's: the sandbox does not adopt or remove a network it did not create "
                            "(rename the network in the Compose file, or remove the explicit name)" % plain_text(called, 80))
    return problems


def parse_pins(given: Sequence[str]) -> Dict[str, Dict[str, int]]:
    """`{service: {target: host port}}` of the `--pin SERVICE:TARGET=HOSTPORT` values: at most `MAX_PINS`, a host port from 1024 to 65535, a mapping and a host port each once. Exit 2 otherwise."""
    if len(given) > MAX_PINS:
        raise Exit(2, "--pin is given at most %d times" % MAX_PINS)
    pins: Dict[str, Dict[str, int]] = {}
    ports = set()
    for item in given:
        found = _PIN_RE.fullmatch(item)
        if found is None:
            raise Exit(2, "--pin is SERVICE:TARGET=HOSTPORT (a Compose service, the container port, a host port from 1024 to 65535): %s" % plain_text(item, 60))
        service, target, host = found.group(1), int(found.group(2)), int(found.group(3))
        if not 1 <= target <= 65535 or not 1024 <= host <= 65535:
            raise Exit(2, "--pin %s:%d=%d: the container port is 1 to 65535 and the host port 1024 to 65535" % (plain_text(service, 60), target, host))
        if str(target) in pins.get(service, {}):
            raise Exit(2, "--pin names %s:%d twice" % (plain_text(service, 60), target))
        if host in ports:
            raise Exit(2, "--pin gives the host port %d twice" % host)
        ports.add(host)
        pins.setdefault(service, {})[str(target)] = host
    return pins


def _check_pins(pins: Mapping[str, Mapping[str, int]], targets: Mapping[str, Sequence[int]]) -> None:
    """Exit 2 when a pin names a service port that the sandbox does not publish (the TCP ports of the merged configuration)."""
    for service, by_target in pins.items():
        for target in by_target:
            if int(target) not in targets.get(service, ()):
                raise Exit(2, "--pin %s:%s names a port that the sandbox does not publish (it publishes TCP ports the Compose file gives as `ports` or `expose`)" % (plain_text(service, 60), target))


def _exit_code(row: Mapping[str, Any]) -> Optional[int]:
    value = row.get("ExitCode")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return int(value) if isinstance(value, str) and value.strip().isdigit() else None


def _ps_rows(root: Path, run_id: str) -> Optional[List[dict]]:
    """The rows of `docker compose -p P ps -a --format json` (project-label based: no Compose file is named), or None when it cannot be read."""
    code, out, _err = _run(root, _compose(project_name(run_id), "ps", "-a", "--format", "json"), 60.0)
    return _json_rows(out) if code == 0 else None


def _failed_services(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Up to `FAILED_SERVICES` rows of services that exited with a non-zero code, are unhealthy or keep restarting (one row per service)."""
    found: List[Mapping[str, Any]] = []
    for row in rows:
        state, code, service = str(row.get("State") or "").lower(), _exit_code(row), str(row.get("Service") or "")
        if _NAME_RE.fullmatch(service) is None or any(str(seen.get("Service")) == service for seen in found):
            continue
        if (state == "exited" and code not in (None, 0)) or str(row.get("Health") or "").lower() == "unhealthy" or state == "restarting":
            found.append(row)
    return found[:FAILED_SERVICES]


def _last_health_output(root: Path, row: Mapping[str, Any]) -> str:
    """The output of the last health check of a container (`docker inspect --format '{{json .State.Health}}'`, last entry only), or an empty string."""
    ident = str(row.get("ID") or "")
    if _CONTAINER_ID_RE.fullmatch(ident) is None:
        return ""
    code, out, _err = _run(root, ["docker", "inspect", "--format", "{{json .State.Health}}", ident], 60.0)
    if code != 0:
        return ""
    try:
        entries = (json.loads(out) or {}).get("Log")
    except (ValueError, AttributeError, RecursionError):
        return ""
    last = entries[-1] if isinstance(entries, list) and entries and isinstance(entries[-1], dict) else {}
    return str(last.get("Output") or "")


def _write_private_text(path: Path, text: str) -> None:
    """`text` in `path`, replacing it, mode 0600 (written beside it and renamed, never through a link)."""
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(str(temporary), 0o600)
    os.replace(str(temporary), str(path))


def _capture_failure(root: Path, run_id: str) -> List[str]:
    """What a failed `compose up` leaves to read, taken before the teardown removes it: for up to three services that exited non-zero, are unhealthy or restarting, the last 40 lines of their container log and the last
    health-check output. The text (masked by `_tail_lines`) is saved in `runs/<run>/sandbox/failed-up.log` (mode 0600, replaced each time); the stderr lines to print are returned. Every failure of this read is ignored: the error
    of `up` is the one that is raised."""
    try:
        rows = _ps_rows(root, run_id)
        chunks: List[str] = []
        for row in _failed_services(rows or []):
            service, code = str(row["Service"]), _exit_code(row)
            chunks.append("== %s (%s%s%s) ==" % (service, str(row.get("State") or "?"), "" if code is None else ", exit %d" % code, ", %s" % row["Health"] if row.get("Health") else ""))
            lcode, out, err = _run(root, _compose(project_name(run_id), "logs", "--no-color", "--no-log-prefix", "--tail", str(FAILED_LOG_LINES), service), 60.0)
            if lcode == 0:
                chunks.append(out + "\n" + err)
            health = _last_health_output(root, row)
            if health.strip():
                chunks.append("-- last health check --\n" + health)
        lines = _tail_lines("\n".join(chunks), n=3 * (FAILED_LOG_LINES + 12), width=500)
        if not lines:
            return []
        saved = _sandbox_dir(root, run_id) / "failed-up.log"
        try:
            _write_private_text(saved, "\n".join(lines) + "\n")
            where = ["sandbox: the whole text is in %s" % saved.relative_to(root).as_posix()]
        except OSError:
            where = []
        return ["sandbox: failed services:"] + ["  | " + line for line in lines[-FAILED_SHOWN:]] + where
    except Exception:                      # a diagnosis that cannot be read must not hide the failure it explains (`_why` and the exit code stay)
        return []


def _error_lines(err: str) -> List[str]:
    """The `sandbox: ...` lines for the error-looking lines of a failed `up` (the pattern of `_why`: error, failed, refused, denied, conflict; up to `BUILD_ERROR_LINES`, the last ones): a failed build prints its
    cause on lines before the last one. Nothing when there is one such line, which is the message already."""
    lines = [line for line in _relay(err or "").splitlines() if re.search(r"error|failed|refused|denied|conflict", line, re.IGNORECASE)]
    if len(lines) < 2:
        return []
    return _tail_block("error lines of the failed compose up", _tail_lines("\n".join(lines), n=BUILD_ERROR_LINES))


def _silent_one_shots(root: Path, run_id: str) -> None:
    """After a good `up`: warn, once per service, about a service that exited 0 and printed nothing. With the route cut, a one-shot (a migration, a seed job) can exit 0 doing nothing, and `up` would report success
    with an empty database. A read that fails prints nothing."""
    try:
        seen: List[str] = []
        for row in _ps_rows(root, run_id) or []:
            service = str(row.get("Service") or "")
            if str(row.get("State") or "").lower() != "exited" or _exit_code(row) != 0 or _NAME_RE.fullmatch(service) is None or service in seen:
                continue
            seen.append(service)
            code, out, err = _run(root, _compose(project_name(run_id), "logs", "--no-color", "--no-log-prefix", "--tail", "1", service), 60.0)
            if code == 0 and not out.strip() and not err.strip():
                _warn("service %s exited 0 and printed nothing: with no route out it may have done nothing (a migration, a seed job); check what it should have made, with seed --verify" % service)
    except Exception:                      # a warning that cannot be produced must not fail an `up` that worked
        return


def _bring_up(root: Path, run_id: str, files: Sequence[str],
              pinned: Optional[Mapping[str, Mapping[str, int]]] = None, pins: Optional[Mapping[str, Mapping[str, int]]] = None,
              build: bool = True) -> Tuple[Dict[str, Dict[str, int]], Optional[str], List[str]]:
    """Bring the project up; `(ports, forwarder, networks)`: the networks are the run's internal ones (the scan network first), the ones the publisher joins and `env.json` records. `build` (the default) adds `--build`: the
    services that have a `build:` section are built again through the layer cache, so a changed Dockerfile, inline file or source is never run from an old image; `build=False` (`--no-build`) keeps an existing image."""
    project = project_name(run_id)
    # before any `compose config`: Compose reads includes, `extends`, `.env` and links on its own, so each Compose file is read
    # by the pinned yq with full YAML semantics and every file it names goes through the path rule (`compose_read.walk`)
    problems = compose_read.walk(root, files, lock=provision.load_lock(), run_id=run_id)
    if problems:
        raise Exit(4, "refused: " + "; ".join(problems))
    config = _read_config(root, files)
    problems = _refusals(config, root)
    if problems:
        raise Exit(4, "refused: " + "; ".join(problems))
    problems = _explicit_network_problems(root, run_id, config)    # an explicit network name that already exists and is not this run's is never adopted (nor removed by `down`)
    if problems:
        raise Exit(4, "refused: " + "; ".join(problems))
    problems = _ignore_problems(config, root, run_id)             # probe builds: BuildKit says whether the state folder would be in an image
    if problems:
        raise Exit(4, "refused: " + "; ".join(problems))
    targets = {name: _tcp_targets(service) for name, service in config["services"].items()}
    if pins:
        _check_pins(pins, targets)              # before anything starts: a pin that names nothing is exit 2
    override = _sandbox_dir(root, run_id) / "compose.override.yml"
    override.write_text(_override_text(run_id, config, root=root), encoding="utf-8")
    try:
        code, _out, err = _run(root, _compose(project, "up", "-d", "--wait", "--wait-timeout", "300", *(["--build"] if build else []),
                                              files=list(files) + [str(override.resolve())]), UP_TIMEOUT)
        if code != 0:
            message = "docker compose up failed (exit %d): %s" % (code, _why(err))
            raise Exit(4, message, _error_lines(err) + _capture_failure(root, run_id))       # the failed services' logs are read before the teardown below removes them
        _check_scan_network(root, run_id)
        networks = _check_project_networks(root, run_id, config)
        _silent_one_shots(root, run_id)
        ports = _publish(root, run_id, targets, networks, pins)
        return ports, _start_forwarder(root, run_id, ports), list(networks)
    except BaseException:
        _teardown(root, run_id)
        raise


def _publish(root: Path, run_id: str, targets: Mapping[str, Sequence[int]], networks: Sequence[str],
             pins: Optional[Mapping[str, Mapping[str, int]]] = None) -> Dict[str, Dict[str, int]]:
    """Open every TCP service port on the host's loopback through the run's publisher: `{service: {target: host port}}`; a port in `pins` (`{service: {target: host port}}`) on that host port, the others on the
    one Docker chooses. The publisher joins the scan network and every internal network of the project, so it reaches each service by name."""
    maps = [publish.Map(service, int(port), (pins or {}).get(service, {}).get(str(port))) for service, found in targets.items() for port in found]
    if not maps:
        return {}
    try:
        found = publish.start(root, run_id, publish.SANDBOX, maps, list(networks), lock=provision.load_lock(), runner=RUNNER)
    except publish.PortTaken as exc:
        raise Exit(4, "cannot publish the service ports: the host port %d that --pin asks for is already in use on this machine" % exc.port)
    except (publish.PublishError, ValueError) as exc:          # ValueError: more mappings than a publisher takes, or a name it cannot relay
        raise Exit(4, "cannot publish the service ports: %s" % exc)
    ports: Dict[str, Dict[str, int]] = {}
    for key, host_port in found.ports.items():
        service, _sep, target = key.rpartition(":")
        ports.setdefault(service, {})[target] = host_port
    for service, by_target in (pins or {}).items():
        for target, wanted in by_target.items():
            if ports.get(service, {}).get(target) != wanted:           # the publisher must hold exactly the port that was asked for
                raise Exit(4, "cannot publish the service ports: %s:%s is not on the pinned host port %d" % (plain_text(service, 60), target, wanted))
    return ports


def cmd_up(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_unbound_run(root, args.run)
    try:
        existing = load_env(root, args.run)
    except SandboxError:
        existing = None
    if existing is not None and not existing.get("stopped_at"):
        raise Exit(2, "this run's sandbox is already up: use reset or down")
    pins = parse_pins(args.pin or [])            # exit 2 before anything starts
    env_file = os.path.abspath(args.env_file) if args.env_file else None
    if env_file:
        _activate(root, read_env_file(env_file))          # before anything starts: a bad file is exit 2
    files = _compose_files(root, args.compose)
    _preflight(root)
    _need_forwarder_image(root)
    _need_image(root, "yq")
    _check_gateway_isolation(root, args.run)
    ports, forwarder, networks = _bring_up(root, args.run, files, pins=pins, build=not getattr(args, "no_build", False))
    _write_env(root, args.run, {
        "schema": ENV_SCHEMA, "project": project_name(args.run), "compose_files": files, "services": ports,
        "forwarder": forwarder, "publisher": publisher_name(args.run) if ports else None, "network": _scan_network(args.run), "networks": networks,
        "seeds": [], "started_at": _now(), "stopped_at": None, **({"env_file": env_file} if env_file else {}), **({"pins": pins} if pins else {}), **({"no_build": True} if getattr(args, "no_build", False) else {})})        # the path only, never a value
    _note(root, args.run, {"sandbox": "up", "project": project_name(args.run), "services": len(ports)})
    _say("sandbox up: %s" % project_name(args.run))
    return 0


def _seed_file(root: Path, given: str) -> Tuple[str, bytes]:
    """`(path relative to the project, bytes)` of the seed file `given`: a plain file that lies inside the project (`.deep-qa/env/` included) with no link on the path or at the end, at most `MAX_SEED_FILE_BYTES`
    bytes of UTF-8 text. Exit 2 otherwise."""
    absolute = Path(os.path.normpath(os.path.join(str(root), given)))        # a relative path is the project's, like a Compose file's
    try:
        relative = absolute.relative_to(root)
    except ValueError:
        raise Exit(2, "--file is a plain file inside the project (a link that leads in does not count)") from None
    try:
        data = importkit.read_plain(absolute, MAX_SEED_FILE_BYTES, base=root)
        data.decode("utf-8")
    except importkit.Skip:
        raise Exit(2, "--file %s is not a plain file of at most %d bytes (a link on the path does not count)" % (plain_text(relative.as_posix(), 120), MAX_SEED_FILE_BYTES)) from None
    except UnicodeDecodeError:
        raise Exit(2, "--file %s is not UTF-8 text" % plain_text(relative.as_posix(), 120)) from None
    return relative.as_posix(), data


def _file_seed_argv(project: str, service: str) -> List[str]:
    return _compose(project, "exec", "-T", service, "sh", "-s")        # the file goes in on standard input: nothing of it is on a command line


def _read_seeds(root: Path, env: Mapping[str, Any]) -> List[Tuple[Mapping[str, Any], Optional[str]]]:
    """Every recorded seed with the text of its file (`None` for a command): each file is read again and must hold what it held when it ran (the digest in `env.json`), else Exit 2, before anything is taken down."""
    found: List[Tuple[Mapping[str, Any], Optional[str]]] = []
    for seed in env["seeds"]:
        if not isinstance(seed, dict) or not isinstance(seed.get("service"), str) or ("verify" in seed and not (isinstance(seed["verify"], str) and seed["verify"].strip())):
            raise Exit(5, "env.json holds a seed record that is not one (a seed has a service, a command or a file, and may have a --verify check)")
        if "file" not in seed:
            found.append((seed, None))
            continue
        relative, data = _seed_file(root, str(root / str(seed["file"])))
        if hashlib.sha256(data).hexdigest() != seed.get("sha256"):
            raise Exit(2, "the seed file %s changed since it ran: run seed again (and down, to start from the changed file)" % plain_text(relative, 120))
        found.append((seed, data.decode("utf-8")))
    return found


def _exec_argv(run_id: str, seed: Mapping[str, Any], text: Optional[str]) -> List[str]:
    return _compose(project_name(run_id), "exec", "-T", seed["service"], *seed["argv"]) if text is None else _file_seed_argv(project_name(run_id), seed["service"])


IN_CONTAINER_SHELL = "sh"                 # the shell of the seed's own container, for the user's `--verify` text: never a shell on this machine (the argv is a list and no host shell runs it)


def _verify_argv(run_id: str, service: str, check: str) -> List[str]:
    """The `--verify` check of a seed: `sh -c CMD` in the seed's service; its exit 0 is the proof that the seed had an effect."""
    return _compose(project_name(run_id), "exec", "-T", service, IN_CONTAINER_SHELL, "-c", check)


def _replay(root: Path, seeds: Sequence[Tuple[Mapping[str, Any], Optional[str]]], run_id: str) -> None:
    """Run every recorded seed again, each followed by its `--verify` check, and print one line per seed on stdout (`replayed seed 1/2 in S (exit 0, 12 output lines, verified)`). A seed that exits 0, printed nothing and has
    no check proves nothing (a one-shot can exit 0 doing nothing, with the route cut): that is warned about. A failed seed or check is exit 4."""
    total = len(seeds)
    for number, (seed, text) in enumerate(seeds, 1):
        service = seed["service"]
        code, out, err = _run(root, _exec_argv(run_id, seed, text), 600.0, stdin=text)
        if code != 0:
            raise Exit(4, "replaying the seed in %s failed (exit %d): %s" % (service, code, _brief(err)), _tail_block("seed output", _tail_lines(out, err, n=SEED_TAIL)))
        check = seed.get("verify")
        if check:
            vcode, vout, verr = _run(root, _verify_argv(run_id, service, check), 600.0)
            if vcode != 0:
                raise Exit(4, "replaying the seed in %s: its --verify check failed (exit %d)" % (service, vcode), _tail_block("check output", _tail_lines(vout, verr, n=SEED_TAIL)))
        lines = _count_lines(out, err)
        _say("replayed seed %d/%d in %s (exit 0, %d output lines%s)" % (number, total, service, lines, ", verified" if check else ""))
        if not lines and not check:
            _warn("the replay of seed %d in %s printed nothing and has no --verify: nothing shows it had an effect" % (number, service))


def cmd_reset(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_unbound_run(root, args.run)
    env = load_env(root, args.run)
    _use_recorded_env_file(root, env)
    seeds = _read_seeds(root, env)            # a seed file that changed is exit 2 now, before anything is removed
    _preflight(root)
    _need_forwarder_image(root)
    _need_image(root, "yq")
    _remove_forwarder(root, args.run)
    try:
        publish.detach(root, args.run, publish.SANDBOX, runner=RUNNER)     # the publisher stays (so do its host ports) but leaves the networks `down` removes
    except publish.PublishError as exc:
        raise Exit(4, "cannot free the networks of the publisher: %s" % exc)
    _detach_relay(root, args.run)               # the Telegram relay too, when there is one (`tg_relay.py attach` joins it again)
    remove_tool_containers(root, args.run)      # as `down` does: a canary, an authproxy or a `network: sandbox` TUI session on a project network would make the network removal below fail
    code, err = _compose_down(root, args.run)
    if code != 0:
        raise Exit(4, "docker compose down failed (exit %d): %s" % (code, _brief(err)))
    try:
        ports, forwarder, networks = _bring_up(root, args.run, env["compose_files"], pins=env.get("pins") or None,        # the same pinned ports again
                                               build=not (getattr(args, "no_build", False) or env.get("no_build") is True))       # the run's own choice; `reset --no-build` skips it for this reset only (getattr: `role_matrix.reset_sandbox` passes a Namespace of its own)
    except Exit:
        env["stopped_at"] = _now()          # _bring_up already removed what it started
        _write_env(root, args.run, env)
        raise
    env.update({"services": ports, "forwarder": forwarder, "publisher": publisher_name(args.run) if ports else None, "networks": networks,
                "started_at": _now(), "stopped_at": None})
    _write_env(root, args.run, env)
    _replay(root, seeds, args.run)
    _note(root, args.run, {"sandbox": "reset", "project": project_name(args.run), "seeds": len(env["seeds"])})
    _say("sandbox reset: %s" % project_name(args.run))
    return 0


def cmd_down(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_unbound_run(root, args.run)
    try:
        recorded = load_env(root, args.run)
    except SandboxError:
        recorded = None
    if recorded is not None:
        _use_recorded_env_file(root, recorded, tolerant=True)          # `down` still removes everything it can when the file is gone
    remove_tool_containers(root, args.run)
    _remove_forwarder(root, args.run)
    _remove_publishers(root, args.run)
    _remove_relay(root, args.run)
    egress.stop(root, args.run, runner=RUNNER)
    code, err = _compose_down(root, args.run)
    remove_run_volumes(root, args.run)           # every volume with the run label: the covers of the state folder, if `down -v` left one
    remove_run_networks(root, args.run)          # every network with the run label: the egress ones, a probe left by a kill
    if code != 0:
        raise Exit(4, "docker compose down failed (exit %d): %s" % (code, _brief(err)))
    try:
        env = load_env(root, args.run)
    except SandboxError:
        env = None
    if env is not None:
        env["stopped_at"] = _now()
        _write_env(root, args.run, env)
    _note(root, args.run, {"sandbox": "down", "project": project_name(args.run)})
    _say("sandbox down: %s" % project_name(args.run))
    return 0


# ---------------------------------------------------------------- seeds, ports, status

def cmd_seed(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_unbound_run(root, args.run)
    if _NAME_RE.fullmatch(args.service) is None:
        raise Exit(2, "--service is a Compose service name")
    if args.show is not None and not 1 <= args.show <= MAX_SHOW:
        raise Exit(2, "--show is a number of lines from 1 to %d" % MAX_SHOW)
    check = args.verify
    if check is not None:
        if not check.strip():
            raise Exit(2, "--verify is a shell command")
        if mask_text(check) != check:
            raise Exit(2, "the --verify command holds a credential: give it to the service through its own environment")
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if args.file and command:
        raise Exit(2, "give --file or a command after --, not both")
    if not command and not args.file:
        raise Exit(2, "put the command after --, or name a --file")
    record: Dict[str, Any]
    text: Optional[str] = None
    if args.file:
        relative, data = _seed_file(root, args.file)
        text = data.decode("utf-8")
        record = {"service": args.service, "file": relative, "sha256": hashlib.sha256(data).hexdigest()}      # never the content
    else:
        joined = " ".join(command)
        if mask_text(joined) != joined:
            raise Exit(2, "the command holds a credential: give it to the service through its own environment")
        record = {"service": args.service, "argv": command}
    env = load_env(root, args.run)
    if env.get("stopped_at"):
        raise Exit(2, "this run's sandbox is stopped")
    _use_recorded_env_file(root, env)
    if text is None:
        code, out, err = _run(root, _compose(project_name(args.run), "exec", "-T", args.service, *command), 600.0)
    else:
        code, out, err = _run(root, _file_seed_argv(project_name(args.run), args.service), 600.0, stdin=text)
    if code != 0:
        raise Exit(4, "the seed failed (exit %d): %s" % (code, _brief(err)), _tail_block("seed output", _tail_lines(out, err, n=SEED_TAIL)))
    if check is not None:
        vcode, vout, verr = _run(root, _verify_argv(args.run, args.service, check), 600.0)
        if vcode != 0:
            last = _tail_lines(vout, verr, n=1)
            raise Exit(4, "the seed ran but its --verify check failed (exit %d): %s" % (vcode, last[0] if last else "no output"))
        record["verify"] = check
    env["seeds"].append(record)
    _write_env(root, args.run, env)
    _say("seeded %s" % args.service)
    if args.show is not None:
        for line in _tail_lines(out, err, n=args.show):
            _say("  | " + line)
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_unbound_run(root, args.run)
    if _NAME_RE.fullmatch(args.service) is None:
        raise Exit(2, "--service is a Compose service name")
    if not 1 <= args.tail <= MAX_LOGS_TAIL:
        raise Exit(2, "--tail is a number of lines from 1 to %d" % MAX_LOGS_TAIL)
    env = load_env(root, args.run)
    _use_recorded_env_file(root, env)
    code, out, err = _run(root, _compose(project_name(args.run), "logs", "--no-color", "--no-log-prefix", "--tail", str(args.tail), args.service), 120.0)
    if code != 0:
        raise Exit(4, "docker compose logs failed (exit %d): %s" % (code, _why(err)))
    kept: List[str] = []
    size = 0
    for line in reversed(_tail_lines(out, err, n=args.tail, width=MAX_LOGS_LINE)):          # the end is what is kept when the output is too big
        size += len(line.encode("utf-8")) + 1
        if size > MAX_LOGS_BYTES:
            break
        kept.append(line)
    for line in reversed(kept):
        _say(line)
    return 0


def cmd_restart(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_unbound_run(root, args.run)
    if _NAME_RE.fullmatch(args.service) is None:
        raise Exit(2, "--service is a Compose service name")
    env = load_env(root, args.run)
    if env.get("stopped_at"):
        raise Exit(2, "this run's sandbox is stopped")
    _use_recorded_env_file(root, env)
    code, _out, err = _run(root, _compose(project_name(args.run), "restart", "--timeout", "30", args.service), 180.0)
    if code != 0:
        raise Exit(4, "docker compose restart failed (exit %d): %s" % (code, _why(err)))
    code, out, _err = _run(root, _compose(project_name(args.run), "ps", "--format", "json"), 60.0)
    states = [str(row.get("State") or "").lower() for row in (_json_rows(out) if code == 0 else []) if str(row.get("Service") or "") == args.service]
    if not states or any(state != "running" for state in states):
        raise Exit(4, "service %s is not running after the restart" % args.service)
    _say("restarted %s" % args.service)
    return 0


def cmd_ports(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_run(root, args.run)
    env = load_env(root, args.run)
    if args.json:
        shown = {"project": env.get("project"), "services": env["services"], "forwarder": env.get("forwarder"), "network": env.get("network")}
        if env.get("pins"):
            shown["pins"] = env["pins"]               # only when `up --pin` was used: the output is unchanged otherwise
        _say(json.dumps(shown, indent=2))
        return 0
    for service, by_target in sorted(env["services"].items()):
        for target, host_port in sorted(by_target.items(), key=lambda item: int(item[0])):
            _say("%s %s -> %s:%d" % (service, target, LOOPBACK, host_port))
    return 0


def _json_rows(text: str) -> List[dict]:
    text = (text or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        rows = data if isinstance(data, list) else [data]
    except ValueError:
        rows = []
        for line in text.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return [row for row in rows if isinstance(row, dict)]


def _plan_ended(root: Path, run_id: Optional[str]) -> bool:
    if run_id is None:
        return False
    try:
        plan = read_json(paths.run_dir(root, run_id) / "plan.json", {})
    except (ValueError, OSError):
        return False
    return isinstance(plan, dict) and bool(plan.get("ended_at"))


def _forwarder_running(rows: Sequence[dict], run_id: str) -> bool:
    for row in rows:
        labels = str(row.get("Labels") or "")
        if "%s=%s" % (LABEL, run_id) in labels.split(",") and str(row.get("Names") or "").endswith("-fwd") \
                and str(row.get("State") or "").lower() == "running":
            return True
    return False


def cmd_status(args: argparse.Namespace) -> int:
    root = args.root_path
    code, out, err = _run(root, ["docker", "compose", "ls", "--all", "--format", "json"], 60.0)
    if code != 0:
        raise Exit(4, "cannot list Compose projects: %s" % _brief(err))
    ps_code, ps_out, _ = _run(root, ["docker", "ps", "-a", "--filter", "label=" + LABEL, "--format", "{{json .}}"], 60.0)
    containers = _json_rows(ps_out) if ps_code == 0 else []
    rows = []
    for row in _json_rows(out):
        project = str(row.get("Name") or "")
        if not project.startswith("qa-"):
            continue
        run_id = project[3:] if paths.RUN_ID_RE.fullmatch(project[3:]) else None
        status = str(row.get("Status") or "")
        if _plan_ended(root, run_id):
            state = "leftover"
        elif "running" not in status:
            state = "dead"
        else:
            state = "running"
            try:
                env = load_env(root, run_id) if run_id else None
            except SandboxError:
                env = None
            if env and env.get("forwarder") and not env.get("stopped_at") and ps_code == 0 \
                    and not _forwarder_running(containers, run_id):
                state = "dead"
        rows.append({"project": project, "run": run_id, "state": state, "status": plain_text(status, 80)})
    for row in tool_containers(root) if ps_code == 0 else []:       # scanner containers that outlived their command
        run_id = row["_run"] if paths.RUN_ID_RE.fullmatch(row["_run"]) else None
        rows.append({"project": plain_text(str(row.get("Names") or row.get("ID") or ""), 60), "run": run_id,
                     "state": "leftover" if _plan_ended(root, run_id) else
                     ("running" if str(row.get("State") or "").lower() == "running" else "dead"),
                     "status": plain_text(str(row.get("Status") or ""), 80), "kind": "tool"})
    for row in containers if ps_code == 0 else []:                    # publishers that outlived their run (named, so not among the tool rows)
        found = provision._PUB_NAME_RE.fullmatch(str(row.get("Names") or ""))
        if found is None or ("%s=%s" % (LABEL, found.group(1))) not in str(row.get("Labels") or "").split(","):
            continue
        run_id = found.group(1)
        rows.append({"project": plain_text(str(row.get("Names") or ""), 60), "run": run_id,
                     "state": "leftover" if _plan_ended(root, run_id) else
                     ("running" if str(row.get("State") or "").lower() == "running" else "dead"),
                     "status": plain_text(str(row.get("Status") or ""), 80), "kind": "publisher"})
    for row in containers if ps_code == 0 else []:                    # the Telegram relay (`tg_relay.py`): the one container of a run with a route out besides the publisher, so it is always listed
        found = provision._TGRELAY_NAME_RE.fullmatch(str(row.get("Names") or ""))
        if found is None or ("%s=%s" % (LABEL, found.group(1))) not in str(row.get("Labels") or "").split(","):
            continue
        run_id = found.group(1)
        rows.append({"project": plain_text(str(row.get("Names") or ""), 60), "run": run_id,
                     "state": "leftover" if _plan_ended(root, run_id) else
                     ("running" if str(row.get("State") or "").lower() == "running" else "dead"),
                     "status": plain_text(str(row.get("Status") or ""), 80), "kind": "relay"})
    for row in run_networks(root) if ps_code == 0 else []:          # the egress networks (and a probe left by a killed `up`)
        run_id = row["_run"]
        rows.append({"project": plain_text(str(row["Name"]), 60), "run": run_id,
                     "state": "leftover" if _plan_ended(root, run_id) else "running",
                     "status": "network", "kind": "network"})
    if args.json:
        _say(json.dumps(rows, indent=2))
    else:
        for r in rows:
            _say("%-34s %-9s %s" % (r["project"], r["state"], r["status"]))
    return 0


# ---------------------------------------------------------------- mail

def _mail_port(root: Path, run_id: str, env: Mapping[str, Any]) -> int:
    code, out, _err = _run(root, _compose(project_name(run_id), "ps", "--format", "json"), 60.0)
    for row in _json_rows(out) if code == 0 else []:
        service = str(row.get("Service") or "")
        if "mailpit" in str(row.get("Image") or "").lower():
            port = (env["services"].get(service) or {}).get("8025")
            if isinstance(port, int):
                return port
    raise Exit(4, "this sandbox has no mailpit service with a published port 8025")


def _link_path(root: Path, run_id: str, given: str) -> Path:
    """The absolute path for `mail --save-link GIVEN`: a NEW file directly in a folder that exists inside the run's own folder (a relative path is the run folder's; a link that leads out does not count), no `..` trick.
    Exit 2 otherwise (checked before anything runs; the fetch creates the file with `O_EXCL`, so a file that appears meanwhile is refused too)."""
    base = os.path.realpath(str(paths.run_dir(root, run_id)))
    full = os.path.normpath(os.path.join(base, given)) if given.strip() else ""
    name = os.path.basename(full)
    parent = os.path.realpath(os.path.dirname(full)) if full else ""
    if not full or name in ("", ".", "..") or os.path.commonpath([base, parent]) != base or not os.path.isdir(parent):
        raise Exit(2, "--save-link is a path in a folder that exists inside this run's own folder (%s)" % plain_text(os.path.join(".deep-qa", "runs", run_id), 80))
    target = os.path.join(parent, name)
    try:
        taken = importkit.present(Path(target))                  # `lstat`: a link, a broken one included, counts; a folder that cannot be searched is not read as "not there"
    except importkit.Skip:
        raise Exit(2, "--save-link names a path that cannot be checked") from None
    if taken:
        raise Exit(2, "--save-link names a file that exists already: the link goes to a new file")
    return Path(target)


def _sandbox_hosts(env: Mapping[str, Any]) -> List[str]:
    """The hosts that the run's own sandbox owns, as `mail --save-link` reads them: each service name (any port), and each published host port on the loopback address and `localhost`."""
    found = set()
    for service, by_target in env["services"].items():
        found.add(str(service))
        for port in by_target.values():
            if isinstance(port, int):
                found.update(("%s:%d" % (LOOPBACK, port), "localhost:%d" % port))
    return sorted(found)


def cmd_mail(args: argparse.Namespace) -> int:
    root = args.root_path
    _need_unbound_run(root, args.run)
    if _ADDRESS_RE.fullmatch(args.to) is None:
        raise Exit(2, "--to is an e-mail address")
    saved = _link_path(root, args.run, args.save_link) if args.save_link is not None else None
    env = load_env(root, args.run)
    _use_recorded_env_file(root, env)
    base = "http://%s:%d/" % (LOOPBACK, _mail_port(root, args.run, env))
    extra: List[str] = ["--list"] if args.list else []
    if saved is not None:
        extra += ["--run", args.run, "--save-link", str(saved)]          # the child checks the path and works out the link hosts itself (its command line is no authority: a direct call is as possible as this one)
    command = guard_argv("--root", str(root), "run", "--class", "observe", "--target", base, "--run", args.run,
                         "--surface", "web", "--", sys.executable, "-B", str(Path(__file__).resolve()), "--root", str(root),
                         "_mail-fetch", base, "--to", args.to, *extra)
    code, out, err = _run(root, command, 120.0)
    if out:
        sys.stdout.write(_relay(out))
        sys.stdout.flush()
    if code != 0 and err:
        _warn(_brief(err))
    return code


def _get_json(opener: Any, url: str) -> Any:
    with opener.open(url, timeout=30) as response:
        data = response.read(MAX_MAIL_BYTES + 1)
    if len(data) > MAX_MAIL_BYTES:
        raise Exit(4, "the mail service answered with too much data")
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Exit(4, "the mail service did not answer with JSON")


def _total_of(found: Mapping[str, Any], returned: int) -> int:
    """The search answer's total count: `total`, else `messages_count`, else the number of messages returned."""
    for key in ("total", "messages_count"):
        value = found.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return returned


def _read_mail(base: str, to: str, limit: int) -> Tuple[List[dict], int, dict]:
    """`(messages, total, newest message)` for `to`: the search answer's messages (at most `limit`, newest first), its total count and the body of the newest one. Loopback only."""
    parsed = urllib.parse.urlparse(base)
    if parsed.scheme != "http" or parsed.hostname != LOOPBACK:
        raise Exit(2, "the mail service is read on %s only" % LOOPBACK)
    root_url = base if base.endswith("/") else base + "/"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        found = _get_json(opener, root_url + "api/v1/search?query=" + urllib.parse.quote("to:" + to) + "&limit=%d" % limit)
        messages = found.get("messages") if isinstance(found, dict) else None
        if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict) \
                or not isinstance(messages[0].get("ID"), str):
            raise Exit(4, "no message to %s yet" % plain_text(to, 80))
        message = _get_json(opener, root_url + "api/v1/message/" + urllib.parse.quote(messages[0]["ID"], safe=""))
    except (urllib.error.URLError, OSError) as exc:
        raise Exit(4, "the mail service is not reachable: %s" % type(exc).__name__)
    if not isinstance(message, dict):
        raise Exit(4, "the mail service did not answer with a message")
    shown = [m for m in messages[:limit] if isinstance(m, dict)]
    return shown, _total_of(found, len(messages)), message


def _links_of(message: Mapping[str, Any]) -> List[str]:
    body = str(message.get("Text") or message.get("HTML") or "")
    seen: List[str] = []
    for url in _URL_RE.findall(body):
        url = url.rstrip(".,;")
        if url not in seen:
            seen.append(url)
    return seen


def fetch_mail(base: str, to: str, list_messages: bool = False) -> List[str]:
    """Subject, links and digit codes of the newest message to `to`, as printable lines. Loopback only. With `list_messages` the lines end with `messages: N` (the search answer's total count) and one
    `message: <created> | <subject>` line per message, newest first, at most `MAIL_LIST`."""
    messages, total, message = _read_mail(base, to, MAIL_LIST if list_messages else 1)
    body = str(message.get("Text") or message.get("HTML") or "")
    lines = ["subject: " + plain_text(message.get("Subject") or "", 200)]
    lines += ["link: " + plain_text(url, 500) for url in _links_of(message)[:MAX_LINKS]]
    codes: List[str] = []
    for code in _CODE_RE.findall(re.sub(r"https?://\S+", " ", body)):
        if code not in codes:
            codes.append(code)
    lines += ["code: " + code for code in codes[:MAX_CODES]]
    if list_messages:
        lines.append("messages: %d" % total)
        lines += ["message: %s | %s" % (plain_text(m.get("Created") or "", 40), plain_text(m.get("Subject") or "", 200)) for m in messages[:MAIL_LIST]]
    return lines


def _host_allowed(url: str, allowed: Sequence[str]) -> bool:
    """Whether `url` goes to a host the run's sandbox owns (`_sandbox_hosts`: a service name, or `host:port` of a published port); http or https only."""
    if _PLAIN_LINK_RE.fullmatch(url) is None:                            # a backslash, a control or non-ASCII character: a browser may read the link another way than urllib does
        return False
    authority = url.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in authority or _PLAIN_AUTHORITY_RE.fullmatch(authority) is None:        # no user info, no bracket or percent trick: a plain host and an optional port
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        host, port = (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not host:
        return False
    port = port or (443 if parsed.scheme == "https" else 80)
    return any(entry.lower() == host or entry.lower() == "%s:%d" % (host, port) for entry in allowed)


def _shown_host(url: str) -> str:
    """The host of `url` for a message; a link urllib cannot read shows as `?`."""
    try:
        return urllib.parse.urlparse(url).hostname or "?"
    except ValueError:
        return "?"


def _save_link(url: str, target: str) -> None:
    """The one line `URL` in a NEW file `target`, mode 0600 (`O_EXCL`: an existing file or link is refused, exit 2)."""
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        raise Exit(2, "--save-link names a file that exists already: the link goes to a new file")
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(url + "\n")
    os.chmod(target, 0o600)


def cmd_mail_fetch(args: argparse.Namespace) -> int:
    """The guarded fetch that `mail` runs. Its command line is no authority: `--save-link` needs `--run`, and the child checks the path itself (`_link_path`: a new file in a folder inside the run's own folder) and takes the
    hosts a link may go to from the run's own `env.json` (`_sandbox_hosts`); a `--link-host` on its command line is ignored. The link is saved only when it holds no shell metacharacter."""
    saved: Optional[Path] = None
    allowed: List[str] = []
    if args.save_link is not None:
        if not args.run:
            raise Exit(2, "--save-link needs --run: the link goes into that run's own folder")
        saved = _link_path(args.root_path, args.run, args.save_link)
        allowed = _sandbox_hosts(load_env(args.root_path, args.run))
    lines = fetch_mail(args.url, args.to, args.list)
    if saved is not None:
        _messages, _total, message = _read_mail(args.url, args.to, 1)
        links = _links_of(message)
        if not links:
            raise Exit(4, "the newest mail to %s has no link to save" % plain_text(args.to, 80))
        if not _host_allowed(links[0], allowed):
            raise Exit(4, "the first link of the newest mail goes to %s, which is not a host of this run's sandbox: nothing saved" % plain_text(_shown_host(links[0]), 80))
        if _SHELL_META_RE.search(links[0]) is not None:
            raise Exit(4, "the first link of the newest mail holds a shell metacharacter (one of ; $ ` { } | ( ) < > \" ' \\ !), so it is not saved: a saved line may be read by a shell")
        _save_link(links[0], str(saved))
        lines = [mask_text(line) if line.startswith("link: ") else line for line in lines] + ["saved link: %s" % saved]        # the path, and the link as before with its token hidden
    for line in lines:
        _say(line)
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sandbox.py", description="An ephemeral Compose sandbox per run.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("up", help="bring the project's Compose app up on loopback ports, with a forwarder")
    p.add_argument("--run", required=True)
    p.add_argument("--compose", action="append", default=[], metavar="FILE",
                   help="a Compose file inside the project; repeat for several (default: the project's own)")
    p.add_argument("--env-file", metavar="FILE", help="a private file of NAME=value lines (a regular file of this user, mode 0600, no link at its last component, at most %d KiB and %d names) whose values "
                                                     "are put into the environment of every docker compose command of this run, never on a command line, in a note or in env.json (its path is kept there); "
                                                     "the lease's secrets.env is one" % (envfile.MAX_BYTES // 1024, envfile.MAX_NAMES))
    p.add_argument("--pin", action="append", default=[], metavar="SERVICE:TARGET=HOSTPORT",
                   help="publish that service port on this loopback port (1024 to 65535; at most %d) instead of one Docker chooses, for an app that needs the same origin every time; "
                        "the port must be one the sandbox publishes, and a port that is already in use is exit 4" % MAX_PINS)
    p.add_argument("--no-build", action="store_true", help="keep an existing image: a start builds the services that have a `build:` section (through the layer cache) unless this is given; recorded in env.json, so reset repeats it")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("ports", help="the published ports of the run's sandbox")
    p.add_argument("--run", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_ports)

    p = sub.add_parser("seed", help="run a command in a service and record it for reset")
    p.add_argument("--run", required=True)
    p.add_argument("--service", required=True)
    p.add_argument("--file", metavar="PATH", help="a script of the project (a path relative to the project, or absolute; a plain file inside it, `.deep-qa/env/` included; at most %d bytes of UTF-8) that `sh -s` in the service reads on standard input; "
                                                  "recorded by path and sha256 for reset, which refuses a file that changed" % MAX_SEED_FILE_BYTES)
    p.add_argument("--verify", metavar="CMD", help="a shell command (one string) that runs after the seed as `sh -c CMD` in the same service: exit 0 is the proof that the seed had an effect (a table count, a named row); "
                                                   "a failing check is exit 4 and the seed is not recorded; recorded with the seed and run again by reset, and a command that holds a credential is refused")
    p.add_argument("--show", nargs="?", const=SEED_TAIL, default=None, type=int, metavar="N",
                   help="print the last N lines (default %d, at most %d) of the seed's output after `seeded SERVICE`, each prefixed `  | `, masked; a failed seed always prints its last %d" % (SEED_TAIL, MAX_SHOW, SEED_TAIL))
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- CMD [ARGS...] (instead of --file)")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("logs", help="print the last lines of a service's container log, masked (works for an exited one-shot container)")
    p.add_argument("--run", required=True)
    p.add_argument("--service", required=True)
    p.add_argument("--tail", type=int, default=LOGS_DEFAULT_TAIL, metavar="N", help="the last N lines (1 to %d, default %d); each line is cut at %d characters and the whole output at %d KiB" % (
        MAX_LOGS_TAIL, LOGS_DEFAULT_TAIL, MAX_LOGS_LINE, MAX_LOGS_BYTES // 1024))
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("restart", help="restart one service of the run's sandbox (clears an in-memory rate limiter or lockout); records nothing, replays no seed, keeps the ports")
    p.add_argument("--run", required=True)
    p.add_argument("--service", required=True)
    p.set_defaults(func=cmd_restart)

    p = sub.add_parser("reset", help="rebuild the environment on the same ports and replay the seeds")
    p.add_argument("--run", required=True)
    p.add_argument("--no-build", action="store_true", help="do not build the services that have a `build:` section in this reset (a run brought up with --no-build never builds)")
    p.set_defaults(func=cmd_reset)

    p = sub.add_parser("down", help="remove this run's forwarder and Compose project, volumes included")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_down)

    p = sub.add_parser("status", help="list qa- projects: running, dead or leftover from an ended run")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("mail", help="print subject, links and codes of the newest mail to an address (Mailpit)")
    p.add_argument("--run", required=True)
    p.add_argument("--to", required=True, metavar="ADDRESS")
    p.add_argument("--list", action="store_true", help="also print `messages: N` (the search answer's total count) and one `message: <created> | <subject>` line per message, newest first, at most %d" % MAIL_LIST)
    p.add_argument("--save-link", metavar="PATH", help="write the first link of the newest mail to a NEW file PATH inside the run's own folder (a relative path is the run folder's; mode 0600; one line, the URL), only when the link goes to a host of this run's "
                                                       "sandbox (a service name, or a published loopback port); prints the path and the link with its token hidden, never the token; a path outside the run folder or an existing file is exit 2, a link to another host is exit 4")
    p.set_defaults(func=cmd_mail)

    p = sub.add_parser("_mail-fetch", help=argparse.SUPPRESS)
    p.add_argument("url")
    p.add_argument("--to", required=True)
    p.add_argument("--list", action="store_true")
    p.add_argument("--run")
    p.add_argument("--save-link", metavar="PATH")
    p.add_argument("--link-host", action="append", default=[], metavar="HOST", help=argparse.SUPPRESS)       # ignored: the hosts come from the run's env.json
    p.set_defaults(func=cmd_mail_fetch)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    with contextlib.ExitStack() as hidden:
        _Active.values, _Active.root, _Active.stack = {}, None, hidden
        try:
            return _dispatch(args, root)
        finally:
            _Active.values, _Active.root, _Active.stack = {}, None, None


def _dispatch(args: argparse.Namespace, root: Path) -> int:
    try:
        if not root.is_dir():
            raise Exit(2, "--root is not a directory")
        paths.check_state_dir(root)
        return int(args.func(args))
    except Exit as exc:
        if exc.message:
            _warn(exc.message)
        for line in exc.detail:
            sys.stderr.write(line + "\n")
        return exc.code
    except SandboxError as exc:
        _warn(str(exc))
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
    except ValueError as exc:
        _warn(str(exc))
        return 2
    except OSError as exc:
        _warn("cannot read or write state: %s" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
