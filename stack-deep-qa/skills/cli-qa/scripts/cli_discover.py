"""Command discovery of the CLI under test: every command and flag, from four sources, into `runs/<run>/cli/tree.json` and the app model.

The sources, in the order they are used (`references/discovery.md` has the table and the reasons):

1. **shipped artefacts**, read as text and never run: completion scripts (bash, zsh, fish), man pages (`*.1` to `*.8`) and the `Usage:` blocks of the docs (`static_artifacts`);
2. **the framework's own completion protocol**, through the runner: Cobra `__complete <path> ""`, argcomplete (`_ARGCOMPLETE=1` and `COMP_LINE`), urfave/cli v3 `--generate-shell-completion` and
   a clap registration check (`COMPLETE=bash`). Click, typer, argparse, commander and yargs have none: they are read from `--help` only. The table is `detect.CLI_DISCOVERY`; this
   module keeps no copy of it;
3. **`--help`** of every command, recursively (`<path> --help`; `-h` is never used alone, it is `--host` in many CLIs);
4. **the parser's source** (`flags`): the plugin's ast-grep rules (`assets/ast-grep-cli/`) read the flags that Python's argparse, Cobra and Commander declare, and `flag_drift` compares them with
   the flags the help shows. A parser without a rule is `unsupported`, and says so.

Everything the CLI prints is hostile text. It goes through `termtext.clean` before it is parsed, the parsed tree is masked with `importkit.mask_parsed` before it is written, and a command name
never becomes a path component unless it is a plain word (`WORD_RE`); the raw bytes go only to a mode 0600 file in `runs/<run>/cli/quarantine/`. Every read is bounded: 10 s and 256 KiB a call
(`CALL_SECONDS`, `CALL_BYTES`), depth 6, 300 nodes, `TREE_DEADLINE` seconds for the whole tree. A completion script is never executed. An answer that cannot be parsed, a probe that did not answer
and a cap that was reached make the discovery **incomplete** (`complete: false`, a note on the node); they never make the CLI empty.

Every process that runs target code is `qa_guard.py run --target cli:NAME --surface cli --class observe` around the runner's `docker run` (`target_run.argv`: read-only root, no capability,
no network, the project read-only, a non-root user, a scratch folder under `runs/<run>/cli/` as the only writable mount). The environment variables of a probe go through the runner's `env`
mapping, and a value it refuses (`provision._ENV_VALUE_RE`: letters, digits, plain spaces and `._/:@%+,=-`) is a probe that is not run, with the reason in the node's notes.

`tree --run R --target cli:NAME [--framework F] [--depth N] [--no-probe] [--dry-run]`, `flags --run R --source DIR`, `show --run R`.
Exit codes: 0 ok (the tree may be incomplete: read `complete` and the notes), 2 usage, 4 the root said nothing at all or the target cannot be started, 5 bad state or a damaged file.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import shlex
import stat
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import GUARD_CODES, GUARD_SLACK, guarded, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import detect  # noqa: E402
import execute  # noqa: E402
import importkit  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
import scanrun  # noqa: E402
import target_run  # noqa: E402
import termtext  # noqa: E402

SURFACE = "cli"
SCANNER = "cli-discover"
ROLE = "cli"                                  # the target's container is `qa-<run>-cli` (`target_run.name`)
TREE_SCHEMA = "deep-qa/cli-tree@1"
FLAGS_SCHEMA = "deep-qa/cli-flags@1"
HOWS = ("static", "probe", "help", "code")    # how a node was found, strongest source first; a node found twice keeps the first
MAX_DEPTH = 6
MAX_NODES = 300
CALL_SECONDS = 10.0
CALL_BYTES = 256 * 1024
TREE_DEADLINE = 1500.0                         # seconds for every call of one tree together
GIVE_UP_AFTER = 3                              # consecutive calls the guard or the engine refused: the target cannot be started, so the rest is not tried
MAX_ITEMS = 2000                               # items of one completion answer, commands or flags of one help text
MAX_FLAGS = 400                                # flags one node keeps
MAX_NAME = 64
MAX_TEXT = 200
MAX_ARTIFACTS = 100
MAX_ARTIFACT_BYTES = 256 * 1024
MAX_WALK = 20000                               # directory entries `static_artifacts` looks at
MAX_WALK_DEPTH = 6
MAX_HITS = 5000                                # ast-grep matches one rule's output may hold
MAX_AST_BYTES = 8 * 1024 ** 2
AST_TIMEOUT = 300.0
SCRATCH = "scratch"                            # runs/<run>/cli/scratch: the one folder a probe may write (mounted at /scratch)
ARGCOMPLETE_OUT = "argcomplete.out"
ARGCOMPLETE_IFS = "%"                          # the vertical tab is not a value the runner passes: one plain character that no command or flag name holds
COMP_PROG = "app"                              # argcomplete drops the first word of COMP_LINE (`_ARGCOMPLETE=1`): any plain word will do

WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,%d}" % (MAX_NAME - 1), re.ASCII)       # a command name that may become an argv word and a path part
FLAG_RE = re.compile(r"-{1,2}[A-Za-z0-9][A-Za-z0-9._-]{0,%d}" % (MAX_NAME - 1), re.ASCII)
_FLAG_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,%d}" % (MAX_NAME - 1), re.ASCII)
_POSITIONAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", re.ASCII)

# Cobra's `ShellCompDirective` bits (cobra/completions.go)
DIRECTIVES = {"Error": 1, "NoSpace": 2, "NoFileComp": 4, "FilterFileExt": 8, "FilterDirs": 16, "KeepOrder": 32}
DIRECTIVE_MAX = 63

PROBE_MODES = ("cobra-complete", "argcomplete", "urfave-completion", "clap-registration")                    # the modes that ask the program; `detect.CLI_DISCOVERY` says which framework has which
PROBE_FRAMEWORKS = {framework: mode for framework, mode in detect.CLI_DISCOVERY.items() if mode in PROBE_MODES}


PLAIN_WORDS = "letters, digits, `.`, `_`, `:` and `-`, at most 64 characters"
TAINTED_NOTE = "carried hidden or control characters and were not read (a repaired name could be another command)"


class ParseError(ValueError):
    """Output that is not what the protocol says it is: the probe is incomplete, never an empty answer."""


# ---------------------------------------------------------------- the data

@dataclass
class Completion:
    items: List[Tuple[str, str]]
    directive: int


@dataclass
class Flag:
    names: Tuple[str, ...]
    value: Optional[str] = None
    desc: str = ""


@dataclass
class Positional:
    name: str
    required: bool


@dataclass
class HelpNode:
    usage: str = ""
    commands: List[Tuple[str, str]] = field(default_factory=list)
    flags: List[Flag] = field(default_factory=list)
    positionals: List[Positional] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        """Nothing was recognised: a text that is not a help text is an unparsed answer, never a CLI with no commands."""
        return not (self.usage or self.commands or self.flags or self.positionals)


@dataclass
class Artifact:
    """A file the project ships that says something about the commands: read as text, never run."""
    kind: str                   # completion, man or doc
    path: str                   # relative to the project
    text: str                   # cleaned (`termtext.clean`), not masked: it is parsed and dropped, only the parsed tree is written
    truncated: bool = False
    shell: Optional[str] = None
    tainted: int = 0            # lines that carried hidden or control characters and were blanked, not repaired


@dataclass
class Drift:
    in_code_only: List[str]
    in_help_only: List[str]


# ---------------------------------------------------------------- cleaning

_TRUNCATED_RE = re.compile(r"<TRUNCATED \d+>$")


def clean(data: Any, limit: int = CALL_BYTES) -> Tuple[str, Dict[str, int]]:
    """`data` as safe text and what was removed from it: `(text, counts)`. `termtext.clean` takes the escape sequences and hidden characters out, which can *repair* a name (`<RLO>evil` would read
    as `evil`, and `evil --help` could be another command). So the text is cleaned twice, with and without visible tokens, and a line in which the two differ by more than a colour
    sequence (`<ESC>`) is blanked, not repaired: `counts["tainted_lines"]` says how many lines were not read."""
    shown = termtext.clean(data, limit=limit, tokens=False)
    marked = termtext.clean(data, limit=limit, tokens=True)
    counts = {k: v for k, v in shown.counts.items() if v}
    plain = shown.text.split("\n")
    other = _TRUNCATED_RE.sub("", marked.text).replace("<ESC>", "").split("\n")
    if len(plain) != len(other):                                   # a sequence that ran over a line end: nothing of this text is trusted
        tainted = [i for i, line in enumerate(plain) if line.strip()]
        plain = ["" for _ in plain]
    else:
        tainted = [i for i, (a, b) in enumerate(zip(plain, other)) if a != b]
        for i in tainted:
            plain[i] = ""
    if tainted:
        counts["tainted_lines"] = len(tainted)
    return "\n".join(plain), counts


def _clip(text: str, limit: int = MAX_TEXT) -> str:
    return re.sub(r"\s+", " ", text).strip()[:limit]


# ---------------------------------------------------------------- the completion protocols (pure parsers)

def directive_names(directive: int) -> List[str]:
    return [name for name, bit in DIRECTIVES.items() if directive & bit]


def parse_cobra_complete(out: str, err: str = "") -> Completion:
    """The stdout of `<program> __complete <path> <word>`: one `value<TAB>description` per line and a last line `:<n>`, the directive's bits. `err` (the `Completion ended with directive:` line
    and Cobra's debug lines) is ignored. ParseError for output with no directive line, a directive that is not a number up to 63, or more than `MAX_ITEMS` items."""
    del err
    lines = out.replace("\r\n", "\n").split("\n")
    while lines and lines[-1] == "":
        lines.pop()
    if not lines:
        raise ParseError("no output")
    found = re.fullmatch(r":(\d{1,3})", lines[-1].strip())
    if found is None or int(found.group(1)) > DIRECTIVE_MAX:
        raise ParseError("the last line is not a Cobra directive (`:<n>`)")
    items: List[Tuple[str, str]] = []
    for line in lines[:-1]:
        if not line.strip():
            continue
        value, _tab, desc = line.partition("\t")
        items.append((value.strip(), _clip(desc)))
        if len(items) > MAX_ITEMS:
            raise ParseError("more than %d completions" % MAX_ITEMS)
    return Completion(items, int(found.group(1)))


def parse_argcomplete(text: str, ifs: str = "\x0b") -> List[str]:
    """The candidates argcomplete wrote to `_ARGCOMPLETE_STDOUT_FILENAME`: its words joined by `_ARGCOMPLETE_IFS` (default: the vertical tab). ParseError for an IFS that is not one character
    or more than `MAX_ITEMS` words; empty output is an empty list (a position with no candidate), the caller decides what a missing file means."""
    if not isinstance(ifs, str) or len(ifs) != 1:
        raise ParseError("argcomplete's IFS is one character")
    words = [w.strip() for w in text.strip("\n").split(ifs)]
    words = [w for w in words if w]
    if len(words) > MAX_ITEMS:
        raise ParseError("more than %d completions" % MAX_ITEMS)
    return words


def parse_urfave_completion(text: str) -> List[Tuple[str, str]]:
    """The answer of `--generate-shell-completion` (urfave/cli v3): one candidate a line, `name` or `name:description` (the zsh and fish forms). UNVERIFIED which form the bash form prints
    (Task 19 records it): both are read."""
    items: List[Tuple[str, str]] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        name, _colon, desc = line.partition(":")
        items.append((name.strip(), _clip(desc)))
        if len(items) > MAX_ITEMS:
            raise ParseError("more than %d completions" % MAX_ITEMS)
    return items


