"""Fuzz the CLI under test in `deep` mode: seeds from the command tree, a Go or a Python harness in a copy of the project, run in the runner for a time budget, crashes confirmed twice.

`corpus --run R [--target cli:NAME]` builds the seeds of the run (`seeds(tree)`) from `runs/<run>/cli/tree.json`: the bare command, each flag alone with a typed placeholder, boundary values by type (empty, `0`,
`-1`, 2^31, 2^63, a very long string, a path with `..`), a command whose required argument is missing, flags the help says exclude each other, and one standard-input blob. They are stored in
`runs/<run>/cli/fuzz/seeds.json` (under `.deep-qa/`, never in the plugin tree, size-capped). Every seed is built at run time from fragments and the run's nonce (the "joined here" comments): no corpus of attack
strings is stored in a file, a fixture or a test.

`run --run R --lang go|python --budget SECONDS [--package DIR --entry KIND:NAME] [--main FILE] [--minimize S] [--flow F] [--dry-run]` **refuses unless the run's mode is `deep`** (exit 4, the mode is in the message).
It stages a copy of the project in the scratch folder (`cli_cmd.copy_project`: no link is followed, nothing outside the project is read), writes the generated harness into the COPY (never into the project),
and runs the fuzz driver in the runner with `--network none`, a wall-clock timeout, the scratch folder as the only writable mount, inside `qa_guard.py run --class active-scan` (the class of a fuzz run is
declared by this wrapper; the guard does not read `go test -fuzz` or a Python script, so the declaration is its only control, the same trust gap the README states for the class of an agent-declared command).

- **Go**: a generated `FuzzRun(f *testing.F)` takes a byte blob, splits it at NUL into the words of the command line and runs the command object of the project (`cobra:NAME`, a `*cobra.Command` variable the harness
  finds in the package, or `func:NAME`, `func-int:NAME`, `func-err:NAME`: a function of `[]string`). `go test -mod=vendor -run=^$ -fuzz=FuzzRun -fuzztime=<budget>s -fuzzminimizetime=<minimize>s`. `unsupported`
  when the module is not vendored (`vendor/modules.txt`: the runner has no network), when the target is a `binary` (the pinned `debian-slim` has no Go) or when the image has no `go`.
- **Python**: `python_harness_text(main_path)` is a Hypothesis test (`@given(st.lists(st.text()))` over the project's `main(argv)`); `SystemExit` and `argparse.ArgumentError` are the allowed answers to a bad
  command line, every other exception is a crash. The pinned `hypothesis` site is mounted read-only under the runner's tool folder (`PYTHONPATH`); `unsupported` when the image has no Python 3.12 (the pinned wheels).

A crash needs **two identical reproductions** (`crash_id(input_sha, signal_text, first_frame)`; each reproduction runs the failing input again in a fresh container with a freshly staged
copy); `minimized` is a label (the tool's output showed it shrank the input), never a gate. A seed that fails while Go checks the seed corpus is such a crash (`deepqa-seed-NNN` names the NNN-th seed written). A run that did not finish (a timeout, a build that failed, an output that cannot be read, no execution count), a container that is not confirmed gone and an output cut at the limit are an
**incomplete** result, never a clean one. Everything the container printed or wrote is untrusted: the output goes through `termtext.clean`, the result document is masked on its parsed form
(`importkit.mask_parsed`), the raw bytes go only to `quarantine/` (mode 0600) and the crashing input is kept as a hash, a hex prefix and cleaned words.
The result is `runs/<run>/cli/fuzz/<n>.json` (`deep-qa/cli-fuzz@1`); `cli_results.py` turns a confirmed crash into the oracle `fuzz-crash` (level 1, high).

Exit codes: 0 a result was written for a fuzz run that finished (read `status`: a crash is a result, not an error), 2 usage, 4 refused (not `deep` mode, the guard, the runner), unsupported or incomplete, 5 bad state.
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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import write_json_atomic  # noqa: E402
import cli_cmd  # noqa: E402
import cli_discover  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import importkit  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import state  # noqa: E402
import target_run  # noqa: E402
import termtext  # noqa: E402

SURFACE = "cli"
SCANNER = "fuzz"
ROLE = "fuzz"                                   # the container is `qa-<run>-fuzz`
FUZZ_DIR = "fuzz"
RESULT_SCHEMA = "deep-qa/cli-fuzz@1"
SEEDS_SCHEMA = "deep-qa/cli-fuzz-seeds@1"
LANGS = ("go", "python")
MIN_BUDGET, MAX_BUDGET = 10, 3600
DEFAULT_MINIMIZE = 10
MAX_MINIMIZE = 120
GO_TIMEOUT_MARGIN = 60                          # seconds on top of the budget and the minimization before `go test` itself gives up (under the guard's `BUILD_SLACK`)
BUILD_SLACK = 300.0                             # seconds a build and the minimization may take on top of the budget before the guard stops the container
REPLAY_TIMEOUT = 300.0
OUT_LIMIT = 400 * 1024                          # bytes read of the driver's output; more is `too_large`: incomplete
MAX_SEEDS = 300
MAX_POSITIONALS = 3                  # positional arguments of one command that get boundary seeds
MAX_SEED_BYTES = 256 * 1024                     # the whole stored corpus
LONG_LENGTH = 1000                              # `cli_cmd.MAX_WORD` is 1024: a seed can still be run by `cli_cmd.py run`
MAX_FLAGS_PER_NODE = 40
MAX_WORDS = cli_cmd.MAX_WORDS
CRASH_INPUT_HEX = 1024                          # bytes of the crashing input kept as hex
EXCERPT_CHARS = 600
GO_HARNESS_FILE = "zz_deepqa_fuzz_test.go"
GO_FUZZ_NAME = "FuzzRun"
GO_CORPUS = "testdata/fuzz/" + GO_FUZZ_NAME
GO_SEED_PREFIX = "deepqa-seed-"                 # the corpus files of the harness: `deepqa-seed-NNN` is the NNN-th seed (a project's own corpus never has this name)
PY_HARNESS_FILE = "deepqa_fuzz_harness.py"
PY_VERSION = "3.12"
PY_SITE = provision.OPT_DIR + "/hypothesis/" + provision.SITE_DIR
SCRATCH_DIR = "/scratch"
PROJECT_DIR = SCRATCH_DIR + "/" + cli_cmd.PROJECT_COPY

RUNNER: Any = None                              # patchable; None is `cli_cmd.RUNNER`, which is `cli_discover.RUNNER`

_SAFE_PATH_RE = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*", re.ASCII)
_ENTRY_RE = re.compile(r"(cobra|func|func-int|func-err):([A-Za-z_][A-Za-z0-9_]{0,63})", re.ASCII)
_PACKAGE_RE = re.compile(r"^package\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", re.M)
_COBRA_ROOT_RE = re.compile(r"^var\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*&cobra\.Command\s*\{", re.M)
_EXCLUSIVE_RE = re.compile(r"(?:mutually exclusive with|conflicts? with|cannot be (?:used |combined )?with|incompatible with)\s+[`'\"]?(-{1,2}[A-Za-z0-9][A-Za-z0-9._-]*)", re.I)
_GO_FAILING_RE = re.compile(r"Failing input written to (testdata/fuzz/%s/([A-Za-z0-9._-]{1,80}))" % GO_FUZZ_NAME)
_GO_EXECS_RE = re.compile(r"\bexecs:\s*(\d+)")
_GO_MINIMIZING_RE = re.compile(r"^\s*fuzz: (?:elapsed: [^,\n]*, )?minimizing\b", re.M)
_GO_SEED_RE = re.compile(r"failure while testing seed corpus entry: (\S+)")
_GO_SEED_OURS_RE = re.compile(r"%s/%s([0-9]{1,6})" % (GO_FUZZ_NAME, re.escape(GO_SEED_PREFIX)), re.ASCII)      # ASCII digits only: `\d` would take an Arabic-Indic digit too
_GO_PANIC_RE = re.compile(r"^\s*(?:testing\.go:\d+:\s*)?(panic: .+)$", re.M)
_GO_RECOVERED_TAIL_RE = re.compile(r"\[recovered[^\]\n]*\]")          # matched against the tail only (`go_signal`): a pattern with a leading `\s*` scanned from every space of a hostile line
_GO_TERMINATED_RE = re.compile(r"^\s*(fuzzing process (?:hung or )?terminated unexpectedly:? .+)$", re.M)
_GO_FRAME_RE = re.compile(r"(%s/[A-Za-z0-9_./-]+\.go):(\d+)" % re.escape(PROJECT_DIR))
_GO_BYTES_RE = re.compile(r'^\[\]byte\(("(?:[^"\\\n]|\\.)*")\)\s*$', re.M)


# ---------------------------------------------------------------- the seeds

@dataclass(frozen=True)
class Seed:
    """One start of a fuzz run: the words after the program, and an optional standard-input blob. `kind` says how it was made (`bare`, `flag`, `boundary`, `missing-required`, `exclusive`, `stdin`)."""
    id: str
    kind: str
    argv: Tuple[str, ...]
    stdin: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "argv": list(self.argv), **({"stdin": self.stdin} if self.stdin is not None else {})}


def nonce_of(run_id: str) -> str:
    """The run's nonce: 10 hex digits that every seed word built here carries, so that two runs never share a seed and an output that repeats one is known to repeat this run's input."""
    return hashlib.sha256(("deep-qa-fuzz:" + run_id).encode("ascii", "replace")).hexdigest()[:10]


def _kind_of(value: object) -> str:
    """The type a flag's value text names (`int`, `float`, `duration`, `path`, `bool`, `string`)."""
    text = value.lower() if isinstance(value, str) else ""
    if re.search(r"\b(?:u?int\d*|integer|number|count|num|port|n)\b", text):
        return "int"
    if re.search(r"\bfloat\d*|\bratio\b", text):
        return "float"
    if "duration" in text:
        return "duration"
    if re.search(r"\b(?:file|path|dir|directory|folder)\b", text):
        return "path"
    if "bool" in text:
        return "bool"
    return "string"


