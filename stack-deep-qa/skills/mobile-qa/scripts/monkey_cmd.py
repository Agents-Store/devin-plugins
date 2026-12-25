"""Monkey with a seed on the run's device: `monkey_cmd.py run` and `monkey_cmd.py replay`.

`run --run R --seed N --count M [--throttle MS]` runs `adb -s S shell monkey -p <app> -s N --throttle T -v -v --pct-syskeys 0 --pct-appswitch 5
--ignore-security-exceptions --monitor-native-crashes M` through `qa_guard.py run --target app:<package> --surface android --class active-scan`
(`adbtool.guarded`: the class is the guard's own table's, which reads `monkey` anywhere in an adb command as `active-scan`, so the scope's app target must list that
class: the draft scope for an Android app does). Monkey is always restricted to the app's package (`-p`): a command without it is refused. The same seed gives the same
event sequence, not the same timing.

- The count is at most `MAX_MONKEY_EVENTS` (5000). The throttle is at least `max(200, ceil(1000 / rps))` milliseconds, `rps` being the declared rate of the scope's app
  target, and is that value when `--throttle` is left out. A run longer than `MAX_RUN_S` is refused. The timeout is `count x throttle x 1.5 / 1000 + 60` seconds.
- The device log is never cleared (`logcat -c` changes state). The device clock is read first, from the newest line of `adb logcat -d -t 20` (class `observe`: `date` is
  not an observe command), and after the run only the lines since then are dumped (`logcat -d -T '<that time>'`, class `observe`), cut to their last 4 MiB and masked.
  Whether `-T` takes that time on API 35 and 34 is UNVERIFIED. A clock that cannot be read is exit 4 and Monkey does not run.
- What Monkey printed and what the log shows become `MOB-` candidates (`mobile_results.monkey_candidates`): a crash (`// CRASH:`), a hang (`// NOT RESPONDING:`) or a
  native crash of the app's own process, all level 1. A crash of another process is ignored. The emulator going away (`adb` offline, or Monkey's `** System appears to have
  crashed` with nothing of the app's own before it) is a failed run with no candidate; so is an output with no event count. Everything Monkey and the log print is the
  app's text, so it is read bounded, masked and kept out of every field of a finding but as an identifier.
- A run that did not end cleanly (exit not 0: the timeout, a crash, a refusal) or was cut short by an exception (the run and the stop share one protected block) stops the Monkey that may still run on the device: `adb shell pidof com.android.commands.monkey`
  names its pid, `adb shell kill <that pid>` stops exactly it (never by a name pattern, never when several processes answer), and a second `pidof` checks that it is gone. Both go
  through `adbtool.guarded` (the guard's table says `mutate` for them). "None runs" needs `pidof` to exit 0 or 1 with nothing on stderr and `get-state` to answer `device`. A Monkey
  that cannot be stopped, or whose state cannot be told, makes the note `failed` with the hint `monkey-still-running`. A dump of the log that fails is a warning and the hint `logcat-missing`.
- The candidates go to `candidates/mobile-monkey-<n>.json` (or `--out FILE`, inside the run's `candidates/` or `verify/`; a file already there is removed first, so that a run
  that stops early leaves none), the log and `monkey.json` (what ran) to
  `runs/<run>/mobile/monkey/<n>/`, and the ledger gets a note of scanner `monkey`.

`replay --run R --candidate MOB-xxxxxxxx [--attempts 3]` prints one JSON document, `{"steps": [{"argv": [...]}, {"argv": [...]}], ...}`: the command that resets the app
(`device.py reset`, to the clean snapshot when the device has one) and then the `monkey_cmd.py run` command that repeats the candidate, in the order to run them, for the verifier's
no-shell executor. It has no top-level `argv`, so a reader that expects one (the api-qa pipe) fails instead of skipping the reset. The seed, the count and the throttle are read from the candidate's own evidence file and never from an argument; they are checked again against the scope's
current rate. Replay runs neither command and writes nothing. The repeat writes its candidates to `verify/monkey-replay-<id>.json`, never to `candidates/`.
The verifier runs the pair `--attempts` times (2 or 3) and counts: a candidate stands when at least 2 of 3 attempts show the same signature (`verdict`). A replay that does not
crash is "not reproduced", never "fixed": the event sequence repeats and the timing does not.

Exit codes: 0 ok, 2 usage, 4 refused or unavailable, 5 bad state, 124 to 127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import adbtool  # noqa: E402
import build_app  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import confine_out, write_json_atomic  # noqa: E402
import devstate  # noqa: E402
from devstate import Device, DeviceStateError  # noqa: E402
import findings  # noqa: E402
import kvm  # noqa: E402
import mobile_results  # noqa: E402
import scanrun  # noqa: E402
import secrets_scrub  # noqa: E402

SURFACE = "android"
TOOL = "monkey"
DRY_SCHEMA = "deep-qa/monkey-dry-run@1"
RUN_SCHEMA = "deep-qa/monkey-run@1"
FOLDER = ("mobile", "monkey")
MAX_MONKEY_EVENTS = 5000
MIN_THROTTLE_MS = 200
MAX_SEED = 2 ** 63 - 1                          # Monkey's seed is a Java long
MAX_RUN_S = 4 * 3600.0
ATTEMPTS = (2, 3)
DEFAULT_ATTEMPTS = 3
NEEDED = 2                                      # the same signature in this many of the attempts
CLOCK_ARGS = ("logcat", "-d", "-v", "threadtime", "-t", "20")
DUMP_ARGS = ("logcat", "-d", "-v", "threadtime", "-T")
DUMP_PLACEHOLDER = "MM-DD HH:MM:SS.mmm"
CLOCK_TIMEOUT_S = 60.0
LOGCAT_TIMEOUT_S = 120.0
LOGCAT_LIMIT = 4 * 1024 ** 2
OUTPUT_LIMIT = 2 * 1024 ** 2
LOGCAT_FILE = "logcat.txt"
RUN_FILE = "monkey.json"
VERIFY_FOLDER = "verify"
MONKEY_PROCESS = "com.android.commands.monkey"
STOP_TIMEOUT_S = 60.0
STOP_WAIT_S = 2.0
_PID = re.compile(r"[1-9][0-9]{0,9}", re.ASCII)
_STAMP = re.compile(r"^(\d\d-\d\d \d\d:\d\d:\d\d\.\d{3})\s", re.M)
FAILURES = {"adb-offline": "the emulator was lost during the run: adb reported the device offline",
            "system-crash": "the emulator was lost during the run: Monkey reported that the system crashed, with no crash of the app's own before it",
            "incomplete": "Monkey did not reach its end: its output has no event count"}

# ---------------------------------------------------------------- the seams (a test never runs adb or Monkey)

RUN: Callable[[Sequence[str], Mapping[str, str], str, float, Path], int] = build_app._step         # no stdin, a private log, its own process group
CLOCK: Callable[[], float] = time.monotonic
SLEEP: Callable[[float], None] = time.sleep


# ---------------------------------------------------------------- the command and its bounds

def throttle_floor(rps: float) -> int:
    """The least throttle in milliseconds for a target that allows `rps` requests a second: `max(200, ceil(1000 / rps))`."""
    return max(MIN_THROTTLE_MS, int(math.ceil(1000.0 / rps)))


def run_timeout(count: int, throttle: int) -> float:
    """Seconds Monkey may run: `count x throttle x 1.5 / 1000 + 60`."""
    return count * throttle * 1.5 / 1000 + 60


def monkey_args(app: str, seed: int, count: int, throttle: int) -> List[str]:
    """The words after `adb -s S`. ValueError for an app that is not a package name: Monkey without `-p` may start any package of the device, so there is no such command."""
    if not isinstance(app, str) or devstate.APP_RE.fullmatch(app) is None:
        raise ValueError("Monkey is always restricted to the app's package (-p): %r is not a package name" % (app,))
    return ["shell", "monkey", "-p", app, "-s", str(seed), "--throttle", str(throttle), "-v", "-v", "--pct-syskeys", "0", "--pct-appswitch", "5",
            "--ignore-security-exceptions", "--monitor-native-crashes", str(count)]


def verdict(signatures: Sequence[Optional[str]]) -> bool:
    """Whether a candidate stands after its replays: at least 2 of 3 attempts show the same signature. `signatures` has one entry per attempt (at most 3), the signature of
    the candidate that carries the original's id, or None for an attempt that did not crash. A replay that does not crash is "not reproduced", never "fixed". ValueError
    for more than 3 entries or an entry that is neither a string nor None."""
    if not isinstance(signatures, (list, tuple)) or len(signatures) > ATTEMPTS[-1] or not all(s is None or isinstance(s, str) for s in signatures):
        raise ValueError("verdict takes the signatures of at most %d attempts, each a string or None" % ATTEMPTS[-1])
    seen = [s for s in signatures if s is not None]
    return any(seen.count(s) >= NEEDED for s in seen)


def app_rate(scope: Any, app: str) -> float:
    """The declared requests a second of the scope's Android app target for `app` (Stop 4 when the scope has none)."""
    for target in scope.targets:
        if target.kind == "app" and target.platform in (None, SURFACE) and target.match == app:
            return float(target.rate.rps)
    raise Stop(4, "the scope has no android app target for %s" % app)


