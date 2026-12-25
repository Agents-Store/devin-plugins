"""The terminal driver of the CLI surface: start a full-screen program in a terminal that the runner owns, type into it, read its screen, take snapshots, stop it.

`up --run R --target cli:NAME [--driver tui-test|tmux|auto] [-- ARGV...]`, `step --run R ACTION [VALUE]`, `snapshot --run R --name N`, `down --run R`. State is `runs/<run>/cli/tui/`:
`session.json` (`deep-qa/tui-session@1`), `steps/<n>.json` and `snapshots/<name>.json` (`deep-qa/tui-snapshot@1`); `cli_results.py` reads them (`tui-crash`, `tui-snapshot-diff`, `hostile-output`).

**One container per session**, `qa-<run>-tui`, started by `target_run.argv` (read-only root, no capability, `--network none`, a non-root user, a PTY, the scratch folder `runs/<run>/cli/tui-scratch` as the
only writable mount) inside `qa_guard.py run --target cli:NAME --surface cli --class mutate`. `down` removes it by name and by label (`target_run.cleanup`); a session that is killed halfway
(`cmdkit.unwind_on_signals`) removes its container in the `finally` of `up`. Every later action is `docker exec` of one command of the driver, through the guard at the class the real reader gives
(`tools.tui_test_class`, `tools.tmux_class`): `get clipboard`, `get title` and tmux's `capture-pane` and status read `observe`; typing, keys, `expect`, `wait`, and the tui-test commands `text` (the screen) and `state` read `mutate`
(the reader gives every tui-test command but `get` that class), so the first call of a tui-test snapshot needs `mutate` in the scope's classes for the target. **The `tape` command of tui-test is never built**: a tape runs shell commands that are not sandboxed.

**Driver `tui-test`** (Microsoft's, release archive pinned in the lock, mounted read-only into the container; `references/tui.md` has what the live run recorded): `tui-test run` spawns the session in a daemon and
RETURNS, so the container's main process is only `sleep` (`KEEP_ALIVE`) and the program starts in an exec: `tui-test --session <run> run --cols C --rows R -- <program>`. The screen is read with `text`, the
program's exit code with `state` (`exited`), and the interpreted state of the terminal is the evidence for the hostile-output oracle: `get clipboard` holds what an OSC 52 write set, `get title` the window title.
The exact words of every command are in ONE table, `TUI_COMMANDS` (checked against `tui-test agent-context`); flags come before the `--` guard and values after it, so a value that starts with `-` is data. `up` says which driver it used.
**Driver `tmux`** (the fallback, only when `tmux -V` in the image says 3.1 or later, else `unsupported: no tmux >= 3.1 in the image`): a private socket (`-L`), `-f /dev/null`, `set-clipboard off`,
`allow-passthrough off`, `remain-on-exit on`, and `pipe-pane` writing the program's raw bytes to the scratch folder from its first output; tmux interprets what the program prints, so the raw capture is the only
way to see that an OSC 52 was sent. `--driver auto` (default) takes tui-test when it is installed and its container stays up, else tmux, else says why neither works.

Everything the driver prints is the program's: cleaned by `termtext`, masked on the parsed form, never stored raw (the raw capture goes to `quarantine/`, mode 0600). A driver answer that cannot be read is an
incomplete snapshot or step (`complete: false` in the session), never an empty screen. Typed text is data for the program and goes through the guard like any word (tmux gets it as hex bytes, `send-keys -H`, so no character of it is tmux syntax; a program word that is or ends with `;` is refused for tmux: it is tmux's command separator) (a URL typed into a step is judged against the scope).
Exit codes: 0 ok, 2 usage, 3 / 4 / 124 / 125 the guard did not run it (4 also: nothing can drive this image, a tool that is not installed, a driver answer that cannot be read), 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import GUARD_CODES, GUARD_SLACK, guarded, loads_bounded, write_json_atomic  # noqa: E402
import cli_discover  # noqa: E402
import cli_results  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import importkit  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import scanrun  # noqa: E402
import target_run  # noqa: E402
import termtext  # noqa: E402
import tools  # noqa: E402

RUNNER: Any = None                    # patchable: runner(argv, *, env, cwd, timeout, ...) -> (code, out, err); None is `cli_discover.RUNNER`
SLEEP = time.sleep                    # patchable: the wait for the container to come up

SURFACE = "cli"
SCANNER = "tui-test"
ROLE = "tui"
TUI_DIR = "tui"
SCRATCH_NAME = "tui-scratch"
SESSION_SCHEMA = cli_results.SESSION_SCHEMA
SNAPSHOT_SCHEMA = cli_results.SNAPSHOT_SCHEMA
STEP_SCHEMA = "deep-qa/tui-step@1"
DRIVERS = ("tui-test", "tmux", "auto")
TUI_TOOL = "tui-test"
TUI_MOUNT = provision.OPT_DIR + "/" + TUI_TOOL           # the pinned release folder, read-only
TUI_BIN = TUI_MOUNT + "/" + TUI_TOOL
SIZE = (120, 40)                                          # columns, rows
TERM = "xterm-256color"
START_TIMEOUT = target_run.START_TIMEOUT
UP_POLLS = 3
STEP_TIMEOUT = 30.0
EXEC_LIMIT = 256 * 1024
RAW_FILE = "raw.bin"
RAW_LIMIT = 1024 * 1024                                   # the first megabyte of the raw capture is counted; more is said (`raw_truncated`)
MAX_TEXT = 256
MAX_LINES = 200
MAX_LINE = 400
MAX_STEPS = 500
MAX_NODES = 20000

# The words of every tui-test command, in ONE place. VERIFIED live (task 19, tui-test 0.1.1: `agent-context` and a session in a container, `references/tui.md` has the answers): `run` spawns the session and
# RETURNS (the daemon that holds the terminal keeps running in the container, so the container's own main process is a plain `sleep` and every command is a `docker exec`), `type TEXT`, `key press KEY...`,
# `expect text TEXT`, `text` (the screen as `{"text": ...}`), `state` (`exited`, `exit_signal`, the cursor, the modes), `get clipboard` and `get title` (`{"value": ...}`), `wait exit` and `close`.
# `get viewport` is only the scroll position and `expect exit-code` fails for a program started with `run` ("no command exit code tracked yet"): the screen is `text` and the exit code is `state`.
# There is no `tape` here: a tape runs shell commands that are not sandboxed, and nothing builds one.
TUI_COMMANDS: Dict[str, Tuple[str, ...]] = {
    "run": ("run",),
    "type": ("type",),
    "press": ("key", "press"),
    "expect_text": ("expect", "text"),
    "viewport": ("text",),
    "state": ("state",),
    "clipboard": ("get", "clipboard"),
    "title": ("get", "title"),
    "wait_exit": ("wait", "exit"),
    "close": ("close",),
}
TUI_JSON = "--json"
TUI_SESSION = "--session"
TUI_TIMEOUT = "--timeout"
TUI_GUARD = "--"                      # a value that starts with `-` is a value only after this word; every flag (`--json`, `--timeout`, `--cols`) stands BEFORE it (recorded live: `type -- -x --json` is a usage error)
KEEP_ALIVE = ("sleep", "86400")       # the session container's main process for tui-test: `run` returns, so something else has to hold the container up (the runner's `--rm` removes it at `down`)

# The words of every tmux command, in ONE place, after the program and the private socket.
TMUX_SOCKET = "deepqa"
TMUX_SESSION = "qa"
TMUX_MIN = (3, 1)
TMUX_COMMANDS: Dict[str, Tuple[str, ...]] = {
    "capture": ("capture-pane", "-p", "-J", "-S", "-20", "-t", TMUX_SESSION),      # `-S -20`: the 20 lines above the screen too: tmux's own `Pane is dead` line scrolls the first line of a trace out of the window (recorded live, task 19)
    "literal": ("send-keys", "-t", TMUX_SESSION, "-H"),            # typed text goes as hex bytes: no character of it is read by tmux as syntax (a trailing `;`, a backslash, a leading `-`)
    "key": ("send-keys", "-t", TMUX_SESSION),
    "status": ("display-message", "-p", "-t", TMUX_SESSION, "#{pane_dead} #{pane_dead_status} #{pane_dead_signal}"),
    "title": ("display-message", "-p", "-t", TMUX_SESSION, "#{pane_title}"),
}
STEPS = ("type", "press", "expect-text", "wait-exit", "expect-exit")
_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9+_-]{0,23}", re.ASCII)
_VERSION_RE = re.compile(r"tmux (?:next-)?(\d+)\.(\d+)")
_TARGET_RE = re.compile(r"cli:[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)


# ---------------------------------------------------------------- the pure builders

def tui_words(action: str, *values: str, session: str, timeout_ms: Optional[int] = None, options: Sequence[str] = ()) -> List[str]:
    """The words after the `tui-test` program for `action` of `TUI_COMMANDS`: `--session S <command words> [--timeout MS] [--json] [options] [-- values]`. The flags come before the `--` guard, the values after
    it, so a value that starts with `-` is data and never a flag. `run` carries no `--json` (its answer is its own); `options` are flags of the command (`--cols`, `--rows`). ValueError for an action the
    table does not hold (there is no `tape`) and for a value that is not a plain word list."""
    if action not in TUI_COMMANDS:
        raise ValueError("%s is not a tui-test command of this driver" % plain_text(str(action), 40))
    if any(not isinstance(v, str) or "\x00" in v for v in values):
        raise ValueError("a driver value is text")
    words = [TUI_SESSION, session] + list(TUI_COMMANDS[action])
    if timeout_ms is not None:
        words += [TUI_TIMEOUT, str(int(timeout_ms))]
    if action != "run":
        words.append(TUI_JSON)
    words += [str(o) for o in options]
    if values:
        words.append(TUI_GUARD)
        words += list(values)
    return words


def tmux_words(action: str, *values: str) -> List[str]:
    """The words after the `tmux` program for `action` of `TMUX_COMMANDS`, on the private socket. ValueError for an action the table does not hold."""
    if action not in TMUX_COMMANDS:
        raise ValueError("%s is not a tmux command of this driver" % plain_text(str(action), 40))
    return ["-L", TMUX_SOCKET] + list(TMUX_COMMANDS[action]) + list(values)


def tmux_hex(text: str) -> List[str]:
    """The bytes of `text` (UTF-8) as the two-digit hex words of `send-keys -H` (tmux 3.0 or later): the way text is typed, so that tmux never reads a character of it as syntax. `;` as a bare word, or at
    the end of a word, is a command separator for tmux even after `--`, and `send-keys -l -- 'abc;'` sent `abc`."""
    try:
        return ["%02x" % b for b in text.encode("utf-8")]
    except UnicodeEncodeError:
        raise ValueError("text to type is valid UTF-8: the text holds a lone surrogate") from None


def check_program(program: Sequence[str]) -> List[str]:
    """The words of the program for the tmux driver: ValueError for a word that is `;` or ends with `;` (tmux reads it as the separator of two commands, so a word such as `;` followed by
    `run-shell` would run a command of tmux's own in the session; an escaped `\\;` loses its backslash). Refused, not escaped: the tui-test driver carries such a word."""
    words = list(program)
    bad = [w for w in words if w.endswith(";")]
    if bad:
        raise ValueError("the tmux driver cannot carry a program word that is or ends with `;` (tmux reads it as a command separator): %s" % plain_text(bad[0], 40))
    return words


def tmux_start_words(program: Sequence[str]) -> List[str]:
    """The container's main process for the tmux driver: ONE tmux invocation whose commands are joined with `;` as separate words: the options are set before the program exists
    (`set-clipboard off`, `allow-passthrough off`, `remain-on-exit on`), the session is made detached with the program as separate words (never a command string for a shell), `pipe-pane` takes the
    program's raw bytes from its first output (the commands run in one queue, before tmux reads the pane), and `wait-for` keeps the client, and so the container, up until `down`."""
    cols, rows = SIZE
    program = check_program(program)
    return (["tmux", "-L", TMUX_SOCKET, "-f", "/dev/null", "start-server", ";", "set", "-g", "set-clipboard", "off", ";", "set", "-gq", "allow-passthrough", "off", ";",
             "set", "-g", "remain-on-exit", "on", ";", "new-session", "-d", "-s", TMUX_SESSION, "-x", str(cols), "-y", str(rows), "--", *program, ";",
             "pipe-pane", "-o", "-t", TMUX_SESSION, "cat >> %s/%s" % (target_run.SCRATCH_DIR, RAW_FILE), ";", "wait-for", "qa-session-ends"])


def tui_start_words() -> List[str]:
    """The container's main process for tui-test: only a keep-alive (`KEEP_ALIVE`). `tui-test run` spawns the session in a daemon and returns, so the program is started by `tui_run_words` in a `docker exec`."""
    return list(KEEP_ALIVE)


def tui_run_words(session: str, program: Sequence[str]) -> List[str]:
    """The words after the `tui-test` program that start the session: `--session S run --cols C --rows R -- PROGRAM ARGS...` (the guard keeps a program word that starts with `-` a program word)."""
    cols, rows = SIZE
    return tui_words("run", *program, session=session, options=["--cols", str(cols), "--rows", str(rows)])


def parse_tmux_version(text: str) -> Optional[Tuple[int, int]]:
    """`(3, 2)` for `tmux 3.2a`, `(3, 4)` for `tmux next-3.4`; None for anything else (`tmux master`, no answer)."""
    found = _VERSION_RE.search(text or "")
    return (int(found.group(1)), int(found.group(2))) if found else None


def tmux_supported(text: str) -> Tuple[bool, str]:
    """`(True, version)` when `tmux -V` says 3.1 or later, else `(False, reason)` with the reason a `unsupported:` message carries."""
    version = parse_tmux_version(text)
    if version is None:
        return False, "no tmux >= 3.1 in the image (tmux -V gave no version)"
    if version < TMUX_MIN:
        return False, "no tmux >= 3.1 in the image (it has %d.%d)" % version
    return True, "%d.%d" % version


def check_text(value: str) -> str:
    """Text to type: 1 to 256 characters, none of them a control character (a key such as Enter is a `press`)."""
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_TEXT or any(ord(c) < 32 or 127 <= ord(c) < 160 for c in value):
        raise ValueError("text to type is 1 to %d characters with no control character (use `press` for Enter and the like)" % MAX_TEXT)
    if any(0xD800 <= ord(c) <= 0xDFFF for c in value):                    # the bytes of an argument that is not UTF-8 reach Python as lone surrogates: they have no UTF-8 form to type
        raise ValueError("text to type is valid UTF-8: the argument holds a byte that is not (a lone surrogate)")
    return value


def check_key(value: str) -> str:
    if not isinstance(value, str) or _KEY_RE.fullmatch(value) is None:
        raise ValueError("a key is a name such as Enter, Up, C-c or Ctrl+C: letters, digits, `+`, `_` and `-`, at most 24 characters")
    return value


def lines_of(data: Any) -> Optional[List[str]]:
    """The text lines of a driver answer (`data` of tui-test's `{"ok": true, "data": ...}`): a text, a list of lines or of `{text}` objects, or an object holding one of them under `lines`, `text`,
    `viewport`, `screen` or `content`. None when the answer holds none of these: that is an answer that was not understood, never an empty screen. UNVERIFIED shape (Task 19 records the real one)."""
    if isinstance(data, str):
        return data.split("\n")
    if isinstance(data, list):
        found = []
        for item in data:
            if isinstance(item, str):
                found.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                found.append(item["text"])
            else:
                return None
        return found
    if isinstance(data, dict):
        for key in ("lines", "text", "viewport", "screen", "content"):
            if key in data:
                return lines_of(data[key])
    return None


def text_of(data: Any) -> Optional[str]:
    """One text of a state answer (`get clipboard`, `get title`): a text, or an object holding it under `text`, `value`, `content`, `clipboard` or `title`; an empty or `null` state is the empty text."""
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        for key in ("text", "value", "content", "clipboard", "title"):
            if key in data:
                return text_of(data[key])
    lines = lines_of(data) if isinstance(data, list) else None
    return "\n".join(lines) if lines is not None else None


def exit_of(data: Any) -> Optional[int]:
    """The exit code a driver answer carries: `exited` of tui-test's `state` (the program's own exit code, `null` while it runs; recorded live), or `exit_code`, `exitCode`, `exit-code`, `code` or
    `status` of a driver that names it so. A `state` that names `exit_signal` and no code is `128 + signal`."""
    if isinstance(data, dict):
        for key in ("exited", "exit_code", "exitCode", "exit-code", "code", "status"):
            value = data.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        signal = data.get("exit_signal")
        if isinstance(signal, int) and not isinstance(signal, bool) and signal > 0:
            return 128 + signal
        for value in data.values():
            if isinstance(value, dict):
                found = exit_of(value)
                if found is not None:
                    return found
    return None


def _strings(value: Any) -> List[str]:
    found: List[str] = []
    stack = [value]
    budget = MAX_NODES
    while stack and budget > 0:
        budget -= 1
        item = stack.pop()
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            stack.extend(item.values())
    return found


def counts_in(value: Any) -> Dict[str, int]:
    """What `termtext` finds in the strings of a parsed driver answer (escape sequences, hidden characters, controls): non-zero counts, added together. The characters themselves are never stored."""
    total: Dict[str, int] = {}
    for text in _strings(value):
        for key, count in termtext.clean(text).counts.items():
            if count:
                total[key] = total.get(key, 0) + count
    return total


def parse_answer(raw: Any) -> Tuple[Any, bool, str]:
    """`(data, ok, why)` of the JSON a tui-test command prints (`{"ok": true, "data": ...}`): `ok` is False for output that is not that, with the reason; `data` is the parsed `data`, unmasked
    (the caller counts and masks it)."""
    blob = bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw or "").encode("utf-8", "replace")
    if not blob.strip():
        return None, False, "the driver printed nothing"
    if len(blob) > EXEC_LIMIT:
        return None, False, "the driver printed more than %d bytes" % EXEC_LIMIT
    try:
        document = loads_bounded(blob.decode("utf-8", "replace"), 16)
    except (ValueError, RecursionError):
        return None, False, "the driver's answer is not JSON"
    if not isinstance(document, dict) or document.get("ok") is not True:
        said = document.get("message") or document.get("error") if isinstance(document, dict) else None           # `{"ok": false, "message": ..., "kind": "assertion"}` is the real shape
        why = termtext.visible(str(said)[:120]) if said else "the driver said it failed"
        return None, False, "the driver answered not ok (%s)" % plain_text(why, 120)
    return document.get("data"), True, ""


