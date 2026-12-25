"""What the dynamic scanner wrappers (`zap_cmd.py`, `nuclei_cmd.py`, `dast_cmd.py`, the API wrappers and the role matrix) share: the route to a target, the container's cleanup, the
outcomes of a guarded run and the end of a run (`finish`: scrub, log, ledger note, printed result).

Every scanner container gets exactly one route to a target:

- a local target (a loopback address that is one of the run's sandbox ports) is reached through the run's forwarder,
  `--network container:qa-<run>-fwd`, with no proxy;
- any other host goes through the run's egress proxy: `egress.allowed_for` keeps the `host:port` pairs the guard allows for the
  action class, `egress.start` starts Squid for exactly those, and the container joins `qa-<run>_egress_in` with its own proxy
  setting pointing at `qa-<run>-egress:3128`.

`session` starts the proxy of a staging route, hands out the network, and in a `finally` removes the run's container of that
tool by its labels (when the run did not end by itself) and then, in an inner `finally` that runs even when that removal raised,
the proxy with its two networks: a network that a container still uses cannot be removed, so the order is part of the contract.

`finish` is what every wrapper does after the container ran: it hides the role and target secret values in every file of the run's
tool folder (a file that cannot be cleaned is removed; one that cannot be removed ends the run with exit 5, whatever the guard
reported), writes `run.log`, writes the ledger note (`{"scanner", "status", "exit", "results", "seconds"}` and `error` when it
did not run), and prints the result. Library module, no command line.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import contextlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import common  # noqa: E402,F401  (puts the guard's scripts on sys.path)
import locking  # noqa: E402
import paths  # noqa: E402
from masking import mask_text, plain_text  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import egress  # noqa: E402
import provision  # noqa: E402
import qa_guard  # noqa: E402
import sandbox  # noqa: E402
import secrets_scrub  # noqa: E402

LOOPBACK_NAMES = (sandbox.LOOPBACK, "localhost")
MAX_LOG_BYTES = 262144
GUARD_CODES = common.GUARD_CODES                       # 124 timeout, 125 refusal, 126 not executable, 127 not found: the guard's own, nothing else
TOOL_RESERVED = qa_guard.EXIT_TOOL_RESERVED            # 123: the wrapped command itself exited with 124 to 127 (an engine error of `docker run`)
NOTE_KEYS = frozenset(("scanner", "status", "exit", "results", "seconds", "error"))      # what `finish` writes into a note itself
# exit code -> (status printed, status of the ledger note, why)
GUARD_OUTCOMES = {124: ("timeout", "failed", "timed out"),
                  125: ("refused", "refused", "refused by the guard"),
                  126: ("failed", "failed", "the command could not be executed"),
                  127: ("failed", "failed", "the command was not found")}


class Route:
    """How the container reaches the target: `sandbox` (the run's forwarder) or `staging` (the egress proxy)."""

    def __init__(self, kind: str, network: str, proxy: Optional[str], allowed: Sequence["egress.Allowed"] = ()) -> None:
        self.kind, self.network, self.proxy, self.allowed = kind, network, proxy, list(allowed)


def judge_for(root: Path, run_id: str, flow: Optional[str] = None):
    """The guard's own judge for this run: what it allows is what the egress proxy lets through. With `flow`, the judge finds the
    human's approval of that flow (a production active scan or write needs one); without a granted approval it decides as before."""
    return qa_guard.Judge(root, qa_guard.load_state(root), run_id, flow)


def choose_route(root: Path, run_id: str, scope: object, urls: Sequence[str], action_class: str, judge: Any) -> Route:
    """Where `urls` (the target first, then any others of the same origin) can be reached from: the sandbox when the target is
    a loopback port of the run's own sandbox, else the egress proxy for exactly the pairs `judge` allows for `action_class`.
    Stop 4 when there is no route; a loopback address that is not the sandbox's is never reached (it would be this host's)."""
    _scheme, host, port = cmdkit.origin_of(urls[0], "the target")
    if host in LOOPBACK_NAMES:
        try:
            ports = sandbox.published_ports(root, run_id)
        except sandbox.SandboxError as exc:
            raise Stop(5, str(exc))
        if ports is None or port not in ports:
            raise Stop(4, "active scans of a loopback address run only against a port of the run's own sandbox "
                          "(sandbox.py up first); this host's other services are not a target")
        return Route("sandbox", "container:" + sandbox.forwarder_name(run_id), None)
    allowed = egress.allowed_for(scope, list(urls), action_class, judge)
    if not any(a.host == host and a.port == port for a in allowed):
        raise Stop(4, "the guard does not allow %s for %s (an ownership proof, an approval or the scope's classes are "
                      "missing), or it is an IP literal, which the proxy never serves" % (plain_text(host, 80), action_class))
    return Route("staging", egress.network_in(run_id), "http://%s:%d" % (egress.proxy_name(run_id), egress.PORT), allowed)


SCANNER_LOCK = "scanner.lock"       # `runs/<run>/scanner.lock`: held by a heavy scanner for the whole of its run, on every route
HEAVY_TOOLS = frozenset(("zap", "nuclei", "schemathesis", "cats", "dalfox"))   # Hurl, the role matrix and `curl` are light: they never take it
_HOLDER_RE = re.compile(r"([a-z][a-z0-9-]{0,30}) ([0-2][0-9]:[0-5][0-9])\n?", re.ASCII)
PROXY_LOCK = "egress.lock"          # `runs/<run>/egress.lock`: held for the whole of a staging session


def _clock_hhmm() -> str:
    """The time of day in UTC, `HH:MM`: what a holder writes next to its tool name, and what a refusal shows."""
    return time.strftime("%H:%M", time.gmtime())


def _busy_text(path: Path) -> str:
    """The refusal of a run whose scanner lock is held: only a tool name and a time are ever shown, whatever the file holds."""
    found = _HOLDER_RE.fullmatch(locking.read_holder(path))
    who = "%s, started %s" % found.groups() if found else "unknown"
    return "another scanner (%s) holds this run; wait or stop it" % who


def _hold_scanner(root: Path, run_id: str, tool: str) -> int:
    """The run's scanner lock, held by the calling process: an exclusive non-blocking `fcntl.flock` on `runs/<run>/scanner.lock`, which the
    kernel drops with the process whatever ends it, so a wrapper killed by any signal frees it and a leftover file with no live lock is not a
    holder. The file holds `<tool> <HH:MM>` (UTC) for the refusal that names it. The lock is per run, never per machine. Stop 4 when another
    heavy scanner of this run holds it ("another scanner (zap, started 17:05) holds this run; wait or stop it")."""
    run_dir = paths.run_dir(root, run_id)
    if not run_dir.is_dir():
        raise Stop(4, "no such run: %s" % plain_text(run_id, 80))
    path = run_dir / SCANNER_LOCK
    try:
        fd = locking.try_hold(path)
    except (locking.LockUnsafe, OSError) as exc:
        raise Stop(4, "the scanner lock file of this run cannot be used: %s" % plain_text(str(exc), 200))
    if fd is None:
        raise Stop(4, _busy_text(path))
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, ("%s %s\n" % (tool, _clock_hhmm())).encode("ascii", "replace"), 0)
    except OSError:
        pass                                         # the lock is held; only the name of the holder could not be written
    return fd


