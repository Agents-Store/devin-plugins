"""Run the CLI under test and keep what it did: one JSON file per run in `runs/<run>/cli/runs/<n>.json`, for `cli_results.py` to turn into candidates.

`run --run R --target cli:NAME [--timeout S] [--stdin FILE] [--expect-exit N] [--input benign|malformed|unknown] [--repeat N] [--workdir PATH] [--env NAME=VALUE]... -- ARGV...` runs the program once with the words after `--`;
`batch --run R --plan FILE` runs the happy-path set (`<command> --help` for every command of `runs/<run>/cli/tree.json`, expecting exit 0, then the examples of the plan file, each with the
exit it expects); `down --run R` removes the run's target containers by label.

Every run is the hardened call path of `cli_discover.py` (no second one): `target_run.argv` (a read-only root, no capability, no network, the project read-only, a non-root user, the scratch folder
`runs/<run>/cli/scratch` as the only writable mount), inside `qa_guard.py run --target cli:NAME --surface cli --class <class>`. The class is `observe` for `<command words> --help` and `--version`
(the same class the discovery uses), `mutate` for every other run. The scratch folder is emptied before and after a call by descriptor, only after `docker rm -f` was confirmed; a container that is not
confirmed gone blocks the next call and makes the run `not_cleaned`. `--dry-run` prints the guard commands (one JSON list a line) and changes nothing on disk.

`--env NAME=VALUE` (repeatable, at most 8) gives the program a fixed, non-secret environment variable and `--workdir PATH` an absolute working folder inside the container (`/project` is the read-only project): both go to
`target_run.argv` and are held to its rules first (`check_run_env`: an upper-case name that is not `HOME` or `DO_NOT_TRACK`, no secret-like part such as TOKEN, SECRET, PASSWORD or KEY, a plain value of at most 256
characters; a workdir that is not `/`), so a refusal is a usage error before any container starts. A plan example takes the same two keys, `env` (an object) and `workdir`. A record keeps `env` and `workdir` only when
they were given.

What a run keeps (`schema: deep-qa/cli-run@1`): `argv`, `exit`, `signal` (`128 + n` is the signal `n`), `timed_out`, `stdout` and `stderr` (each read up to 64 KiB, cleaned by `termtext.clean`, then masked on
the parsed form), `counts` (what the sanitizer removed from the two streams: OSC 52, OSC 8 links, title and terminal queries, C1 controls...), `input_counts` (the same for the arguments and the
standard input: an output that only repeats them is an echo), `raw_sha256` (of each raw stream), `expect`, `input`, `status`. The raw bytes go only to `runs/<run>/cli/quarantine/` (mode 0600). A run
that was refused, could not be started, left a container behind or printed more than 64 KiB is a record with that `status`: an incomplete result, never a clean run.

`--repeat N` (1 to 5, default 2): a run that an oracle finds suspicious (`cli_results.suspects`) is run again in a fresh container up to N times in all, so that a candidate carries the same signature
twice (the plan-4 repeat rule); a run nobody finds suspicious runs once. The target's own exit codes 124 to 127 reach the host as 123 (the guard keeps the real one in its ledger), so 123 is never
read as the program's answer and `--expect-exit` takes 0 to 122.

`regress --run R [--dir DIR]` (also spelled `bats`) runs the `.bats` regression files that `codify.py` writes from confirmed CLI runs and passing terminal sessions, in the runner: the pinned bats trio mounted read-only
(each under the runner's tool folder, `provision.OPT_DIR`, which is also `BATS_LIB_PATH`), `--report-formatter junit`, `--network none`, a copy of the project in the scratch folder (the only writable mount; links are never followed
and nothing outside the project is read), class `mutate`. The program under test runs in its own image when that image has bash (a `test -x /bin/bash` probe, `observe`), else the result is `unsupported: no bash in the
image`; a `binary` target runs in the pinned `debian-slim`. `--dir` is a folder of the project (default: the files `codify.py plan` staged for the run); only regular `*.bats` files with a plain name are read, each at most
256 KiB. The result is `runs/<run>/cli/bats/<n>/result.json` (`deep-qa/cli-bats@1`: per file its SHA-256, tests, failures, skips and `passed`); `codify.py` copies a file only when the newest result that names it says it passed
with the same SHA-256 (`_passed_bats`, as `_passed_hurl` does for Hurl). A run that did not finish, a report that cannot be read and a container that is not confirmed gone make no file pass.

Exit codes: 0 a record was written for a program that ran (read `status`), 2 usage, 4 refused, could not run or not cleaned, 5 bad state. `--dry-run` exits 4 when the runner refused a command.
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import GUARD_CODES, GUARD_SLACK, guarded, loads_bounded, paths, write_json_atomic  # noqa: E402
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
import xmlsafe  # noqa: E402

RUNNER: Any = None                    # patchable: runner(argv, *, env, cwd, timeout, ...) -> (code, out, err); None is `cli_discover.RUNNER`, which is `cli_discover.bounded_runner`

SURFACE = "cli"
SCANNER = "cli-run"
RUN_SCHEMA = cli_results.RUN_SCHEMA
PLAN_SCHEMA = "deep-qa/cli-plan@1"
OUT_LIMIT = 64 * 1024                 # bytes read of each stream; more is `too_large`
DEFAULT_TIMEOUT = 20.0
MAX_TIMEOUT = 120.0
MAX_STDIN = 1024 * 1024
MAX_WORDS = 64
MAX_WORD = 1024
DEFAULT_REPEAT = 2
MAX_REPEAT = 5
MAX_PLAN_BYTES = 256 * 1024
MAX_EXAMPLES = 100
MAX_BATCH = 300                       # runs of one batch (help runs and examples together)
BATCH_DEADLINE = 900.0                # seconds for every run of one batch together
HELP_WORDS = ("--help", "--version")
INPUTS = cli_results.INPUTS
EXPECT_MAX = 122


# ---------------------------------------------------------------- the pure parts

def check_argv(words: Sequence[Any]) -> List[str]:
    """The words of a run: 0 to 64 strings of at most 1024 characters with no NUL. ValueError otherwise (`target_run.argv` holds them to its own rules again)."""
    if isinstance(words, (str, bytes)):
        raise ValueError("argv is a list of words")
    found = list(words)
    if len(found) > MAX_WORDS or not all(isinstance(w, str) and len(w) <= MAX_WORD and "\x00" not in w for w in found):
        raise ValueError("a run has at most %d words of at most %d characters, with no NUL" % (MAX_WORDS, MAX_WORD))
    return found


def is_help(words: Sequence[str]) -> bool:
    """True for `<plain command words> --help` and `<plain command words> --version`: the one shape that is run at `observe`. `-h` is never one (it is `--host` in many CLIs)."""
    if not words or words[-1] not in HELP_WORDS:
        return False
    return all(cli_discover.WORD_RE.fullmatch(w) is not None and not w.startswith("-") for w in words[:-1])


def run_class(words: Sequence[str]) -> str:
    """`observe` for a help request, `mutate` for every other run: the class the guard is asked for."""
    return "observe" if is_help(words) else "mutate"


def read_stdin(root: Path, value: str) -> bytes:
    """The bytes of the project file `value` that is handed to the program as its standard input: at most `MAX_STDIN`. Stop 2 for a path that is outside the project (links in the folders on the way
    are followed, and the folder they lead to must be inside), is under the state folder `.deep-qa/` (the ledger, the scope and the approvals are no input of a program under test), is a link
    itself, is not a regular file or is longer than the limit. The file is opened once with `O_NOFOLLOW` and `O_NONBLOCK` and read for at most one byte over the limit: what is checked is
    what is read, and a file that grows after it was opened is cut, never read whole."""
    base = os.path.realpath(os.fspath(root))
    candidate = os.path.normpath(os.path.join(base, value))
    folder, name = os.path.split(candidate)
    real = os.path.realpath(folder)
    inside = real == base or real.startswith(base + os.sep)
    parts = os.path.relpath(real, base).split(os.sep) if inside else []
    if not name or not inside:
        raise Stop(2, "--stdin is outside the project: %s (keep the file inside the project folder; a link that leads out does not count)" % plain_text(value, 80))
    if (parts[:1] == [paths.STATE_DIR]) or (parts == ["."] and name == paths.STATE_DIR):
        raise Stop(2, "--stdin is under %s/, the state of the QA run: %s" % (paths.STATE_DIR, plain_text(value, 80)))
    try:
        fd = os.open(os.path.join(real, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise Stop(2, "--stdin is not a plain file of the project (a missing file and a link are both refused): %s" % plain_text(value, 80))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Stop(2, "--stdin is not a regular file: %s" % plain_text(value, 80))
        data = os.read(fd, MAX_STDIN + 1)
        while len(data) <= MAX_STDIN:                         # a regular file is read whole by one call; this only keeps the bound if the kernel returns less
            more = os.read(fd, MAX_STDIN + 1 - len(data))
            if not more:
                break
            data += more
    finally:
        os.close(fd)
    if len(data) > MAX_STDIN:
        raise Stop(2, "--stdin is larger than %d bytes" % MAX_STDIN)
    return data


def counts_of(*texts: Any) -> Dict[str, int]:
    """The non-zero counts `termtext` finds in the texts (bytes or text), added together: what the arguments and the standard input carried."""
    total: Dict[str, int] = {}
    for text in texts:
        for key, count in termtext.clean(text).counts.items():
            if count:
                total[key] = total.get(key, 0) + count
    return total


def merge_counts(*parts: Mapping[str, int]) -> Dict[str, int]:
    total: Dict[str, int] = {}
    for part in parts:
        for key, count in part.items():
            if count:
                total[key] = total.get(key, 0) + count
    return total


MAX_ENV = 8                           # `--env` pairs (or the keys of a plan example's `env`) of one run


def check_run_env(pairs: Any, workdir: Any) -> "tuple[Optional[Dict[str, str]], Optional[str]]":
    """`(env, workdir)` of one run, `None` for what was not given: `pairs` is None, a list of `NAME=VALUE` words (split at the first `=`) or, from a plan example, an object of names to values; at most `MAX_ENV`.
    Stop 2 for a pair with no `=`, a name given twice, a value that is not text, more than `MAX_ENV` pairs, and for what the runner itself refuses (`provision._fixed_env_args`: an upper-case name that is not
    `HOME` or `DO_NOT_TRACK`, a secret-like part of a name, a value of more than 256 plain characters; `target_run.argv`: a workdir is an absolute container path other than `/`), with the runner's own sentence,
    so nothing is started for a run the runner would refuse."""
    env: Dict[str, str] = {}
    if pairs is None:
        items = []
    elif isinstance(pairs, Mapping):
        items = list(pairs.items())
    elif isinstance(pairs, (list, tuple)):
        items = []
        for pair in pairs:
            if not isinstance(pair, str) or "=" not in pair:
                raise Stop(2, "--env is NAME=VALUE: %s" % plain_text(str(pair), 60))
            name, value = pair.split("=", 1)
            items.append((name, value))
    else:
        raise Stop(2, "env is a list of NAME=VALUE words or an object of names to values")
    if len(items) > MAX_ENV:
        raise Stop(2, "a run takes at most %d environment variables" % MAX_ENV)
    for name, value in items:
        if not isinstance(name, str) or not isinstance(value, str):
            raise Stop(2, "the name and the value of an environment variable are text: %s" % plain_text(str(name), 60))
        if name in env:
            raise Stop(2, "the environment variable %s is given twice" % plain_text(name, 60))
        env[name] = value
    if env:
        try:
            provision._fixed_env_args(env)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 200))
    if workdir is not None and (not isinstance(workdir, str) or provision._CONTAINER_PATH_RE.fullmatch(workdir) is None or workdir == "/" or workdir.startswith("//")):
        raise Stop(2, "a workdir is an absolute container path other than / (the project is at /project, the writable folder at /scratch): %s" % plain_text(str(workdir), 60))
    return (env or None), workdir


# ---------------------------------------------------------------- one call

@dataclass
class Outcome:
    """What one call said, before it is made a record: `status` is `ok`, `timeout`, `too_large`, `refused`, `failed`, `not_cleaned` or `not_run`."""
    status: str
    code: Optional[int] = None
    out: bytes = b""
    err: bytes = b""
    why: str = ""
    reason: str = ""
    seconds: float = 0.0
    over: Dict[str, bool] = field(default_factory=lambda: {"stdout": False, "stderr": False})
    raw: bytes = b""                      # the bytes as the runner returned them (at most one byte over the limit), for the quarantine file of the record's number
    harvested: Any = None                 # what `call_built`'s `harvest` read from the scratch folder after the container was confirmed gone (None: nothing read)


def _bytes(value: Any) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return (value or "").encode("utf-8", "surrogatepass") if isinstance(value, str) else b""


def _runner() -> Any:
    return RUNNER if RUNNER is not None else cli_discover.RUNNER


def target_command(ctx: "cli_discover.Ctx", words: Sequence[str], *, interactive: bool, env: Optional[Mapping[str, str]] = None, workdir: Optional[str] = None) -> List[str]:
    """The runner's `docker run` for the target with `words` after its own `run`. `-i` only when a standard input is handed in; `env` and `workdir` (`check_run_env` has held them to the runner's rules) only when given. ValueError or `target_run.Refused` for anything the runner refuses. On a
    dry run nothing is made on disk."""
    if not ctx.dry:
        ctx.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        tighten_folder(ctx.scratch)
    return target_run.argv(ctx.launch, list(words), root=ctx.root, run_id=ctx.run_id, lock=ctx.lock, name=target_run.name(ctx.run_id, ctx.role), network=ctx.network, scratch=ctx.scratch,
                           image=ctx.image, environ=ctx.environ, interactive=interactive, env=dict(env) if env else None, workdir=workdir, dry_run=ctx.dry)


def runner_command(ctx: "cli_discover.Ctx", command: Sequence[str], *, tool_mounts: Sequence[Any] = (), env: Optional[Mapping[str, str]] = None, workdir: Optional[str] = None,
                   interactive: bool = False) -> List[str]:
    """The runner's `docker run` for a program of the caller's own (`command` replaces the target's `run`: the bats runner, the fuzz driver, a probe of the image) in the target's image, or in the pinned
    `debian-slim` for a `binary` target: the same hardened command as `target_command` (read-only root, no capability, `--network none`, the project read-only, a non-root user, the scratch folder as
    the only writable mount), with the pinned tools mounted read-only at `/opt/<name>` (`provision.check_tool_mount`). ValueError or `target_run.Refused` for anything the runner refuses."""
    if not ctx.dry:
        ctx.scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        tighten_folder(ctx.scratch)
    return target_run.argv(ctx.launch, [], root=ctx.root, run_id=ctx.run_id, lock=ctx.lock, name=target_run.name(ctx.run_id, ctx.role), network=ctx.network, scratch=ctx.scratch, image=ctx.image,
                           environ=ctx.environ, interactive=interactive, command=list(command), tool_mounts=list(tool_mounts), env=dict(env or {}), workdir=workdir, dry_run=ctx.dry)


class StageError(Exception):
    """The files a call needs in the scratch folder could not be put there (a project that is too large, a folder that cannot be written): nothing was started."""


def call_built(ctx: "cli_discover.Ctx", command: Sequence[str], *, cls: str, timeout: float, stdin: Optional[bytes] = None, stage: Any = None, harvest: Any = None,
               limit: int = OUT_LIMIT, surface: str = SURFACE, runner: Any = None) -> Outcome:
    """One call of an already built runner command: the guard command at class `cls`, the container removed (and confirmed) before the host touches the scratch folder, the folder emptied before and after.
    `stage(ctx)` (optional) puts files into the emptied scratch folder before the container starts (a StageError is a `failed` call that started nothing); `harvest(ctx)` (optional) reads what the container left, and
    runs only when the container is CONFIRMED gone and before the folder is emptied: its answer is `Outcome.harvested`. Never raises for what the program does."""
    guard = guarded(ctx.root, ctx.target, cls, ctx.run_id, surface, timeout + GUARD_SLACK, command, ctx.flow)
    if ctx.dry:
        sys.stdout.write(json.dumps(guard) + "\n")
        return Outcome("not_run", why="dry run")
    if ctx.container_unconfirmed:                                   # an earlier removal failed: that container may still run and write, and the next one would take its name
        left = cli_discover._stop_container(ctx)
        left = None if left is None else "the container of an earlier call is still not confirmed gone (%s): nothing was cleared or started" % left
    else:
        left = None
    left = left or cli_discover._clear_scratch(ctx.scratch)
    if left is not None:
        return Outcome("not_cleaned", why="before the run: %s" % left)
    if stage is not None:
        try:
            stage(ctx)
        except (StageError, OSError, ValueError) as exc:
            after = cli_discover._clear_scratch(ctx.scratch)
            why = "the files of the call could not be put in the scratch folder: %s" % plain_text(str(exc), 160)
            return Outcome("not_cleaned", why="%s; %s" % (why, after)) if after is not None else Outcome("failed", why=why, reason="stage")
    ctx.calls += 1
    began = time.monotonic()
    try:
        code, out, err = (runner if runner is not None else _runner())(guard, env=scanrun.guard_env(ctx.environ), cwd=str(ctx.root), timeout=timeout + GUARD_SLACK, stdin=stdin, limit=limit, binary=True)
    except BaseException:
        cli_discover.settle(ctx)
        raise
    problem = cli_discover._stop_container(ctx)
    harvested: Any = None
    if problem is None and harvest is not None:                    # only a container that is confirmed gone: one that still runs could write what is read here
        try:
            harvested = harvest(ctx)
        except (OSError, ValueError, importkit.Skip):
            harvested = None
    problem = problem or cli_discover._clear_scratch(ctx.scratch)
    seconds = round(time.monotonic() - began, 3)
    raw_out, raw_err = _bytes(out), _bytes(err)
    over = {"stdout": len(raw_out) > limit, "stderr": len(raw_err) > limit}
    outcome = Outcome("ok", code, raw_out[:limit], raw_err[:limit], seconds=seconds, over=over, raw=b"--- stdout\n" + raw_out + b"\n--- stderr\n" + raw_err + b"\n", harvested=harvested)
    if problem is not None:
        outcome.status, outcome.why = "not_cleaned", problem
    elif code == 124:
        outcome.status, outcome.why = "timeout", "no exit within %d seconds" % timeout
    elif code in GUARD_CODES:
        outcome.status = "refused" if code == 125 else "failed"
        outcome.why, outcome.reason = cli_discover._reason(termtext.clean(raw_err, limit=limit).text, code)
    elif code == 123:
        outcome.status, outcome.why, outcome.reason = "failed", "the engine could not run the container, or the program exited 124 to 127 (the guard reports both as 123)", "engine"
    elif over["stdout"] or over["stderr"]:
        outcome.status, outcome.why = "too_large", "more than %d bytes on a stream" % limit
    return outcome


def execute(ctx: "cli_discover.Ctx", words: Sequence[str], *, cls: str, timeout: float, stdin: Optional[bytes], env: Optional[Mapping[str, str]] = None, workdir: Optional[str] = None) -> Outcome:
    """One run of the program: the guard command at class `cls`, through the runner with the 64 KiB and the time bound, the container removed (and confirmed) before the host touches the scratch
    folder, the folder emptied before and after. Never raises for what the program does."""
    try:
        command = target_command(ctx, words, interactive=stdin is not None, env=env, workdir=workdir)
    except (ValueError, target_run.Refused) as exc:
        ctx.refusals.append("the runner refused the command: %s" % plain_text(str(exc), 160))
        return Outcome("not_run", why=ctx.refusals[-1])
    return call_built(ctx, command, cls=cls, timeout=timeout, stdin=stdin)


def quarantine(ctx: "cli_discover.Ctx", n: int, raw: bytes) -> None:
    """The raw bytes of run number `n`, the only place they are kept: `runs/<run>/cli/quarantine/run-<n>.raw`, mode 0600, never printed. `n` is the number of the record
    (`store` reserves it with O_EXCL, so two invocations never share one): a file of an earlier invocation is never written over."""
    try:
        termtext.quarantine(ctx.cli_dir / "quarantine", "run-%d.raw" % n, raw)
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------- the record

def reserve(folder: Path) -> "tuple[int, Path]":
    """The next free `runs/<n>.json`, reserved with O_EXCL (two writers never share a number)."""
    folder.mkdir(parents=True, exist_ok=True)
    taken = [int(p.stem) for p in folder.iterdir() if re.fullmatch(r"\d{1,9}\.json", p.name)]
    n = max(taken, default=0) + 1
    while True:
        path = folder / ("%d.json" % n)
        try:
            os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644))
            return n, path
        except FileExistsError:
            n += 1


def make_record(ctx: "cli_discover.Ctx", words: Sequence[str], outcome: Outcome, *, cls: str, kind: str, input_class: str, expect: Optional[int], timeout: float,
                stdin: Optional[bytes], group: str, attempt: int, env: Optional[Mapping[str, str]] = None, workdir: Optional[str] = None) -> Dict[str, Any]:
    """The `deep-qa/cli-run@1` document of one run, masked on its parsed form. `env` and `workdir` are keys of the record only when the run was given them. Both streams are sanitized by `termtext.clean` (at most 64 KiB read) before anything is stored; a run that did not
    finish keeps no output (what a container that was not cleaned said is not trusted)."""
    finished = outcome.status in cli_results.FINISHED
    cleaned_out = termtext.clean(outcome.out, limit=OUT_LIMIT)
    cleaned_err = termtext.clean(outcome.err, limit=OUT_LIMIT)
    code = outcome.code if outcome.status == "ok" else (124 if outcome.status == "timeout" else None)
    record: Dict[str, Any] = {
        "schema": RUN_SCHEMA, "target": ctx.target, "argv": list(words), "kind": kind, "input": input_class, "class": cls, "group": group, "attempt": attempt, "status": outcome.status,
        "why": outcome.why, "exit": code, "signal": cli_results.signal_of(code) if outcome.status == "ok" else None, "timed_out": outcome.status == "timeout", "timeout": timeout,
        "seconds": outcome.seconds, "expect": expect,
        "stdout": cleaned_out.text[:OUT_LIMIT] if finished or outcome.status == "too_large" else "", "stderr": cleaned_err.text[:OUT_LIMIT] if finished or outcome.status == "too_large" else "",
        "counts": merge_counts(cleaned_out.counts, cleaned_err.counts) if finished else {},
        "input_counts": counts_of(" ".join(words), *([stdin] if stdin is not None else [])),
        "raw_sha256": {"stdout": cleaned_out.raw_sha256, "stderr": cleaned_err.raw_sha256}, "truncated": dict(outcome.over),
        "stdin_sha256": importkit.sha16(stdin.hex()) if stdin is not None else None}
    if env:
        record["env"] = dict(env)
    if workdir is not None:
        record["workdir"] = workdir
    return importkit.mask_parsed(record, ctx.root)


def store(ctx: "cli_discover.Ctx", record: Dict[str, Any]) -> int:
    """Write the record as the next `runs/<n>.json`; its number."""
    n, path = reserve(ctx.cli_dir / "runs")
    record["n"] = n
    write_json_atomic(path, record)
    return n


# ---------------------------------------------------------------- run, with the repeat of a suspicious run

@dataclass
class Result:
    records: List[Dict[str, Any]] = field(default_factory=list)
    numbers: List[int] = field(default_factory=list)


def run_once(ctx: "cli_discover.Ctx", words: Sequence[str], *, kind: str, input_class: str, expect: Optional[int], timeout: float, stdin: Optional[bytes], repeat: int,
             cls: Optional[str] = None, env: Optional[Mapping[str, str]] = None, workdir: Optional[str] = None) -> Result:
    """One command, run once and again (in a fresh container each time) while an oracle finds it suspicious, up to `repeat` runs in all. Nothing is written on a dry run."""
    cls = cls or run_class(words)
    extra = ([("env:" + "\x00".join("%s=%s" % item for item in sorted(env.items())))] if env else []) + ([("workdir:" + workdir)] if workdir is not None else [])      # only when given: the group of a run without them is what it always was
    group = importkit.sha16("\x00".join(words), stdin.hex() if stdin is not None else "-", input_class, *extra)
    result = Result()
    attempt = 0
    while True:
        attempt += 1
        outcome = execute(ctx, words, cls=cls, timeout=timeout, stdin=stdin, env=env, workdir=workdir)
        if outcome.status == "not_run":
            return result
        record = make_record(ctx, words, outcome, cls=cls, kind=kind, input_class=input_class, expect=expect, timeout=timeout, stdin=stdin, group=group, attempt=attempt, env=env, workdir=workdir)
        number = store(ctx, record)
        if outcome.raw:
            quarantine(ctx, number, outcome.raw)
        result.numbers.append(number)
        result.records.append(record)
        if outcome.status not in cli_results.FINISHED or attempt >= repeat or not any(not s.get("echo") for s in cli_results.suspects(record)):
            return result


def summary(result: Result) -> Dict[str, Any]:
    last = result.records[-1] if result.records else {}
    found = sorted({s["oracle"] for r in result.records for s in cli_results.suspects(r) if not s.get("echo")})
    return {"runs": result.numbers, "status": last.get("status"), "exit": last.get("exit"), "signal": last.get("signal"), "timed_out": last.get("timed_out"), "suspect": found}


def _incomplete(result: Result) -> bool:
    return any(r.get("status") in cli_results.INCOMPLETE for r in result.records)


# ---------------------------------------------------------------- commands

def _context(args: argparse.Namespace, root: Path, environ: Mapping[str, str], role: str = cli_discover.ROLE, *, sandbox_network: bool = True) -> "cli_discover.Ctx":
    """The context of a command. `sandbox_network=False` (the fuzz harness) keeps `--network none` whatever the target's `network` field says, and does not need the sandbox."""
    ctx = cli_discover._prepare(args, root, environ, sandbox_network=sandbox_network)
    ctx.runner = _runner()
    ctx.role = role
    if not ctx.dry:
        ctx.cli_dir.mkdir(parents=True, exist_ok=True)
        cli_discover._stop_container(ctx)       # a container that an earlier command left behind (it carries the one fixed name) is removed first; one that cannot be confirmed gone blocks every run below
    return ctx


def _timeout(args: argparse.Namespace) -> float:
    value = args.timeout if args.timeout is not None else DEFAULT_TIMEOUT
    if not 1 <= value <= MAX_TIMEOUT:
        raise Stop(2, "--timeout is 1 to %d seconds" % MAX_TIMEOUT)
    return float(value)


def _words(args: argparse.Namespace) -> List[str]:
    words = list(args.argv)
    if words[:1] == ["--"]:
        words = words[1:]
    try:
        return check_argv(words)
    except ValueError as exc:
        raise Stop(2, str(exc))


def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    timeout = _timeout(args)
    words = _words(args)
    if args.expect_exit is not None and not 0 <= args.expect_exit <= EXPECT_MAX:
        raise Stop(2, "--expect-exit is 0 to %d (the target's own 124 to 127 reach the host as 123)" % EXPECT_MAX)
    if not 1 <= args.repeat <= MAX_REPEAT:
        raise Stop(2, "--repeat is 1 to %d" % MAX_REPEAT)
    input_class = args.input or ("benign" if args.expect_exit is not None or is_help(words) else "unknown")
    if args.expect_exit is not None and input_class == "malformed":
        raise Stop(2, "--expect-exit records a documented use that must end with that exit, so the input is benign: drop --input malformed "
                      "(a refused bad use that ends with exit 2 is a valid example: `--expect-exit 2` alone, or an `expect: 2` example in the plan)")
    env, workdir = check_run_env(args.env, args.workdir)
    stdin = read_stdin(root, args.stdin) if args.stdin else None
    ctx = _context(args, root, environ)
    began = time.monotonic()
    kind = "help" if is_help(words) else ("example" if args.expect_exit is not None else "run")
    try:
        result = run_once(ctx, words, kind=kind, input_class=input_class, expect=args.expect_exit, timeout=timeout, stdin=stdin, repeat=args.repeat, env=env, workdir=workdir)
    finally:
        if not ctx.dry:
            left = cli_discover.settle(ctx)
            if left is not None:
                warn("the target's container or scratch folder may be left behind: %s (cli_cmd.py down removes the run's containers by label)" % left)
    if ctx.dry:
        for text in ctx.refusals:
            warn(text)
        return 4 if ctx.refusals else 0
    bad = _incomplete(result)
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "failed" if bad else "ran", "exit": 4 if bad else 0, "results": len(result.records),
                                         "seconds": round(time.monotonic() - began, 1), **({"error": "a run did not finish"} if bad else {})}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(ctx.cli_dir / "runs"), **summary(result)}) + "\n")
    if bad:
        warn("the run did not finish (%s): that is an incomplete result, not a clean run" % plain_text(str(result.records[-1].get("why")), 160))
        return 4
    return 0