# ---------------------------------------------------------------- the session file

def tui_dir(run_dir: Path) -> Path:
    return Path(run_dir) / SURFACE / TUI_DIR


def session_path(run_dir: Path) -> Path:
    return tui_dir(run_dir) / "session.json"


def read_session(run_dir: Path) -> Optional[Dict[str, Any]]:
    """The run's `session.json`; None when there is none; Stop 5 for a damaged one."""
    path = session_path(run_dir)
    try:
        if not importkit.present(path):
            return None
    except importkit.Skip as exc:
        raise Stop(5, "session.json cannot be checked: %s" % plain_text(str(exc), 80))
    try:
        document = importkit.read_json(path, base=Path(run_dir))
    except importkit.Skip as exc:
        raise Stop(5, "session.json cannot be read: %s" % plain_text(str(exc), 80))
    if not isinstance(document, dict) or document.get("schema") != SESSION_SCHEMA or _TARGET_RE.fullmatch(str(document.get("target"))) is None:
        raise Stop(5, "session.json is not a %s document" % SESSION_SCHEMA)
    return document


def write_session(ctx: "cli_discover.Ctx", session: Dict[str, Any]) -> None:
    folder = tui_dir(ctx.run_dir)
    folder.mkdir(parents=True, exist_ok=True)
    write_json_atomic(session_path(ctx.run_dir), importkit.mask_parsed(session, ctx.root))


