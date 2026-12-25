"""The test accounts and the test bot of a run, on the Telegram TEST environment.

    tg_accounts.py provision --run R --role a|b [--dc 1|2|3] [--profile default|canary]
    tg_accounts.py bot --run R
    tg_accounts.py status --run R
    tg_accounts.py down --run R

`provision` signs a new account up through the driver (`tg_user.py`'s container `qa-<run>-tguser`, which needs the relay: `tg_relay.py up --mode forward`): a number `99966XYYYY` (X the data
centre, 1 to 3; `test_number`), the code Telegram documents for it (X repeated five times, six when the first is rejected: `login_code`), and a NEW number whenever the number meets a flood wait.
The `StringSession` the driver writes is the one credential this makes: it lives only in a mode-0600 file below a private folder (`secret_file.make_private_dir`, outside any `.deep-qa` folder) that the
driver container mounts read-only, and `down` removes. The session, the test numbers and the bot token are registered for the scrub by path and number (`secrets_scrub.tg_values`): no value
reaches an argument, an override, the ledger, a note, an error or evidence. `TG_TEST_API_ID` and `TG_TEST_API_HASH` (your own application's, from the Telegram developer tools) reach the container
by name only.

`bot` makes the test bot through a scripted dialogue with the test BotFather as role `a`: `/newbot`, a name, a username of 5 to 32 characters that ends in `bot` and is made from the run's nonce,
and the token parsed out of the reply into a private file. When the dialogue fails, the token the human supplied in `TG_TEST_BOT_TOKEN` is the fallback (stored the same way); with neither, it stops
and says to ask the owner once. A token is never printed.

`down` removes the driver's container (a confirmed `docker rm`, by name and label) BEFORE any state is cleared, then the sessions, the registry entries and the state, and keeps the state and exits 4 while
a container remains. These commands act on Telegram's test environment and on no target of the scope: they are infrastructure like `tg_relay.py up`, not a send to the bot under test (every send to it
is `tg_user.py op`, through the guard); each writes a ledger note without a number, a name or a token. Exit codes: 0 ok, 2 usage, 4 refused or unavailable, 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import random
import re
import stat
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts", _HERE.parent / "assets" / "telegram"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import loads_bounded, paths  # noqa: E402
import cmdkit  # noqa: E402
import importkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
import secret_file  # noqa: E402
import secrets_scrub  # noqa: E402
import tg_relay  # noqa: E402
import tg_user  # noqa: E402

SLEEP = time.sleep
RNG = random.SystemRandom()

SURFACE = tg_user.SURFACE
SCANNER = "telethon"
PREFIX = "99966"                      # the reserved prefix of Telegram's test numbers: 99966 X YYYY
DCS = (1, 2, 3)
DEFAULT_DC = 2
CODE_REPEATS = (5, 6)                 # the documented length of the code, and the one longer that Telethon's docs say to try
MAX_NUMBERS = 4                       # new numbers tried for one account when a number meets a flood wait
BOT_NAME = "QA test bot"
BOTFATHER = "BotFather"
TOKEN_RE = re.compile(r"(?<![0-9])[0-9]{6,12}:[A-Za-z0-9_-]{30,}")
TOKEN_FULL_RE = re.compile(r"[0-9]{6,12}:[A-Za-z0-9_-]{30,}", re.ASCII)
USERNAME_RE = re.compile(r"[a-z][a-z0-9_]{2,28}bot", re.ASCII)
SESSION_SUFFIX = ".session"
TOKEN_FILE = "bot.token"
ASK_SECONDS = 90.0
REPLY_WAIT = 20
STATE_SCHEMA = tg_user.ACCOUNTS_SCHEMA
STATE_BYTES = 64 * 1024


# ---------------------------------------------------------------- the pure parts

def test_number(dc: int, rng: Any) -> str:
    """A Telegram test number: `99966`, the data centre digit (1 to 3) and four random digits (`rng.randrange(10000)`). A new call with the same `rng` gives a new number."""
    if isinstance(dc, bool) or dc not in DCS:
        raise ValueError("a test data centre is 1, 2 or 3")
    return "%s%d%04d" % (PREFIX, dc, rng.randrange(10000))


def login_code(dc: int, repeats: int = 5) -> str:
    """The login code Telegram gives a test number of data centre `dc`: the digit repeated five times; `repeats=6` is the retry for a code that is rejected."""
    if isinstance(dc, bool) or dc not in DCS:
        raise ValueError("a test data centre is 1, 2 or 3")
    if repeats not in CODE_REPEATS:
        raise ValueError("the code is the digit repeated five times, or six on a retry")
    return str(dc) * repeats


def bot_username(run_id: str) -> str:
    """The test bot's username of one run: `qa_` and 12 hex digits of the run's nonce and `_bot` (5 to 32 characters, ends in `bot`)."""
    digest = hashlib.sha256(("tg-bot|" + tg_user.nonce_of(run_id)).encode("ascii")).hexdigest()[:12]
    name = "qa_%s_bot" % digest
    if not 5 <= len(name) <= 32 or not name.endswith("bot") or USERNAME_RE.fullmatch(name) is None:
        raise ValueError("a bot username is 5 to 32 characters and ends in bot")
    return name


def token_in(texts: Sequence[str]) -> Optional[str]:
    """The first bot token among `texts` (the replies of BotFather): digits, a colon and 30 or more characters of `A-Za-z0-9_-`. The CALLER hides it before anything is shown."""
    for text in texts:
        found = TOKEN_RE.search(text)
        if found is not None:
            return found.group(0)
    return None


def _texts(document: Any) -> List[str]:
    out: List[str] = []
    if isinstance(document, dict):
        for key in ("messages", "new_messages"):
            for item in (document.get(key) if isinstance(document.get(key), list) else []):
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    out.append(item["text"])
    return out


def botfather_dialogue(ask: Callable[[str, Dict[str, Any]], Any], run_id: str) -> Tuple[Optional[str], str]:
    """The scripted dialogue with the test BotFather: `/newbot`, the name, the username, and the token in the last reply. `ask(op, args)` runs one operation of the driver and returns its RAW answer
    (a dict). Returns `(token, "")`, or `(None, why)` when a reply is missing or says no: the caller then falls back to the supplied token. `why` names the step, never a reply's text."""
    steps = (("/newbot", "newbot"), (BOT_NAME, "name"), (bot_username(run_id), "username"))
    last_id = 0
    replies: List[str] = []
    for text, label in steps:
        sent = ask("send_text", {"chat": BOTFATHER, "text": text})
        if not isinstance(sent, dict) or "error" in sent or not isinstance(sent.get("message_id"), int):
            return None, "the %s message was not sent (%s)" % (label, sent.get("error", "no answer") if isinstance(sent, dict) else "no answer")
        last_id = sent["message_id"]
        waited = ask("wait_reply", {"chat": BOTFATHER, "after_message_id": last_id, "timeout_s": REPLY_WAIT})
        if not isinstance(waited, dict) or "error" in waited or waited.get("timed_out") is True or not _texts(waited):
            return None, "BotFather did not answer the %s message" % label
        replies = _texts(waited)
    token = token_in(replies)
    if token is None:
        return None, "the last reply of BotFather holds no token"
    return token, ""