def _plan_examples(root: Path, raw: str) -> List[Dict[str, Any]]:
    path = cmdkit.file_arg(root, raw, "--plan", MAX_PLAN_BYTES)
    try:
        document = loads_bounded(path.read_text(encoding="utf-8"), 16)
    except (ValueError, OSError, UnicodeError):
        raise Stop(2, "--plan is not JSON")
    if not isinstance(document, dict) or document.get("schema") != PLAN_SCHEMA or not isinstance(document.get("examples"), list):
        raise Stop(2, "--plan is a %s document: {\"schema\": \"%s\", \"examples\": [{\"argv\": [...], \"expect\": 0}]}" % (PLAN_SCHEMA, PLAN_SCHEMA))
    found: List[Dict[str, Any]] = []
    for item in document["examples"][:MAX_EXAMPLES]:
        if not isinstance(item, dict):
            raise Stop(2, "an example is an object with `argv`")
        try:
            words = check_argv(item.get("argv", []))
        except ValueError as exc:
            raise Stop(2, str(exc))
        expect = item.get("expect", 0)
        if not isinstance(expect, int) or isinstance(expect, bool) or not 0 <= expect <= EXPECT_MAX:
            raise Stop(2, "the `expect` of an example is an exit code of 0 to %d" % EXPECT_MAX)
        env, workdir = check_run_env(item.get("env"), item.get("workdir"))
        found.append({"argv": words, "expect": expect, "env": env, "workdir": workdir})
    if len(document["examples"]) > MAX_EXAMPLES:
        warn("the plan has more than %d examples: the first %d are run" % (MAX_EXAMPLES, MAX_EXAMPLES))
    return found


