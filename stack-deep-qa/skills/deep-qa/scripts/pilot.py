"""The tools of the pilot protocol that read a run and the owner's notes: an audit, calibration data and a comparison with the owner's own baseline.

    pilot.py audit     --run RUN [--dir DIR] [--scope FILE ...]   no action above `observe` on a production target, and a ledger that verifies
    pilot.py calibrate --run RUN [--dir DIR]                       `calibration.json` in the run folder: actions per second, backoffs, stage times, budget
    pilot.py compare   --findings FILE --baseline DIR new, known and missed items against a folder of Markdown notes

The values for a pilot's local stack are `pilot_env.py`'s: it writes a file, so it is not an importer and has its own script. This one reads what a run or the owner left and sends nothing, and
it starts no process, so it is listed in `tools.IMPORTER_PATHS`; `calibrate` only reads the run and writes its own file in it. To audit a run that lives on a lease, run this script there
(`remote.py exec ... -- python3 <plugin>/skills/deep-qa/scripts/pilot.py audit --run RUN`) and read its JSON: there is no transport in this file.

- `audit` reads `env` from the scope the run confirmed: the sha256 of its last `scope.confirmed` entry before each action must be the hash of the current `.deep-qa/scope.yml` or of a text given by
  `--scope`; otherwise the actions above `observe` are listed as `scope-unavailable`. It prints sequence numbers and reason names, never the ledger's text.
- `calibrate` takes actions per second per target from the `action.start` times (the ledger's clock has whole seconds), the 429 count from `backoff` entries (the agent reports them), `duration_s`
  of each action per stage (a stage is a surface) and the budget from the run state (tokens no stage logged are `null` with `tokens_measured: false`, not 0). HTTP requests per second are not in the ledger and are not reported. `tokens_recorded` says whether any ledger
  entry carries `tokens`; when none does and the run has an action, the budget's unmeasured tokens (`null`) are nothing recorded, not nothing used, and a note says so (once on standard error too).
- `compare` reads Markdown files (headings and list items only; HTML and other formats are not read) below the baseline folder, a folder of the owner's known-issue notes (not a findings file), and changes nothing there; the output's `baseline` holds the number of items read, the count per file and the count per kind (`by_kind`); it writes `compare.json` at the top of the run folder of its findings (a run of the project, or a pulled one) and nowhere else: there is no `--out`.
  An item matches a finding by the URL path, or by at least `--min-shared` (default 2) shared lower-case words of four letters or more. A pairing is a lead for a person to check, not a proof: each matched item
  says how it was paired (`via`: `path` or `words`) and, for `words`, which words (`shared`, sorted, at most eight). Headings are items unless `--kinds list` is given, which reads the list items only.
- The note that a scope's role variable is not set is not printed by these two scripts: the values exist on the lease only (`secrets_scrub.unset_note(False)`); every other script keeps the note.

Exit codes: 0 ok; 2 bad input; 5 audit failed, or state that cannot be read or written.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import calendar
import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths, write_json_atomic  # noqa: E402
import importkit  # noqa: E402
import ledger  # noqa: E402
import scope_yaml  # noqa: E402
import secrets_scrub  # noqa: E402
import state as state_mod  # noqa: E402

SCHEMA_AUDIT = "deep-qa/pilot-audit@1"
SCHEMA_CALIBRATION = "deep-qa/pilot-calibration@1"
SCHEMA_COMPARE = "deep-qa/pilot-compare@1"
THIRD_PARTY = "(third-party)"          # the key of the actions that name no target
TITLE_CHARS = 100                      # a baseline item is shown as a title of at most this many characters
MAX_SCOPE_BYTES = 262144
MAX_FINDINGS_BYTES = 8 * 1024 ** 2
MAX_NOTE_BYTES = 1048576
MAX_NOTE_FILES = 200
MAX_NOTE_DEPTH = 4
MAX_TOTAL_NOTE_BYTES = 20 * 1024 ** 2
OBSERVE = "observe"
COMPARE_FILE = "compare.json"          # the one file `compare` writes, always at the top of the run folder of its findings
ITEM_KINDS = ("heading", "list")       # what `compare` reads of a note: `--kinds` takes a list of these
MAX_SHARED_SHOWN = 8                   # the shared words of a `words` pairing that are shown
MIN_SHARED_RANGE = (1, 10)             # `--min-shared`; the default 2 is the rule `compare` always had
DEFAULT_MIN_SHARED = 2
NO_TOKENS_NOTE = ("no ledger entry carries tokens: the token budget is unmeasured (null) because nothing recorded it; add a model.stage entry with --tokens per agent session "
                  "(references/state-protocol.md)")
SAFE_ENVS = ("local", "staging")
INCOMPLETE_FILE = "incomplete.json"   # `remote.py pull` writes it beside a pulled run whose ledger did not verify

# The names of the folders `remote.py pull` makes in the folder of the pulled runs of a lease: `<run>` is copy 1, `pull --numbered` makes `<run>.2`, `<run>.3`, ... up to `MAX_COPY_NUMBER`. This is the one place of the grammar
# (`remote.py` takes it from here), and the run id's own shape is `paths.RUN_ID_RE`'s.
COPY_NUMBER_RE = re.compile(r"[2-9]|[1-9][0-9]{1,5}", re.ASCII)
MAX_COPY_NUMBER = 999999


# ---------------------------------------------------------------- shared

def copy_parts(name: str) -> Optional[Tuple[str, int]]:
    """`(run id, copy number)` of the name of a pulled run folder (`<run>` is copy 1, `<run>.<N>` copy N), or None for any other name: a staging folder, `<run>.1`, `<run>.02`, `<run>.notes`, a number past `MAX_COPY_NUMBER`."""
    run_id, dot, tail = name.partition(".")
    if paths.RUN_ID_RE.fullmatch(run_id) is None:
        return None
    if not dot:
        return run_id, 1
    return (run_id, int(tail)) if COPY_NUMBER_RE.fullmatch(tail) else None


def marked_incomplete(folder: Path) -> bool:
    """Whether a pulled copy holds `incomplete.json`. A folder that cannot be searched is read as marked: a copy that cannot be checked is not one whose findings are to be trusted (`importkit.present` says `Skip` for it)."""
    try:
        return importkit.present(folder / INCOMPLETE_FILE)
    except importkit.Skip:
        return True


def _refuse_incomplete(folder: Path) -> None:
    """Stop 2 for a pulled copy that holds `incomplete.json` (its ledger did not verify, so its findings are not to be trusted); the message names the file and the newest complete copy of the same run beside it, if there is one."""
    if not marked_incomplete(folder):
        return
    parts = copy_parts(folder.name)
    best: Optional[Tuple[float, str]] = None
    if parts is not None:
        try:
            siblings = [entry.name for entry in os.scandir(str(folder.parent))]
        except OSError:
            siblings = []
        for name in siblings:
            other = copy_parts(name)
            if other is None or other[0] != parts[0] or name == folder.name:
                continue
            sibling = folder.parent / name
            try:
                info = os.lstat(str(sibling))
            except OSError:
                continue
            if not stat.S_ISDIR(info.st_mode) or marked_incomplete(sibling):
                continue
            if best is None or info.st_mtime > best[0]:
                best = (info.st_mtime, name)
    hint = "newest complete copy: %s" % best[1] if best is not None else "no complete copy of this run is here: pull it again (`remote.py pull --numbered`)"
    raise Stop(2, "%s holds %s: its pulled ledger did not verify, so its findings are not to be trusted (%s)" % (importkit.clip(folder.name, 80), INCOMPLETE_FILE, hint))


def _run_folder(root: Path, run_id: str, folder: Optional[str]) -> Path:
    """The run's folder: `--dir` when given (a pulled run is kept below `.deep-qa/remote`), else the run's own folder of the project. Stop 2 when there is none."""
    if paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise Stop(2, "invalid run id")
    path = Path(os.path.abspath(folder)) if folder else paths.run_dir(root, run_id)
    if not path.is_dir() or path.is_symlink():
        raise Stop(2, "no such run")
    if folder and _run_of(root, path / "ledger.jsonl") != Path(os.path.realpath(str(path))):
        raise Stop(2, "--dir must be a run folder of this project or a pulled copy below .deep-qa/remote")
    _refuse_incomplete(path)
    return path


def _emit(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def _read(path: Path, limit: int, what: str, base: Optional[Path] = None) -> bytes:
    try:
        return importkit.read_plain(path, limit, base=base)
    except importkit.Skip:
        raise Stop(2, "%s is not a plain file within %d bytes" % (what, limit)) from None


def _epoch(stamp: object) -> Optional[int]:
    try:
        return calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# ---------------------------------------------------------------- audit

def _scope_envs(text: str) -> Dict[str, str]:
    """`{target id: env}` of a scope's text, read as the scope file's own data (variables unresolved: only the ids and the envs are used)."""
    try:
        data = scope_yaml.loads(text)
    except scope_yaml.YamlSubsetError:
        return {}
    targets = data.get("targets") if isinstance(data, dict) else None
    found: Dict[str, str] = {}
    for entry in targets if isinstance(targets, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            found[entry["id"]] = str(entry.get("env"))
    return found


def audit_run(run_folder: Path, root: Path, extra_scopes: Sequence[str] = ()) -> Dict[str, Any]:
    """The audit of one run folder as a report: sequence numbers and reason names only."""
    ledger_path = run_folder / "ledger.jsonl"
    result = ledger.verify(ledger_path)
    report: Dict[str, Any] = {"schema": SCHEMA_AUDIT, "run": run_folder.name, "clean": False, "checked": 0, "offending": [], "reasons": {},
                              "chain": {"ok": result.ok, "entries": result.entries, "bad_seq": result.bad_seq}}
    if not result.ok:
        return report
    if result.entries == 0:
        report["reasons"] = {"no-ledger": []}
        return report
    entries = ledger.read(ledger_path)
    texts: Dict[str, str] = {}
    sources = [paths.scope_file(root)] + [Path(os.path.abspath(name)) for name in extra_scopes]
    for index, source in enumerate(sources):
        try:
            raw = importkit.read_plain(source, MAX_SCOPE_BYTES)
        except importkit.Skip:
            if index > 0:
                raise Stop(2, "--scope is not a plain file within %d bytes" % MAX_SCOPE_BYTES) from None
            continue
        texts.setdefault(hashlib.sha256(raw).hexdigest(), raw.decode("utf-8", "replace"))
    envs: Dict[str, Dict[str, str]] = {}
    confirmed: Optional[str] = None
    reasons: Dict[str, List[int]] = {}
    checked = 0

    def flag(reason: str, seq: int) -> None:
        reasons.setdefault(reason, []).append(seq)

    for entry in entries:
        seq = entry.get("seq")
        if entry.get("event") == "scope.confirmed":
            confirmed = entry.get("scope_sha256") if isinstance(entry.get("scope_sha256"), str) else None
            continue
        if entry.get("event") != "action.start" or entry.get("class") == OBSERVE or not _is_int(seq):
            continue
        checked += 1
        target = entry.get("target_id")
        if not isinstance(target, str) or not target:
            flag("no-target", seq)
        elif confirmed is None:
            flag("no-confirmation", seq)
        elif confirmed not in texts:
            flag("scope-unavailable", seq)
        else:
            if confirmed not in envs:
                envs[confirmed] = _scope_envs(texts[confirmed])
            env = envs[confirmed].get(target)
            if env is None:
                flag("unknown-target", seq)
            elif env not in SAFE_ENVS:
                flag("production-target", seq)
    offending = sorted({seq for found in reasons.values() for seq in found})
    report.update(clean=not offending, checked=checked, offending=offending, reasons=reasons)
    return report


def cmd_audit(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    report = audit_run(_run_folder(root, args.run, args.dir), root, args.scope or [])
    _emit(report)
    return 0 if report["clean"] else 5


# ---------------------------------------------------------------- calibrate

def cmd_calibrate(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run = _run_folder(root, args.run, args.dir)
    ledger_path = run / "ledger.jsonl"
    result = ledger.verify(ledger_path)
    if not result.ok or result.entries == 0:
        raise Stop(5, "the ledger does not verify (%s): nothing to calibrate from" % (result.message if not result.ok else "empty"))
    entries = ledger.read(ledger_path)
    started: Dict[int, Tuple[str, str]] = {}
    per: Dict[str, Dict[str, Any]] = {}

    def slot(target: str) -> Dict[str, Any]:
        return per.setdefault(target, {"stamps": [], "backoffs": 0, "backoff_seconds": 0.0, "stages": {}})

    for entry in entries:
        event, seq = entry.get("event"), entry.get("seq")
        if event == "action.start" and _is_int(seq):
            target = entry.get("target_id") if isinstance(entry.get("target_id"), str) and entry.get("target_id") else THIRD_PARTY
            surface = entry.get("surface") if isinstance(entry.get("surface"), str) else "unknown"
            started[seq] = (target, surface)
            found = slot(target)
            when = _epoch(entry.get("ts"))
            if when is not None:
                found["stamps"].append(when)
            stage = found["stages"].setdefault(surface, {"actions": 0, "ended": 0, "duration_s": 0.0})
            stage["actions"] += 1
        elif event == "action.end" and entry.get("start_seq") in started:
            target, surface = started[entry["start_seq"]]
            stage = slot(target)["stages"][surface]
            stage["ended"] += 1
            seconds = entry.get("duration_s")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                stage["duration_s"] += seconds
        elif event == "backoff" and isinstance(entry.get("target_id"), str):
            found = slot(entry["target_id"])
            found["backoffs"] += 1
            seconds = entry.get("seconds")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                found["backoff_seconds"] += seconds
    targets: Dict[str, Any] = {}
    for target in sorted(per):
        found = per[target]
        stamps = sorted(found["stamps"])
        actions = sum(stage["actions"] for stage in found["stages"].values())
        window = (stamps[-1] - stamps[0]) if stamps else 0
        counts: Dict[int, int] = {}
        for stamp in stamps:
            counts[stamp] = counts.get(stamp, 0) + 1
        targets[target] = {
            "actions": actions, "first_start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamps[0])) if stamps else None, "window_s": window,
            "actions_per_s": round(actions / max(window, 1), 3), "peak_actions_per_s": max(counts.values(), default=0),
            "backoffs": found["backoffs"], "backoff_seconds": round(found["backoff_seconds"], 3),
            "stages": {name: {"actions": s["actions"], "ended": s["ended"], "duration_s": round(s["duration_s"], 3)} for name, s in sorted(found["stages"].items())}}
    try:
        budget = state_mod.budget(run)
    except (ValueError, state_mod.InputError) as exc:
        raise Stop(5, "the run state cannot be read: %s" % exc) from None
    tokens_recorded = any(_is_int(entry.get("tokens")) and entry["tokens"] > 0 for entry in entries)        # the run state counts a positive whole number only
    notes = "actions per second come from whole-second ledger times; backoffs are the 429s the agent reported; HTTP requests per second are not recorded"
    if not tokens_recorded and started:
        notes += "; " + NO_TOKENS_NOTE
        cmdkit.warn(NO_TOKENS_NOTE)
    report = {"schema": SCHEMA_CALIBRATION, "run": run.name, "targets": targets, "budget": budget, "tokens_recorded": tokens_recorded, "notes": notes}
    write_json_atomic(run / "calibration.json", report)
    _emit(report)
    return 0


# ---------------------------------------------------------------- compare

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t#]*$")
_LIST_ITEM = re.compile(r"^[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+(.+?)[ \t]*$")
_URL_PATH = re.compile(r"https?://[^\s)>\]\"'`]+")
_BARE_PATH = re.compile(r"(?:^|(?<=[\s(\[`\"'<]))(/[A-Za-z0-9._~%/-]*[A-Za-z0-9_~%-])")
_WORD = re.compile(r"[^\W\d_]{4,}")


def _norm_path(path: str) -> Optional[str]:
    path = re.split(r"[?#]", path, 1)[0].rstrip("/").lower()
    return path if len(path) > 1 and path.startswith("/") else None


def paths_of(text: str) -> Set[str]:
    """The URL paths in a text: those of the URLs, and bare `/segment/...` words."""
    found: Set[str] = set()
    for url in _URL_PATH.findall(text):
        path = _norm_path(urlsplit(url).path)
        if path:
            found.add(path)
    for match in _BARE_PATH.finditer(_URL_PATH.sub(" ", text)):
        path = _norm_path(match.group(1))
        if path:
            found.add(path)
    return found


def words_of(text: str) -> Set[str]:
    return set(_WORD.findall(text.lower()))


def parse_items(text: str) -> List[Tuple[int, str, str]]:
    """`(line, kind, text)` of every heading and list item of a Markdown text, outside code fences. Nothing else of the text is read."""
    items: List[Tuple[int, str, str]] = []
    fence = False
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"^ {0,3}(```|~~~)", line):
            fence = not fence
            continue
        if fence:
            continue
        match = _HEADING.match(line)
        if match:
            items.append((number, "heading", match.group(1)))
            continue
        match = _LIST_ITEM.match(line)
        if match:
            items.append((number, "list", match.group(1)))
    return items


def read_baseline(folder: Path, kinds: Sequence[str] = ITEM_KINDS) -> List[Dict[str, Any]]:
    """The items of every `.md` file below `folder` (no link is followed, at most `MAX_NOTE_FILES` files, `MAX_NOTE_BYTES` each): `{file, line, kind, text}`; a kind that is not in `kinds` is not read as an item."""
    files: List[Path] = []

    def walk(path: Path, depth: int) -> None:
        try:
            with os.scandir(str(path)) as scan:
                entries = sorted(scan, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_dir(follow_symlinks=False) and depth < MAX_NOTE_DEPTH:
                walk(Path(entry.path), depth + 1)
            elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(".md"):
                files.append(Path(entry.path))

    walk(folder, 0)
    items: List[Dict[str, Any]] = []
    total = 0
    for path in files[:MAX_NOTE_FILES]:
        try:
            raw = importkit.read_plain(path, MAX_NOTE_BYTES, base=folder)
        except importkit.Skip:
            continue
        total += len(raw)
        if total > MAX_TOTAL_NOTE_BYTES:
            break
        shown = path.relative_to(folder).as_posix()
        for number, kind, text in parse_items(raw.decode("utf-8", "replace")):
            if kind in kinds:
                items.append({"file": shown, "line": number, "kind": kind, "text": text})
    return items


def _run_of(root: Path, path: Path) -> Optional[Path]:
    """The run folder that `path` lies in: the run folder of the project, or a pulled one below `.deep-qa/remote`; None for any other place."""
    try:
        parts = Path(os.path.realpath(str(path))).relative_to(Path(os.path.realpath(str(paths.state_dir(root))))).parts
    except ValueError:
        return None
    base = Path(os.path.realpath(str(paths.state_dir(root))))
    if len(parts) >= 3 and parts[0] == "runs" and paths.RUN_ID_RE.fullmatch(parts[1]):
        return base.joinpath(*parts[:2])
    if len(parts) >= 5 and parts[0] == "remote" and parts[2] == "runs" and copy_parts(parts[3]) is not None:
        return base.joinpath(*parts[:4])
    return None


def _finding_rows(path: Path) -> List[Tuple[str, Dict[str, Any]]]:
    rows: List[Tuple[str, Dict[str, Any]]] = []
    text = _read(path, MAX_FINDINGS_BYTES, "the findings file").decode("utf-8", "replace")
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            raise Stop(5, "the findings file does not parse at line %d" % number) from None
        if not isinstance(row, dict):
            raise Stop(5, "the findings file holds no object at line %d" % number)
        label = row["id"] if isinstance(row.get("id"), str) else "line %d" % number
        rows.append((importkit.clip(label, 60), row))
    return rows


def _kinds(text: str) -> Tuple[str, ...]:
    """The kinds of baseline item to read, from the comma list of `--kinds`: Stop 2 for an unknown kind, a duplicate or an empty list."""
    wanted = [part.strip() for part in text.split(",")]
    if not wanted or any(part not in ITEM_KINDS for part in wanted) or len(set(wanted)) != len(wanted):
        raise Stop(2, "--kinds is a comma list of %s, each at most once" % " and ".join(ITEM_KINDS))
    return tuple(wanted)


def _min_shared(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("--min-shared is a whole number from %d to %d" % MIN_SHARED_RANGE) from None
    if not MIN_SHARED_RANGE[0] <= value <= MIN_SHARED_RANGE[1]:
        raise argparse.ArgumentTypeError("--min-shared is a whole number from %d to %d" % MIN_SHARED_RANGE)
    return value


def cmd_compare(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    findings_path = Path(os.path.abspath(args.findings))
    run = _run_of(root, findings_path)
    if run is None:
        raise Stop(2, "--findings must lie in a run folder of the project, or in a pulled one below .deep-qa/remote")
    _refuse_incomplete(run)
    out = run / COMPARE_FILE
    baseline = Path(os.path.abspath(args.baseline))
    if not baseline.is_dir() or baseline.is_symlink():
        raise Stop(2, "--baseline is not a folder")
    min_shared, kinds = args.min_shared, _kinds(args.kinds)
    rows = _finding_rows(findings_path)
    items = read_baseline(baseline, kinds)
    for item in items:
        item["paths"], item["words"] = paths_of(item["text"]), words_of(item["text"])
    new: List[Dict[str, Any]] = []
    known: List[Dict[str, Any]] = []
    matched: Set[int] = set()
    for label, row in rows:
        title = row.get("title") if isinstance(row.get("title"), str) else ""
        route = row.get("route") if isinstance(row.get("route"), str) else ""
        where = row.get("location") if isinstance(row.get("location"), dict) else {}
        uri = where.get("uri") if isinstance(where.get("uri"), str) else ""
        wanted = paths_of(route if route.startswith(("/", "http")) else "") | paths_of(uri)
        if route.startswith("/"):
            normal = _norm_path(route)
            wanted |= {normal} if normal else set()
        words = words_of(title + " " + route)
        hits: List[Tuple[int, str, List[str]]] = []                              # (item, how it was paired, the shared words of a `words` pairing)
        for index, item in enumerate(items):
            if wanted & item["paths"]:
                hits.append((index, "path", []))
            elif len(words & item["words"]) >= min_shared:
                hits.append((index, "words", sorted(words & item["words"])[:MAX_SHARED_SHOWN]))
        shown = {"id": label, "title": importkit.clip(title, TITLE_CHARS)}
        if hits:
            matched.update(index for index, _via, _shared in hits)
            known.append(dict(shown, items=[{"file": items[i]["file"], "line": items[i]["line"], "title": importkit.clip(items[i]["text"], TITLE_CHARS), "via": via, "shared": shared}
                                            for i, via, shared in hits]))
        else:
            new.append(shown)
    missed = [{"file": item["file"], "line": item["line"], "kind": item["kind"], "title": importkit.clip(item["text"], TITLE_CHARS)}
              for index, item in enumerate(items) if index not in matched]
    per_file: Dict[str, int] = {}
    for item in items:
        per_file[item["file"]] = per_file.get(item["file"], 0) + 1
    if not items:
        cmdkit.warn("the baseline folder holds no Markdown note with a heading or a list item: every finding is new. --baseline is a folder of the known-issue notes (.md files), not a findings file")
    by_kind = {kind: sum(1 for item in items if item["kind"] == kind) for kind in ITEM_KINDS}
    report = {"schema": SCHEMA_COMPARE, "counts": {"new": len(new), "known": len(known), "missed": len(missed)},
              "baseline": {"items": len(items), "files": per_file, "by_kind": by_kind},      # what was read: a baseline that read as nothing is visible, not a run with no known issue
              "new": new, "known": known, "missed": missed}
    write_json_atomic(out, report)
    _emit(report)
    return 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pilot.py", allow_abbrev=False, description="The tools of the pilot protocol that read a run: an audit, calibration data and a comparison with the owner's baseline.")
    parser.add_argument("--root", help="the pilot project (default: the current directory)")
    sub = parser.add_subparsers(dest="command_name", required=True, metavar="COMMAND")

    def add(name: str, func: Callable[..., int], help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_, allow_abbrev=False)
        p.set_defaults(func=func)
        return p

    p = add("audit", cmd_audit, "no action above observe on a production target, and a ledger that verifies (exit 5 otherwise)")
    p.add_argument("--run", required=True)
    p.add_argument("--dir", metavar="DIR", help="the run folder, when it is a pulled one, below .deep-qa/remote")
    p.add_argument("--scope", action="append", metavar="FILE", help="a saved text of a scope the run confirmed (repeatable)")
    p = add("calibrate", cmd_calibrate, "write calibration.json in the run folder: actions per second, backoffs, stage times, budget")
    p.add_argument("--run", required=True)
    p.add_argument("--dir", metavar="DIR", help="the run folder, when it is a pulled one")
    p = add("compare", cmd_compare, "list new, known and missed items against a folder of Markdown notes")
    p.add_argument("--findings", required=True, metavar="FILE", help="the run's findings.jsonl")
    p.add_argument("--baseline", required=True, metavar="DIR", help="a folder of the owner's known-issue notes: Markdown (.md) files whose headings and list items are the known issues (read only; HTML and other formats are not read); "
                                                                      "the output counts the items read from each file and of each kind. A pairing with a finding is a lead to check: `via` and `shared` show why")
    p.add_argument("--min-shared", type=_min_shared, default=DEFAULT_MIN_SHARED, metavar="N", help="a finding and an item are paired by words when they share at least N words of four letters or more, %d to %d (default %d)"
                   % (*MIN_SHARED_RANGE, DEFAULT_MIN_SHARED))
    p.add_argument("--kinds", default=",".join(ITEM_KINDS), metavar="LIST", help="which parts of a note are items: a comma list from %s (default both; `list` leaves the headings out)" % ", ".join(ITEM_KINDS))
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    with secrets_scrub.unset_note(False):             # a role's variable is set on the lease only: here the note that it is not would be noise that hides the real warnings
        return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