_CLAP_FUNCTION_RE = re.compile(r"(?:function[ \t]+)?[A-Za-z_][A-Za-z0-9_.-]*[ \t]*\([ \t]*\)[ \t]*\{?[ \t]*|complete[ \t]+-")


def clap_opted_in(text: str) -> bool:
    """True when the answer of `COMPLETE=bash <program>` is a registration script (its first line that is not blank or a comment starts a shell function, or is a `complete` call), False when
    it is the program's ordinary output: the application did not opt in to clap's dynamic completion."""
    for line in text.replace("\r\n", "\n").split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        return _CLAP_FUNCTION_RE.match(stripped) is not None
    return False


# ---------------------------------------------------------------- the probes (pure builders)

def _check_path(path: Sequence[str]) -> List[str]:
    if isinstance(path, (str, bytes)):
        raise ValueError("a command path is a list of words")
    words = list(path)
    if len(words) > MAX_DEPTH or not all(isinstance(w, str) and WORD_RE.fullmatch(w) for w in words):
        raise ValueError("a command path is at most %d plain words (letters, digits, `.`, `_`, `:` and `-`, not starting with `-`)" % MAX_DEPTH)
    return words


def probe_argv(framework: str, path: Sequence[str], *, last: str = "", prog: str = COMP_PROG) -> Tuple[List[str], Dict[str, str]]:
    """`(words, env)`: the words that follow the program of the target and the environment variables of one completion probe for the command `path`.

    - `cobra`: `__complete <path...> <last>`; the empty last word is an argument (`""`: the commands below `path`; `-`: its flags);
    - `argcomplete`: no words, `_ARGCOMPLETE=1 _ARGCOMPLETE_STDOUT_FILENAME=/scratch/argcomplete.out COMP_LINE='<prog> <path...> <last>' COMP_POINT=<len> _ARGCOMPLETE_IFS=%`.
      `COMP_LINE` holds plain spaces (a trailing one for the empty word), which the runner's `env` takes; a value it would refuse (`env_problems`) is a probe that is not run, with the reason;
    - `urfave-cli` (v3): `<path...> [<last>] --generate-shell-completion`;
    - `clap`: no words and `COMPLETE=bash`, a registration check at the root only (`clap_opted_in`).
    ValueError for a framework that has no probe (`click`, `typer`, `argparse`, `commander` and `yargs` are read from `--help`), a path that is not plain words, and a `last` that is not a flag prefix."""
    words = _check_path(path)
    if last not in ("", "-"):
        raise ValueError("the word to complete is empty or a dash")
    if framework == "cobra":
        return ["__complete", *words, last], {}
    if framework == "argcomplete":
        if not WORD_RE.fullmatch(prog):
            raise ValueError("a program name for COMP_LINE is a plain word")
        line = " ".join([prog, *words, last])
        return [], {"_ARGCOMPLETE": "1", "_ARGCOMPLETE_STDOUT_FILENAME": "/%s/%s" % (target_run.SCRATCH_DIR.strip("/"), ARGCOMPLETE_OUT), "COMP_LINE": line,
                    "COMP_POINT": str(len(line)), "_ARGCOMPLETE_IFS": ARGCOMPLETE_IFS}
    if framework == "urfave-cli":
        return [*words, *([last] if last else []), "--generate-shell-completion"], {}
    if framework == "clap":
        if words:
            raise ValueError("clap's registration is checked at the root only")
        return [], {"COMPLETE": "bash"}
    raise ValueError("%s has no completion probe: it is read from --help" % plain_text(str(framework), 40))


def env_problems(env: Mapping[str, str]) -> List[str]:
    """Why the runner would refuse these environment variables (`provision._fixed_env_args`: an upper-case name, a plain value of at most 256 characters, no secret-like part), as text; empty when
    it takes them. The one rule is the runner's: `test_cli_discover` runs both on every probe."""
    problems: List[str] = []
    for key, value in env.items():
        if not isinstance(key, str) or provision._ENV_NAME_RE.fullmatch(key) is None or key in provision._PROTECTED_ENV:
            problems.append("the name %s is not one the runner passes" % plain_text(str(key), 40))
        elif provision._SECRET_NAME_PARTS & set(key.split("_")):
            problems.append("%s looks like a secret" % key)
        elif not isinstance(value, str) or provision._ENV_VALUE_RE.fullmatch(value) is None:
            problems.append("the value of %s has a character the runner does not pass (letters, digits, plain spaces and `._/:@%%+,=-` only)" % key)
    return problems


# ---------------------------------------------------------------- help text and man pages (pure parsers)

SECTION_KINDS = {"commands": "commands", "available commands": "commands", "subcommands": "commands", "additional commands": "commands",
                 "options": "flags", "flags": "flags", "global flags": "flags", "global options": "flags", "optional arguments": "flags",
                 "positional arguments": "args", "arguments": "args", "positionals": "args"}
_SECTION_RE = re.compile(r"([A-Za-z][A-Za-z -]{0,40}?):[ \t]*(.*)")
_GAP_RE = re.compile(r"\s{2,}|\t")
_FLAG_TOKEN_RE = re.compile(r"(-{1,2}[A-Za-z0-9][A-Za-z0-9._-]*)(?:=(.*))?")
_NO_FLAG_RE = re.compile(r"--\[no-\]([A-Za-z0-9][A-Za-z0-9._-]*)")
_VALUE_RE = re.compile(r"<[^>]{1,40}>|\[[^\]]{1,40}\]|[A-Z][A-Z0-9_]{0,30}|int|int8|int16|int32|int64|uint|uint8|uint16|uint32|uint64|float|float32|float64|string|strings|bool|duration"
                       r"|stringArray|stringSlice|stringToString|ints|ip|bytes|count|path|file|dir|num|number|n")
_BARE_PLACEHOLDER_RE = re.compile(r"([A-Z][A-Z0-9_]{1,30})(?:\.\.\.)?", re.ASCII)
_USAGE_TOKEN_RE = re.compile(r"<([^<>\s]{1,40})>|\[([^\[\]\s]{1,40})\]")
_IGNORED_USAGE = frozenset(("flags", "options", "command", "commands", "subcommand", "args", "arguments", "global-flags"))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _flag_of(text: str) -> Optional[Flag]:
    """One flag entry: `-p, --port int  description`, `--timeout=SECONDS`, `-p PORT, --port PORT`, `--[no-]color`, `-q`. None when the line is not one."""
    parts = _GAP_RE.split(text.strip(), 1)
    spec = parts[0]
    desc = _clip(parts[1]) if len(parts) > 1 else ""
    names: List[str] = []
    value: Optional[str] = None
    previous_flag = False
    for token in re.split(r"[,\s]+", spec):
        if not token:
            continue
        negatable = _NO_FLAG_RE.fullmatch(token)
        if negatable is not None:
            names += ["--" + negatable.group(1), "--no-" + negatable.group(1)]
            previous_flag = True
            continue
        found = _FLAG_TOKEN_RE.fullmatch(token)
        if found is not None and FLAG_RE.fullmatch(found.group(1)):
            names.append(found.group(1))
            if found.group(2):
                value = value or found.group(2)[:40]
            previous_flag = True
        elif previous_flag and value is None and _VALUE_RE.fullmatch(token):
            value = token
        else:
            previous_flag = False
    if not names:
        return None
    return Flag(tuple(dict.fromkeys(names)), value, desc)


def _command_of(text: str) -> List[Tuple[str, str]]:
    """The command(s) of one `Commands:` entry: `serve  Run it`, `build|b [options]  Build`, `get, g  Fetch`, and argparse's `{serve,config}`."""
    parts = _GAP_RE.split(text.strip(), 1)
    head = parts[0].split()
    if not head:
        return []
    first = head[0]
    desc = _clip(parts[1]) if len(parts) > 1 else ""
    if first.startswith("{") and first.endswith("}"):
        return [(name.strip(), "") for name in first[1:-1].split(",") if name.strip()]
    if first.startswith("-"):
        return []
    return [(first.rstrip(",").split("|")[0], desc)]


def _usage_positionals(usage: str) -> List[Positional]:
    found: List[Positional] = []
    for match in _USAGE_TOKEN_RE.finditer(usage):
        required = match.group(1) is not None
        raw = match.group(1) or match.group(2)
        if raw.startswith("-"):                             # `[-h]`, `[--shout]`: an option of the usage line, never an argument (recorded live, task 19: argparse's `greet [-h] [--shout] name` gave the arguments `h` and `shout`)
            continue
        name = raw.rstrip(".").strip("-")
        if name.lower() in _IGNORED_USAGE or _POSITIONAL_RE.fullmatch(name) is None:
            continue
        found.append(Positional(name, required))
    seen = {p.name for p in found}
    for word in usage.split()[1:]:                          # the first word is the program (`ACME serve NAME` has no argument `ACME`); a bare upper-case placeholder (`greet NAME`, `set KEY VALUE`, `docker run IMAGE`): Cobra's `Use` strings and many hand-written usages carry no brackets (recorded live, task 19)
        match = _BARE_PLACEHOLDER_RE.fullmatch(word)
        if match is None or match.group(1).lower() in _IGNORED_USAGE or match.group(1) in seen:
            continue
        seen.add(match.group(1))
        found.append(Positional(match.group(1), True))
        if len(found) >= MAX_ITEMS:                          # a hostile usage of thousands of upper-case words keeps no more than the cap
            break
    return found[:MAX_ITEMS]


def parse_help(text: str) -> HelpNode:
    """A `--help` text as `HelpNode(usage, commands, flags, positionals)`. The headers read are `Usage:`, `Commands:`, `Available Commands:`, `Subcommands:`, `Options:` and `Flags:` (and
    the headers of the frameworks that name the same things: `Global Flags:`, `positional arguments:`, `Arguments:`, ...); a flag entry is `-x, --long <type>`, `--long=TYPE`, `-x`, a command entry
    is its first word. Description lines that wrap are continuations, not entries. A text with none of these is `HelpNode.empty`: the caller treats it as unparsed. Never raises."""
    node = HelpNode()
    kind: Optional[str] = None
    entry_indent: Optional[int] = None
    usage_lines: List[str] = []
    in_usage = False
    bare_entry = False
    for raw in text.replace("\r\n", "\n").replace("\t", "        ").split("\n")[:20000]:
        line = raw.rstrip()
        if not line.strip():
            in_usage = False
            continue
        if _indent(line) == 0:
            header = _SECTION_RE.fullmatch(line)
            if header is not None:
                name = header.group(1).strip().lower()
                if name == "usage":
                    in_usage, kind, entry_indent = True, None, None
                    if header.group(2).strip():
                        usage_lines.append(header.group(2).strip())
                    continue
                if name in SECTION_KINDS:
                    kind, entry_indent, in_usage = SECTION_KINDS[name], None, False
                    rest = header.group(2).strip()
                    if rest and kind == "commands":
                        node.commands += _command_of(rest)
                    continue
                kind, in_usage = None, False                     # another section: its entries are not ours
                continue
            kind, in_usage = None, False                           # prose
            continue
        if in_usage:
            usage_lines.append(line.strip())
            continue
        if kind is None:
            continue
        if kind == "flags":
            if line.strip().startswith("-") and (entry_indent is None or _indent(line) <= entry_indent + 8):
                flag = _flag_of(line)
                if flag is not None and len(node.flags) < MAX_FLAGS:
                    node.flags.append(flag)
                    entry_indent = _indent(line) if entry_indent is None else min(entry_indent, _indent(line))
            continue
        if entry_indent is None:
            entry_indent = _indent(line)
        if _indent(line) > entry_indent:
            # a wrapped description, or argparse's commands under their `{a,b}` line; or, when the sub-parsers have a `metavar` (`COMMAND`), the commands themselves, listed one
            # step (2 columns, argparse's own increment) under the bare metavar line that is the previous entry (recorded live on argparse in Python 3.12, task 19)
            if kind == "args" and bare_entry and _indent(line) == entry_indent + 2:
                node.commands += _command_of(line)
            continue
        bare_entry = False
        if kind == "commands":
            node.commands += _command_of(line)
        else:                                                      # positionals: `<dir>  description`, `dir`, or argparse's `{serve,config}`
            made = _command_of(line)
            first = line.strip().split()[0]
            if first.startswith("{"):
                node.commands += made
            else:
                name = first.strip("<>[]").rstrip(".")
                if _POSITIONAL_RE.fullmatch(name):
                    node.positionals.append(Positional(name, not first.startswith("[")))
                    bare_entry = len(line.split()) == 1
    node.commands = node.commands[:MAX_ITEMS]
    node.usage = _clip(" ".join(usage_lines), 300)
    known = {p.name for p in node.positionals}
    node.positionals += [p for p in _usage_positionals(node.usage) if p.name not in known]
    return node