# ---------------------------------------------------------------- state: the run's accounts file, the registry and the private folder

def state_path_parts() -> Tuple[str, ...]:
    return (SURFACE, tg_user.USER_FOLDER)


def read_state(root: Path, run_id: str) -> Optional[Dict[str, Any]]:
    data = tg_relay.read_in_run(root, run_id, state_path_parts(), tg_user.ACCOUNTS_NAME, STATE_BYTES)
    if data is None:
        return None
    try:
        document = loads_bounded(data.decode("utf-8"), 8)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Stop(5, "accounts.json is not readable: remove the run's telegram/user folder only after tg_accounts.py down")
    if not isinstance(document, dict) or document.get("schema") != STATE_SCHEMA:
        raise Stop(5, "accounts.json is not a %s document" % STATE_SCHEMA)
    return document


def write_state(root: Path, run_id: str, document: Mapping[str, Any]) -> None:
    tg_relay.write_in_run(root, run_id, state_path_parts(), tg_user.ACCOUNTS_NAME, (json.dumps(document, indent=2) + "\n").encode("utf-8"), 0o600)


def _registry_read(root: Path) -> Dict[str, Any]:
    path = secrets_scrub.tg_registry_path(root)
    try:
        data = path.read_bytes() if path.is_file() and not path.is_symlink() and path.stat().st_size <= secrets_scrub.TG_REGISTRY_BYTES else b""
        document = json.loads(data.decode("utf-8")) if data else None
    except (OSError, ValueError, UnicodeDecodeError):
        document = None
    if not isinstance(document, dict) or document.get("schema") != secrets_scrub.TG_REGISTRY_SCHEMA or not isinstance(document.get("runs"), dict):
        return {"schema": secrets_scrub.TG_REGISTRY_SCHEMA, "runs": {}}
    return document