def placeholder(kind: str, nonce: str) -> str:
    """A typed value for a flag: valid for its type, and carrying the nonce when it is text."""
    return {"int": "1", "float": "1.5", "duration": "1s", "bool": "true", "path": "/scratch/qa-" + nonce}.get(kind, "qa-" + nonce)


def boundary_values(nonce: str) -> List[Tuple[str, str]]:
    """`[(label, value)]`: the boundary values every typed flag and argument is tried with. Each is built here from fragments (nothing is stored whole): the empty string, `0`, `-1`, 2^31, 2^63, a string
    of `LONG_LENGTH` characters and a path that climbs out of its folder."""
    long_text = "A" * LONG_LENGTH                                               # joined here: a long run of one letter
    climb = "/".join(["..", "..", "qa-" + nonce])                              # joined here: a relative path with `..` parts and the nonce
    return [("empty", ""), ("zero", "0"), ("minus-one", "-1"), ("2^31", str(2 ** 31)), ("2^63", str(2 ** 63)), ("long", long_text), ("dotdot", climb)]


def stdin_blob(nonce: str) -> str:
    """One standard-input blob: several lines (an empty one, a very long one, one with tabs and spaces, the nonce) so that a program that reads a line, a record or a JSON document meets something odd."""
    parts = ["qa-" + nonce, "", "x" * 300, "\t \t", "{" + '"a"' + ": [" + "1," * 20 + "]}", "-1", "0"]                  # joined here, line by line
    return "\n".join(parts) + "\n"


def _seed(kind: str, argv: Sequence[str], stdin: Optional[str] = None) -> Seed:
    words = tuple(argv)
    return Seed("s" + importkit.sha16(kind, "\x00".join(words), stdin if stdin is not None else "-")[:10], kind, words, stdin)


def seeds(tree: Mapping[str, Any], *, nonce: str = "0") -> List[Seed]:
    """The seeds of a command tree (`cli_discover.py tree`'s `tree.json`): in the order of their priority, at most `MAX_SEEDS` of them and `MAX_SEED_BYTES` bytes in all.

    For each command (a node whose path is plain words): the bare command (`missing-required` when the command has a required argument); each flag alone with a typed placeholder (a
    flag with no value alone); two flags that the help says exclude each other, both given; then the boundary values of every flag that takes a value and of every positional argument (the others of that command get a plain word). One `stdin` seed on the root command. Flag names are
    checked against `cli_discover.FLAG_RE` again (a name that is not plain is never an argv word); a seed that would not be a valid run (more than 64 words, a word over 1024 characters) is left out."""
    nodes = [n for n in (tree.get("nodes") if isinstance(tree, Mapping) else []) or [] if isinstance(n, Mapping)]
    plain: List[Tuple[List[str], Mapping[str, Any]]] = []
    for node in nodes:
        path = node.get("path")
        if isinstance(path, list) and len(path) <= cli_discover.MAX_DEPTH and all(isinstance(w, str) and cli_discover.WORD_RE.fullmatch(w) for w in path):
            plain.append((list(path), node))
    groups: Dict[str, List[Seed]] = {"bare": [], "missing-required": [], "flag": [], "exclusive": [], "stdin": [], "boundary": []}
    for path, node in plain:
        if any(isinstance(a, Mapping) and a.get("required") for a in node.get("args") or []):
            groups["missing-required"].append(_seed("missing-required", path))        # the bare command of a command with a required argument IS that argument missing
        else:
            groups["bare"].append(_seed("bare", path))
        flags: List[Tuple[str, str, str]] = []                                  # (name, type, the description)
        for flag in (node.get("flags") or [])[:MAX_FLAGS_PER_NODE]:
            names = [n for n in (flag.get("names") if isinstance(flag, Mapping) else None) or [] if isinstance(n, str) and cli_discover.FLAG_RE.fullmatch(n)]
            if not names:
                continue
            long_name = max(names, key=len)
            value = flag.get("value") if isinstance(flag.get("value"), str) and flag.get("value") else ""
            flags.append((long_name, _kind_of(value) if value else "", str(flag.get("desc") or "")))
        for name, kind, _desc in flags:
            groups["flag"].append(_seed("flag", path + ([name, placeholder(kind, nonce)] if kind else [name])))
        known = {name for name, _k, _d in flags}
        kinds = {name: kind for name, kind, _d in flags}
        pairs = set()
        for name, _kind, desc in flags:
            other = _EXCLUSIVE_RE.search(desc)
            if other and other.group(1) in known and other.group(1) != name:
                pairs.add(tuple(sorted((name, other.group(1)))))
        for first, second in sorted(pairs):
            both = path
            for name in (first, second):
                both = both + ([name, placeholder(kinds[name], nonce)] if kinds[name] else [name])
            groups["exclusive"].append(_seed("exclusive", both))
        for name, kind, _desc in flags:
            if kind and kind != "bool":
                for _label, value in boundary_values(nonce):
                    groups["boundary"].append(_seed("boundary", path + [name, value]))
        arguments = [a for a in node.get("args") or [] if isinstance(a, Mapping) and isinstance(a.get("name"), str)][:MAX_POSITIONALS] if path else []          # `if path`: the root's arguments are the command words of the tree (argparse's `COMMAND`), not values to fuzz
        for index in range(len(arguments)):                                     # the boundary values of every positional argument too (`greet ""`): the live Go fuzz found its crash only by luck without them
            for _label, value in boundary_values(nonce):
                groups["boundary"].append(_seed("boundary", path + [value if at == index else "qa-" + nonce for at in range(len(arguments))]))
        if not path:
            groups["stdin"].append(_seed("stdin", path, stdin_blob(nonce)))
    found: List[Seed] = []
    taken = set()
    size = 0
    for kind in ("bare", "missing-required", "flag", "exclusive", "stdin", "boundary"):
        for seed in groups[kind]:
            cost = sum(len(w) for w in seed.argv) + len(seed.stdin or "") + 16
            if (len(seed.argv) > MAX_WORDS or any(len(w) > cli_cmd.MAX_WORD or "\x00" in w for w in seed.argv) or seed.id in taken
                    or len(found) >= MAX_SEEDS or size + cost > MAX_SEED_BYTES):
                continue
            taken.add(seed.id)
            size += cost
            found.append(seed)
    return found


# ---------------------------------------------------------------- crash identity

def crash_id(input_sha: str, signal_text: str, first_frame: str) -> str:
    """The identity of a crash: the same input, the same signal text and the same first frame give the same id (`fz-` and 16 hex digits). Two reproductions are identical when their ids are equal."""
    for part in (input_sha, signal_text, first_frame):
        if not isinstance(part, str):
            raise ValueError("a crash is identified by three texts")
    return "fz-" + hashlib.sha256("\x00".join((input_sha, signal_text, first_frame)).encode("utf-8", "surrogatepass")).hexdigest()[:16]


# ---------------------------------------------------------------- the Go harness

def go_quote(data: bytes) -> str:
    """`data` as a Go interpreted string literal in which every byte is a `\\xNN` escape: nothing of it is syntax, whatever the bytes are."""
    return '"' + "".join("\\x%02x" % b for b in bytes(data)) + '"'


