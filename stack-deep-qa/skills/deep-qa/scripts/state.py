"""Run folders, the plan, resume and budgets for deep-qa.

State lives in `<project under test>/.deep-qa/`. A run is a folder `runs/<run id>/` with
`plan.json`, `ledger.jsonl` (written through the guard), `evidence/` and `junit/`. Exit codes:
0 ok, 1 nothing to resume, 2 bad input, 4 budget exhausted, 5 unreadable or unwritable state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import shutil
import subprocess
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import guard_argv, paths, read_json, write_json_atomic  # noqa: E402
import ledger  # noqa: E402
from locking import locked  # noqa: E402

MODES = {"quick": 2_000_000, "standard": 8_000_000, "deep": 25_000_000}
SURFACE_LIMITS: Dict[str, Dict[str, int]] = {
    "web": {"actions": 200, "tokens": 2_000_000},
    "android": {"actions": 100, "tokens": 1_500_000},
    "ios": {"actions": 100, "tokens": 1_500_000},
    "api": {"actions": 500},
    "mcp": {"actions": 400},
    "cli": {"actions": 300},
    "telegram": {"actions": 80},
    "security": {"actions": 80},     # the dynamic scanners only: one guarded run each (ZAP, Nuclei, dalfox, a replay); static scans are not counted
}
STATUSES = ("pending", "running", "done", "skipped", "failed", "blocked")
FINAL = {"done", "skipped", "failed", "blocked"}
SCHEMA = "deep-qa/plan@1"
GITIGNORE = "*\n!.gitignore\n!scope.yml\n"
MAX_TITLE = 200
MAX_REASON = 500
GUARD_TIMEOUT_S = 60
ENGINES = ("ssh",)                      # the engine a run can be bound to besides this machine's own: the Docker host of a lease, reached over ssh (`remote.py`)


class InputError(ValueError):
    """The caller passed something invalid (the CLI turns it into exit 2)."""


def now_iso(clock: Callable[[], float] = time.time) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock()))


def _clean_text(value: object, label: str, limit: int) -> str:
    if not isinstance(value, str):
        raise InputError("%s must be text" % label)
    text = value.strip()
    if not text:
        raise InputError("%s must not be blank" % label)
    if len(text) > limit:
        raise InputError("%s is longer than %d characters" % (label, limit))
    if any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in text):
        raise InputError("%s must not contain control characters" % label)
    return text


# ---------------------------------------------------------------- layout

def init_state(root: Path) -> Path:
    """Create `.deep-qa/` with its folders and a `.gitignore` that keeps only `scope.yml`."""
    paths.check_state_dir(root)                 # a symlinked or file-shaped state folder would redirect every write
    state = paths.state_dir(root)
    for folder in (paths.approvals_dir(root), paths.cache_dir(root), paths.runs_dir(root)):
        folder.mkdir(parents=True, exist_ok=True)
    try:
        with open(str(state / ".gitignore"), "x", encoding="utf-8") as f:
            f.write(GITIGNORE)
    except FileExistsError:
        pass
    return state


# ---------------------------------------------------------------- guard calls

def _guard_append(root: Path, run_id: str, event: str, detail: Dict[str, Any]) -> None:
    """Add an agent event through the guard; RuntimeError carries the guard's message on failure."""
    argv = guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event", event,
                      "--detail", json.dumps(detail))
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=GUARD_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("guard did not run: %s" % type(exc).__name__) from None
    if result.returncode != 0:
        raise RuntimeError("guard refused %s (exit %d): %s" % (event, result.returncode, result.stderr.strip()))


# ---------------------------------------------------------------- plan

def _plan_path(run_dir: Path) -> Path:
    return Path(run_dir) / "plan.json"


def _check_plan(plan: object) -> dict:
    if (not isinstance(plan, dict) or plan.get("schema") != SCHEMA or not isinstance(plan.get("tasks"), list)
            or not isinstance(plan.get("token_budget"), int) or isinstance(plan.get("token_budget"), bool)):
        raise ValueError("plan.json is not a deep-qa plan")
    return plan