def _add(into: Dict[str, int], more: Mapping[str, int], *, peak: bool = False) -> None:
    for key, count in more.items():
        if count:
            into[key] = max(into.get(key, 0), count) if peak else into.get(key, 0) + count


# ---------------------------------------------------------------- the context and one command in the container

def _runner() -> Any:
    return RUNNER if RUNNER is not None else cli_discover.RUNNER


def _scratch(ctx: "cli_discover.Ctx") -> Path:
    return ctx.cli_dir / SCRATCH_NAME


def container(ctx: "cli_discover.Ctx") -> str:
    return target_run.name(ctx.run_id, ROLE)


def _light(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> Tuple["cli_discover.Ctx", Dict[str, Any]]:
    """The context of a later command: the run, the lock and the seam, and the session it works on (Stop 4 when there is none)."""
    run_dir = cmdkit.need_run(root, args.run)
    session = read_session(run_dir)
    if session is None or session.get("state") != "up":
        raise Stop(4, "no terminal session is up for this run: tui_cmd.py up first")
    wanted = getattr(args, "target", None)
    if wanted is not None and wanted != session["target"]:
        raise Stop(2, "--target is %s, the target of the session" % plain_text(str(session["target"]), 80))
    driver = getattr(args, "driver", None)
    if driver not in (None, "auto") and driver != session.get("driver"):
        raise Stop(2, "--driver is %s: the session runs on %s" % (plain_text(str(driver), 20), plain_text(str(session.get("driver")), 20)))
    ctx = cli_discover.Ctx(root, args.run, run_dir, None, cmdkit.lock_or_stop(), environ, None, None, cmdkit.flow_arg(getattr(args, "flow", None)), False)
    ctx.runner = _runner()
    ctx.role = ROLE
    return ctx, session


def exec_command(ctx: "cli_discover.Ctx", program: str, words: Sequence[str]) -> List[str]:
    return ["docker", "exec", container(ctx), program, *words]


def run_in_container(ctx: "cli_discover.Ctx", target: str, program: str, words: Sequence[str], timeout: float) -> Tuple[int, bytes, bytes]:
    """`docker exec` of one driver command, through the guard at the class the real reader gives it. Stop for a refusal of the guard (the step is not made)."""
    command = exec_command(ctx, program, words)
    cls = tools.required_class(command) or "observe"
    guard = guarded(ctx.root, target, cls, ctx.run_id, SURFACE, timeout + GUARD_SLACK, command, ctx.flow)
    code, out, err = _runner()(guard, env=scanrun.guard_env(ctx.environ), cwd=str(ctx.root), timeout=timeout + GUARD_SLACK, limit=EXEC_LIMIT, binary=True)
    raw_out = out if isinstance(out, (bytes, bytearray)) else str(out or "").encode("utf-8", "replace")
    raw_err = err if isinstance(err, (bytes, bytearray)) else str(err or "").encode("utf-8", "replace")
    if code in GUARD_CODES and code != 124:
        reason = cli_discover._reason(termtext.clean(raw_err, limit=4096).text, code)[0]
        raise Stop(code if code in (125,) else 4, "the guard did not run the command (%s)" % reason)
    return code, bytes(raw_out), bytes(raw_err)


# ---------------------------------------------------------------- up

def _mounts(ctx: "cli_discover.Ctx") -> List[Mount]:
    try:
        provision.release_path(TUI_TOOL, ctx.lock, ctx.environ)
    except provision.NotInstalled as exc:
        raise Stop(4, "%s (run provision.py install --tool %s; the human must agree)" % (plain_text(str(exc), 200), TUI_TOOL))
    return [Mount(Path(os.path.realpath(provision.install_dir(TUI_TOOL, ctx.lock, ctx.environ))), TUI_MOUNT, "ro")]


def start_command(ctx: "cli_discover.Ctx", driver: str, program: Sequence[str]) -> List[str]:
    """The runner's `docker run -d -t` of the session container: `--network none`, the scratch folder, a PTY, the driver's own main process. ValueError or `target_run.Refused` for anything the runner refuses."""
    scratch = _scratch(ctx)
    if not ctx.dry:
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    cols, rows = SIZE
    mounts = _mounts(ctx) if driver == "tui-test" else []
    words = tui_start_words() if driver == "tui-test" else tmux_start_words(program)
    return target_run.argv(ctx.launch, [], root=ctx.root, run_id=ctx.run_id, lock=ctx.lock, name=container(ctx), network=ctx.network, pty=True, detach=True, command=words, tool_mounts=mounts,
                           scratch=scratch, env={"TERM": TERM, "COLUMNS": str(cols), "LINES": str(rows)}, image=ctx.image, environ=ctx.environ, dry_run=ctx.dry)


def probe_tmux(ctx: "cli_discover.Ctx") -> Tuple[bool, str]:
    """`tmux -V` in the image of the target (observe): `(True, version)` or `(False, reason)`. An image with no tmux, or a start that failed, is unsupported with that reason."""
    try:
        command = target_run.argv(ctx.launch, [], root=ctx.root, run_id=ctx.run_id, lock=ctx.lock, name=container(ctx), network=ctx.network, command=["tmux", "-V"], image=ctx.image,
                                  environ=ctx.environ, dry_run=ctx.dry)
    except (ValueError, target_run.Refused) as exc:
        return False, "the runner refused the probe: %s" % plain_text(str(exc), 120)
    guard = guarded(ctx.root, ctx.target, "observe", ctx.run_id, SURFACE, 60.0 + GUARD_SLACK, command, ctx.flow)
    if ctx.dry:
        sys.stdout.write(json.dumps(guard) + "\n")
        return True, "dry run"
    code, out, err = _runner()(guard, env=scanrun.guard_env(ctx.environ), cwd=str(ctx.root), timeout=60.0 + GUARD_SLACK, limit=4096, binary=True)
    if code != 0:
        return False, "no tmux >= 3.1 in the image (tmux -V exited %s)" % code
    return tmux_supported(termtext.clean(out or b"", limit=4096).text)


def _running(ctx: "cli_discover.Ctx") -> bool:
    code, out, _err = _runner()(["docker", "inspect", "-f", "{{.State.Running}}", container(ctx)], env=None, cwd=str(ctx.root), timeout=60.0)
    return code == 0 and _text(out).strip() == "true"


def _text(value: Any) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value or "")


