"""Framework seam tests for a Telegram bot, generated from fixed templates: layer 1 of the Telegram surface (no network, no Telegram account).

    tg_gen.py generate --run R --framework grammy|aiogram|python-telegram-bot|telegraf --case CASE [--case CASE ...] --out DIR [--values FILE]

`CASE` is one of `handler-smoke callback-data-length stars-precheckout stars-successful-payment webhook-secret-config`. Each case becomes one test file that feeds synthetic updates to the
project's own bot object in the bot's own process and records every Bot API call the bot makes (a grammY transformer, a generated aiogram `BaseSession`, a python-telegram-bot
`BaseRequest`, a Telegraf `callApi` stub). Nothing is sent to a server and no token is read: the file carries a fake token that is visibly fake and not token-shaped.
`tg_cmd.py seams` runs the files in the bot's own runner; `codify.py` copies the ones that passed into the project's test folder.

**A generated file is code the user runs, so no template is filled with free text.** A template holds structure only. A value that comes from the project, the run, the scope, a fixture or a bot's
output enters a file in exactly one way: as a literal that `json.dumps` made, at the one `{{NAME}}` place of the template that is meant for it (valid in TypeScript and in Python alike). Names of
variables, functions, imports and paths come only from the template, never from a value. A value that is not text of the allowed kind (a NUL, CR, LF, U+2028, U+2029, U+0085 or any other control,
format, surrogate, private-use, unassigned or line-separator character), is too long, is not the type its place wants, or holds the production Bot API host, drops the case, and a note says why.
The substitution runs once over the template: a value that holds `{{NAME}}` is never expanded again.

`generate(framework, case, values=None)` is the pure function (relative path to text); `build` also returns the notes and the effective values. Exit codes of the command: 0 written, 2 usage,
4 a case was dropped (nothing was written for it), 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ast
import functools
import json
import os
import re
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import cmdkit  # noqa: E402
import importkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
from common import paths  # noqa: E402
from masking import plain_text  # noqa: E402
import tg_relay  # noqa: E402

SURFACE = "telegram"
FRAMEWORKS = ("grammy", "aiogram", "python-telegram-bot", "telegraf")
CASES = ("handler-smoke", "callback-data-length", "stars-precheckout", "stars-successful-payment", "webhook-secret-config")
ASSETS = _HERE.parent / "assets" / "telegram" / "templates"
TEMPLATE_FILES = {"grammy": "grammy.test.ts.tmpl", "aiogram": "aiogram_test.py.tmpl", "python-telegram-bot": "ptb_test.py.tmpl", "telegraf": "telegraf.test.ts.tmpl"}
LANGUAGE = {"grammy": "ts", "telegraf": "ts", "aiogram": "py", "python-telegram-bot": "py"}
SHORT = {"grammy": "grammy", "telegraf": "telegraf", "aiogram": "aiogram", "python-telegram-bot": "ptb"}
PY_DIR = "tests/deep_qa"                    # where codify.py puts a Python test file in the project (the folder the MCP tests use)
TS_DIR = "tests/deep-qa"
RUN_ENV_MODULE = "QA_BOT_MODULE"            # the one environment variable a generated test reads: the path of the project's bot module (never a token)
MODULE_MOUNT = "/project"
FAKE_TOKEN = "111111:fake-test-token"       # visibly fake, short, low entropy: not token-shaped, so no scrubber is asked to excuse it
PINS = {"bot_api": "10.5", "grammy": "1.48.0", "aiogram": "3.34.0", "python-telegram-bot": "22.8", "telegraf": "4.16.3"}
MAX_VALUES_BYTES = 16 * 1024
MAX_TEMPLATE_BYTES = 256 * 1024

# the sections each case is made of, after the harness
CASE_SECTIONS = {
    "handler-smoke": ("case handler-smoke",),
    "callback-data-length": ("case callback-data-length",),
    "stars-precheckout": ("stars", "case stars-precheckout"),
    "stars-successful-payment": ("stars", "case stars-successful-payment"),
    "webhook-secret-config": ("case webhook-secret-config",),
}
# the tests of each case: the ids are the names a seam run reports (a TypeScript title as it is, a Python function `test_<id with _>`). `stars-*` ids are the oracles of PF-20.
TEST_IDS = {
    "handler-smoke": ("handler-answers",),
    "callback-data-length": ("callback-data-bytes",),
    "stars-precheckout": ("stars-answers-in-time", "stars-rejects-mismatch"),
    "stars-successful-payment": ("stars-delivers-only-on-payment", "stars-idempotent-charge", "stars-refund-pair", "stars-foreign-payer", "stars-paysupport"),
    "webhook-secret-config": ("webhook-unset-default", "webhook-secret-enforced"),
}
STARS_BEHAVIOURS = TEST_IDS["stars-precheckout"] + TEST_IDS["stars-successful-payment"]      # the seven behaviours of a Stars payment
REFERENCE_CASES = ("webhook-secret-config",)          # a failure here is the pinned framework changing (refresh `references/frameworks.md`), not a defect of the project

# the values a template may be given. name -> (kind, default, low, high); `str` is text of 1..high characters, `optstr` may be None, `env` an environment-variable name
VALUE_SPECS: Dict[str, Tuple[str, Any, int, int]] = {
    "bot_env": ("env", "BOT_TOKEN", 0, 0),
    "user_id": ("int", 424242, 1, 2 ** 52),
    "other_user_id": ("int", 535353, 1, 2 ** 52),
    "username": ("str", "qa_user", 1, 64),
    "start_text": ("str", "/start", 1, 256),
    "menu_text": ("str", "/start", 1, 256),
    "buy_text": ("str", "/buy", 1, 256),
    "expect_text": ("optstr", None, 1, 256),
    "delivery_marker": ("optstr", None, 1, 256),
    "refund_text": ("optstr", "/refund", 1, 256),
    "payload": ("optstr", None, 1, 128),
    "amount": ("optint", None, 1, 100000),
    "charge_id": ("str", "tg-charge-test", 1, 64),
}
_UNWRITABLE = frozenset(("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))        # control, format, surrogate, private use, unassigned, line and paragraph separators
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
_OPENING_RE = re.compile(r"\{\{")
_BEGIN_RE = re.compile(r"^(?://|#)@@ begin (.+)$")
_END_RE = re.compile(r"^(?://|#)@@ end (.+)$")
_PRODUCTION_HOST = "api.telegram.org"
_IPV4_RE = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])")
# the only two spellings of the real host a generated file may carry: the test-environment forms of python-telegram-bot (`references/frameworks.md`)
_TEST_ENV_FORMS = ("https://api.telegram.org/bot{token}/test", "https://api.telegram.org/file/bot{token}/test")
# a generated seam test opens no connection of its own: these are what would
_NETWORK_RE = re.compile(r"\bfetch\(|XMLHttpRequest|WebSocket|\bhttps?\.(?:request|get)\(|net\.(?:connect|createConnection)|\bsocket\b|urllib|\brequests\.|aiohttp\.ClientSession|\bhttpx\b|http\.client|subprocess|child_process|\bspawn\(|\bexec\(")


class TemplateError(Exception):
    """A template of the plugin that is not what the generator needs: a bug of the plugin, never of the project."""


@dataclass
class Generated:
    """What `build` made: the files (relative path to text; empty when the case was dropped), why a case was dropped or a value ignored, the values used and the test ids the file holds."""
    files: Dict[str, str] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    values: Dict[str, Any] = field(default_factory=dict)
    tests: Tuple[str, ...] = ()


# ---------------------------------------------------------------- names

def check_names(framework: object, case: object) -> Tuple[str, str]:
    if framework not in FRAMEWORKS:
        raise ValueError("framework is one of %s" % ", ".join(FRAMEWORKS))
    if case not in CASES:
        raise ValueError("case is one of %s" % ", ".join(CASES))
    return str(framework), str(case)


def file_name(framework: str, case: str) -> str:
    """The name of the generated file: a fixed set, never built from a value."""
    check_names(framework, case)
    if LANGUAGE[framework] == "ts":
        return "tg-%s-%s.test.ts" % (SHORT[framework], case)
    return "test_tg_%s_%s.py" % (SHORT[framework], case.replace("-", "_"))


def destination(framework: str, case: str) -> str:
    """Where `codify.py` puts the file in the project: below the project's own test folder (`tests/deep_qa/` for Python, `tests/deep-qa/` for TypeScript)."""
    return "%s/%s" % (PY_DIR if LANGUAGE[framework] == "py" else TS_DIR, file_name(framework, case))