def go_corpus_text(blob: bytes) -> str:
    """A file of the Go fuzz corpus (`testdata/fuzz/FuzzRun/<name>`) for the byte blob `blob`."""
    return "go test fuzz v1\n[]byte(%s)\n" % go_quote(blob)


def go_unquote(literal: str) -> bytes:
    """The bytes of a Go interpreted string literal, with its quotes (the form `strconv.Quote` writes into a corpus file): `\\xNN`, `\\NNN`, `\\uNNNN`, `\\UNNNNNNNN` and the one-letter escapes. ValueError for anything else."""
    if len(literal) < 2 or literal[0] != '"' or literal[-1] != '"':
        raise ValueError("not a Go string literal")
    body, out, i = literal[1:-1], bytearray(), 0
    simple = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34, "'": 39}
    while i < len(body):
        char = body[i]
        if char != "\\":
            out += char.encode("utf-8", "surrogatepass")
            i += 1
            continue
        i += 1
        if i >= len(body):
            raise ValueError("a dangling escape")
        code = body[i]
        if code in simple:
            out.append(simple[code])
            i += 1
        elif code == "x" and re.fullmatch(r"[0-9a-fA-F]{2}", body[i + 1:i + 3] or "-"):
            out.append(int(body[i + 1:i + 3], 16))
            i += 3
        elif code in "01234567" and re.fullmatch(r"[0-7]{3}", body[i:i + 3] or "-"):
            value = int(body[i:i + 3], 8)
            if value > 255:
                raise ValueError("an octal escape over 255")
            out.append(value)
            i += 3
        elif code in "uU":
            width = 4 if code == "u" else 8
            digits = body[i + 1:i + 1 + width]
            if not re.fullmatch(r"[0-9a-fA-F]{%d}" % width, digits or "-"):
                raise ValueError("a bad unicode escape")
            out += chr(int(digits, 16)).encode("utf-8", "surrogatepass")
            i += 1 + width
        else:
            raise ValueError("an escape that Go does not have")
    return bytes(out)


def blob_words(blob: bytes) -> List[str]:
    """The words of a command line that a fuzz blob stands for: the blob split at NUL (no word of an argv holds one); the empty blob is no word."""
    return [] if not blob else [part.decode("utf-8", "replace") for part in blob.split(b"\x00")]


def argv_json(words: Sequence[str]) -> bytes:
    """The bytes that stand for a Python input: its argv as JSON (ASCII-escaped, so a NUL, an empty word and a lone surrogate all survive)."""
    return json.dumps(list(words), ensure_ascii=True).encode("ascii")


def words_blob(words: Sequence[str]) -> bytes:
    return b"\x00".join(w.encode("utf-8", "surrogatepass") for w in words)