hold_scanner = _hold_scanner      # for a caller that is not a scanner but must keep the run free of one (`pw_project.py test --reset-between`)


def _hold_proxy(root: Path, run_id: str, tool: str) -> int:
    """The run's proxy lock, held by the calling process: an exclusive non-blocking lock on `runs/<run>/egress.lock` that the kernel drops with the
    process, whatever ends it. Stop 4 when another session of this run holds it (it names that session: its tool and process)."""
    run_dir = paths.run_dir(root, run_id)
    if not run_dir.is_dir():
        raise Stop(4, "no such run: %s" % plain_text(run_id, 80))
    path = run_dir / PROXY_LOCK
    try:
        fd = locking.try_hold(path)
    except (locking.LockUnsafe, OSError) as exc:
        raise Stop(4, "the proxy lock file of this run cannot be used: %s" % plain_text(str(exc), 200))
    if fd is None:
        holder = locking.read_holder(path).strip().split()
        who = "%s, process %s" % (plain_text(holder[0], 40), plain_text(holder[1], 20)) if len(holder) >= 2 else "unknown"
        raise Stop(4, "another tool (%s) is using this run's proxy; run them one at a time, then start this one again" % who)
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, ("%s %d\n" % (tool, os.getpid())).encode("ascii", "replace"), 0)
    except OSError:
        pass                                         # the lock is held; only the name of the holder could not be written
    return fd


class Session:
    """The network a scanner container joins, and the exit code of its guarded run once it ended (None until then)."""

    def __init__(self, network: str) -> None:
        self.network = network
        self.code: Optional[int] = None