def load_plan(run_dir: Path) -> dict:
    """The plan of a run; ValueError when plan.json is missing or not a plan."""
    plan = read_json(_plan_path(run_dir), None)
    if plan is None:
        raise ValueError("plan.json is missing")
    return _check_plan(plan)


def _check_binding(lease: object, engine: object) -> Tuple[str, str]:
    """`(lease id, engine)` of a run that works on a leased Docker host; InputError for anything else. A lease id has the shape `lease.py` gives it, the engine is one of `ENGINES`."""
    if not isinstance(lease, str) or paths.ID_RE.fullmatch(lease) is None:
        raise InputError("invalid lease id")
    if engine not in ENGINES:
        raise InputError("engine must be one of %s" % ", ".join(ENGINES))
    return lease, str(engine)


def new_run(root: Path, mode: str, *, clock: Callable[[], float] = time.time, lease: Optional[str] = None, engine: Optional[str] = None) -> str:
    """Create a run folder, its plan and the ledger's `run.start`; returns the run id. A run that works on a leased Docker host names it: `lease` (and `engine`, `ssh` by default) go into the
    plan and into the `run.start` entry, so the report and a later `down` or `reset` can see which engine the run's containers are on."""
    if mode not in MODES:
        raise InputError("mode must be one of %s" % ", ".join(MODES))
    binding: Dict[str, str] = {}
    if lease is not None or engine is not None:
        if lease is None:
            raise InputError("an engine needs the lease it belongs to")
        binding = dict(zip(("lease", "engine"), _check_binding(lease, "ssh" if engine is None else engine)))
    init_state(root)
    now = clock()
    run: Optional[Path] = None
    run_id = ""
    for _ in range(50):
        run_id = paths.new_run_id(now)
        candidate = paths.run_dir(root, run_id)
        try:
            os.mkdir(str(candidate))
        except FileExistsError:
            continue
        run = candidate
        break
    if run is None:
        raise RuntimeError("could not create a unique run folder")
    try:
        (run / "evidence").mkdir()
        (run / "junit").mkdir()
        write_json_atomic(_plan_path(run), {
            "schema": SCHEMA, "run_id": run_id, "mode": mode, "created_at": now_iso(lambda: now),
            "token_budget": MODES[mode], "tasks": [], **binding,
        })
        _guard_append(Path(root), run_id, "run.start", {"mode": mode, "token_budget": MODES[mode], **binding})
    except BaseException:
        shutil.rmtree(str(run), ignore_errors=True)
        raise
    return run_id


def check_engine(run_dir: Path, lease: str, engine: str = "ssh") -> None:
    """What `bind_engine` would refuse, without writing: ValueError when the run has no readable plan, InputError when it is bound to another lease or engine. `remote.py push` asks this before it
    sends anything and binds only when everything was sent."""
    lease, engine = _check_binding(lease, engine)
    held = load_plan(run_dir)
    if (held.get("lease"), held.get("engine")) not in ((None, None), (lease, engine)):
        raise InputError("the run is already bound to another lease or engine")


def bind_engine(run_dir: Path, lease: str, engine: str = "ssh") -> dict:
    """Record on a run's plan that it works on the Docker host of `lease` (`remote.py push` does this before anything is sent). Binding the same lease again changes nothing; a run that is already
    bound to another lease or engine is InputError: its containers are labelled in one engine only, and a `down` or `reset` that looked at the other one would find nothing and report a clean
    state. Returns `{"lease", "engine"}`."""
    lease, engine = _check_binding(lease, engine)
    path = _plan_path(run_dir)
    with locked(path):
        plan = load_plan(run_dir)
        held = (plan.get("lease"), plan.get("engine"))
        if held != (None, None):
            if held != (lease, engine):
                raise InputError("the run is already bound to another lease or engine")
            return {"lease": lease, "engine": engine}
        plan["lease"], plan["engine"] = lease, engine
        write_json_atomic(path, plan)
    return {"lease": lease, "engine": engine}


