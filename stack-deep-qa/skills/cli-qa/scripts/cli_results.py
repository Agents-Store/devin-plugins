"""What `cli_cmd.py` and `tui_cmd.py` left in `runs/<run>/cli/`, turned into `CLI-` finding candidates. A read-only importer: it starts no process, opens no socket and writes only inside the run folder.

`candidates(folder, *, run_dir)` reads the surface folder `runs/<run>/cli/` and returns `{candidates, skipped, files, over_limit, other, failed_runs, refused, scored, complete}`:

- `runs/<n>.json` (`cli_cmd.py run` and `batch`, `schema: deep-qa/cli-run@1`): one run of the CLI in a fresh container. The oracles (`oracles.md` has the table and the reasons):
  `crash` (the program was killed by SIGSEGV, SIGABRT, SIGBUS, SIGFPE, SIGILL or SIGSYS, or it exited non-zero and printed a Go or Rust panic, or exited non-zero with an uncaught Python,
  Java or Node trace after input that is known to be benign; 1, high), `hang` (it did not exit within the time limit; 1, medium), `happy-path-nonzero` (a documented example, or a `--help`, that
  exits with another code than the one expected; 1, medium), `stack-trace` (a trace on stderr although the exit is 0: a trace the program recovered from, after benign input; 1, low; ruling
  PF-29: a non-zero exit with a trace is a `crash`, not this) and `hostile-output` (the output carried an OSC 52 write or query, a link that shows one host and opens another, a title query, a
  CSI query or a C1 control, counted by `termtext`, for input that carried none of it; 1, medium. When the arguments or the standard input carried the same kind of sequence the output is an
  echo of the input: it is listed in `other` with `echo: true`, never as a candidate).
- A candidate needs **the same signature in two clean-state runs** of the same command (`cli_cmd.py` repeats a run that looks suspicious in a fresh container, `--repeat`, default 2): a signature seen once
  is listed in `other` as `seen_once`, and a signature that the repeat did not show is `not_reproduced`. Neither is a candidate. `reproductions` is `{passed, attempts}` of the group.
- `fuzz/results/<n>/result.json` (`cli_fuzz.py run`, `schema: deep-qa/cli-fuzz@1`): `fuzz-crash` (a crash the fuzz driver found and **reproduced twice** with the same crash id, in fresh containers; 1, high; the evidence says whether the
  tool's output showed it shrank the input: `minimized` is a label, never a gate). A crash reproduced fewer than twice is listed in `other`; a fuzz run that did not finish (`incomplete`, `failed`, `refused`, `not_cleaned`, an unreadable file) is a failed run, never "no crash"; `unsupported`
  is a note.
- `flags.json` (`cli_discover.py flags`): `flag-drift` (a flag declared in code and absent from the help, or shown by the help and not declared in code; static, 2, low).
- `tui/session.json` and `tui/snapshots/*.json` (`tui_cmd.py`): `tui-crash` (the program under the terminal driver ended by a crash signal, or ended with a panic or a trace on its last
  screen; 1, high), `hostile-output` from the session's counts (the raw bytes of a tmux capture, or the clipboard and title state of tui-test) and `tui-snapshot-diff` (a snapshot that differs from
  the baseline a human accepted in `.deep-qa/snapshots/<target>/<name>.json`; 2, low). A snapshot with no accepted baseline is not compared, and says so in `other`.

A run that did not finish because it could not start or be cleaned up (`failed`, `not_cleaned`), an unreadable file and an output longer than 64 KiB (`too_large`) are an **incomplete result**: they are listed in
`failed_runs`, with the hint to run them again, and never read as "no finding". A run the guard **refused** (`refused`) is listed apart, in `refused`, with the hint `not rerunnable`: it started nothing, a second try
gets the same answer, and it does not make `complete` false (it is a finding about the command line that was asked for, not a hole in what was read). Everything read is output of a program, so untrusted: files are plain and bounded (`importkit.read_json`), every document is masked on its PARSED form
(`importkit.mask_parsed`: each string cleaned by `termtext` and masked by value and shape) and every text shown goes through `importkit.clip`. A candidate id is `CLI-` and 8 hex digits of
`importkit.sha16(cli|route|oracle|signature)`; its evidence is `evidence/cli/<sig16>.json`. Exit codes: 0 ok, 2 usage, 5 nothing could be read (a run that left no report is not a pass).

`decide --run R --decisions FILE|-` records the triage of the **static** candidates (the oracles of `findings.STATIC_ORACLES`, such as `flag-drift`), the way `static_import.py add` does for `SEC-` ones:
`{"<candidate id>": {"decision": "accept|reject", "reason": TEXT}}`. `accept` stores the candidate as a finding (`findings.from_candidate` with the candidate's own confidence, level and
reproductions); `reject` stores nothing and is only recorded, so that a rejected candidate stays rejected in `runs/<run>/triage.json` with its masked reason. The checks are those of
`static_import.py`: the id must be a `CLI-` id of a candidate in the run's `candidates/*.json`, the reason is 1 to 500 characters of text, an entry has no other key, and **one bad entry changes nothing**.
A dynamic candidate (`crash`, `hang`, ...) is refused: a verifier replays it and `findings.py add --candidate` stores it. A static CLI candidate has no `known` path.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, loads_bounded, paths, read_json, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import secrets_scrub  # noqa: E402
import termtext  # noqa: E402

SURFACE = "cli"
PREFIX = "CLI-"
EVIDENCE_SCHEMA = "deep-qa/cli-evidence@1"
RUN_SCHEMA = "deep-qa/cli-run@1"
TREE_SCHEMA = "deep-qa/cli-tree@1"
FLAGS_SCHEMA = "deep-qa/cli-flags@1"
SESSION_SCHEMA = "deep-qa/tui-session@1"
SNAPSHOT_SCHEMA = "deep-qa/tui-snapshot@1"
BASELINE_DIR = ".deep-qa/snapshots"          # a baseline is a file a human put here: `<target>/<name>.json`, the same schema as a snapshot
LIMITS = {"runs": 2000, "snapshots": 200, "text": 20000, "flags": 500, "lines": 200}
MAX_CANDIDATES = 500
MAX_OTHER = 100
TITLE_CHARS = 120
EXCERPT_CHARS = 600
FUZZ_SCHEMA = "deep-qa/cli-fuzz@1"
LEVEL = {"fuzz-crash": 1, "crash": 1, "hang": 1, "happy-path-nonzero": 1, "stack-trace": 1, "hostile-output": 1, "flag-drift": 2, "tui-crash": 1, "tui-snapshot-diff": 2}
SEVERITY = {"fuzz-crash": "high", "crash": "high", "hang": "medium", "happy-path-nonzero": "medium", "stack-trace": "low", "hostile-output": "medium", "flag-drift": "low", "tui-crash": "high",
            "tui-snapshot-diff": "low"}
REPEATS_NEEDED = 2                            # the same signature in this many clean-state runs of one command

# what `termtext` counts that a program has no business writing for benign input (the brief's list; the count keys are `termtext.COUNT_KEYS`)
HOSTILE_KEYS = ("osc52_write", "osc52_query", "osc8_foreign", "title_query", "csi_query", "c1")
HOSTILE_WORDS = {"osc52_write": "an OSC 52 clipboard write", "osc52_query": "an OSC 52 clipboard query", "osc8_foreign": "a link whose text shows one host and opens another",
                 "title_query": "a window title query", "csi_query": "a terminal report query", "c1": "a raw C1 control character"}
FINISHED = ("ok", "timeout", "too_large")     # the program ran (a record of any other status is an incomplete result)
INCOMPLETE = ("refused", "failed", "not_cleaned")   # a record that did not finish (`cli_cmd.py` exits 4 for any of them); this importer judges `refused` apart (`_Collector.refusal`)
INPUTS = ("benign", "malformed", "unknown")

# the signals that mean the program itself fell over (a fault, an abort, an illegal instruction), as the shell shows them: 128 + the number. SIGKILL (the memory limit, our own stop), SIGTERM, SIGINT,
# SIGHUP and SIGPIPE are how a program is stopped or how a pipe ends, never a defect of its own.
CRASH_SIGNALS = {4: "SIGILL", 6: "SIGABRT", 7: "SIGBUS", 8: "SIGFPE", 11: "SIGSEGV", 31: "SIGSYS"}

_Skip = importkit.Skip
_PLAIN_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}", re.ASCII)
_FILE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_NUMBERED = re.compile(r"\d{1,9}\.json", re.ASCII)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)

# a runtime that gave up: Go (`panic:`) and Rust (`thread 'main' panicked at`)
_PANIC = (re.compile(r"^panic: .+", re.M), re.compile(r"thread '[^']*' panicked at.*"))
# an uncaught exception of a managed runtime: Python, Java and Node (at least two stack lines)
_PY_TRACE = re.compile(r"^Traceback \(most recent call last\):", re.M)
_JAVA_TRACE = re.compile(r'^Exception in thread "[^"]*" .+', re.M)
_NODE_AT = re.compile(r"^[ \t]+at [^\n]+:\d+:\d+\)?[ \t]*$", re.M)


def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _int(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _clip(text: object, limit: int = importkit.TEXT_CHARS) -> str:
    return importkit.clip(text, limit)


# ---------------------------------------------------------------- the readers of one run (pure)

def signal_of(code: Optional[int]) -> Optional[int]:
    """The signal number behind an exit status: a negative status (a process the OS stopped: `-11`) and the shell's `128 + n` for 129 to 159 (`139`). None for any other status."""
    if code is None:
        return None
    if code < 0:
        return -code
    if 129 <= code <= 159:
        return code - 128
    return None