_ROFF_ESCAPES = (("\\fB", ""), ("\\fI", ""), ("\\fR", ""), ("\\fP", ""), ("\\fC", ""), ("\\f(CW", ""), ("\\&", ""), ("\\-", "-"), ("\\(em", "-"), ("\\(en", "-"), ("\\e", "\\"), ("\\ ", " "),
                 ("\\~", " "), ("\\|", ""), ("\\\\", "\\"))
_ROFF_FONT_RE = re.compile(r"\\f(?:\[[^\]]{0,10}\]|\([A-Za-z]{2}|[A-Za-z0-9])")
_MAN_REF_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)\(([1-8])\)")


def _roff(text: str) -> str:
    text = _ROFF_FONT_RE.sub("", text)
    for old, new in _ROFF_ESCAPES:
        text = text.replace(old, new)
    return text


def parse_man(text: str) -> HelpNode:
    """A man page (roff source of the `man` macros) as a `HelpNode`: the SYNOPSIS is the usage; the tags (`.TP`) of a COMMANDS or SUBCOMMANDS section are commands; the tags of OPTIONS or
    FLAGS are flags; the `SEE ALSO` references `<name>-<sub>(1)` of the page's own name (`.TH`) are commands too. Font escapes and `\\-` are resolved. A page in the BSD `mdoc` macros is not read
    (`HelpNode.empty`). Never raises."""
    node = HelpNode()
    if re.search(r"^\.(?:Dd|Nm|Sh)\b", text, re.M) and not re.search(r"^\.TH\b", text, re.M):
        return node
    section = ""
    tag_next = False
    synopsis: List[str] = []
    page = ""
    pending: Optional[str] = None
    lines = text.replace("\r\n", "\n").split("\n")[:20000]

    def take_tag(tag: str) -> None:
        tag = _roff(tag).strip()
        if section in ("COMMANDS", "SUBCOMMANDS"):
            for name, desc in _command_of(tag):
                node.commands.append((name, desc))
        elif section in ("OPTIONS", "FLAGS", "GLOBAL OPTIONS"):
            flag = _flag_of(tag)
            if flag is not None and len(node.flags) < MAX_FLAGS:
                node.flags.append(flag)

    for raw in lines:
        line = raw.rstrip()
        if line.startswith(".\\\"") or line.startswith("'\\\"") or line.startswith('.\\"'):
            continue
        if line.startswith("."):
            macro, _space, rest = line[1:].partition(" ")
            macro = macro.strip()
            if macro == "TH":
                page = _roff(rest.split()[0].strip('"')).lower() if rest.split() else ""
            elif macro in ("SH", "SS"):
                section = _roff(rest).strip().strip('"').upper()
                tag_next = False
            elif macro == "TP":
                tag_next = True
            elif macro in ("B", "I", "BR", "IR", "BI", "RB", "RI", "IB"):
                body = _roff(rest.replace('"', ""))
                if tag_next:
                    take_tag(body)
                    tag_next = False
                elif section == "SYNOPSIS":
                    synopsis.append(body)
                elif section == "SEE ALSO":
                    pending = (pending or "") + " " + body
            elif macro in ("IP",):
                take_tag(rest.split('"')[0])
                tag_next = False
            elif macro in ("PP", "P", "LP", "br", "sp", "RS", "RE", "fi", "nf"):
                tag_next = False
            continue
        if tag_next:
            take_tag(line)
            tag_next = False
        elif section == "SYNOPSIS":
            synopsis.append(_roff(line))
        elif section == "SEE ALSO":
            pending = (pending or "") + " " + _roff(line)
    if pending and page:
        for name, _sec in _MAN_REF_RE.findall(pending):
            lowered = name.lower()
            if lowered.startswith(page + "-") and WORD_RE.fullmatch(lowered[len(page) + 1:]):
                sub = lowered[len(page) + 1:]
                if sub not in {c for c, _d in node.commands}:
                    node.commands.append((sub, ""))
    node.usage = _clip(" ".join(synopsis), 300)
    node.commands = node.commands[:MAX_ITEMS]
    node.positionals = _usage_positionals(node.usage)
    return node


# ---------------------------------------------------------------- shipped completion scripts (pure parser, never run)

_BASH_FN_RE = re.compile(r"^_[A-Za-z0-9_.:-]+[ \t]*\(\)", re.M)
_LAST_COMMAND_RE = re.compile(r'^[ \t]*last_command="([A-Za-z0-9_.:-]+)"', re.M)
_CMD_ADD_RE = re.compile(r'^[ \t]*commands\+=\("([^"\s]{1,64})"\)', re.M)
_FLAG_ADD_RE = re.compile(r'^[ \t]*(?:two_word_flags|flags|local_nonpersistent_flags)\+=\("(-[^"\s=]{1,64})=?"\)', re.M)
_CLAP_CASE_RE = re.compile(r'^[ \t]*([A-Za-z0-9_.:-]+)\)[ \t]*\n[ \t]*opts="([^"\n]*)"', re.M)
_FISH_RE = re.compile(r"^complete[ \t]+(.*)$", re.M)


def parse_completion(text: str, shell: str = "bash") -> Dict[Tuple[str, ...], HelpNode]:
    """The commands and flags a shipped completion script lists, by command path; the script is text and nothing in it runs.

    - bash made by Cobra (the legacy generator): the functions `_<prog>_<sub>()` hold `last_command="<prog>_<sub>"`, `commands+=("name")` and `flags+=("--name")`;
    - bash made by clap_complete: `case "${cmd}" in <prog>__<sub>) opts="-h --help sub" ;;`;
    - fish: `complete -c <prog> -n "__fish_use_subcommand" -a name` and `-l long -s s`, the condition `__fish_seen_subcommand_from <sub>` naming the command.
    zsh and PowerShell scripts are not read (an empty result: the caller notes it). ParseError is never raised; a script of another shape gives an empty result."""
    found: Dict[Tuple[str, ...], HelpNode] = {}
    if shell == "bash":
        _parse_bash_cobra(text, found)
        if not found:
            _parse_bash_clap(text, found)
    elif shell == "fish":
        _parse_fish(text, found)
    return found


def _add_flag(node: HelpNode, name: str) -> None:
    if FLAG_RE.fullmatch(name) and all(name not in f.names for f in node.flags) and len(node.flags) < MAX_FLAGS:
        node.flags.append(Flag((name,)))


def _parse_bash_cobra(text: str, found: Dict[Tuple[str, ...], HelpNode]) -> None:
    starts = [m.start() for m in _BASH_FN_RE.finditer(text)] + [len(text)]
    functions: Dict[str, Tuple[List[str], List[str]]] = {}
    for begin, end in zip(starts, starts[1:]):
        body = text[begin:end]
        last = _LAST_COMMAND_RE.search(body)
        if last is None:
            continue
        commands = _CMD_ADD_RE.findall(body)
        flags = _FLAG_ADD_RE.findall(body)
        functions[last.group(1)] = (commands, flags)
    if not functions:
        return
    roots = [name for name in functions if "_" not in name]
    if not roots:
        roots = [min(functions, key=lambda n: (n.count("_"), n))]
    queue: Deque[Tuple[str, Tuple[str, ...]]] = deque((root, ()) for root in roots[:1])
    while queue and len(found) < MAX_NODES:
        key, path = queue.popleft()
        commands, flags = functions.get(key, ([], []))
        node = found.setdefault(path, HelpNode())
        for flag in flags:
            _add_flag(node, flag)
        for command in commands[:MAX_ITEMS]:
            if command not in {c for c, _d in node.commands}:
                node.commands.append((command, ""))
            child = key + "_" + command
            if child in functions and len(path) < MAX_DEPTH:
                queue.append((child, path + (command,)))
            else:
                found.setdefault(path + (command,), HelpNode())


def _parse_bash_clap(text: str, found: Dict[Tuple[str, ...], HelpNode]) -> None:
    cases = _CLAP_CASE_RE.findall(text)
    if not cases:
        return
    root = min((label for label, _opts in cases), key=lambda label: (label.count("__"), label))
    for label, opts in cases:
        if label != root and not label.startswith(root + "__"):
            continue
        path = tuple(part for part in label[len(root):].split("__") if part)
        if len(path) > MAX_DEPTH or len(found) >= MAX_NODES:
            continue
        node = found.setdefault(path, HelpNode())
        for word in opts.split()[:MAX_ITEMS]:
            if word.startswith("-"):
                _add_flag(node, word)
            elif WORD_RE.fullmatch(word) and word not in {c for c, _d in node.commands}:
                node.commands.append((word, ""))
                found.setdefault(path + (word,), HelpNode())


_FISH_VALUE_OPTIONS = {"-c": "c", "--command": "c", "-n": "n", "--condition": "n", "-a": "a", "--arguments": "a", "-d": "d", "--description": "d", "-l": "l", "--long-option": "l",
                       "-s": "s", "--short-option": "s", "-o": "o", "--old-option": "o", "-w": "w", "--wraps": "w", "-p": "p", "--path": "p"}


def _parse_fish(text: str, found: Dict[Tuple[str, ...], HelpNode]) -> None:
    for line in _FISH_RE.findall(text)[:MAX_ITEMS * 4]:
        try:
            tokens = shlex.split(line)
        except ValueError:
            continue
        options: Dict[str, str] = {}
        index = 0
        while index < len(tokens):
            key = _FISH_VALUE_OPTIONS.get(tokens[index])
            if key is not None and index + 1 < len(tokens):
                options.setdefault(key, tokens[index + 1])
                index += 2
            else:
                index += 1
        condition = options.get("n", "")
        seen = re.findall(r"__fish_seen_subcommand_from[ \t]+([A-Za-z0-9._:-]+)", condition)
        if "n" in options and "__fish_use_subcommand" not in condition and not seen:
            continue
        path = tuple(seen)
        if len(path) > MAX_DEPTH or not all(WORD_RE.fullmatch(p) for p in path) or len(found) >= MAX_NODES:
            continue
        node = found.setdefault(path, HelpNode())
        for sub in options.get("a", "").split():
            if WORD_RE.fullmatch(sub) and sub not in {c for c, _d in node.commands}:
                node.commands.append((sub, _clip(options.get("d", ""))))
                found.setdefault(path + (sub,), HelpNode())
        for key, prefix in (("l", "--"), ("o", "-"), ("s", "-")):
            if key in options:
                _add_flag(node, prefix + options[key])