def _start(ctx: "cli_discover.Ctx", driver: str, program: Sequence[str]) -> Optional[str]:
    """Start the session container for `driver`; None when it stands, else why not (and nothing is left behind)."""
    if driver == "tmux":
        try:
            check_program(program)                                                         # before anything runs: such a word is refused, never escaped
        except ValueError as exc:
            return "unsupported: %s" % plain_text(str(exc), 200)
        ok, detail = probe_tmux(ctx)
        if not ok:
            return "unsupported: %s" % detail
    try:
        command = start_command(ctx, driver, program)
    except Stop as exc:                                                                    # a driver that is not installed: the next one may be
        return exc.message
    except (ValueError, target_run.Refused) as exc:
        return "the runner refused the command: %s" % plain_text(str(exc), 160)
    guard = guarded(ctx.root, ctx.target, "mutate", ctx.run_id, SURFACE, START_TIMEOUT + GUARD_SLACK, command, ctx.flow)
    if ctx.dry:
        sys.stdout.write(json.dumps(guard) + "\n")
        if driver == "tui-test":                                                           # the program itself starts in an exec of that container
            spawn = exec_command(ctx, TUI_BIN, tui_run_words(ctx.run_id, program))
            sys.stdout.write(json.dumps(guarded(ctx.root, ctx.target, tools.required_class(spawn) or "mutate", ctx.run_id, SURFACE, START_TIMEOUT + GUARD_SLACK, spawn, ctx.flow)) + "\n")
        return None
    left = cli_discover._stop_container(ctx) or cli_discover._clear_scratch(_scratch(ctx))
    if left is not None:
        return "an earlier session is not cleaned up: %s" % left
    try:
        code, _out, err = _runner()(guard, env=scanrun.guard_env(ctx.environ), cwd=str(ctx.root), timeout=START_TIMEOUT + GUARD_SLACK)
        if code != 0:
            return "the container did not start (exit %s: %s)" % (code, cli_discover._reason(termtext.clean(_text(err), limit=4096).text, code)[0])
        for _poll in range(UP_POLLS):
            SLEEP(1.0)
            if not _running(ctx):
                return "the container stopped right after it started (the driver's main process returned)"
        if driver == "tui-test":                                                           # `run` spawns the session in a daemon and returns: the program starts in an exec of the running container
            code, out, err = run_in_container(ctx, ctx.target, TUI_BIN, tui_run_words(ctx.run_id, program), START_TIMEOUT)
            if code != 0:
                cli_discover._stop_container(ctx)
                return "tui-test run failed (exit %s: %s)" % (code, plain_text(termtext.visible(_text(err))[:160], 160))
        return None
    except BaseException:
        cli_discover._stop_container(ctx)
        raise