def plan_add(run_dir: Path, surface: str, title: str) -> str:
    """Append a pending task and return its id (`t01`, `t02`, ...)."""
    if surface not in paths.SURFACES:
        raise InputError("surface must be one of %s" % ", ".join(paths.SURFACES))
    title = _clean_text(title, "title", MAX_TITLE)
    path = _plan_path(run_dir)
    with locked(path):
        plan = load_plan(run_dir)
        task_id = "t%02d" % (len(plan["tasks"]) + 1)
        plan["tasks"].append({"id": task_id, "surface": surface, "title": title, "status": "pending",
                              "reason": None, "updated_at": now_iso()})
        write_json_atomic(path, plan)
    return task_id


def plan_set(run_dir: Path, task_id: str, status: str, reason: Optional[str] = None) -> dict:
    """Set a task's status (and its reason, replacing the old one); returns the updated task."""
    if status not in STATUSES:
        raise InputError("status must be one of %s" % ", ".join(STATUSES))
    if reason is not None:
        reason = _clean_text(reason, "reason", MAX_REASON)
    path = _plan_path(run_dir)
    with locked(path):
        plan = load_plan(run_dir)
        for task in plan["tasks"]:
            if isinstance(task, dict) and task.get("id") == task_id:
                task["status"] = status
                task["reason"] = reason
                task["updated_at"] = now_iso()
                write_json_atomic(path, plan)
                return task
    raise InputError("no such task")


def _unfinished(plan: dict) -> bool:
    if plan.get("ended_at"):
        return False
    tasks = plan["tasks"]
    return not tasks or any(not isinstance(t, dict) or t.get("status") not in FINAL for t in tasks)


def resume(root: Path) -> Optional[str]:
    """The id of the latest run that is not ended and still has open work, else None."""
    runs = paths.runs_dir(root)
    if not runs.is_dir():
        return None
    ids = sorted((p.name for p in runs.iterdir() if p.is_dir() and paths.RUN_ID_RE.fullmatch(p.name)), reverse=True)
    for run_id in ids:
        run = runs / run_id
        if not _plan_path(run).exists():
            continue
        try:
            plan = load_plan(run)
        except ValueError as exc:                # a broken plan must not hide the older runs behind it
            sys.stderr.write("state: skipping run %s: %s\n" % (run_id, exc))
            continue
        if _unfinished(plan):
            return run_id
    return None


def end_run(root: Path, run_id: str) -> None:
    """Mark the run ended and add `run.end`; does nothing when it already ended.

    `ended_at` is set under the plan lock, so a second caller sees it and returns; the guard call
    runs after the lock is released. When the guard refuses, the mark is taken back (if it is still
    ours) and the run stays open.
    """
    run = paths.run_dir(root, run_id)
    if not run.is_dir():
        raise InputError("no such run")
    path = _plan_path(run)
    with locked(path):
        plan = load_plan(run)
        if plan.get("ended_at"):
            return
        counts: Dict[str, int] = {}
        for task in plan["tasks"]:
            status = task.get("status") if isinstance(task, dict) else None
            counts[str(status)] = counts.get(str(status), 0) + 1
        ended_at = now_iso()
        plan["ended_at"] = ended_at
        write_json_atomic(path, plan)
    try:
        _guard_append(Path(root), run_id, "run.end", {"tasks": counts})
    except RuntimeError:
        with locked(path):
            plan = load_plan(run)
            if plan.get("ended_at") == ended_at:
                del plan["ended_at"]
                write_json_atomic(path, plan)
        raise


# ---------------------------------------------------------------- budget