def _registry_write(root: Path, document: Mapping[str, Any]) -> None:
    folder = paths.cache_dir(root)
    os.makedirs(str(folder), mode=0o755, exist_ok=True)
    target = secrets_scrub.tg_registry_path(root)
    temporary = target.with_name(".%s.%d.tmp" % (target.name, os.getpid()))
    fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(document, indent=2) + "\n")
        os.replace(str(temporary), str(target))
    except BaseException:
        try:
            os.unlink(str(temporary))
        except OSError:
            pass
        raise


def register(root: Path, run_id: str, *, phone: Optional[str] = None, file: Optional[Path] = None) -> None:
    """Add a test phone number and/or a private file (a session, the token) to this run's entry of the scrub registry. Written BEFORE the secret is used anywhere else."""
    document = _registry_read(root)
    entry = document["runs"].setdefault(run_id, {"phones": [], "files": []})
    if phone is not None and phone not in entry["phones"]:
        entry["phones"].append(phone)
    if file is not None and str(file) not in entry["files"]:
        entry["files"].append(str(file))
    _registry_write(root, document)
    secrets_scrub.clear_cache()


def unregister(root: Path, run_id: str) -> None:
    document = _registry_read(root)
    if run_id in document["runs"]:
        del document["runs"][run_id]
        _registry_write(root, document)
    secrets_scrub.clear_cache()


def _need_private_file(path: Path) -> None:
    info = os.lstat(str(path))
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("%s is not a regular file" % path.name)
    if info.st_mode & 0o077:
        os.chmod(str(path), 0o600)


def write_private(path: Path, text: str) -> None:
    """A private file (mode 0600, created, never followed) holding `text`."""
    data = text.encode("ascii")                                        # before the file is opened: a value that does not encode never truncates one
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.chmod(str(path), 0o600)


# ---------------------------------------------------------------- driver calls

def _relay_up(root: Path, run_id: str, environ: Mapping[str, str]) -> None:
    """Stop 4 unless the run's internal `tg_in` network and the relay container exist: the driver has no other route."""
    env = provision._env(environ)
    for argv in (["docker", "network", "inspect", provision.tg_network_name(run_id, "in")], ["docker", "inspect", provision.tgrelay_name(run_id)]):
        code, _out, _err = tg_user._runner()(argv, env=env, cwd=str(root), timeout=60.0)
        if code != 0:
            raise Stop(4, "the run's Telegram relay is not up: run tg_relay.py up --run %s --mode forward first" % run_id)