def help_commands(tree: Optional[Mapping[str, Any]]) -> List[List[str]]:
    """`<command path> --help` for every command of the tree whose words are all plain (a name that is not is never an argv word); the root first, in the order of the tree."""
    found: List[List[str]] = []
    for node in (tree or {}).get("nodes", []):
        path = node.get("path") if isinstance(node, dict) else None
        if isinstance(path, list) and len(path) <= cli_discover.MAX_DEPTH and all(isinstance(w, str) and cli_discover.WORD_RE.fullmatch(w) for w in path):
            found.append(list(path) + ["--help"])
    return found


def cmd_batch(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    timeout = _timeout(args)
    examples = _plan_examples(root, args.plan)
    ctx = _context(args, root, environ)
    try:
        tree = cli_discover.read_tree(ctx.run_dir)
    except ValueError as exc:
        raise Stop(5, plain_text(str(exc), 200))
    if tree is None:
        warn("the run has no tree.json (cli_discover.py tree): only the examples of the plan are run")
    jobs: List[Dict[str, Any]] = [{"argv": w, "expect": 0, "kind": "help"} for w in help_commands(tree)]
    jobs += [{"argv": e["argv"], "expect": e["expect"], "kind": "example", "env": e["env"], "workdir": e["workdir"]} for e in examples]
    if len(jobs) > MAX_BATCH:
        warn("the batch is cut at %d runs of %d" % (MAX_BATCH, len(jobs)))
    began = time.monotonic()
    done = bad = 0
    complete = True
    try:
        for job in jobs[:MAX_BATCH]:
            if time.monotonic() - began > BATCH_DEADLINE:
                complete = False
                warn("the batch stopped at its time limit (%d s): %d run(s) were not made" % (BATCH_DEADLINE, len(jobs[:MAX_BATCH]) - done))
                break
            if ctx.refused_in_a_row >= cli_discover.GIVE_UP_AFTER:
                complete = False
                warn("the target could not be run %d times in a row: the rest was not tried" % cli_discover.GIVE_UP_AFTER)
                break
            result = run_once(ctx, job["argv"], kind=job["kind"], input_class="benign", expect=job["expect"], timeout=timeout, stdin=None, repeat=args.repeat,
                              env=job.get("env"), workdir=job.get("workdir"))
            done += 1
            for record in result.records[-1:]:
                if record["status"] in cli_results.INCOMPLETE:
                    bad += 1
                    ctx.refused_in_a_row += 1
                else:
                    ctx.refused_in_a_row = 0
    finally:
        if not ctx.dry:
            left = cli_discover.settle(ctx)
            if left is not None:
                warn("the target's container or scratch folder may be left behind: %s" % left)
    if ctx.dry:
        for text in ctx.refusals:
            warn(text)
        return 4 if ctx.refusals else 0
    failed = bad > 0 or not complete
    if bad > 0:
        warn("%d of %d runs did not finish: an incomplete result, not a clean run" % (bad, done))
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "failed" if failed else "ran", "exit": 4 if failed else 0, "results": done,
                                         "seconds": round(time.monotonic() - began, 1), **({"error": "a run did not finish"} if failed else {})}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(ctx.cli_dir / "runs"), "runs": done, "incomplete": bad, "complete": complete, "examples": len(examples)}) + "\n")
    return 4 if failed else 0