def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def budget(run_dir: Path, surface: Optional[str] = None) -> dict:
    """Actions and tokens used so far against the limits; ValueError on a broken ledger or plan. Tokens nobody logged are `None` with `tokens_measured: False` (for the run and for each surface),
    never 0: a ledger entry (`model.stage`, with `--tokens`) has to carry them, and only then is the number real."""
    if surface is not None and surface not in paths.SURFACES:
        raise InputError("surface must be one of %s" % ", ".join(paths.SURFACES))
    plan = load_plan(run_dir)
    entries = ledger.read(Path(run_dir) / "ledger.jsonl")
    wanted = (surface,) if surface is not None else paths.SURFACES
    actions = {s: 0 for s in paths.SURFACES}
    tokens = {s: 0 for s in paths.SURFACES}
    measured = {s: False for s in paths.SURFACES}
    run_tokens = 0
    for entry in entries:
        spent = _count(entry.get("tokens"))
        run_tokens += spent
        where = entry.get("surface")
        if where not in actions:
            continue
        tokens[where] += spent
        measured[where] = measured[where] or spent > 0
        if entry.get("event") == "action.start":
            actions[where] += 1
        elif entry.get("event") == "actions":
            actions[where] += _count(entry.get("count"))
    surfaces: Dict[str, Any] = {}
    for name in wanted:
        limits = SURFACE_LIMITS[name]
        limit, token_limit = limits.get("actions"), limits.get("tokens")
        surfaces[name] = {
            "actions": actions[name], "limit": limit, "tokens": tokens[name] if measured[name] else None, "tokens_measured": measured[name], "token_limit": token_limit,
            "exhausted": (limit is not None and actions[name] >= limit)
            or (token_limit is not None and tokens[name] >= token_limit),
        }
    return {"run": {"tokens": run_tokens if run_tokens > 0 else None, "tokens_measured": run_tokens > 0, "token_budget": plan["token_budget"],
                    "exhausted": run_tokens >= plan["token_budget"]},
            "surfaces": surfaces}


# ---------------------------------------------------------------- CLI

class Exit(Exception):
    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _root(args: argparse.Namespace) -> Path:
    root = Path(os.path.abspath(args.root)) if args.root else Path.cwd()
    if not root.is_dir():
        raise Exit(2, "--root is not a directory")
    return root


def _run(args: argparse.Namespace) -> Path:
    """The existing run named by `--run`; checked before anything is read or written."""
    if paths.RUN_ID_RE.fullmatch(args.run) is None:
        raise Exit(2, "invalid run id")
    run = paths.run_dir(_root(args), args.run)
    if not run.is_dir():
        raise Exit(2, "no such run")
    return run