class Caller:
    """The driver's operations for one run and one role, as the plain function `ask(op, args)` the dialogue takes. Every answer is the RAW parsed result (the caller shapes it)."""

    def __init__(self, root: Path, run_id: str, role: str, session_dir: Path, environ: Mapping[str, str], chats: Sequence[str], session_mode: str = "ro") -> None:
        self.root, self.run_id, self.role, self.session_dir, self.environ, self.chats, self.session_mode = root, run_id, role, session_dir, environ, list(chats), session_mode

    def __call__(self, op: str, args: Dict[str, Any]) -> Any:
        with tg_user.run_lock(self.root, self.run_id):                    # one operation of a run at a time, whoever starts it
            document, _code = tg_user.run_driver(self.root, self.run_id, op, self.role, args, chats=self.chats, session_dir=self.session_dir, environ=self.environ,
                                                 timeout=ASK_SECONDS + (args.get("timeout_s", 0) if isinstance(args.get("timeout_s"), int) else 0), session_mode=self.session_mode)
        return document


def _note(root: Path, run_id: str, what: str, ok: bool, seconds: float, why: str = "") -> None:
    detail: Dict[str, Any] = {"scanner": SCANNER, "status": "ran" if ok else "failed", "exit": 0 if ok else 4, "results": 1 if ok else 0, "seconds": round(seconds, 1), "step": what}
    if not ok:
        detail["error"] = plain_text(why, 80)
    cmdkit.ledger_note(root, run_id, detail, surface=SURFACE)