def test_name(framework: str, test_id: str) -> str:
    """The name a test of `test_id` has in a JUnit report: the id for a TypeScript test, `test_<id with underscores>` for a Python one."""
    check_names(framework, "handler-smoke")
    return test_id if LANGUAGE[framework] == "ts" else "test_" + test_id.replace("-", "_")


def oracle_of(test_id: str) -> str:
    """The oracle name `tg_results` reads (PF-20): `stars-*` for a Stars behaviour, `tg-seam-failure` for every other test of a seam run."""
    return test_id if test_id in STARS_BEHAVIOURS else "tg-seam-failure"


def case_of(test_id: str) -> Optional[str]:
    for case, ids in TEST_IDS.items():
        if test_id in ids:
            return case
    return None


# ---------------------------------------------------------------- values

def _writable(text: str) -> bool:
    return all(unicodedata.category(ch) not in _UNWRITABLE for ch in text)


def check_values(values: Optional[Mapping[str, Any]]) -> Tuple[Dict[str, Any], List[Tuple[Tuple[str, ...], str]]]:
    """`(effective values, problems)`: every key of `VALUE_SPECS` with the given value or its default. A problem is `(the keys it is about, the text)` and names the key and the rule, never the value; a
    problem with no key (an unknown key, values that are no mapping) applies to every case, one with keys only to a case whose template uses one of them. A value is refused when the type is wrong, the
    text is too short or too long, it holds a character that cannot stand in a source file, or it names the production Bot API host."""
    problems: List[Tuple[Tuple[str, ...], str]] = []
    given: Mapping[str, Any] = values if values is not None else {}
    if not isinstance(given, Mapping):
        return {}, [((), "values is a mapping of names to values")]
    out: Dict[str, Any] = {key: spec[1] for key, spec in VALUE_SPECS.items()}
    for key, value in given.items():
        spec = VALUE_SPECS.get(key) if isinstance(key, str) else None
        if spec is None:
            problems.append(((), "%s is not a value a test takes" % plain_text(str(key), 40)))
            continue
        kind, _default, low, high = spec
        if value is None and kind in ("optstr", "optint"):
            out[key] = None
            continue
        if kind == "env":
            try:
                found = tg_relay.check_env_name(value)
            except ValueError:
                problems.append(((key,), "%s is not a plain environment variable name" % key))
                continue
            if found == RUN_ENV_MODULE:
                problems.append(((key,), "%s cannot be %s: that variable names the bot module" % (key, RUN_ENV_MODULE)))
            else:
                out[key] = found
            continue
        if kind in ("int", "optint"):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                problems.append(((key,), "%s is a whole number from %d to %d" % (key, low, high)))
            else:
                out[key] = value
            continue
        if not isinstance(value, str) or not low <= len(value) <= high:
            problems.append(((key,), "%s is text of %d to %d characters" % (key, low, high)))
        elif not _writable(value):
            problems.append(((key,), "%s holds a control, format, line-separator or other character that cannot stand in a source file" % key))
        elif _PRODUCTION_HOST in value.lower():
            problems.append(((key,), "%s names the production Bot API host" % key))
        elif key == "payload" and len(value.encode("utf-8")) > 128:
            problems.append(((key,), "payload is at most 128 bytes"))
        else:
            out[key] = value
    if (out["payload"] is None) != (out["amount"] is None):
        problems.append((("payload", "amount"), "payload and amount are given together or not at all"))
    if out["user_id"] == out["other_user_id"]:
        problems.append((("user_id", "other_user_id"), "user_id and other_user_id are two different users"))
    return out, problems