# ---------------------------------------------------------------- shipped files: read first, nothing runs

_SKIP_DIRS = frozenset((".git", "node_modules", "vendor", ".venv", "venv", "__pycache__", ".tox", "target", ".deep-qa", ".next", ".cache"))
_COMPLETION_DIRS = frozenset(("completion", "completions", "shell-completion", "shell-completions", "bash-completion", "bash_completion.d", "autocomplete", "contrib"))
_SHELL_SUFFIX = {".bash": "bash", ".zsh": "zsh", ".fish": "fish", ".ps1": "powershell"}
_MAN_SUFFIX_RE = re.compile(r"\.[1-8]$")
_DOC_NAMES = ("cli", "usage", "commands", "reference")
_ROFF_HEAD_RE = re.compile(r"^(?:\.TH|\.SH|\.Dd|\.\\\"|'\\\")", re.M)
_FENCE_RE = re.compile(r"^```[a-z]*\n(.*?)^```", re.M | re.S)


def _kind_of(rel: Sequence[str], name: str) -> Optional[Tuple[str, Optional[str]]]:
    """`(kind, shell)` of a project file by its place and name, else None."""
    suffix = os.path.splitext(name)[1].lower()
    if _MAN_SUFFIX_RE.search(name):
        return "man", None
    if suffix in _SHELL_SUFFIX:
        return "completion", _SHELL_SUFFIX[suffix]
    if suffix == "" and any(part in _COMPLETION_DIRS for part in rel[:-1]):
        return "completion", "zsh" if name.startswith("_") else "bash"
    if suffix == ".md" and ((len(rel) == 1 and name.lower().startswith("readme")) or (rel[:1] == ("docs",) and any(word in name.lower() for word in _DOC_NAMES))):
        return "doc", None
    return None


def static_artifacts(project: Path) -> List[Artifact]:
    """The completion scripts, man pages and CLI docs the project ships, read as bounded text and never run: no link is followed (on the way or as the file), at most `MAX_ARTIFACTS` files
    of `MAX_ARTIFACT_BYTES`, `MAX_WALK` directory entries, `MAX_WALK_DEPTH` folders deep; dependency and build folders are skipped. Sorted by path. A man page is a file ending in `.1` to `.8` whose
    head looks like roff, so a data file named `x.1` is not read."""
    root = Path(project)
    found: List[Artifact] = []
    walked = 0
    stack: List[Tuple[Path, Tuple[str, ...]]] = [(root, ())]
    while stack and len(found) < MAX_ARTIFACTS and walked < MAX_WALK:
        folder, rel = stack.pop()
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            walked += 1
            if walked > MAX_WALK or len(found) >= MAX_ARTIFACTS:
                break
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if stat.S_ISDIR(info.st_mode):
                if entry.name not in _SKIP_DIRS and len(rel) < MAX_WALK_DEPTH:
                    stack.append((Path(entry.path), rel + (entry.name,)))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            what = _kind_of(rel + (entry.name,), entry.name)
            if what is None:
                continue
            try:
                data = importkit.read_plain(Path(entry.path), MAX_ARTIFACT_BYTES, base=root, truncate=True)
            except importkit.Skip:
                continue
            text, counts = clean(data, MAX_ARTIFACT_BYTES)
            if what[0] == "man" and _ROFF_HEAD_RE.search(text[:2000]) is None:
                continue
            found.append(Artifact(what[0], "/".join(rel + (entry.name,)), text, info.st_size > MAX_ARTIFACT_BYTES, what[1], counts.get("tainted_lines", 0)))
    return sorted(found, key=lambda a: a.path)


def artifact_nodes(artifacts: Sequence[Artifact], name: str) -> Tuple[Dict[Tuple[str, ...], HelpNode], List[str]]:
    """`({command path: HelpNode}, notes)` read from the artefacts of a target called `name`: a man page `name.1` is the root and `name-a-b.1` the command `a b`; a completion script says its
    own paths; a doc contributes the root from a fenced block that starts with `Usage:`. A shell the parsers do not read (zsh, PowerShell) is a note, never silence."""
    nodes: Dict[Tuple[str, ...], HelpNode] = {}
    notes: List[str] = []

    def merge(path: Tuple[str, ...], node: HelpNode) -> None:
        if node.empty or len(path) > MAX_DEPTH or not all(WORD_RE.fullmatch(p) for p in path):
            return
        into = nodes.setdefault(path, HelpNode())
        into.usage = into.usage or node.usage
        known = {c for c, _d in into.commands}
        into.commands += [(c, d) for c, d in node.commands if c not in known]
        have = {n for f in into.flags for n in f.names}
        into.flags += [f for f in node.flags if not set(f.names) & have]
        known_p = {p.name for p in into.positionals}
        into.positionals += [p for p in node.positionals if p.name not in known_p]

    for artifact in artifacts:
        if artifact.kind == "man":
            stem = os.path.basename(artifact.path)
            stem = stem[:stem.rindex(".")]
            if stem == name:
                merge((), parse_man(artifact.text))
            elif stem.startswith(name + "-"):
                merge(tuple(stem[len(name) + 1:].split("-")), parse_man(artifact.text))
        elif artifact.kind == "completion":
            if artifact.shell in ("bash", "fish"):
                parsed = parse_completion(artifact.text, artifact.shell)
                if not parsed:
                    notes.append("static: %s (%s completion) lists no commands in a shape this reader knows" % (plain_text(artifact.path, 80), artifact.shell))
                for path, node in parsed.items():
                    merge(path, node)
            else:
                notes.append("static: %s is a %s completion script, which is not read" % (plain_text(artifact.path, 80), artifact.shell))
        elif artifact.kind == "doc":
            for block in _FENCE_RE.findall(artifact.text)[:20]:
                if block.lstrip().startswith("Usage:"):
                    merge((), parse_help(block))
                    break
        if artifact.tainted:
            notes.append("static: %s: %d line(s) %s" % (plain_text(artifact.path, 80), artifact.tainted, TAINTED_NOTE))
        if artifact.truncated:
            notes.append("static: %s is longer than %d bytes: its first part was read" % (plain_text(artifact.path, 80), MAX_ARTIFACT_BYTES))
    return nodes, notes


# ---------------------------------------------------------------- flags declared in code (ast-grep) and drift

RULE_OF = {"argparse": "argparse-flags", "argcomplete": "argparse-flags", "python-scripts": "argparse-flags", "cobra": "cobra-flags", "commander": "commander-flags"}
RULES_DIR = Path(__file__).resolve().parents[1] / "assets" / "ast-grep-cli"
_STRING_RE = re.compile(r"""^(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"|`([^`]*)`)$""")
_COBRA_SHORTHAND_RE = re.compile(r"^[A-Za-z0-9]$")


def _literal(text: object) -> Optional[str]:
    if not isinstance(text, str):
        return None
    found = _STRING_RE.fullmatch(text.strip())
    if found is None:
        return None
    return next(g for g in found.groups() if g is not None)


def _positions(nodes: Sequence[Any]) -> List[Optional[str]]:
    """The arguments of a call from its captured nodes (`$$$ARGS` holds the argument nodes and the commas between them): one entry per argument, its string literal, or None when the argument is
    anything else (a variable, a call, a keyword argument). A name held in a variable is not found, and no later literal is taken for it."""
    arguments: List[Optional[str]] = []
    pending = False
    for node in nodes:
        text = node.get("text") if isinstance(node, dict) else None
        if text == ",":
            if not pending:
                arguments.append(None)
            pending = False
            continue
        arguments.append(_literal(text))
        pending = True
    return arguments


def flag_hits(output: str, parser: str) -> List[Dict[str, Any]]:
    """The flags a rule found, from `ast-grep scan --json=stream` output (one JSON object a line, or one array): `{flag, aliases, parser, file, line, confidence: medium}`. The names are read from
    the captured arguments (`metaVariables.multi.ARGS`: string literals only; a name held in a variable is not found), never from the match's text, which holds the whole method chain. A name that
    is not a plain flag is dropped. ParseError for output that is not JSON. UNVERIFIED against a live ast-grep (the fixtures are written to its documented shape): Task 19 records it."""
    if parser not in ("argparse", "cobra", "commander"):
        raise ValueError("parser is argparse, cobra or commander")
    stripped = output.lstrip()
    try:
        if stripped.startswith("["):
            records = json.loads(output)
        else:
            records = [json.loads(line) for line in output.splitlines() if line.strip()]
    except (ValueError, RecursionError):
        raise ParseError("the ast-grep output is not JSON") from None
    if not isinstance(records, list) or len(records) > MAX_HITS:
        raise ParseError("the ast-grep output is not a list of at most %d matches" % MAX_HITS)
    hits: List[Dict[str, Any]] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        meta = item.get("metaVariables") if isinstance(item.get("metaVariables"), dict) else {}
        multi = meta.get("multi") if isinstance(meta.get("multi"), dict) else {}
        nodes = multi.get("ARGS") if isinstance(multi.get("ARGS"), list) else []
        positions = _positions(nodes)
        names: List[str] = []
        if parser == "argparse":
            names = [a for a in positions if a is not None and FLAG_RE.fullmatch(a)]
        elif parser == "commander":
            first = positions[0] if positions else None
            names = [t for t in re.split(r"[,\s|]+", first) if FLAG_RE.fullmatch(t)] if first else []
        else:
            single = meta.get("single") if isinstance(meta.get("single"), dict) else {}
            kind = single.get("KIND", {}).get("text") if isinstance(single.get("KIND"), dict) else None
            if isinstance(kind, str):
                at = 1 if "Var" in kind else 0                      # `StringVar(&p, "name", ...)`, `Var(value, "name", ...)`: the pointer comes first
                name = positions[at] if len(positions) > at else None
                if name is not None and _FLAG_NAME_RE.fullmatch(name):
                    names = ["--" + name] if len(name) > 1 else ["-" + name]
                    short = positions[at + 1] if kind.endswith("P") and len(positions) > at + 1 else None
                    if short is not None and _COBRA_SHORTHAND_RE.fullmatch(short):
                        names.append("-" + short)
        if not names:
            continue
        rng = item.get("range") if isinstance(item.get("range"), dict) else {}
        start = rng.get("start") if isinstance(rng.get("start"), dict) else {}
        line = start.get("line")
        file = item.get("file") if isinstance(item.get("file"), str) else ""
        file = file[5:] if file.startswith("/src/") else file.lstrip("/")
        long_names = [n for n in names if n.startswith("--")] or names
        hits.append({"flag": long_names[0], "aliases": [n for n in names if n != long_names[0]], "parser": parser, "file": _clip(file, 160),
                     "line": line + 1 if isinstance(line, int) and not isinstance(line, bool) else None, "confidence": "medium"})
    return hits


IMPLICIT_FLAGS = frozenset(("--help",))         # added by the parser itself, so declared nowhere in the code


def flag_drift(code_flags: Iterable[str], help_flags: Iterable[str]) -> Drift:
    """The flags declared in code and not in the help, and the flags in the help and not in the code (each sorted, `--help` aside: the parser adds it). A short alias is compared as its own name."""
    code = {f for f in code_flags if isinstance(f, str)} - IMPLICIT_FLAGS
    shown = {f for f in help_flags if isinstance(f, str)} - IMPLICIT_FLAGS
    return Drift(sorted(code - shown), sorted(shown - code))