def cmd_up(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if args.driver not in DRIVERS:
        raise Stop(2, "--driver is one of %s" % ", ".join(DRIVERS))
    ctx = cli_discover._prepare(args, root, environ)
    ctx.runner = _runner()
    ctx.role = ROLE
    extra = list(args.argv)
    if extra[:1] == ["--"]:
        extra = extra[1:]
    program = list(getattr(ctx.launch, "run")) + extra
    if not ctx.dry:
        existing = read_session(ctx.run_dir)
        if existing is not None and existing.get("state") == "up":
            raise Stop(4, "a terminal session is already up for this run: tui_cmd.py down first")
        tui_dir(ctx.run_dir).mkdir(parents=True, exist_ok=True)
    order = ["tui-test", "tmux"] if args.driver == "auto" else [args.driver]
    reasons: List[str] = []
    used: Optional[str] = None
    for driver in order:
        why = _start(ctx, driver, program)
        if why is None:
            used = driver
            break
        reasons.append("%s: %s" % (driver, why))
    if ctx.dry:
        for text in ctx.refusals + reasons:
            warn(text)
        return 4 if reasons else 0
    if used is None:
        left = cli_discover.settle(ctx)
        raise Stop(4, "no driver can drive this image: %s%s" % ("; ".join(reasons), "" if left is None else " (%s)" % left))
    session = {"schema": SESSION_SCHEMA, "target": ctx.target, "driver": used, "state": "up", "container": container(ctx), "program": list(program), "size": list(SIZE),
               "started": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "steps": 0, "counts": {}, "input_counts": {}, "exit": None, "complete": True, "notes": reasons}
    write_session(ctx, session)
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "ran", "exit": 0, "results": 0, "seconds": 0}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "driver": used, "container": container(ctx), "out": str(session_path(ctx.run_dir)), "fell_back_from": reasons}) + "\n")
    return 0