def emit(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def cmd_init(args: argparse.Namespace) -> int:
    print(init_state(_root(args)))
    return 0


def cmd_new_run(args: argparse.Namespace) -> int:
    root = _root(args)
    run_id = new_run(root, args.mode, lease=args.lease, engine=args.engine)
    emit({"run_id": run_id, "dir": str(paths.run_dir(root, run_id))})
    return 0


def cmd_bind(args: argparse.Namespace) -> int:
    emit(bind_engine(_run(args), args.lease, args.engine))
    return 0


def cmd_plan_add(args: argparse.Namespace) -> int:
    print(plan_add(_run(args), args.surface, args.title))
    return 0


def cmd_plan_set(args: argparse.Namespace) -> int:
    emit(plan_set(_run(args), args.task, args.status, args.reason))
    return 0


def cmd_plan_show(args: argparse.Namespace) -> int:
    emit(load_plan(_run(args)))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    run_id = resume(_root(args))
    if run_id is None:
        return 1
    print(run_id)
    return 0


def cmd_budget(args: argparse.Namespace) -> int:
    result = budget(_run(args), args.surface)
    emit(result)
    if result["run"]["exhausted"]:
        return 4
    if args.surface is not None and result["surfaces"][args.surface]["exhausted"]:
        return 4
    return 0


def open_leases(root: Path, run_id: str) -> Dict[str, list]:
    """The rented machines of the run that `leases.json` still holds open: `{"open": [ids], "scheduled": [ids]}`. `scheduled` is a Scaleway Mac mini inside Apple's 24 hour minimum, whose deletion is
    already asked for and happens later by its own deadline; `open` is anything else without a `deleted_at`. A missing file holds nothing; one that cannot be read is ValueError (exit 5): a run is not
    ended on a list nobody could read. Plain ids only (a lease id has a fixed shape)."""
    path = paths.state_dir(root) / "leases.json"
    try:
        records = read_json(path, [])
    except ValueError:
        raise ValueError("leases.json is not valid JSON, so the run's machines cannot be checked") from None
    if not isinstance(records, list):
        raise ValueError("leases.json is malformed, so the run's machines cannot be checked")
    found: Dict[str, list] = {"open": [], "scheduled": []}
    for record in records:
        if not isinstance(record, dict) or record.get("run_id") != run_id or record.get("deleted_at"):
            continue
        ident = record.get("id")
        ident = ident if isinstance(ident, str) and paths.ID_RE.fullmatch(ident) else "(unnamed)"
        found["scheduled" if record.get("deletion_scheduled_at") else "open"].append(ident)
    return found


def cmd_end_run(args: argparse.Namespace) -> int:
    _run(args)
    root = _root(args)
    leases = open_leases(root, args.run)
    if leases["open"]:
        raise Exit(4, "the run still holds %d rented machine(s) that are not deleted (%s): delete them with `lease.py delete --lease ID` and check with `lease.py sweep`, then end the run; "
                      "a machine is billed until it is deleted" % (len(leases["open"]), ", ".join(leases["open"][:5])))
    if leases["scheduled"]:
        sys.stderr.write("state: warning: %s is a rented Mac whose deletion is scheduled (Apple's 24 hour minimum): it still exists and still costs until its own deadline deletes it\n"
                         % ", ".join(leases["scheduled"][:5]))
    end_run(root, args.run)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="state.py", description="deep-qa run state, plan and budgets")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create .deep-qa/ with its folders and .gitignore").set_defaults(func=cmd_init)

    p = sub.add_parser("new-run", help="start a run; prints its id and folder")
    p.add_argument("--mode", required=True, choices=sorted(MODES, key=MODES.get))
    p.add_argument("--lease", help="the leased Docker host this run works on (a run made on the lease by `remote.py exec`)")
    p.add_argument("--engine", choices=ENGINES, help="the engine the lease's Docker is reached by (default with --lease: ssh)")
    p.set_defaults(func=cmd_new_run)

    p = sub.add_parser("bind", help="record that a run works on a leased Docker host")
    p.add_argument("--run", required=True)
    p.add_argument("--lease", required=True)
    p.add_argument("--engine", choices=ENGINES, default="ssh")
    p.set_defaults(func=cmd_bind)

    plan = sub.add_parser("plan", help="the run's plan").add_subparsers(dest="plan_command", required=True)
    p = plan.add_parser("add", help="add a pending task; prints its id")
    p.add_argument("--run", required=True)
    p.add_argument("--surface", required=True)
    p.add_argument("--title", required=True)
    p.set_defaults(func=cmd_plan_add)
    p = plan.add_parser("set", help="set a task's status")
    p.add_argument("--run", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--status", required=True, metavar="STATUS", help="one of %s" % ", ".join(STATUSES))
    p.add_argument("--reason")
    p.set_defaults(func=cmd_plan_set)
    p = plan.add_parser("show", help="print the plan as JSON")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_plan_show)
    p = plan.add_parser("list", help="same as show")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_plan_show)

    sub.add_parser("resume", help="print the latest unfinished run id; exit 1 when none").set_defaults(func=cmd_resume)

    p = sub.add_parser("budget", help="JSON usage against limits; exit 4 when exhausted")
    p.add_argument("--run", required=True)
    p.add_argument("--surface")
    p.set_defaults(func=cmd_budget)

    p = sub.add_parser("end-run", help="mark the run ended")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_end_run)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        return int(args.func(args))
    except Exit as exc:
        if exc.message:
            sys.stderr.write("state: %s\n" % exc.message)
        return exc.code
    except InputError as exc:
        sys.stderr.write("state: %s\n" % exc)
        return 2
    except paths.StateDirError as exc:
        sys.stderr.write("state: %s\n" % exc)
        return 5
    except OSError as exc:
        sys.stderr.write("state: cannot read or write state: %s\n" % type(exc).__name__)
        return 5
    except (ValueError, RuntimeError) as exc:
        sys.stderr.write("state: cannot use the run state: %s\n" % exc)
        return 5


if __name__ == "__main__":
    sys.exit(main())
