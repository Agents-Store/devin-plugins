"""The Telegram relay of a run: its networks, its container and the override that points the bot at it.

The relay (`assets/telegram/relay_server.py`, standard library only, run from the pinned `python-slim` image) is the one container of a run, besides the publisher, with a route
out, and it can say only two things: Bot API calls on test paths to the Bot API host, and TCP through SOCKS5 to the three pinned test data centres of `test-dcs.json`. Everything
that is hostile about it (the bot is the app under test) is decided in `relay_server.py`; this wrapper only builds the places it lives in.

    tg_relay.py up --run R [--mode forward|record] [--service SERVICE] [--env-name NAME]
    tg_relay.py allow-bot --run R [--token-env NAME | --clear]   tell the forward relay which test bot is the run's (the token of NAME, default TG_TEST_BOT_TOKEN)
    tg_relay.py attach --run R        join the relay to every internal network of the project (idempotent: after `sandbox.py up`, after `sandbox.py reset`)
    tg_relay.py detach --run R        take the relay off the project's networks (what a `sandbox.py reset` does itself)
    tg_relay.py status --run R
    tg_relay.py down --run R

`up` creates `qa-<run>_tg_in` (internal, gateway-isolated) and, in forward mode, `qa-<run>_tg_out` (a plain bridge), starts `qa-<run>-tgrelay` and writes `runs/<run>/telegram/relay.json`. The
container is `python-slim`, `--read-only`, every capability dropped, never root, with limits on pids, memory and CPU; the run label is on the container and on both networks. The relay code and the
pinned table are copied to `runs/<run>/sandbox/tgrelay/` and mounted read-only; the only things it can write are its two log files, `runs/<run>/telegram/recorded.jsonl` (record mode) and
`runs/<run>/telegram/relay.refused.jsonl` (forward mode), each mounted alone, so the state and the override beside them are out of its reach. The relay answers to `tgrelay` on every network it joins, on
`HTTP_PORT` (Bot API) and `SOCKS_PORT` (SOCKS5). With `--service SERVICE` the override file `runs/<run>/telegram/relay.override.yml` sets exactly one variable of that Compose service,
`NAME=http://tgrelay:<HTTP_PORT>` (`--env-name`, default `TG_API_ROOT`), for `sandbox.py up --compose`.

**The forward relay forwards the run's own test bot and no other.** It learns the bot from `runs/<run>/telegram/relay-bind/allowed-bot.json` (mode 0600, the bot's id and the SHA-256 of its token: never the token),
a folder that is mounted read-only at `/bind` and named by the variable `TG_RELAY_BOT_FILE`; `allow-bot` writes it (`tg_accounts.py bot` does the same once it has the token, and `up` does it when `TG_TEST_BOT_TOKEN`
is already set), and the relay reads it again on every request. Until it holds a bot, every Bot API path is refused; a token that is not the bot's is refused with a 403 and a masked line in `relay.refused.jsonl`.
SOCKS listens on the relay's address on `tg_in` alone (`--socks-listen auto`), so the bot's network, which the relay joins for the Bot API port, has no SOCKS listener.

`down` removes the relay container and both networks, each only when it carries this run's label, and clears `relay.json` and the override only after it has confirmed they are gone. It prunes
nothing. The bot token is never written, printed or logged here: `allow-bot` and `up` read it from the environment by name, keep only its id and its SHA-256 (`bind_bot`), and the relay reads the token from the
request path and logs it only masked.

Exit codes: 0 ok, 2 usage, 4 refused or unavailable (an image that is not installed, a network that is not what it should be, an object that could not be removed), 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import LedgerNoteError, image_present, loads_bounded, note as ledger_note, paths  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import publish  # noqa: E402
import sandbox  # noqa: E402

RUNNER = provision.RUNNER            # patchable, as in the other wrappers: runner(argv, *, env, cwd, timeout) -> (code, out, err)
SLEEP = time.sleep                   # patchable: the wait for the container to come up

SURFACE = "telegram"
HTTP_PORT = 8081                     # the relay's Bot API port inside its container (`relay_server.HTTP_PORT`: a test holds the two equal)
SOCKS_PORT = 1080                    # its SOCKS5 port
ALIAS = provision.RELAY_ALIAS        # `tgrelay`
MODES = ("forward", "record")
DEFAULT_ENV_NAME = "TG_API_ROOT"
STATE_SCHEMA = "deep-qa/tg-relay@1"
STATE_NAME = "relay.json"
OVERRIDE_NAME = "relay.override.yml"
RECORDED_NAME = "recorded.jsonl"
REFUSED_NAME = "relay.refused.jsonl"
CODE_FOLDER = "tgrelay"              # `runs/<run>/sandbox/tgrelay/`: the code and the table the container mounts read-only
CODE_MOUNT = "/relay"
LOG_MOUNT = "/log"
SERVER_NAME = "relay_server.py"
PINS_NAME = "test-dcs.json"
BIND_FOLDER = "relay-bind"           # `runs/<run>/telegram/relay-bind/`: the folder that holds the one file below, mounted read-only (a single-file mount would not see a replaced file)
BIND_MOUNT = "/bind"
BIND_NAME = "allowed-bot.json"
BOT_FILE_VAR = "TG_RELAY_BOT_FILE"   # `relay_server.BOT_FILE_VAR`: a test holds the two equal
BOT_SCHEMA = "deep-qa/tg-relay-bot@1"
DEFAULT_TOKEN_ENV = "TG_TEST_BOT_TOKEN"
SECRET_ENV_PREFIXES = ("TG_TEST_", "QA_")
ASSETS = _HERE.parent / "assets" / "telegram"
MEMORY = "512m"
CPUS = "1"
STOP_SECONDS = 5                     # the relay closes its logs on SIGTERM; `docker stop` waits this long before it kills it
START_POLLS = 5
LOG_STATE_BYTES = 9 * 1024 * 1024    # a log is read at most this far when its completeness is asked (its own cap is 8 MiB)
MAX_STATE_BYTES = 65536

_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)
_TOKEN_RE = re.compile(r"[0-9]{6,12}:[A-Za-z0-9_-]{30,}", re.ASCII)       # the shape `tg_accounts.TOKEN_FULL_RE` reads
_SERVICE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}", re.ASCII)
_NET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
# a name that changes how a process starts or finds its code is no API root, whatever the value is
_REFUSED_ENV_RE = re.compile(r"(LD_|DYLD_|PYTHON|NODE_|NPM_|BASH_|PERL|RUBY|JAVA|_JAVA|JDK_|GCONV|HOSTALIASES|LOCALDOMAIN|RES_OPTIONS|SSL_CERT|REQUESTS_CA|CURL_CA)[A-Za-z0-9_]*"
                             r"|PATH|HOME|IFS|ENV|SHELL|PS4|PWD|OLDPWD|TMPDIR|USER|LANG|LC_[A-Za-z_]+|HTTP_PROXY|HTTPS_PROXY|ALL_PROXY|NO_PROXY|http_proxy|https_proxy|all_proxy|no_proxy|DO_NOT_TRACK", re.ASCII)
_RESERVED_SUFFIXES = (provision._EGRESS_NET_RE, provision._EGRESS_OUT_RE, provision._PUBLISH_NET_RE, provision._MOBSF_NET_RE, provision._SCAN_NET_RE,
                      provision._TG_IN_RE, provision._TG_OUT_RE)      # the run's own routes: the relay never joins them as a project network


# ---------------------------------------------------------------- the pure builders

def api_root() -> str:
    """The Bot API root the bot is given: `http://tgrelay:<HTTP_PORT>`, which the relay answers on every network it joins."""
    return "http://%s:%d" % (ALIAS, HTTP_PORT)


def check_env_name(name: object) -> str:
    """`name` when it is a valid environment-variable name (letters, digits and `_`, not starting with a digit, at most 64) that does not change how a process starts or where it finds its code
    (`LD_PRELOAD`, `PATH`, `PYTHONPATH`, a proxy variable, ...); ValueError otherwise."""
    if not isinstance(name, str) or _ENV_NAME_RE.fullmatch(name) is None:
        raise ValueError("an environment-variable name is letters, digits and '_', not starting with a digit, at most 64 characters")
    if _REFUSED_ENV_RE.fullmatch(name) is not None:
        raise ValueError("%s changes how a process starts or reaches the network: it is no API root variable" % name)
    return name


def override_text(service: str, env_name: str) -> str:
    """The override file for `sandbox.py up --compose`: one service, one variable, `NAME=http://tgrelay:<HTTP_PORT>`, and nothing else. Both names are checked here and written as JSON strings
    (valid YAML), so no character of them is read as YAML structure. ValueError for a name that fails its rule."""
    if not isinstance(service, str) or _SERVICE_RE.fullmatch(service) is None:
        raise ValueError("a Compose service name is letters, digits, '.', '_' and '-', not starting with '.' or '-'")
    check_env_name(env_name)
    return ("# Written by tg_relay.py: the one thing it sets is the Bot API root of the bot under test. It adds no network, port, volume or other variable.\n"
            "services:\n  %s:\n    environment:\n      %s: %s\n" % (json.dumps(service), json.dumps(env_name), json.dumps(api_root())))


def socks_subnet_of(described: Any) -> str:
    """The one IPv4 subnet of the inspected network `tg_in` (`docker network inspect`, `IPAM.Config[].Subnet`), as a network string; ValueError for none or for several (the relay's SOCKS address
    is judged against it, and a choice between two subnets would be a guess)."""
    config = described.get("IPAM", {}).get("Config") if isinstance(described, dict) and isinstance(described.get("IPAM"), dict) else None
    found = []
    for entry in config if isinstance(config, list) else []:
        subnet = entry.get("Subnet") if isinstance(entry, dict) else None
        if isinstance(subnet, str) and ":" not in subnet:
            found.append(subnet)
    if len(found) != 1:
        raise ValueError("the network has %d IPv4 subnets, and SOCKS needs exactly one to listen inside" % len(found))
    return found[0]


def server_args(mode: str, socks_subnet: Optional[str] = None) -> List[str]:
    """The relay's command line inside its container (the interpreter is the image's `python3`, the entrypoint). The forward mode names the subnet of `tg_in`: the relay starts only when its SOCKS
    address lies inside it."""
    if mode not in MODES:
        raise ValueError("mode is forward or record")
    args = ["-B", "%s/%s" % (CODE_MOUNT, SERVER_NAME), "--mode", mode, "--listen", "0.0.0.0", "--http-port", str(HTTP_PORT), "--socks-port", str(SOCKS_PORT),
            "--socks-listen", "auto", "--pins", "%s/%s" % (CODE_MOUNT, PINS_NAME)]
    if mode == "forward":
        if socks_subnet is None:
            raise ValueError("the forward relay is told the subnet of the driver's network")
        args += ["--socks-subnet", socks_subnet]
    args += ["--record-log", "%s/%s" % (LOG_MOUNT, RECORDED_NAME)] if mode == "record" else ["--refused-log", "%s/%s" % (LOG_MOUNT, REFUSED_NAME)]
    return args


def log_files(mode: str) -> Tuple[str, ...]:
    """The log files a mode's relay writes (the only files its container can write)."""
    return (RECORDED_NAME,) if mode == "record" else (REFUSED_NAME,)