# ---------------------------------------------------------------- the runner

def bounded_runner(argv: Sequence[str], *, env: Optional[Mapping[str, str]] = None, cwd: Optional[str] = None, timeout: float = 60.0,
                   limit: int = CALL_BYTES, stdin: Optional[bytes] = None, binary: bool = False) -> Tuple[int, Any, Any]:
    """`(code, stdout, stderr)` of `argv` with each stream read up to `limit` + 1 bytes and the whole run bounded by `timeout`: a process that talks more than that, or for longer, is stopped
    (TERM to its process group, a grace, KILL: a `docker run` forwards the first to its container) and its output is what was read. A run that timed out is code 124; one that wrote more than `limit`
    bytes is cut at `limit` + 1, and `call` reads that as `too_large`. The default runner of this module: a hostile program cannot make the tool read without end.
    `stdin` (bytes) is written to the process and closed (a process that does not read it is not waited for); without it the process reads end of file. `binary` returns the two streams as the
    bytes that were read (`cli_cmd.py` hands them to `termtext`, which reads a raw 0x9B as the control it is), not as text decoded with replacement."""
    try:
        proc = subprocess.Popen(list(argv), env=None if env is None else dict(env), cwd=cwd, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name == "posix")
    except FileNotFoundError:
        return 127, "", "%s: command not found" % argv[0]
    except OSError as exc:
        return 126, "", "cannot execute: %s" % (exc.strerror or type(exc).__name__)
    chunks: Dict[str, bytearray] = {"out": bytearray(), "err": bytearray()}
    over = threading.Event()

    def drain(stream: Any, key: str) -> None:
        buffer = chunks[key]
        try:
            while True:
                block = stream.read(65536)
                if not block:
                    return
                if len(buffer) <= limit:
                    buffer.extend(block[:limit + 1 - len(buffer)])
                if len(buffer) > limit:
                    over.set()
        except (OSError, ValueError):
            return

    readers = [threading.Thread(target=drain, args=(proc.stdout, "out"), daemon=True), threading.Thread(target=drain, args=(proc.stderr, "err"), daemon=True)]
    if stdin is not None:
        def feed() -> None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(stdin)
            except (OSError, ValueError):                                                  # the program did not read it, or has gone: not an error of ours
                pass
            finally:
                try:
                    assert proc.stdin is not None
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
        readers.append(threading.Thread(target=feed, daemon=True))
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + timeout
    code: Optional[int] = None
    timed_out = False
    while True:
        code = proc.poll()
        if code is not None:
            break
        if over.is_set():
            break
        if time.monotonic() >= deadline:
            timed_out = True
            break
        time.sleep(0.02)
    if code is None:
        execute.kill_group(proc)
        code = 124 if timed_out else proc.returncode
    for reader in readers:
        reader.join(timeout=2.0)
    for pipe in (proc.stdout, proc.stderr):
        try:
            pipe.close()
        except OSError:
            pass
    final = 124 if timed_out else (code if code is not None and code >= 0 else 128 - (code or 0))
    if binary:
        return final, bytes(chunks["out"]), bytes(chunks["err"])
    return final, bytes(chunks["out"]).decode("utf-8", "replace"), bytes(chunks["err"]).decode("utf-8", "replace")


RUNNER: Any = bounded_runner                   # patchable seam, as in the other wrappers: runner(argv, *, env, cwd, timeout) -> (code, out, err)


# ---------------------------------------------------------------- one run's context and one call

@dataclass
class Ctx:
    root: Path
    run_id: str
    run_dir: Path
    launch: Optional["target_run.Launch"]
    lock: dict
    environ: Mapping[str, str]
    image: Optional[str]
    framework: Optional[str] = None
    flow: Optional[str] = None
    dry: bool = False
    calls: int = 0
    refused_in_a_row: int = 0
    container_unconfirmed: bool = False       # the last `docker rm -f` failed: the container may still run, so nothing is cleared or started until it is removed
    refusals: List[str] = field(default_factory=list)      # why a command was not built (the runner refused it): on a dry run these are printed and the exit is not 0
    stats: Dict[str, int] = field(default_factory=dict)
    runner: Any = None                                      # the seam of the caller that shares this context (`cli_cmd.py`, `tui_cmd.py`); None: this module's `RUNNER`
    role: str = ROLE                                        # the container's role: `cli` for a call, `tui` for a terminal session (`target_run.name`)
    network: Any = "none"                                   # what every container of the target joins: `none`, or the run's internal networks when the target says `network: sandbox` (`_prepare`)

    @property
    def target(self) -> str:
        assert self.launch is not None
        return "cli:%s" % self.launch.name

    @property
    def cli_dir(self) -> Path:
        return self.run_dir / SURFACE

    @property
    def scratch(self) -> Path:
        return self.cli_dir / SCRATCH


@dataclass
class Reply:
    """What one call said: `status` is `ok` (the target answered; read `out`), `refused` (the guard did not run it), `failed` (the engine could not), `timeout`, `too_large`, `not_cleaned`
    (the container could not be removed or the scratch folder not emptied: nothing it said is trusted) or `not_run`. `reason` is the guard's own word for a refusal."""
    status: str
    code: int = 0
    out: str = ""
    err: str = ""
    why: str = ""
    seconds: float = 0.0
    counts: Dict[str, int] = field(default_factory=dict)
    file: Optional[str] = None            # argcomplete's output file, read (cleaned) after the container was removed and before the scratch folder is emptied
    reason: str = ""
    err_counts: Dict[str, int] = field(default_factory=dict)      # what `clean` removed from stderr: a help that is read from stderr is judged by these, not by `counts`


PER_COMMAND_REASONS = frozenset(("class-too-low", "argv-out-of-scope"))      # a refusal that one word of the command causes (`nmap`, a URL): that command is skipped, the run goes on


def _count(ctx: Ctx, counts: Mapping[str, int]) -> None:
    for key, value in counts.items():
        if key not in ("cr",):
            ctx.stats[key] = ctx.stats.get(key, 0) + int(value)


def _track(ctx: Ctx, reply: Reply) -> None:
    """The run's count of calls in a row that could not be run at all (`GIVE_UP_AFTER`): an answer clears it, a refusal that the engine, the start or the scope causes adds one, a refusal that one
    word of the command causes (`PER_COMMAND_REASONS`), a timeout and a size cap change nothing: they are about that command, not the target."""
    if reply.status == "ok":
        ctx.refused_in_a_row = 0
    elif reply.status in ("refused", "failed", "not_cleaned") and reply.reason not in PER_COMMAND_REASONS:
        ctx.refused_in_a_row += 1


CLEAR_SECONDS = 20.0
MAX_CLEAR_DEPTH = 64
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class ClearFailed(Exception):
    pass


def _empty_dir(fd: int, deadline: float, depth: int) -> None:
    """Remove everything in the folder open as `fd`, by name relative to descriptors and never by a path: an entry that the target swapped for a link between the listing and the removal is
    removed as the link it is (`O_NOFOLLOW`), and nothing it points to is opened. No cap on entries; the time is capped (`ClearFailed`)."""
    if depth > MAX_CLEAR_DEPTH:
        raise ClearFailed("folders nested more than %d deep" % MAX_CLEAR_DEPTH)
    for _pass in range(4):
        names = os.listdir(fd)
        if not names:
            return
        for name in names:
            if time.monotonic() > deadline:
                raise ClearFailed("it took more than %d seconds" % CLEAR_SECONDS)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                try:
                    sub = os.open(name, _DIR_FLAGS, dir_fd=fd)
                except OSError:                                    # a link now, or gone: it is not a folder that this descriptor holds
                    os.unlink(name, dir_fd=fd)
                    continue
                try:
                    _empty_dir(sub, deadline, depth + 1)
                finally:
                    os.close(sub)
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
    raise ClearFailed("entries kept appearing")