def literal(language: str, value: Any) -> str:
    """The one way a value reaches a file: a JSON literal (`json.dumps`), which TypeScript and Python both read. `None` is `null` or `None`; a number is its digits."""
    if value is None:
        return "null" if language == "ts" else "None"
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("a value is text or a whole number")
    return json.dumps(value, ensure_ascii=False)


# ---------------------------------------------------------------- templates

def _template_text(framework: str) -> str:
    path = ASSETS / TEMPLATE_FILES[framework]
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise TemplateError("the template of %s is missing" % framework) from exc
    try:
        data = os.read(fd, MAX_TEMPLATE_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_TEMPLATE_BYTES:
        raise TemplateError("the template of %s is too large" % framework)
    return data.decode("utf-8")


def sections(framework: str) -> Dict[str, str]:
    """The named sections of a template (`//@@ begin NAME` ... `//@@ end NAME`, `#@@` in Python), the marker lines left out. TemplateError for a section that is not closed or is nested."""
    return dict(_sections_of(framework, _template_text(framework)))


@functools.lru_cache(maxsize=64)
def _sections_of(framework: str, text: str) -> Tuple[Tuple[str, str], ...]:
    found: Dict[str, List[str]] = {}
    current: Optional[str] = None
    for line in text.split("\n"):
        begin, end = _BEGIN_RE.match(line), _END_RE.match(line)
        if begin:
            if current is not None or begin.group(1) in found:
                raise TemplateError("section %s of the %s template begins inside another or twice" % (begin.group(1), framework))
            current = begin.group(1)
            found[current] = []
        elif end:
            if current != end.group(1):
                raise TemplateError("section %s of the %s template ends where %s is open" % (end.group(1), framework, current))
            current = None
        elif current is not None:
            found[current].append(line)
        elif line.strip():
            raise TemplateError("the %s template holds text outside a section" % framework)
    if current is not None:
        raise TemplateError("section %s of the %s template is not closed" % (current, framework))
    return tuple((name, "\n".join(body).strip("\n") + "\n") for name, body in found.items())


def structure(framework: str, case: str) -> str:
    """The template text of one case, before any value: header, harness and the case's sections. Held to the template rules: every `{{...}}` is a known placeholder, nothing opens a connection."""
    check_names(framework, case)
    return _structure_of(framework, case, _template_text(framework))


@functools.lru_cache(maxsize=256)
def _structure_of(framework: str, case: str, template: str) -> str:
    parts = dict(_sections_of(framework, template))
    wanted = ["header", "harness"] + list(CASE_SECTIONS[case])
    missing = [name for name in wanted if name not in parts]
    if missing:
        raise TemplateError("the %s template has no section %s" % (framework, ", ".join(missing)))
    text = "\n".join(parts[name] for name in wanted)
    for found in _PLACEHOLDER_RE.finditer(text):
        if found.group(1).lower() not in VALUE_SPECS:
            raise TemplateError("the %s template names a placeholder that is no value: %s" % (framework, found.group(1)))
    if _OPENING_RE.search(_PLACEHOLDER_RE.sub("", text)):
        raise TemplateError("the %s template holds a `{{` that is not a placeholder" % framework)
    if _NETWORK_RE.search(text):
        raise TemplateError("the %s template opens a connection or starts a process" % framework)
    return text


def check_no_production_root(text: str) -> None:
    """ValueError when `text` names the real Bot API host anywhere except the two test-environment spellings (`_TEST_ENV_FORMS`) or sets a production environment option. A generated file is for the test
    environment only."""
    rest = text
    for form in _TEST_ENV_FORMS:                                     # a form counts only when its string ends right after it: `.../testx` and `.../test/../x` are other URLs
        rest = re.sub(re.escape(form) + r"(?=[\"'])", "", rest)
    if _PRODUCTION_HOST in rest.lower() or re.search(r"environment\s*:\s*[\"']prod[\"']|testEnv\s*:\s*false", rest):
        raise ValueError("a generated test names the production Bot API: only the test environment is allowed")
    if _IPV4_RE.search(text):
        raise ValueError("a generated test holds an IPv4 address: it reaches nothing by address")


def build(framework: str, case: str, values: Optional[Mapping[str, Any]] = None) -> Generated:
    """One generated test file for `case` on `framework`. ValueError for a framework or case that does not exist; a value that cannot be emitted drops the case (empty `files`, the reason in `notes`)."""
    check_names(framework, case)
    effective, found = check_values(values)
    language = LANGUAGE[framework]
    template = structure(framework, case)
    used = {name.lower() for name in _PLACEHOLDER_RE.findall(template)}
    problems = [text for keys, text in found if not keys or used & set(keys)]            # a bad value drops the cases that use it, not the others
    if problems:
        return Generated(notes=["the case %s was not written: %s" % (case, "; ".join(problems))])
    names = {key: effective[key] for key in VALUE_SPECS}

    def fill(found: "re.Match[str]") -> str:
        return literal(language, names[found.group(1).lower()])

    text = _PLACEHOLDER_RE.sub(fill, template)               # one pass: what a value holds is never read as a placeholder
    try:
        check_no_production_root(text)
    except ValueError as exc:
        return Generated(notes=["the case %s was not written: %s" % (case, exc)])
    if language == "py":
        try:
            ast.parse(text)
        except SyntaxError as exc:
            raise TemplateError("the %s template makes invalid Python (line %s)" % (framework, exc.lineno)) from exc
    return Generated(files={file_name(framework, case): text}, notes=[], values=effective, tests=TEST_IDS[case])


def generate(framework: str, case: str, values: Optional[Mapping[str, Any]] = None) -> Dict[str, str]:
    """Relative path to text of the file for `case` on `framework` (empty when a value dropped the case: `build` says why)."""
    return build(framework, case, values).files


# ---------------------------------------------------------------- the command

def _read_values(root: Path, value: Optional[str]) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    path = cmdkit.file_arg(root, value, "--values", MAX_VALUES_BYTES)

    def pairs(items: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
        found: Dict[str, Any] = {}
        for key, item in items:
            if key in found:
                raise ValueError("duplicate key")
            found[key] = item
        return found

    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs, parse_constant=lambda name: (_ for _ in ()).throw(ValueError(name)))
    except (ValueError, UnicodeError):
        raise Stop(2, "--values is not a JSON object with distinct keys")
    if not isinstance(data, dict):
        raise Stop(2, "--values is a JSON object")
    return data


def write_files(out: Path, files: Mapping[str, str]) -> None:
    """The files into `out` (made 0700 if it is not there), each new, never over a file or through a link."""
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = os.open(str(out), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fchmod(folder, 0o700)                                     # a folder that was there with a wider mode is narrowed, as `mkdir` alone would not
        for name, text in files.items():
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=folder)
            try:
                view = memoryview(text.encode("utf-8"))
                while view:
                    view = view[os.write(fd, view):]
            finally:
                os.close(fd)
    finally:
        os.close(folder)


def out_folder(root: Path, run_id: str, value: str) -> Path:
    """`--out`: a folder below `runs/<run>/telegram/` named relative to it with plain parts, no link on the way (a generated file is never written outside the run's own surface folder)."""
    run_dir = cmdkit.need_run(root, run_id)
    parts = value.split("/") if isinstance(value, str) else []
    if not parts or len(value) > 120 or any(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", part) is None or part in (".", "..") for part in parts):
        raise Stop(2, "--out is a folder below runs/<run>/%s/ with plain names: %s" % (SURFACE, plain_text(str(value), 60)))
    base = run_dir / SURFACE
    current = run_dir
    for part in [SURFACE] + parts:
        current = current / part
        try:
            there = importkit.present(current)
        except importkit.Skip as exc:
            raise Stop(2, "--out cannot be checked on the way (%s): nothing is written" % plain_text(str(exc), 120))
        if there and (os.path.islink(str(current)) or not stat.S_ISDIR(os.lstat(str(current)).st_mode)):
            raise Stop(2, "--out has a link or a file on the way")
    return base / "/".join(parts)


def cmd_generate(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    del environ
    values = _read_values(root, args.values)
    cases = list(dict.fromkeys(args.case))
    out = out_folder(root, args.run, args.out)
    made: Dict[str, str] = {}
    dropped = 0
    for case in cases:
        built = build(args.framework, case, values)
        for note in built.notes:
            warn(note)
        dropped += 0 if built.files else 1
        made.update(built.files)
    if made and not args.dry_run:
        try:
            write_files(out, made)
        except FileExistsError:
            raise Stop(4, "a file of the same name is already in %s: choose another --out" % plain_text(args.out, 60))
    sys.stdout.write(json.dumps({"tool": "tg-gen", "framework": args.framework, "out": str(out), "files": sorted(made), "dropped": dropped, "dry_run": bool(args.dry_run)}) + "\n")
    return 4 if dropped else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_gen.py", allow_abbrev=False, description="Generate the framework seam tests of a Telegram bot from fixed templates.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("generate", help="write the test file of each --case into --out", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--framework", required=True, choices=FRAMEWORKS)
    p.add_argument("--case", required=True, action="append", choices=CASES, help="a case; repeat the option for more")
    p.add_argument("--out", required=True, metavar="DIR", help="a folder below runs/<run>/telegram/")
    p.add_argument("--values", metavar="FILE", help="a JSON file of the project with the values a test takes (%s)" % ", ".join(sorted(VALUE_SPECS)))
    p.add_argument("--dry-run", action="store_true", help="check and report; write nothing")
    p.set_defaults(func=cmd_generate)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {TemplateError: 5})


if __name__ == "__main__":
    sys.exit(main())