def create_network_argv(run_id: str, side: str) -> List[str]:
    """`docker network create` of `qa-<run>_tg_in` (internal, gateway-isolated) or `qa-<run>_tg_out` (a plain bridge), with the run label."""
    name = provision.tg_network_name(run_id, side)
    argv = ["docker", "network", "create", "--driver", "bridge"]
    if side == "in":
        argv.append("--internal")
        for key, value in provision.GATEWAY_ISOLATION.items():
            argv += ["-o", "%s=%s" % (key, value)]
    return argv + ["--label", "%s=%s" % (provision.RUN_LABEL, run_id), name]


def relay_argv(run_id: str, mode: str, lock: dict, code_folder: Path, log_sources: Mapping[str, Path], user: str, bind_folder: Optional[Path] = None,
               socks_subnet: Optional[str] = None, dry_run: bool = False) -> List[str]:
    """The `docker run` command of the relay: `provision.docker_argv` for `python-slim` on `qa-<run>_tg_in` under `qa-<run>-tgrelay` with the alias `tgrelay`, the code read-only and
    each log file alone read-write. The forward mode joins `qa-<run>_tg_out` afterwards (`connect_argv`). With `bind_folder` (the forward mode's folder of the run's bot file) the folder is
    mounted read-only at `/bind` and `TG_RELAY_BOT_FILE=/bind/allowed-bot.json` names the file: the path, never the token, is what the container is told. Every folder and log file is checked as a mount source that exists (`provision.docker_argv`): a real start builds the command after
    `cmd_up` has made them, and a dry run (or the early check that makes nothing) passes `dry_run`, which lets them be missing."""
    mounts = [Mount(Path(code_folder), CODE_MOUNT, "ro")]
    mounts += [Mount(Path(source), "%s/%s" % (LOG_MOUNT, name), "rw") for name, source in log_sources.items()]
    fixed = None
    if bind_folder is not None:
        mounts.append(Mount(Path(bind_folder), BIND_MOUNT, "ro"))
        fixed = {BOT_FILE_VAR: "%s/%s" % (BIND_MOUNT, BIND_NAME)}
    return provision.docker_argv(provision.FORWARDER_TOOL, server_args(mode, socks_subnet), lock=lock, network=provision.tg_network_name(run_id, "in"), mounts=mounts, env=fixed,
                                 entrypoint="python3", labels={provision.RUN_LABEL: run_id, provision.TOOL_LABEL: provision.RELAY_TOOL},
                                 name=provision.tgrelay_name(run_id), detach=True, memory=MEMORY, cpus=CPUS, user=user, aliases=(ALIAS,), dry_run=dry_run)