def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    del run_dir
    removed = target_run.cleanup(root, args.run, _runner())
    sys.stdout.write(json.dumps({"tool": SCANNER, "removed": removed}) + "\n")
    return 0


# ---------------------------------------------------------------- the regression files (bats)

BATS_ROLE = "bats"                      # the container is `qa-<run>-bats`
BATS_SCHEMA = "deep-qa/cli-bats@1"
BATS_FOLDER = "bats"                    # runs/<run>/cli/bats/: `candidates/` (staged by `codify.py plan`) and one numbered folder per run
BATS_STAGED = "candidates"
BATS_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,94}\.bats", re.ASCII)
MAX_BATS_FILES = 100
MAX_BATS_BYTES = 256 * 1024
BATS_TIMEOUT = 300.0
BATS_MAX_TIMEOUT = 1800.0
BATS_TOOLS = ("bats", "bats-support", "bats-assert")
BATS_BIN = provision.OPT_DIR + "/bats/bin/bats"
TUI_BIN = provision.OPT_DIR + "/tui-test/tui-test"
BASH_PROBE = ("test", "-x", "/bin/bash")
BATS_REPORT_BYTES = 4 * 1024 * 1024
BATS_TAIL = 4000
PROJECT_COPY = "project"                # scratch/project: the copy of the project the tests run in (the working folder)
COPY_SKIP = frozenset((".git", ".hg", ".svn", ".deep-qa", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache"))
MAX_COPY_FILES = 5000
MAX_COPY_DIRS = 2000
MAX_COPY_BYTES = 64 * 1024 * 1024
MAX_COPY_FILE = 16 * 1024 * 1024
MAX_COPY_DEPTH = 24
_DIR_OPEN = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_OPEN = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def scratch_owner() -> Optional[Tuple[int, int]]:
    """`(uid, gid)` that every folder and file put into the scratch folder is handed to, by descriptor: the container user (`provision.unprivileged_user()`) when this process is root (a container that never
    runs as root could not read what root made, and the mode of a file is never opened for another user to make up for it); None for a caller that is not root, whose own files the container user already is
    (Task 4: `provision.hand_over`)."""
    if os.geteuid() != 0:
        return None
    uid, gid = (int(part) for part in provision.unprivileged_user().split(":"))
    return uid, gid


def hand_fd(fd: int, owner: Optional[Tuple[int, int]]) -> None:
    if owner is not None:
        os.fchown(fd, owner[0], owner[1])


def tighten_folder(path: Path) -> None:
    """The scratch folder itself, opened by name with O_NOFOLLOW and set to 0700 by descriptor: `mkdir(mode=0o700, exist_ok=True)` does not narrow a folder that was already there with a wider mode."""
    try:
        fd = os.open(os.fspath(path), _DIR_OPEN)
    except OSError:
        raise ValueError("the scratch folder cannot be opened as a plain folder (a link is refused)") from None
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


@dataclass
class CopyStats:
    files: int = 0
    dirs: int = 0
    bytes: int = 0
    links: int = 0                      # links that were not copied and not followed
    special: int = 0                    # sockets, pipes, devices
    skipped: int = 0                    # folders and files left out by name (`COPY_SKIP`)

    def as_dict(self) -> Dict[str, int]:
        return {"files": self.files, "bytes": self.bytes, "dirs": self.dirs, "links_skipped": self.links, "special_skipped": self.special, "left_out": self.skipped}


def _copy_tree(source_fd: int, dest_fd: int, depth: int, stats: CopyStats, owner: Optional[Tuple[int, int]]) -> None:
    if depth > MAX_COPY_DEPTH:
        raise StageError("the project is nested more than %d folders deep" % MAX_COPY_DEPTH)
    for name in sorted(os.listdir(source_fd)):
        if name in COPY_SKIP:
            stats.skipped += 1
            continue
        try:
            info = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        except OSError:
            stats.special += 1
            continue
        if stat.S_ISLNK(info.st_mode):                                 # never followed, never copied: a link may lead anywhere
            stats.links += 1
        elif stat.S_ISDIR(info.st_mode):
            try:
                sub = os.open(name, _DIR_OPEN, dir_fd=source_fd)
            except OSError:                                            # swapped for a link since the listing
                stats.links += 1
                continue
            try:
                stats.dirs += 1
                if stats.dirs > MAX_COPY_DIRS:
                    raise StageError("the project holds more than %d folders" % MAX_COPY_DIRS)
                os.mkdir(name, 0o700, dir_fd=dest_fd)
                made = os.open(name, _DIR_OPEN, dir_fd=dest_fd)
                try:
                    os.fchmod(made, 0o700)                              # private to the container user: `hand_fd` gives it the folder when this process is root
                    hand_fd(made, owner)
                    _copy_tree(sub, made, depth + 1, stats, owner)
                finally:
                    os.close(made)
            finally:
                os.close(sub)
        elif stat.S_ISREG(info.st_mode):
            try:
                source = os.open(name, _FILE_OPEN, dir_fd=source_fd)
            except OSError:
                stats.links += 1
                continue
            try:
                found = os.fstat(source)
                if not stat.S_ISREG(found.st_mode) or (found.st_dev, found.st_ino) != (info.st_dev, info.st_ino):
                    stats.special += 1
                    continue
                stats.files += 1
                if stats.files > MAX_COPY_FILES:
                    raise StageError("the project holds more than %d files" % MAX_COPY_FILES)
                out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dest_fd)
                try:
                    os.fchmod(out, 0o700 if found.st_mode & 0o111 else 0o600)         # the source's owner bit only: a 0600 `.env` stays 0600
                    hand_fd(out, owner)
                    left = MAX_COPY_FILE + 1
                    while left > 0:
                        block = os.read(source, min(1 << 20, left))
                        if not block:
                            break
                        left -= len(block)
                        stats.bytes += len(block)
                        if stats.bytes > MAX_COPY_BYTES:
                            raise StageError("the project is larger than %d MiB" % (MAX_COPY_BYTES >> 20))
                        os.write(out, block)
                    if left <= 0:
                        raise StageError("a file of the project is larger than %d MiB" % (MAX_COPY_FILE >> 20))
                finally:
                    os.close(out)
            finally:
                os.close(source)
        else:
            stats.special += 1


def copy_project(root: Path, dest: Path) -> CopyStats:
    """A copy of the project folder at `dest` (a folder that does not exist yet, below a real scratch folder), for the tests to write in. Every folder and file is opened by name relative to a descriptor with
    `O_NOFOLLOW`: a link is never followed and never copied (counted in `links`), a socket, a pipe or a device is left out, and what is copied is what was opened (the inode is compared with the listing), so
    nothing outside the project is read, however a link or a swap is arranged. `COPY_SKIP` names are left out at every depth (the state folder, `.git`, `node_modules`, caches). Folders are made 0700 and files
    0600 (0700 where the source had an execute bit) and, when this process is root, handed by descriptor to the container user (`scratch_owner`); the scratch folder itself is narrowed to 0700 first. StageError for a project of more than `MAX_COPY_FILES` files, `MAX_COPY_BYTES` bytes, one file over `MAX_COPY_FILE` bytes or a
    folder nested deeper than `MAX_COPY_DEPTH`; the partial copy is left for the scratch clear."""
    stats = CopyStats()
    owner = scratch_owner()
    source = os.open(os.fspath(root), _DIR_OPEN)
    try:
        parent = os.open(os.fspath(Path(dest).parent), _DIR_OPEN)
        try:
            if stat.S_IMODE(os.fstat(parent).st_mode) != 0o700:
                os.fchmod(parent, 0o700)
            os.mkdir(Path(dest).name, 0o700, dir_fd=parent)
            target = os.open(Path(dest).name, _DIR_OPEN, dir_fd=parent)
            try:
                os.fchmod(target, 0o700)
                hand_fd(target, owner)
                _copy_tree(source, target, 0, stats, owner)
            finally:
                os.close(target)
        finally:
            os.close(parent)
    finally:
        os.close(source)
    return stats


def _open_chain(base: str, parts: Sequence[str]) -> int:
    """The descriptor of `base/<parts>`: every part opened with O_NOFOLLOW (a link anywhere on the way is an error)."""
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts:
            nxt = os.open(part, _DIR_OPEN, dir_fd=fd)
            os.close(fd)
            fd = nxt
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_bats_files(root: Path, run_dir: Path, value: Optional[str]) -> Tuple[List[Tuple[str, bytes]], List[str], str]:
    """`([(name, bytes)], notes, label)` of the regression files to run: the regular `*.bats` files (a plain name, at most `MAX_BATS_BYTES` bytes of UTF-8, at most `MAX_BATS_FILES` of them) of the project folder
    `value` (relative, no `..`, never under the state folder), or, with no value, of the folder `codify.py plan` staged for the run. Every folder on the way is opened with O_NOFOLLOW and every file is opened once
    and read from that descriptor: a link is refused, never followed. Stop 2 for a folder that is not usable; a file that is left out is a note."""
    notes: List[str] = []
    if value is None:
        base, parts, label = os.fspath(run_dir), ["cli", BATS_FOLDER, BATS_STAGED], "staged"
    else:
        if (not isinstance(value, str) or not value or len(value) > 200 or value.startswith("/") or "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value)
                or any(p in ("", ".", "..") for p in value.split("/")) or value.split("/")[0] == paths.STATE_DIR):
            raise Stop(2, "--dir is a folder of the project: relative, no `..`, not under %s/ (leave it out for the files that codify.py plan staged): %s" % (paths.STATE_DIR, plain_text(str(value), 80)))
        base, parts, label = os.fspath(root), value.split("/"), value
    try:
        fd = _open_chain(base, parts)
    except OSError:
        raise Stop(2, "no such folder of regression files (a link is not followed): %s" % plain_text(label, 80))
    found: List[Tuple[str, bytes]] = []
    try:
        for name in sorted(os.listdir(fd)):
            if not name.endswith(".bats"):
                continue
            if BATS_NAME_RE.fullmatch(name) is None:
                notes.append("%s was left out: its name is not letters, digits and `._-`" % plain_text(name, 60))
                continue
            if len(found) >= MAX_BATS_FILES:
                notes.append("more than %d files: the rest was not run" % MAX_BATS_FILES)
                break
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    notes.append("%s was left out: it is a link or not a regular file" % name)
                    continue
                handle = os.open(name, _FILE_OPEN, dir_fd=fd)
            except OSError:
                notes.append("%s was left out: it cannot be opened as a plain file" % name)
                continue
            try:
                if not stat.S_ISREG(os.fstat(handle).st_mode):
                    notes.append("%s was left out: it is not a regular file" % name)
                    continue
                data = os.read(handle, MAX_BATS_BYTES + 1)
            finally:
                os.close(handle)
            try:
                if len(data) > MAX_BATS_BYTES:
                    raise ValueError("larger than %d bytes" % MAX_BATS_BYTES)
                data.decode("utf-8")
            except (ValueError, UnicodeError) as exc:
                notes.append("%s was left out: %s" % (name, "not UTF-8" if isinstance(exc, UnicodeError) else exc))
                continue
            found.append((name, data))
    finally:
        os.close(fd)
    return found, notes, label


def parse_junit(text: str, wanted: Sequence[str]) -> Dict[str, Dict[str, int]]:
    """`{file name: {tests, failed, skipped}}` of a bats JUnit report for the names in `wanted`: a test case belongs to the file its `classname` names, else to its test suite's `name` (only the last path
    part counts). `xmlsafe` reads it (no `<!DOCTYPE`, bounded depth and size); ValueError for a document that is not read."""
    names = set(wanted)
    found: Dict[str, Dict[str, int]] = {}
    stack: List[Dict[str, Any]] = []
    try:
        for event, element, _depth in xmlsafe.events(text, max_depth=12, max_elements=200000):
            tag = xmlsafe.local(element.tag)
            if event == "start":
                stack.append({"tag": tag, "attrib": dict(element.attrib), "problem": None})
                continue
            node = stack.pop()
            if tag in ("failure", "error", "skipped") and stack:
                stack[-1]["problem"] = stack[-1]["problem"] or tag
            elif tag == "testcase":
                suite = next((n["attrib"].get("name", "") for n in reversed(stack) if n["tag"] == "testsuite"), "")
                owner = next((c.rsplit("/", 1)[-1] for c in (node["attrib"].get("classname", ""), suite) if c.rsplit("/", 1)[-1] in names), None)
                if owner is None:
                    continue
                row = found.setdefault(owner, {"tests": 0, "failed": 0, "skipped": 0})
                row["tests"] += 1
                if node["problem"] in ("failure", "error"):
                    row["failed"] += 1
                elif node["problem"] == "skipped":
                    row["skipped"] += 1
            element.clear()
    except xmlsafe.XmlRefused as exc:
        raise ValueError(str(exc))
    return found


def bats_verdicts(files: Sequence[Tuple[str, bytes]], report: Optional[Mapping[str, Mapping[str, int]]], *, ran: bool) -> Dict[str, Dict[str, Any]]:
    """The per-file result: `sha256`, `tests`, `failed`, `skipped` and `passed`. A file passed only when the container finished (`ran`), the report names it, it holds at least one test, and no test failed or was
    skipped: a file the report does not name did not run, and a file with no report is not a pass."""
    out: Dict[str, Dict[str, Any]] = {}
    for name, data in files:
        row = dict((report or {}).get(name) or {})
        tests, failed, skipped = int(row.get("tests", 0)), int(row.get("failed", 0)), int(row.get("skipped", 0))
        out[name] = {"sha256": hashlib.sha256(data).hexdigest(), "tests": tests, "failed": failed, "skipped": skipped, "passed": bool(ran and report is not None and tests > 0 and failed == 0 and skipped == 0)}
    return out


def bats_mounts(ctx: "cli_discover.Ctx", names: Sequence[str]) -> List[Any]:
    """The pinned install folders of `names` as read-only `/opt/<name>` mounts (the real path of the provisioner's own install: `provision.check_tool_mount` compares it exactly). Stop 4 for a tool that is not
    installed, with the line the human agrees to."""
    mounts = []
    for name in names:
        try:
            install = provision.install_dir(name, ctx.lock, ctx.environ)
            mount = Mount(Path(os.path.realpath(install)), provision.OPT_DIR + "/" + name, "ro")
            provision.check_tool_mount(mount, ctx.lock, ctx.environ)
        except (ValueError, OSError):
            raise Stop(4, "%s is not installed at its pin (run provision.py install --tool %s; the human must agree)" % (name, name))
        mounts.append(mount)
    return mounts


def bats_command(ctx: "cli_discover.Ctx", names: Sequence[str], *, tui: bool) -> List[str]:
    """The runner's `docker run` of the bats runner: the pinned trio (and the TUI driver when a file calls it) read-only at `/opt/<name>`, `BATS_LIB_PATH=/opt`, `--report-formatter junit` into the scratch folder,
    the project copy as the working folder, `--network none`."""
    mounts = bats_mounts(ctx, list(BATS_TOOLS) + (["tui-test"] if tui else []))
    env = {"BATS_LIB_PATH": provision.OPT_DIR, "NO_COLOR": "1", "TERM": "dumb"}
    if tui:
        env["TUI_TEST"] = TUI_BIN
    words = [BATS_BIN, "--report-formatter", "junit", "--output", "/scratch/out", "/scratch/bats"]
    return runner_command(ctx, words, tool_mounts=mounts, env=env, workdir="/scratch/" + PROJECT_COPY)


def probe_bash(ctx: "cli_discover.Ctx") -> Optional[str]:
    """`test -x /bin/bash` in the image of the target (`observe`): None when the image has bash (a `binary` target runs in the pinned `debian-slim`, which has), else `unsupported: no bash in the image`
    (ruling PF-27: bats is a Bash script, and the program under test is run by it from the image that holds it). The probe is `test`, not `bash --version`: the runner refuses a shell as the program of a
    command, and `/bin/bash` resolves through the usual `/bin` links. An image with no `test` at all has no bash either. A probe that did not finish (the guard refused it, a timeout, a container that was
    not cleaned) is not "no bash": it says so, and the run is incomplete."""
    if ctx.launch is not None and ctx.launch.binary is not None:
        return None
    try:
        command = runner_command(ctx, BASH_PROBE)
    except (ValueError, target_run.Refused) as exc:
        ctx.refusals.append("the runner refused the command: %s" % plain_text(str(exc), 160))
        return "the runner refused the probe: %s" % plain_text(str(exc), 120)
    outcome = call_built(ctx, command, cls="observe", timeout=60.0, limit=4096)
    if outcome.status == "not_run":
        return None
    if outcome.status == "ok" and outcome.code == 0:
        return None
    if (outcome.status == "failed" and outcome.code in (126, 127)) or (outcome.status == "ok" and outcome.code == 1):       # `test` is not there (126, 127) or found no /bin/bash (1); exit 123 is the engine or the image failing: not an answer
        return "unsupported: no bash in the image"
    return "the bash probe did not finish (%s: %s)" % (outcome.status, plain_text(outcome.why, 100))


def _write_new(directory_fd: int, name: str, data: bytes, mode: int, owner: Optional[Tuple[int, int]] = None) -> None:
    out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory_fd)
    try:
        os.fchmod(out, mode)
        hand_fd(out, owner)
        view = memoryview(data)
        while view:
            view = view[os.write(out, view):]
    finally:
        os.close(out)