def _clear_scratch(folder: Path) -> Optional[str]:
    """Empty the scratch folder completely: None when it is empty afterwards, else why not. The folder is opened `O_NOFOLLOW|O_DIRECTORY`; every entry below is removed relative to a descriptor
    (`_empty_dir`), so a link that the target planted is unlinked and never followed. A folder that does not exist has nothing to clear."""
    try:
        fd = os.open(os.fspath(folder), _DIR_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return "the scratch folder cannot be opened (%s)" % (exc.strerror or type(exc).__name__)
    try:
        _empty_dir(fd, time.monotonic() + CLEAR_SECONDS, 0)
        return None if not os.listdir(fd) else "the scratch folder is not empty"
    except ClearFailed as exc:
        return "the scratch folder was not emptied: %s" % exc
    except OSError as exc:
        return "the scratch folder was not emptied (%s)" % (exc.strerror or type(exc).__name__)
    finally:
        os.close(fd)


def call_command(ctx: Ctx, words: Sequence[str], env: Optional[Mapping[str, str]] = None) -> List[str]:
    """The runner's `docker run` for the target with `words` after its own `run`: `--network none` (or the run's internal networks, for a target with `network: sandbox`), the scratch folder, `env` through the runner's mapping. ValueError for anything the runner refuses.
    On a dry run nothing is made: no scratch folder, no copy of a binary, no hand-over."""
    scratch = ctx.scratch
    if not ctx.dry:
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
    return target_run.argv(ctx.launch, list(words), root=ctx.root, run_id=ctx.run_id, lock=ctx.lock, name=target_run.name(ctx.run_id, ROLE), network=ctx.network,
                           scratch=scratch, env=dict(env or {}), image=ctx.image, environ=ctx.environ, dry_run=ctx.dry)


def guard_command(ctx: Ctx, command: Sequence[str], cls: str = "observe") -> List[str]:
    """The target's command inside `qa_guard.py run --target cli:NAME --surface cli --class observe`, the one door."""
    return guarded(ctx.root, ctx.target, cls, ctx.run_id, SURFACE, CALL_SECONDS + GUARD_SLACK, command, ctx.flow)


def _quarantine(ctx: Ctx, n: int, out: str, err: str) -> None:
    """The raw text of one call, in `quarantine/<number>.raw`. `n` is only where the search for a free number starts: it is a counter of this process, which restarts at 1 in the next one, so the
    number is reserved (`termtext.quarantine_next`) and a file of an earlier discovery is never written over."""
    try:
        termtext.quarantine_next(ctx.cli_dir / "quarantine", "%d.raw", ("--- stdout\n%s\n--- stderr\n%s\n" % (out, err)).encode("utf-8", "replace")[:CALL_BYTES * 2], start=n)
    except (OSError, ValueError):
        pass


def _stop_container(ctx: Ctx) -> Optional[str]:
    """`docker rm -f` of the call's container (it carries a fixed name, and a call that timed out may have left it running): None when it is gone, else why not. An answer of 'no such container'
    is gone. The scratch folder is not touched until this says None: a container that still runs could write to it while the host empties it."""
    ctx.container_unconfirmed = True
    try:
        code, _out, err = (ctx.runner or RUNNER)(["docker", "rm", "-f", target_run.name(ctx.run_id, ctx.role)], env=None, cwd=str(ctx.root), timeout=60.0)
    except Exception as exc:                                                              # a seam that raises, no docker: the container is not known to be gone
        return "the container could not be removed (%s)" % type(exc).__name__
    if code == 0 or "no such container" in (err or "").lower():
        ctx.container_unconfirmed = False
        return None
    return "the container could not be removed (exit %s)" % code


def settle(ctx: Ctx) -> Optional[str]:
    """After a call, or at the end of the run: the container removed first, then the scratch folder emptied; None when both are done, else why not."""
    problem = _stop_container(ctx)
    if problem is not None:
        return "%s: the scratch folder was not touched" % problem
    return _clear_scratch(ctx.scratch)


def call(ctx: Ctx, words: Sequence[str], env: Optional[Mapping[str, str]] = None, *, cls: str = "observe") -> Reply:
    """One call of the target with `words` and `env`: the guard command, run through `RUNNER` with a 10 second and 256 KiB bound. Never raises for what the target does; a command the runner refuses
    is `not_run` with the reason, and output is cleaned before anyone reads it. The scratch folder is empty before the call (what an earlier call left there is never read) and after it, and the
    container is removed before the host touches the folder; a step that fails makes the reply `not_cleaned`."""
    problems = env_problems(env or {})
    if problems:
        ctx.refusals.append("the runner does not take this probe: %s" % "; ".join(problems))
        return Reply("not_run", why=ctx.refusals[-1])
    try:
        command = call_command(ctx, words, env)
    except (ValueError, target_run.Refused) as exc:
        ctx.refusals.append("the runner refused the command: %s" % plain_text(str(exc), 160))
        return Reply("not_run", why=ctx.refusals[-1])
    guard = guard_command(ctx, command, cls)
    if ctx.dry:
        sys.stdout.write(json.dumps(guard) + "\n")
        return Reply("not_run", why="dry run")
    if ctx.container_unconfirmed:                                   # an earlier removal failed: that container may still run and write, and the next one would take its name
        left = _stop_container(ctx)
        left = None if left is None else "the container of an earlier call is still not confirmed gone (%s): nothing was cleared or started" % left
    else:
        left = None
    left = left or _clear_scratch(ctx.scratch)
    if left is not None:
        reply = Reply("not_cleaned", why="before the call: %s" % left)
        _track(ctx, reply)
        return reply
    ctx.calls += 1
    n = ctx.calls
    began = time.monotonic()
    try:
        code, out, err = RUNNER(guard, env=scanrun.guard_env(ctx.environ), cwd=str(ctx.root), timeout=CALL_SECONDS + GUARD_SLACK)
    except BaseException:
        settle(ctx)
        raise
    problem = _stop_container(ctx)
    written: Optional[str] = None
    counts_file: Dict[str, int] = {}
    if problem is None and env and "_ARGCOMPLETE_STDOUT_FILENAME" in env and code != 124 and code not in GUARD_CODES:
        try:
            data = importkit.read_plain(ctx.scratch / ARGCOMPLETE_OUT, CALL_BYTES, base=ctx.cli_dir, truncate=True)
            written, counts_file = clean(data)
            _count(ctx, counts_file)
        except importkit.Skip:
            written = None
    problem = problem or _clear_scratch(ctx.scratch)
    seconds = round(time.monotonic() - began, 3)
    out, err = out or "", err or ""
    _quarantine(ctx, n, out, err)
    over = len(out.encode("utf-8", "replace")) > CALL_BYTES or len(err.encode("utf-8", "replace")) > CALL_BYTES
    clean_out, counts_out = clean(out)
    clean_err, counts_err = clean(err)
    _count(ctx, counts_out)
    _count(ctx, counts_err)
    counts = dict(counts_out)
    if counts_file.get("tainted_lines"):
        counts["tainted_lines"] = counts.get("tainted_lines", 0) + counts_file["tainted_lines"]
    reply = Reply("ok", code, clean_out, clean_err, seconds=seconds, counts=counts, file=written, err_counts=dict(counts_err))
    if problem is not None:
        reply.status, reply.why = "not_cleaned", problem
    elif code == 124:
        reply.status, reply.why = "timeout", "no answer within %d seconds" % CALL_SECONDS
    elif code in GUARD_CODES:
        reply.status = "refused"
        reply.why, reply.reason = _reason(clean_err, code)
    elif code == 123 and not clean_out.strip():                      # the guard's own number for a command that exited 124 to 127: with nothing printed, `docker run` could not start the container
        reply.status, reply.why, reply.reason = "failed", "the engine could not run the container (exit 123)", "engine"
    elif over:
        reply.status, reply.why = "too_large", "more than %d bytes" % CALL_BYTES
    _track(ctx, reply)
    return reply


def _reason(err: str, code: int) -> Tuple[str, str]:
    """`(text, reason)`: why the guard or the engine did not run the command. `reason` is the guard's JSON `reason` when its last lines have one (`class-too-low`, `out-of-scope`, ...), else `engine`."""
    for line in reversed(err.strip().splitlines()):
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if isinstance(doc, dict) and isinstance(doc.get("reason"), str):
            word = plain_text(doc["reason"], 60)
            return "the guard refused it (%s)" % word, word
    first = next((l for l in err.splitlines() if l.strip()), "")
    return ("exit %d: %s" % (code, plain_text(first, 120)) if first else "exit %d" % code), "engine"


# ---------------------------------------------------------------- the tree

@dataclass
class NodeRec:
    path: Tuple[str, ...]
    sources: List[str] = field(default_factory=list)       # `HOWS`, in the order they found it
    flags: List[Flag] = field(default_factory=list)
    positionals: List[Positional] = field(default_factory=list)
    hidden: bool = False
    notes: List[str] = field(default_factory=list)
    desc: str = ""
    usage: str = ""

    @property
    def how(self) -> str:
        return min(self.sources, key=HOWS.index) if self.sources else "help"

    def see(self, how: str) -> None:
        if how not in self.sources:
            self.sources.append(how)

    def note(self, text: str) -> None:
        if text not in self.notes and len(self.notes) < 12:
            self.notes.append(text)

    def add_flag(self, flag: Flag) -> None:
        names = set(flag.names)
        for have in self.flags:
            if names & set(have.names):
                have.names = tuple(dict.fromkeys(have.names + flag.names))
                have.value = have.value or flag.value
                have.desc = have.desc or flag.desc
                return
        if len(self.flags) < MAX_FLAGS:
            self.flags.append(flag)


@dataclass
class Tree:
    nodes: Dict[Tuple[str, ...], NodeRec] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    complete: bool = True

    def incomplete(self, text: str, node: Optional[NodeRec] = None) -> None:
        self.complete = False
        if node is not None:
            node.note(text)
        elif text not in self.notes and len(self.notes) < 40:
            self.notes.append(text)

    def node(self, path: Tuple[str, ...], how: str) -> Optional[NodeRec]:
        found = self.nodes.get(path)
        if found is None:
            if len(self.nodes) >= MAX_NODES:
                return None
            found = self.nodes[path] = NodeRec(path)
        found.see(how)
        return found


def _plain_children(items: Iterable[Tuple[str, str]], skipped: List[int]) -> List[Tuple[str, str]]:
    """The names of `items` that are plain words (`WORD_RE`); the number of the others is added to `skipped`: a name the CLI printed never reaches an argv or a path unchecked."""
    out: List[Tuple[str, str]] = []
    for name, desc in items:
        if WORD_RE.fullmatch(name):
            out.append((name, desc))
        else:
            skipped[0] += 1
    return out


def _apply_help(rec: NodeRec, help_node: HelpNode) -> None:
    rec.usage = rec.usage or help_node.usage
    for flag in help_node.flags:
        rec.add_flag(flag)
    known = {p.name for p in rec.positionals}
    rec.positionals += [p for p in help_node.positionals if p.name not in known]


def _probe(ctx: Ctx, tree: Tree, rec: NodeRec, mode: Optional[str]) -> Tuple[List[Tuple[str, str]], bool]:
    """The completion probes of one command: `(children, answered)`. Notes and the tree's completeness are set here; a probe that did not answer is never read as 'no children'."""
    children: List[Tuple[str, str]] = []
    if mode is None:
        return children, False
    framework = next(f for f, m in PROBE_FRAMEWORKS.items() if m == mode)
    if framework == "clap" and rec.path:
        return children, False
    asks = ("",) if framework in ("argcomplete", "clap") else ("", "-")
    answered = True
    skipped = [0]
    said = 0                                                                                # the plain items the probe gave: a probe that answered with nothing found nothing
    for last in asks:
        words, env = probe_argv(framework, rec.path, last=last)
        reply = call(ctx, words, env)
        if reply.status != "ok":
            answered = False
            tree.incomplete("probe %s: %s" % (framework, reply.why or reply.status), rec)
            break
        _tainted(tree, rec, reply.counts, "probe %s" % framework)
        try:
            items = _read_probe(ctx, framework, reply)
        except ParseError as exc:
            answered = False
            tree.incomplete("probe %s: the answer is not in the protocol's shape (%s)" % (framework, plain_text(str(exc), 80)), rec)
            break
        if items is None:                                                                  # clap: not opted in
            rec.note("probe clap: not_opted_in (COMPLETE=bash printed ordinary output; the tree comes from --help)")
            return children, True
        for value, desc in items:
            if value.startswith("-"):
                names = [value.split("=")[0]]
                if FLAG_RE.fullmatch(names[0]):
                    rec.add_flag(Flag((names[0],), None, desc))
                    said += 1
                else:
                    skipped[0] += 1
            elif last == "":
                children.append((value, desc))
                said += 1
    if skipped[0]:
        tree.incomplete("probe %s: %d item(s) were not plain words and were left out" % (framework, skipped[0]), rec)
    if answered and said:
        rec.see("probe")
    return children, answered


def _tainted(tree: "Tree", rec: "NodeRec", counts: Mapping[str, int], what: str) -> None:
    """Lines of an answer that were blanked, not repaired (`clean`), make the node incomplete: a command that is only on such a line is not in the tree. `counts` are those of the stream
    the answer was read from."""
    count = counts.get("tainted_lines", 0)
    if count:
        tree.incomplete("%s: %d line(s) of the answer %s" % (what, count, TAINTED_NOTE), rec)


def _read_probe(ctx: Ctx, framework: str, reply: Reply) -> Optional[List[Tuple[str, str]]]:
    if framework == "cobra":
        done = parse_cobra_complete(reply.out, reply.err)
        if done.directive & DIRECTIVES["Error"]:
            raise ParseError("the directive says Error")
        return done.items
    if framework == "urfave-cli":
        return parse_urfave_completion(reply.out)
    if framework == "clap":
        return [] if clap_opted_in(reply.out) else None
    if reply.file is None:
        raise ParseError("argcomplete wrote no output file")
    return [(w, "") for w in parse_argcomplete(reply.file, ARGCOMPLETE_IFS)]


def _help(ctx: Ctx, tree: Tree, rec: NodeRec) -> Optional[HelpNode]:
    reply = call(ctx, [*rec.path, "--help"])
    if reply.status != "ok":
        tree.incomplete("help: %s" % (reply.why or reply.status), rec)
        return None
    for text, counts in ((reply.out, reply.counts), (reply.err, reply.err_counts)):          # a CLI may print its help on either stream: the one it was read from is the one judged
        parsed = parse_help(text)
        if not parsed.empty:
            _tainted(tree, rec, counts, "help")
            return parsed
    _tainted(tree, rec, reply.counts, "help")
    _tainted(tree, rec, reply.err_counts, "help (stderr)")
    tree.incomplete("help: the answer is not a help text (exit %d)" % reply.code, rec)
    return None


def explore(ctx: Ctx, *, depth: int = MAX_DEPTH, probe: bool = True, deadline: float = TREE_DEADLINE) -> Tree:
    """The command tree of the target: shipped artefacts first (nothing runs), then, for each command from the root down, the framework's probe and `--help`.

    The children of a command are the union of what the artefacts, the probe and the help list. A probed name is a command when the help lists it or no help could be read; when the help was read
    and has no command section, the probed names are the command's arguments (a value list), not commands; a command the help does not list is `hidden`. Names that are not plain words are
    counted in a note and never become a path or an argv word."""
    tree = Tree()
    depth = max(0, min(depth, MAX_DEPTH))
    mode = detect.CLI_DISCOVERY.get(ctx.framework) if ctx.framework else None
    mode = mode if probe and mode in PROBE_FRAMEWORKS.values() else None
    if ctx.dry:                                                                          # the guard commands of the root, printed by `call`; nothing is run
        framework = next((f for f, m in PROBE_FRAMEWORKS.items() if m == mode), None)
        if framework is not None:
            for last in ("",) if framework in ("argcomplete", "clap") else ("", "-"):
                call(ctx, *probe_argv(framework, [], last=last))
        call(ctx, ["--help"])
        tree.node((), "help")
        return tree
    static, static_notes = artifact_nodes(static_artifacts(ctx.root), ctx.launch.name)
    for text in static_notes[:20]:
        if TAINTED_NOTE in text:
            tree.incomplete(text)
        else:
            tree.notes.append(text)
    root = tree.node((), "help")
    assert root is not None
    root.sources = []
    started = time.monotonic()
    queue: Deque[Tuple[str, ...]] = deque([()])
    done: Set[Tuple[str, ...]] = set()
    answered_any = False
    while queue:
        path = queue.popleft()
        if path in done:
            continue
        done.add(path)
        rec = tree.nodes[path]
        if time.monotonic() - started > deadline:
            tree.incomplete("the tree stopped at its time limit (%d s): %d command(s) were not read" % (deadline, len(queue) + 1))
            break
        if ctx.refused_in_a_row >= GIVE_UP_AFTER:
            tree.incomplete("the target could not be run %d times in a row: the rest was not tried" % GIVE_UP_AFTER)
            break
        from_static = static.get(path)
        if from_static is not None:
            rec.see("static")
            _apply_help(rec, from_static)
            answered_any = True
        children: Dict[str, Tuple[str, str]] = {}                           # name -> (how, description)
        skipped = [0]
        for name, desc in _plain_children(from_static.commands if from_static else (), skipped):
            children.setdefault(name, ("static", desc))
        probed, probe_answered = _probe(ctx, tree, rec, mode)
        probed = _plain_children(probed, skipped)
        if probe_answered:
            answered_any = True
        help_node = _help(ctx, tree, rec)
        listed: Optional[Set[str]] = None
        if help_node is not None:
            answered_any = True
            rec.see("help")
            _apply_help(rec, help_node)
            listed_children = _plain_children(help_node.commands, skipped)
            listed = {n for n, _d in listed_children}
            for name, desc in listed_children:
                children.setdefault(name, ("help", desc))
                if children[name][0] != "help" and desc and not children[name][1]:
                    children[name] = (children[name][0], desc)
        if probed:
            if help_node is not None and not listed:
                rec.note("probe values are not commands: the help of this command lists none (%d value(s) dropped)" % len(probed))
            else:
                for name, desc in probed:
                    if name not in children:
                        children[name] = ("probe", desc)
        if skipped[0]:
            tree.incomplete("%d name(s) the CLI printed are not plain words (%s) and were left out: commands may be missing from the tree" % (skipped[0], PLAIN_WORDS), rec)
        if children and len(path) >= depth:
            tree.incomplete("the depth limit (%d) was reached: %d command(s) below this one are not listed" % (depth, len(children)), rec)
            continue
        for name, (how, desc) in sorted(children.items()):
            child = tree.node(path + (name,), how)
            if child is None:
                tree.incomplete("the node limit (%d) was reached: the tree is cut" % MAX_NODES)
                break
            child.desc = child.desc or desc
            if listed is not None and name not in listed and how != "help":
                child.hidden = True
            if (path + (name,)) not in done:
                queue.append(path + (name,))
    _complete_help_only(tree)
    if not answered_any:
        tree.complete = False
        tree.notes.append("no source said anything about this CLI: it is not an empty CLI, it was not discovered")
    return tree


def _complete_help_only(tree: Tree) -> None:
    """A node found by a parent's listing and never read itself is the part of the tree that was not reached; it carries a note already when its own call failed."""
    for rec in tree.nodes.values():
        if rec.path and not rec.flags and not rec.positionals and not rec.usage and not rec.notes and rec.how != "static":
            rec.note("not read: neither --help nor a probe described this command")
            tree.complete = False


def tree_document(ctx: Ctx, tree: Tree, seconds: float) -> Dict[str, Any]:
    """The `deep-qa/cli-tree@1` document, masked on its parsed form."""
    nodes = []
    for path in sorted(tree.nodes, key=lambda p: (len(p), p)):
        rec = tree.nodes[path]
        nodes.append({"path": list(path), "how": rec.how, "sources": sorted(rec.sources, key=HOWS.index), "hidden": rec.hidden,
                      "flags": [{"names": list(f.names), "value": f.value, "desc": f.desc} for f in rec.flags],
                      "args": [{"name": p.name, "required": p.required} for p in rec.positionals], "desc": rec.desc, "usage": rec.usage, "notes": rec.notes})
    document = {"schema": TREE_SCHEMA, "target": ctx.target, "framework": ctx.framework, "mode": detect.CLI_DISCOVERY.get(ctx.framework) if ctx.framework else None,
                "complete": tree.complete, "nodes": nodes, "notes": tree.notes,
                "caps": {"depth": MAX_DEPTH, "nodes": MAX_NODES, "call_seconds": CALL_SECONDS, "call_bytes": CALL_BYTES},
                "stats": {"calls": ctx.calls, "nodes": len(nodes), "seconds": round(seconds, 1), "removed_from_output": dict(sorted(ctx.stats.items()))}}
    return importkit.mask_parsed(document, ctx.root)


# ---------------------------------------------------------------- commands

def _prepare(args: argparse.Namespace, root: Path, environ: Mapping[str, str], *, need_target: bool = True, sandbox_network: bool = True) -> Ctx:
    run_dir = cmdkit.need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    scope = cmdkit.need_scope(root)
    value = getattr(args, "target", None)
    if value is None and need_target:
        names = sorted({t.match for t in getattr(scope, "targets", ()) if t.kind == "cli"})
        if len(names) != 1:
            raise Stop(2, "name the target with --target cli:NAME (the confirmed scope has %d cli targets)" % len(names))
        value = "cli:" + names[0]
    if value is not None and not (isinstance(value, str) and value.startswith("cli:")):
        raise Stop(2, "--target is cli:NAME, the name of a cli target of the confirmed scope")
    launch: Optional["target_run.Launch"] = None
    if value is not None:
        try:
            launch = target_run.launch_of(scope, value, root=root)
        except target_run.Refused as exc:
            raise Stop(4, plain_text(str(exc), 300))
        if launch.transport is not None:
            raise Stop(2, "%s is not a cli target" % plain_text(str(value), 80))
    framework = getattr(args, "framework", None)
    if framework is not None and framework not in detect.CLI_DISCOVERY:
        raise Stop(2, "--framework is one of %s" % ", ".join(sorted(detect.CLI_DISCOVERY)))
    network: Any = "none"
    if launch is not None and launch.network == target_run.SANDBOX and sandbox_network:      # first: a target of the sandbox needs it up, and that is the answer (exit 2) before the image of its service is looked for
        try:
            network = target_run.sandbox_networks(root, args.run, runner=RUNNER, dry_run=bool(getattr(args, "dry_run", False)))
        except target_run.Refused as exc:
            raise Stop(2, plain_text(str(exc), 300))
    image: Optional[str] = None
    if launch is None:
        pass
    elif launch.binary is None and not getattr(args, "dry_run", False):
        try:
            image = target_run.service_image(root, args.run, launch.service or "", runner=RUNNER)
        except target_run.Refused as exc:
            raise Stop(4, plain_text(str(exc), 300))
    elif launch.binary is None:
        image = "sha256:" + "0" * 64                                            # a dry run shows the command; no container exists to read the image of
    ctx = Ctx(root, args.run, run_dir, launch, lock, environ, image, framework, cmdkit.flow_arg(getattr(args, "flow", None)), bool(getattr(args, "dry_run", False)))
    ctx.network = network
    return ctx


def cmd_tree(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    ctx = _prepare(args, root, environ)
    depth = args.depth if args.depth is not None else MAX_DEPTH
    if not 0 <= depth <= MAX_DEPTH:
        raise Stop(2, "--depth is 0 to %d" % MAX_DEPTH)
    if ctx.framework is not None and detect.CLI_DISCOVERY[ctx.framework] == "tui":
        warn("%s is a TUI framework: its commands are read from --help; its screens are driven by tui_cmd.py" % ctx.framework)
    if not ctx.dry:
        ctx.cli_dir.mkdir(parents=True, exist_ok=True)
    began = time.monotonic()
    try:
        tree = explore(ctx, depth=depth, probe=not args.no_probe)
    finally:
        if not ctx.dry:
            left = settle(ctx)
            if left is not None:
                warn("the target's container or scratch folder may be left behind: %s (mcp_cmd.py down removes the run's containers by label)" % left)
    if ctx.dry:
        for text in ctx.refusals:
            warn(text)
        return 4 if ctx.refusals else 0
    seconds = time.monotonic() - began
    document = tree_document(ctx, tree, seconds)
    write_json_atomic(ctx.cli_dir / "tree.json", document)
    empty = not any(n["how"] != "help" or n["flags"] or n["args"] or n["usage"] for n in document["nodes"]) and not tree.complete
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "failed" if empty else "ran", "exit": 4 if empty else 0, "results": len(document["nodes"]),
                                         "seconds": round(seconds, 1), **({"error": "no source answered"} if empty else {})}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(ctx.cli_dir / "tree.json"), "nodes": len(document["nodes"]), "complete": tree.complete, "calls": ctx.calls,
                                 "framework": ctx.framework, "notes": len(tree.notes) + sum(len(n["notes"]) for n in document["nodes"])}) + "\n")
    if empty:
        warn("nothing answered: the tree is incomplete, not empty (read runs/%s/cli/tree.json notes)" % ctx.run_id)
        return 4
    if not tree.complete:
        warn("the discovery is incomplete: read the notes of runs/%s/cli/tree.json before taking a command to be absent" % ctx.run_id)
    return 0