# ---------------------------------------------------------------- files: no link is followed

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _regular(dir_fd: int, name: str) -> Optional[os.stat_result]:
    """The `lstat` of `name` in the folder when it is a regular file, None when it is not there; ValueError for a link, a folder or anything else (a file is never written through one)."""
    try:
        info = os.lstat(name, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("%s is not a regular file: a link or a folder is never written through" % name)
    return info


def _open_folder(root: Path, run_id: str, *parts: str) -> int:
    """A descriptor of `runs/<run>/<parts...>`, each part made (mode 0755) when missing and opened with O_NOFOLLOW from the one above it: a link on the way is ValueError."""
    fd = provision._open_dir_nofollow(os.path.abspath(str(paths.run_dir(root, run_id))))
    try:
        for part in parts:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError:
                raise ValueError("%s is a link or not a folder" % part) from None
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def write_in_run(root: Path, run_id: str, parts: Sequence[str], name: str, data: bytes, mode: int = 0o644, owner: Optional[str] = None) -> None:
    """Write `data` as `runs/<run>/<parts>/<name>` through a temporary file in the same folder and a rename. No link is followed (every folder is opened with O_NOFOLLOW, the target must be
    absent or a regular file, `_regular`), and the temporary file is created `O_EXCL`. `owner` (`uid:gid`) hands the file to the container user when the caller is root."""
    fd = _open_folder(root, run_id, *parts)
    temporary = ".%s.%d.tmp" % (name, os.getpid())
    try:
        _regular(fd, name)
        out = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        try:
            os.fchmod(out, mode)
            if owner is not None and os.geteuid() == 0:
                uid, gid = (int(part) for part in owner.split(":"))
                os.fchown(out, uid, gid)
            view = memoryview(data)
            while view:
                view = view[os.write(out, view):]
            os.fsync(out)
        finally:
            os.close(out)
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=fd)
        except OSError:
            pass
        raise
    finally:
        os.close(fd)


def read_in_run(root: Path, run_id: str, parts: Sequence[str], name: str, limit: int = MAX_STATE_BYTES) -> Optional[bytes]:
    """The bytes of `runs/<run>/<parts>/<name>` (at most `limit`), None when the file or a folder above it is not there; ValueError for a link or a file that is not regular or is larger."""
    try:
        fd = provision._open_dir_nofollow(os.path.abspath(str(paths.run_dir(root, run_id))))
    except ValueError:
        return None
    try:
        for part in parts:
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                return None
            except OSError:
                raise ValueError("%s is a link or not a folder" % part) from None
            os.close(fd)
            fd = nxt
        if _regular(fd, name) is None:
            return None
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=fd)
        try:
            data = os.read(handle, limit + 1)
        finally:
            os.close(handle)
        if len(data) > limit:
            raise ValueError("%s is larger than %d bytes" % (name, limit))
        return data
    finally:
        os.close(fd)