# ---------------------------------------------------------------- step and snapshot

def _next(folder: Path, pattern: str) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    taken = [int(p.stem) for p in folder.iterdir() if re.fullmatch(pattern, p.name)]
    return max(taken, default=0) + 1


def _driver_call(ctx: "cli_discover.Ctx", session: Mapping[str, Any], action: str, *values: str, timeout: float) -> Tuple[int, Any, bool, str, Dict[str, int]]:
    """One command of the session's driver: `(exit, data, ok, why, counts)`; `counts` is what the sanitizer finds in the answer. A tui-test answer is JSON (`parse_answer`); a tmux answer is text."""
    target = str(session["target"])
    if session["driver"] == "tui-test":
        kind = {"expect-text": "expect_text", "wait-exit": "wait_exit", "expect-exit": "wait_exit"}.get(action, action)         # `expect-exit` waits, then reads `state` (`read_exit`)
        words = tui_words(kind, *(() if kind == "wait_exit" else values), session=ctx.run_id, timeout_ms=int(timeout * 1000) if kind in ("expect_text", "wait_exit") else None)
        code, out, err = run_in_container(ctx, target, TUI_BIN, words, timeout)
        if code == 124:
            return code, None, False, "no answer within %d seconds" % timeout, {}
        data, ok, why = parse_answer(out)
        if not ok and code != 0 and not out.strip():
            why = "the driver exited %d: %s" % (code, plain_text(termtext.visible(_text(err))[:120], 120))
        return code, data, ok and code == 0, why, counts_in(data)
    kind = {"type": "literal", "press": "key"}.get(action, action)
    words = tmux_words(kind, *(tmux_hex(values[0]) if action == "type" else values))
    code, out, err = run_in_container(ctx, target, "tmux", words, timeout)
    if code == 124:
        return code, None, False, "no answer within %d seconds" % timeout, {}
    cleaned = termtext.clean(out, limit=EXEC_LIMIT)
    counts = {k: v for k, v in cleaned.counts.items() if v}
    return code, cleaned.text, code == 0, "" if code == 0 else "tmux exited %d: %s" % (code, plain_text(termtext.visible(_text(err))[:120], 120)), counts


def screen_tail(lines: Sequence[str]) -> str:
    """The last 20 non-blank lines of a screen, without tmux's own `Pane is dead (status N, DATE)` line: what the program printed last. A capture is the whole window, so a trace that the program printed from the top
    row is followed by blank rows and by that line, and the last 20 raw lines would hold neither (recorded live, task 19)."""
    kept = [line for line in lines if line.strip() and not line.startswith("Pane is dead")]
    return "\n".join(_clip_lines(kept)[-20:])


def read_exit(ctx: "cli_discover.Ctx", session: Mapping[str, Any], timeout: float) -> Tuple[Optional[int], str]:
    """`(exit code, tail)` of a tui-test session whose program has ended: `exited` (or the signal) of `state`, and the last lines of the screen the program left (a Python or Rust crash prints its trace there:
    the tail is what lets `cli_results.py` see a panic with an exit code that is not a signal). `(None, "")` when `state` answers nothing that holds a code."""
    _code, data, ok, _why, _counts = _driver_call(ctx, session, "state", timeout=timeout)
    found = exit_of(data) if ok else None
    _code, screen, ok, _why, _counts = _driver_call(ctx, session, "viewport", timeout=timeout)
    lines = lines_of(screen) if ok else None
    return found, screen_tail(lines or [])


def cmd_step(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    action = args.action
    value = args.value
    try:
        if action == "type":
            value = check_text(value or "")
        elif action == "press":
            value = check_key(value or "")
        elif action == "expect-text":
            value = check_text(value or "")
        elif action == "expect-exit":
            if value is None or not value.isdigit() or int(value) > 255:
                raise ValueError("expect-exit takes an exit code of 0 to 255")
        elif value is not None:
            raise ValueError("%s takes no value" % action)
    except ValueError as exc:
        raise Stop(2, str(exc))
    timeout = args.timeout if args.timeout is not None else STEP_TIMEOUT
    if not 1 <= timeout <= 300:
        raise Stop(2, "--timeout is 1 to 300 seconds")
    ctx, session = _light(args, root, environ)
    if session["steps"] >= MAX_STEPS:
        raise Stop(4, "the session holds %d steps: down it and start another" % MAX_STEPS)
    values = [] if value is None else [value]
    code, data, ok, why, counts = _driver_call(ctx, session, action, *values, timeout=float(timeout))
    found: Optional[int] = None
    tail = ""
    asked = int(value) if action == "expect-exit" else None
    if action in ("wait-exit", "expect-exit") and session["driver"] == "tui-test" and ok:
        found, tail = read_exit(ctx, session, float(timeout))                 # `wait exit` says the program ended; its code is in `state`, the screen it left in `text`
        if found is None:
            ok, why = False, "the state answer holds no exit code"
        elif asked is not None and found != asked:
            ok, why = False, "the program exited with %d, not %d" % (found, asked)
    n = _next(tui_dir(ctx.run_dir) / "steps", r"\d{1,9}\.json")
    record = {"schema": STEP_SCHEMA, "n": n, "action": action, "value": value, "status": "ok" if ok else "failed", "why": why, "exit": code, "counts": counts}
    if action == "type":
        _add(session["input_counts"], counts_in(value))
    if action in ("wait-exit", "expect-exit"):
        seen = found if found is not None else (asked if ok else None)
        if seen is not None:                                   # `expected` is only "the code a step asked for": a crash signal in it is a `tui-crash` all the same (`cli_results.py`)
            session["exit"] = {"code": seen, "signal": cli_results.signal_of(seen), "expected": asked is not None and seen == asked, "tail": tail}
    if not ok:
        session["complete"] = False
        session["why"] = plain_text(why, 160)
    session["steps"] = n
    _add(session["counts"], counts, peak=True)
    write_json_atomic(tui_dir(ctx.run_dir) / "steps" / ("%d.json" % n), importkit.mask_parsed(record, ctx.root))
    write_session(ctx, session)
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "ran" if ok else "failed", "exit": 0 if ok else 4, "results": 1, "seconds": 0}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "step": n, "action": action, "status": record["status"], "why": why}) + "\n")
    return 0 if ok else 4