def crash_signal(code: Optional[int]) -> Optional[str]:
    """The name of the crash signal the status stands for (`SIGSEGV`), or None: not a signal, or one that is no defect of the program (see `CRASH_SIGNALS`)."""
    number = signal_of(code)
    return CRASH_SIGNALS.get(number) if number is not None else None


def _line_around(text: str, start: int, end: int) -> str:
    begin = text.rfind("\n", 0, start) + 1
    stop = text.find("\n", end)
    return text[begin:stop if stop >= 0 else len(text)].strip()


def panic_line(text: str) -> Optional[str]:
    """The line of a Go or Rust panic in `text`, or None."""
    for pattern in _PANIC:
        found = pattern.search(text)
        if found is not None:
            return _line_around(text, found.start(), found.end())
    return None


def trace_line(text: str) -> Optional[str]:
    """The line that names the exception of an uncaught Python, Java or Node stack trace in `text` (the last unindented line after Python's header, Java's `Exception in thread` line, the line above
    the first stack line of Node), or None. A Go or Rust panic is `panic_line`, not this."""
    found = _PY_TRACE.search(text)
    if found is not None:
        lines = [line for line in text[found.end():].split("\n") if line.strip() and not line[0].isspace()]
        return lines[-1].strip() if lines else found.group(0)
    found = _JAVA_TRACE.search(text)
    if found is not None:
        return _line_around(text, found.start(), found.end())
    matches = list(_NODE_AT.finditer(text))
    if len(matches) >= 2:
        first = matches[0]
        before = [line for line in text[:first.start()].split("\n") if line.strip() and not line[0].isspace()]
        return before[-1].strip() if before else first.group(0).strip()
    return None


class Suspect(dict):
    """One thing an oracle saw in one run: `oracle`, `signature`, `title`, `expected`, `actual`, `excerpt`, and `echo` for an output that repeats the input."""