@contextlib.contextmanager
def session(root: Path, run_id: str, route: Route, *, lock: dict, runner: Any, tool: str) -> Iterator[Session]:
    """`_session`, with the run's scanner lock held around it when `tool` is a heavy scanner (`HEAVY_TOOLS`), on every route, sandbox included:
    a second heavy scanner of the run exits 4 before anything starts (`_hold_scanner`), and the lock goes last, whatever the result."""
    scanner = _hold_scanner(root, run_id, tool) if tool in HEAVY_TOOLS else None
    try:
        with _session(root, run_id, route, lock=lock, runner=runner, tool=tool) as current:
            yield current
    finally:
        if scanner is not None:
            locking.release(scanner)


@contextlib.contextmanager
def _session(root: Path, run_id: str, route: Route, *, lock: dict, runner: Any, tool: str) -> Iterator[Session]:
    """Start the egress proxy of a staging route (Stop 4 when it does not start), yield a `Session`, and clean up.

    When the block ends without a result (`session.code` is None: the runner raised) or with the guard's timeout (124) the
    run's container of `tool` is removed by its labels first (it may still be scanning, and a network that a container uses
    cannot be removed); then the proxy and its networks go, whatever the result."""
    current = Session(route.network)
    proxy_started = False
    held = _hold_proxy(root, run_id, tool) if route.kind == "staging" else None       # before anything starts: a refused session cleans up nothing
    try:
        if route.kind == "staging":
            try:
                started = egress.start(root, run_id, route.allowed, lock=lock, runner=runner)
            except egress.EgressError as exc:
                raise Stop(4, "the egress proxy did not start: %s" % plain_text(str(exc), 300))
            proxy_started = True
            current.network = started.network
        yield current
    finally:
        try:
            if current.code is None or current.code == 124:
                sandbox.remove_tool_containers(root, run_id, runner, tool=tool)
        finally:                                       # the proxy and its networks go even when the listing above raised
            try:
                if proxy_started:
                    egress.stop(root, run_id, runner)
            finally:
                if held is not None:
                    locking.release(held)


def labels(run_id: str, tool: str) -> Dict[str, str]:
    return {sandbox.LABEL: run_id, sandbox.TOOL_LABEL: tool}


def guard_env(environ: Mapping[str, str]) -> Dict[str, str]:
    """The environment of the guard child: the caller's whole one, as the guard reads `${VAR}` of a scope `match` from it. The
    container gets only what `docker_argv` and the private file name."""
    env = dict(environ)
    env["DO_NOT_TRACK"] = "1"
    return env


def note(root: Path, run_id: str, detail: Mapping[str, object], *, surface: str = "security") -> None:
    """The ledger note of one attempt, written through the guard on `surface` (`security` for ZAP, Nuclei and dalfox, as for the static
    scanners; the role matrix says `api`); Stop with the guard's own code when it cannot be written."""
    cmdkit.ledger_note(root, run_id, dict(detail), surface=surface)