def make_stage(files: Sequence[Tuple[str, bytes]], stats: Dict[str, int]) -> Any:
    """`stage(ctx)` for `call_built`: the project copy at `scratch/project`, the files that run at `scratch/bats/<name>` (the bytes that were read and hashed), the empty `scratch/out` for the report."""
    def stage(ctx: "cli_discover.Ctx") -> None:
        copied = copy_project(ctx.root, ctx.scratch / PROJECT_COPY)
        stats.update(copied.as_dict())
        owner = scratch_owner()
        scratch = os.open(os.fspath(ctx.scratch), _DIR_OPEN)
        try:
            for folder in ("bats", "out"):
                os.mkdir(folder, 0o700, dir_fd=scratch)
                inner = os.open(folder, _DIR_OPEN, dir_fd=scratch)
                try:
                    os.fchmod(inner, 0o700)
                    hand_fd(inner, owner)
                    if folder == "bats":
                        for name, data in files:
                            _write_new(inner, name, data, 0o600, owner)
                finally:
                    os.close(inner)
        finally:
            os.close(scratch)
    return stage


def harvest_report(ctx: "cli_discover.Ctx") -> Optional[bytes]:
    """The JUnit report of the run, read from the scratch folder after the container was confirmed gone: a plain file (no link on the way, not a link itself), at most `BATS_REPORT_BYTES`. None when there is none."""
    try:
        return importkit.read_plain(ctx.scratch / "out" / "report.xml", BATS_REPORT_BYTES, base=ctx.run_dir)
    except importkit.Skip:
        return None