def remove_in_run(root: Path, run_id: str, parts: Sequence[str], name: str) -> None:
    """Remove `runs/<run>/<parts>/<name>` when it is a regular file; nothing when it is not there; ValueError for a link or a folder."""
    try:
        fd = provision._open_dir_nofollow(os.path.abspath(str(paths.run_dir(root, run_id))))
    except ValueError:
        return
    try:
        for part in parts:
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                return
            except OSError:
                raise ValueError("%s is a link or not a folder" % part) from None
            os.close(fd)
            fd = nxt
        if _regular(fd, name) is not None:
            os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)


def prepare_log(root: Path, run_id: str, name: str, user: str) -> Path:
    """The log file `runs/<run>/telegram/<name>`, ready to be mounted read-write alone: a file of an earlier session is kept under `<stem>.<n>.jsonl` (a log is one session, so a reader never takes
    two for one), the new one is created empty with mode 0600 and, when the caller is root, handed to the container user (`uid:gid`). No link is followed."""
    fd = _open_folder(root, run_id, SURFACE)
    try:
        before = _regular(fd, name)
        if before is not None and before.st_size > 0:
            stem = name[:-len(".jsonl")]
            number = 1
            while True:
                try:
                    os.lstat("%s.%d.jsonl" % (stem, number), dir_fd=fd)
                except FileNotFoundError:
                    break
                number += 1
            os.rename(name, "%s.%d.jsonl" % (stem, number), src_dir_fd=fd, dst_dir_fd=fd)
        out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        try:
            if not stat.S_ISREG(os.fstat(out).st_mode):
                raise ValueError("%s is not a regular file" % name)
            if os.geteuid() == 0:
                uid, gid = (int(part) for part in user.split(":"))
                os.fchown(out, uid, gid)
        finally:
            os.close(out)
    finally:
        os.close(fd)
    return Path(os.path.abspath(str(paths.run_dir(root, run_id)))) / SURFACE / name