def go_harness_text(package: str, entry: str) -> str:
    """The Go test file that is written into the COPY of the project: `FuzzRun` takes a blob, splits it at NUL and gives the words to the project's command. `package` is the package clause the package already has, `entry`
    is `cobra:NAME` (a `*cobra.Command` variable), `func:NAME` (`func(args []string)`), `func-int:NAME` (returns an int) or `func-err:NAME` (returns an error). ValueError for anything else: only a plain
    Go identifier ever reaches the file (the text is a template, never a value of the project or of the target)."""
    if not isinstance(package, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", package) is None:
        raise ValueError("a package name is a Go identifier")
    found = _ENTRY_RE.fullmatch(entry) if isinstance(entry, str) else None
    if found is None:
        raise ValueError("an entry is cobra:NAME, func:NAME, func-int:NAME or func-err:NAME with a Go identifier")
    kind, name = found.group(1), found.group(2)
    imports = ["strings", "testing"] + (["io"] if kind == "cobra" else [])
    call = {"cobra": "cmd := %s\n\tcmd.SetArgs(args)\n\tcmd.SetOut(io.Discard)\n\tcmd.SetErr(io.Discard)\n\t_ = cmd.Execute()" % name,
            "func": "%s(args)" % name, "func-int": "_ = %s(args)" % name, "func-err": "_ = %s(args)" % name}[kind]
    return ("// Generated by stack-deep-qa (deep-qa/cli-fuzz@1) into a COPY of the project: a fuzz target over the command line. It is not part of the project.\n"
            "package %s\n\nimport (\n%s\n)\n\n"
            "// FuzzRun splits the blob at NUL into the words of a command line and runs the command of the project with them.\n"
            "func FuzzRun(f *testing.F) {\n\tf.Fuzz(func(t *testing.T, blob []byte) {\n\t\tdeepQARun(deepQAWords(blob))\n\t})\n}\n\n"
            "func deepQAWords(blob []byte) []string {\n\tif len(blob) == 0 {\n\t\treturn nil\n\t}\n\treturn strings.Split(string(blob), \"\\x00\")\n}\n\n"
            "func deepQARun(args []string) {\n\t%s\n}\n") % (package, "\n".join('\t"%s"' % i for i in sorted(imports)), call)


@dataclass
class GoReport:
    finished: bool = False                 # the fuzz run reached its end: PASS with an execution count, or a failing input
    executions: Optional[int] = None
    signal: str = ""
    first_frame: str = "-"
    input_name: Optional[str] = None       # the file below testdata/fuzz/FuzzRun that holds the failing input
    seed_name: Optional[str] = None        # the seed corpus entry that failed (`FuzzRun/deepqa-seed-003`): the failure of a seed, found while the driver gathered its baseline, with no failing-input file
    seed_index: Optional[int] = None       # the index of that seed among the ones the harness wrote; None for a name that is not exactly one of ours (`deepqa-seed-%03d`, ASCII digits)
    minimized: bool = False                # the driver said it minimized the failing input (`fuzz: minimizing ...`): never assumed
    build_failed: bool = False
    problem: str = ""


def go_signal(line: str) -> str:
    """The signature of a `panic:` (or worker) line without the ` [recovered]` or ` [recovered, repanicked]` that Go appends when a panic passes through `testing`: the fuzz run and the replay of the
    same input say the same panic with and without it (recorded live, task 19: with it the replay "crashed differently" and no crash reproduced)."""
    return importkit.signature(_cut_recovered(line))


def _cut_recovered(line: str) -> str:
    """`line` without a trailing ` [recovered...]`, in linear time: the line is the target's own output, so no pattern is scanned over it from every position (a leading `\\s*` made 40,000 spaces take 2 s)."""
    text = line.rstrip()
    at = text.rfind("[recovered")
    if at > 0 and _GO_RECOVERED_TAIL_RE.fullmatch(text, at):
        return text[:at].rstrip()
    return line


def parse_go_output(text: str, exit_code: Optional[int]) -> GoReport:
    """What `go test -fuzz` said, read from its CLEANED output. A fuzz run is finished when it ended with `PASS` and an execution count (exit 0), or with a failing input (exit 1: `Failing input written to
    testdata/fuzz/FuzzRun/<name>`); an exit 1 that wrote none is a build failure or an error of the driver, never a clean run. The signal is the first `panic:` line, else the worker's `terminated
    unexpectedly` line (`importkit.signature` writes numbers and ids as N); the first frame is the first project file named after it (`path.go:LINE`, relative to the project, not the harness)."""
    report = GoReport()
    execs = [int(m.group(1)) for m in _GO_EXECS_RE.finditer(text)]
    report.executions = execs[-1] if execs else None
    failing = _GO_FAILING_RE.search(text)
    failing_names = sorted({m.group(2) for m in _GO_FAILING_RE.finditer(text)})
    if exit_code != 0 and len(failing_names) > 1:                      # the output of the target is mixed into this text: a second name is a forgery or a second failure, and neither is picked silently
        report.problem = "the output names more than one failing input (%s): not read" % ", ".join(plain_text(n, 40) for n in failing_names[:5])
        return report
    if exit_code == 0:
        if re.search(r"^PASS$", text, re.M) and report.executions is not None:
            report.finished = True
        else:
            report.problem = "the run ended with exit 0 but printed no PASS and no execution count"
        return report
    if failing is not None:
        report.input_name = failing.group(2)
        report.minimized = _GO_MINIMIZING_RE.search(text) is not None
        found = _GO_PANIC_RE.search(text) or _GO_TERMINATED_RE.search(text)
        report.signal = go_signal(found.group(1)) if found else "the fuzz target failed"
        start = found.end() if found else 0
        for frame in _GO_FRAME_RE.finditer(text, start):
            rel = frame.group(1)[len(PROJECT_DIR) + 1:]
            if rel.rsplit("/", 1)[-1] != GO_HARNESS_FILE and not rel.startswith("vendor/"):
                report.first_frame = "%s:%s" % (rel, frame.group(2))
                break
        report.finished = True
        return report
    seed_names = sorted({m.group(1) for m in _GO_SEED_RE.finditer(text)})
    if len(seed_names) > 1:
        report.problem = "the output names more than one failing seed corpus entry (%s): not read, the target's own output may be in it" % ", ".join(plain_text(n, 60) for n in seed_names[:5])
        return report
    if seed_names:
        seed = seed_names[0]
        report.seed_name = plain_text(seed, 80)
        ours = _GO_SEED_OURS_RE.fullmatch(seed)
        index = int(ours.group(1)) if ours else None
        report.seed_index = index if index is not None and seed == "%s/%s%03d" % (GO_FUZZ_NAME, GO_SEED_PREFIX, index) else None          # exactly the name the stage wrote
        found = _GO_PANIC_RE.search(text) or _GO_TERMINATED_RE.search(text)
        if found is None:
            report.problem = "a seed corpus entry failed (%s) and the output has no panic or worker line that can be read" % report.seed_name
            return report
        report.signal = go_signal(found.group(1))
        for frame in _GO_FRAME_RE.finditer(text, found.end()):
            rel = frame.group(1)[len(PROJECT_DIR) + 1:]
            if rel.rsplit("/", 1)[-1] != GO_HARNESS_FILE and not rel.startswith("vendor/"):
                report.first_frame = "%s:%s" % (rel, frame.group(2))
                break
        report.finished = True
        return report
    report.build_failed = bool(re.search(r"\[build failed\]|^# |cannot find package|no required module|inconsistent vendoring", text, re.M))
    line = next((l.strip() for l in text.splitlines() if l.strip() and "FAIL" in l), "") or next((l.strip() for l in text.splitlines() if l.strip()), "")
    report.problem = "the Go fuzz driver ended with exit %s and no failing input (%s)" % (exit_code, plain_text(importkit.signature(line), 100))
    return report


# ---------------------------------------------------------------- the Python harness

def python_harness_text(main_path: str) -> str:
    """The Python file that is written into the scratch folder (next to the COPY of the project, never into the project): a Hypothesis test over the `main(argv)` of the module at `main_path` (a path inside the
    project: letters, digits, `._-` and `/`, ending in `.py`). `SystemExit` (the answer of every argument parser to a bad command line, and of `--help`) and `argparse.ArgumentError` are allowed; every other exception is a
    crash: it is recorded in `crash.json` (type, message, innermost project frame, the argv) and re-raised so that Hypothesis shrinks it. `result.json` says that the run finished, how many examples it ran and whether it
    crashed; it is missing when the harness did not get to the end (an incomplete run). With `DEEPQA_FUZZ_REPLAY` set the harness runs the one argv of that file instead (a reproduction). ValueError for a path that is
    not plain; the path is written as a JSON string, never as code."""
    if (not isinstance(main_path, str) or len(main_path) > 200 or not main_path.endswith(".py") or _SAFE_PATH_RE.fullmatch(main_path) is None
            or any(part in (".", "..") for part in main_path.split("/"))):
        raise ValueError("the module of main() is a plain path inside the project that ends in .py")
    return _PY_HARNESS % {"main": json.dumps(main_path)}


_PY_HARNESS = '''\
"""Generated by stack-deep-qa (deep-qa/cli-fuzz@1): a Hypothesis test over main(argv) of the project under test. It is not part of the project."""
import argparse
import contextlib
import importlib.util
import inspect
import io
import json
import os
import sys
import time
import traceback

ROOT = os.environ.get("DEEPQA_FUZZ_ROOT", "/scratch")
PROJECT = os.path.join(ROOT, "project")
MAIN_PATH = %(main)s
BUDGET = float(os.environ.get("DEEPQA_FUZZ_SECONDS", "10"))
REPLAY = os.environ.get("DEEPQA_FUZZ_REPLAY")
START = time.monotonic()
COUNT = {"examples": 0, "failures": 0}


def _write(name, document):
    path = os.path.join(ROOT, name)
    with open(path + ".tmp", "w") as handle:
        json.dump(document, handle)
    os.replace(path + ".tmp", path)


def _load():
    sys.path.insert(0, PROJECT)
    spec = importlib.util.spec_from_file_location("deepqa_target", os.path.join(PROJECT, MAIN_PATH))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def _call(main, argv):
    """None when the command line was handled (any answer, an exit and an argparse usage error included), else the exception."""
    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            if len(inspect.signature(main).parameters) == 0:
                sys.argv = ["prog"] + list(argv)
                main()
            else:
                main(list(argv))
    except (SystemExit, argparse.ArgumentError):
        return None
    except BaseException as exc:
        return exc
    return None


def _record(argv, exc):
    frames = traceback.extract_tb(exc.__traceback__)
    mine = [f for f in frames if f.filename.startswith(PROJECT + os.sep) and os.sep + "site-packages" + os.sep not in f.filename]
    frame = (mine or frames or [None])[-1]
    if frame is None:
        where = "-"
    elif mine:
        where = "%%s:%%d:%%s" %% (os.path.relpath(frame.filename, PROJECT), frame.lineno, frame.name)
    else:
        where = "%%s:%%d:%%s" %% (os.path.basename(frame.filename), frame.lineno, frame.name)
    _write("crash.json", {"argv": list(argv), "type": type(exc).__name__, "message": str(exc)[:300], "frame": where, "failures": COUNT["failures"]})


def _fuzz(main):
    from hypothesis import HealthCheck, example, given, settings, strategies as st

    def body(argv):
        if time.monotonic() - START > BUDGET:
            return
        COUNT["examples"] += 1
        error = _call(main, argv)
        if error is not None:
            COUNT["failures"] += 1
            _record(argv, error)
            raise error

    test = settings(max_examples=100000, deadline=None, database=None, derandomize=False, suppress_health_check=list(HealthCheck))(given(st.lists(st.text(), max_size=8))(body))
    try:
        with open(os.path.join(ROOT, "seeds.json")) as handle:
            for seed in json.load(handle)[:300]:
                if isinstance(seed, list) and all(isinstance(w, str) for w in seed):
                    test = example(seed)(test)
    except (OSError, ValueError):
        pass
    ended = None
    try:
        test()
    except BaseException as exc:
        ended = type(exc).__name__
    # A failure is recorded in crash.json when it happens, so it does not depend on how Hypothesis ends: `Flaky` (the early return of the budget made the final replay of a late shrink pass), a deadline
    # error or a health check may be what is raised, and the budget may simply run out. A recorded failure is a crash; a Hypothesis error with no recorded failure is a run that did not finish.
    if COUNT["failures"] > 0:
        _write("result.json", {"finished": True, "examples": COUNT["examples"], "crashed": True, "ended": ended})
    elif ended is not None:
        _write("result.json", {"finished": False, "examples": COUNT["examples"], "crashed": False, "error": "hypothesis stopped with " + ended})
    else:
        _write("result.json", {"finished": True, "examples": COUNT["examples"], "crashed": False})


def _replay(main):
    with open(REPLAY) as handle:
        argv = json.load(handle)["argv"]
    error = _call(main, argv)
    if error is not None:
        _record(argv, error)
    _write("result.json", {"finished": True, "replay": True, "examples": 1, "crashed": error is not None})


def run():
    try:
        main = _load()
    except BaseException as exc:
        _write("result.json", {"finished": False, "error": "the module of main() could not be loaded: " + type(exc).__name__})
        return 3
    (_replay if REPLAY else _fuzz)(main)
    return 0


if __name__ == "__main__":
    sys.exit(run())
'''


# ---------------------------------------------------------------- the result

def _mask(ctx: "cli_discover.Ctx", document: Dict[str, Any]) -> Dict[str, Any]:
    return importkit.mask_parsed(document, ctx.root)


def store_result(ctx: "cli_discover.Ctx", document: Dict[str, Any]) -> int:
    n, folder = cmdkit.out_dir(ctx.cli_dir / FUZZ_DIR / "results", True)
    return _write_result(ctx, n, folder, document)


def _write_result(ctx: "cli_discover.Ctx", n: int, folder: Path, document: Dict[str, Any]) -> int:
    document["n"] = n
    write_json_atomic(folder / "result.json", _mask(ctx, document))
    return n


def _clean_words(words: Sequence[str]) -> List[str]:
    return [termtext.clean(w, limit=200).text for w in list(words)[:16]]


def crash_document(ctx: "cli_discover.Ctx", blob: bytes, signal: str, frame: str, *, excerpt: str, minimized: bool, argv: Sequence[str], passed: int, attempts: int, ident: str) -> Dict[str, Any]:
    """The crash part of a result: the id, the signal, the first frame, a hash and a hex prefix of the input and its cleaned words, whether it was minimized, and how often it reproduced. Nothing here is raw."""
    return {"id": ident, "signal": plain_text(signal, 200), "first_frame": plain_text(frame, 200), "input_sha256": hashlib.sha256(blob).hexdigest(), "input_hex": blob[:CRASH_INPUT_HEX].hex(),
            "input_bytes": len(blob), "argv": _clean_words(argv), "minimized": minimized, "reproductions": {"passed": passed, "attempts": attempts},
            "excerpt": termtext.clean(excerpt, limit=4 * EXCERPT_CHARS).text[-EXCERPT_CHARS:]}


# ---------------------------------------------------------------- the checks before anything runs

def _mode_of(run_dir: Path) -> str:
    """The run's mode from `plan.json` (`quick`, `standard`, `deep`); `unknown` when there is no readable plan (then fuzzing is refused: it is never allowed by default)."""
    try:
        return str(state.load_plan(run_dir).get("mode"))
    except (ValueError, OSError):
        return "unknown"


def need_deep(run_dir: Path) -> None:
    mode = _mode_of(run_dir)
    if mode != "deep":
        raise Stop(4, "fuzzing is only for a run of mode deep (this run is %s): it sends a great many inputs; start a deep run" % plain_text(mode, 20))


def _plain_read(root: Path, rel: str, limit: int) -> Optional[bytes]:
    """The bytes of a regular file of the project (every folder and the file opened with O_NOFOLLOW), at most `limit`; None when it is missing, a link or not regular."""
    parts = rel.split("/")
    try:
        fd = cli_cmd._open_chain(os.fspath(root), parts[:-1])
    except OSError:
        return None
    try:
        handle = os.open(parts[-1], cli_cmd._FILE_OPEN, dir_fd=fd)
        try:
            return os.read(handle, limit) if stat.S_ISREG(os.fstat(handle).st_mode) else None
        finally:
            os.close(handle)
    except OSError:
        return None
    finally:
        os.close(fd)


def _listing(root: Path, rel: str) -> Optional[List[str]]:
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    try:
        fd = cli_cmd._open_chain(os.fspath(root), parts)
    except OSError:
        return None
    try:
        return sorted(os.listdir(fd))
    finally:
        os.close(fd)


def go_plan(root: Path, package: str, entry: Optional[str]) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """`({package dir, package name, entry}, None)` for the Go project, or `(None, why)` for the unsupported cases: no `go.mod`, a module that is not vendored (`vendor/modules.txt`: the runner has no
    network, so the fuzz run could not fetch it), a package with no Go file, no or several `*cobra.Command` variables and no `--entry`. Only files of the project are read, each opened without following a link."""
    rel_dir = "" if package in (".", "") else package
    if _plain_read(root, "go.mod", 1) is None:
        return None, "unsupported: the project has no go.mod at its root"
    if _plain_read(root, "vendor/modules.txt", 1) is None:
        return None, "unsupported: the module is not vendored (no vendor/modules.txt): run `go mod vendor` in the project and commit it, because the fuzz container has no network"
    names = [n for n in (_listing(root, rel_dir) or []) if n.endswith(".go") and not n.endswith("_test.go")]
    found_package, roots = None, []
    for name in names[:200]:
        data = _plain_read(root, (rel_dir + "/" if rel_dir else "") + name, 512 * 1024)
        text = (data or b"").decode("utf-8", "replace")
        match = _PACKAGE_RE.search(text)
        if match is not None and found_package is None:
            found_package = match.group(1)
        roots += _COBRA_ROOT_RE.findall(text)
    if found_package is None:
        return None, "unsupported: no Go file with a package clause in %s" % (plain_text(package, 60) or ".")
    if entry is None:
        if len(roots) != 1:
            return None, "unsupported: the harness needs the command object: %s (name it with --entry cobra:NAME or func:NAME)" % (
                "the package has no `var NAME = &cobra.Command{` root" if not roots else "the package has %d cobra command variables" % len(roots))
        entry = "cobra:" + roots[0]
    return {"dir": rel_dir, "package": found_package, "entry": entry}, None


def check_main(root: Path, value: Optional[str]) -> str:
    """The `--main` of a Python run: a plain path of the project that is a regular `.py` file. Stop 2 otherwise."""
    if value is None:
        raise Stop(2, "--lang python needs --main FILE: the project file that defines main(argv)")
    try:
        python_harness_text(value)
    except ValueError as exc:
        raise Stop(2, str(exc))
    if _plain_read(root, value, 1) is None:
        raise Stop(2, "--main is not a regular file of the project: %s" % plain_text(value, 80))
    return value


# ---------------------------------------------------------------- one container call

@dataclass
class Call:
    outcome: "cli_cmd.Outcome"
    report: Any = None


def _runner() -> Any:
    return RUNNER if RUNNER is not None else cli_cmd._runner()


def _setup_scratch(ctx: "cli_discover.Ctx", names: Sequence[str]) -> None:
    """The folders of the build in the scratch folder: 0700, handed by descriptor to the container user when this process is root."""
    owner = cli_cmd.scratch_owner()
    scratch = os.open(os.fspath(ctx.scratch), cli_cmd._DIR_OPEN)
    try:
        for name in names:
            os.mkdir(name, 0o700, dir_fd=scratch)
            sub = os.open(name, cli_cmd._DIR_OPEN, dir_fd=scratch)
            try:
                os.fchmod(sub, 0o700)
                cli_cmd.hand_fd(sub, owner)
            finally:
                os.close(sub)
    finally:
        os.close(scratch)


def _write_project_file(ctx: "cli_discover.Ctx", rel: str, data: bytes, mode: int = 0o600) -> None:
    """A new file at `scratch/<rel>` (a folder that does not exist is made 0700 and handed to the container user, one that does is left as it is; never over a link, never over an existing file)."""
    owner = cli_cmd.scratch_owner()
    parts = rel.split("/")
    fd = os.open(os.fspath(ctx.scratch), cli_cmd._DIR_OPEN)
    try:
        for part in parts[:-1]:
            made = True
            try:
                os.mkdir(part, 0o700, dir_fd=fd)
            except FileExistsError:
                made = False
            nxt = os.open(part, cli_cmd._DIR_OPEN, dir_fd=fd)
            os.close(fd)
            fd = nxt
            if made:
                os.fchmod(fd, 0o700)
                cli_cmd.hand_fd(fd, owner)
        cli_cmd._write_new(fd, parts[-1], data, mode, owner)
    finally:
        os.close(fd)


class GoStage:
    """What a Go call puts in the scratch folder: the project copy, the harness in the package folder, the seeds as corpus files, the folders of the build."""

    def __init__(self, plan: Mapping[str, str], blobs: Sequence[bytes], replay: Optional[bytes] = None) -> None:
        self.plan, self.blobs, self.replay = plan, list(blobs), replay
        self.stats: Dict[str, int] = {}

    def __call__(self, ctx: "cli_discover.Ctx") -> None:
        self.stats.update(cli_cmd.copy_project(ctx.root, ctx.scratch / cli_cmd.PROJECT_COPY).as_dict())
        _setup_scratch(ctx, ("gocache", "gotmp", "gopath"))
        base = cli_cmd.PROJECT_COPY + "/" + (self.plan["dir"] + "/" if self.plan["dir"] else "")
        _write_project_file(ctx, base + GO_HARNESS_FILE, go_harness_text(self.plan["package"], self.plan["entry"]).encode("utf-8"))
        if self.replay is not None:
            _write_project_file(ctx, base + GO_CORPUS + "/crash-0", go_corpus_text(self.replay).encode("utf-8"))
            return
        for number, blob in enumerate(self.blobs):
            try:
                _write_project_file(ctx, base + GO_CORPUS + "/" + GO_SEED_PREFIX + "%03d" % number, go_corpus_text(blob).encode("utf-8"))
            except FileExistsError:                                  # the index is the name: a seed that was not written would make `deepqa-seed-NNN` name another one
                raise cli_cmd.StageError("a corpus file of the harness is already there: %s%03d" % (GO_SEED_PREFIX, number)) from None


def go_command(ctx: "cli_discover.Ctx", plan: Mapping[str, str], *, budget: int, minimize: int, replay: bool) -> List[str]:
    """The runner's `docker run` of the Go driver: `go test -mod=vendor` in the project copy, the caches in the scratch folder, no network. A replay runs the one stored input as a test (no `-fuzz`)."""
    package = "./" + plan["dir"] if plan["dir"] else "."
    words = ["go", "test", "-mod=vendor", "-count=1"]
    words += (["-run=%s/crash-0" % GO_FUZZ_NAME, "-timeout=%ds" % int(REPLAY_TIMEOUT - 60)] if replay else
              ["-run=^$", "-fuzz=%s" % GO_FUZZ_NAME, "-fuzztime=%ds" % budget, "-fuzzminimizetime=%ds" % minimize, "-timeout=%ds" % (budget + minimize + GO_TIMEOUT_MARGIN)])      # `go test` stops a run at 10 minutes unless told otherwise: the budget must not be cut by that default
    words.append(package)
    env = {"GOFLAGS": "-mod=vendor", "GOCACHE": SCRATCH_DIR + "/gocache", "GOTMPDIR": SCRATCH_DIR + "/gotmp", "GOPATH": SCRATCH_DIR + "/gopath", "GOTOOLCHAIN": "local", "CGO_ENABLED": "0", "GOFUZZCACHE": SCRATCH_DIR + "/gocache/fuzz"}
    return cli_cmd.runner_command(ctx, words, env=env, workdir=PROJECT_DIR)


class PythonStage:
    def __init__(self, main_path: str, argvs: Sequence[Sequence[str]], replay: Optional[Sequence[str]] = None) -> None:
        self.main_path, self.argvs, self.replay = main_path, [list(a) for a in argvs], replay
        self.stats: Dict[str, int] = {}

    def __call__(self, ctx: "cli_discover.Ctx") -> None:
        self.stats.update(cli_cmd.copy_project(ctx.root, ctx.scratch / cli_cmd.PROJECT_COPY).as_dict())
        _write_project_file(ctx, PY_HARNESS_FILE, python_harness_text(self.main_path).encode("utf-8"))
        if self.replay is not None:
            _write_project_file(ctx, "replay.json", json.dumps({"argv": list(self.replay)}).encode("utf-8"))
        else:
            _write_project_file(ctx, "seeds.json", json.dumps(self.argvs).encode("utf-8"))


def python_command(ctx: "cli_discover.Ctx", *, budget: int, replay: bool) -> List[str]:
    mounts = cli_cmd.bats_mounts(ctx, ["hypothesis"])
    env = {"PYTHONPATH": PY_SITE, "PYTHONDONTWRITEBYTECODE": "1", "DEEPQA_FUZZ_SECONDS": str(budget)}
    if replay:
        env["DEEPQA_FUZZ_REPLAY"] = SCRATCH_DIR + "/replay.json"
    return cli_cmd.runner_command(ctx, ["python3", SCRATCH_DIR + "/" + PY_HARNESS_FILE], tool_mounts=mounts, env=env, workdir=PROJECT_DIR)


def _read_scratch_json(ctx: "cli_discover.Ctx", name: str) -> Optional[Dict[str, Any]]:
    try:
        document = importkit.read_json(ctx.scratch / name, base=ctx.run_dir)
    except importkit.Skip:
        return None
    return document if isinstance(document, dict) else None


def go_harvest(plan: Mapping[str, str]) -> Any:
    """`harvest` of a Go call: the bytes of the failing input file the driver wrote (when it named one), read after the container was confirmed gone."""
    def harvest(ctx: "cli_discover.Ctx") -> Dict[str, Any]:
        base = ctx.scratch / cli_cmd.PROJECT_COPY / (plan["dir"] if plan["dir"] else "") / GO_CORPUS
        found: Dict[str, bytes] = {}
        for name in (os.listdir(str(base)) if base.is_dir() and not base.is_symlink() else [])[:2000]:
            if name.startswith(GO_SEED_PREFIX) or name == "crash-0" or re.fullmatch(r"[A-Za-z0-9._-]{1,80}", name) is None:
                continue
            try:
                found[name] = importkit.read_plain(base / name, 256 * 1024, base=ctx.run_dir)
            except importkit.Skip:
                continue
        return {"inputs": found}
    return harvest


def python_harvest(ctx: "cli_discover.Ctx") -> Dict[str, Any]:
    return {"result": _read_scratch_json(ctx, "result.json"), "crash": _read_scratch_json(ctx, "crash.json")}


# ---------------------------------------------------------------- the run

@dataclass
class Verdict:
    """What one fuzz run (or one replay) came to, before it is made a result document."""
    status: str = "ok"                       # ok, incomplete, unsupported, refused, failed, not_cleaned
    why: str = ""
    finished: bool = False
    executions: Optional[int] = None
    blob: Optional[bytes] = None             # the input as bytes: the hash and the Go corpus; Go: the blob, Python: the argv as JSON (a list of words is not a NUL-joined blob: `[""]` and `["a\\x00b"]` do not survive that)
    argv: Optional[List[str]] = None         # the words of the input, exactly: what a replay runs and what is shown
    minimized: bool = False
    signal: str = ""
    frame: str = "-"
    excerpt: str = ""
    counts: Dict[str, int] = field(default_factory=dict)
    flaky: bool = False


def _output_text(outcome: "cli_cmd.Outcome") -> Tuple[str, Dict[str, int]]:
    cleaned_out, cleaned_err = termtext.clean(outcome.out, limit=cli_cmd.OUT_LIMIT * 8), termtext.clean(outcome.err, limit=cli_cmd.OUT_LIMIT * 8)
    return cleaned_out.text + "\n" + cleaned_err.text, cli_cmd.merge_counts(cleaned_out.counts, cleaned_err.counts)


def judge_go(outcome: "cli_cmd.Outcome", seeds: Sequence[bytes] = ()) -> Verdict:
    """A Go call as a verdict. Only a call that finished and was cleaned up is read; the output goes through `termtext.clean` first."""
    verdict = Verdict()
    if outcome.status not in ("ok",):
        verdict.status, verdict.why = ("incomplete" if outcome.status in ("timeout", "too_large") else outcome.status), outcome.why or outcome.status
        return verdict
    text, verdict.counts = _output_text(outcome)
    if not text.strip():
        verdict.status, verdict.why = "incomplete", "the driver printed nothing that can be read"
        return verdict
    report = parse_go_output(text, outcome.code)
    verdict.executions, verdict.signal, verdict.frame, verdict.excerpt = report.executions, report.signal, report.first_frame, text[-4 * EXCERPT_CHARS:]
    if not report.finished:
        verdict.status, verdict.why = "incomplete", report.problem or "the run did not finish"
        return verdict
    verdict.finished = True
    harvested = outcome.harvested if isinstance(outcome.harvested, dict) else {}
    if report.seed_name is not None:                                  # a seed failed in the baseline: its blob is the one the harness wrote under that name, and nobody shrank it
        if report.seed_index is None or report.seed_index >= len(seeds):
            verdict.finished, verdict.status = False, "incomplete"
            verdict.why = "a seed corpus entry failed (%s) that is not one of the %d the harness wrote" % (report.seed_name, len(seeds))
            return verdict
        verdict.blob = bytes(seeds[report.seed_index])
        verdict.argv = blob_words(verdict.blob)
        verdict.minimized = False
        return verdict
    if report.input_name is not None:
        content = (harvested.get("inputs") or {}).get(report.input_name)
        parsed = _GO_BYTES_RE.search((content or b"").decode("utf-8", "replace"))
        try:
            verdict.blob = go_unquote(parsed.group(1)) if parsed else None
        except ValueError:
            verdict.blob = None
        verdict.argv = blob_words(verdict.blob) if verdict.blob is not None else None
        verdict.minimized = report.minimized
        if verdict.blob is None:
            verdict.finished, verdict.status, verdict.why = False, "incomplete", "the failing input file cannot be read"
    return verdict


def _recorded_failure(verdict: Verdict, crash: object) -> bool:
    """Fill the verdict from the harness's `crash.json`, the failure it recorded when it happened. False when there is none that can be read."""
    if not isinstance(crash, dict) or not isinstance(crash.get("argv"), list) or not all(isinstance(w, str) for w in crash["argv"]):
        return False
    verdict.argv = list(crash["argv"])
    verdict.blob = argv_json(verdict.argv)
    failures = crash.get("failures")
    verdict.minimized = isinstance(failures, int) and not isinstance(failures, bool) and failures >= 2     # Hypothesis re-runs the shrunk example at the end: one failure is an explicit seed that was never shrunk
    verdict.signal = importkit.signature(str(crash.get("type") or "exception"))
    verdict.frame = plain_text(str(crash.get("frame") or "-"), 200)
    verdict.excerpt = "%s: %s" % (crash.get("type"), crash.get("message")) + "\n" + verdict.excerpt
    return True


def judge_python(outcome: "cli_cmd.Outcome") -> Verdict:
    verdict = Verdict()
    if outcome.status not in ("ok", "timeout", "too_large"):
        verdict.status, verdict.why = outcome.status, outcome.why or outcome.status
        return verdict
    text, verdict.counts = _output_text(outcome)
    harvested = outcome.harvested if isinstance(outcome.harvested, dict) else {}
    result, crash = harvested.get("result"), harvested.get("crash")
    if outcome.status != "ok" or not isinstance(result, dict) or result.get("finished") is not True:
        # The harness did not get to the end: a timeout, an OOM kill, `os._exit`. A failure it recorded before it stopped is still a crash and is replayed; the run stays incomplete.
        verdict.status = "incomplete"
        verdict.why = outcome.why if outcome.status != "ok" else "the harness left no finished result (%s)" % plain_text(str((result or {}).get("error") or "no result.json"), 120)
        verdict.excerpt = text[-4 * EXCERPT_CHARS:]
        if _recorded_failure(verdict, crash):
            verdict.why += " (a failure was recorded before it stopped, and is replayed)"
        return verdict
    verdict.finished = True
    examples = result.get("examples")
    verdict.executions = examples if isinstance(examples, int) and not isinstance(examples, bool) else None
    verdict.excerpt = text[-4 * EXCERPT_CHARS:]
    if result.get("crashed") is True:
        if not _recorded_failure(verdict, crash):
            verdict.finished, verdict.status, verdict.why = False, "incomplete", "the harness said it crashed and left no readable crash.json"
            return verdict
    return verdict


@dataclass
class Plan:
    """Everything one `run` decided before it touched Docker: the language, the pieces its commands are made of."""
    lang: str
    go: Optional[Dict[str, str]] = None
    main_path: Optional[str] = None
    blobs: List[bytes] = field(default_factory=list)
    argvs: List[List[str]] = field(default_factory=list)


def load_seeds(run_dir: Path) -> List[Seed]:
    """The seeds of `runs/<run>/cli/fuzz/seeds.json`; an empty list when `corpus` was not run."""
    try:
        document = importkit.read_json(run_dir / SURFACE / FUZZ_DIR / "seeds.json", base=run_dir)
    except importkit.Skip:
        return []
    found: List[Seed] = []
    if isinstance(document, dict) and document.get("schema") == SEEDS_SCHEMA:
        for item in document.get("seeds") or []:
            if isinstance(item, dict) and isinstance(item.get("argv"), list) and all(isinstance(w, str) and "\x00" not in w for w in item["argv"]) and len(item["argv"]) <= MAX_WORDS:
                found.append(Seed(str(item.get("id", "")), str(item.get("kind", "")), tuple(item["argv"]), item.get("stdin") if isinstance(item.get("stdin"), str) else None))
    return found[:MAX_SEEDS]


def probe_image(ctx: "cli_discover.Ctx", lang: str) -> Optional[str]:
    """`go version` or `python3 --version` in the image of the target (`observe`): None when the image can run the fuzz driver, else the `unsupported:` line. A `binary` target runs in `debian-slim`, which has
    neither. A probe that did not finish is not "no toolchain": it says so."""
    if ctx.launch is not None and ctx.launch.binary is not None:
        return "unsupported: a binary target runs in the pinned debian-slim, which has no %s: fuzz a service target (the project's own image)" % ("Go toolchain" if lang == "go" else "Python 3.12")
    words = ["go", "version"] if lang == "go" else ["python3", "--version"]
    try:
        command = cli_cmd.runner_command(ctx, words)
    except (ValueError, target_run.Refused) as exc:
        ctx.refusals.append("the runner refused the command: %s" % plain_text(str(exc), 160))
        return "the runner refused the probe: %s" % plain_text(str(exc), 120)
    outcome = cli_cmd.call_built(ctx, command, cls="observe", timeout=60.0, limit=4096)
    if outcome.status == "not_run":
        return None
    if outcome.status == "failed" and outcome.code in (126, 127):                      # the program is not there; exit 123 is the engine or the image failing: not an answer
        return "unsupported: no %s in the image" % ("go" if lang == "go" else "python3")
    if outcome.status != "ok" or outcome.code != 0:
        return "the toolchain probe did not finish (%s: %s)" % (outcome.status, plain_text(outcome.why, 100))
    if lang == "python":
        said = termtext.clean(outcome.out or b"", limit=4096).text + termtext.clean(outcome.err or b"", limit=4096).text
        if re.search(r"Python\s+%s\." % re.escape(PY_VERSION), said) is None:
            return "unsupported: the pinned Hypothesis wheels are built for Python %s and the image has %s" % (PY_VERSION, plain_text(said.strip() or "no version", 40))
    return None


def _fresh_call(ctx: "cli_discover.Ctx", plan: Plan, command: Sequence[str], stage: Any, harvest: Any, timeout: float) -> "cli_cmd.Outcome":
    return cli_cmd.call_built(ctx, command, cls="active-scan", timeout=timeout, stage=stage, harvest=harvest, limit=OUT_LIMIT)


def _judge(plan: Plan, outcome: "cli_cmd.Outcome") -> Verdict:
    return judge_go(outcome, plan.blobs) if plan.lang == "go" else judge_python(outcome)


def reproduce(ctx: "cli_discover.Ctx", plan: Plan, blob: bytes, argv: Sequence[str], ident: str, attempts: int) -> Tuple[int, List[str]]:
    """Run the failing input `attempts` times, each in a fresh container with a freshly staged copy: `(how many crashed with the same id, why not)`. A reproduction that did not finish counts as not reproduced."""
    passed, why = 0, []
    for _attempt in range(attempts):
        if plan.lang == "go":
            command = go_command(ctx, plan.go or {}, budget=0, minimize=0, replay=True)
            stage = GoStage(plan.go or {}, [], replay=blob)
            harvest = go_harvest(plan.go or {})
        else:
            command = python_command(ctx, budget=0, replay=True)
            stage = PythonStage(plan.main_path or "", [], replay=list(argv))
            harvest = python_harvest
        outcome = _fresh_call(ctx, plan, command, stage, harvest, REPLAY_TIMEOUT)
        if plan.lang == "go":                                       # a replay is a plain test: it fails on the crash, with the same output lines as the fuzz run
            verdict = judge_go_replay(outcome)
        else:
            verdict = judge_python(outcome)
        if verdict.status != "ok" or not verdict.finished or verdict.blob is None:
            why.append("a reproduction did not crash (%s)" % plain_text(verdict.why or verdict.status, 80))
            continue
        again = crash_id(hashlib.sha256(blob).hexdigest(), verdict.signal, verdict.frame)
        if again == ident:
            passed += 1
        else:
            why.append("a reproduction crashed differently (%s)" % plain_text(verdict.signal, 80))
    return passed, why


def judge_go_replay(outcome: "cli_cmd.Outcome") -> Verdict:
    """A Go replay (`go test -run=FuzzRun/crash-0`): a crash is a FAIL with a `panic:` or a terminated worker; the verdict carries the signal and the frame, and the input is the one that was replayed."""
    verdict = Verdict()
    if outcome.status != "ok":
        verdict.status, verdict.why = ("incomplete" if outcome.status in ("timeout", "too_large") else outcome.status), outcome.why or outcome.status
        return verdict
    text, verdict.counts = _output_text(outcome)
    if not text.strip():
        verdict.status, verdict.why = "incomplete", "the replay printed nothing that can be read"
        return verdict
    verdict.finished = True
    if outcome.code == 0:
        verdict.why = "the replay passed"
        return verdict
    found = _GO_PANIC_RE.search(text) or _GO_TERMINATED_RE.search(text)
    verdict.signal = go_signal(found.group(1)) if found else "the fuzz target failed"
    for frame in _GO_FRAME_RE.finditer(text, found.end() if found else 0):
        rel = frame.group(1)[len(PROJECT_DIR) + 1:]
        if rel.rsplit("/", 1)[-1] != GO_HARNESS_FILE and not rel.startswith("vendor/"):
            verdict.frame = "%s:%s" % (rel, frame.group(2))
            break
    verdict.blob = b"-"                                              # the replayed input itself: only its presence matters here (the id is built from the original blob's hash)
    return verdict


def fuzz_once(ctx: "cli_discover.Ctx", plan: Plan, *, budget: int, minimize: int) -> Tuple[Verdict, "cli_cmd.Outcome", Dict[str, int]]:
    """The fuzz call itself: the guard command at `active-scan`, the container, the stage, the harvest, the verdict."""
    if plan.lang == "go":
        command = go_command(ctx, plan.go or {}, budget=budget, minimize=minimize, replay=False)
        stage = GoStage(plan.go or {}, plan.blobs)
        harvest = go_harvest(plan.go or {})
    else:
        command = python_command(ctx, budget=budget, replay=False)
        stage = PythonStage(plan.main_path or "", plan.argvs)
        harvest = python_harvest
    outcome = _fresh_call(ctx, plan, command, stage, harvest, float(budget) + BUILD_SLACK)
    return (_judge(plan, outcome) if outcome.status != "not_run" else Verdict(status="not_run", why=outcome.why)), outcome, stage.stats


def make_result(ctx: "cli_discover.Ctx", plan: Plan, verdict: Verdict, *, budget: int, seconds: float, notes: Sequence[str], stats: Mapping[str, int],
                crash: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    complete = verdict.status == "ok" and verdict.finished
    return {"schema": RESULT_SCHEMA, "target": ctx.target, "lang": plan.lang, "status": verdict.status, "why": plain_text(verdict.why, 240), "budget": budget, "seconds": round(seconds, 1),
            "finished": complete, "executions": verdict.executions, "crash": crash, "seeds": len(plan.blobs) if plan.lang == "go" else len(plan.argvs), "copy": dict(stats),
            "counts": {k: v for k, v in verdict.counts.items() if v}, "notes": list(notes)[:20], "complete": complete}


def quarantine_raw(ctx: "cli_discover.Ctx", n: int, outcome: "cli_cmd.Outcome") -> None:
    if outcome.raw:
        try:
            termtext.quarantine(ctx.cli_dir / "quarantine", "fuzz-%d.raw" % n, outcome.raw[:termtext.RAW_LIMIT])
        except (OSError, ValueError):
            pass


def cmd_corpus(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    try:
        tree = cli_discover.read_tree(run_dir)
    except ValueError as exc:
        raise Stop(5, plain_text(str(exc), 200))
    if tree is None:
        raise Stop(4, "the run has no tree.json: run cli_discover.py tree first")
    found = seeds(tree, nonce=nonce_of(args.run))
    out = run_dir / SURFACE / FUZZ_DIR / "seeds.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    document = {"schema": SEEDS_SCHEMA, "nonce": nonce_of(args.run), "seeds": [s.as_dict() for s in found], "caps": {"seeds": MAX_SEEDS, "bytes": MAX_SEED_BYTES}}
    write_json_atomic(out, document)
    by_kind: Dict[str, int] = {}
    for seed in found:
        by_kind[seed.kind] = by_kind.get(seed.kind, 0) + 1
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(out), "seeds": len(found), "by_kind": by_kind}) + "\n")
    return 0