def cmd_provision(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    dc = args.dc
    if dc not in DCS:
        raise Stop(2, "--dc is 1, 2 or 3")
    state = read_state(root, args.run) or {"schema": STATE_SCHEMA, "run": args.run, "session_dir": None, "roles": {}, "bot": None}
    if args.role in state["roles"]:
        raise Stop(2, "role %s already has a session in this run" % args.role)
    for name in ("TG_TEST_API_ID", "TG_TEST_API_HASH"):
        if not environ.get(name):
            raise Stop(4, "%s is not set: your own application's credentials reach the driver by name (https://my.telegram.org)" % name)
    _relay_up(root, args.run, environ)
    began = time.monotonic()
    created = state["session_dir"] is None
    try:
        session_dir = tg_user.check_session_dir(state["session_dir"], args.run) if state["session_dir"] else secret_file.make_private_dir(tg_user.session_prefix(args.run))
    except ValueError as exc:
        raise Stop(4, plain_text(str(exc), 200))
    if created:
        state["session_dir"] = str(session_dir)
        write_state(root, args.run, state)
    session_file = session_dir / (args.role + SESSION_SUFFIX)
    try:
        write_private(session_file, "")
        register(root, args.run, file=session_file)                       # registered BEFORE the driver writes anything into it
    except OSError as exc:
        raise Stop(5, "cannot prepare the session file: %s" % type(exc).__name__)
    first, last = ("QA", args.role.upper())
    if args.profile == "canary":
        first = tg_user.canary_specs(args.run, "profile")[1]["text"][:60]
    caller = Caller(root, args.run, args.role, session_dir, environ, [BOTFATHER], session_mode="rw")
    why, detail = "no number was tried", ""
    done, digits = False, 0
    for _ in range(MAX_NUMBERS):
        phone = test_number(dc, RNG)
        register(root, args.run, phone=phone)                              # a number is hidden before it is sent anywhere
        for repeats in CODE_REPEATS:
            answer = caller("signup", {"phone": phone, "code": login_code(dc, repeats), "first_name": first, "last_name": last, "dc": dc})
            error = answer.get("error") if isinstance(answer, dict) else "driver_failed"
            if error is None:
                done, digits = True, len(login_code(dc, repeats))
                break
            why = str(error)
            detail = plain_text(str(answer.get("detail") or ""), 160) if isinstance(answer, dict) else ""      # what the driver saw (the error class, the kind and length of the code Telegram announced), never a number or a code
            if error != "code_invalid":
                break
        if done or why != "flood_wait":
            break
        SLEEP(1.0)                                                         # a flood wait on this number: a new number is the documented way on
    if not done:
        _cleanup_failed_session(root, args.run, session_file, created, session_dir, state)
        _note(root, args.run, "provision", False, time.monotonic() - began, why if why in tg_user.ERRORS else "driver_failed")
        raise Stop(4, "the account could not be signed up (%s%s): see references/test-dc.md" % (why if why in tg_user.ERRORS else "driver_failed", ", " + detail if detail else ""))
    try:
        _need_private_file(session_file)
        if session_file.stat().st_size == 0:
            raise ValueError("the driver wrote no session")
    except (OSError, ValueError):
        _cleanup_failed_session(root, args.run, session_file, created, session_dir, state)
        _note(root, args.run, "provision", False, time.monotonic() - began, "no session")
        raise Stop(4, "the driver answered but left no session file")
    state["roles"][args.role] = {"dc": dc, "session": args.role + SESSION_SUFFIX, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    write_state(root, args.run, state)
    _note(root, args.run, "provision", True, time.monotonic() - began)
    sys.stdout.write("account %s provisioned on test data centre %d (login code of %d digits; the session is a private file; it is removed by tg_accounts.py down)\n" % (args.role, dc, digits))
    return 0


def _cleanup_failed_session(root: Path, run_id: str, session_file: Path, created: bool, session_dir: Path, state: Dict[str, Any]) -> None:
    try:
        os.unlink(str(session_file))
    except OSError:
        pass
    if created and not state["roles"]:
        if secret_file.remove_private_dir(session_dir):
            unregister(root, run_id)
            tg_relay.remove_in_run(root, run_id, state_path_parts(), tg_user.ACCOUNTS_NAME)


def cmd_bot(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    state = read_state(root, args.run)
    if state is None or "a" not in state["roles"]:
        raise Stop(4, "the BotFather dialogue needs role a: run tg_accounts.py provision --run %s --role a first" % args.run)
    if state.get("bot"):
        raise Stop(2, "this run already has a test bot (%s)" % state["bot"].get("source"))
    began = time.monotonic()
    try:
        session_dir = tg_user.check_session_dir(state["session_dir"], args.run)
    except ValueError as exc:
        raise Stop(4, plain_text(str(exc), 200))
    caller = Caller(root, args.run, "a", session_dir, environ, [BOTFATHER])
    token_file = session_dir / TOKEN_FILE
    _relay_up(root, args.run, environ)
    token: Optional[str] = None
    why = ""
    username: Optional[str] = bot_username(args.run)
    source = "botfather"
    try:
        token, why = botfather_dialogue(caller, args.run)
    except Stop as exc:
        token, why = None, "the driver could not run (%s)" % plain_text(exc.message, 80)
    if token is None:
        supplied = environ.get("TG_TEST_BOT_TOKEN")
        if supplied and TOKEN_FULL_RE.fullmatch(supplied) is None:
            _note(root, args.run, "bot", False, time.monotonic() - began, "bad token")
            raise Stop(4, "TG_TEST_BOT_TOKEN is not a bot token (digits, a colon and 30 or more of A-Za-z0-9_-): nothing is written")
        if not supplied:
            _note(root, args.run, "bot", False, time.monotonic() - began, "no token")
            raise Stop(4, "the BotFather dialogue failed (%s) and TG_TEST_BOT_TOKEN is not set: ask the owner once for a test bot token made on the test environment" % plain_text(why, 100))
        token, username, source = supplied, None, "supplied"
        warn("the BotFather dialogue failed (%s): the supplied TG_TEST_BOT_TOKEN is used" % plain_text(why, 100))
    try:
        write_private(token_file, token)
        register(root, args.run, file=token_file)
    except OSError as exc:
        raise Stop(5, "cannot store the token: %s" % type(exc).__name__)
    try:
        tg_relay.bind_bot(root, args.run, token)             # the forward relay relays this bot's token and no other (its id and the token's SHA-256: never the token)
    except (OSError, ValueError) as exc:
        raise Stop(5, "cannot tell the relay which bot is the run's: %s" % plain_text(str(exc), 120))
    state["bot"] = {"source": source, "username": username, "token_file": TOKEN_FILE}
    write_state(root, args.run, state)
    _note(root, args.run, "bot", True, time.monotonic() - began)
    sys.stdout.write("test bot ready (%s); its token is a private file, never printed%s\n" % (source, "; username @" + username if username else ""))
    return 0


def cmd_status(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    state = read_state(root, args.run)
    out: Dict[str, Any] = {"roles": sorted(state["roles"]) if state else [], "bot": {"source": state["bot"]["source"], "username": state["bot"].get("username")} if state and state.get("bot") else None,
                           "session_dir_exists": bool(state and state.get("session_dir") and os.path.isdir(state["session_dir"])),
                           "container": os.path.basename(provision.tguser_name(args.run))}
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    with tg_user.run_lock(root, args.run):                                  # not while an operation of the run is using the container, the io files or the session
        return _down(args, root, environ)


def _down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    state = read_state(root, args.run)
    if not tg_user.container_gone(root, args.run, environ):          # the container first: a session folder is never removed under a running driver
        raise Stop(4, "the driver's container %s is not confirmed gone: nothing is cleared (remove it, then run down again)" % provision.tguser_name(args.run))
    session = state.get("session_dir") if state is not None else None
    if session is not None:
        if not isinstance(session, str) or not os.path.isabs(session):
            raise Stop(4, "accounts.json names a session folder that tg_accounts.py did not make: nothing is removed")
        try:
            session_there = importkit.present(Path(session))
        except importkit.Skip:                                                # a folder that cannot be checked may be there: it is checked below, and refused when it cannot be
            session_there = True
        if session_there:                                                  # a folder that is gone has nothing to remove
            try:
                folder = tg_user.check_session_dir(session, args.run)                  # a recursive removal only ever takes a folder this plugin made
            except ValueError as exc:
                raise Stop(4, "%s: nothing is removed" % plain_text(str(exc), 160))
            if not secret_file.remove_private_dir(folder):
                raise Stop(4, "cannot remove the private session folder: the state is kept")
    unregister(root, args.run)
    try:
        for parts, name in (((SURFACE, tg_user.USER_FOLDER), tg_user.ACCOUNTS_NAME), ((SURFACE, tg_user.USER_FOLDER, tg_user.IO_FOLDER), tg_user.ARGS_NAME),
                            ((SURFACE, tg_user.USER_FOLDER, tg_user.IO_FOLDER), tg_user.RESULT_NAME), ((SURFACE, tg_user.USER_FOLDER), tg_user.PACE_NAME)):
            tg_relay.remove_in_run(root, args.run, parts, name)
    except (OSError, ValueError) as exc:
        raise Stop(5, "cannot clear the state: %s" % plain_text(str(exc), 100))
    _note(root, args.run, "down", True, 0.0)
    sys.stdout.write("test accounts down: container, sessions and registry entries removed\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_accounts.py", allow_abbrev=False, description="Test accounts and the test bot of a run, on the Telegram test environment.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("provision", help="sign a test account up and keep its session in a private file", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--role", required=True, choices=tg_user.ROLES)
    p.add_argument("--dc", type=int, default=DEFAULT_DC, help="the test data centre, 1 to 3 (default %d)" % DEFAULT_DC)
    p.add_argument("--profile", choices=("default", "canary"), default="default", help="canary: the account's first name is a canary of this run (to see whether the bot echoes it unescaped)")
    p.set_defaults(func=cmd_provision)
    p = sub.add_parser("bot", help="make the test bot through BotFather (fallback: TG_TEST_BOT_TOKEN)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_bot)
    p = sub.add_parser("status", help="which roles and which bot this run has (no secret)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("down", help="remove the driver's container, then the sessions, the registry entries and the state", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_down)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