def read_log_state(path: Path) -> Dict[str, Any]:
    """How far a relay log can be trusted: `{"state": "absent"|"empty"|"complete"|"incomplete", "records": n, "dropped": d}`. Only a file that ends with the relay's `{"end": true}` line, whose `dropped` is 0
    and that holds no `{"incomplete": true}` line is complete; a log that reached its cap, one that was never closed (the relay was killed) and one that is unreadable are incomplete. The records
    are hostile input: this reads only the markers, never the payloads."""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return {"state": "absent", "records": 0, "dropped": 0}
    if not stat.S_ISREG(info.st_mode):
        return {"state": "incomplete", "records": 0, "dropped": 0, "why": "not a regular file"}
    if info.st_size == 0:
        return {"state": "empty", "records": 0, "dropped": 0}
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            data = os.read(fd, LOG_STATE_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        return {"state": "incomplete", "records": 0, "dropped": 0, "why": "unreadable"}
    if len(data) > LOG_STATE_BYTES:
        return {"state": "incomplete", "records": 0, "dropped": 0, "why": "larger than its cap"}
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    capped, end = False, None
    for number, line in enumerate(lines):
        if line.startswith(b'{"incomplete":true'):
            capped = True
        elif line.startswith(b'{"end":true') and number == len(lines) - 1:
            try:
                end = json.loads(line.decode("ascii"))
            except ValueError:
                end = None
    if end is None or not isinstance(end, dict):
        return {"state": "incomplete", "records": max(0, len(lines) - (1 if capped else 0)), "dropped": 0, "why": "never closed"}
    dropped = end.get("dropped") if isinstance(end.get("dropped"), int) else 0
    records = end.get("records") if isinstance(end.get("records"), int) else 0
    return {"state": "complete" if not capped and dropped == 0 else "incomplete", "records": records, "dropped": dropped}


# ---------------------------------------------------------------- the run's one test bot

def check_token_env_name(name: object) -> str:
    """The variable `allow-bot` reads the token from: `TG_TEST_` or `QA_` and a name that is no process-starting variable. ValueError otherwise (the same rule as the spec of `tg_http.py`)."""
    check_env_name(name)
    if not str(name).startswith(SECRET_ENV_PREFIXES):
        raise ValueError("a variable that holds a bot token starts with %s" % " or ".join(SECRET_ENV_PREFIXES))
    return str(name)


def bot_document(token: object) -> Dict[str, str]:
    """What the relay is told about the run's test bot: its id and the SHA-256 of the whole token (never the token). ValueError for a string that is not a bot token."""
    if not isinstance(token, str) or _TOKEN_RE.fullmatch(token) is None:
        raise ValueError("not a bot token (digits, a colon and 30 or more of A-Za-z0-9_-)")
    return {"schema": BOT_SCHEMA, "bot_id": token.partition(":")[0], "token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest()}


def bind_bot(root: Path, run_id: str, token: str, user: Optional[str] = None) -> str:
    """Write `runs/<run>/telegram/relay-bind/allowed-bot.json` (mode 0600, no link followed, handed to the container user when the caller is root) for `token`; the bot's id. The relay reads
    the file again on every request, so a relay that is up already picks it up. A second call replaces the first: a run has one test bot."""
    document = bot_document(token)
    write_in_run(root, run_id, (SURFACE, BIND_FOLDER), BIND_NAME, (json.dumps(document, sort_keys=True) + "\n").encode("utf-8"), 0o600, owner=user if user is not None else provision.unprivileged_user())
    return document["bot_id"]


def unbind_bot(root: Path, run_id: str) -> None:
    remove_in_run(root, run_id, (SURFACE, BIND_FOLDER), BIND_NAME)


def bound_bot(root: Path, run_id: str) -> Optional[str]:
    """The id of the bot the relay's file holds now, or None."""
    try:
        data = read_in_run(root, run_id, (SURFACE, BIND_FOLDER), BIND_NAME, 4096)
        document = json.loads(data.decode("utf-8")) if data is not None else None
    except (ValueError, UnicodeDecodeError):
        return None
    return document.get("bot_id") if isinstance(document, dict) and document.get("schema") == BOT_SCHEMA and isinstance(document.get("bot_id"), str) else None


# ---------------------------------------------------------------- docker, through the patchable runner

class Ctx:
    def __init__(self, root: Path, run_id: str, environ: Mapping[str, str]) -> None:
        self.root = root
        self.run_id = run_id
        self.environ = environ
        self.name = provision.tgrelay_name(run_id)

    def ask(self, argv: Sequence[str], timeout: float = 60.0) -> Tuple[int, str, str]:
        return RUNNER(list(argv), env=provision._env(self.environ), cwd=str(self.root), timeout=timeout)


def _brief(err: str) -> str:
    return publish._brief(err)


def _inspect(ctx: Ctx, name: str) -> Optional[dict]:
    code, out, _err = ctx.ask(["docker", "inspect", name])
    if code != 0:
        return None
    try:
        described = json.loads(out)[0]
    except (ValueError, LookupError, TypeError):
        return None
    return described if isinstance(described, dict) else None


def _owned(described: Mapping[str, Any], run_id: str) -> bool:
    return publish._label(described) == run_id


def _running(described: Optional[Mapping[str, Any]]) -> bool:
    state = described.get("State") if isinstance(described, dict) else None
    return isinstance(state, dict) and state.get("Running") is True


def _joined(described: Mapping[str, Any]) -> Dict[str, dict]:
    settings = described.get("NetworkSettings") if isinstance(described.get("NetworkSettings"), dict) else {}
    joined = settings.get("Networks") if isinstance(settings.get("Networks"), dict) else {}
    return {str(k): (v if isinstance(v, dict) else {}) for k, v in joined.items()}


def _network(ctx: Ctx, name: str) -> Optional[dict]:
    code, out, _err = ctx.ask(["docker", "network", "inspect", name])
    if code != 0:
        return None
    try:
        described = json.loads(out)[0]
    except (ValueError, LookupError, TypeError):
        return None
    return described if isinstance(described, dict) else None


def _create_network(ctx: Ctx, side: str) -> dict:
    """Create one of the relay's networks, then check it is this run's, and (the internal side) internal and gateway-isolated, as a publisher checks a project network. A network that is there
    already must pass the same check (a repeated `up` after a half-done one)."""
    name = provision.tg_network_name(ctx.run_id, side)
    code, _out, err = ctx.ask(create_network_argv(ctx.run_id, side))
    described = _network(ctx, name)
    if code != 0 and described is None:
        raise Stop(4, "cannot create the network %s: %s" % (name, _brief(err)))
    labels = described.get("Labels") if isinstance(described, dict) and isinstance(described.get("Labels"), dict) else {}
    if described is None or described.get("Name") != name or labels.get(provision.RUN_LABEL) != ctx.run_id:
        raise Stop(4, "the network %s exists and is not this run's" % name)
    if side == "in":
        problem = publish.network_problem(described, name, ctx.run_id)
        if problem is not None:
            raise Stop(4, "refused: the network %s %s" % (name, problem))
    elif described.get("Internal") or described.get("Driver") != "bridge":
        raise Stop(4, "refused: the network %s is not the plain bridge the relay's outbound side is" % name)
    return described


def _remove_container(ctx: Ctx) -> bool:
    """Stop and remove the relay container, and only after its label says it is this run's. True when it is gone afterwards (confirmed by a new `inspect`)."""
    described = _inspect(ctx, ctx.name)
    if described is None:
        return True
    if not _owned(described, ctx.run_id):
        warn("%s does not carry this run's label; it is left in place" % ctx.name)
        return False
    ctx.ask(["docker", "stop", "--time", str(STOP_SECONDS), ctx.name], STOP_SECONDS + 30.0)       # a clean stop: the relay closes its logs
    code, _out, err = ctx.ask(["docker", "rm", "-f", ctx.name])
    if code != 0:
        warn("cannot remove %s: %s" % (ctx.name, _brief(err)))
    return _inspect(ctx, ctx.name) is None


def _remove_networks(ctx: Ctx) -> List[str]:
    """Remove the relay's own networks (each only when it carries this run's label); the names that are still there afterwards."""
    left = []
    for side in ("in", "out"):
        name = provision.tg_network_name(ctx.run_id, side)
        described = _network(ctx, name)
        if described is None:
            continue
        labels = described.get("Labels") if isinstance(described.get("Labels"), dict) else {}
        if labels.get(provision.RUN_LABEL) != ctx.run_id:
            warn("the network %s does not carry this run's label; it is left in place" % name)
            left.append(name)
            continue
        code, _out, err = ctx.ask(["docker", "network", "rm", name])
        if code != 0:
            warn("cannot remove the network %s: %s" % (name, _brief(err)))
        if _network(ctx, name) is not None:
            left.append(name)
    return left


def _state(ctx: Ctx) -> Optional[dict]:
    data = read_in_run(ctx.root, ctx.run_id, (SURFACE,), STATE_NAME)
    if data is None:
        return None
    try:
        state = loads_bounded(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Stop(5, "%s is not valid JSON" % STATE_NAME)
    if not isinstance(state, dict) or state.get("schema") != STATE_SCHEMA or state.get("mode") not in MODES:
        raise Stop(5, "%s is not a relay state file" % STATE_NAME)
    return state


def _show(argv: Sequence[str]) -> None:
    sys.stdout.write(json.dumps(list(argv)) + "\n")


def _image_or_stop(ctx: Ctx, lock: dict) -> None:
    if not image_present(ctx.root, provision.FORWARDER_TOOL, lock, ctx.environ, RUNNER):
        raise Stop(4, "the %s image is not on this machine (run provision.py install --tool %s; the human must agree)" % (provision.FORWARDER_TOOL, provision.FORWARDER_TOOL))


# ---------------------------------------------------------------- commands

def cmd_up(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    ctx = Ctx(root, args.run, environ)
    mode = args.mode
    env_name = args.env_name if args.env_name is not None else DEFAULT_ENV_NAME
    try:
        check_env_name(env_name)
        override = override_text(args.service, env_name) if args.service is not None else None
    except ValueError as exc:
        raise Stop(2, str(exc))
    lock = cmdkit.lock_or_stop()
    user = provision.unprivileged_user()
    code_folder = run_dir / "sandbox" / CODE_FOLDER
    sources = {name: run_dir / SURFACE / name for name in log_files(mode)}
    bind_folder = run_dir / SURFACE / BIND_FOLDER if mode == "forward" else None
    placeholder = "<the subnet of %s, read after the network is created>" % provision.tg_network_name(args.run, "in") if mode == "forward" else None
    try:
        command = relay_argv(args.run, mode, lock, code_folder, sources, user, bind_folder, placeholder, dry_run=True)       # the early check, and what a dry run shows: no folder is made yet
    except ValueError as exc:
        raise Stop(2, plain_text(str(exc), 300))
    sides = ("in", "out") if mode == "forward" else ("in",)
    if args.dry_run:
        for side in sides:
            _show(create_network_argv(args.run, side))
        _show(command)
        if mode == "forward":
            _show(provision.connect_argv(provision.tg_network_name(args.run, "out"), ctx.name, alias=ALIAS))
        return 0
    try:
        publish.refuse_remote_engine(root, RUNNER)
    except publish.PublishError as exc:
        raise Stop(4, str(exc))
    _image_or_stop(ctx, lock)
    if _inspect(ctx, ctx.name) is not None or _state(ctx) is not None:
        raise Stop(2, "this run's relay is already up (or half down): run `tg_relay.py down --run %s` first" % args.run)
    for name in ("relay_server.py", "test-dcs.json"):
        if not (ASSETS / name).is_file():
            raise Stop(5, "%s is missing from the plugin" % name)
    try:
        write_in_run(root, args.run, ("sandbox", CODE_FOLDER), SERVER_NAME, (ASSETS / SERVER_NAME).read_bytes())
        write_in_run(root, args.run, ("sandbox", CODE_FOLDER), PINS_NAME, (ASSETS / PINS_NAME).read_bytes())
        for name in sources:
            prepare_log(root, args.run, name, user)
        if mode == "forward":
            os.close(_open_folder(root, args.run, SURFACE, BIND_FOLDER))       # the folder is mounted read-only, so it must be there; the file in it comes with `allow-bot`
            supplied = environ.get(DEFAULT_TOKEN_ENV)
            if supplied and _TOKEN_RE.fullmatch(supplied) is not None:           # a token the owner already gave: that bot is the run's (a file of this run's earlier session is kept otherwise: `down` removes it)
                bind_bot(root, args.run, supplied, user)
    except ValueError as exc:
        raise Stop(5, "cannot prepare the relay's folders: %s" % plain_text(str(exc), 200))
    started = False
    try:
        subnet = None
        for side in sides:
            described = _create_network(ctx, side)
            if side == "in" and mode == "forward":
                try:
                    subnet = socks_subnet_of(described)             # SOCKS listens inside this subnet or the relay does not start
                except ValueError as exc:
                    raise Stop(4, "refused: the network %s: %s" % (provision.tg_network_name(args.run, "in"), plain_text(str(exc), 160)))
        try:
            command = relay_argv(args.run, mode, lock, code_folder, sources, user, bind_folder, subnet)     # the folders are made above: every source exists now (forward mode adds the subnet it read)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 300))
        code, _out, err = ctx.ask(command, 120.0)
        if code != 0:
            raise Stop(4, "cannot start the relay: %s" % _brief(err))
        started = True
        for _ in range(START_POLLS):
            SLEEP(0.5)
            if _running(_inspect(ctx, ctx.name)):
                break
        else:
            raise Stop(4, "the relay did not stay up (docker logs %s shows why)" % ctx.name)
        if mode == "forward":
            code, _out, err = ctx.ask(provision.connect_argv(provision.tg_network_name(args.run, "out"), ctx.name, alias=ALIAS))
            if code != 0:
                raise Stop(4, "cannot join the relay to %s: %s" % (provision.tg_network_name(args.run, "out"), _brief(err)))
        try:
            ledger_note(root, args.run, {"telegram_relay": "up", "mode": mode, "service": args.service, "env_name": env_name if override is not None else None}, surface=None)
        except LedgerNoteError as exc:
            if mode == "forward":              # the only infrastructure container that reaches the internet is never up without its note: removed below
                raise Stop(5, "the relay is not left running without a ledger note: %s" % plain_text(exc.message, 200))
            warn("the ledger note could not be written")
        state = {"schema": STATE_SCHEMA, "run": args.run, "mode": mode, "container": ctx.name, "http_port": HTTP_PORT, "socks_port": SOCKS_PORT, "alias": ALIAS,
                 "api_root": api_root(), "env_name": env_name if override is not None else None, "service": args.service,
                 "networks": [provision.tg_network_name(args.run, side) for side in sides], "logs": list(sources), "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        write_in_run(root, args.run, (SURFACE,), STATE_NAME, (json.dumps(state, indent=2) + "\n").encode("utf-8"), 0o644)
        if override is not None:
            write_in_run(root, args.run, (SURFACE,), OVERRIDE_NAME, override.encode("utf-8"), 0o644)
    except BaseException as failure:
        gone = _remove_container(ctx) if started else True
        left = _remove_networks(ctx) if gone else [provision.tg_network_name(args.run, side) for side in sides]
        if not gone or left:                 # the unwind left an object of this run behind (the only container with a route out, in forward mode): said, and not hidden behind the first failure
            what = ([ctx.name] if not gone else []) + left
            first = failure.message if isinstance(failure, Stop) else type(failure).__name__
            warn("the failed start could not be undone: %s of this run %s still there (remove them by the run label %s=%s; `tg_relay.py down --run %s` tries again)"
                 % (", ".join(what), "is" if len(what) == 1 else "are", provision.RUN_LABEL, args.run, args.run))
            raise Stop(4, "%s (first failure: %s)" % ("the relay could not be removed after a failed start" if not gone else "the relay's networks could not be removed after a failed start",
                                                       plain_text(first, 160))) from failure
        raise
    sys.stdout.write("relay up: %s mode, api root %s%s\n" % (mode, api_root(), "; override %s/%s" % (SURFACE, OVERRIDE_NAME) if override is not None else ""))
    return 0


def _project_networks(ctx: Ctx) -> List[str]:
    """The networks of the run's Compose project that the relay may join: those Compose made (its project label, an explicit `name:` included), without the run's own routes (scan, publish, egress, MobSF, the relay's)."""
    code, out, err = ctx.ask(["docker", "network", "ls", "--filter", "label=%s=%s" % (publish.COMPOSE_PROJECT_LABEL, sandbox.project_name(ctx.run_id)), "--format", "{{.Name}}"])
    if code != 0:
        raise Stop(4, "cannot list the project's networks: %s" % _brief(err))
    found = []
    for name in (out or "").split():
        if _NET_NAME_RE.fullmatch(name) is None:
            raise Stop(4, "refused: a network of the project has a name the relay does not join: %s" % plain_text(name, 60))
        if not any(pattern.fullmatch(name) for pattern in _RESERVED_SUFFIXES):
            found.append(name)
    return found


def _alias_taken(ctx: Ctx, network: Mapping[str, Any], name: str) -> Optional[str]:
    """The name of another container on this network that answers to `tgrelay` (a service with that name, or an alias of that name): the bot would reach it as often as the relay."""
    members = network.get("Containers") if isinstance(network.get("Containers"), dict) else {}
    for ident, entry in members.items():
        other = _inspect(ctx, str(ident))
        if other is None or str(other.get("Name") or "").lstrip("/") == ctx.name:
            continue
        aliases = _joined(other).get(name, {}).get("Aliases") or []
        if ALIAS in aliases or str((entry or {}).get("Name") or "") == ALIAS or str(other.get("Name") or "").lstrip("/") == ALIAS:
            return plain_text(str((entry or {}).get("Name") or ident), 60)
    return None


def cmd_attach(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    ctx = Ctx(root, args.run, environ)
    state = _state(ctx)
    described = _inspect(ctx, ctx.name)
    if state is None or described is None or not _owned(described, args.run) or not _running(described):
        raise Stop(4, "this run's relay is not up: run `tg_relay.py up --run %s` first" % args.run)
    names = _project_networks(ctx)
    if not names:
        raise Stop(4, "the project has no network yet: run `sandbox.py up` first")
    already = _joined(described)
    done: List[str] = []
    for name in names:
        network = _network(ctx, name)
        problem = publish.network_problem(network, name, args.run)
        if problem is not None:
            raise Stop(4, "refused: the network %s %s" % (plain_text(name, 80), problem))
        taken = _alias_taken(ctx, network or {}, name)
        if taken is not None:
            raise Stop(4, "refused: %s on the network %s already answers to %s" % (taken, plain_text(name, 80), ALIAS))
        here = already.get(name)
        if here is not None and ALIAS in (here.get("Aliases") or []):
            done.append(name)
            continue
        if here is not None:
            code, _out, err = ctx.ask(provision.disconnect_argv(name, ctx.name))
            if code != 0:
                raise Stop(4, "cannot rejoin %s to %s: %s" % (ctx.name, plain_text(name, 80), _brief(err)))
        code, _out, err = ctx.ask(provision.connect_argv(name, ctx.name, alias=ALIAS))
        if code != 0 and "already exists" not in (err or "").lower():
            raise Stop(4, "cannot join %s to %s: %s" % (ctx.name, plain_text(name, 80), _brief(err)))
        done.append(name)
    sys.stdout.write(json.dumps({"attached": done, "alias": ALIAS, "api_root": api_root()}) + "\n")
    return 0


def detach(ctx: Ctx) -> List[str]:
    """Take the relay off every network of the run that is not its own `tg_in` and `tg_out`; the networks it left. Nothing when the relay is not there or is not this run's."""
    described = _inspect(ctx, ctx.name)
    if described is None or not _owned(described, ctx.run_id):
        return []
    own = {provision.tg_network_name(ctx.run_id, "in"), provision.tg_network_name(ctx.run_id, "out")}
    left = []
    for name in _joined(described):
        if name in own:
            continue
        code, _out, err = ctx.ask(provision.disconnect_argv(name, ctx.name))
        if code != 0:
            raise Stop(4, "cannot take %s off %s: %s" % (ctx.name, plain_text(name, 80), _brief(err)))
        left.append(name)
    return left


def cmd_detach(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    sys.stdout.write(json.dumps({"detached": detach(Ctx(root, args.run, environ))}) + "\n")
    return 0


def cmd_status(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    ctx = Ctx(root, args.run, environ)
    state = _state(ctx)
    described = _inspect(ctx, ctx.name)
    own = {provision.tg_network_name(args.run, "in"), provision.tg_network_name(args.run, "out")}
    report: Dict[str, Any] = {"run": args.run, "up": state is not None, "container": "absent", "mode": state["mode"] if state else None,
                              "api_root": api_root() if state else None, "networks": [], "attached": [], "logs": {},
                              "bot_allowed": bound_bot(root, args.run) is not None if state and state.get("mode") == "forward" else None}
    if described is not None:
        report["container"] = ("running" if _running(described) else "stopped") if _owned(described, args.run) else "not-this-run's"
        joined = _joined(described)
        report["networks"] = sorted(n for n in joined if n in own)
        report["attached"] = sorted(n for n in joined if n not in own)
    for name in ((state or {}).get("logs") or []):
        if isinstance(name, str) and name in (RECORDED_NAME, REFUSED_NAME):
            report["logs"][name] = read_log_state(run_dir_of(root, args.run) / SURFACE / name)
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return 0


def cmd_allow_bot(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    ctx = Ctx(root, args.run, environ)
    state = _state(ctx)
    if state is None or state.get("mode") != "forward":
        raise Stop(4, "this run has no forward relay: run `tg_relay.py up --run %s --mode forward` first (a record relay forwards nothing and needs no bot)" % args.run)
    try:
        if args.clear:
            unbind_bot(root, args.run)
            sys.stdout.write("the relay forwards no bot now: every Bot API path is refused\n")
            return 0
        name = check_token_env_name(args.token_env if args.token_env is not None else DEFAULT_TOKEN_ENV)
    except ValueError as exc:
        raise Stop(2, plain_text(str(exc), 200))
    token = environ.get(name)
    if not token:
        raise Stop(4, "%s is not set: the test bot's token is read from the environment, by that name" % name)
    try:
        bot_id = bind_bot(root, args.run, token)
    except ValueError as exc:
        raise Stop(2, "%s is %s" % (name, plain_text(str(exc), 120)))
    try:
        ledger_note(root, args.run, {"telegram_relay": "allow-bot"}, surface=None)
    except Exception:
        warn("the ledger note could not be written")
    sys.stdout.write("the relay forwards the run's test bot (id %s) and no other token\n" % bot_id)
    return 0


def run_dir_of(root: Path, run_id: str) -> Path:
    return Path(os.path.abspath(str(paths.run_dir(root, run_id))))


def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    ctx = Ctx(root, args.run, environ)
    gone = _remove_container(ctx)
    left = _remove_networks(ctx) if gone else [provision.tg_network_name(args.run, side) for side in ("in", "out")]
    if not gone:
        raise Stop(4, "the relay container %s could not be removed or is not this run's: its state is kept" % ctx.name)
    if left:
        raise Stop(4, "the network(s) %s could not be removed (another container is still on them, such as the test user's `qa-%s-tguser`): the state is kept" % (", ".join(left), args.run))
    for parts, name in (((SURFACE,), STATE_NAME), ((SURFACE,), OVERRIDE_NAME), (("sandbox", CODE_FOLDER), SERVER_NAME), (("sandbox", CODE_FOLDER), PINS_NAME), ((SURFACE, BIND_FOLDER), BIND_NAME)):
        remove_in_run(root, args.run, parts, name)       # only now: the objects are confirmed gone; the logs stay as evidence
    try:
        ledger_note(root, args.run, {"telegram_relay": "down"}, surface=None)
    except Exception:
        warn("the ledger note could not be written")
    sys.stdout.write("relay down\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_relay.py", allow_abbrev=False,
                                     description="The Telegram relay of a run: test-path Bot API calls and SOCKS5 to the pinned test data centres, nothing else.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("up", help="create the networks, start the relay and write the override file", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--mode", choices=MODES, default="forward", help="forward (default): the Bot API and the test data centres; record: a fake Bot API that logs the bot's calls, no route out")
    p.add_argument("--service", help="the Compose service of the bot: writes relay.override.yml, which sets one variable of that service")
    p.add_argument("--env-name", help="the variable that holds the Bot API root (default %s)" % DEFAULT_ENV_NAME)
    p.add_argument("--dry-run", action="store_true", help="print the docker commands (one JSON list per line) and change nothing")
    p.set_defaults(func=cmd_up)
    p = sub.add_parser("allow-bot", help="tell the forward relay which test bot is the run's: its token is read from the environment, by name", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--token-env", help="the variable that holds the bot token (default %s; a name starts with TG_TEST_ or QA_)" % DEFAULT_TOKEN_ENV)
    p.add_argument("--clear", action="store_true", help="forward no bot: every Bot API path is refused again")
    p.set_defaults(func=cmd_allow_bot)
    for name, func, text in (("attach", cmd_attach, "join the relay to every internal network of the project, as `tgrelay` (idempotent)"),
                             ("detach", cmd_detach, "take the relay off the project's networks (keeps its own)"),
                             ("status", cmd_status, "the relay container, its networks and the state of its logs"),
                             ("down", cmd_down, "remove the relay and its networks, then clear its state")):
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.add_argument("--run", required=True)
        p.set_defaults(func=func)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
