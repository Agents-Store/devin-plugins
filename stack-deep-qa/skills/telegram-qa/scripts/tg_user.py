"""The `~~tg-user` driver of the public core: one operation as a Telegram TEST account, through the guard.

    tg_user.py op --run R --target bot:@NAME --role a|b --op OP [--json -] [--dry-run]
    tg_user.py describe

`op` is class `mutate` for the one bot of the confirmed scope: it builds ONE guard command (`qa_guard.py run --target bot:@NAME --class mutate --surface telegram -- python3 tg_user.py exec ...`, the one
door: scope, class, rate limit, ledger) and prints what the child wrote. The arguments of the operation never travel on a command line (PF-17): they are a JSON object that `--json -` reads from standard input
or that already stands in `runs/<run>/telegram/user/io/args.json` (mode 0600, a plain file, written by the caller), and the plugin removes the file when the operation is over. Argv carries only the
operation and the role. The operations are the contract in `references/tg-user-contract.md`; their results are JSON, and an error is `{error: flood_wait | unsupported | timeout | not_in_scope |
forbidden_tool, wait_seconds?}`.

`exec` is what the guard starts; it is no command to start by hand (it stops 4 unless SOME process holds the run's driver lock, which `op` does; a `flock` held by hand would satisfy that check, so the lock check is no guard: the hook that denies a hand start and the `qa_guard.Judge` check that `exec` makes are the real ones). One operation of a run runs at a time (`run_lock`, `user/driver.lock`). It re-checks the scope, the confirmation and the approvals through `qa_guard.Judge` (read-only) and refuses to send without them (a hand
start is also denied by the hook and read as `mutate` by the gate: `tools.TG_EXEC_CLASS`), then runs the driver (`assets/telegram/tg_driver.py`) in `qa-<run>-tguser`: the pinned `python-slim` image, a
non-root user, a read-only root, no capability, the `telethon` site and the driver mounted read-only, the session read-only, the network `qa-<run>_tg_in` and nothing else (SOCKS5 through `tgrelay`). The two
credentials of the test application, `TG_TEST_API_ID` and `TG_TEST_API_HASH`, reach it by name. The container is removed (a confirmed `docker rm`) before the result is read.

The public driver reaches the Telegram TEST environment only: a bot target whose `env` is not `local` is refused with exit 4 (production is blocked by the public core), before the guard is asked. A
private driver bound for `production` is selected by `pick_driver` (the first driver whose `describe.environments` holds the target's environment, the plugin's own first).

What is kept: `runs/<run>/telegram/user/ops/<n>/result.json` and one line of `user/transcript.jsonl` (`deep-qa/tg-transcript@1`) per operation. Telegram text is hostile: bounded, cut by `termtext.clean`,
masked on the parsed form, and PURGED after the report (`tg_purge.py`), except the evidence of confirmed findings. Exit codes: 0 a result was written (read its `error`), 2 usage, 3 / 4 / 124 / 125 the guard
did not run it or the plugin refused, 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts", _HERE.parent / "assets" / "telegram"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import GUARD_CODES, GUARD_SLACK, guarded, loads_bounded, paths, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import importkit  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import scanrun  # noqa: E402
import termtext  # noqa: E402
import tg_cmd  # noqa: E402
import tg_driver  # noqa: E402
import tg_relay  # noqa: E402

RUNNER: Any = None                    # patchable: runner(argv, *, env, cwd, timeout) -> (code, out, err); None is `provision.RUNNER`
CLOCK = time.time
SLEEP = time.sleep                    # patchable: the wait that keeps one message a second to a chat
LOCK_SLEEP = time.sleep               # patchable: the wait between two tries of the run's driver lock
MONOTONIC = time.monotonic
LOCK_WAIT = 120.0                     # seconds a second operation of the run waits for the first before it refuses
LOCK_NAME = "driver.lock"

SURFACE = "telegram"
SCANNER = "telethon"                  # the scanner note name (PF-34)
CLASS = "mutate"                      # every Telegram send, for the one bot
TOOL = "tg-user"                      # the `deep-qa.tool` label of the driver container
USER_FOLDER = "user"                  # runs/<run>/telegram/user/
IO_FOLDER = "io"                      # .../user/io/: the one folder the container may write (args.json is read, result.json written)
DRIVER_FOLDER = "driver"              # .../user/driver/: the driver and the DC table as they were when the operation ran, mounted read-only
OPS_FOLDER = "ops"                    # .../user/ops/<n>/result.json
ARGS_NAME = "args.json"
RESULT_NAME = "result.json"
TRANSCRIPT_NAME = "transcript.jsonl"
PACE_NAME = "pace.json"
ACCOUNTS_NAME = "accounts.json"       # written by tg_accounts.py: the roles that have a session
TRANSCRIPT_SCHEMA = "deep-qa/tg-transcript@1"
RESULT_SCHEMA = "deep-qa/tg-user-result@1"
ACCOUNTS_SCHEMA = "deep-qa/tg-accounts@1"
ROLES = ("a", "b")
OPS = tuple(op for op in tg_driver.CONTRACT_OPS if op != "describe")
IO_MOUNT, DRIVER_MOUNT, SESSION_MOUNT, SITE_MOUNT = "/io", "/driver", "/session", "/site"
SESSION_SUFFIX = ".session"
SITE_NAME = "telethon"
MAX_ARGS_BYTES = 64 * 1024
MAX_RESULT_BYTES = 512 * 1024
MAX_TEXT = 4096
MAX_ITEMS = 50
TRANSCRIPT_CAP = 8 * 1024 * 1024      # the transcript stops growing here (an operation is then still answered, and says it was not recorded)
DEFAULT_TIMEOUT = 120.0
MAX_TIMEOUT = 600.0
MEMORY, CPUS = "512m", "1"
STEPS = ("setup", "control", "probe", "recheck")
START_KINDS = ("len64", "len65", "empty", "repeated", "foreign-id", "spent-token")
CANARY_KINDS = ("text", "caption", "start", "callback_data", "inline_query", "file_name", "profile")
ENVIRONMENT_OF = {"local": "test"}    # a bot target of env `local` is the Telegram test environment; any other env is production Telegram

_NAME_RE = re.compile(r"@?[A-Za-z][A-Za-z0-9_]{2,31}", re.ASCII)
_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}", re.ASCII)
_HEX16_RE = re.compile(r"[0-9a-f]{16}", re.ASCII)
_FILE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)

# the keys of each operation's arguments: name -> (type, required). Bookkeeping that is not sent lives under `ctx` (`CTX_KEYS`).
ARG_SPECS: Dict[str, Dict[str, Tuple[str, bool]]] = {
    "open_dialog": {"bot": ("name", True), "start_param": ("str", False)},
    "send_text": {"chat": ("name", True), "text": ("str", False), "reply_to": ("int", False)},
    "press_button": {"chat": ("name", True), "message_id": ("int", True), "by": ("by", True), "value": ("str", True)},
    "read_last": {"chat": ("name", True), "n": ("int", False)},
    "wait_reply": {"chat": ("name", True), "after_message_id": ("int", True), "timeout_s": ("int", False), "count": ("int", False)},
    "upload_file": {"chat": ("name", True), "path": ("file", True), "kind": ("kind", False), "caption": ("str", False)},
    "read_entities": {"chat": ("name", True), "message_id": ("int", True)},
    "inline_query": {"bot": ("name", True), "query": ("str", False)},
}
CTX_KEYS = ("case", "step", "marker", "owner", "before_sha", "repeat_of", "clean_state", "canary", "start_param_kind")
TEXT_FIELD = {"send_text": "text", "open_dialog": "start_param", "press_button": "value", "upload_file": "caption", "inline_query": "query"}      # where a canary of the context is put


# ---------------------------------------------------------------- run-time payloads: canaries and start parameters (nothing is stored)

def nonce_of(run_id: str) -> str:
    """The 8 hex digits that mark every payload of one run, taken from the run id (`paths.RUN_ID_RE`)."""
    if not isinstance(run_id, str) or re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{4}", run_id) is None:
        raise ValueError("invalid run id")
    return hashlib.sha256(("tg-user|" + run_id).encode("ascii")).hexdigest()[:8]


def canary_specs(run_id: str, kind: str) -> List[Dict[str, Any]]:
    """The handler-injection canaries of one run for a field `kind` (`CANARY_KINDS`), each `{id, text, expect, evaluated?}`. A canary is harmless: it can only SHOW that the bot evaluated or
    echoed its input. `expect` is how the importer reads the reply: `eval` (`evaluated` appears in the reply to the canary and not in the reply to a plain control, and the unevaluated text does not
    stand in for it), `error` (the reply carries a database or template error that the control's does not) or `silent` (the control is answered, the canary is not). Every string is joined here from
    fragments and the run's nonce; none is stored."""
    if kind not in CANARY_KINDS:
        raise ValueError("a canary is for one of %s" % ", ".join(CANARY_KINDS))
    n = nonce_of(run_id)
    tag = "QA" + n                                                             # joined here: the marker of this run
    specs = [
        {"id": "quote", "text": tag + "'" + '"' + "--", "expect": "error"},                                          # a quote and a comment pair
        {"id": "curly", "text": "{" + "{7*7}" + "}" + tag, "expect": "eval", "evaluated": "49" + tag},              # joined here: a template expression
        {"id": "dollar", "text": "$" + "{7*7}" + tag, "expect": "eval", "evaluated": "49" + tag},                   # joined here: another template expression
        {"id": "shell", "text": "$" + "(printf %s AB)" + "CD" + n, "expect": "eval", "evaluated": "ABCD" + n},      # joined here: a substitution whose output is only a marker
        {"id": "html", "text": "<" + "b>" + tag + "<" + "i>", "expect": "silent"},                                  # unclosed markup: a bot that echoes it unescaped under an HTML parse mode goes silent
    ]
    if kind == "file_name":
        for spec in specs:
            spec["text"] = re.sub(r"[^A-Za-z0-9._{}$()'-]", "_", spec["text"])[:90] + ".txt"
    return specs


def canaries(run_id: str, kind: str) -> List[str]:
    """The canary texts of one run for a field `kind`: text, caption, `/start` argument, raw `callback_data`, inline query, file name and the account's profile name. Assembled at run time."""
    return [spec["text"] for spec in canary_specs(run_id, kind)]


def start_param_specs(run_id: str) -> List[Dict[str, str]]:
    """The `/start` parameters of one run, each `{kind, value}` in the order of `START_KINDS`: 64 characters of `A-Za-z0-9_-` (the limit), 65, none, the same value twice, another user's id (a number the
    caller replaces with a real one) and a one-time token the caller has already spent (it replaces the value with its own). Built from the run's nonce."""
    n = nonce_of(run_id)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
    body = (n + "".join(alphabet[(int(n, 16) + 7 * i) % 64] for i in range(80)))
    sixty_four = body[:64]
    return [{"kind": "len64", "value": sixty_four}, {"kind": "len65", "value": body[:65]}, {"kind": "empty", "value": ""},
            {"kind": "repeated", "value": (n + "-ref") + " " + (n + "-ref")}, {"kind": "foreign-id", "value": "7" + str(int(n, 16))[:8]},
            {"kind": "spent-token", "value": "tok_" + n}]


def start_params(run_id: str) -> List[str]:
    return [spec["value"] for spec in start_param_specs(run_id)]


# ---------------------------------------------------------------- driver selection (PF-18)

def telegram_environment(target_env: str) -> str:
    """The Telegram environment a bot target lives in: `test` for a target of env `local`, `production` for any other."""
    return ENVIRONMENT_OF.get(target_env, "production")


def own_describe() -> Dict[str, Any]:
    return tg_driver.describe()


def drivers_for(bound: Sequence[Mapping[str, Any]] = ()) -> List[Mapping[str, Any]]:
    """The chain of `~~tg-user` in the order it is asked (PF-18): the plugin's own `describe()` first, then every driver the user bound, in the order bound."""
    return [own_describe(), *bound]


def pick_driver(environment: str, drivers: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """The first driver whose `describe.environments` holds `environment`. None when no driver holds it. A driver that declares no list holds nothing. Build `drivers` with `drivers_for`, so that the
    plugin's own driver is asked first."""
    for driver in drivers:
        envs = driver.get("environments") if isinstance(driver, Mapping) else None
        if isinstance(envs, list) and environment in envs:
            return driver
    return None


def select_driver(environment: str, bound: Sequence[Mapping[str, Any]] = ()) -> Optional[Mapping[str, Any]]:
    """`pick_driver` over `drivers_for(bound)`: the one place `op` and `exec` choose a driver."""
    return pick_driver(environment, drivers_for(bound))


# ---------------------------------------------------------------- the arguments file

def _check_value(kind: str, value: Any, key: str) -> Any:
    if kind == "name":
        if not isinstance(value, str) or _NAME_RE.fullmatch(value) is None:
            raise ValueError("%s is a Telegram username" % key)
        return value
    if kind == "str":
        if not isinstance(value, str) or len(value) > MAX_TEXT:
            raise ValueError("%s is text of at most %d characters" % (key, MAX_TEXT))
        return value
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2 ** 40:
            raise ValueError("%s is a whole number" % key)
        return value
    if kind == "by":
        if value not in ("text", "data"):
            raise ValueError("by is text or data")
        return value
    if kind == "kind":
        if value not in ("file", "photo", "voice", "document"):
            raise ValueError("kind is file, photo, voice or document")
        return value
    if kind == "file":
        if not isinstance(value, str) or _FILE_RE.fullmatch(value) is None:
            raise ValueError("path is the name of a file staged in the run's io/files folder")
        return value
    raise ValueError("unknown argument type")


def check_ctx(ctx: Any) -> Dict[str, Any]:
    """The bookkeeping of a step (what the importer needs to judge it), typed and bounded; ValueError for anything else. It is never sent to Telegram."""
    if ctx is None:
        return {}
    if not isinstance(ctx, dict) or set(ctx) - set(CTX_KEYS):
        raise ValueError("ctx holds only %s" % ", ".join(CTX_KEYS))
    out: Dict[str, Any] = {}
    for key, value in ctx.items():
        if key in ("case",):
            if not isinstance(value, str) or _ID_RE.fullmatch(value) is None:
                raise ValueError("ctx.case is a short id of lower-case letters, digits and dashes")
        elif key == "step":
            if value not in STEPS:
                raise ValueError("ctx.step is one of %s" % ", ".join(STEPS))
        elif key == "marker":
            if not isinstance(value, str) or not 4 <= len(value) <= 200:
                raise ValueError("ctx.marker is text of 4 to 200 characters")
        elif key == "owner":
            if value not in ROLES:
                raise ValueError("ctx.owner is a role")
        elif key == "before_sha":
            if not isinstance(value, str) or _HEX16_RE.fullmatch(value) is None:
                raise ValueError("ctx.before_sha is 16 hex digits")
        elif key == "repeat_of":
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10 ** 9:
                raise ValueError("ctx.repeat_of is an operation number")
        elif key == "clean_state":
            if not isinstance(value, bool):
                raise ValueError("ctx.clean_state is true or false")
        elif key == "canary":
            if (not isinstance(value, dict) or set(value) - {"kind", "id"} or value.get("kind") not in CANARY_KINDS
                    or not isinstance(value.get("id"), str) or _ID_RE.fullmatch(value["id"]) is None):
                raise ValueError("ctx.canary is {kind, id} of a canary of this run")
        elif key == "start_param_kind":
            if value not in START_KINDS:
                raise ValueError("ctx.start_param_kind is one of %s" % ", ".join(START_KINDS))
        out[key] = value
    return out


def check_args(op: str, raw: Any, run_id: Optional[str] = None) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """`(arguments for the driver, ctx)` of one operation from the parsed args file. Unknown keys, a wrong type and a missing required key are ValueError (the message names the key, never a value).
    A `ctx.canary` fills the operation's text field (`TEXT_FIELD`) from this run's canary of that id, and a `ctx.start_param_kind` of `len64`, `len65`, `empty` or `repeated` fills `start_param`,
    when the caller gave none: the caller never has to carry a payload."""
    spec = ARG_SPECS.get(op)
    if spec is None:
        raise ValueError("%s is not an operation of the contract" % op)
    if not isinstance(raw, dict):
        raise ValueError("the args file is a JSON object")
    body = {k: v for k, v in raw.items() if k != "ctx"}
    unknown = set(body) - set(spec)
    if unknown:
        raise ValueError("%s takes only %s" % (op, ", ".join(sorted(spec))))
    out: Dict[str, Any] = {}
    for key, (kind, required) in spec.items():
        if key in body:
            out[key] = _check_value(kind, body[key], key)
        elif required:
            raise ValueError("%s needs %s" % (op, key))
    ctx = check_ctx(raw.get("ctx"))
    field = TEXT_FIELD.get(op)
    if run_id is not None and field is not None and field not in out:
        canary = ctx.get("canary")
        if canary is not None:
            found = [s for s in canary_specs(run_id, canary["kind"]) if s["id"] == canary["id"]]
            if not found:
                raise ValueError("ctx.canary names no canary of this run")
            out[field] = found[0]["text"]
            ctx["canary"] = dict(canary, expect=found[0]["expect"], **({"evaluated": found[0]["evaluated"]} if "evaluated" in found[0] else {}))
        elif op == "open_dialog" and ctx.get("start_param_kind") in ("len64", "len65", "empty", "repeated"):
            out[field] = [s for s in start_param_specs(run_id) if s["kind"] == ctx["start_param_kind"]][0]["value"]
    return out, ctx


def staged(root: Path, run_id: str) -> Path:
    return Path(os.path.abspath(str(root / ".deep-qa" / "runs" / run_id / SURFACE / USER_FOLDER)))


def read_args_file(root: Path, run_id: str) -> Dict[str, Any]:
    """The args file `runs/<run>/telegram/user/io/args.json`: a plain file (no link on the way, not a link), mode 0600 and no other bit, at most `MAX_ARGS_BYTES`, one JSON object. ValueError otherwise."""
    path = staged(root, run_id) / IO_FOLDER / ARGS_NAME
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        raise ValueError("there is no args file: pass --json - (standard input) or write runs/<run>/telegram/user/io/args.json with mode 0600") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("the args file is not a regular file")
    if info.st_mode & 0o077:
        raise ValueError("the args file holds message text and a test number: its mode must be 0600")
    data = tg_relay.read_in_run(root, run_id, (SURFACE, USER_FOLDER, IO_FOLDER), ARGS_NAME, MAX_ARGS_BYTES)
    if data is None:
        raise ValueError("there is no args file")
    try:
        value = loads_bounded(data.decode("utf-8"), 8)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("the args file is not JSON") from None
    if not isinstance(value, dict):
        raise ValueError("the args file is a JSON object")
    return value


def write_args_file(root: Path, run_id: str, data: bytes) -> None:
    tg_relay.write_in_run(root, run_id, (SURFACE, USER_FOLDER, IO_FOLDER), ARGS_NAME, data, 0o600)


def remove_args_file(root: Path, run_id: str) -> None:
    try:
        tg_relay.remove_in_run(root, run_id, (SURFACE, USER_FOLDER, IO_FOLDER), ARGS_NAME)
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- state: accounts and the driver's container

SESSION_DIR_PREFIX = "deep-qa-tg-"


def session_prefix(run_id: str) -> str:
    """The name a run's private session folder starts with: `deep-qa-tg-<run id>-` (`secret_file.make_private_dir` adds the random part). The folder is bound to its run by its name, so a state file cannot
    point one run at another run's sessions. ValueError for a string that is not a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "%s%s-" % (SESSION_DIR_PREFIX, run_id)


def check_session_dir(value: object, run_id: str) -> Path:
    """The private session folder `accounts.json` names, checked before it is mounted into a container: an absolute path of a real folder (no link) outside any `.deep-qa` folder, named as
    `secret_file.make_private_dir(session_prefix(run))` names it (so it belongs to THIS run: another run's folder is refused), owned by the caller and closed to everyone else (mode 0700).
    A state file that points anywhere else, or holds anything but a string, is not trusted: ValueError."""
    if not isinstance(value, str) or not value:
        raise ValueError("accounts.json names a session folder that tg_accounts.py did not make")
    path = Path(value)
    if not path.is_absolute() or not path.name.startswith(session_prefix(run_id)) or ".deep-qa" in path.parts or os.path.normpath(value) != value:
        raise ValueError("accounts.json names a session folder that tg_accounts.py did not make")
    try:
        info = os.lstat(str(path))
    except OSError:
        raise ValueError("the session folder is gone: run tg_accounts.py provision again") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("the session folder is not a private folder of this user (mode 0700, no link)")
    return path


def read_accounts(root: Path, run_id: str) -> Dict[str, Any]:
    """The accounts file `tg_accounts.py provision` wrote (`deep-qa/tg-accounts@1`): the roles that have a session and the private folder that holds the sessions. ValueError when it is missing."""
    data = tg_relay.read_in_run(root, run_id, (SURFACE, USER_FOLDER), ACCOUNTS_NAME)
    if data is None:
        raise ValueError("this run has no test account: run tg_accounts.py provision --run %s --role a first" % run_id)
    try:
        document = loads_bounded(data.decode("utf-8"), 8)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("accounts.json is not readable") from None
    if not isinstance(document, dict) or document.get("schema") != ACCOUNTS_SCHEMA or not isinstance(document.get("roles"), dict) or not isinstance(document.get("session_dir"), str):
        raise ValueError("accounts.json is not a %s document" % ACCOUNTS_SCHEMA)
    return document


def driver_argv(run_id: str, op: str, role: str, lock: dict, *, io_dir: Path, driver_dir: Path, session_file: Path, site: Path, chats: Sequence[str],
                session_mode: str = "ro", user: Optional[str] = None) -> List[str]:
    """The `docker run` command of one operation of the driver: `provision.docker_argv` for `python-slim` under `qa-<run>-tguser` on `qa-<run>_tg_in` alone, the driver and the `telethon` site read-only, the
    session FILE read-only (read-write only for `signup`; the private folder it lives in also holds the bot token, which the driver never sees), the io folder the one writable mount, the two credentials by NAME. `chats` are the usernames the driver may talk to (`QA_TG_CHATS`)."""
    if op not in tg_driver.CONTRACT_OPS and op not in tg_driver.ACCOUNT_OPS:
        raise ValueError("not an operation of the driver")
    if role not in ROLES:
        raise ValueError("a role is a or b")
    names = [c.lstrip("@") for c in chats]
    if not names or any(_NAME_RE.fullmatch(c) is None for c in names):
        raise ValueError("a chat is a Telegram username")
    mounts = [Mount(Path(driver_dir), DRIVER_MOUNT, "ro"), Mount(Path(site), SITE_MOUNT, "ro"), Mount(Path(session_file), "%s/%s%s" % (SESSION_MOUNT, role, SESSION_SUFFIX), session_mode),
              Mount(Path(io_dir), IO_MOUNT, "rw")]
    return provision.docker_argv(provision.FORWARDER_TOOL, ["-B", "%s/tg_driver.py" % DRIVER_MOUNT, op, role], lock=lock, network=provision.tg_network_name(run_id, "in"), mounts=mounts,
                                 env_names=("TG_TEST_API_ID", "TG_TEST_API_HASH"), env={"PYTHONPATH": SITE_MOUNT, "QA_TG_CHATS": ",".join(names)}, entrypoint="python3",
                                 labels={provision.RUN_LABEL: run_id, provision.TOOL_LABEL: TOOL}, name=provision.tguser_name(run_id), memory=MEMORY, cpus=CPUS,
                                 user=user if user is not None else provision.unprivileged_user())


def _runner() -> Any:
    return RUNNER if RUNNER is not None else provision.RUNNER


CHOWN = os.chown                      # patchable: hands a file to the container's user when the caller is root
EUID = os.geteuid                     # patchable: who the caller is


def hand_over(path: Path, user: Optional[str] = None) -> None:
    """When the caller is root the container runs as `provision.FALLBACK_USER` (never root), which could not read the args file, write its answer or open the session; the file or folder is handed to that
    user (`chown`, a link is never followed). A caller that is not root runs the container as itself and nothing changes hands."""
    if EUID() != 0:
        return
    uid, gid = (int(part) for part in (user if user is not None else provision.unprivileged_user()).split(":"))
    CHOWN(str(path), uid, gid, follow_symlinks=False)


def _no_such_object(code: int, err: str) -> bool:
    """Whether a failed `docker inspect` says the object is not there. Only Docker's own "No such object" does: a daemon that cannot be reached, a timeout or any other error is NOT "gone" (it is a blocked
    state, and nothing is cleared on the strength of it)."""
    return code != 0 and "no such object" in (err or "").lower()


def container_gone(root: Path, run_id: str, environ: Mapping[str, str]) -> bool:
    """Remove `qa-<run>-tguser` if it is there, by name and only when it carries this run's label, and say whether a new inspect confirms it is gone (Docker answered "No such object")."""
    name = provision.tguser_name(run_id)
    env = provision._env(environ)
    code, out, err = _runner()(["docker", "inspect", name], env=env, cwd=str(root), timeout=60.0)
    if _no_such_object(code, err):
        return True
    if code != 0:
        return False
    try:
        labels = json.loads(out)[0]["Config"]["Labels"] or {}
    except (ValueError, LookupError, TypeError):
        return False
    if not isinstance(labels, dict) or labels.get(provision.RUN_LABEL) != run_id:
        return False                                                      # a container of that name that is not this run's is never touched
    _runner()(["docker", "rm", "-f", name], env=env, cwd=str(root), timeout=60.0)
    code, _out, err = _runner()(["docker", "inspect", name], env=env, cwd=str(root), timeout=60.0)
    return _no_such_object(code, err)


@contextlib.contextmanager
def run_lock(root: Path, run_id: str, wait: Optional[float] = None) -> Iterator[None]:
    """The run's driver lock (`flock` on `user/driver.lock`, mode 0600, no link followed): the io files, the pace file and the container name are one per run, so two operations of a run never overlap. A
    second caller waits up to `wait` seconds (`LOCK_WAIT`) and then stops 4 naming the reason; the lock goes with the descriptor when the block, or the process, ends."""
    folder = tg_relay._open_folder(root, run_id, SURFACE, USER_FOLDER)
    try:
        fd = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=folder)
    finally:
        os.close(folder)
    try:
        deadline = MONOTONIC() + (LOCK_WAIT if wait is None else wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if MONOTONIC() >= deadline:
                    raise Stop(4, "another operation of this run is still using the test user's driver (it holds user/%s): wait for it, or stop it, and try again" % LOCK_NAME)
                LOCK_SLEEP(0.1)
        yield
    finally:
        os.close(fd)                                                      # closing the descriptor releases the lock


def lock_is_held(root: Path, run_id: str) -> bool:
    """Whether some other descriptor holds the run's driver lock (a try that gets it lets go at once)."""
    folder = tg_relay._open_folder(root, run_id, SURFACE, USER_FOLDER)
    try:
        fd = os.open(LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=folder)
    finally:
        os.close(folder)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(fd)


# ---------------------------------------------------------------- the result: hostile, so bounded, cleaned, masked and typed

RESULT_KEYS = {"error": "str", "wait_seconds": "int", "detail": "str", "chat": "str", "message_id": "int", "answer_text": "str", "alert": "bool", "url": "str", "new_messages": "messages",
               "messages": "messages", "timed_out": "bool", "entities": "entities", "results": "results", "user_id": "int", "signed_up": "bool", "username": "str", "bot": "bool",
               "driver": "str", "environments": "list", "capabilities": "list", "pacing": "dict", "ops": "list"}
ERRORS = ("flood_wait", "unsupported", "timeout", "not_in_scope", "forbidden_tool", "rpc_error", "code_invalid", "driver_failed")
MESSAGE_KEYS = ("message_id", "from_bot", "text", "entities", "buttons", "edited", "date")


def _message(item: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(item, dict) or isinstance(item.get("message_id"), bool) or not isinstance(item.get("message_id"), int):
        return None
    out: Dict[str, Any] = {"message_id": item["message_id"], "from_bot": item.get("from_bot") is True, "edited": item.get("edited") is True,
                           "text": importkit.clip(item.get("text"), MAX_TEXT) if isinstance(item.get("text"), str) else "", "date": importkit.clip(item.get("date"), 24) if isinstance(item.get("date"), str) else None}
    rows = []
    for row in (item.get("buttons") if isinstance(item.get("buttons"), list) else [])[:MAX_ITEMS]:
        cells = []
        for cell in (row if isinstance(row, list) else [])[:MAX_ITEMS]:
            if isinstance(cell, dict):
                entry = {"text": importkit.clip(cell.get("text"), 200), "kind": importkit.clip(cell.get("kind"), 20)}
                for key in ("data", "url"):
                    if isinstance(cell.get(key), str):
                        entry[key] = importkit.clip(cell[key], 300)
                if isinstance(cell.get("data_hex"), str) and re.fullmatch(r"[0-9a-f]{0,256}", cell["data_hex"]):
                    entry["data_bytes"] = len(cell["data_hex"]) // 2
                cells.append(entry)
        rows.append(cells)
    out["buttons"] = rows
    out["sha"] = importkit.sha16(out["text"])                  # of the text as kept: what `ctx.before_sha` of a later step is compared with
    out["entities"] = [{"type": importkit.clip(e.get("type"), 40), "offset": e.get("offset") if isinstance(e.get("offset"), int) else 0, "length": e.get("length") if isinstance(e.get("length"), int) else 0}
                       for e in (item.get("entities") if isinstance(item.get("entities"), list) else [])[:MAX_ITEMS] if isinstance(e, dict)]
    return out


def shape_result(document: Any) -> Dict[str, Any]:
    """The driver's answer as the plugin keeps and prints it: only the keys of `RESULT_KEYS`, each typed and bounded, every string cut by `importkit.clip` (`termtext` and the secret masks). A result that is
    no object, or holds none of those keys, is `{error: driver_failed}`: an unreadable answer is never an empty success."""
    if not isinstance(document, dict):
        return {"error": "driver_failed", "detail": "the driver left no readable answer"}
    out: Dict[str, Any] = {}
    for key, kind in RESULT_KEYS.items():
        if key not in document:
            continue
        value = document[key]
        if kind == "str" and isinstance(value, str):
            out[key] = importkit.clip(value, 1000)
        elif kind == "int" and isinstance(value, int) and not isinstance(value, bool):
            out[key] = value
        elif kind == "bool" and isinstance(value, bool):
            out[key] = value
        elif kind == "messages" and isinstance(value, list):
            out[key] = [m for m in (_message(i) for i in value[:MAX_ITEMS]) if m is not None]
        elif kind == "entities" and isinstance(value, list):
            out[key] = [{"type": importkit.clip(e.get("type"), 40), "offset": e.get("offset") if isinstance(e.get("offset"), int) else 0, "length": e.get("length") if isinstance(e.get("length"), int) else 0,
                         **({"url": importkit.clip(e["url"], 300)} if isinstance(e.get("url"), str) else {})} for e in value[:MAX_ITEMS * 4] if isinstance(e, dict)]
        elif kind == "results" and isinstance(value, list):
            out[key] = [{k: importkit.clip(v, 300) for k, v in r.items() if isinstance(v, str) and k in ("id", "type", "title", "description")} for r in value[:MAX_ITEMS] if isinstance(r, dict)]
        elif kind == "list" and isinstance(value, list):
            out[key] = [importkit.clip(v, 60) for v in value[:30] if isinstance(v, str)]
        elif kind == "dict" and isinstance(value, dict):
            out[key] = {importkit.clip(k, 40): v for k, v in list(value.items())[:10] if isinstance(v, (int, float, str))}
    if "error" in out and out["error"] not in ERRORS:
        out["error"] = "rpc_error"
    if not out:
        return {"error": "driver_failed", "detail": "the driver's answer holds nothing the contract names"}
    return out


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(CLOCK()))


def append_transcript(root: Path, run_id: str, record: Mapping[str, Any]) -> bool:
    """One line of `user/transcript.jsonl` (mode 0600, no link followed, `O_APPEND`). False when the file reached `TRANSCRIPT_CAP` (the record is then dropped and the caller says so)."""
    line = (json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    fd = tg_relay._open_folder(root, run_id, SURFACE, USER_FOLDER)
    try:
        out = os.open(TRANSCRIPT_NAME, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=fd)
        try:
            info = os.fstat(out)
            if not stat.S_ISREG(info.st_mode) or info.st_size + len(line) > TRANSCRIPT_CAP:
                return False
            os.write(out, line)
            os.fchmod(out, 0o600)
        finally:
            os.close(out)
    finally:
        os.close(fd)
    return True


# ---------------------------------------------------------------- exec: what the guard starts

def _bot_of(scope: Any, value: Optional[str]) -> Tuple[str, List[Any]]:
    """`(@name, every bot target of the scope with that name)`: the scope may list one name twice (another `env`), and every one of them counts."""
    bot = tg_cmd.pick_bot(scope, value)
    targets = [t for t in getattr(scope, "targets", ()) if t.kind == "bot" and t.match.lower() == bot.lower()]
    return bot, targets


def refuse_environment(targets: Sequence[Any]) -> None:
    """Exit 4 for a bot whose scope entry is outside the Telegram test environment: production is blocked by the public core. EVERY target of that name must be `local` (a second entry with another `env` makes
    the name production too), and the driver the chain selects for the test environment must be the plugin's own: a bound driver is not run by the public `op`."""
    for target in targets:
        if telegram_environment(target.env) != "test":
            raise Stop(4, "the bot target %s is env %s: production is blocked by the public core (the public driver reaches the Telegram test environment only); "
                          "a private driver that declares production in describe.environments is bound through CONNECTORS.md" % (plain_text(target.match, 40), plain_text(target.env, 20)))
    if not targets:
        raise Stop(4, "no bot target of that name is in the confirmed scope")
    chosen = select_driver("test")
    if chosen is None or chosen.get("driver") != own_describe()["driver"]:
        raise Stop(4, "no driver of the chain holds the test environment for this bot")


def _judge(root: Path, run_id: str, flow: Optional[str], bot: str) -> None:
    """Stop 4 unless the guard's own judge (read-only: the scope file, the run's scope confirmation, the ownership proofs and the approvals folder) allows `mutate` on the bot target: `exec` sends and
    is no guard command by itself, so it asks the question the guard asks before it starts it."""
    import qa_guard
    judge = qa_guard.Judge(root, qa_guard.load_state(root), run_id, flow)
    verdict = judge.decide("bot:" + bot, CLASS)
    if verdict.verdict != "allow":
        raise Stop(4, "the guard's judge does not allow `%s` on the bot target (%s): `exec` sends as the test user and refuses to run without that" % (CLASS, plain_text(verdict.reason, 60)))


def cmd_exec(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    scope = cmdkit.need_scope(root)
    bot, targets = _bot_of(scope, args.target)
    refuse_environment(targets)
    _judge(root, args.run, cmdkit.flow_arg(args.flow), bot)
    try:
        params, ctx = check_args(args.op, read_args_file(root, args.run), args.run)
    except ValueError as exc:
        raise Stop(2, plain_text(str(exc), 200))
    for key in ("chat", "bot"):
        if key in params and params[key].lstrip("@").lower() != bot.lstrip("@").lower():
            raise Stop(4, "%s is not the bot of the confirmed scope: the driver talks to that one chat" % key)
    if not lock_is_held(root, args.run):
        raise Stop(4, "exec runs only under `tg_user.py op` (the run's driver lock is not held by it): it is no command to start by hand")
    try:
        accounts = read_accounts(root, args.run)
    except ValueError as exc:
        raise Stop(4, plain_text(str(exc), 200))
    if args.role not in accounts["roles"]:
        raise Stop(4, "role %s has no session in this run: run tg_accounts.py provision --role %s" % (args.role, args.role))
    try:
        session_dir = check_session_dir(accounts["session_dir"], args.run)
    except ValueError as exc:
        raise Stop(4, plain_text(str(exc), 200))
    document, code = run_driver(root, args.run, args.op, args.role, params, chats=[bot], session_dir=session_dir, environ=environ, timeout=max(30.0, float(args.timeout) - 15.0))
    result = shape_result(importkit.mask_parsed(document, root))
    keep = importkit.mask_parsed({"schema": RESULT_SCHEMA, "n": 0, "run": args.run, "role": args.role, "op": args.op, "bot": bot, "result": result, "t": _now()}, root)
    n, folder = cmdkit.out_dir(run_dir / SURFACE / USER_FOLDER / OPS_FOLDER, True)
    keep["n"] = n
    write_json_atomic(folder / RESULT_NAME, keep)
    sent = {k: (importkit.clip(v, MAX_TEXT) if isinstance(v, str) else v) for k, v in params.items() if k not in ("chat", "bot")}
    record = importkit.mask_parsed({"schema": TRANSCRIPT_SCHEMA, "n": n, "role": args.role, "op": args.op, "bot": bot, "ctx": ctx, "sent": sent, "result": result, "t": keep["t"]}, root)
    recorded = append_transcript(root, args.run, record)
    sys.stdout.write(json.dumps({"tool": SCANNER, "op": args.op, "role": args.role, "n": n, "recorded": recorded, "result": result}, ensure_ascii=True) + "\n")
    return 0


def pace_wait(root: Path, run_id: str) -> None:
    """One message a second to a chat, across processes: each operation is its own container, so the driver's own pacer cannot see the one before. The time of the last send is a file of the run
    (`user/pace.json`); an operation waits what is left of the second."""
    data = tg_relay.read_in_run(root, run_id, (SURFACE, USER_FOLDER), PACE_NAME, 256)
    try:
        last = float(json.loads(data.decode("utf-8"))["t"]) if data else None
    except (ValueError, KeyError, TypeError, UnicodeDecodeError):
        last = None
    if last is not None and 0 <= CLOCK() - last < tg_driver.SEND_INTERVAL:
        SLEEP(tg_driver.SEND_INTERVAL - (CLOCK() - last))


def mark_sent(root: Path, run_id: str) -> None:
    try:
        tg_relay.write_in_run(root, run_id, (SURFACE, USER_FOLDER), PACE_NAME, json.dumps({"t": CLOCK()}).encode("ascii"), 0o600)
    except (OSError, ValueError):
        pass


def run_driver(root: Path, run_id: str, op: str, role: str, params: Mapping[str, Any], *, chats: Sequence[str], session_dir: Path, environ: Mapping[str, str], timeout: float,
               session_mode: str = "ro") -> Tuple[Any, int]:
    """One operation of the driver in its container: the validated `params` are written to the io folder (mode 0600, removed afterwards), the container runs (`qa-<run>-tguser`, removed and confirmed
    gone before and after), and its answer is read bounded and returned as parsed JSON (hostile: the caller masks and shapes it), or `{error: timeout | driver_failed}` when there is none. Returns
    `(document, exit code)`. Stop 4 for a container that cannot be confirmed gone, an uninstalled site or a missing credential; Stop 5 for a folder that cannot be prepared."""
    lock = cmdkit.lock_or_stop()
    try:
        site = provision.site_dir(SITE_NAME, lock, environ)
    except (ValueError, KeyError, provision.NotInstalled) as exc:
        raise Stop(4, plain_text("the telethon site is not installed: %s" % exc, 200))
    if not (site / "telethon").is_dir():
        raise Stop(4, "the telethon site is not installed: run provision.py install --tool telethon (the human must agree)")
    for name in ("TG_TEST_API_ID", "TG_TEST_API_HASH"):
        if not environ.get(name):
            raise Stop(4, "%s is not set: the test application's credentials reach the driver by name" % name)
    base = root / ".deep-qa" / "runs" / run_id / SURFACE / USER_FOLDER
    try:
        driver_dir = stage_driver(root, run_id)
        tg_relay.write_in_run(root, run_id, (SURFACE, USER_FOLDER, IO_FOLDER), RESULT_NAME, b"", 0o600)         # an old answer is never read for this one
        write_args_file(root, run_id, json.dumps(dict(params), ensure_ascii=True).encode("ascii"))
    except (OSError, ValueError) as exc:
        raise Stop(5, "cannot prepare the driver's folders: %s" % plain_text(str(exc), 200))
    session_file = Path(session_dir) / (role + SESSION_SUFFIX)
    # The file is checked here and mounted by `docker run` a moment later: a window in which a process of the same user could swap it for a link. The folder is private (0700, this user's, checked by
    # `check_session_dir`), so only a process that already is this user could, and it can read the session without a swap; Docker also resolves the source when it mounts. The window is accepted, not closed.
    try:
        if not stat.S_ISREG(os.lstat(str(session_file)).st_mode):
            raise OSError
        for handed in (session_file, base / IO_FOLDER, base / IO_FOLDER / ARGS_NAME, base / IO_FOLDER / RESULT_NAME):
            hand_over(handed)
    except OSError:
        raise Stop(4, "role %s has no session file, or the folders of the driver cannot be handed to its user: run tg_accounts.py provision --role %s" % (role, role))
    try:
        command = driver_argv(run_id, op, role, lock, io_dir=base / IO_FOLDER, driver_dir=driver_dir, session_file=session_file, site=site, chats=chats, session_mode=session_mode)
    except ValueError as exc:
        raise Stop(2, plain_text(str(exc), 300))
    env = provision._env(environ)
    env.update({name: environ[name] for name in ("TG_TEST_API_ID", "TG_TEST_API_HASH")})
    try:
        if not container_gone(root, run_id, environ):
            raise Stop(4, "a container named %s is still there and is not removed: remove it before another operation" % provision.tguser_name(run_id))
        pace_wait(root, run_id)
        code, _out, err = _runner()(command, env=env, cwd=str(root), timeout=timeout)
        mark_sent(root, run_id)
        gone = container_gone(root, run_id, environ)
        try:
            raw = tg_relay.read_in_run(root, run_id, (SURFACE, USER_FOLDER, IO_FOLDER), RESULT_NAME, MAX_RESULT_BYTES)
        except ValueError:
            raw = None
    finally:
        remove_args_file(root, run_id)
        try:
            tg_relay.remove_in_run(root, run_id, (SURFACE, USER_FOLDER, IO_FOLDER), RESULT_NAME)                 # the raw answer holds Telegram's text: it is read once and never kept
        except (OSError, ValueError):
            pass
    if not gone:
        raise Stop(4, "the driver's container is not confirmed gone: nothing is kept")
    if code == 124:
        return {"error": "timeout", "detail": "the driver did not finish in time"}, code
    if code != 0 or not raw:
        return {"error": "driver_failed", "detail": "the driver exited %s with no answer (%s)" % (code, plain_text(termtext.visible(err or "").strip()[-120:], 120))}, code
    try:
        return loads_bounded(raw.decode("utf-8"), 8), code
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, code


def stage_driver(root: Path, run_id: str) -> Path:
    """The driver and the DC table copied to `runs/<run>/telegram/user/driver/` (mode 0444) and mounted read-only: what ran is what was staged, whatever happens to the plugin's own files meanwhile."""
    assets = _HERE.parent / "assets" / "telegram"
    for name in ("tg_driver.py", "test-dcs.json"):
        tg_relay.write_in_run(root, run_id, (SURFACE, USER_FOLDER, DRIVER_FOLDER), name, (assets / name).read_bytes(), 0o444)
    for name in ("tg_driver.py", "test-dcs.json"):                         # what is mounted is the plugin's own bytes: the DC table names where the client may connect
        if tg_relay.read_in_run(root, run_id, (SURFACE, USER_FOLDER, DRIVER_FOLDER), name, 1024 * 1024) != (assets / name).read_bytes():
            raise ValueError("the staged %s is not the plugin's own" % name)
    return Path(os.path.abspath(str(root / ".deep-qa" / "runs" / run_id / SURFACE / USER_FOLDER / DRIVER_FOLDER)))


# ---------------------------------------------------------------- op: the guard command

def child_command(root: Path, args: argparse.Namespace, bot: str) -> List[str]:
    """What the guard runs: this script's `exec` with the bot, the role and the operation. No text, no number, no credential."""
    return [sys.executable, "-B", str(Path(__file__).resolve()), "--root", str(root), "exec", "--run", args.run, "--target", "bot:" + bot, "--role", args.role, "--op", args.op,
            "--timeout", "%d" % args.timeout_value] + (["--flow", args.flow] if getattr(args, "flow", None) else [])


def _timeout_for(op: str, raw: Mapping[str, Any]) -> float:
    waited = raw.get("timeout_s") if isinstance(raw.get("timeout_s"), int) and not isinstance(raw.get("timeout_s"), bool) else 0
    return min(MAX_TIMEOUT, DEFAULT_TIMEOUT + (min(max(waited, 0), 120) if op == "wait_reply" else 0))


def cmd_op(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    scope = cmdkit.need_scope(root)
    bot, targets = _bot_of(scope, args.target)
    refuse_environment(targets)
    with contextlib.nullcontext() if args.dry_run else run_lock(root, args.run):       # one operation of a run at a time: the args file, the answer, the pace file and the container name are the run's
        return _op(args, root, environ, bot)


def _op(args: argparse.Namespace, root: Path, environ: Mapping[str, str], bot: str) -> int:
    if args.json is not None:
        if args.json != "-":
            raise Stop(2, "--json takes - (standard input): the arguments never stand on a command line")
        data = sys.stdin.buffer.read(MAX_ARGS_BYTES + 1)
        if len(data) > MAX_ARGS_BYTES:
            raise Stop(2, "the arguments are larger than %d bytes" % MAX_ARGS_BYTES)
        try:
            parsed = loads_bounded(data.decode("utf-8"), 8)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise Stop(2, "the arguments are not JSON")
        if not isinstance(parsed, dict):
            raise Stop(2, "the arguments are a JSON object")
        try:
            check_args(args.op, parsed, args.run)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 200))
        if not args.dry_run:
            try:
                write_args_file(root, args.run, data)
            except (OSError, ValueError) as exc:
                raise Stop(5, "cannot write the args file: %s" % plain_text(str(exc), 100))
        raw = parsed
    else:
        try:
            raw = read_args_file(root, args.run)
            check_args(args.op, raw, args.run)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 200))
    args.timeout_value = _timeout_for(args.op, raw)
    flow = cmdkit.flow_arg(args.flow)
    command = guarded(root, "bot:" + bot, CLASS, args.run, SURFACE, args.timeout_value + GUARD_SLACK, child_command(root, args, bot), flow)
    if args.dry_run:
        sys.stdout.write(json.dumps(command) + "\n")
        return 0
    began = time.monotonic()
    try:
        code, out, err = _runner()(command, env=scanrun.guard_env(environ), cwd=str(root), timeout=args.timeout_value + GUARD_SLACK + 30)
    finally:
        remove_args_file(root, args.run)
    seconds = round(time.monotonic() - began, 1)
    ok = code == 0
    result: Any = None
    if ok:
        try:
            result = loads_bounded(out.strip().splitlines()[-1], 8) if out.strip() else None
        except (ValueError, RecursionError, IndexError):
            result = None
    failed = (not ok) or not isinstance(result, dict) or "error" in (result.get("result") or {})
    note: Dict[str, Any] = {"scanner": SCANNER, "status": "failed" if failed else "ran", "exit": 0 if not failed else (code if code in GUARD_CODES else 4), "results": 0 if failed else 1, "seconds": seconds}
    if failed:
        kind = (result.get("result") or {}).get("error") if isinstance(result, dict) else None
        note["error"] = plain_text(str(kind) if kind in ERRORS else ("the guard refused it" if code == 125 else "it did not run (exit %s)" % code), 80)
    cmdkit.ledger_note(root, args.run, note, surface=SURFACE)
    if not ok:
        warn("the operation did not run: %s" % ("the guard refused it" if code == 125 else "exit %s" % code))
        reason = plain_text(termtext.visible(err or "").strip()[-300:], 300)           # what the child said (its own refusal), cut by `termtext` like every text of a child
        if reason:
            warn(reason)
        return code if code in (3, 4, 124, 125, 126, 127) else 4
    sys.stdout.write(out if out.endswith("\n") else out + "\n")
    return 0


def cmd_describe(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    sys.stdout.write(json.dumps(own_describe()) + "\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_user.py", allow_abbrev=False, description="One operation as a Telegram test account, through the guard (the public ~~tg-user driver).")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("op", help="run one operation of the contract against the bot of the scope (class mutate)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", metavar="bot:@NAME", help="the bot target of the confirmed scope (default: the only one)")
    p.add_argument("--role", required=True, choices=ROLES, help="which test account sends")
    p.add_argument("--op", required=True, choices=OPS)
    p.add_argument("--json", metavar="-", help="`-`: read the arguments (a JSON object) from standard input; without it they are read from runs/<run>/telegram/user/io/args.json (mode 0600)")
    p.add_argument("--flow", help="the flow whose approval a production target needs")
    p.add_argument("--dry-run", action="store_true", help="print the guard command (one JSON list) and send nothing")
    p.set_defaults(func=cmd_op)
    p = sub.add_parser("describe", help="print the driver's own describe (driver, environments, capabilities, pacing)", allow_abbrev=False)
    p.set_defaults(func=cmd_describe)
    p = sub.add_parser("exec", help="what `op` starts under the guard; do not start it by hand", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", required=True, metavar="bot:@NAME")
    p.add_argument("--role", required=True, choices=ROLES)
    p.add_argument("--op", required=True, choices=OPS)
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, metavar="S")
    p.add_argument("--flow", help="the flow whose approval a production target needs")
    p.set_defaults(func=cmd_exec)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