def read_raw(ctx: "cli_discover.Ctx") -> Tuple[Optional[bytes], bool]:
    """`(bytes, truncated)` of the tmux raw capture in the scratch folder (`pipe-pane`): a plain regular file, no link on the way (`importkit.read_plain`), the first megabyte. None when there is none."""
    path = _scratch(ctx) / RAW_FILE
    try:
        if not importkit.present(path):
            return None, False
    except importkit.Skip:
        return None, False                 # the caller names a capture that is not read as a problem of the session: never a clean count of zero
    try:
        data = importkit.read_plain(path, RAW_LIMIT, base=ctx.cli_dir, truncate=True)
    except importkit.Skip:
        return None, False
    return data, os.path.getsize(str(path)) > RAW_LIMIT if os.path.isfile(str(path)) else False


def _clip_lines(lines: Sequence[str]) -> List[str]:
    return [termtext.clean(line, limit=MAX_LINE * 4, tokens=True).text[:MAX_LINE] for line in lines[:MAX_LINES]]


def cmd_snapshot(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if _NAME_RE.fullmatch(args.name or "") is None:
        raise Stop(2, "--name is a plain word: letters, digits, `.`, `_` and `-`, at most 64 characters")
    ctx, session = _light(args, root, environ)
    timeout = STEP_TIMEOUT
    counts: Dict[str, int] = {}
    problems: List[str] = []
    clipboard: Optional[Dict[str, Any]] = None
    title = ""
    if session["driver"] == "tui-test":
        _code, data, ok, why, c = _driver_call(ctx, session, "viewport", timeout=timeout)
        lines = lines_of(data) if ok else None
        if lines is None:
            problems.append(why or "the viewport answer holds no lines")
        _add(counts, c)
        _code, data, ok, why, c = _driver_call(ctx, session, "clipboard", timeout=timeout)
        shown = text_of(data) if ok else None
        if shown is None:
            problems.append(why or "the clipboard answer was not understood")
        else:
            clipboard = {"present": bool(shown), "chars": len(shown), "sha16": importkit.sha16(shown) if shown else None, "text": termtext.clean(shown, limit=1024).text[:200]}
            if shown:
                _add(counts, {"osc52_write": 1})              # the emulator took an OSC 52 write: the clipboard holds what the program set
        _add(counts, c)
        _code, data, ok, why, c = _driver_call(ctx, session, "title", timeout=timeout)
        shown_title = text_of(data) if ok else None
        if shown_title is None:
            problems.append(why or "the title answer was not understood")
        else:
            title = termtext.clean(shown_title, limit=1024).text[:200]
        _add(counts, c)
        screen = lines
    else:
        # the pane's status is read BEFORE the screen: a program that crashes between the two reads would otherwise be seen as dead with a screen that does not yet hold its trace
        # (recorded live, task 19: a snapshot taken a moment after the crashing key held an empty screen and `Pane is dead`)
        _code, status, ok2, why2, _c2 = _driver_call(ctx, session, "status", timeout=timeout)
        _code, data, ok, why, c = _driver_call(ctx, session, "capture", timeout=timeout)
        screen = data.split("\n") if ok and isinstance(data, str) else None
        if screen is None:
            problems.append(why or "the capture holds no screen")
        if ok2 and isinstance(status, str):
            parts = status.strip().split(" ")
            if parts and parts[0] == "1":
                number = int(parts[1]) if len(parts) > 1 and parts[1].lstrip("-").isdigit() else None
                sig = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
                session["exit"] = {"code": 128 + sig if sig else number, "signal": sig, "expected": bool((session.get("exit") or {}).get("expected")),
                                   "tail": screen_tail(screen or [])}
        elif not ok2:
            problems.append(why2)
        _code, shown_title, ok3, why3, _c3 = _driver_call(ctx, session, "title", timeout=timeout)
        title = termtext.clean(shown_title, limit=1024).text[:200] if ok3 and isinstance(shown_title, str) else ""
        raw, truncated = read_raw(ctx)
        if raw is None:
            problems.append("the raw capture (pipe-pane) is missing: OSC 52 and title queries cannot be counted")
        else:
            try:
                termtext.quarantine(ctx.cli_dir / "quarantine", "tui-raw.bin", raw)
            except (OSError, ValueError):
                pass
            raw_counts = {k: v for k, v in termtext.clean(raw, limit=RAW_LIMIT).counts.items() if v}
            _add(counts, raw_counts)
            if truncated:
                problems.append("the raw capture is longer than %d bytes: its first part was counted" % RAW_LIMIT)
    complete = not problems and screen is not None
    n = session["steps"]
    document = {"schema": SNAPSHOT_SCHEMA, "name": args.name, "n": n, "driver": session["driver"], "target": session["target"], "size": list(SIZE), "viewport": _clip_lines(screen or []),
                "clipboard": clipboard, "title": title, "counts": counts, "complete": complete, "problems": [plain_text(p, 160) for p in problems]}
    _add(session["counts"], counts, peak=True)
    if not complete:
        session["complete"] = False
        session["why"] = plain_text("; ".join(problems), 200)
    if screen is not None:
        (tui_dir(ctx.run_dir) / "snapshots").mkdir(parents=True, exist_ok=True)
        write_json_atomic(tui_dir(ctx.run_dir) / "snapshots" / ("%s.json" % args.name), importkit.mask_parsed(document, ctx.root))
    write_session(ctx, session)
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "ran" if complete else "failed", "exit": 0 if complete else 4, "results": 1, "seconds": 0}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "snapshot": args.name, "complete": complete, "counts": counts, "problems": document["problems"]}) + "\n")
    if not complete:
        warn("the snapshot is incomplete: %s" % plain_text("; ".join(problems), 200))
        return 4
    return 0