def suspects(run: Mapping[str, Any]) -> List[Suspect]:
    """What the oracles find in one run record (`deep-qa/cli-run@1`), in the order `crash`, `hang`, `happy-path-nonzero`, `stack-trace`, `hostile-output`. Pure: no file is read.

    A run that did not finish (`status` outside `FINISHED`) has none. A run that timed out is a `hang` and nothing else of its exit; an output cut at the limit (`too_large`) has no trustworthy
    exit, so only the output is read. Input is `benign` only when the record says so (`--input benign`, a `--help`, a documented example): an uncaught trace after any other input is
    expected behaviour of a program that was given something it cannot take, and is no oracle (a signal or a panic always is)."""
    found: List[Suspect] = []
    status = _str(run.get("status"))
    if status not in FINISHED:
        return found
    code = _int(run.get("exit"))
    out, err = _str(run.get("stdout")), _str(run.get("stderr"))
    benign = _str(run.get("input")) == "benign"
    expect = _int(run.get("expect"))
    timed_out = run.get("timed_out") is True or status == "timeout"
    crashed = False
    if timed_out:
        found.append(Suspect(oracle="hang", signature="no exit within the time limit", title="the program does not exit", expected="the program ends on its own within the time limit",
                             actual="still running when the time limit passed", excerpt=err or out))
    elif status == "ok" and code is not None:
        named = crash_signal(code)
        if named is not None:
            found.append(Suspect(oracle="crash", signature="killed by %s" % named, title="the program is killed by %s" % named, expected="the program ends with an exit code of its own",
                                 actual="exit status %d: %s" % (code, named), excerpt=err or out))
            crashed = True
        elif code != 0:
            line = panic_line(err) or panic_line(out)
            kind = "panics"
            if line is None and benign:
                line = trace_line(err)
                kind = "ends with an uncaught exception"
            if line is not None:
                found.append(Suspect(oracle="crash", signature=importkit.signature(line), title="the program %s" % kind, expected="the program reports a failure in its own words and exits",
                                     actual=line, excerpt=err or out))
                crashed = True
        if code == 0 and benign:
            line = panic_line(err) or trace_line(err)
            if line is not None:
                found.append(Suspect(oracle="stack-trace", signature=importkit.signature(line), title="the program prints a stack trace and still exits 0",
                                     expected="a recovered error is reported in one line, not as a stack trace", actual=line, excerpt=err))
        if expect is not None and code != expect and not crashed:
            found.append(Suspect(oracle="happy-path-nonzero", signature="exit %d instead of %d" % (code, expect),
                                 title="a documented use exits %d instead of %d" % (code, expect), expected="exit %d" % expect, actual="exit %d" % code, excerpt=err or out))
    counts, echoed = _dict(run.get("counts")), _dict(run.get("input_counts"))
    for key in HOSTILE_KEYS:
        number = _int(counts.get(key))
        if number is None or number <= 0:
            continue
        found.append(Suspect(oracle="hostile-output", signature="%s in the output" % key, title="the output carries %s" % HOSTILE_WORDS[key], key=key, count=number,
                             echo=(_int(echoed.get(key)) or 0) > 0, expected="the output of a program is text: no sequence that a terminal acts on",
                             actual="%d x %s (counted by the sanitizer; the bytes are in quarantine, never here)" % (number, key), excerpt=err or out))
    return found


# ---------------------------------------------------------------- the collector

def _words(argv: Sequence[Any]) -> List[str]:
    return [_clip(w, 120) for w in argv if isinstance(w, str)][:64]


def _run_setup(run: dict) -> Dict[str, Any]:
    """The `env` (a name-to-value object of strings) and the `workdir` (a string) of a run record, only the keys the run carried: they are part of how it is reproduced."""
    given: Dict[str, Any] = {}
    env = {_clip(k, 64): _clip(v, 256) for k, v in list(_dict(run.get("env")).items())[:8] if isinstance(k, str) and isinstance(v, str)}
    if env:
        given["env"] = env
    if isinstance(run.get("workdir"), str) and run["workdir"]:
        given["workdir"] = _clip(run["workdir"], 256)
    return given


def _tagged(sig: str, route: str, argv: Sequence[Any]) -> str:
    """The signature of a candidate whose route is the root: the first words of the argv are added to it. A crash by a signal, a hostile output and a trace carry no command of their own, so two commands
    that the tree does not know would have the same `CLI-` id and the second would be dropped; their words keep them apart."""
    if route != "/":
        return sig
    words = " ".join(_words(argv)[:3])
    return "%s [%s]" % (sig, words) if words else sig


def _route(argv: Sequence[Any], tree: Set[Tuple[str, ...]]) -> str:
    """`/<command path>` of the run: the longest run of plain leading words that is a command of the tree (`cli_discover.py tree`), else `/`. The node of `app_model.py import-cli-tree`
    is `cli:ANY:` + this route, so a candidate lands on the command it is about."""
    lead: List[str] = []
    for word in argv:
        if not isinstance(word, str) or word.startswith("-") or _PLAIN_WORD.fullmatch(word) is None:
            break
        lead.append(word)
    for length in range(len(lead), 0, -1):
        if tuple(lead[:length]) in tree:
            return "/" + "/".join(lead[:length])
    return "/"