def finish(root: Path, run_id: str, *, tool: str, label: str, surface: str, folder: Path, code: int, out: str, err: str,
           seconds: float, ok_codes: Sequence[int], count: Callable[[], int], reported: Callable[[Path, str], bool],
           missing_text: str, timeout_note: str, summary_extra: Optional[Mapping[str, object]] = None,
           log_reasons: Optional[Callable[[str], List[str]]] = None, notes: Optional[Callable[[int], List[str]]] = None,
           note_fields: Optional[Mapping[str, object]] = None, after: Optional[Callable[[bool], Mapping[str, object]]] = None) -> int:
    """The end of a wrapper's run, after the container ran and `session` cleaned up. Must be called inside
    `secrets_scrub.active(root)` (`cmdkit.run_main` does).

    Every file below `folder` is cleaned of the role and target secret values (`secrets_scrub.scrub_tree`: a file that cannot
    be rewritten is removed), `run.log` is written from the scrubbed output, and a ledger note says what happened. The note
    and the printed JSON `{tool, out, ...}` carry:

    - the guard's own codes (`GUARD_OUTCOMES`: 124 timeout, 125 refused, 126 and 127 failed): `status` of the note and `error`;
    - otherwise `ran` with `results` (`count()`), unless the tool's exit code is not in `ok_codes`, `reported(folder, log)` says
      it left no result file, `count()` cannot read it, or `log_reasons(log)` (what the tool said about its own run) names a
      problem: then `failed` with those reasons and the tail of stderr in `error`, and `results` 0.

    `summary_extra` is merged into the printed JSON; `notes(code)` returns lines (a plan's own errors) added to it as
    `plan_notes` when it returns any. `note_fields` are merged into every ledger note of the attempt (a marker such as
    `{"replay": true}`; a key that `finish` reports itself is a ValueError). `after(ran)` is called once the folder is clean,
    with whether the tool ran to its end (the note's status is `ran`), and its answer is merged into the printed JSON; it is not
    called when a file of the run could not be cleaned (exit 5: the files may still hold a secret, so nothing reads them). The result is the exit code: the guard's own, 0, or 5 when a file could not be cleaned or
    removed, whatever the tool reported (the file may still hold a secret)."""
    marks = dict(note_fields or {})
    if set(marks) & NOTE_KEYS:
        raise ValueError("a note field may not be one of %s" % ", ".join(sorted(NOTE_KEYS)))
    cleaned = secrets_scrub.scrub_tree(folder, root)
    err_text = secrets_scrub.scrub(err)
    log = secrets_scrub.scrub("%s\n%s" % (out, err))
    (folder / "run.log").write_bytes(log.encode("utf-8", "replace")[:MAX_LOG_BYTES])
    secrets_scrub.note_removed(root, run_id, surface, tool, cleaned)
    extra = dict(summary_extra or {})
    if code in GUARD_CODES:
        # every attempt is a note, so the report never shows a scanner as never tried: a timeout and a command that would not
        # start failed, the guard's 125 is a refusal (the guard keeps 124 to 127 for itself: the engine's own 125 arrives as 123)
        shown, note_status, why = GUARD_OUTCOMES[code]
        tail = mask_text(err_text.strip()[-300:])
        if code == 124:
            warn(timeout_note)
        elif code == 125:
            warn("%s did not run (exit 125): the guard refused it: %s" % (tool, tail))
        else:
            warn("the guard did not run %s (exit %d): %s" % (tool, code, tail))
        refusal: Dict[str, object] = {"scanner": tool, "status": note_status, "exit": code, "results": 0, "seconds": seconds,
                                      "error": why + ("; " + tail if tail and code != 124 else ""), **marks}
        note(root, run_id, refusal, surface=surface)
        later = dict(after(False)) if after is not None and cleaned.ok else {}
        sys.stdout.write(json.dumps({"tool": tool, "out": str(folder), "exit": code, "status": shown, **extra, **later,
                                     **cleaned.to_json()}) + "\n")
        return _clean_exit(tool, cleaned, code)
    reasons: List[str] = []
    results = 0
    if not reported(folder, log):
        reasons.append(missing_text)
    if code not in ok_codes:
        reasons.append("%s exited with %d%s" % (label, code, " (its own exit of 124 to 127, from the tool or from `docker run`; the ledger has the real code)"
                                               if code == TOOL_RESERVED else ""))
    if not reasons:
        try:
            results = count()
        except (ValueError, OSError) as exc:
            reasons.append("the report could not be read: %s" % plain_text(str(exc), 100))
    if not reasons and log_reasons is not None:
        reasons += log_reasons(log)
    failed = bool(reasons)
    done: Dict[str, object] = {"scanner": tool, "status": "failed" if failed else "ran", "exit": code,
                               "results": 0 if failed else results, "seconds": seconds}
    if failed:
        tail = secrets_scrub.scrub(err_text.strip()[-300:]) if err_text.strip() else ""
        done["error"] = "; ".join(reasons + ([tail] if tail else []))
    note(root, run_id, {**done, **marks}, surface=surface)
    later = dict(after(not failed)) if after is not None and cleaned.ok else {}
    summary: Dict[str, object] = {"tool": tool, "out": str(folder), **done, **extra, **later, **cleaned.to_json()}
    lines = notes(code) if notes is not None else []
    if lines:
        summary["plan_notes"] = lines
    sys.stdout.write(json.dumps(summary) + "\n")
    return _clean_exit(tool, cleaned, 0)


def _clean_exit(tool: str, cleaned: "secrets_scrub.ScrubReport", code: int) -> int:
    """`code`, or 5 when a file of the run could not be cleaned of a secret value and could not be removed either."""
    if cleaned.ok:
        return code
    warn("%s left a file that could not be cleaned of a secret value: %s" % (tool, ", ".join(cleaned.failed[:3])))
    return 5