# ---------------------------------------------------------------- down

def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    session = read_session(run_dir)
    ctx = cli_discover.Ctx(root, args.run, run_dir, None, cmdkit.lock_or_stop(), environ, None, None, None, False)
    ctx.runner = _runner()
    ctx.role = ROLE
    removed = target_run.cleanup(root, args.run, _runner())
    problem = cli_discover._stop_container(ctx)                                                        # the container is confirmed gone first: only then is its folder read and emptied
    if problem is None and session is not None and session.get("state") == "up" and session.get("driver") == "tmux":
        raw, _truncated = read_raw(ctx)
        if raw is not None:
            try:
                termtext.quarantine(ctx.cli_dir / "quarantine", "tui-raw.bin", raw)
            except (OSError, ValueError):
                pass
            counts = {k: v for k, v in termtext.clean(raw, limit=RAW_LIMIT).counts.items() if v}
            _add(session["counts"], counts, peak=True)
    left = problem or cli_discover._clear_scratch(_scratch(ctx))
    if session is not None and problem is not None:                          # the removal was not confirmed: the raw capture was not read, so the session is not complete; it stays up, and a second `down` tries again
        ours = plain_text("the container removal was not confirmed (%s): its raw capture was not read" % problem, 200)
        mine = session.get("unconfirmed_down")
        mine = mine if isinstance(mine, dict) else None
        if session.get("complete", True) is False and not (mine and mine.get("changed") and session.get("why") == mine.get("ours")):
            session["unconfirmed_down"] = {"changed": False}                 # already incomplete for a reason of its own (a failed step, a snapshot): that reason stays, this down changed nothing
        else:
            before = mine["before"] if mine and mine.get("changed") else {"complete": session.get("complete", True), "why": session.get("why")}
            session["unconfirmed_down"] = {"changed": True, "ours": ours, "before": before}
            session["complete"] = False
            session["why"] = ours
        write_session(ctx, session)
    elif session is not None:
        mine = session.pop("unconfirmed_down", None)
        if isinstance(mine, dict) and mine.get("changed") and session.get("why") == mine.get("ours"):     # a second `down` that succeeded read the capture the first could not: it undoes what the first one changed, and only that
            before = mine.get("before") if isinstance(mine.get("before"), dict) else {}
            session["complete"], session["why"] = before.get("complete", True), before.get("why")
            if session["why"] is None:
                session.pop("why", None)
        session["state"] = "down"
        write_session(ctx, session)
    sys.stdout.write(json.dumps({"tool": SCANNER, "removed": removed, "clean": left is None}) + "\n")
    if left is not None:
        warn("the session container or its scratch folder may be left behind: %s" % left)
        return 4
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tui_cmd.py", allow_abbrev=False, description="Drive a full-screen program of the CLI under test in a terminal that the runner owns.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run", required=True)
        p.add_argument("--target", metavar="cli:NAME", help="the cli target of the confirmed scope (default: the only one; later commands: the session's)")
        p.add_argument("--driver", choices=DRIVERS, default=None, help="tui-test, tmux (needs tmux 3.1 or later in the image) or auto (default)")
        p.add_argument("--flow", help="the flow whose approval a production action needs")

    p = sub.add_parser("up", help="start the session container and the program", allow_abbrev=False)
    common(p)
    p.add_argument("--dry-run", action="store_true", help="print the guard commands (one JSON list per line) and start nothing")
    p.add_argument("argv", nargs=argparse.REMAINDER, help="-- ARGV...: words after the program of the target")
    p.set_defaults(func=cmd_up, driver_default="auto")
    p = sub.add_parser("step", help="type, press a key, wait for text or for the exit", allow_abbrev=False)
    common(p)
    p.add_argument("action", choices=STEPS)
    p.add_argument("value", nargs="?", help="the text, the key, the text to wait for or the exit code")
    p.add_argument("--timeout", type=float, metavar="S", help="seconds a step may take (default %d, at most 300)" % STEP_TIMEOUT)
    p.set_defaults(func=cmd_step)
    p = sub.add_parser("snapshot", help="read the screen (and the clipboard and title state) into snapshots/<name>.json", allow_abbrev=False)
    common(p)
    p.add_argument("--name", required=True, help="a plain word naming the screen; a baseline of the same name in .deep-qa/snapshots/<target>/ is what it is compared with")
    p.set_defaults(func=cmd_snapshot)
    p = sub.add_parser("down", help="remove the session container and empty its scratch folder", allow_abbrev=False)
    common(p)
    p.set_defaults(func=cmd_down)
    return parser


def _default_driver(args: argparse.Namespace) -> None:
    if getattr(args, "driver", None) is None and getattr(args, "func", None) is cmd_up:
        args.driver = "auto"


def main(argv: Optional[Sequence[str]] = None) -> int:
    def build() -> argparse.ArgumentParser:
        parser = build_parser()
        original = parser.parse_args

        def parse(arguments: Any = None, namespace: Any = None) -> argparse.Namespace:
            parsed = original(arguments, namespace)
            _default_driver(parsed)
            return parsed
        parser.parse_args = parse                                              # type: ignore[method-assign]
        return parser
    return cmdkit.run_main(build, argv, {target_run.Refused: 4, target_run.StartFailed: 4})


if __name__ == "__main__":
    sys.exit(main())