def checked_throttle(scope: Any, app: str, seed: int, count: int, throttle: Optional[int]) -> int:
    """The throttle to use, after the bounds of the run were checked (Stop 2): the seed, the count, a throttle not below the scope's rate, and the time the run may take."""
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= MAX_SEED:
        raise Stop(2, "--seed is a whole number from 0 to %d" % MAX_SEED)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_MONKEY_EVENTS:
        raise Stop(2, "--count is from 1 to %d events" % MAX_MONKEY_EVENTS)
    floor = throttle_floor(app_rate(scope, app))
    use = floor if throttle is None else throttle
    if isinstance(use, bool) or not isinstance(use, int) or use < floor:
        raise Stop(2, "--throttle is at least %d ms: that is what the scope's rate for this app allows (max(200, ceil(1000 / rps)))" % floor)
    if run_timeout(count, use) > MAX_RUN_S:
        raise Stop(2, "%d events at %d ms would run for more than %d hours: lower --count" % (count, use, int(MAX_RUN_S // 3600)))
    return use


# ---------------------------------------------------------------- the device and its log

def _need_device(root: Path, run_id: str) -> Device:
    cmdkit.need_run(root, run_id)
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None:
        raise Stop(4, "this run has no device: run device.py up first")
    if dev.backend == "mac-ssh":
        raise Stop(4, "Monkey is Android only: this run's device is an iOS simulator, and the task is skipped with the reason \"Android only\" (Maestro flows and the static checks work on iOS)")
    return dev


def _need_tunnel(dev: Device) -> None:
    if dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        raise Stop(4, "the ssh tunnel to the host is not running: without it adb would start a server of its own here; run device.py down, then up again")


def _dry(commands: List[List[str]]) -> int:
    sys.stdout.write(json.dumps({"schema": DRY_SCHEMA, "commands": commands}, indent=2) + "\n")
    return 0


def device_time(text: str) -> Optional[str]:
    """The time of the newest line of a `logcat -v threadtime` dump (`MM-DD HH:MM:SS.mmm`, the device's own clock), or None."""
    found = _STAMP.findall(text)
    return found[-1] if found else None


def _read_clock(root: Path, run_id: str, dev: Device, env: Mapping[str, str]) -> str:
    argv = adbtool.guarded(root, run_id, dev, CLOCK_ARGS, timeout=CLOCK_TIMEOUT_S)
    code, text, _err = kvm.run(argv, env, CLOCK_TIMEOUT_S)
    stamp = device_time(text) if code == 0 else None
    if stamp is None:
        raise Stop(4, "the device clock could not be read (the log of the device is empty or adb did not answer): Monkey did not run, because its log could not be bounded")
    return stamp


def _dump_logcat(root: Path, run_id: str, dev: Device, env: Mapping[str, str], stamp: str) -> Optional[str]:
    """The device log since `stamp`, masked and cut to its last `LOGCAT_LIMIT` bytes, or None when it could not be taken (a second look, not a reason to fail the run)."""
    argv = adbtool.guarded(root, run_id, dev, [*DUMP_ARGS, stamp], timeout=LOGCAT_TIMEOUT_S)
    try:
        code, text, _err = kvm.run(argv, env, LOGCAT_TIMEOUT_S)
    except Stop:
        return None
    if code != 0:
        return None
    return secrets_scrub.scrub(mobile_results.visible(text)).encode("utf-8", "replace")[-LOGCAT_LIMIT:].decode("utf-8", "ignore")


def _write_private(path: Path, text: str) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def _remove(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass


# ---------------------------------------------------------------- the Monkey that is still running

def _adb(root: Path, run_id: str, dev: Device, env: Mapping[str, str], words: Sequence[str]) -> Tuple[int, str, str]:
    """One guarded adb command; `(exit code, stdout, stderr)`, or `(127, "", "")` when it could not be run at all."""
    argv = adbtool.guarded(root, run_id, dev, words, timeout=STOP_TIMEOUT_S)
    try:
        return kvm.run(argv, env, STOP_TIMEOUT_S)
    except Stop:
        return 127, "", ""


def _device_answers(root: Path, run_id: str, dev: Device, env: Mapping[str, str]) -> bool:
    """Whether the device still answers adb: `get-state` says `device` (class `observe`)."""
    code, out, _err = _adb(root, run_id, dev, env, ["get-state"])
    return code == 0 and out.strip() == "device"


def _monkey_pids(root: Path, run_id: str, dev: Device, env: Mapping[str, str]) -> Optional[List[str]]:
    """The process ids `pidof com.android.commands.monkey` names, an empty list when none runs, or None when that cannot be told. An empty answer means "none runs" only
    when `pidof` exited 0 or 1 with nothing on stderr and the device still answers `get-state`: an adb client that failed also exits 1 with nothing on stdout."""
    code, out, err = _adb(root, run_id, dev, env, ["shell", "pidof", MONKEY_PROCESS])
    words = out.split()
    if not words:
        return [] if code in (0, 1) and not err.strip() and _device_answers(root, run_id, dev, env) else None
    if code != 0 or not all(_PID.fullmatch(w) for w in words):
        return None
    return words


def stop_monkey(root: Path, run_id: str, dev: Device, env: Mapping[str, str]) -> Optional[str]:
    """Stop a Monkey that still runs on the device after its run ended badly. None when none runs (any more); else why it could not be stopped or checked.

    `pidof` names the pid, `kill` gets exactly that pid, and a second `pidof` checks. A name pattern (`pkill`, `killall`) is never used, and with several pids none is killed:
    which one is Monkey's cannot be told from here."""
    pids = _monkey_pids(root, run_id, dev, env)
    if pids is None:
        return "whether Monkey still runs on the device could not be told (pidof gave no list of process ids)"
    if not pids:
        return None
    if len(pids) > 1:
        return "several processes answer to Monkey's name, so none was killed: stop it on the device by hand"
    _adb(root, run_id, dev, env, ["shell", "kill", pids[0]])
    SLEEP(STOP_WAIT_S)
    after = _monkey_pids(root, run_id, dev, env)
    if after == []:
        return None
    if after is None:
        return "whether Monkey (pid %s) stopped after kill could not be told (pidof gave no list of process ids): check the device by hand" % pids[0]
    return "Monkey (pid %s) did not stop after kill: stop it on the device by hand or restart the emulator" % pids[0]


def _abort(root: Path, run_id: str, dev: Device, env: Mapping[str, str], exc: BaseException, seconds: float) -> None:
    """The run was cut short by an exception (an interrupt, a signal turned into one, an OSError): stop the Monkey on the device as far as that can be done, and leave a failed
    note. Nothing here may hide the exception that is being raised."""
    try:
        stuck = stop_monkey(root, run_id, dev, env)
    except BaseException:
        stuck = "the check for a Monkey on the device was itself cut short: stop it on the device by hand"
    code = exc.code if isinstance(exc, SystemExit) and isinstance(exc.code, int) else (130 if isinstance(exc, KeyboardInterrupt) else 1)
    detail: Dict[str, Any] = {"scanner": TOOL, "status": "failed", "exit": code, "results": 0, "seconds": round(seconds, 1),
                              "error": "the run was cut short (%s)" % type(exc).__name__ + ("; " + stuck if stuck else "")}
    if stuck:
        detail.update({"hint": "monkey-still-running", "monkey_stop": stuck})
        cmdkit.warn(stuck)
    try:
        cmdkit.ledger_note(root, run_id, detail, surface=SURFACE)
    except Exception:
        cmdkit.warn("the ledger note of the cut-short run could not be written")


# ---------------------------------------------------------------- run

def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    dev = _need_device(root, args.run)
    throttle = checked_throttle(cmdkit.need_scope(root), dev.app, args.seed, args.count, args.throttle)
    words = monkey_args(dev.app, args.seed, args.count, throttle)
    timeout = run_timeout(args.count, throttle)
    explicit = confine_out(run_dir, args.out) if args.out else None
    if args.dry_run:
        return _dry([adbtool.guarded(root, args.run, dev, CLOCK_ARGS, timeout=CLOCK_TIMEOUT_S), adbtool.guarded(root, args.run, dev, words, timeout=timeout),
                     adbtool.guarded(root, args.run, dev, [*DUMP_ARGS, DUMP_PLACEHOLDER], timeout=LOGCAT_TIMEOUT_S)])
    if explicit is not None:
        _remove(explicit)                       # the result of an earlier attempt is never the result of this one: a run that stops early leaves no file
    lock = cmdkit.lock_or_stop()
    env = kvm.local_env(lock, environ)
    _need_tunnel(dev)
    stamp = _read_clock(root, args.run, dev, env)
    n, out = cmdkit.out_dir(run_dir.joinpath(*FOLDER), create=True)
    os.chmod(str(out), 0o700)
    command = adbtool.adb_argv(dev, *words)
    guarded = adbtool.guarded(root, args.run, dev, words, timeout=timeout)
    raw = out / ".run.raw"
    started = CLOCK()
    try:                                                    # the run and the stop that follows it are one block: whatever interrupts either leaves a note and a Monkey that is stopped if it can be
        try:
            code = RUN(guarded, env, str(root), timeout, raw)
            text = build_app.read_tail(raw, OUTPUT_LIMIT)
        finally:
            _remove(raw)
        seconds = round(CLOCK() - started, 1)
        stuck = stop_monkey(root, args.run, dev, env) if code != 0 else None
    except BaseException as exc:
        _abort(root, args.run, dev, env, exc, CLOCK() - started)
        raise
    log = _dump_logcat(root, args.run, dev, env, stamp)
    if log is not None:
        _write_private(out / LOGCAT_FILE, log)
    write_json_atomic(out / RUN_FILE, {"schema": RUN_SCHEMA, "seed": args.seed, "count": args.count, "throttle": throttle, "command": command, "logcat_since": stamp})
    result = mobile_results.monkey_candidates(text, log or "", app=dev.app, run_dir=run_dir, command=command)
    target = explicit or confine_out(run_dir, str(run_dir / "candidates" / ("mobile-%s-%d.json" % (TOOL, n))))
    found = result["candidates"]
    already = mobile_results.listed_elsewhere(run_dir, target) if target.parent.name == "candidates" else set()
    target.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(target, {**result, "candidates": [c for c in found if c["id"] not in already]})
    failure = result["failure"]
    extra: Dict[str, Any] = {"seed": args.seed, "count": args.count, "throttle": throttle, "logcat": log is not None, "candidates_file": str(target),
                             "candidates": [{"id": c["id"], "oracle": c["oracle"], "signature": c["signature"]} for c in found],
                             "already_listed": sum(1 for c in found if c["id"] in already), "other": len(result["other"])}
    marks: Dict[str, object] = {}
    if log is None:
        warning = "the device log since the run began could not be taken: a crash that only the log shows (a native crash) may be missing"
        cmdkit.warn(warning)
        marks.update({"hint": "logcat-missing", "logcat_note": warning})
        extra["hint"] = "logcat-missing"
    truncated = result["truncated"]
    if truncated:
        warning = ("%d more distinct crash signatures of the device log were left out (at most 50 are kept of each kind, newest first): the log may hold forged lines, "
                   "read it by hand" % truncated)
        cmdkit.warn(warning)
        marks.update({"hint": "candidates-truncated", "truncated": truncated})
        extra.update({"hint": "candidates-truncated", "truncated": truncated})
    if stuck is not None:
        cmdkit.warn(stuck)
        extra["monkey_stop"], extra["hint"] = stuck, "monkey-still-running"
        marks.update({"hint": "monkey-still-running", "monkey_stop": stuck})
    if failure is not None and code not in scanrun.GUARD_CODES:          # the guard's own refusal and timeout are `finish`'s to report
        cmdkit.warn(FAILURES[failure])
        extra["failure"] = failure
    return scanrun.finish(
        root, args.run, tool=TOOL, label="Monkey", surface=SURFACE, folder=out, code=code, out=text, err=adbtool.guard_reason(code, text), seconds=seconds, ok_codes=tuple(range(0, 123)),
        count=lambda: len(found), reported=lambda folder, log_text: failure is None and stuck is None,
        missing_text=stuck or FAILURES.get(failure or "", "Monkey left no result"),
        timeout_note="monkey timed out (exit 124, the budget was %d seconds)" % int(timeout), summary_extra=extra,
        note_fields=marks or None)


# ---------------------------------------------------------------- replay

def cmd_replay(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    dev = _need_device(root, args.run)
    cid = args.candidate
    if not cid.startswith("MOB-"):
        raise Stop(2, "a Monkey candidate id is MOB- and 8 lowercase hex digits")
    try:
        candidate = findings.find_candidate(run_dir, cid)
        found = mobile_results.monkey_evidence(run_dir, candidate)
    except ValueError as exc:
        raise Stop(2, str(exc))
    throttle = checked_throttle(cmdkit.need_scope(root), dev.app, found["seed"], found["count"], found["throttle"])
    out = run_dir / VERIFY_FOLDER / ("monkey-replay-%s.json" % cid)
    reset = [sys.executable, "-B", str(_HERE / "device.py"), "--root", str(root), "reset", "--run", args.run] + (["--snapshot"] if dev.snapshot else [])
    again = [sys.executable, "-B", str(_HERE / "monkey_cmd.py"), "--root", str(root), "run", "--run", args.run, "--seed", str(found["seed"]), "--count", str(found["count"]),
             "--throttle", str(throttle), "--out", str(out)]
    sys.stdout.write(json.dumps({"steps": [{"step": "reset", "argv": reset}, {"step": "run", "argv": again}], "attempts": args.attempts, "needs": NEEDED,
                                 "signature": found["signature"],
                                 "note": "run the steps in order, stopping at the first that fails; run the pair %d times; the candidate stands when at least 2 of 3 attempts show "
                                         "its signature (monkey_cmd.verdict); an attempt that does not crash is not reproduced, never fixed" % args.attempts}) + "\n")
    return 0


# ---------------------------------------------------------------- command line

def _whole(low: int, high: Optional[int] = None) -> Callable[[str], int]:
    def parse(text: str) -> int:
        try:
            value = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError("%r is not a whole number" % text) from None
        if value < low or (high is not None and value > high):
            raise argparse.ArgumentTypeError("%d is out of range" % value)
        return value
    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="monkey_cmd.py", allow_abbrev=False, description="Monkey with a seed on the run's device: run it, replay a candidate by its seed.",
                                     epilog="A replay that does not crash is 'not reproduced', never 'fixed': the same seed gives the same events, not the same timing.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("run", help="run Monkey on the app's package and turn what it and the device log show into candidates", allow_abbrev=False)
    p.set_defaults(func=cmd_run)
    p.add_argument("--run", required=True)
    p.add_argument("--seed", required=True, type=_whole(0, MAX_SEED), help="Monkey's seed: the same seed gives the same event sequence, not the same timing")
    p.add_argument("--count", required=True, type=_whole(1), help="events to inject, at most %d" % MAX_MONKEY_EVENTS)
    p.add_argument("--throttle", type=_whole(0), metavar="MS", help="milliseconds between events, at least max(200, ceil(1000 / rps)) of the scope's rate for the app (the default)")
    p.add_argument("--out", metavar="FILE", help="default: candidates/mobile-monkey-<n>.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.add_argument("--dry-run", action="store_true", help="print the guarded commands and run none")
    p = sub.add_parser("replay", help="print the commands that repeat a candidate by its seed: a reset of the app, then the same run", allow_abbrev=False)
    p.set_defaults(func=cmd_replay)
    p.add_argument("--run", required=True)
    p.add_argument("--candidate", required=True, metavar="ID", help="MOB- and 8 hex digits; its seed, count and throttle come from its evidence, never from an argument")
    p.add_argument("--attempts", type=int, choices=ATTEMPTS, default=DEFAULT_ATTEMPTS,
                   help="how many times the verifier runs the pair: the candidate stands when 2 of 3 attempts show the same signature (verdict); a run with no crash is not reproduced")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {DeviceStateError: 5})


if __name__ == "__main__":
    sys.exit(main())