def _help_flag_names(document: Mapping[str, Any]) -> Set[str]:
    names: Set[str] = set()
    for node in document.get("nodes", []):
        mine: Set[str] = set()
        for flag in node.get("flags", []) if isinstance(node, dict) else []:
            mine.update(n for n in flag.get("names", []) if isinstance(n, str))
        if "--help" in mine:                                       # `-h` beside `--help` in one command is the parser's own short alias (argparse and Cobra add both; Cobra's `__complete` lists it as an entry of its own): declared nowhere in the code
            mine.discard("-h")
        names |= mine
    return names


def read_tree(run_dir: Path) -> Optional[Dict[str, Any]]:
    """The run's `tree.json`, read as a plain bounded JSON file; None when there is none; ValueError for a damaged one."""
    path = run_dir / SURFACE / "tree.json"
    try:
        if not importkit.present(path):
            return None
    except importkit.Skip as exc:
        raise ValueError("tree.json cannot be checked: %s" % exc) from None
    try:
        doc = importkit.read_json(path, base=run_dir)
    except importkit.Skip as exc:
        raise ValueError("tree.json cannot be read: %s" % exc) from None
    if not isinstance(doc, dict) or doc.get("schema") != TREE_SCHEMA or not isinstance(doc.get("nodes"), list):
        raise ValueError("tree.json is not a %s document" % TREE_SCHEMA)
    return doc