class _Collector:
    def __init__(self, run_dir: Path, folder: Path) -> None:
        self.run_dir = run_dir
        self.folder = folder
        self.built: Dict[str, dict] = {}
        self.other: List[dict] = []
        self.failed_runs: List[dict] = []
        self.refused: List[dict] = []
        self.scored = {"runs": 0, "finished": 0, "incomplete": 0, "refused": 0, "groups": 0, "suspect_groups": 0, "seen_once": 0, "not_reproduced": 0, "echo": 0}
        self.skipped = 0
        self.files = 0
        self.over = 0
        self.tree: Set[Tuple[str, ...]] = set()

    # ---- reading
    def read(self, path: Path, schema: Optional[str] = None) -> Any:
        """A bounded JSON file below the surface folder, masked on its PARSED form. None when there is no such file, or when it cannot be read or does not carry `schema` (counted as skipped and
        listed as a failed run: a file that is not read is not a result, and its absence from the findings is not a pass)."""
        try:
            if not importkit.present(path):
                return None
        except _Skip as exc:
            self.skipped += 1
            self.failed(self._name(path), "the file could not be checked (%s)" % _clip(exc, 80), "its content is missing from the result: the run is incomplete, not clean")
            return None
        try:
            document = importkit.mask_parsed(importkit.read_json(path, base=self.folder), secrets_scrub.root_of(self.run_dir))
        except (_Skip, ValueError) as exc:
            self.skipped += 1
            self.failed(self._name(path), "the file could not be read (%s)" % _clip(exc, 80), "its content is missing from the result: the run is incomplete, not clean")
            return None
        if schema is not None and not (isinstance(document, dict) and document.get("schema") == schema):
            self.skipped += 1
            self.failed(self._name(path), "the file is not a %s document" % schema.split("/")[-1], "its content is missing from the result")
            return None
        self.files += 1
        return document

    def _name(self, path: Path) -> str:
        try:
            return Path(path).relative_to(self.folder).as_posix()
        except ValueError:
            return Path(path).name

    def note(self, message: str, **fields: Any) -> None:
        if len(self.other) < MAX_OTHER:
            self.other.append({"message": _clip(message, 300), **fields})

    def failed(self, source: str, why: str, hint: str) -> None:
        self.failed_runs.append({"source": _clip(source, 120), "why": _clip(why, 200), "hint": _clip(hint, 200)})
        self.note("a failed run, not a finding: %s (%s)" % (why, hint))

    def refusal(self, source: str, why: str) -> None:
        """A run the guard refused: listed in `refused`, never in `failed_runs`, never a reason for `complete: false`."""
        self.refused.append({"source": _clip(source, 120), "why": _clip(why, 200), "hint": "not rerunnable"})
        self.note("a refused run, not a finding: %s (not rerunnable: the guard answers the same again)" % _clip(why, 160))

    # ---- one candidate
    def add(self, oracle: str, route: str, sig: str, *, title: str, expected: str, actual: str, steps: Sequence[str], source: Mapping[str, Any], excerpt: str,
            passed: int, attempts: int) -> None:
        made = importkit.candidate(SURFACE, PREFIX, route, oracle, sig)
        cid = made["id"]
        if cid in self.built:
            if self.built[cid].get("signature") != sig or self.built[cid].get("oracle") != oracle:
                self.note("two findings have the same id %s (route %s, oracle %s): the second was not listed" % (cid, route, oracle))
            return
        if len(self.built) >= MAX_CANDIDATES:
            self.over += 1
            return
        key = importkit.sha16(SURFACE, route, oracle, sig)
        name = "evidence/%s/%s.json" % (SURFACE, key)
        document = {"schema": EVIDENCE_SCHEMA, "id": cid, "oracle": oracle, "route": route, "signature": sig, "source": dict(source), "excerpt": _clip(excerpt, EXCERPT_CHARS)}
        target = self.run_dir / "evidence" / SURFACE / (key + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(target, secrets_scrub.scrub_json(document))
        raw: Dict[str, Any] = {"title": _clip(title, TITLE_CHARS), "surface": SURFACE, "kind": "bug", "severity": SEVERITY[oracle], "oracle": oracle, "route": route, "signature": sig,
                               "oracle_level": LEVEL[oracle], "steps": [_clip(s, 200) for s in steps], "evidence": [name],
                               "reproductions": {"passed": passed, "attempts": attempts}, "confidence": "low"}
        for field, value in (("expected", expected), ("actual", actual)):
            if value:
                raw[field] = value
        try:
            item = findings.normalize(raw)
        except findings.FindingError as exc:
            self.note("candidate refused: %s" % exc)
            return
        item["id"] = cid
        self.built[cid] = item

    # ---- the command tree (for the route of a run)
    def read_tree(self) -> None:
        document = self.read(self.folder / "tree.json", TREE_SCHEMA)
        for node in _list(_dict(document).get("nodes")):
            words = _dict(node).get("path")
            if isinstance(words, list) and len(words) <= 6 and all(isinstance(w, str) and _PLAIN_WORD.fullmatch(w) for w in words):
                self.tree.add(tuple(words))

    # ---- the runs
    def runs(self) -> None:
        folder = self.folder / "runs"
        names = sorted((p for p in _listing(folder) if _NUMBERED.fullmatch(p.name)), key=lambda p: int(p.stem))
        if len(names) > LIMITS["runs"]:
            self.over += len(names) - LIMITS["runs"]
            names = names[:LIMITS["runs"]]
        groups: Dict[str, List[Tuple[int, dict]]] = {}
        for path in names:
            run = self.read(path, RUN_SCHEMA)
            if not isinstance(run, dict):
                continue
            number = _int(run.get("n")) or int(path.stem)
            self.scored["runs"] += 1
            status = _str(run.get("status"))
            if status == "refused":
                self.scored["refused"] += 1
                self.refusal("runs/%d.json" % number, "the guard refused the run: %s" % (_clip(run.get("why"), 120) or "no reason given"))
                continue
            if status in INCOMPLETE or status not in FINISHED:
                self.scored["incomplete"] += 1
                self.failed("runs/%d.json" % number, "the run did not finish (%s: %s)" % (status or "no status", _clip(run.get("why"), 120)),
                            "run it again: a run that did not finish is not a clean run")
                continue
            if status == "too_large":
                self.scored["incomplete"] += 1
                self.failed("runs/%d.json" % number, "the output is longer than the 64 KiB that are read: the run is incomplete",
                            "what was read is judged, the rest was not: run it again with less output")
            self.scored["finished"] += 1
            group = _str(run.get("group")) or "run-%d" % number
            groups.setdefault(group, []).append((number, run))
        self.scored["groups"] = len(groups)
        for group, members in sorted(groups.items()):
            self.group(group, members)

    def group(self, group: str, members: List[Tuple[int, dict]]) -> None:
        attempts = len(members)
        seen: Dict[Tuple[str, str], List[Tuple[int, Suspect, dict]]] = {}
        for number, run in members:
            for suspect in suspects(run):
                if suspect.get("echo"):
                    continue
                seen.setdefault((suspect["oracle"], suspect["signature"]), []).append((number, suspect, run))
        first_number, first = members[0]
        argv = _list(first.get("argv"))
        route = _route(argv, self.tree)
        seen = {(oracle, _tagged(sig, route, argv)): hits for (oracle, sig), hits in seen.items()}
        if any(suspect.get("echo") for _n, run in members for suspect in suspects(run)):
            echoes = sorted({s["key"] for _n, run in members for s in suspects(run) if s.get("echo")})
            self.scored["echo"] += len(echoes)
            self.note("the output of `%s` repeats a sequence that the input carried (%s): an echo of the input, informational" % (" ".join(_words(argv)[:8]), ", ".join(echoes)),
                      oracle="hostile-output", echo=True, informational=True, route=route, run=first_number)
        if seen:
            self.scored["suspect_groups"] += 1
        for (oracle, sig), hits in sorted(seen.items()):
            passed = len({n for n, _s, _r in hits})
            number, suspect, run = hits[0]
            if passed < REPEATS_NEEDED:
                if attempts >= REPEATS_NEEDED:
                    self.scored["not_reproduced"] += 1
                    self.note("%s on `%s` (%s) was seen in %d of %d clean runs: not reproduced, not a candidate" % (oracle, " ".join(_words(argv)[:8]), sig, passed, attempts),
                              oracle=oracle, route=route, not_reproduced=True, run=number)
                else:
                    self.scored["seen_once"] += 1
                    self.note("%s on `%s` (%s) was seen once: run it again in a fresh container (cli_cmd.py run --repeat 2) before it is a candidate" % (oracle, " ".join(_words(argv)[:8]), sig),
                              oracle=oracle, route=route, seen_once=True, run=number)
                continue
            line = shlex.join(_words(argv)) if argv else "(no arguments)"
            given = _run_setup(run)                                              # the env and the workdir the run was given: without them the steps do not reproduce it
            flags = "".join(" --env %s" % shlex.quote("%s=%s" % pair) for pair in sorted(given.get("env", {}).items()))
            flags += " --workdir %s" % shlex.quote(given["workdir"]) if "workdir" in given else ""
            self.add(oracle, route, sig, title="%s: %s" % (oracle, suspect["title"]), expected=_clip(suspect["expected"], 200), actual=_clip(suspect["actual"], 200),
                     steps=["run the CLI in a fresh container%s: %s" % ((" (cli_cmd.py run%s)" % flags) if flags else "", line), "do it again: the same result (%d of %d runs)" % (passed, attempts)],
                     source=dict({"runs": sorted({n for n, _s, _r in hits}), "group": group, "exit": _int(run.get("exit")), "signal": _int(run.get("signal")), "input": _str(run.get("input")),
                                  "counts": _dict(run.get("counts")), "argv": _words(argv)}, **given),
                     excerpt=suspect["excerpt"], passed=passed, attempts=attempts)

    # ---- the fuzz runs
    def fuzz(self) -> None:
        folder = self.folder / "fuzz" / "results"
        for entry in sorted((p for p in _listing(folder) if re.fullmatch(r"\d{1,9}", p.name)), key=lambda p: int(p.name))[:LIMITS["runs"]]:
            name = "fuzz/results/%s/result.json" % entry.name
            result = self.read(entry / "result.json", FUZZ_SCHEMA)
            if not isinstance(result, dict):
                continue
            status = _str(result.get("status"))
            if status == "unsupported":
                self.note("fuzz run %s was not made: %s" % (entry.name, _clip(result.get("why"), 160)), oracle="fuzz-crash", unsupported=True)
                continue
            if status != "ok" or result.get("complete") is not True:                  # an unfinished run is a failed run; a crash it recorded is still judged below (two reproductions make it a candidate)
                self.failed(name, "the fuzz run did not finish (%s: %s)" % (status or "no status", _clip(result.get("why"), 120)), "run it again: a fuzz run that did not finish is not a clean run")
            crash = _dict(result.get("crash"))
            if not crash:
                continue
            repro = _dict(crash.get("reproductions"))
            passed, attempts = _int(repro.get("passed")) or 0, _int(repro.get("attempts")) or 0
            minimized = crash.get("minimized") is True                       # a label on the finding, never a gate: the gate is two identical reproductions
            if passed < REPEATS_NEEDED:
                self.note("a fuzz crash (%s) was found but is not confirmed: reproduced %d of %d times; it needs two identical reproductions (%s)" % (
                    _clip(crash.get("id"), 24), passed, attempts, "input minimized" if minimized else "input not minimized"), oracle="fuzz-crash", not_reproduced=True)
                continue
            sig = "%s at %s" % (_clip(crash.get("signal"), 120), _clip(crash.get("first_frame"), 80))
            words = _words(_list(crash.get("argv")))
            head = "the fuzzed command line makes the program crash: "
            label = "" if minimized else " (not minimized)"                           # the title is what the report tables and SARIF show: the label must be in it; the id is made of the signature alone
            self.add("fuzz-crash", "/", sig, title="%s%s%s" % (head, _clip(crash.get("signal"), TITLE_CHARS - len(head) - len(label)), label),
                     expected="a bad command line is answered with a usage error and an exit code, never a crash", actual="%s at %s%s" % (_clip(crash.get("signal"), 100), _clip(crash.get("first_frame"), 80), "" if minimized else " (the input was not seen being minimized)"),
                     steps=["run cli_fuzz.py run --lang %s with the run's seeds (deep mode)" % _clip(result.get("lang"), 10),
                            "run the %s again in a fresh container: the same crash (%d of %d)" % ("minimized input" if minimized else "input (not minimized: the tool's output did not show it shrank)", passed, attempts)],
                     source={"fuzz": entry.name, "lang": _clip(result.get("lang"), 10), "crash_id": _clip(crash.get("id"), 24), "input_sha256": _clip(crash.get("input_sha256"), 64), "input_bytes": _int(crash.get("input_bytes")),
                             "minimized": minimized, "argv": words, "executions": _int(result.get("executions"))},
                     excerpt=_str(crash.get("excerpt")), passed=passed, attempts=attempts)

    # ---- flags that the code and the help disagree about
    def flags(self) -> None:
        document = self.read(self.folder / "flags.json", FLAGS_SCHEMA)
        if not isinstance(document, dict):
            return
        drift = _dict(document.get("drift"))
        if not drift:
            self.note("flags.json holds no comparison: run cli_discover.py tree first, then flags again")
            return
        hits = [h for h in _list(document.get("hits")) if isinstance(h, dict)][:LIMITS["flags"]]
        where = {_str(h.get("flag")): h for h in hits}
        complete = document.get("complete") is True
        for flag in [f for f in _list(drift.get("in_code_only")) if isinstance(f, str)][:LIMITS["flags"]]:
            hit = _dict(where.get(flag))
            at = "%s:%s" % (_clip(hit.get("file"), 100), hit.get("line")) if hit.get("file") else "the source"
            self.add("flag-drift", "/", "%s is declared in code and absent from --help" % _clip(flag, 60), title="the flag %s is declared in code and the help does not show it" % _clip(flag, 60),
                     expected="every flag the code declares is in the help", actual="declared at %s, not in the help" % at, steps=["read the --help of every command", "compare it with the parser in %s" % at],
                     source={"flag": _clip(flag, 60), "file": _clip(hit.get("file"), 160), "line": hit.get("line")}, excerpt="%s declared at %s" % (_clip(flag, 60), at), passed=1, attempts=1)
        if not complete:
            self.note("flag drift: the code was not read completely (%s): flags the help shows and the code does not declare are not scored" % _clip(", ".join(
                [_str(f) for f in _list(document.get("failed"))[:3]] + ["unsupported parser" for _ in _list(document.get("unsupported"))[:1]]
                + [_str(document.get("reason"))] * bool(document.get("reason"))) or "incomplete", 160))
            return
        for flag in [f for f in _list(drift.get("in_help_only")) if isinstance(f, str)][:LIMITS["flags"]]:
            self.add("flag-drift", "/", "%s is in --help and declared nowhere in code" % _clip(flag, 60), title="the flag %s is in the help and the code does not declare it" % _clip(flag, 60),
                     expected="every flag the help shows is declared in the code", actual="shown by the help, not found in the parser source", steps=["read the --help of every command", "search the parser for it"],
                     source={"flag": _clip(flag, 60)}, excerpt="%s is in the help only" % _clip(flag, 60), passed=1, attempts=1)

    # ---- the terminal session
    def session(self, document: Any) -> None:
        if not isinstance(document, dict):
            return
        target = _str(document.get("target"))
        driver = _str(document.get("driver"))
        if document.get("complete") is False:
            self.failed("tui/session.json", "the terminal session is incomplete (%s)" % _clip(document.get("why"), 120), "its output was not read completely: it is not a clean session")
        steps = ["start the terminal session (%s)" % _clip(driver or "driver", 20), "replay tui/steps"]
        counts, echoed = _dict(document.get("counts")), _dict(document.get("input_counts"))
        for key in HOSTILE_KEYS:
            number = _int(counts.get(key))
            if number is None or number <= 0:
                continue
            if (_int(echoed.get(key)) or 0) > 0:
                self.scored["echo"] += 1
                self.note("the terminal output repeats a sequence that the keys typed carried (%s): an echo of the input, informational" % key, oracle="hostile-output", echo=True, informational=True)
                continue
            self.add("hostile-output", "/", _tagged("%s in the terminal session output" % key, "/", _list(document.get("program"))), title="the terminal output carries %s" % HOSTILE_WORDS[key],
                     expected="the output of a program is text: no sequence that a terminal acts on", actual="%d x %s seen by the %s driver" % (number, key, _clip(driver, 20)), steps=steps,
                     source={"driver": _clip(driver, 20), "counts": counts, "target": _clip(target, 60)}, excerpt="%s: %d" % (key, number), passed=1, attempts=1)
        ended = _dict(document.get("exit"))
        code = _int(ended.get("code"))
        if ended and code is not None:                          # `expected` only says that the code is the one a step asked for: a crash signal, a panic or an uncaught trace is a crash whatever was asked
            tail = _str(ended.get("tail"))
            named = crash_signal(code)
            line = None if named else (panic_line(tail) if code != 0 else None) or (trace_line(tail) if code != 0 else None)
            if named is not None or line is not None:
                sig = _tagged("killed by %s" % named if named else importkit.signature(line or ""), "/", _list(document.get("program")))
                self.add("tui-crash", "/", sig, title="the terminal program %s" % ("is killed by %s" % named if named else "ends with a panic or an uncaught exception"),
                         expected="the program stays up until a step ends it", actual="exit status %d%s" % (code, ": %s" % line if line else ""), steps=steps,
                         source={"driver": _clip(driver, 20), "exit": code, "signal": _int(ended.get("signal"))}, excerpt=line or tail, passed=1, attempts=1)

    def snapshots(self, session: Any) -> None:
        target = _str(_dict(session).get("target")).split(":", 1)[-1]
        names = sorted((p for p in _listing(self.folder / "tui" / "snapshots") if p.name.endswith(".json")))[:LIMITS["snapshots"]]
        for path in names:
            snap = self.read(path, SNAPSHOT_SCHEMA)
            if not isinstance(snap, dict):
                continue
            name = _str(snap.get("name"))
            if _NAME.fullmatch(name) is None or _NAME.fullmatch(target) is None:
                self.note("snapshot %s has no name that can name a baseline: not compared" % _clip(path.name, 40))
                continue
            base = self._baseline(target, name)
            if base is None:
                self.note("snapshot %s has no accepted baseline (%s/%s/%s.json): not compared; a human accepts one by copying the snapshot there" % (name, BASELINE_DIR, target, name),
                          oracle="tui-snapshot-diff", baseline=False)
                continue
            old, new = _screen(base), _screen(snap)
            if old == new:
                continue
            changed = [i for i in range(max(len(old), len(new))) if (old[i] if i < len(old) else None) != (new[i] if i < len(new) else None)]
            first = changed[0]
            was, now = (old[first] if first < len(old) else "(no line)"), (new[first] if first < len(new) else "(no line)")
            self.add("tui-snapshot-diff", "/", "%d changed line(s), the first at line %d" % (len(changed), first + 1), title="the screen %s differs from its accepted baseline" % name,
                     expected="the screen equals the baseline a human accepted: %s" % _clip(was, 120), actual="line %d reads: %s" % (first + 1, _clip(now, 120)),
                     steps=["start the terminal session", "reach the screen %s" % name, "take the snapshot and compare it with the baseline"],
                     source={"snapshot": name, "changed_lines": len(changed), "first": first + 1}, excerpt="line %d: %s | baseline: %s" % (first + 1, _clip(now, 200), _clip(was, 200)),
                     passed=1, attempts=1)

    def _baseline(self, target: str, name: str) -> Optional[dict]:
        root = secrets_scrub.root_of(self.run_dir)
        path = Path(root) / BASELINE_DIR / target / (name + ".json")
        try:
            if not importkit.present(path):
                return None
        except _Skip as exc:
            self.failed("%s/%s/%s.json" % (BASELINE_DIR, target, name), "the baseline could not be checked (%s)" % _clip(exc, 80), "the snapshot was not compared")
            return None
        try:
            document = importkit.mask_parsed(importkit.read_json(path, base=Path(root) / ".deep-qa"), root)
        except (_Skip, ValueError) as exc:
            self.failed("%s/%s/%s.json" % (BASELINE_DIR, target, name), "the baseline could not be read (%s)" % _clip(exc, 80), "the snapshot was not compared")
            return None
        if not (isinstance(document, dict) and document.get("schema") == SNAPSHOT_SCHEMA):
            self.failed("%s/%s/%s.json" % (BASELINE_DIR, target, name), "the baseline is not a %s document" % SNAPSHOT_SCHEMA.split("/")[-1], "the snapshot was not compared")
            return None
        return document


def _screen(snapshot: Mapping[str, Any]) -> List[str]:
    """The lines of a snapshot's viewport, each without trailing space, with the empty lines at the end dropped: a screen is its text, not the width of the terminal."""
    lines = [_str(line).rstrip() for line in _list(snapshot.get("viewport"))][:LIMITS["lines"]]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _listing(folder: Path) -> List[Path]:
    """The entries of a real folder (a link or a missing folder is empty), at most a bounded number."""
    try:
        if folder.is_symlink() or not folder.is_dir():
            return []
        return sorted(folder.iterdir())[:LIMITS["runs"] + 1]
    except OSError:
        return []


def candidates(folder: Path, *, run_dir: Path) -> dict:
    """The candidates of one CLI surface folder (`runs/<run>/cli`): see the module text for what is read. Nothing but a finding's evidence file is written, below `evidence/cli/` of the run."""
    run_dir, folder = Path(run_dir), Path(folder)
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        collector = _Collector(run_dir, folder)
        collector.read_tree()
        collector.runs()
        collector.fuzz()
        collector.flags()
        session = collector.read(folder / "tui" / "session.json", SESSION_SCHEMA)          # the target name of the baselines comes from the session
        collector.session(session)
        collector.snapshots(session)
        built = sorted(collector.built.values(), key=lambda c: (findings.SEVERITIES.index(c["severity"]), c["oracle"], c["signature"]))
        return {"candidates": built, "skipped": collector.skipped, "files": collector.files, "over_limit": collector.over, "other": collector.other, "failed_runs": collector.failed_runs,
                "refused": collector.refused, "scored": collector.scored, "complete": not collector.failed_runs and not collector.over}


# ---------------------------------------------------------------- command line

def _need_folder(run_dir: Path, raw: str) -> Path:
    """The folder `--dir` names: the run's own `cli/` folder (links followed)."""
    base = os.path.realpath(str(run_dir / SURFACE))
    target = os.path.realpath(os.path.abspath(raw))
    if target != base or not os.path.isdir(target):
        raise ValueError("--dir is the run's own folder of cli_cmd.py: runs/<run>/cli")
    return Path(target)


def cmd_candidates(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = paths.run_dir(root, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    folder = _need_folder(run_dir, args.dir)
    out = confine_out(run_dir, args.out or str(run_dir / "candidates" / "cli-results.json"))
    result = candidates(folder, run_dir=run_dir)
    try:
        settled = importkit.settle(run_dir, out, result, replace=args.replace)
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    kept, dropped = result["candidates"], settled["already_listed"]
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, result)
    for note in importkit.settle_notes(settled, out):
        sys.stderr.write(note + "\n")
    if result["failed_runs"]:
        sys.stderr.write("%d run(s) or file(s) did not finish or could not be read: the result is incomplete, not clean (read failed_runs in %s)\n" % (len(result["failed_runs"]), out.name))
    return importkit.finish({"out": str(out), "candidates": len(kept), "already_listed": dropped, "kept_from_earlier": settled["kept_from_earlier"], "replaced": settled["replaced"], "other": len(result["other"]), "failed_runs": len(result["failed_runs"]), "refused": len(result["refused"]),
                             "skipped": result["skipped"], "files": result["files"], "over_limit": result["over_limit"], "complete": result["complete"]},
                            hint="run cli_cmd.py run or batch first")


DECISIONS = ("accept", "reject")
REASON_CHARS = 500
DECISIONS_BYTES = 1024 * 1024
TRIAGE_SCHEMA = "deep-qa/static-triage@1"            # the file `static_import.py add` writes: the decisions of both importers share it, by candidate id
ID_RE = re.compile(r"CLI-[0-9a-f]{8}", re.ASCII)


def _read_decisions(source: str) -> Dict[str, Any]:
    try:
        if source == "-":
            data = sys.stdin.buffer.read(DECISIONS_BYTES + 1)
        else:
            with open(source, "rb") as handle:
                data = handle.read(DECISIONS_BYTES + 1)
    except OSError:
        raise ValueError("cannot read --decisions")
    if len(data) > DECISIONS_BYTES:
        raise ValueError("--decisions is larger than %d bytes" % DECISIONS_BYTES)
    try:
        document = loads_bounded(data.decode("utf-8"), 64)
    except (ValueError, UnicodeDecodeError):
        raise ValueError("--decisions is not UTF-8 JSON")
    if not isinstance(document, dict):
        raise ValueError("--decisions is one JSON object of candidate ids")
    return document


def _check_decisions(run_dir: Path, document: Dict[str, Any]) -> Dict[str, Tuple[str, str, Dict[str, Any]]]:
    """Every entry checked before any is stored: `{id: (decision, masked reason, candidate)}`. ValueError names the first bad entry."""
    checked: Dict[str, Tuple[str, str, Dict[str, Any]]] = {}
    for cid, entry in document.items():
        if ID_RE.fullmatch(cid) is None:
            raise ValueError("%s is not a candidate id (CLI- and 8 hex digits)" % _clip(cid, 40))
        try:
            candidate = findings.find_candidate(run_dir, cid)
        except ValueError as exc:
            raise ValueError("%s: %s (run `candidates` again)" % (cid, exc))
        if candidate.get("oracle") not in findings.STATIC_ORACLES:
            raise ValueError("%s is a dynamic candidate (%s): a verifier replays it, and findings.py add --candidate stores it; a decision file takes the static ones" % (cid, _clip(candidate.get("oracle"), 40)))
        if not isinstance(entry, dict) or set(entry) != {"decision", "reason"}:
            raise ValueError("%s: a decision is {\"decision\": ..., \"reason\": ...}" % cid)
        decision, reason = entry["decision"], entry["reason"]
        if decision not in DECISIONS:
            raise ValueError("%s: decision is one of %s (a static CLI candidate has no `known` path)" % (cid, ", ".join(DECISIONS)))
        if not isinstance(reason, str) or not reason.strip() or len(reason) > REASON_CHARS or any(ord(c) < 32 and c not in "\n\t" for c in reason):
            raise ValueError("%s: reason is 1 to %d characters of text" % (cid, REASON_CHARS))
        checked[cid] = (decision, secrets_scrub.scrub(reason.strip()), candidate)
    return checked


def cmd_decide(args: argparse.Namespace) -> int:
    run_dir = paths.run_dir(args.root_path, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    decisions = _check_decisions(run_dir, _read_decisions(args.decisions))
    raws: Dict[str, Dict[str, Any]] = {}
    for cid, (decision, _reason, candidate) in decisions.items():
        if decision != "accept":
            continue
        try:
            raw = findings.from_candidate(candidate, confidence=_str(candidate.get("confidence")) or "low", oracle_level=candidate.get("oracle_level"), reproductions=1)
            findings.normalize(raw)
        except findings.FindingError as exc:
            raise ValueError("%s cannot be stored: %s" % (cid, exc))
        raws[cid] = raw
    stored: Dict[str, str] = {}
    created = 0
    try:
        for cid, raw in raws.items():
            finding, was_new = findings.add(run_dir, raw)
            stored[cid] = finding["id"]
            created += 1 if was_new else 0
    except RuntimeError as exc:
        sys.stderr.write("%s\n" % exc)
        return 5
    path = run_dir / "triage.json"
    try:
        document = _dict(read_json(path, {}))
    except ValueError:
        sys.stderr.write("triage.json is not valid JSON\n")
        return 5
    table = _dict(document.get("decisions"))
    for cid, (decision, reason, candidate) in decisions.items():
        table[cid] = {"decision": decision, "reason": reason, "tool": "cli-results", "signature": _clip(candidate.get("signature"), 200), "finding": stored.get(cid)}
    write_json_atomic(path, {"schema": TRIAGE_SCHEMA, "decisions": table})
    counts = {name: sum(1 for d, _r, _c in decisions.values() if d == name) for name in DECISIONS}
    sys.stdout.write(json.dumps({"triage": str(path), "findings_created": created, **counts}) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli_results.py", allow_abbrev=False, description="What cli_cmd.py and tui_cmd.py left behind, as CLI- finding candidates.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn runs/<run>/cli into candidates", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--dir", required=True, metavar="DIR", help="the run's folder of cli_cmd.py (runs/<run>/cli)")
    p.add_argument("--out", metavar="FILE", help="default: candidates/cli-results.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.add_argument("--replace", action="store_true", help="write only the fresh candidates over the file (the default merges them with the candidates it already holds, by id)")
    p.set_defaults(func=cmd_candidates)
    p = sub.add_parser("decide", help="record the triage of the static candidates (accept stores a finding, reject only records)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--decisions", required=True, metavar="FILE|-", help="a JSON object {candidate id: {decision, reason}}; decision is accept or reject; - reads standard input")
    p.set_defaults(func=cmd_decide)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    try:
        paths.check_state_dir(root)
        with secrets_scrub.active(root):
            return int(args.func(args))
    except paths.StateDirError as exc:
        sys.stderr.write("%s\n" % exc)
        return 5
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    except OSError as exc:
        sys.stderr.write("cannot read or write state: %s\n" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