def bats_document(ctx: "cli_discover.Ctx", n: int, outcome: Outcome, files: Sequence[Tuple[str, bytes]], label: str, stats: Mapping[str, int], notes: Sequence[str], status: str, why: str) -> Dict[str, Any]:
    """The `deep-qa/cli-bats@1` document: the status of the run, the verdict of every file and the cleaned tail of what bats printed. Masked on its parsed form."""
    report_bytes = outcome.harvested if isinstance(outcome.harvested, (bytes, bytearray)) else None
    report: Optional[Dict[str, Dict[str, int]]] = None
    problem = ""
    if status == "ok":
        if report_bytes is None:
            problem = "bats wrote no report"
        else:
            try:
                report = parse_junit(bytes(report_bytes).decode("utf-8", "replace"), [name for name, _data in files])
            except ValueError as exc:
                problem = "the report cannot be read (%s)" % plain_text(str(exc), 80)
    if problem and status == "ok":
        status, why = "failed", problem
    ran = status == "ok" and outcome.code in (0, 1)
    if status == "ok" and not ran:
        status, why = "failed", "bats exited %s: neither all passed (0) nor some failed (1)" % outcome.code
    tail = termtext.clean(outcome.out, limit=OUT_LIMIT).text[-BATS_TAIL:]
    document = {"schema": BATS_SCHEMA, "target": ctx.target, "n": n, "dir": label, "status": status, "why": why, "exit": outcome.code if outcome.status == "ok" else None, "seconds": outcome.seconds,
                "files": bats_verdicts(files, report, ran=ran), "copy": dict(stats), "notes": list(notes)[:20], "stdout": tail, "complete": status == "ok"}
    return importkit.mask_parsed(document, ctx.root)