# The folders of other people's code are not the project's parser: a vendored Cobra declares `--version`, `-v` and `--no-descriptions` for every program built with it (recorded live, task 19,
# on a Go module with `vendor/`: the drift listed them as flags "in code only"). `--globs '!...'` is ast-grep's own exclude; the plain `!vendor` form does not match below the first folder.
AST_EXCLUDES = ("--globs", "!**/vendor/**", "--globs", "!**/node_modules/**")


def ast_command(ctx: Ctx, rule: str, source: Path, binary: Path) -> List[str]:
    """`ast-grep scan -r /rules/<rule>.yml --json=stream /src` in `debian-slim`: the pinned binary, the plugin's rules and the source mounted read-only, no network, no target code."""
    if not re.fullmatch(r"[a-z]+-flags", rule):
        raise ValueError("a rule is one of the plugin's own")
    return provision.docker_argv("debian-slim", ["scan", "-r", "/rules/%s.yml" % rule, "--json=stream", *AST_EXCLUDES, "/src"], lock=ctx.lock,
                                 mounts=[provision.Mount(binary, "/tools/ast-grep", "ro"), provision.Mount(RULES_DIR, "/rules", "ro"), provision.Mount(source, "/src", "ro")],
                                 entrypoint="/tools/ast-grep", labels={provision.RUN_LABEL: ctx.run_id})


def _ast_runner() -> Any:
    """The seam, with the module's own runner allowed the larger bound of ast-grep's output (the matches of a whole source tree), not the 256 KiB of one call of the target."""
    runner = RUNNER
    if runner is bounded_runner:
        return lambda argv, **kw: bounded_runner(argv, limit=MAX_AST_BYTES, **kw)
    return runner


NO_FLAG_PARSED = "no flag was parsed: the source may use a parser this rule does not read"
_MANIFEST_NAMES = {"npm": ("package.json",), "py": ("pyproject.toml", "requirements.txt", "Pipfile", "setup.cfg", "setup.py"), "go": ("go.mod",), "cargo": ("Cargo.toml",)}
_MANIFEST_DEPTH = 3
_MANIFEST_SKIP = {"vendor", "node_modules", ".git", ".deep-qa", "target", "dist", "build", "__pycache__"}
_MANIFEST_FOLDERS = 2000


def framework_manifest_warning(source: Path, framework: Optional[str]) -> Optional[str]:
    """Why `--framework` may be the wrong one for `source`: None when the framework has no dependency to look for (argparse, a script) or when a manifest of the source (below it, three
    levels at most, `vendor`, `node_modules` and the run folder `.deep-qa` skipped, a link never followed) names its dependency; else a sentence naming the dependency and the manifest that lacks it. A hint, never a stop."""
    if framework is None:
        return None
    families = (("npm", detect.NPM_SIGNALS), ("py", detect.PY_SIGNALS), ("go", detect.GO_SIGNALS), ("cargo", detect.CARGO_SIGNALS))
    wanted = [(family, name) for family, table in families for name, entries in table.items() if ("cli", framework) in entries]
    if not wanted:
        return None
    seen: Set[str] = set()
    for family, name in wanted:
        names = _MANIFEST_NAMES[family]
        for visited, (folder, dirs, files) in enumerate(os.walk(str(source))):
            if visited >= _MANIFEST_FOLDERS:
                break
            depth = len(Path(folder).relative_to(source).parts)
            dirs[:] = sorted(d for d in dirs if d not in _MANIFEST_SKIP and not os.path.islink(os.path.join(folder, d))) if depth < _MANIFEST_DEPTH else []
            for file in sorted(files):
                if file not in names and not (family == "py" and re.fullmatch(r"requirements[A-Za-z0-9._-]*\.txt", file)):
                    continue
                text = detect._read_text(os.path.join(folder, file))
                if text is None:
                    continue
                seen.add(file)
                if re.search(r"(?<![A-Za-z0-9_.-])%s(?![A-Za-z0-9_-])" % re.escape(name), text, re.I):
                    return None
    name = wanted[0][1]
    if not seen:
        return "--framework %s: no %s in the source, so %s cannot be checked" % (plain_text(framework, 40), " or ".join(_MANIFEST_NAMES[wanted[0][0]][:1]), plain_text(name, 60))
    return "--framework %s: %s is not in %s: the rule may be the wrong one for this source" % (plain_text(framework, 40), plain_text(name, 60), " or ".join(sorted(seen)[:3]))


def cmd_flags(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    ctx = _prepare(args, root, environ, need_target=False)
    source = Path(os.path.realpath(args.source))
    if not source.is_dir():
        raise Stop(2, "--source is not a folder")
    try:
        source.relative_to(Path(os.path.realpath(root)))
    except ValueError:
        raise Stop(2, "--source is a folder of the project under test")
    if not args.dry_run:
        ctx.cli_dir.mkdir(parents=True, exist_ok=True)
    framework = ctx.framework
    parsers = [RULE_OF[framework]] if framework in RULE_OF else (sorted(set(RULE_OF.values())) if framework is None else [])
    unsupported: List[Dict[str, str]] = []
    if framework is not None and framework not in RULE_OF:
        unsupported.append({"framework": framework, "why": "no code rule for %s: its flags come from the help text only" % plain_text(framework, 40)})
    hits: List[Dict[str, Any]] = []
    failed: List[str] = []
    if parsers:
        try:
            if RUNNER(["docker", "image", "inspect", provision.image_ref("debian-slim", ctx.lock)], env=None, cwd=str(root), timeout=60.0)[0] != 0:
                raise provision.NotInstalled("debian-slim: the image is missing: run provision.py install --tool debian-slim (the human must agree)")
            binary = provision.bin_path("ast-grep", "ast-grep", ctx.lock, environ)
        except provision.NotInstalled as exc:
            hint = "" if "provision.py install" in str(exc) else " (run provision.py install --tool ast-grep; the human must agree)"
            raise Stop(4, plain_text(str(exc), 300) + hint)
        for rule in parsers:
            parser = rule.split("-")[0]
            command = ast_command(ctx, rule, source, binary)
            if args.dry_run:
                sys.stdout.write(json.dumps(command) + "\n")
                continue
            code, out, err = _ast_runner()(command, env=None, cwd=str(root), timeout=AST_TIMEOUT)
            if code not in (0, 1) or len((out or "").encode("utf-8", "replace")) > MAX_AST_BYTES:
                failed.append("%s: exit %d" % (rule, code))
                continue
            text, counts = clean(out or "", MAX_AST_BYTES)
            _count(ctx, counts)
            try:
                hits += flag_hits(text, parser)
            except ParseError as exc:
                failed.append("%s: %s" % (rule, plain_text(str(exc), 80)))
    if args.dry_run:
        return 0
    tree = read_tree(ctx.run_dir)
    help_flags = _help_flag_names(tree) if tree is not None else set()
    code_flags = {n for h in hits for n in [h["flag"], *h["aliases"]]}
    drift = flag_drift(code_flags, help_flags) if tree is not None else None
    # a help that lists flags and a source in which no rule parsed one: the source may use a parser no rule reads, which is not a source with no flags (plan 6, T4)
    reason = NO_FLAG_PARSED if (parsers and not hits and not failed and not unsupported and help_flags - {"--help", "-h"}) else None
    warnings = [w for w in [framework_manifest_warning(source, framework)] if w]
    for text in ([reason] if reason else []) + warnings:
        warn(text)
    document = {"schema": FLAGS_SCHEMA, "source": str(source.relative_to(Path(os.path.realpath(root)))) or ".", "hits": hits[:MAX_HITS], "unsupported": unsupported,
                "failed": failed, "complete": not failed and not unsupported and reason is None, "reason": reason, "warnings": warnings,
                "drift": None if drift is None else {"in_code_only": drift.in_code_only, "in_help_only": drift.in_help_only},
                "note": None if tree is not None else "no tree.json: run `cli_discover.py tree` first; the flags are not compared with the help"}
    write_json_atomic(ctx.cli_dir / "flags.json", importkit.mask_parsed(document, root))
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "failed" if failed else "ran", "exit": 4 if failed else 0, "results": len(hits), "seconds": 0,
                                         **({"error": failed[0]} if failed else {})}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(ctx.cli_dir / "flags.json"), "flags": len(code_flags), "unsupported": unsupported, "failed": failed,
                                 "complete": document["complete"], "reason": reason, "warnings": warnings, "drift": document["drift"]}) + "\n")
    return 4 if failed else 0


def cmd_show(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    try:
        doc = read_tree(run_dir)
    except ValueError as exc:
        raise Stop(5, plain_text(str(exc), 200))
    if doc is None:
        raise Stop(4, "the run has no tree.json: run cli_discover.py tree first")
    if args.json:
        sys.stdout.write(json.dumps(doc, indent=2) + "\n")
        return 0
    for node in doc["nodes"]:
        if not isinstance(node, dict):
            continue
        words = " ".join(termtext.visible(str(w)) for w in node.get("path", [])) or "(root)"
        shown = ",".join(termtext.visible(str(n)) for f in node.get("flags", []) if isinstance(f, dict) for n in f.get("names", [])[:1])
        sys.stdout.write("%-40s %-7s %s%s\n" % (words[:40], termtext.visible(str(node.get("how")))[:7], "hidden " if node.get("hidden") else "", shown[:100]))
        for note in node.get("notes", []):
            sys.stdout.write("    note: %s\n" % termtext.visible(str(note))[:200])
    sys.stdout.write("%d nodes, complete: %s\n" % (len(doc["nodes"]), "yes" if doc.get("complete") is True else "NO (read the notes)"))
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cli_discover.py", allow_abbrev=False, description="Discover every command and flag of the CLI under test: shipped artefacts, framework probes, --help, parser source.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("tree", help="write runs/<run>/cli/tree.json", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", metavar="cli:NAME", help="the cli target of the confirmed scope (default: the only one)")
    p.add_argument("--framework", metavar="NAME", help="the CLI framework detect.py named (one of detect.CLI_DISCOVERY); without it the CLI is read from --help only")
    p.add_argument("--depth", type=int, help="how deep to go (default and most: %d)" % MAX_DEPTH)
    p.add_argument("--no-probe", action="store_true", help="no completion probe: shipped artefacts and --help only")
    p.add_argument("--flow", help="the flow whose approval a production action needs")
    p.add_argument("--dry-run", action="store_true", help="print the guard commands of the root (one JSON list per line) and run nothing")
    p.set_defaults(func=cmd_tree)
    p = sub.add_parser("flags", help="read the flags declared in code with ast-grep and compare them with the help", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--source", required=True, metavar="DIR", help="a folder of the project under test")
    p.add_argument("--framework", metavar="NAME", help="the CLI framework: it picks the rule (argparse, cobra, commander); another one is reported as unsupported")
    p.add_argument("--dry-run", action="store_true", help="print the ast-grep commands and run nothing")
    p.set_defaults(func=cmd_flags)
    p = sub.add_parser("show", help="print the tree of a run", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_show)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {target_run.Refused: 4, target_run.StartFailed: 4})


if __name__ == "__main__":
    sys.exit(main())