def _budget(args: argparse.Namespace) -> int:
    if not isinstance(args.budget, int) or not MIN_BUDGET <= args.budget <= MAX_BUDGET:
        raise Stop(2, "--budget is %d to %d seconds" % (MIN_BUDGET, MAX_BUDGET))
    if not 1 <= args.minimize <= MAX_MINIMIZE:
        raise Stop(2, "--minimize is 1 to %d seconds" % MAX_MINIMIZE)
    return args.budget


def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    need_deep(run_dir)                                                           # before anything else: a run that is not deep does not even read the project
    budget = _budget(args)
    if args.entry is not None and _ENTRY_RE.fullmatch(args.entry) is None:
        raise Stop(2, "--entry is cobra:NAME, func:NAME, func-int:NAME or func-err:NAME")
    package = args.package or "."
    if package != "." and (_SAFE_PATH_RE.fullmatch(package) is None or any(p in (".", "..") for p in package.split("/"))):
        raise Stop(2, "--package is a plain folder of the project (letters, digits, `._-` and `/`)")
    main_path = check_main(root, args.main) if args.lang == "python" else None
    notes: List[str] = []
    plan = Plan(args.lang, main_path=main_path)
    unsupported: Optional[str] = None
    if args.lang == "go":
        plan.go, unsupported = go_plan(root, package, args.entry)
    seeds_found = load_seeds(run_dir)
    if not seeds_found:
        notes.append("no seeds.json: the run starts from the harness's own inputs (cli_fuzz.py corpus builds the seeds)")
    if args.lang == "go":
        plan.blobs = [words_blob(s.argv) for s in seeds_found if s.stdin is None][:MAX_SEEDS]
    else:
        plan.argvs = [list(s.argv) for s in seeds_found if s.stdin is None][:MAX_SEEDS]
    ctx = cli_cmd._context(args, root, environ, role=ROLE, sandbox_network=False)        # always `--network none`, whatever the target's `network` field says
    began = time.monotonic()
    verdict, outcome, stats = Verdict(status="unsupported", why=unsupported or ""), cli_cmd.Outcome("not_run"), {}
    crash: Optional[Dict[str, Any]] = None
    try:
        if unsupported is None:
            unsupported = probe_image(ctx, args.lang)
            verdict = Verdict(status="unsupported" if unsupported and unsupported.startswith("unsupported:") else "incomplete", why=unsupported or "")
        if unsupported is None or ctx.dry:
            verdict, outcome, stats = fuzz_once(ctx, plan, budget=budget, minimize=args.minimize)
            if verdict.blob is not None and verdict.status in ("ok", "incomplete"):          # an incomplete run that recorded a failure before it stopped is replayed too
                ident = crash_id(hashlib.sha256(verdict.blob).hexdigest(), verdict.signal, verdict.frame)
                passed, why = reproduce(ctx, plan, verdict.blob, verdict.argv or [], ident, 2)
                notes += why
                crash = crash_document(ctx, verdict.blob, verdict.signal, verdict.frame, excerpt=verdict.excerpt, minimized=verdict.minimized, argv=verdict.argv or [], passed=passed, attempts=2, ident=ident)
                if passed < 2:                                                         # Go and Hypothesis stop at the first failure: a crash that does not reproduce means the budget was not spent
                    verdict.status, verdict.finished = "incomplete", False
                    verdict.why = ("%s; " % verdict.why if verdict.why else "") + "a crash reproduced %d of 2 times: the run stopped at it and the budget was not spent" % passed
    finally:
        if not ctx.dry:
            left = cli_discover.settle(ctx)
            if left is not None:
                warn("the target's container or scratch folder may be left behind: %s (cli_cmd.py down removes the run's containers by label)" % left)
    if ctx.dry:
        for text in ctx.refusals + ([unsupported] if unsupported else []):
            warn(text)
        return 4 if ctx.refusals or unsupported else 0
    document = make_result(ctx, plan, verdict, budget=budget, seconds=time.monotonic() - began, notes=notes, stats=stats, crash=crash)
    n = store_result(ctx, document)
    quarantine_raw(ctx, n, outcome)
    complete = document["complete"]
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "ran" if complete else "failed", "exit": 0 if complete else 4, "results": 1 if crash else 0,
                                         "seconds": round(time.monotonic() - began, 1), **({} if complete else {"error": plain_text(document["why"], 120) or "the run did not finish"})}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(ctx.cli_dir / FUZZ_DIR / "results" / str(n) / "result.json"), "status": document["status"], "finished": complete,
                                 "executions": document["executions"], "crash": crash["id"] if crash else None, "reproductions": crash["reproductions"] if crash else None}) + "\n")
    if not complete:
        warn("the fuzz run is incomplete (%s): it is never read as a clean run" % plain_text(document["why"], 160))
        return 4
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli_fuzz.py", allow_abbrev=False, description="Fuzz the CLI under test in deep mode: seeds from the command tree, a Go or Python harness in the runner.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("corpus", help="build the seeds from the command tree into runs/<run>/cli/fuzz/seeds.json", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_corpus)
    p = sub.add_parser("run", help="fuzz the CLI for a time budget (deep mode only)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", metavar="cli:NAME", help="the cli target of the confirmed scope (default: the only one)")
    p.add_argument("--lang", required=True, choices=LANGS, help="go (a fuzz target over the vendored module) or python (a Hypothesis test over main(argv))")
    p.add_argument("--budget", required=True, type=int, metavar="SECONDS", help="seconds of fuzzing (%d to %d)" % (MIN_BUDGET, MAX_BUDGET))
    p.add_argument("--minimize", type=int, default=DEFAULT_MINIMIZE, metavar="SECONDS", help="seconds the Go fuzzer may spend minimizing a failing input (default %d)" % DEFAULT_MINIMIZE)
    p.add_argument("--package", metavar="DIR", help="Go: the package folder that holds the command (default: the project root)")
    p.add_argument("--entry", metavar="KIND:NAME", help="Go: cobra:NAME, func:NAME, func-int:NAME or func-err:NAME (default: the one cobra root command of the package)")
    p.add_argument("--main", metavar="FILE", help="Python: the project file that defines main(argv)")
    p.add_argument("--flow", help="the flow whose approval a production action needs")
    p.add_argument("--dry-run", action="store_true", help="print the guard commands (one JSON list per line) and run nothing")
    p.set_defaults(func=cmd_run)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {target_run.Refused: 4, target_run.StartFailed: 4})


if __name__ == "__main__":
    sys.exit(main())