def store_bats(ctx: "cli_discover.Ctx", document: Dict[str, Any]) -> int:
    n, folder = cmdkit.out_dir(ctx.cli_dir / BATS_FOLDER, True)
    document["n"] = n
    write_json_atomic(folder / "result.json", document)
    return n


def _bats_timeout(args: argparse.Namespace) -> float:
    value = args.timeout if args.timeout is not None else BATS_TIMEOUT
    if not 10 <= value <= BATS_MAX_TIMEOUT:
        raise Stop(2, "--timeout is 10 to %d seconds" % BATS_MAX_TIMEOUT)
    return float(value)


def cmd_regress(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    timeout = _bats_timeout(args)
    run_dir = cmdkit.need_run(root, args.run)
    files, notes, label = read_bats_files(root, run_dir, args.dir)
    if not files:
        raise Stop(4, "no regression files to run in %s: codify.py plan stages them from confirmed CLI runs and passing terminal sessions" % plain_text(label, 80))
    tui = any(b"TUI_TEST" in data for _name, data in files)
    ctx = _context(args, root, environ, role=BATS_ROLE)
    began = time.monotonic()
    try:
        command = bats_command(ctx, [n for n, _d in files], tui=tui)
    except (ValueError, target_run.Refused) as exc:
        raise Stop(4, "the runner refused the command: %s" % plain_text(str(exc), 200))
    unsupported = probe_bash(ctx)
    stats: Dict[str, int] = {}
    outcome = Outcome("not_run", why="dry run")
    try:
        if unsupported is None or ctx.dry:
            outcome = call_built(ctx, command, cls="mutate", timeout=timeout, stage=make_stage(files, stats), harvest=harvest_report)
    finally:
        if not ctx.dry:
            left = cli_discover.settle(ctx)
            if left is not None:
                warn("the target's container or scratch folder may be left behind: %s (cli_cmd.py down removes the run's containers by label)" % left)
    if ctx.dry:
        for text in ctx.refusals:
            warn(text)
        return 4 if ctx.refusals or unsupported else 0
    status, why = (outcome.status, outcome.why) if unsupported is None else (("unsupported" if unsupported.startswith("unsupported:") else "failed"), unsupported)
    if unsupported is not None:
        outcome = Outcome("not_run", why=unsupported)
    document = bats_document(ctx, 0, outcome, files, label, stats, notes, status, why)
    n = store_bats(ctx, document)
    if outcome.raw:
        try:
            termtext.quarantine(ctx.cli_dir / "quarantine", "bats-%d.raw" % n, outcome.raw)
        except (OSError, ValueError):
            pass
    if isinstance(outcome.harvested, (bytes, bytearray)):
        try:
            termtext.quarantine(ctx.cli_dir / "quarantine", "bats-%d.xml" % n, bytes(outcome.harvested))
        except (OSError, ValueError):
            pass
    complete = document["complete"]
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": "bats", "status": "ran" if complete else "failed", "exit": 0 if complete else 4, "results": len(files),
                                         "seconds": round(time.monotonic() - began, 1), **({} if complete else {"error": plain_text(document["why"], 120) or "the run did not finish"})}, surface=SURFACE)
    passed = sorted(name for name, row in document["files"].items() if row["passed"])
    sys.stdout.write(json.dumps({"tool": "bats", "out": str(ctx.cli_dir / BATS_FOLDER / str(n) / "result.json"), "status": document["status"], "passed": passed,
                                 "failed": sorted(set(document["files"]) - set(passed))}) + "\n")
    if not complete:
        warn("the regression run did not finish (%s): no file counts as passed" % plain_text(document["why"], 160))
        return 4
    if len(passed) != len(document["files"]):
        warn("%d of %d file(s) did not pass: codify.py does not copy them" % (len(document["files"]) - len(passed), len(document["files"])))
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli_cmd.py", allow_abbrev=False, description="Run the CLI under test in the runner and keep each run for cli_results.py.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--run", required=True)
        p.add_argument("--timeout", type=float, metavar="S", help="seconds a run may take (default %d, at most %d)" % (DEFAULT_TIMEOUT, MAX_TIMEOUT))
        p.add_argument("--repeat", type=int, default=DEFAULT_REPEAT, metavar="N", help="runs in all of a command an oracle finds suspicious (default %d, at most %d)" % (DEFAULT_REPEAT, MAX_REPEAT))
        p.add_argument("--flow", help="the flow whose approval a production action needs")
        p.add_argument("--dry-run", action="store_true", help="print the guard commands (one JSON list per line) and run nothing")

    p = sub.add_parser("run", help="run the CLI once with the words after --", allow_abbrev=False)
    common(p)
    p.add_argument("--target", metavar="cli:NAME", help="the cli target of the confirmed scope (default: the only one)")
    p.add_argument("--stdin", metavar="FILE", help="a file of the project that is handed to the program as its standard input (at most 1 MiB)")
    p.add_argument("--expect-exit", type=int, metavar="N", help="a documented example: the exit it must end with (0 to %d); the input is then benign" % EXPECT_MAX)
    p.add_argument("--input", choices=INPUTS, help="benign: a valid use (a trace is then a defect); malformed: a bad argument (a trace is expected); unknown (default)")
    p.add_argument("--env", action="append", default=[], metavar="NAME=VALUE", help="a fixed, non-secret environment variable for the program (repeatable, at most %d; a name with TOKEN, SECRET, PASSWORD or KEY in it is refused)" % MAX_ENV)
    p.add_argument("--workdir", metavar="PATH", help="the absolute working folder inside the container (the project is read-only at /project, the writable folder is /scratch)")
    p.add_argument("argv", nargs=argparse.REMAINDER, help="-- ARGV...: the words after the program of the target")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("batch", help="run the happy-path set: every command's --help and the examples of a plan", allow_abbrev=False)
    common(p)
    p.add_argument("--target", metavar="cli:NAME", help="the cli target of the confirmed scope (default: the only one)")
    p.add_argument("--plan", required=True, metavar="FILE", help="a %s file of the project: {\"examples\": [{\"argv\": [...], \"expect\": 0, \"env\": {\"NAME\": \"value\"}, \"workdir\": \"/project\"}]}; env and workdir are optional" % PLAN_SCHEMA)
    p.set_defaults(func=cmd_batch)
    p = sub.add_parser("regress", aliases=["bats"], help="run the written .bats regression files in the runner (the pinned bats trio, JUnit) and keep which of them passed", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", metavar="cli:NAME", help="the cli target of the confirmed scope (default: the only one)")
    p.add_argument("--dir", metavar="DIR", help="a folder of the project that holds the .bats files (default: the files that codify.py plan staged for the run)")
    p.add_argument("--timeout", type=float, metavar="S", help="seconds the whole run may take (default %d, 10 to %d)" % (BATS_TIMEOUT, BATS_MAX_TIMEOUT))
    p.add_argument("--flow", help="the flow whose approval a production action needs")
    p.add_argument("--dry-run", action="store_true", help="print the guard commands (one JSON list per line) and run nothing")
    p.set_defaults(func=cmd_regress)
    p = sub.add_parser("down", help="remove the run's target containers by label", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_down)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {target_run.Refused: 4, target_run.StartFailed: 4})


if __name__ == "__main__":
    sys.exit(main())
