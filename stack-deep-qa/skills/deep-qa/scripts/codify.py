"""Regression tests from a run: the flows that passed become the project's own tests, on a local branch.

`plan` lists what would be copied (and, for an MCP server, what it generates: see below): the Playwright specs of passed web flows (with the helpers they import from `specs/`, those
helpers import in turn, and the fixture and the policy file, so the layout is kept and `../deep-qa-fixture` still resolves) into `<test dir>/deep-qa/`, the
Hurl files that ran (the copy `api_cmd.py hurl --file` kept in `api/hurl/<n>/in/<name>`, when the newest report that names the file says `success: true`) into `tests/hurl/deep-qa/`, and the Maestro flows of Android and iOS whose newest JUnit
case passed into `.maestro/deep-qa/` (with the subflows they run). What is copied is what ran: the private copy of the flows that `maestro_cmd.py test`
kept next to the report that passed them (`mobile/maestro/<n>/flows/`), read the way `maestro_cmd.Snapshot` reads it and checked again with
`maestro_cmd.check_flow`; a flow file of `mobile/flows/` that has changed since is refused ("edited since its run"). A flow that fails the check stays out,
and the plan's `refused` says why. `write` needs `--yes`, which the
agent passes only after the human agreed. It checks everything first, then creates the branch `deep-qa/<run>` in a
git worktree under `.deep-qa/codify/<run>`, copies the files (never over a file the project already has, never a
link, never a file that `refusal` turns down: a real secret, not a code shape; `plan` lists those under `refused` and `write` writes the rest), commits, and logs `test.generated` once per test file. It never pushes, fetches,
resets or checks out anything in the main worktree, and never touches `package.json`: the human adds the dev
dependencies it prints. MCP: for the server of a run that has an inventory, `plan` generates `tests/deep_qa/test_mcp_<name>.py` (a Python server: the SDK client in memory, `pytest-asyncio`) or
`tests/deep-qa/mcp-<name>.test.ts` (a TypeScript one: `createMcpHandler` and a fetch-overriding `StreamableHTTPClientTransport`, vitest) with a `tools/list` hash snapshot, a plain and a wrong-typed call
per tool and a negative test for each confirmed probe finding (`mcp_codify.py`); a server in another language is listed under `mcp.unsupported` with the reason and nothing is written for it. The file
carries the spec revision of the run and its dev dependencies with their pinned versions, which `dev_dependencies` prints too. CLI: for a run of the CLI whose expectation held (a `cli/runs/<n>.json` whose `expect` equals its
exit, benign input, the same exit in every record of the command) and for a terminal session whose steps all passed (the tui-test driver), `plan` generates `tests/bats/deep-qa/<name>.bats` (`bats_text`: a `@test` that
`run`s the argv and asserts the exit and the output, or the tui-test commands of the session) into `runs/<run>/cli/bats/candidates/`; **every value is written as one single-quoted shell word or the case is dropped with a note**
(`shell_word`: no NUL, newline, other control, format or line-separator character), names are letters, digits and `._-`. A file goes into `files` only after `cli_cmd.py regress` ran it in the runner and the newest
result that names it says it passed, with the SHA-256 that was generated (`_passed_bats`, as `_passed_hurl` does for Hurl); `plan["bats"]` lists what is staged, passed, not passed and dropped. The files print the pinned
bats trio (nothing is vendored into the project); `BATS_LIB_PATH` names where the libraries are. Telegram: for a bot whose framework seam tests `tg_cmd.py seams` ran (`runs/<run>/telegram/seams/<n>/result.json`), `plan`
regenerates each file from its fixed template and the values that run kept (`tg_gen.build`: every value a JSON literal, no free text) and copies it into the project's own test folder (`tests/deep_qa/test_tg_<framework>_<case>.py`
or `tests/deep-qa/tg-<framework>-<case>.test.ts`) **only when the newest result that names it says it passed and the SHA-256 it ran is the one regenerated now**; the dev dependency (pytest, or Node 22.18 or later) is
printed in `dev_dependencies` and nothing is vendored. A file that did not pass, a template that changed since the run and a result that cannot be read are listed in `plan["telegram"]`. A web flow with no `spec` takes `specs/<flow id>.spec.ts` (the runner's rule, `web_spec`) and is copied only when its newest `web/project/results/<flow>-<n>.json` passed; `plan["web"]["not_passed"]` lists the others. Beside the copied tests `write` also adds two generated files, both checked like every copied file and never over a file the project has: `<test dir>/deep-qa/playwright.deep-qa.config.ts` (when a spec is copied) and `deep-qa/RUNNING.md`
(how to run the branch, from what the run recorded: names only). `plan["web"]["smoke"]` lists the copied specs with no assertion, and `write` warns on standard error (and in `warnings`) when several MCP frameworks were found and `--mcp-framework` was not given. `--dir DIR` (`plan` and `write`)
reads a run pulled back from a leased machine (checked as `pilot.py --dir` is; never written; no ledger entry, `.deep-qa/codify/<run>.json` records the files instead), and `--mcp-framework NAME` names the MCP framework of a project that holds several.
Exit codes: 0 ok, 1 git or the ledger failed after the checks (branch and worktree stay),
2 usage, 3 needs `--yes`, 4 refused or nothing to codify, 5 unreadable state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import math
import os
import posixpath
import re
import shlex
import stat
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

_HERE = str(Path(__file__).resolve().parent)
_WEBQA = str(Path(__file__).resolve().parents[2] / "web-qa" / "scripts")
_APIQA = str(Path(__file__).resolve().parents[2] / "api-qa" / "scripts")
_MOBQA = str(Path(__file__).resolve().parents[2] / "mobile-qa" / "scripts")
_MCPQA = str(Path(__file__).resolve().parents[2] / "mcp-qa" / "scripts")
_CLIQA = str(Path(__file__).resolve().parents[2] / "cli-qa" / "scripts")
_TGQA = str(Path(__file__).resolve().parents[2] / "telegram-qa" / "scripts")
for _folder in (_HERE, _WEBQA, _APIQA, _MOBQA, _MCPQA, _CLIQA, _TGQA):
    if _folder not in sys.path:
        sys.path.insert(0, _folder)

import api_cmd  # noqa: E402
import app_model  # noqa: E402
import build_app  # noqa: E402
import cli_results  # noqa: E402
import cmdkit  # noqa: E402
import flows  # noqa: E402
import importkit  # noqa: E402
import maestro_cmd  # noqa: E402
import mcp_codify  # noqa: E402
import mobile_results  # noqa: E402
import pilot  # noqa: E402
import provision  # noqa: E402
import pw_project  # noqa: E402
import sandbox  # noqa: E402
import target_run  # noqa: E402
import tui_cmd  # noqa: E402
from app_model import Exit  # noqa: E402
import common  # noqa: E402
import ledger  # noqa: E402
from common import guard_argv, paths, read_bounded_json, read_logins, write_json_atomic  # noqa: E402
from masking import SENSITIVE_NAME_RE, mask_text, mask_text_keep_refs, plain_text  # noqa: E402
import secret_file  # noqa: E402
import secrets_scrub  # noqa: E402
import tg_gen  # noqa: E402

BRANCH_PREFIX = "deep-qa/"
HURL_DIR = "tests/hurl/deep-qa"
MAESTRO_DIR = ".maestro/deep-qa"
BATS_DIR = "tests/bats/deep-qa"         # the bats regression files of CLI runs and terminal sessions (written by `bats_text`, run by `cli_cmd.py regress`)
MAESTRO_RUNS = "mobile/maestro"         # `maestro_cmd.py test` writes runs/<run>/mobile/maestro/<n>/report.xml
MAESTRO_FLOWS = "mobile/flows"
MCP_DIR = "mcp"                         # runs/<run>/mcp/ is where `mcp_cmd.py` and `mcp_probe.py` leave their files
MCP_GENERATED = "mcp/codify"            # the generated MCP test files, written into the run folder at `plan` so that `write` reads and checks them like any other source
MCP_DESTINATIONS = (mcp_codify.PY_DIR + "/", mcp_codify.TS_DIR + "/")      # where they land in the project: tests/deep_qa/test_mcp_<name>.py and tests/deep-qa/mcp-<name>.test.ts
DEFAULT_TEST_DIR = "e2e"
MAX_FILE_BYTES = 1048576
MAX_CONFIG_BYTES = 256 * 1024
MAX_REPORT_BYTES = 16 * 1024 * 1024
MAX_REPORT_DEPTH = 64
MAX_REPORTS = 1000
MAX_FILES = 200
STATE_FOLDER = ".deep-qa/codify"
RECORD_SCHEMA = "deep-qa/codify-record@1"     # `.deep-qa/codify/<run>.json`: what `write --dir` leaves instead of a ledger entry
FIXTURE = "deep-qa-fixture.ts"
POLICY = "policy.ts"
PROJECT = "web/project"
WEB_RESULTS = PROJECT + "/results"       # `pw_project.py test` writes results/<flow>-<n>.json, one Playwright JSON report per attempt
MAX_WEB_REPORT_BYTES = 32 * 1024 * 1024  # the bound `pw_results.py` reads a report with
MAX_WEB_TESTS = 5000
CONFIG_NAMES = ("playwright.config.ts", "playwright.config.js", "playwright.config.mjs", "playwright.config.cjs")
PINNED = ("@playwright/test", "@axe-core/playwright")
COMMIT_MESSAGE = "test(deep-qa): regression tests from run %s"
COMPANION_STAGED = "codify"             # runs/<run>/codify/: the files `plan` generates for the branch itself (the Playwright config, RUNNING.md), staged like the MCP files so that `write` reads and checks them like any other source
CONFIG_NAME = "playwright.deep-qa.config.ts"
RUNNING_DST = "deep-qa/RUNNING.md"

SPEC_NOTE = "spec_files"                 # the key of the ledger note that `pw_project.py test` writes before it runs a spec: `{path below web/project: SHA-256}` for the spec and every helper its pre-run scan read
MAX_LEDGER_BYTES = 64 * 1024 * 1024      # a ledger larger than this is not read for the digests of the specs
_DIGEST_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
NO_DIGEST = "no digest of the passing run: the ledger of the run holds no `%s` note of the web surface that names it, so nothing says this is the file that passed" % SPEC_NOTE
EDITED_SINCE = "edited since its run: the file in the run folder is not the file that passed"

RUNNER = provision.RUNNER          # patchable, as in sandbox.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)
FLOW_READ = None                   # a test's reader of a Maestro flow file (its YAML documents); None is the pinned yq, as `maestro_cmd` reads it

_TEST_DIR_RE = re.compile(r"testDir\s*:\s*['\"]([^'\"]+)['\"]")
_HURL_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,94}\.hurl", re.ASCII)
_REQUIRE_TRUE = "export const REQUIRE_POLICY = true"
_REQUIRE_FALSE = "export const REQUIRE_POLICY = false"


# ---------------------------------------------------------------- small helpers

def _say(obj: object) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


GIT_OPTIONS = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")      # the repository's own hooks and fsmonitor command belong to the project, not to this script: none of them runs


def _git(root: Path, *args: str, timeout: float = 120.0) -> Tuple[int, str, str]:
    """One git command in `root`, with the hooks and the fsmonitor command of the repository and of the user's own configuration turned off (`GIT_OPTIONS`)."""
    return RUNNER(["git", *GIT_OPTIONS, *args], cwd=str(root), timeout=timeout)


def _warn(text: str) -> None:
    """One warning line on stderr (standard output is the JSON the caller reads)."""
    sys.stderr.write("codify: warning: %s\n" % mask_text(text)[:600])


def _brief(text: str) -> str:
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return mask_text(first)[:300]


def _clean_rel(value: object) -> bool:
    """Whether `value` is a relative path that stays where it starts: no empty, `.` or `..` part, no leading `/`,
    backslash, colon or control character. Run files are untrusted input; flows.json is not validated on load."""
    return (isinstance(value, str) and 0 < len(value) <= 400 and not value.startswith("/") and "\\" not in value
            and ":" not in value and not any(ord(c) < 32 or ord(c) == 127 for c in value)
            and all(part not in ("", ".", "..") for part in value.split("/"))
            and posixpath.normpath(value) == value)


def _there(path: Path) -> bool:
    """Whether something (a link included) stands at `path`. Exit 4 when that cannot be said (a folder on the way that cannot be searched, a name that is too long): `os.path.lexists` read
    those as "not there", and a folder that cannot be searched is not one that holds nothing."""
    try:
        return importkit.present(path)
    except importkit.Skip as exc:
        raise Exit(4, "%s %s: nothing is written" % (plain_text(path.name, 60), exc))


def _regular(base: Path, rel: str) -> Optional[Path]:
    """`base/rel` when `base`, every folder on the way and the file itself are real (no link), else None."""
    if not _clean_rel(rel):
        return None
    try:
        if not stat.S_ISDIR(os.lstat(str(base)).st_mode):
            return None
        current = Path(base)
        parts = rel.split("/")
        for index, part in enumerate(parts):
            current = current / part
            mode = os.lstat(str(current)).st_mode
            if stat.S_ISLNK(mode):
                return None
            if not (stat.S_ISREG(mode) if index == len(parts) - 1 else stat.S_ISDIR(mode)):
                return None
    except OSError:
        return None
    return current


def _listing(folder: Path) -> Optional[List[str]]:
    """The names in a real folder, sorted; None when it is missing, a link, or unreadable."""
    try:
        if not stat.S_ISDIR(os.lstat(str(folder)).st_mode):
            return None
        return sorted(os.listdir(str(folder)))
    except OSError:
        return None


# ---------------------------------------------------------------- the plan

def test_dir(root: Path) -> str:
    """The project's Playwright test folder, relative to `root`: `testDir` of the first config file, else `e2e`.
    An absolute value, one with `..`, `.` or empty parts, or one that is odd in any other way gives the default."""
    for name in CONFIG_NAMES:
        config = Path(root) / name
        if not config.is_file():
            continue
        try:
            with open(str(config), "rb") as handle:
                text = handle.read(MAX_CONFIG_BYTES).decode("utf-8", errors="replace")
        except OSError:
            return DEFAULT_TEST_DIR
        match = _TEST_DIR_RE.search(text)
        if match is None:
            return DEFAULT_TEST_DIR
        value = match.group(1)
        while value.startswith("./"):
            value = value[2:]
        value = value.rstrip("/")
        if (not value or len(value) > 200 or value.startswith("/") or "\\" in value or ":" in value
                or any(ord(c) < 32 or ord(c) == 127 for c in value)
                or any(part in ("", ".", "..") or part.lower() == ".git" for part in value.split("/"))):
            return DEFAULT_TEST_DIR
        return value
    return DEFAULT_TEST_DIR


def _hurl_name(value: object) -> Optional[str]:
    """The Hurl file name of a report entry's `filename` (`/in/<name>`), or None when it is not a plain `<name>.hurl`."""
    if not isinstance(value, str):
        return None
    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    return name if _HURL_NAME_RE.fullmatch(name) is not None and ".." not in name else None


def _copy_digest(run_dir: Path, rel: Optional[str]) -> Optional[str]:
    """The SHA-256 of a regular file of the run (at most `MAX_FILE_BYTES`), or None."""
    path = _regular(run_dir, rel) if rel is not None else None
    if path is None:
        return None
    try:
        with open(str(path), "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest() if len(data) <= MAX_FILE_BYTES else None


def _passed_hurl(run_dir: Path) -> Tuple[Dict[str, Tuple[bool, Optional[str], str]], int, List[str]]:
    """`({file name: (passed, the run's copy, where it should be)}, unusable, notes)` for every Hurl file that a `api_cmd.py hurl` run of this run named. Each `api/hurl/<n>/` is a run: `in/<name>` holds the checked bytes that ran and
    `report.json` what happened. The folders are consulted newest first (the highest integer folder) and the newest folder whose report names a file decides for it: `passed` is true when every entry of that name in
    that report says `success: true`, the copy is that folder's `in/<name>` (None when the folder kept none, or it is a link or too big: `_plan` refuses such a file, and never takes the file of `api/flows/` in its place,
    because that is not necessarily the file that ran) and the third item is where the copy should be (`api/hurl/<n>/in/<name>`). The login folders (`api/login/<n>/`) are never read. A folder with no readable report
    (a Hurl parse error leaves none) blocks only the names its own `in/` folder holds, because they might have failed there; an older pass does not decide for those, and every other name goes on to the older folders.
    A folder with neither a report nor a readable `in/` blocks nothing. Every folder without a usable report, and every entry that is not a plain file name, is counted in `unusable`. When an older folder holds a
    file of a decided name with other bytes, a note says that the newest one decides."""
    skipped = 0
    notes: List[str] = []
    folders = _listing(run_dir / "api" / "hurl") or []
    numbered = sorted((n for n in folders if re.fullmatch(r"[0-9]{1,9}", n)), key=int, reverse=True)
    skipped += len(folders) - len(numbered)
    decided: Dict[str, Tuple[bool, Optional[str], str]] = {}
    where: Dict[str, str] = {}                                  # name -> the folder that decided it
    digests: Dict[str, Optional[str]] = {}                      # name -> the SHA-256 of the copy of the deciding folder
    said: Set[str] = set()
    for count, number in enumerate(numbered):
        base = "api/hurl/%s" % number
        held = [n for n in (_listing(run_dir / "api" / "hurl" / number / "in") or []) if _hurl_name(n) == n]
        report = _regular(run_dir, base + "/report.json")
        document: object = None
        if report is not None and count < MAX_REPORTS:
            try:
                document = read_bounded_json(report, MAX_REPORT_BYTES, MAX_REPORT_DEPTH)
            except (ValueError, OSError, RecursionError):
                document = None
        if not isinstance(document, list):
            skipped += 1
            for name in held:
                if name not in decided:
                    decided[name] = (False, None, "%s/in/%s" % (base, name))
                    where[name] = number
                    digests[name] = None
            continue
        seen: Dict[str, bool] = {}
        for element in document[:MAX_REPORTS]:
            if not isinstance(element, dict) or not isinstance(element.get("filename"), str):
                continue
            name = _hurl_name(element["filename"])
            if name is None:
                skipped += 1
                continue
            if name not in decided:
                seen[name] = seen.get(name, True) and element.get("success") is True
        for name, ok in seen.items():
            expected = "%s/in/%s" % (base, name)
            digest = _copy_digest(run_dir, expected)                    # None for a copy that is missing, a link, too big or unreadable
            copy = expected if digest is not None else None
            decided[name] = (ok, copy, expected)
            where[name] = number
            digests[name] = digest
        for name in held:                                        # an older file of a decided name that is not the file that decided it
            if name in decided and where[name] != number and name not in said and digests.get(name) is not None:
                other = _copy_digest(run_dir, "%s/in/%s" % (base, name))
                if other is not None and other != digests[name]:
                    said.add(name)
                    if len(notes) < 20:
                        notes.append("%s: api/hurl/%s and api/hurl/%s hold different files of this name; the newest (api/hurl/%s) decides" % (name, where[name], number, where[name]))
    return decided, skipped, notes


def web_spec(flow: Mapping[str, Any]) -> str:
    """The spec that a web flow names: its own `spec`, else the conventional `specs/<flow id>.spec.ts`. This is the rule of the runner (`pw_project._spec_path`: `flow.get("spec") or "specs/%s.spec.ts" % flow["id"]`);
    a session that never passed `flows.py status --spec` still ran that file, so codify takes it the same way."""
    return flow.get("spec") or "specs/%s.spec.ts" % flow["id"]


def _playwright_verdict(document: object) -> Optional[str]:
    """None when a Playwright JSON report says every test passed, else why not: a report that is no report, one with no test, a test whose every result is not `passed` (a failed first attempt that passed on a retry
    is `flaky`, and a flaky test is not a pass), a skipped test, a run error, or a count of `unexpected`, `flaky` or `skipped` tests in `stats`."""
    if not isinstance(document, dict) or not isinstance(document.get("suites"), list):
        return "its newest result is not a Playwright report"
    stack: List[Tuple[object, int]] = [(suite, 0) for suite in reversed(document["suites"])]
    tests = 0
    while stack:
        suite, depth = stack.pop()
        if not isinstance(suite, dict) or depth > MAX_REPORT_DEPTH:
            return "its newest result is not a Playwright report"
        for spec in suite.get("specs") if isinstance(suite.get("specs"), list) else []:
            for test in spec.get("tests") if isinstance(spec, dict) and isinstance(spec.get("tests"), list) else []:
                tests += 1
                if tests > MAX_WEB_TESTS:
                    return "its newest result holds more than %d tests" % MAX_WEB_TESTS
                test = test if isinstance(test, dict) else {}
                statuses = [r.get("status") if isinstance(r, dict) else None for r in test["results"]] if isinstance(test.get("results"), list) else []
                bad = [status for status in statuses if status != "passed"]
                if not statuses or bad or test.get("status") in ("unexpected", "flaky", "skipped"):
                    word = bad[0] if bad else (test.get("status") or "no result")
                    return "its newest result has a test that did not pass (%s)" % plain_text(str(word), 20)
        for child in suite.get("suites") if isinstance(suite.get("suites"), list) else []:
            stack.append((child, depth + 1))
    if tests == 0:
        return "its newest result holds no test"
    if document.get("errors"):
        return "its newest result reports a run error"
    stats = document.get("stats")
    if isinstance(stats, dict):
        for key in ("unexpected", "flaky", "skipped"):
            count = stats.get(key)
            if isinstance(count, (int, float)) and not isinstance(count, bool) and count > 0:
                return "its newest result counts %d %s test(s)" % (int(count), key)
    return None


def _web_unproven(run_dir: Path, flow_id: str, names: Sequence[str]) -> Optional[str]:
    """None when the newest Playwright result of the flow says it passed, else why not. The newest is the highest `<n>` of `web/project/results/<flow>-<n>.json` (numbers are compared as numbers, and they do not have
    to start at 1: they continue across calls); a result that cannot be read (a link, too big, not JSON) is not a pass, and no older result decides in its place."""
    pattern = re.compile(re.escape(flow_id) + r"-([0-9]{1,9})\.json", re.ASCII)
    found = [(int(m.group(1)), n) for n in names for m in [pattern.fullmatch(n)] if m is not None]
    if not found:
        return "no result: %s/%s-<n>.json is not there, so nothing says the flow passed" % (WEB_RESULTS, plain_text(flow_id, 60))
    number, name = max(found)
    rel = "%s/%s" % (WEB_RESULTS, name)
    path = _regular(run_dir, rel)
    if path is None:
        return "its newest result (%s) is a link or not a regular file" % plain_text(rel, 100)
    try:
        document = read_bounded_json(path, MAX_WEB_REPORT_BYTES, MAX_REPORT_DEPTH)
    except (ValueError, OSError, RecursionError):
        return "its newest result (%s) cannot be read" % plain_text(rel, 100)
    return _playwright_verdict(document)


def _web_specs(run_dir: Path, document: dict) -> Tuple[List[str], List[Dict[str, str]]]:
    """`(specs, not_passed)`: the spec of every web flow whose status is `passed` and whose newest Playwright result passed (`_web_unproven`), and each passed flow that is left out with its reason. A spec that a
    flow names is a plain path under the run (Exit 4 otherwise) and a missing one is refused by `write`; the conventional spec of a flow that names none is taken only when it is a regular file of the spec project."""
    names = _listing(run_dir / WEB_RESULTS) or []
    chosen: List[str] = []
    left: List[Dict[str, str]] = []
    for flow in document["flows"]:
        if flow["surface"] != "web" or flow["status"] != "passed":
            continue
        named = bool(flow.get("spec"))
        spec = web_spec(flow)
        if not _clean_rel(spec):
            raise Exit(4, "a passed flow names a spec path that is not a plain relative path: %s" % mask_text(repr(spec))[:100])
        reason: Optional[str] = None
        if not spec.startswith("specs/"):
            reason = "its spec is not under specs/"
        elif not named and _regular(run_dir, "%s/%s" % (PROJECT, spec)) is None:
            reason = "no spec file: %s/%s is missing, or is a link or not a regular file" % (PROJECT, spec)
        else:
            reason = _web_unproven(run_dir, flow["id"], names)
        if reason is not None:
            left.append({"flow": mask_text(str(flow["id"]))[:100], "reason": reason})
            continue
        chosen.append(spec)
    return chosen, left


_ASSERTION_RE = re.compile(r"expect\s*\(|toHave|toBe|assert")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_LINE_COMMENT_RE = re.compile(r"^[ \t]*//.*$", re.M)


def _run_text(run_dir: Path, rel: str) -> Optional[str]:
    """The text of a regular file of the run (no link on the way, at most `MAX_FILE_BYTES`, UTF-8), or None."""
    path = _regular(run_dir, rel)
    if path is None:
        return None
    try:
        with open(str(path), "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
        return data.decode("utf-8") if len(data) <= MAX_FILE_BYTES else None
    except (OSError, UnicodeDecodeError):
        return None


def has_assertion(text: str) -> bool:
    """Whether a spec holds an assertion: `expect(`, `toHave`, `toBe` or `assert` outside a block comment and outside a comment line. A spec with none only explores: it passes whenever no step throws."""
    code = _LINE_COMMENT_RE.sub("", _BLOCK_COMMENT_RE.sub("", text))
    return _ASSERTION_RE.search(code) is not None


def _smoke_specs(run_dir: Path, specs: Sequence[str]) -> List[str]:
    """The copied specs (`specs/<name>`) that hold no assertion (`has_assertion`), sorted. A spec that cannot be read is not listed: `write` refuses it."""
    return [spec for spec in sorted(specs) if (text := _run_text(run_dir, "%s/%s" % (PROJECT, spec))) is not None and not has_assertion(text)]


def _passed_maestro(run_dir: Path, names: Sequence[str]) -> Tuple[Dict[str, str], int]:
    """`{flow: the number of the run folder whose report passed it}` for the flows whose newest JUnit report that names them says they passed, and how many folders or files were unusable. Reports are consulted newest first
    (the highest integer folder under `mobile/maestro`). A newest report that is there but cannot be read stops the search: it might have named the flow, so
    an older pass must not decide for it. A folder with no report (a run that never reached one) names nothing and is passed over."""
    skipped = 0
    folders = _listing(run_dir / MAESTRO_RUNS) or []
    numbered = sorted((n for n in folders if re.fullmatch(r"[0-9]{1,9}", n)), key=int, reverse=True)
    skipped += len(folders) - len(numbered)
    wanted = set(names)
    decided: Dict[str, Tuple[bool, str]] = {}
    for count, number in enumerate(numbered):
        rel = "%s/%s/%s" % (MAESTRO_RUNS, number, mobile_results.REPORT_FILE)
        try:
            there = importkit.present(run_dir / rel)
        except importkit.Skip:                       # a report that cannot be checked might have named the flow: like one that cannot be read, it stops the search
            skipped += 1
            break
        if not there:
            skipped += 1
            continue
        outcomes: Optional[Dict[str, bool]] = None
        report = _regular(run_dir, rel)
        if report is not None and count < MAX_REPORTS:
            try:
                outcomes = mobile_results.flow_outcomes(report)
            except (ValueError, OSError):
                outcomes = None
        if outcomes is None:
            skipped += 1
            break
        for name, ok in outcomes.items():
            if name in wanted and name not in decided:
                decided[name] = (ok, number)
    return {name: number for name, (ok, number) in decided.items() if ok}, skipped


def _mobile_app(root: Path, run_id: str, surface: str) -> Tuple[str, object]:
    """`(the scope's app id for the surface, the scope)`; Exit 4 when the scope has none, or is not usable."""
    try:
        scope = cmdkit.need_scope(root)
        if surface == "android":
            return build_app.devstate.android_app(root, None), scope          # from the scope alone: the run's device may be an iOS simulator (a mixed scope), which `resolve_app` refuses
    except cmdkit.Stop as exc:
        raise Exit(5 if exc.code == 5 else 4, "a Maestro flow is read again before it is copied, and that needs the scope's %s app: %s" % (surface, exc.message))
    apps = [t for t in scope.targets if t.kind == "app" and t.platform == surface]
    if len(apps) != 1:
        raise Exit(4, "a Maestro flow is read again before it is copied, and that needs exactly one %s app target in scope.yml (it has %d)" % (surface, len(apps)))
    return apps[0].match, scope


def _same_as_now(run_dir: Path, rel: str, kept: bytes) -> Optional[str]:
    """None when `mobile/flows/<rel>` is, byte for byte, what the run kept; else the reason it is not."""
    gone = "edited since its run: %s/%s is gone, or is a link or not a regular file" % (MAESTRO_FLOWS, rel)
    if _regular(run_dir, "%s/%s" % (MAESTRO_FLOWS, rel)) is None:                 # no link on the way from the run folder
        return gone
    try:
        now = maestro_cmd._read_regular(run_dir / MAESTRO_FLOWS, run_dir / MAESTRO_FLOWS / rel)
    except maestro_cmd.Refused:
        return gone
    return None if now == kept else "edited since its run: %s/%s is not the file that ran" % (MAESTRO_FLOWS, rel)


def _checked_copy(root: Path, run_dir: Path, run_id: str, number: str, name: str, app: str, scope: object) -> Tuple[List[Tuple[str, bytes]], Optional[str]]:
    """`([(path below the flows folder, bytes)], None)` for the flow `name` and its subflows as run `number` ran them (`mobile/maestro/<number>/flows/`), read once through
    `maestro_cmd.Snapshot` (no link, regular files, at most `FLOW_LIMIT` bytes) and judged by `check_flow` on that very copy; `([], reason)` when it cannot be copied.
    Stop is `maestro_cmd`'s own for a reader that cannot run (no yq, a damaged lock) and ends the plan."""
    kept = "%s/%s/flows" % (MAESTRO_RUNS, number)
    if _regular(run_dir, "%s/%s.yaml" % (kept, name)) is None:
        return [], "the run kept no copy of this flow (%s/%s.yaml is missing, or a link)" % (kept, name)
    source = Path(os.path.realpath(str(run_dir / kept)))
    with secret_file.private_dir() as private:
        snapshot = maestro_cmd.Snapshot(run_id, source, private)
        if FLOW_READ is not None:
            snapshot.parse = FLOW_READ
        try:
            result = maestro_cmd.check_flow(source / (name + ".yaml"), root=root, run_id=run_id, app=app, scope=scope, read=snapshot.read)
            snapshot.verify()
        except maestro_cmd.Refused as exc:
            return [], mask_text(str(exc))[:300]
        found = []
        for rel in [name + ".yaml"] + list(result.subflows):
            if not _clean_rel(rel):
                return [], "it runs a subflow with an unusable path: %s" % mask_text(repr(rel))[:100]
            found.append((rel, (private / rel).read_bytes()))
    return found, None


def _mobile_files(root: Path, run_dir: Path, run_id: str, document: dict, add) -> Tuple[List[Dict[str, str]], int]:
    """`(refused, skipped)`: the Maestro flows of the run that passed, added with the subflows they run through `add`; the flows that passed but cannot be
    copied, each with its reason. A copied file is the one the passing run kept (`_checked_copy`), after `mobile/flows/` is shown to hold the same bytes."""
    refused: List[Dict[str, str]] = []
    chosen = [f for f in document["flows"] if f["surface"] in flows.MOBILE_SURFACES and f.get("spec") is not None]
    for flow in chosen:
        if not _clean_rel(flow["spec"]):
            raise Exit(4, "a flow names a spec path that is not a plain relative path: %s" % mask_text(repr(flow["spec"]))[:100])
    named: Dict[str, dict] = {}
    for flow in chosen:
        found = flows.MOBILE_SPEC_RE.fullmatch(flow["spec"])
        if found is None or ".." in found.group(1):
            refused.append({"flow": flow["id"], "reason": "its spec is not %s/<name>.yaml" % MAESTRO_FLOWS})
            continue
        named.setdefault(found.group(1), flow)
    if not named:
        return refused, 0
    passed, skipped = _passed_maestro(run_dir, sorted(named))
    contexts: Dict[str, Tuple[str, object]] = {}
    for name in sorted(passed):
        flow = named[name]
        surface = flow["surface"]
        if surface not in contexts:
            contexts[surface] = _mobile_app(root, run_id, surface)
        app, scope = contexts[surface]
        try:
            copy, reason = _checked_copy(root, run_dir, run_id, passed[name], name, app, scope)
        except cmdkit.Stop as exc:
            raise Exit(5 if exc.code == 5 else 4, "a Maestro flow could not be read again: %s" % _brief(exc.message))
        for rel, data in copy:
            reason = reason or _same_as_now(run_dir, rel, data)
        for rel, data in copy:                  # a flow holding a secret goes out with the subflows it needs, the other flows still go
            if reason is None:
                try:
                    why = refusal(data.decode("utf-8"), rel, root)
                except UnicodeDecodeError:
                    why = None
                reason = None if why is None else "%s/%s %s" % (MAESTRO_DIR, rel, why)
        if reason is not None:
            refused.append({"flow": flow["id"], "reason": reason})
            continue
        kept = "%s/%s/flows" % (MAESTRO_RUNS, passed[name])
        for rel, data in copy:
            digest = hashlib.sha256(data).hexdigest()
            extra = {"surface": surface} if rel == name + ".yaml" else {}
            add("%s/%s" % (kept, rel), "%s/%s" % (MAESTRO_DIR, rel), sha256=digest, **extra)
    return refused, skipped


def _mcp_files(root: Path, run_dir: Path, run_id: str, add, held: Optional[Dict[str, bytes]] = None, framework: Optional[str] = None,
               server: Optional[str] = None) -> Tuple[List[Dict[str, str]], List[str], Dict[str, str]]:
    """`(unsupported, notes, dev dependencies)` of the MCP source: the test files `mcp_codify.build` generates from the run's inventory and its confirmed probe findings, written under
    `runs/<run>/mcp/codify/` (never over a link) and added with the SHA-256 of what was written, so `write` checks that they did not change after the plan. A server in a language the generator has no
    test client for is `unsupported` with its reason and writes nothing. With `held` (a run pulled back from a leased machine, which is never written) the generated bytes are kept there under the same
    run-relative path instead of on disk. `framework` is `--mcp-framework` for a project that holds MCP servers in several frameworks (Exit 2 for one that detection does not report). `server` is `--mcp-server`, `MODULE:OBJECT` or `MODULE:FACTORY()` (Exit 2 for anything else)."""
    try:
        built = mcp_codify.build(root, run_dir, run_id, framework, server)
    except (mcp_codify.FrameworkChoice, mcp_codify.ServerChoice) as exc:
        raise Exit(2, str(exc))
    folder = run_dir / MCP_GENERATED
    for dst, text in built.files:
        if not any(dst.startswith(prefix) for prefix in MCP_DESTINATIONS) or not _clean_rel(dst):
            raise Exit(4, "the MCP generator named a destination outside tests/deep_qa and tests/deep-qa: %s" % mask_text(repr(dst))[:100])
        name = dst.rsplit("/", 1)[-1]
        data = text.encode("utf-8")
        if held is not None:
            held["%s/%s" % (MCP_GENERATED, name)] = data
        else:
            if _there(folder) and (os.path.islink(str(folder)) or not os.path.isdir(str(folder))):
                raise Exit(4, "%s is a link or not a folder" % MCP_GENERATED)
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / name
            if target.is_symlink():
                raise Exit(4, "%s/%s is a link" % (MCP_GENERATED, name))
            target.write_bytes(data)
        add("%s/%s" % (MCP_GENERATED, name), dst, sha256=hashlib.sha256(data).hexdigest())
    return built.unsupported, built.notes, built.dev_dependencies


# ---------------------------------------------------------------- the files the branch carries for running itself

def _playwright_config(config_dst: str, run_id: str) -> str:
    """The Playwright config that stands beside the copied specs: the specs folder next to it, one worker, no retry, the `list` and `json` reporters (the report under `test-results/deep-qa/` of the project, so run it from the
    project root), and `baseURL` from `DEEP_QA_BASE_URL` when it is set. A config of the project's own is never touched: this is another file."""
    return "\n".join([
        "// Playwright config written by stack-deep-qa (codify) from run %s: it runs the specs copied beside it, one at a time, with no retry." % run_id,
        "// Run it from the project root: npx playwright test -c %s" % config_dst,
        "// Set DEEP_QA_BASE_URL to aim page.goto('/...') at your test stack; the report goes to test-results/deep-qa/. See deep-qa/RUNNING.md.",
        "import * as path from 'node:path';",
        "import { defineConfig } from '@playwright/test';",
        "",
        "export default defineConfig({",
        "  testDir: './specs',",
        "  retries: 0,",
        "  workers: 1,",
        "  reporter: [",
        "    ['list'],",
        "    ['json', { outputFile: path.join(process.cwd(), 'test-results/deep-qa/results.json') }],",
        "  ],",
        "  outputDir: path.join(process.cwd(), 'test-results/deep-qa/artifacts'),",
        "  use: process.env.DEEP_QA_BASE_URL ? { baseURL: process.env.DEEP_QA_BASE_URL } : {},",
        "});",
        ""])


def _companion(run_dir: Path, held: Optional[Dict[str, bytes]], name: str, text: str, dst: str, add) -> None:
    """Stage a generated file of the branch under `runs/<run>/codify/<name>` (never over a link; kept in `held` for a pulled run, which is never written) and add it to the files with the SHA-256 of what was staged, so that
    `write` checks that it did not change after the plan."""
    data = text.encode("utf-8")
    src = "%s/%s" % (COMPANION_STAGED, name)
    if held is not None:
        held[src] = data
    else:
        folder = run_dir / COMPANION_STAGED
        if _there(folder) and (os.path.islink(str(folder)) or not os.path.isdir(str(folder))):
            raise Exit(4, "%s is a link or not a folder" % COMPANION_STAGED)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        if target.is_symlink():
            raise Exit(4, "%s/%s is a link" % (COMPANION_STAGED, name))
        target.write_bytes(data)
    add(src, dst, sha256=hashlib.sha256(data).hexdigest())


def _is_companion(item: Mapping[str, str]) -> bool:
    return item["src"].startswith(COMPANION_STAGED + "/")


# ---------------------------------------------------------------- RUNNING.md: how the copied tests are run

_ENV_READ_RES = (re.compile(r"process\.env\.([A-Za-z_][A-Za-z0-9_]*)"), re.compile(r"process\.env\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\]"), re.compile(r"\b(QA_[A-Z0-9_]+)\b"))
_ORIGIN_RE = re.compile(r"https?://[A-Za-z0-9._~-]+(?::[0-9]{1,5})?", re.ASCII)
_HURL_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_-]{0,63})\s*\}\}", re.ASCII)
_HURL_FUNCTIONS = frozenset(("newUuid", "newDate"))
_HURL_SECTION_RE = re.compile(r"\[([A-Za-z]+)\]\s*")
_HURL_CAPTURE_RE = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_-]{0,63})\s*:")
_NODE_FLOOR_RE = re.compile(r">=\s*([0-9]+(?:\.[0-9]+){0,2})")
MAX_LISTED = 40                          # entries of one list of RUNNING.md before it says how many more there are
MAX_ORIGINS = 40


def _t(value: object, limit: int = 160) -> str:
    """Text that came from a run file, as one visible line that cannot close a Markdown code span."""
    return plain_text(str(value), limit).replace("`", "'")


def _hurl_inputs(text: str) -> List[str]:
    """The variables a Hurl file reads (`{{name}}`), without the ones the file makes itself (`[Captures]`) and Hurl's own functions, in order of first use."""
    captured: Set[str] = set()
    section = ""
    for line in text.splitlines():
        found = _HURL_SECTION_RE.fullmatch(line.strip())
        if found is not None:
            section = found.group(1)
        elif not line.strip():
            section = ""
        elif section == "Captures":
            made = _HURL_CAPTURE_RE.match(line)
            if made is not None:
                captured.add(made.group(1))
    names: List[str] = []
    for name in _HURL_VAR_RE.findall(text):
        if name not in captured and name not in _HURL_FUNCTIONS and name not in names:
            names.append(name)
    return names


def _env_name(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", name.upper())


def _json_of(run_dir: Path, rel: str) -> object:
    path = _regular(run_dir, rel)
    if path is None:
        return None
    try:
        return read_bounded_json(path, MAX_CONFIG_BYTES, MAX_REPORT_DEPTH)
    except (ValueError, OSError, RecursionError):
        return None


def _sandbox_record(run_dir: Path) -> Optional[Dict[str, Any]]:
    """`runs/<run>/env.json` of the run's sandbox when it is one (`sandbox.ENV_SCHEMA`), else None."""
    env = _json_of(run_dir, "env.json")
    return env if isinstance(env, dict) and env.get("schema") == sandbox.ENV_SCHEMA and isinstance(env.get("services"), dict) else None


def _host_port(env: Optional[Mapping[str, Any]], service: object, port: object) -> Optional[int]:
    ports = env["services"].get(service) if env is not None and isinstance(service, str) else None
    host = ports.get(str(port)) if isinstance(ports, dict) else None
    return host if isinstance(host, int) and not isinstance(host, bool) and 0 < host < 65536 else None


def _hurl_record(run_dir: Path, src: str, name: str) -> Optional[Dict[str, Any]]:
    """What the run recorded for a Hurl file: `invocation.json` of the folder whose copy was taken (`api/hurl/<n>/in/<name>`), when it names the file; None for a file with no such record."""
    parts = src.split("/")
    if len(parts) != 5 or parts[:2] != ["api", "hurl"] or parts[3] != "in":
        return None
    record = _json_of(run_dir, "api/hurl/%s/invocation.json" % parts[2])
    spec = record.get("spec") if isinstance(record, dict) else None
    return record if isinstance(record, dict) and isinstance(spec, list) and name in spec else None


def _origin_of(record: Optional[Mapping[str, Any]], env: Optional[Mapping[str, Any]]) -> str:
    """Where the run aimed a Hurl file: its `--target`, or the loopback port the sandbox published for its service and port."""
    if record is None:
        return "not recorded: the run kept no invocation record of this file"
    if isinstance(record.get("target"), str):
        return _t(record["target"], 200)
    host = _host_port(env, record.get("service"), record.get("port"))
    where = "sandbox service %s, port %s" % (_t(record.get("service"), 60), _t(record.get("port"), 10))
    return "http://%s:%d (%s)" % (sandbox.LOOPBACK, host, where) if host is not None else "%s (the run's env.json no longer says which loopback port)" % where


_SCHEME_END_RE = re.compile(r"\b(?:bearer|basic)\Z", re.IGNORECASE)


def _scheme_safe(word: str) -> str:
    """`word` as it may end a word of a line of RUNNING.md: the log masker reads `Bearer` or `Basic` and the blanks after it as an authorization header and hides the next word (even on the next line), so a role, a class or a
    field whose name ends in one of them (`bearer`, `a,bearer`) is put in single quotes: a quote stands between it and whatever follows."""
    return "'%s'" % word if _SCHEME_END_RE.search(word) is not None else word


def _login_line(recipe: Mapping[str, Any], role: str) -> Optional[str]:
    """The login the run made for `role`, as a command line of names: the recipe `api_cmd.py login` kept in `api/logins.json` (the path, the field names, the token field, the scheme, where). None when a part is not a plain word."""
    fields = recipe.get("fields")
    words = ["api_cmd.py", "login", "--role", role, "--path", recipe.get("path"), "--fields", ",".join(fields) if isinstance(fields, list) and all(isinstance(f, str) for f in fields) else None,
             "--token-field", recipe.get("token_field"), "--scheme", recipe.get("scheme")]
    if isinstance(recipe.get("target"), str):
        words += ["--target", recipe["target"]]
    elif recipe.get("service") is not None and recipe.get("port") is not None:
        words += ["--service", recipe["service"], "--port", recipe["port"]]
    if any(not isinstance(w, (str, int)) or isinstance(w, bool) for w in words):
        return None
    texts = [str(w) for w in words]
    if any(len(w) > 300 or any(ord(c) < 32 or ord(c) == 127 or c == "`" for c in w) for w in texts):
        return None
    quoted = [("'%s'" % w if w in common.SCHEMES else _scheme_safe(shlex.quote(w))) for w in texts]          # `Bearer` and a space after it read as a header to the secret check, which would hide the next word: the quote ends the word
    return " ".join(quoted)


def _node_floor() -> Optional[str]:
    """The highest Node version the pinned packages of `web-node` ask for (`engines.node` in the lockfile the plugin installs them from), as `X.Y.Z or later`; None when the lockfile does not say."""
    try:
        entry = provision.load_lock()["tools"]["web-node"]
        lock = read_bounded_json(provision.SKILL_DIR / provision._safe_relative(entry["lockfile"]) / "package-lock.json", 16 * 1024 * 1024, MAX_REPORT_DEPTH)
        floors = []
        for package, version in entry["packages"].items():
            if package in PINNED:
                engines = lock["packages"]["node_modules/" + package].get("engines") or {}
                found = _NODE_FLOOR_RE.search(str(engines.get("node", "")))
                if found is not None:
                    floors.append(tuple(int(n) for n in found.group(1).split(".")))
        return ".".join(str(n) for n in max(floors)) + " or later" if floors else None
    except (provision.IntegrityError, KeyError, TypeError, ValueError, OSError, AttributeError):
        return None


def _layer_of(item: Mapping[str, str], base: str) -> Optional[str]:
    dst = item["dst"]
    if item.get("surface") in flows.MOBILE_SURFACES:
        return item["surface"]
    if dst.startswith(base + "/specs/"):
        return "web"
    if dst.startswith(HURL_DIR + "/"):
        return "api"
    if is_tg_file(dst):
        return "telegram"
    if dst.startswith(MCP_DESTINATIONS):
        return "mcp"
    if dst.startswith(BATS_DIR + "/"):
        return "cli"
    return None


def _named(name: object, name_limit: int, reason: object, reason_limit: int) -> str:
    """One entry of a list of RUNNING.md: the name a run supplied in inline code, then its reason. A bare `name: reason` is read by the log masker as `key: value`, and it hides the reason when the name holds a sensitive stem
    (`oauth-token.hurl`, `password-reset`): the branch's own file would then fail its own check. A name in inline code is not a key, whatever it holds."""
    return "`%s`: %s" % (_t(name, name_limit), _t(reason, reason_limit))


def _left_out(plan: Mapping[str, Any], base: str = "") -> Dict[str, List[str]]:
    """`{layer: ["name: reason", ...]}` of everything the plan names as left out, in the words the run gave. A `refused` row has one of two shapes: `{flow, reason}` for a Maestro flow (layer: its surface, `mobile`
    when the row does not say) and `{file, reason}` for any other file the secret check or an import turned down (layer: the one its destination belongs to, `web` for the fixture and the policy)."""
    left: Dict[str, List[str]] = {}
    for row in plan["web"]["not_passed"]:
        left.setdefault("web", []).append(_named(row.get("flow"), 80, row.get("reason"), 200))
    for row in plan["refused"]:
        if "file" in row:
            layer = _layer_of({"dst": str(row["file"])}, base) or "web"
            left.setdefault(layer, []).append(_named(row["file"], 120, row.get("reason"), 200))
        else:
            left.setdefault("mobile", []).append(_named(row.get("flow"), 80, row.get("reason"), 200))
    for row in plan["mcp"]["unsupported"]:
        left.setdefault("mcp", []).append(_named(row.get("target"), 80, row.get("reason"), 300))
    for row in plan["bats"]["not_passed"]:
        left.setdefault("cli", []).append(_named(row.get("name"), 80, row.get("reason"), 200))
    for row in plan["bats"]["dropped"]:
        left.setdefault("cli", []).append(_named(row.get("name") or row.get("case"), 80, row.get("reason"), 200))
    for row in plan["telegram"]["not_passed"]:
        left.setdefault("telegram", []).append(_named(row.get("name"), 80, row.get("reason"), 200))
    return left


def _more(items: Sequence[str], limit: int = MAX_LISTED) -> List[str]:
    return list(items[:limit]) + (["... and %d more" % (len(items) - limit)] if len(items) > limit else [])


def mcp_warning(plan: Mapping[str, Any]) -> Optional[str]:
    """The warning for a run whose MCP tests were not written because the project holds servers in several frameworks and `--mcp-framework` was not given; None otherwise."""
    for row in plan["mcp"]["unsupported"]:
        found = re.search(r"several frameworks \(([^)]*)\)", str(row.get("reason", "")))
        if found is not None and "--mcp-framework" in str(row.get("reason", "")):
            return "no MCP test was written: the project holds MCP servers in several frameworks (%s); pass --mcp-framework NAME (one of them) to plan and write to get the tests of that framework" % _t(found.group(1), 200)
    return None


def _running_text(root: Path, run_dir: Path, run_id: str, document: Mapping[str, Any], plan: Mapping[str, Any], base: str) -> str:
    """The text of `deep-qa/RUNNING.md`: how to run what the branch carries, from what the run recorded. Names only, in English: no value of a secret is read here, and no file of `.deep-qa/env/` or the content of a seed is named."""
    files = plan["files"]
    config_dst = "%s/%s" % (base, CONFIG_NAME)
    env = _sandbox_record(run_dir)
    layers = {_layer_of(f, base) for f in files} - {None}
    out: List[str] = ["# Running the deep-qa tests of this branch", "",
                      "Written by stack-deep-qa (`codify.py`) from run `%s`. It lists names only: no value of a secret is written here, and none is needed to read it." % run_id, ""]

    # the files, and the specs that assert nothing
    spec_items = [f for f in files if f["dst"].startswith(base + "/specs/") and ".spec." in posixpath.basename(f["dst"])]
    smoke = plan["web"]["smoke"]
    out += ["## What is on this branch", ""]
    out += ["- %s: %d" % (name, count) for name, count in (("Playwright specs under `%s/specs/`" % base, len(spec_items)), ("Hurl files under `%s/`" % HURL_DIR, sum(1 for f in files if f["dst"].startswith(HURL_DIR + "/"))),
                                                              ("Maestro flows under `%s/`" % MAESTRO_DIR, sum(1 for f in files if f.get("surface") in flows.MOBILE_SURFACES)),
                                                              ("MCP, bats and Telegram test files (each file's header says how to run it)", sum(1 for f in files if _layer_of(f, base) in ("mcp", "cli", "telegram")))) if count]
    if smoke:
        out += ["", "**Smoke checks.** %d of the %d copied specs hold no assertion (no `expect(`, `toHave`, `toBe` or `assert`): they pass whenever no step throws, and prove nothing about what the page shows:" % (len(smoke), len(spec_items)), ""]
        out += ["- `%s`" % _t(name, 120) for name in _more(smoke)]
    out += [""]

    # containment
    out += ["## Run these against a test stack only", "",
            "The copied fixture sets `REQUIRE_POLICY = false`, so the specs run **without the browser policy and the network containment** the plugin's run had: nothing here limits which hosts a spec reaches or which request it sends. "
            "Point them at a test stack you own, never at production. Hurl files send what they say to `base_url`.", ""]

    # the order
    classes = {}
    for flow in document["flows"]:
        if flow["surface"] == "web" and flow["status"] == "passed":
            classes[web_spec(flow)] = flow["class"]
    specs = [f["dst"][len(base) + 1:] for f in spec_items]
    hurl = []
    for item in files:
        if not item["dst"].startswith(HURL_DIR + "/"):
            continue
        name = item["dst"].rsplit("/", 1)[-1]
        record = _hurl_record(run_dir, item["src"], name)
        text = _run_text(run_dir, item["src"]) or ""
        hurl.append((item["dst"], name, record, _hurl_inputs(text)))
    logins = read_logins(run_dir)
    out += ["## Order of a run", "", "The files are stateful: start the app and seed it first, run the observe-class files, then the mutate-class ones.", ""]
    out += ["1. Start the app. The run used the plugin's sandbox%s:" % ("" if env is not None else " (its `env.json` is not in this copy, so the command is not known)"), ""]
    if env is not None:
        compose = [c for c in env.get("compose_files", []) if isinstance(c, str) and not c.startswith(".deep-qa/") and _clean_rel(c)]
        pins = env.get("pins") if isinstance(env.get("pins"), dict) else {}
        pin_words = ["--pin %s:%s=%s" % (_t(s, 60), _t(t, 10), _t(h, 10)) for s, ports in sorted(pins.items()) if isinstance(ports, dict) for t, h in sorted(ports.items())]
        up = "python3 \"${CLAUDE_SKILL_DIR}/scripts/sandbox.py\" up --run %s %s" % (run_id, " ".join(["--compose %s" % shlex.quote(c) for c in compose] + pin_words))
        out += ["   ```sh", "   " + up.rstrip(), "   ```", ""]
        out += ["   Any test stack that answers on the origins below works as well."]
        seeds = [s for s in env.get("seeds", []) if isinstance(s, dict)]
    else:
        seeds = []
    out += ["2. Seed it, in this order:", ""]
    if seeds:
        out += ["   ```sh"]
        for seed in seeds:
            if isinstance(seed.get("file"), str) and not seed["file"].startswith(".deep-qa/"):
                out += ["   python3 \"${CLAUDE_SKILL_DIR}/scripts/sandbox.py\" seed --run %s --service %s --file %s" % (run_id, _t(seed.get("service"), 60), shlex.quote(_t(seed["file"], 200)))]
            elif isinstance(seed.get("argv"), list):
                out += ["   python3 \"${CLAUDE_SKILL_DIR}/scripts/sandbox.py\" seed --run %s --service %s -- %s" % (run_id, _t(seed.get("service"), 60), " ".join(shlex.quote(_t(a, 100)) for a in seed["argv"][:20]))]
            else:
                out += ["   # a seed file the run kept private is not named here"]
        out += ["   ```"]
    else:
        out += ["   The run recorded no seed."]
    out += [""]
    observe_specs = [s for s in specs if classes.get(s) == "observe"]
    mutate_specs = [s for s in specs if classes.get(s) != "observe"]
    observe_hurl = [h for h in hurl if h[2] is not None and h[2].get("cls") == "observe"]
    mutate_hurl = [h for h in hurl if h not in observe_hurl]
    for number, label, selected_specs, selected_hurl in ((3, "observe", observe_specs, observe_hurl), (4, "mutate", mutate_specs, mutate_hurl)):
        out += ["%d. Run the %s-class files%s:" % (number, label, " (they change the app's data: reset and seed again before you run the observe-class files a second time)" if label == "mutate" else ""), ""]
        if not selected_specs and not selected_hurl:
            out += ["   None.", ""]
            continue
        out += ["   ```sh"]
        if selected_specs:
            out += ["   npx playwright test -c %s %s" % (config_dst, " ".join(shlex.quote(s) for s in selected_specs))]
        for dst, name, record, inputs in selected_hurl:
            role = record.get("role") if record is not None else None
            facts = ["origin in the run: %s" % _origin_of(record, env), "guard class: %s" % (_scheme_safe(_t(record.get("cls"), 40)) if record is not None else "not recorded")]
            if role:
                facts.append("role: %s" % _scheme_safe(_t(role, 63)))
            out += ["   # `%s`: %s" % (_t(name, 100), "; ".join(facts))]            # the name in inline code: `# <name>: ...` reads as a key and a value to the log masker
            if role and isinstance(role, str) and isinstance(logins.get(role), dict):
                line = _login_line(logins[role], role)
                out += ["   # its token comes from a login step the run made first: %s" % (line if line is not None else "see api/logins.json of the run")]
            names = ["base_url"] + (["token"] if role else []) + [n for n in inputs if n not in ("base_url", "token")]
            out += ["   hurl --test %s %s" % (" ".join("--variable %s=\"${%s}\"" % (n, _env_name(n)) for n in names), dst)]
        out += ["   ```", ""]
    out += ["To run every Playwright spec at once: `npx playwright test -c %s`" % config_dst, ""] if specs else []

    # variables
    variables: Dict[str, str] = {}
    origins: Set[str] = set()
    for item in [f for f in files if f["dst"].startswith(base + "/specs/")]:
        text = _run_text(run_dir, item["src"]) or ""
        for pattern in _ENV_READ_RES:
            for name in pattern.findall(text):
                variables.setdefault(name, "read by the specs and helpers")
        origins.update(_ORIGIN_RE.findall(text))
    if specs:
        variables.setdefault("DEEP_QA_BASE_URL", "read by `%s`: the base URL of `page.goto('/...')`" % CONFIG_NAME)
    for _dst, _name, _record, inputs in hurl:
        for name in inputs + ["base_url"]:
            variables.setdefault(_env_name(name), "the Hurl variable `%s`, passed with `--variable`" % name)
    out += ["## Environment variables", ""]
    out += ["- `%s`: %s" % (name, why) for name, why in _more(sorted(variables.items()), 200)] if variables else ["None."]
    out += ["", "Set them in your own environment or CI secrets. The values are not here."]
    role_vars = [v for v in variables if v.startswith("QA_")]
    if role_vars:
        out += ["The `QA_*` names are the role variables the specs read: give each the value of that role in your own test stack."]
    out += [""]

    # origins
    out += ["## Origins written into the specs", ""]
    if origins:
        by_host: Dict[int, Tuple[str, object]] = {}
        if env is not None:
            for service, ports in env["services"].items():
                for target, host in (ports.items() if isinstance(ports, dict) else []):
                    if isinstance(host, int) and not isinstance(host, bool):
                        by_host[host] = (service, target)
        pinned = {(s, str(t)) for s, ports in (env.get("pins") or {}).items() if isinstance(ports, dict) for t in ports} if env is not None and isinstance(env.get("pins"), dict) else set()
        for origin in _more(sorted(origins), MAX_ORIGINS):
            found = re.fullmatch(r"https?://(127\.0\.0\.1|localhost):([0-9]+)", origin)
            owner = by_host.get(int(found.group(2))) if found is not None else None
            out += ["- `%s`%s" % (_t(origin, 120), (": the sandbox's service `%s`, container port %s%s" % (_t(owner[0], 60), _t(owner[1], 10), ", pinned" if (owner[0], str(owner[1])) in pinned else "")) if owner else "")]
        out += ["", "These origins point at the plugin's sandbox and must be changed (or the same pins used) to run elsewhere: edit them in the specs, or start your test stack on the same loopback ports."]
    else:
        out += ["None: the specs name no http(s) origin."]
    out += [""]

    # dev dependencies
    out += ["## Dev dependencies", ""]
    deps = plan["dev_dependencies"]
    if deps:
        out += ["- `%s`: %s" % (_t(name, 80), _t(version, 120)) for name, version in sorted(deps.items())]
        floor = _node_floor() if specs else None
        out += ["", "Add them to the project's own lockfile with its package manager at these versions: the plugin never edits `package.json`, and a version that differs from your lockfile is yours to reconcile."
                + (" The Playwright packages need Node %s." % floor if floor else "")]
    else:
        out += ["None: the copied files need no package."]
    out += [""]

    # what was not generated
    left = _left_out(plan, base)
    produced = {("mobile" if layer in flows.MOBILE_SURFACES else layer) for layer in layers}
    wanted = {("mobile" if f["surface"] in flows.MOBILE_SURFACES else f["surface"]) for f in document["flows"] if f["surface"] != "security"} | set(left)
    out += ["## What was not generated, and why", ""]
    lines: List[str] = []
    warning = mcp_warning(plan)
    if warning is not None:
        lines.append("`mcp`: %s." % _t(warning, 400))
    for layer in sorted(wanted):
        reasons = [r for r in left.get(layer, []) if not (layer == "mcp" and warning is not None and "--mcp-framework" in r)]       # the choice of framework is the warning above
        if layer in produced and reasons:
            lines.append("`%s`: some files were left out: %s" % (layer, "; ".join(_more(reasons, 10))))
        elif layer not in produced and not (layer == "mcp" and warning is not None and not reasons):
            lines.append("`%s`: nothing was generated: %s" % (layer, "; ".join(_more(reasons, 10)) if reasons else "the run recorded no passing case"))
    out += ["- " + line for line in lines] if lines else ["Nothing: every layer the run touched has files on this branch."]
    out += [""]
    return "\n".join(out)


# ---------------------------------------------------------------- bats regression files from CLI runs and terminal sessions

BATS_SCHEMA = "deep-qa/bats@1"
BATS_RESULTS = "cli/bats"                # `cli_cmd.py regress` writes cli/bats/<n>/result.json
BATS_STAGED = "cli/bats/candidates"      # what `plan` generates, written into the run folder (as the MCP files are) so that `write` reads and checks it like any other source
BATS_TOOL_NAMES = ("bats", "bats-support", "bats-assert")
BATS_LABELS = {"bats": "bats-core", "bats-support": "bats-support", "bats-assert": "bats-assert"}
MAX_BATS_CASES = 100
MAX_CASE_RECORDS = 2000
MAX_BATS_VALUE = 2000                    # characters of one value in a generated file
MAX_BATS_OUTPUT = 400                    # characters of an expected output line
_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)       # a file name, a session name: letters, digits and ._-
_TITLE_WORD_RE = re.compile(r"[A-Za-z0-9._:-]{1,40}", re.ASCII)               # a word that may stand in the title of a test
_UNWRITABLE = frozenset(("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"))           # control, format, surrogate, private, unassigned, line and paragraph separators
_TUI_KINDS = {"expect-text": "expect_text", "wait-exit": "wait_exit", "expect-exit": "wait_exit"}          # `expect-exit N` waits for the exit, then reads `state` (the code is not tracked for a `run` session: recorded live, task 19)
_TUI_TIMED = frozenset(("expect_text", "wait_exit"))
_SHA40_RE = re.compile(r"[0-9a-f]{40}", re.ASCII)
_VERSION_WORD_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,30}", re.ASCII)


def shell_word(value: object) -> str:
    """`value` as ONE shell word: single-quoted, a quote written as `'\\''`. ValueError for what cannot be written safely: not a string, longer than `MAX_BATS_VALUE`, or holding a NUL, a newline or carriage
    return, any other control character, a format character (zero width, bidi), a line or paragraph separator (U+2028, U+2029), a surrogate, a private-use or an unassigned code point. Inside single quotes `$`,
    a backtick, `;`, `|`, `&&`, a double quote and a backslash are plain text; the line characters are refused because bats reads its file line by line (a value with a newline could start a line of its
    own, even one that reads `@test`), and a NUL ends a shell word silently."""
    if not isinstance(value, str):
        raise ValueError("a value is text")
    if len(value) > MAX_BATS_VALUE:
        raise ValueError("a value of more than %d characters is not written" % MAX_BATS_VALUE)
    for char in value:
        if unicodedata.category(char) in _UNWRITABLE:
            raise ValueError("a value with a control, line, format or unassigned character (U+%04X) is not written" % ord(char))
    return "'" + value.replace("'", "'\\''") + "'"


def _words(value: object, label: str, low: int, high: int) -> List[str]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError("%s is a list of words" % label)
    items = list(value)
    if not low <= len(items) <= high:
        raise ValueError("%s is %d to %d words" % (label, low, high))
    return [shell_word(item) for item in items]


def bats_pins() -> List[Tuple[str, str, str, str]]:
    """`[(tool, label, version, commit)]` of the bats trio, read from `tools.lock.json`: the versions and the commits the generated files print."""
    try:
        tools = provision.load_lock()["tools"]
        found = []
        for name in BATS_TOOL_NAMES:
            entry = tools[name]
            version, commit = str(entry["version"]), str(entry["commit"])
            if _VERSION_WORD_RE.fullmatch(version) is None or _SHA40_RE.fullmatch(commit) is None:
                raise ValueError("the pin of %s is not a version and a 40-digit commit" % name)
            found.append((name, BATS_LABELS[name], version, commit))
        return found
    except (provision.IntegrityError, KeyError, TypeError) as exc:
        raise ValueError("tools.lock.json has no pins for the bats trio (%s)" % type(exc).__name__) from None


def _title(words: Sequence[object], fallback: str) -> str:
    """The title of a test: the plain words of the command when every one is plain, else the file's own safe name. A title is never a value that came from the program."""
    if words and all(isinstance(w, str) and _TITLE_WORD_RE.fullmatch(w) for w in words) and len(" ".join(words)) <= 60:
        return " ".join(words)
    return fallback


def bats_header(run_id: str) -> List[str]:
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("a case names the run it came from")
    lines = ["#!/usr/bin/env bats", "# %s: written by stack-deep-qa from run %s. A regression test of the command line; it ran and passed before it was written." % (BATS_SCHEMA, run_id),
             "# Dev dependencies, pinned to a commit (nothing is vendored into this project; install them yourself):"]
    for _name, label, version, commit in bats_pins():
        lines.append("#   %s v%s at %s" % (label, version, commit))
    lines += ["# Point BATS_LIB_PATH at the folder that holds the bats-support and bats-assert folders, then run: bats tests/bats/deep-qa", "",
              "bats_require_minimum_version 1.5.0", "bats_load_library bats-support", "bats_load_library bats-assert", ""]
    return lines


def bats_text(case: Mapping) -> str:
    """The text of one `.bats` file for one case. `case` is `{kind: "cli", name, run, program, argv, expect, stdout?, stdout_mode?}` (a confirmed run of the CLI: `run` of the argv, `assert_success` or
    `assert_failure N`, and `assert_output` when an output was kept) or `{kind: "tui", name, run, program, steps: [{action, value}]}` (a terminal session whose steps all passed: the tui-test commands of
    `tui_cmd.TUI_COMMANDS`). Every value (a program word, an argv word, an expected output, the text a step typed) is written as ONE single-quoted shell word (`shell_word`), never raw; the names are
    letters, digits and `._-`; the title of a test is plain words or the name. ValueError for a case that holds a value that cannot be written safely: nothing is written for it (the caller drops the case
    and leaves a note). The text is the same for the same case: no clock, no nonce."""
    if not isinstance(case, Mapping):
        raise ValueError("a case is a mapping")
    kind, name = case.get("kind"), case.get("name")
    if kind not in ("cli", "tui"):
        raise ValueError("a case is a CLI run or a terminal session")
    if not isinstance(name, str) or _SAFE_NAME_RE.fullmatch(name) is None:
        raise ValueError("the name of a case is letters, digits and ._-")
    program = _words(case.get("program"), "the program", 1, 32)
    raw_program = list(case["program"])
    if raw_program[0] == "" or str(raw_program[0]).startswith("-"):
        raise ValueError("the first word of the program is not an option")
    lines = bats_header(case.get("run"))
    lines.append("QA_PROGRAM=(%s)" % " ".join(program))
    if kind == "cli":
        argv = _words(case.get("argv", []), "argv", 0, 64)
        expect = case.get("expect")
        if not isinstance(expect, int) or isinstance(expect, bool) or not 0 <= expect <= 122:
            raise ValueError("the expected exit is 0 to 122")
        lines += ["", '@test "%s" {' % _title(["cli"] + list(case["argv"]), "cli %s" % name),
                  "  run --separate-stderr -- \"${QA_PROGRAM[@]}\"%s" % "".join(" " + w for w in argv),
                  "  assert_success" if expect == 0 else "  assert_failure %d" % expect]
        if case.get("stdout") is not None:
            mode = case.get("stdout_mode")
            if mode not in ("exact", "partial"):
                raise ValueError("an expected output is exact or partial")
            lines.append("  assert_output%s -- %s" % (" --partial" if mode == "partial" else "", shell_word(case["stdout"])))
        lines.append("}")
    else:
        session = case.get("session")
        if not isinstance(session, str) or _SAFE_NAME_RE.fullmatch(session) is None:
            raise ValueError("the session name of a case is letters, digits and ._-")
        steps = case.get("steps")
        if isinstance(steps, (str, bytes)) or not isinstance(steps, Sequence) or not 1 <= len(steps) <= tui_cmd.MAX_STEPS:
            raise ValueError("a terminal case has 1 to %d steps" % tui_cmd.MAX_STEPS)
        # `tui-test run` spawns the session in a daemon and returns (recorded live, task 19), so the file starts it with a plain `run` and no background job: `teardown` closes the session whatever
        # happened before the last step. A program word that starts with `-` is data after the `--` guard of `tui_cmd.tui_words`.
        run_words = tui_cmd.tui_words("run", session=session, options=["--cols", str(tui_cmd.SIZE[0]), "--rows", str(tui_cmd.SIZE[1])]) + [tui_cmd.TUI_GUARD]
        close_words = tui_cmd.tui_words("close", session=session)
        lines += ['TUI_TEST="${TUI_TEST:-tui-test}"', "", "teardown() {", '  "$TUI_TEST" %s >/dev/null 2>&1 || true' % " ".join(shell_word(w) for w in close_words), "}", "",
                  '@test "%s" {' % "tui %s" % name,
                  "  run \"$TUI_TEST\" %s \"${QA_PROGRAM[@]}\"" % " ".join(shell_word(w) for w in run_words), "  assert_success"]
        for step in steps:
            if not isinstance(step, Mapping) or step.get("action") not in tui_cmd.STEPS:
                raise ValueError("a step is one of %s" % ", ".join(tui_cmd.STEPS))
            action, value = step["action"], step.get("value")
            kind_word = _TUI_KINDS.get(action, action)
            if action in ("wait-exit", "expect-exit"):
                values: List[str] = []
            elif isinstance(value, str):
                values = [value]
            else:
                raise ValueError("a %s step has a value" % action)
            words = tui_cmd.tui_words(kind_word, *values, session=session, timeout_ms=30000 if kind_word in _TUI_TIMED else None)
            lines += ["  run \"$TUI_TEST\" %s" % " ".join(shell_word(w) for w in words), "  assert_success"]
            if action == "expect-exit":
                if not isinstance(value, str) or not value.isdigit() or int(value) > 255:
                    raise ValueError("an expect-exit step has an exit code of 0 to 255")
                state_words = tui_cmd.tui_words("state", session=session)
                # a regular expression with a closing delimiter: `--partial '"exited":1'` also passed for 10 to 19 and 127 (the real compact answer is `"exited":1,"last_command":null...`)
                lines += ["  run \"$TUI_TEST\" %s" % " ".join(shell_word(w) for w in state_words), "  assert_output --regexp %s" % shell_word('"exited":%d[,}]' % int(value))]
        lines += ["}"]
    return "\n".join(lines) + "\n"


def _expected_output(root: Path, text: object) -> Optional[Tuple[str, str]]:
    """`(mode, text)` for the `assert_output` of a run: the whole output when it is one short line, else the first line of it (`partial`); None when the output holds anything that was masked, changed by the
    sanitizer or looks like a secret, or has no line to assert. Only what a shell word can carry is returned (the caller still writes it through `shell_word`)."""
    if not isinstance(text, str):
        return None
    body = text.replace("\r\n", "\n").rstrip("\n")
    if not body.strip() or "***" in body or mask_text_keep_refs(body) != body or secrets_scrub.holds_value(body, root):
        return None
    lines = body.split("\n")
    if len(lines) == 1 and len(body) <= MAX_BATS_OUTPUT:
        return "exact", body
    first = next((line.strip() for line in lines if line.strip()), "")
    return ("partial", first) if first and len(first) <= MAX_BATS_OUTPUT else None


def _read_run_json(run_dir: Path, rel: str) -> object:
    """The JSON of a plain file of the run folder (no link on the way); None when it is missing, a link, too large or not JSON."""
    path = _regular(run_dir, rel)
    if path is None:
        return None
    try:
        return read_bounded_json(path, MAX_REPORT_BYTES, MAX_REPORT_DEPTH)
    except (ValueError, OSError, RecursionError):
        return None


def _program_of(root: Path, target: object, cache: Dict[str, Optional[List[str]]], notes: List[str]) -> Optional[List[str]]:
    """The words that start the program of the CLI target in the confirmed scope (`launch.run`): the first word of every `run` of the generated file. None, with a note, when the scope or the target is not usable."""
    key = target if isinstance(target, str) else ""
    if key not in cache:
        try:
            launch = target_run.launch_of(cmdkit.need_scope(root), key, root=root)
            cache[key] = list(launch.run) if launch.transport is None and launch.run else None
            if cache[key] is None:
                notes.append("%s has no program to run: no regression file" % plain_text(key, 60))
        except (cmdkit.Stop, target_run.Refused, ValueError) as exc:
            cache[key] = None
            notes.append("the program of %s is not known (%s): no regression file" % (plain_text(key, 60), plain_text(str(getattr(exc, "message", exc)), 100)))
    return cache[key]


def _cli_cases(root: Path, run_dir: Path, run_id: str, notes: List[str], dropped: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    """One case for each command whose runs all held what the run expected: `status: ok`, an `expect` that equals the exit, benign input, no timeout, no standard input, no `env` or `workdir` (a run made with --env or --workdir has no regression file), and the same exit in every record of
    the command (a command that once exited otherwise is not confirmed). The newest record gives the output."""
    folder = run_dir / "cli" / "runs"
    names = sorted((n for n in (_listing(folder) or []) if re.fullmatch(r"[0-9]{1,9}\.json", n)), key=lambda n: int(n.split(".")[0]))[:MAX_CASE_RECORDS]
    groups: Dict[Tuple[str, ...], List[Dict[str, Any]]] = {}
    for name in names:
        document = _read_run_json(run_dir, "cli/runs/" + name)
        if isinstance(document, dict) and document.get("schema") == cli_results.RUN_SCHEMA and isinstance(document.get("argv"), list) and all(isinstance(w, str) for w in document["argv"]):
            groups.setdefault(tuple(document["argv"]), []).append(document)
    cases: List[Dict[str, Any]] = []
    cache: Dict[str, Optional[List[str]]] = {}
    for argv, records in sorted(groups.items()):
        finished = [r for r in records if r.get("status") in cli_results.FINISHED]
        last = finished[-1] if finished else None
        if len({_dict(r).get("stdout") for r in finished}) > 1:                       # one command that printed different things in different runs: its output is not a fact, so no file
            notes.append("`%s` printed different output in different runs: no regression file" % plain_text(" ".join(argv), 80))
            continue
        if any(r.get("env") or r.get("workdir") for r in finished):                    # the bats runner runs in a project copy with a fixed environment and cannot reproduce them
            notes.append("`%s` was run with --env or --workdir: no regression file" % plain_text(" ".join(argv), 80))
            continue
        confirmed = (last is not None and last.get("status") == "ok" and isinstance(last.get("expect"), int) and not isinstance(last.get("expect"), bool) and last.get("exit") == last.get("expect")
                     and last.get("input") == "benign" and last.get("timed_out") is not True and last.get("stdin_sha256") is None and not last.get("input_counts")
                     and all(r.get("exit") == last.get("exit") and r.get("status") == "ok" for r in finished))
        if not confirmed:
            continue
        program = _program_of(root, last.get("target"), cache, notes)
        if program is None:
            continue
        name = "cli-" + hashlib.sha256("\x00".join(argv).encode("utf-8", "surrogatepass")).hexdigest()[:12]
        case: Dict[str, Any] = {"kind": "cli", "name": name, "run": run_id, "program": program, "argv": list(argv), "expect": last["exit"], "source": "runs/%s.json" % last.get("n")}
        expected = _expected_output(root, last.get("stdout")) if not last.get("counts") and not any(_dict(last.get("truncated")).values()) else None
        if expected is not None:
            case["stdout_mode"], case["stdout"] = expected
        cases.append(case)
    return cases


def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _tui_cases(root: Path, run_dir: Path, run_id: str, notes: List[str], dropped: List[Dict[str, str]]) -> List[Dict[str, Any]]:
    """The terminal session of the run as one case, when it is one that passed: the tui-test driver, a complete session (no failed step, no snapshot or removal that went wrong), at least one step, every step
    file there with `status: ok`, and no crash signal at the end. A tmux session has no bats form (the tui-test commands are what the file calls) and is left out with a note."""
    session = _read_run_json(run_dir, "cli/tui/session.json")
    if not isinstance(session, dict) or session.get("schema") != cli_results.SESSION_SCHEMA:
        return []
    if session.get("driver") != "tui-test":
        notes.append("the terminal session ran under %s: only a tui-test session becomes a bats file" % plain_text(str(session.get("driver")), 20))
        return []
    count = session.get("steps")
    if session.get("complete") is not True or not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= tui_cmd.MAX_STEPS:
        notes.append("the terminal session is incomplete or has no steps: no regression file")
        return []
    ended = _dict(session.get("exit"))
    if isinstance(ended.get("code"), int) and cli_results.crash_signal(ended["code"]) is not None:
        notes.append("the terminal program was killed by a signal: no regression file")
        return []
    steps: List[Dict[str, Any]] = []
    for n in range(1, count + 1):
        step = _read_run_json(run_dir, "cli/tui/steps/%d.json" % n)
        if not (isinstance(step, dict) and step.get("schema") == tui_cmd.STEP_SCHEMA and step.get("status") == "ok" and step.get("action") in tui_cmd.STEPS):
            notes.append("step %d of the terminal session is missing or did not pass: no regression file" % n)
            return []
        steps.append({"action": step["action"], "value": step.get("value")})
    program = session.get("program")
    if not isinstance(program, list) or not program or not all(isinstance(w, str) for w in program):
        return []
    digest = hashlib.sha256(json.dumps([program, steps], sort_keys=True).encode("utf-8", "surrogatepass")).hexdigest()
    return [{"kind": "tui", "name": "tui-" + digest[:12], "session": "qa-" + digest[12:20], "run": run_id, "program": list(program), "steps": steps, "source": "cli/tui/session.json"}]


def _bats_text_checked(root: Path, case: Dict[str, Any], notes: List[str], dropped: List[Dict[str, str]]) -> Optional[str]:
    """The text of the case, or None when it cannot be written. A value that `shell_word` refuses drops the CASE (an argv word, a program word, a typed text); an expected OUTPUT that it refuses, or that the
    masker or the project's secret values would change, only drops the assertion (the exit code is still asserted) and says so. A file that would still hold anything the masker or a secret value
    changes is dropped too, so that `write` never meets it."""
    plain = {k: v for k, v in case.items() if k not in ("stdout", "stdout_mode")}
    last = ""
    for trial in ([case, plain] if case.get("stdout") is not None else [plain]):
        try:
            text = bats_text(trial)
        except ValueError as exc:
            last = plain_text(str(exc), 160)
            continue
        if mask_text_keep_refs(text) != text or secrets_scrub.holds_value(text, root):
            last = "the file would hold a value that looks like a secret"
            continue
        if trial is plain and case.get("stdout") is not None:
            notes.append("%s: the output is not written (it holds a character or a value that cannot be), so only the exit code is asserted" % case["name"])
        return text
    dropped.append({"case": case.get("name", "?"), "reason": last})
    return None


def _stage_candidates(run_dir: Path, texts: Sequence[Tuple[str, str]]) -> None:
    """Write the generated files to `runs/<run>/cli/bats/candidates/`, and remove the `*.bats` files of an earlier plan that this one did not make. Never through a link."""
    folder = run_dir / BATS_STAGED
    for part in ("cli", "cli/bats", BATS_STAGED):
        here = run_dir / part
        if os.path.islink(str(here)) or (_there(here) and not os.path.isdir(str(here))):
            raise Exit(4, "%s is a link or not a folder" % part)
    folder.mkdir(parents=True, exist_ok=True)
    keep = {name for name, _text in texts}
    for name in _listing(folder) or []:
        if name.endswith(".bats") and name not in keep and _regular(run_dir, "%s/%s" % (BATS_STAGED, name)) is not None:
            os.unlink(str(folder / name))
    for name, text in texts:
        target = folder / name
        if target.is_symlink():
            raise Exit(4, "%s/%s is a link" % (BATS_STAGED, name))
        target.write_bytes(text.encode("utf-8"))


def _passed_bats(run_dir: Path, wanted: Mapping[str, str]) -> Tuple[Dict[str, Optional[str]], int]:
    """`({file name: None when it passed, else why not}, unusable)` for the names in `wanted` (name -> the SHA-256 of what `plan` generated). The newest result (the highest `cli/bats/<n>/result.json`) that names a
    file decides for it, and counts only when that run finished (`status: ok`), the file's own `passed` is true and the SHA-256 it ran is the one generated now (an edited file is not the file that passed).
    A newest result that cannot be read stops the search: it might have named the file, so an older pass must not decide for it (the rule of `_passed_hurl`)."""
    skipped = 0
    folders = _listing(run_dir / BATS_RESULTS) or []
    numbered = sorted((n for n in folders if re.fullmatch(r"[0-9]{1,9}", n)), key=int, reverse=True)
    decided: Dict[str, Optional[str]] = {}
    for count, number in enumerate(numbered):
        document = _read_run_json(run_dir, "%s/%s/result.json" % (BATS_RESULTS, number)) if count < MAX_REPORTS else None
        if not isinstance(document, dict) or document.get("schema") != "deep-qa/cli-bats@1" or not isinstance(document.get("files"), dict):
            skipped += 1
            break
        for name, row in document["files"].items():
            if name not in wanted or name in decided or not isinstance(row, dict):
                continue
            if document.get("status") != "ok":
                decided[name] = "the run did not finish (%s)" % plain_text(str(document.get("status")), 20)
            elif row.get("sha256") != wanted[name]:
                decided[name] = "edited since its run: the file that ran is not the file generated now"
            elif row.get("passed") is True:
                decided[name] = None
            else:
                decided[name] = "it did not pass (%s failed, %s skipped of %s tests)" % (row.get("failed"), row.get("skipped"), row.get("tests"))
    return decided, skipped


def _bats_files(root: Path, run_dir: Path, run_id: str, add, held: Optional[Dict[str, bytes]] = None) -> Dict[str, Any]:
    """The plan's `bats` section: the cases of the run's CLI runs and terminal session, their generated files staged in the run folder, and those that a `cli_cmd.py regress` run passed added
    to the files `write` copies (`tests/bats/deep-qa/<name>.bats`). Nothing here starts a process."""
    section: Dict[str, Any] = {"candidates": [], "passed": [], "not_passed": [], "dropped": [], "notes": [], "staged": BATS_STAGED}
    if _listing(run_dir / "cli") is None:
        return section
    notes: List[str] = section["notes"]
    dropped: List[Dict[str, str]] = section["dropped"]
    cases = _cli_cases(root, run_dir, run_id, notes, dropped) + _tui_cases(root, run_dir, run_id, notes, dropped)
    if len(cases) > MAX_BATS_CASES:
        notes.append("%d cases: the first %d are written" % (len(cases), MAX_BATS_CASES))
        cases = cases[:MAX_BATS_CASES]
    texts: List[Tuple[str, str]] = []
    kinds: Dict[str, str] = {}
    for case in cases:
        text = _bats_text_checked(root, case, notes, dropped)
        if text is not None:
            texts.append((case["name"] + ".bats", text))
            kinds[case["name"] + ".bats"] = case["kind"]
    if held is not None:                              # a pulled run is never written: what `write` reads is kept in memory
        held.update({"%s/%s" % (BATS_STAGED, name): text.encode("utf-8") for name, text in texts})
    elif texts or _there(run_dir / BATS_STAGED):
        _stage_candidates(run_dir, texts)
    wanted = {name: hashlib.sha256(text.encode("utf-8")).hexdigest() for name, text in texts}
    section["candidates"] = [{"name": name, "kind": kinds[name], "sha256": wanted[name]} for name, _text in texts]
    decided, skipped = _passed_bats(run_dir, wanted)
    if skipped:
        notes.append("the newest regression result could not be read: no older result decides for a file")
    for name, _text in texts:
        reason = decided.get(name, "no `cli_cmd.py regress` run has run it yet")
        if reason is not None:
            section["not_passed"].append({"name": name, "reason": reason})
            continue
        section["passed"].append(name)
        add("%s/%s" % (BATS_STAGED, name), "%s/%s" % (BATS_DIR, name), sha256=wanted[name])
    return section


def _bats_dev_pins(kept_kinds: Sequence[str]) -> Dict[str, str]:
    """The dev dependencies of the bats files that stay: the pinned bats trio for any, and the pinned `tui-test` for a terminal session. An empty dict for no file."""
    pins: Dict[str, str] = {}
    if kept_kinds:
        for tool, label, version, commit in bats_pins():
            pins[label] = "v%s at %s" % (version, commit)
        if any(kind == "tui" for kind in kept_kinds):
            pins["tui-test"] = str(provision.load_lock()["tools"]["tui-test"]["version"])
    return pins


# ---------------------------------------------------------------- Telegram framework seam tests

TG_SCHEMA = "deep-qa/tg-seams@1"
TG_RESULTS = "telegram/seams"            # `tg_cmd.py seams` writes telegram/seams/<n>/result.json
TG_STAGED = "telegram/codify"            # what `plan` regenerates, written into the run folder so that `write` reads and checks it like any other source
TG_DESTINATIONS = (tg_gen.PY_DIR + "/", tg_gen.TS_DIR + "/")
TG_DEV_DEPENDENCIES = {"py": {"pytest": "any release (the generated file is plain pytest functions)"},
                       "ts": {"node": "22.18 or later (runs the generated TypeScript file with node:test; no package is added)"}}
_TG_NAMES = {tg_gen.file_name(_f, _c): (_f, _c) for _f in tg_gen.FRAMEWORKS for _c in tg_gen.CASES}


def is_tg_file(dst: str) -> bool:
    """True for the destination of a generated Telegram test: a file of the fixed set of `tg_gen.destination`, in the two folders the MCP tests also use."""
    return dst.startswith(TG_DESTINATIONS) and posixpath.basename(dst) in _TG_NAMES and dst == tg_gen.destination(*_TG_NAMES[posixpath.basename(dst)])


def _stage_tg(run_dir: Path, texts: Sequence[Tuple[str, str]]) -> None:
    """Write the regenerated files to `runs/<run>/telegram/codify/` and remove the generated files of an earlier plan that this one did not make. Never through a link."""
    folder = run_dir / TG_STAGED
    for part in ("telegram", TG_STAGED):
        here = run_dir / part
        if os.path.islink(str(here)) or (_there(here) and not os.path.isdir(str(here))):
            raise Exit(4, "%s is a link or not a folder" % part)
    folder.mkdir(parents=True, exist_ok=True)
    keep = {name for name, _text in texts}
    for name in _listing(folder) or []:
        if name in _TG_NAMES and name not in keep and _regular(run_dir, "%s/%s" % (TG_STAGED, name)) is not None:
            os.unlink(str(folder / name))
    for name, text in texts:
        target = folder / name
        if target.is_symlink():
            raise Exit(4, "%s/%s is a link" % (TG_STAGED, name))
        target.write_bytes(text.encode("utf-8"))


def _tg_decided(run_dir: Path) -> Tuple[Dict[str, Tuple[Optional[str], Optional[str]]], int]:
    """`({file name: (why not, the regenerated text)}, unusable)`. The newest result (the highest `telegram/seams/<n>/result.json`) that names a file decides for it. A file passes only when that run finished
    (`status: ok`), the file's own `passed` is true, its name and framework belong to the fixed set, and the text `tg_gen.build` regenerates now from the values that run kept hashes to the SHA-256 it ran
    (a template that changed, or a value that was edited or masked, is not the file that passed). A newest result that cannot be read stops the search: an older pass must not decide for a file it might have named."""
    skipped = 0
    folders = _listing(run_dir / TG_RESULTS) or []
    numbered = sorted((n for n in folders if re.fullmatch(r"[0-9]{1,9}", n)), key=int, reverse=True)
    decided: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    for count, number in enumerate(numbered):
        document = _read_run_json(run_dir, "%s/%s/result.json" % (TG_RESULTS, number)) if count < MAX_REPORTS else None
        if not isinstance(document, dict) or document.get("schema") != TG_SCHEMA or not isinstance(document.get("files"), dict):
            skipped += 1
            break
        for name, row in document["files"].items():
            if name in decided or not isinstance(name, str) or name not in _TG_NAMES or not isinstance(row, dict):
                continue
            framework, case = _TG_NAMES[name]
            if document.get("status") != "ok":
                decided[name] = ("the run did not finish (%s)" % plain_text(str(document.get("status")), 20), None)
            elif document.get("framework") != framework or row.get("case") != case:
                decided[name] = ("the result names another framework or case than the file does", None)
            elif row.get("passed") is not True:
                decided[name] = ("it did not pass (see its tests in telegram/seams/%s/result.json)" % number, None)
            else:
                values = document.get("values")
                try:
                    built = tg_gen.build(framework, case, values if isinstance(values, dict) else None)
                except (ValueError, tg_gen.TemplateError):
                    built = None
                text = built.files.get(name) if built is not None else None
                if text is None:
                    decided[name] = ("it cannot be regenerated from the values of its run", None)
                elif hashlib.sha256(text.encode("utf-8")).hexdigest() != row.get("sha256"):
                    decided[name] = ("edited since its run: the file regenerated now is not the file that ran", None)
                else:
                    decided[name] = (None, text)
    return decided, skipped


def _tg_files(run_dir: Path, add, held: Optional[Dict[str, bytes]] = None) -> Dict[str, Any]:
    """The plan's `telegram` section: the generated seam tests that a `tg_cmd.py seams` run passed, staged in the run folder and added to the files `write` copies. Nothing here starts a process."""
    section: Dict[str, Any] = {"passed": [], "not_passed": [], "notes": [], "staged": TG_STAGED}
    if _listing(run_dir / TG_RESULTS) is None:
        return section
    decided, skipped = _tg_decided(run_dir)
    if skipped:
        section["notes"].append("the newest seam result could not be read: no older result decides for a file")
    texts: List[Tuple[str, str]] = []
    for name in sorted(decided):
        reason, text = decided[name]
        if reason is not None or text is None:
            section["not_passed"].append({"name": name, "reason": reason or "no text"})
            continue
        texts.append((name, text))
        section["passed"].append(name)
    if held is not None:
        held.update({"%s/%s" % (TG_STAGED, name): text.encode("utf-8") for name, text in texts})
    elif texts or _there(run_dir / TG_STAGED):
        _stage_tg(run_dir, texts)
    for name, text in texts:
        framework, case = _TG_NAMES[name]
        add("%s/%s" % (TG_STAGED, name), tg_gen.destination(framework, case), sha256=hashlib.sha256(text.encode("utf-8")).hexdigest())
    return section


def _source(root: Path, run_id: str, folder: Optional[str]) -> Tuple[Path, bool]:
    """`(the run folder to read, whether it is a pulled copy)`. No `folder`: the project's own run folder, Exit 2 when there is none. With `folder` (`--dir`): checked exactly as `pilot.py --dir` is
    (`pilot._run_folder`: a run folder of this project or a complete pulled copy below `.deep-qa/remote`; a copy marked incomplete is refused), and it must be a copy of the run `run_id`. A pulled copy is
    never written, and its ledger is never appended to."""
    if folder is None:
        return app_model.need_run(root, run_id), False
    try:
        path = pilot._run_folder(root, run_id, folder)
    except cmdkit.Stop as exc:
        raise Exit(2 if exc.code == 2 else 5, exc.message)
    parts = pilot.copy_parts(path.name)
    if parts is None or parts[0] != run_id:
        raise Exit(2, "--dir holds a copy of another run than --run %s" % run_id)
    return path, os.path.realpath(str(path)) != os.path.realpath(str(paths.run_dir(root, run_id)))


def plan(root: Path, run_id: str, folder: Optional[str] = None, mcp_framework: Optional[str] = None, mcp_server: Optional[str] = None) -> dict:
    """What `write` would do: `{branch, worktree, files: [{src, dst}], dev_dependencies, skipped, refused, web: {not_passed, smoke}, hurl: {notes}, warnings, mcp: {unsupported, notes}, bats: {candidates, passed, not_passed, dropped, notes}, telegram: {passed, not_passed, notes}}`. `src` is
    relative to the run folder, `dst` to the project root; a Maestro file's entry also holds the `sha256` of the bytes that were checked, a flow's its `surface`. `refused` lists the Maestro flows that passed
    and were not copied, each `{flow, reason}`, and every file `refusal` turns down (with the specs that import a refused helper), each `{file, reason}`. Raises Exit(2) for a run that does not exist. `folder` is the run folder of `--dir` (see `_source`); the plan then has `pulled`, that folder."""
    return _plan(Path(root), run_id, folder, mcp_framework, mcp_server)[0]


def _plan(root: Path, run_id: str, folder: Optional[str], mcp_framework: Optional[str] = None, mcp_server: Optional[str] = None) -> Tuple[dict, Dict[str, bytes], Path, bool]:
    """`(the plan, the generated files held in memory, the run folder read, whether it was pulled)`: `plan` for the caller that only prints, `write` for the one that copies. Nothing is written into a pulled copy:
    the generated files of its MCP, CLI and Telegram sources are kept in the returned dictionary under the run-relative paths of their `src`."""
    run_dir, pulled = _source(root, run_id, folder)
    held: Optional[Dict[str, bytes]] = {} if pulled else None
    try:
        document = flows.load(run_dir)
    except ValueError as exc:
        raise Exit(5, str(exc))
    base = test_dir(root) + "/deep-qa"
    files: List[Dict[str, str]] = []
    taken: Set[str] = set()

    def add(src: str, dst: str, **extra: str) -> None:
        if dst not in taken:
            taken.add(dst)
            files.append({"src": src, "dst": dst, **extra})

    chosen, web_left = _web_specs(run_dir, document)
    specs = sorted(set(chosen))
    helpers_of: Dict[str, List[str]] = {}
    for spec in specs:
        add("%s/%s" % (PROJECT, spec), "%s/%s" % (base, spec))
        helpers_of[spec] = pw_project.spec_helpers(run_dir / PROJECT, spec)      # what the spec imports from specs/, kept as laid out
        for helper in helpers_of[spec]:
            add("%s/%s" % (PROJECT, helper), "%s/%s" % (base, helper))
    if specs:
        for name in (FIXTURE, POLICY):
            add("%s/%s" % (PROJECT, name), "%s/%s" % (base, name))

    skipped = 0
    for name in _listing(run_dir / "api" / "flows") or []:           # the files of api/flows/ are what an agent wrote before a run: they are never copied, only the copy that ran is
        if not name.endswith(".hurl"):
            continue
        if _HURL_NAME_RE.fullmatch(name) is None or ".." in name:
            raise Exit(4, "api/flows holds a file with an unusable name: %s" % mask_text(repr(name))[:100])
        if _regular(run_dir, "api/flows/" + name) is None:
            skipped += 1
    decided, bad, hurl_notes = _passed_hurl(run_dir)
    skipped += bad
    hurl_refused: List[Dict[str, str]] = []
    for name in sorted(decided):                    # what ran decides: the copy its folder kept, and no other file in its place
        passed, copy, expected = decided[name]
        if not passed:
            continue
        if copy is None:
            hurl_refused.append({"file": "%s/%s" % (HURL_DIR, name), "reason": "its report passed it, but the copy that ran (%s) is missing, a link or too big, so nothing says which file passed; "
                                 "the file of api/flows/ is not used in its place" % expected})
            continue
        add(copy, "%s/%s" % (HURL_DIR, name))

    refused, unreadable = _mobile_files(root, run_dir, run_id, document, add)
    refused = hurl_refused + refused
    skipped += unreadable
    unsupported, mcp_notes, mcp_pins = _mcp_files(root, run_dir, run_id, add, held, mcp_framework, mcp_server)
    bats = _bats_files(root, run_dir, run_id, add, held)
    telegram = _tg_files(run_dir, add, held)

    project = root if pulled else secrets_scrub.root_of(run_dir)
    unbound = _bind_specs(run_dir, files, base, specs, helpers_of)
    bad = _refused_sources(run_dir, files, project, held)
    bad = {**unbound, **bad}                        # a secret, or a check of the run, is the more telling reason when a file fails both
    if bad:
        files, left = _leave_out(files, bad, base, specs, helpers_of)
        refused = refused + left
    listed = {f["dst"] for f in files}
    pins: Dict[str, str] = {}
    if any("%s/%s" % (base, spec) in listed for spec in specs):
        try:
            packages = provision.load_lock()["tools"]["web-node"]["packages"]
            pins = {name: packages[name] for name in PINNED}
        except (provision.IntegrityError, KeyError, TypeError) as exc:
            raise Exit(5, "tools.lock.json has no pins for %s (%s)" % (", ".join(PINNED), type(exc).__name__))
    pins.update(_kept_pins(files, base, mcp_pins, bats, telegram))
    warnings: List[str] = []

    def companion(name: str, text: str, dst: str) -> None:
        """Stage a generated file of the branch unless the secret check turns it down: it is then refused like any copied file (listed in `refused` with its reason, never a value; a warning says so) and the tests are still written."""
        why = refusal(text, dst, project) if project is not None else None
        if why is None:
            _companion(run_dir, held, name, text, dst, add)
        else:
            refused.append({"file": dst, "reason": why})
            warnings.append("%s is left out: it %s" % (dst, why))

    if any("%s/%s" % (base, spec) in listed for spec in specs):          # a spec that was refused leaves no config behind
        config_dst = "%s/%s" % (base, CONFIG_NAME)
        companion(CONFIG_NAME, _playwright_config(config_dst, run_id), config_dst)
    branch = BRANCH_PREFIX + run_id
    result = {"branch": branch, "worktree": str(root / STATE_FOLDER / run_id), "files": files,
              "dev_dependencies": pins, "skipped": skipped, "refused": refused, "web": {"not_passed": web_left, "smoke": _smoke_specs(run_dir, specs)}, "hurl": {"notes": hurl_notes}, "mcp": {"unsupported": unsupported, "notes": mcp_notes},
              "bats": bats, "telegram": telegram, "warnings": warnings}
    if pulled:
        result["pulled"] = _shown(root, run_dir)
    if files:
        companion("RUNNING.md", _running_text(root, run_dir, run_id, document, result, base), RUNNING_DST)
    try:
        _keep_existing_companions(root, result["files"], warnings)         # the plan the human agrees to is the commit: a file the project already holds from an earlier codify is not listed
    except Exit:
        pass                                                               # not a repository, or no commit yet: `write` says so itself, before it writes anything
    warning = mcp_warning(result)
    if warning is not None:
        warnings.append(warning)
    return result, held or {}, run_dir, pulled


def _kept_pins(files: Sequence[Dict[str, str]], base: str, mcp_pins: Mapping[str, str], bats: Mapping[str, Any], telegram: Mapping[str, Any]) -> Dict[str, str]:
    """The dev dependencies of the MCP, bats and Telegram files that are left in `files` after the refusals: a pin is printed only for a file that is kept. A file `refusal` turned down needs nothing installed."""
    kept = {f["dst"] for f in files}
    pins: Dict[str, str] = {}
    if any(_layer_of(f, base) == "mcp" for f in files):
        pins.update(mcp_pins)
    kinds = {c["name"]: c["kind"] for c in bats["candidates"]}
    pins.update(_bats_dev_pins([kinds[name] for name in bats["passed"] if "%s/%s" % (BATS_DIR, name) in kept]))
    for name in telegram["passed"]:
        framework, case = _TG_NAMES[name]
        if tg_gen.destination(framework, case) in kept:
            pins.update(TG_DEV_DEPENDENCIES[tg_gen.LANGUAGE[framework]])
    return pins


def _leave_out(files: List[Dict[str, str]], bad: Dict[str, str], base: str, specs: Sequence[str], helpers_of: Mapping[str, Sequence[str]]) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """`(files without what `write` must not copy, the `refused` entries for them)`. `bad` holds the files `refusal` turned down. A spec that imports a refused helper (the walk of `pw_project.spec_helpers`), or needs a
    refused fixture or policy, is refused with it; a helper, the fixture and the policy that no spec left needs are not written. Every refused file is listed with its reason, in the order of `files`."""
    reasons = dict(bad)
    infra = ["%s/%s" % (base, name) for name in (FIXTURE, POLICY)]
    group = set(infra)
    for spec in specs:
        group.update("%s/%s" % (base, helper) for helper in helpers_of[spec])
    for spec in specs:
        dst = "%s/%s" % (base, spec)
        if dst in reasons:
            continue
        for need in ["%s/%s" % (base, helper) for helper in helpers_of[spec]] + infra:
            if need in reasons:
                reasons[dst] = "it %s %s, which is refused" % ("needs" if need in infra else "imports", need)
                break
    kept = [spec for spec in specs if "%s/%s" % (base, spec) not in reasons]
    spec_dsts = {"%s/%s" % (base, spec) for spec in specs}
    needed = set(infra) if kept else set()
    for spec in kept:
        needed.update("%s/%s" % (base, helper) for helper in helpers_of[spec])
    unused = {dst for dst in group - needed - spec_dsts if dst not in reasons}
    left = [{"file": f["dst"], "reason": reasons[f["dst"]]} for f in files if f["dst"] in reasons]
    return [f for f in files if f["dst"] not in reasons and f["dst"] not in unused], left


def _shown(root: Path, folder: Path) -> str:
    """The folder as a path below the project when it is one, else as it is."""
    try:
        return Path(os.path.realpath(str(folder))).relative_to(os.path.realpath(str(root))).as_posix()
    except ValueError:
        return str(folder)


# ---------------------------------------------------------------- what the run's own checks refuse, and the digest of a pass

def _differs_from_asset(name: str, text: str) -> Optional[str]:
    """Why the fixture or the policy module `name` of the run's project is not what web-qa put there, or None when it is. `pw_project.py init` copies both (`pw_project.ASSET_FILES`) from web-qa's `assets/` and `check_project`
    compares their SHA-256 with the assets before every run; the same comparison is made here, with the same helper and the same list, so a copy that was edited after the run began is refused and takes every spec with it. The policy
    module is an asset like the fixture (it is copied, never generated for a run), so its bytes are compared with the asset, not with a generator's output."""
    if name not in pw_project.ASSET_FILES:
        return None
    expected = pw_project._sha256_file(pw_project.ASSETS / name)
    if expected is not None and hashlib.sha256(text.encode("utf-8")).hexdigest() == expected:
        return None
    return "differs from the plugin's copy of %s (web-qa's assets, which every run's project starts from and which `pw_project.py test` checks before each run), so it is not the file the specs ran against" % name


def _unsafe(item: Mapping[str, str], text: str) -> Optional[str]:
    """Why the check that the run applied to this kind of file turns it down, or None: web-qa's `refused_token` for a spec and for a helper of `specs/` (a Node module, `process`, a request context: what reaches around the browser
    policy), api-qa's `check_hurl` for a Hurl file (a request outside `{{base_url}}`, an `[Options]` key such as `output` or `cacert`, a `file,<path>;` body). The fixture and the policy are the plugin's own files: their bytes must be the assets' (`_differs_from_asset`) and nothing else is read in them.
    A copy is a file somebody will run on their own machine, so what the run would have refused is refused here too, whoever changed the file after its pass."""
    src, dst = item["src"], item["dst"]
    if src.startswith(PROJECT + "/specs/") and src.endswith(pw_project.SOURCE_SUFFIXES):
        token = pw_project.refused_token(text, posixpath.dirname(src[len(PROJECT) + 1:]))
        if token is not None:
            return "reaches around the browser policy (%s), which the check of the web run refuses" % plain_text(token, 100)
    elif src in (PROJECT + "/" + FIXTURE, PROJECT + "/" + POLICY):
        return _differs_from_asset(src[len(PROJECT) + 1:], text)
    elif dst.startswith(HURL_DIR + "/") and dst.endswith(".hurl"):
        try:
            api_cmd.check_hurl(text)
        except api_cmd.Refused as exc:
            parts = str(exc).split(": ")                    # "line 3: <the rule>: <the line itself>": the line is the file's own text and is not repeated
            rule = ": ".join(parts[:2]) if parts[0].startswith("line ") else parts[0]
            return "is refused by the Hurl check of the api run (%s)" % mask_text(plain_text(rule, 160))
    return None


def _spec_notes(run_dir: Path) -> Dict[str, Mapping[str, object]]:
    """`{path below web/project: the `spec_files` of the newest note that holds it}` from the ledger of the run: the notes of the web surface that `pw_project.py test` wrote before each run of a spec (`SPEC_NOTE`). Only
    the entries before the first break of the hash chain count, so a note that was edited or added after the chain broke says nothing; a ledger that is a link, is too big or cannot be read says nothing either. The ledger is read, never locked or
    written (a pulled copy is never written)."""
    path = _regular(run_dir, "ledger.jsonl")
    if path is None:
        return {}
    try:
        if os.lstat(str(path)).st_size > MAX_LEDGER_BYTES:
            return {}
        verified = ledger.verify_unlocked(path)
        data = path.read_bytes()
    except (OSError, ValueError, RecursionError):
        return {}
    latest: Dict[str, Mapping[str, object]] = {}
    for raw in data.split(b"\n")[:verified.entries]:
        try:
            entry = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            break
        if not isinstance(entry, dict) or entry.get("event") != "note" or entry.get("surface") != "web":
            continue
        detail = entry.get("detail")
        held = detail.get(SPEC_NOTE) if isinstance(detail, dict) else None
        if isinstance(held, dict):
            for name in held:
                if isinstance(name, str):
                    latest[name] = held
    return latest


def _bind_specs(run_dir: Path, files: List[Dict[str, str]], base: str, specs: Sequence[str], helpers_of: Mapping[str, Sequence[str]]) -> Dict[str, str]:
    """`{destination: reason}` for every spec and helper whose bytes are not the bytes that passed. A spec passed because the run of that spec passed, and `pw_project.py test` wrote a note of the SHA-256 of the spec and of every
    helper its scan read before it ran: the newest note that names the spec is the one of its newest run. A spec or helper with no such digest (an older run, a ledger that cannot be trusted) is refused with `NO_DIGEST`, one whose bytes differ with
    `EDITED_SINCE`. A file that holds its digest gets it as the `sha256` of its entry, so `write` reads exactly those bytes (`_fetch`). A helper that fails for one spec is refused for all, and every spec that imports it with it (`_leave_out`).
    The fixture and the policy have no digest of the run: they are the plugin's own files, and `_unsafe` compares them with the assets."""
    notes = _spec_notes(run_dir)
    items = {item["dst"]: item for item in files}
    bad: Dict[str, str] = {}
    held: Dict[str, str] = {}
    for spec in specs:
        recorded = notes.get(spec) or {}
        for path in [spec] + list(helpers_of[spec]):
            dst = "%s/%s" % (base, path)
            if dst not in items or dst in bad:
                continue
            expected = recorded.get(path)
            expected = expected if isinstance(expected, str) and _DIGEST_RE.fullmatch(expected) else None
            actual = _copy_digest(run_dir, "%s/%s" % (PROJECT, path))
            if actual is None:                                   # missing, unreadable, a link or too big: `write` stops on it with its own message
                continue
            if expected is None:
                bad[dst] = NO_DIGEST
            elif actual != expected:
                bad[dst] = EDITED_SINCE
            else:
                held[dst] = actual
    for dst, digest in held.items():
        if dst not in bad:
            items[dst]["sha256"] = digest
    return bad


# ---------------------------------------------------------------- what refuses a file

_WRITE_REF = "; write a reference such as ${VAR} instead"
_CODE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py")
_DATA_SUFFIXES = (".hurl", ".yaml", ".yml", ".json")
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
_REF = r"(?:\$\{\{[^}\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\}|\{\{[A-Za-z_][A-Za-z0-9_.-]*\}\})"       # `${NAME}`, `{{name}}` and a CI `${{ expression }}`
_REF_ONLY_RE = re.compile(r"%s(?::%s)*" % (_REF, _REF))
_SCHEME_RE = re.compile(r"(?:bearer|basic|token|digest|jwt)(?:[ \t]+|\Z)", re.IGNORECASE)
_KEPT_WORDS = frozenset(("true", "false", "null", "~"))
_NUMBER_RE = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_TOKEN_CHARS_RE = re.compile(r"[A-Za-z0-9+/=_~.-]+")
_HEX_RUN_RE = re.compile(r"[0-9A-Fa-f]{32,}")
_BASE64_RUN_RE = re.compile(r"[A-Za-z0-9+/]{32,}={0,2}")
_UUID_RE = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{3,}\.[A-Za-z0-9_-]{3,}\.[A-Za-z0-9_-]*")
_JWT_SHAPE_RE = re.compile(r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
MIN_ISSUED_CHARS = 20
MAX_LITERAL_CHARS = 4096                  # a string literal is read up to this length; what is longer is judged by its start
MIN_ISSUED_ENTROPY = 3.5
_CODE_NAME_RE = re.compile(r"""(?<![\w$.-])([A-Za-z_$][\w$.-]*)(["']?)([ \t]*)([:=])([ \t]*)""")
_NEXT_LINE_RE = re.compile(r"\r?\n[ \t]*")                      # the value of `token =` that stands on the next line
_ANNOTATION_RE = re.compile(r"""[A-Za-z_$][\w$.\[\]<>,| \t]{0,80}?(?<![=!<>])=(?![=>])[ \t]*""")          # `str = ` of `token: str = "x"` and `string = ` of `const token: string = 'x'`
_BEARER_CONCAT_RE = re.compile(r"""\bBearer[ \t]*["'`][ \t]*\+[ \t]*(?=["'`])""", re.IGNORECASE)         # the scheme word as one string, a plus, then the literal as the next string
_BARE_VALUE_RE = re.compile(r"""[^\s&'"`,;)}\]]{1,512}""")
_BEARER_RE = re.compile(r"""\bBearer[ \t]+([^\s'"`,;)}\]]+)""", re.IGNORECASE)
_USERINFO_RE = re.compile(r"""(?<![A-Za-z0-9+.-])[A-Za-z][A-Za-z0-9+.-]{0,31}://[^/\s:@'"`]+:([^/\s@'"`]+)@""")
_SECTION_RE = re.compile(r"\[([A-Za-z]+)\]")
_ENTRY_RE = re.compile(r"(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS|CONNECT|TRACE|HTTP)\b")
_KEY_LINE_RE = re.compile(r"""^\s*(?:-[ \t]+)?["']?([^\s:"'=\[\]{}]+)["']?[ \t]*:[ \t]*(.*)$""")
_INLINE_PAIR_RE = re.compile(r"""["']([^"'\s:]{1,80})["'][ \t]*:[ \t]*("(?:[^"\\]|\\.)*"|'[^']*'|[^\s,}\]]+)""")
_QUERY_PAIR_RE = re.compile(r"""(?:^|(?<=[?&;\s"']))([A-Za-z0-9_.\[\]-]+)=([^&\s"'#]*)""")
_AUTH_HEADER_RE = re.compile(r"""\b((?:Proxy-)?Authorization|Cookie|Set-Cookie)[ \t]*:[ \t]*([^'"\n]+)""", re.IGNORECASE)
_FREE_SECTIONS = frozenset(("captures", "asserts"))          # a capture names a query and an assert an expectation: neither sends a credential
_ANY_NAME_SECTIONS = frozenset(("basicauth", "cookies"))     # every key of these sections is a credential


def _entropy(text: str) -> float:
    counts = Counter(text)
    return -sum(n / len(text) * math.log2(n / len(text)) for n in counts.values())


MAX_WORD_CHARS = 12
MAX_PART_CHARS = 16                       # a part of this length or more is not a word a person strung together


def _is_word(part: str) -> bool:
    """A short lowercase alphabetic part: `secret`, `token`, `test`. A random alphabetic run (`AbCdEf...`) is not one, however alphabetic it is."""
    return 0 < len(part) <= MAX_WORD_CHARS and part.isascii() and part.isalpha() and part.islower()


def _is_random_part(part: str) -> bool:
    """A part that mixes letters and digits and is spread over many characters (`4eC39HqLyjWDarjtT1zdp7dc`), or a long run of mixed case: what a service issues."""
    if len(part) < 8:
        return False
    mixed = re.search(r"[0-9]", part) is not None and re.search(r"[A-Za-z]", part) is not None
    return mixed and _entropy(part) >= MIN_ISSUED_ENTROPY


def looks_issued(value: str) -> bool:
    """Whether a string reads as a credential somebody issued rather than one a person wrote for a test: a JWT (three base64url segments), a hex run of 32 or more, a base64 run of 32 or more with letters of both cases and
    digits, or at least `MIN_ISSUED_CHARS` characters of one token alphabet with a letter, a digit and an entropy of `MIN_ISSUED_ENTROPY` bits a character. A short word, a phrase, words joined by `-`, `_` or `.`, a UUID and a
    string with a space are not."""
    if _JWT_RE.fullmatch(value):
        return True
    if _JWT_SHAPE_RE.fullmatch(value) and re.search(r"[0-9]", value) and _entropy(value) >= 3.3:
        return True
    if len(value) < MIN_ISSUED_CHARS or _TOKEN_CHARS_RE.fullmatch(value) is None or _UUID_RE.fullmatch(value):
        return False
    if _HEX_RUN_RE.fullmatch(value):
        return True
    has_digit, has_letter = re.search(r"[0-9]", value) is not None, re.search(r"[A-Za-z]", value) is not None
    if _BASE64_RUN_RE.fullmatch(value) and has_digit and re.search(r"[a-z]", value) and re.search(r"[A-Z]", value):
        return True
    parts = re.split(r"[-_.]", value)
    words = [part for part in parts if _is_word(part)]
    if any(len(part) >= MAX_PART_CHARS or (part not in words and _is_random_part(part)) for part in parts):          # `sk_live_<24 random>`: a long or high-entropy part is the issued one, whatever words stand beside it
        return True
    if len(parts) >= 3 and 2 * len(words) >= len(parts):          # `secret-token-for-test-1234`: words a person strung together
        return False
    return has_digit and has_letter and _entropy(value) >= MIN_ISSUED_ENTROPY


def _issued_in_code(value: str) -> bool:
    """A string literal of a code file after a secret-named key or `Bearer`: refused only when it looks issued; a reference, a template built from variables and a short or plainly made-up word are written."""
    value = value.strip()
    scheme = _SCHEME_RE.match(value)
    if scheme:
        value = value[scheme.end():].strip()
    if "${" in value or "{{" in value or value.startswith("{"):
        return False
    return looks_issued(value)


def _quoted(text: str, position: int) -> str:
    """The text of the string literal that opens at `position`, up to its closing quote on the same line (the rest of the line when there is none)."""
    quote, i = text[position], position + 1
    stop = min(len(text), position + 1 + MAX_LITERAL_CHARS)
    while i < stop and text[i] != "\n":
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            break
        i += 1
    return text[position + 1:i]


def _line_of(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _code_hit(text: str) -> Optional[int]:
    """The line of the first issued-looking literal of a code file after a secret-named key (`name: 'x'`, `name = "x"`, `token: str = "x"` with a type annotation, a literal on the next line, `?name=x` in a string), after `Bearer`
    (also when the scheme word and the literal are two strings joined by a plus), or as the password of a URL; None when there is none. A name followed by an identifier, a parameter, a property access, a call or any other expression is no literal, and a template literal that holds
    `${...}` is built from variables."""
    for found in _CODE_NAME_RE.finditer(text):
        if SENSITIVE_NAME_RE.search(found.group(1)) is None:
            continue
        position = found.end()
        char = text[position:position + 1]
        if char in ("\n", "\r"):                               # `const token =` then the literal on the next line
            line = _NEXT_LINE_RE.match(text, position)
            if line is not None:
                position = line.end()
                char = text[position:position + 1]
            else:
                continue
            if not char or char not in "\"'`":
                continue
        if char and char in "\"'`":
            value = _quoted(text, position)
        elif found.group(4) == ":" and char and char not in "\"'`":      # `token: str = "x"`: a type, then `=`, then the literal
            typed = _ANNOTATION_RE.match(text, position)
            if typed is None or typed.end() >= len(text) or text[typed.end()] not in "\"'`":
                continue
            value = _quoted(text, typed.end())
        elif found.group(4) == "=" and not found.group(3) and not found.group(5) and char and char not in "=>":
            bare = _BARE_VALUE_RE.match(text, position)
            value = bare.group(0) if bare else ""
        else:
            continue
        if _issued_in_code(value):
            return _line_of(text, found.start())
    for found in _BEARER_RE.finditer(text):
        if _issued_in_code(found.group(1)):
            return _line_of(text, found.start())
    for found in _BEARER_CONCAT_RE.finditer(text):
        if _issued_in_code(_quoted(text, found.end())):
            return _line_of(text, found.start())
    for found in _USERINFO_RE.finditer(text):
        if _issued_in_code(found.group(1)):
            return _line_of(text, found.start())
    return None


def _literal(value: str) -> Optional[str]:
    """The literal a value of a data position (a header, a cookie, a query or form value, a JSON or YAML value) holds, or None when it holds none: what is left after the quotes and a scheme word, unless that is empty, `true`,
    `false`, `null`, a number, the start of a nested structure, or made of `${NAME}` / `{{name}}` references alone."""
    value = value.strip().rstrip(",").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    scheme = _SCHEME_RE.match(value)
    if scheme:
        value = value[scheme.end():].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1].strip()
    if not value or value.lower() in _KEPT_WORDS or _NUMBER_RE.fullmatch(value) or _REF_ONLY_RE.fullmatch(value):
        return None
    return value if re.match(_REF, value) is not None or value[0] not in "{[|>&*!" else None        # a reference with a literal next to it is a literal


_MIXED_RUN_RE = re.compile(r"[A-Za-z0-9+_=-]{32,}")


def _issued_label(text: str) -> Optional[str]:
    """The kind of credential somebody issued that `text` holds (`"GitHub token"`, `"Telegram bot token"`, `"JWT"`, `"private key"`, ...), or None: a vendor format of `secrets_scrub.PRODUCTION_SHAPES` (the one table of them: AWS,
    GitHub, Slack, Stripe live keys, a Telegram bot token and the rest), a JWT or a private-key block. The label never holds any of the value."""
    label = secrets_scrub.production_shape(text)
    if label is not None:
        return label
    if _JWT_RE.search(text) is not None:
        return "JWT"
    return "private key" if _PRIVATE_KEY_RE.search(text) is not None else None


def _issued_format(text: str) -> bool:
    """Whether `text` holds a credential in a format somebody issued (`_issued_label`)."""
    return _issued_label(text) is not None


def _format_hit(text: str) -> Optional[Tuple[int, str]]:
    """`(line, kind)` of the first line of a code file that holds a credential in an issued format (`_issued_label`), whatever stands in front of it (a name of any kind, none at all, a comment) and whatever the quotes around it are;
    None when there is none. `kind` reads as a phrase (`"an issued-format literal (kind: GitHub token)"`: no article is computed from the first letter of the label) and never holds the value. This is the table of `secrets_scrub.PRODUCTION_SHAPES` applied to a code file the way `_data_hit` applies it to a data file."""
    for number, line in enumerate(text.splitlines(), 1):
        label = _issued_label(line)
        if label is not None:
            return number, "an issued-format literal (kind: %s)" % label
    return None


def _mixed_run(text: str) -> bool:
    """Whether `text` holds a run of 32 or more characters of one token alphabet that mixes upper case, lower case and digits: the shape of a random secret, which a person does not type into a test."""
    return any(re.search(r"[A-Z]", run.group(0)) and re.search(r"[a-z]", run.group(0)) and re.search(r"[0-9]", run.group(0)) for run in _MIXED_RUN_RE.finditer(text))


def _issued_in_data(value: str, named: bool) -> bool:
    """A value of a data position that is an issued credential and not a made-up one. `named`: the value stands after a secret-named key, a `Bearer` or in a section whose every key is a credential, or is the password of a URL. A literal
    is refused when it holds an issued format (anywhere), or, when `named`, a run of `_mixed_run`; words, placeholders (`bad`, `changeme`, `<token>`), enum values (`client_secret_basic`), references, emails and record ids are written."""
    literal = _literal(value)
    return literal is not None and (_issued_format(literal) or (named and _mixed_run(literal)))


def _data_pairs(line: str) -> Iterator[Tuple[str, str]]:
    """The `(name, value)` pairs one line of a Hurl, YAML or JSON file holds: a `name: value` line, the pairs of a one-line JSON object, `name=value` pairs of a query or a form body, and an `Authorization`, `Cookie` header written
    inside a string."""
    line_pair = _KEY_LINE_RE.match(line)
    if line_pair:
        yield line_pair.group(1), line_pair.group(2)
    for found in _INLINE_PAIR_RE.finditer(line):
        yield found.group(1), found.group(2)
    if "=" in line:
        for found in _QUERY_PAIR_RE.finditer(line):
            yield found.group(1), found.group(2)
    for found in _AUTH_HEADER_RE.finditer(line):
        yield found.group(1), found.group(2)


def _data_hit(text: str) -> Optional[int]:
    """The line of the first issued credential of a Hurl, YAML or JSON file (`_issued_in_data`): a value after a secret-named key (a header, a cookie, a query or form value, a JSON or YAML key), a `Bearer` token, a value of a
    `[BasicAuth]` or `[Cookies]` section or the password of a URL, that is not a `${NAME}` / `{{name}}` reference and is a run of a random-looking secret; and an issued format (a JWT, a vendor key, a bot token) on any line. A field name
    alone never refuses. `[Captures]` and `[Asserts]` hold queries and expectations, which send nothing: only an issued format is looked for there."""
    section = ""
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        head = _SECTION_RE.fullmatch(stripped)
        if head:
            section = head.group(1).lower()
            continue
        if _ENTRY_RE.match(stripped):
            section = ""
        if _issued_format(line):
            return number
        if section in _FREE_SECTIONS:
            continue
        for name, value in _data_pairs(line):
            if section in _ANY_NAME_SECTIONS or SENSITIVE_NAME_RE.search(name):
                values = [part.split("=", 1)[-1] for part in value.split(";")] if "cookie" in name.lower() and section not in _ANY_NAME_SECTIONS else [value]    # `sid=a; theme=b`: each cookie's value
                if any(_issued_in_data(v, True) for v in values):
                    return number
        for found in _BEARER_RE.finditer(line):
            if _issued_in_data(found.group(1), True):
                return number
        for found in _USERINFO_RE.finditer(line):
            if _issued_in_data(found.group(1), True):
                return number
    return None


def refusal(text: str, name: str, project: Optional[Path] = None) -> Optional[str]:
    """Why a file must not be copied, or None. `name` is its destination (its suffix says which kind of file it is). A file is refused when it holds (a) a value of the project's secrets (`secrets_scrub.holds_value`), (b) a private-key
    block, (c) in a Hurl, YAML or JSON file, an issued-looking literal (`_issued_in_data`: a JWT, a vendor format of `secrets_scrub.PRODUCTION_SHAPES`, a bot token, or, in a data position after a secret-named key, a `Bearer` or a `[BasicAuth]` or `[Cookies]` value, a run of 32 or more mixed characters; a field name alone never refuses), or (d) in a code file (`.ts`, `.js`, `.py` and their module variants), a quoted literal after a
    secret-named key or `Bearer` that looks issued (`looks_issued`), or a line that holds a credential in an issued format whatever stands in front of it (`_format_hit`: the table of `secrets_scrub.PRODUCTION_SHAPES`, a JWT). An identifier, a parameter, a property access, a call, a template literal built from variables and a short or plainly made-up literal of a negative test are written.
    Any other kind of file (a bats file) keeps the log masker's rule: it is refused when `masking.mask_text_keep_refs` would change it. The reason never holds a value."""
    if secrets_scrub.holds_value(text, project):
        return "holds a secret value of this project" + _WRITE_REF
    if _PRIVATE_KEY_RE.search(text):
        return "holds a private key" + _WRITE_REF
    lower = name.lower()
    if lower.endswith(_CODE_SUFFIXES):
        number = _code_hit(text)
        kind = "an issued-looking literal after a secret-named key or Bearer"
        found = _format_hit(text)                              # a literal in an issued format needs no name: the table of the secrets scrub decides, and names the kind
        if found is not None:
            number, kind = (found[0] if number is None else min(number, found[0])), found[1]
    elif lower.endswith(_DATA_SUFFIXES):
        number = _data_hit(text)
        kind = "a literal credential in a data position"
    else:
        return "holds a value that looks like a secret" + _WRITE_REF if mask_text_keep_refs(text) != text else None
    if number is None:
        return None
    return "holds a value that looks like a secret (line %d: %s)%s" % (number, kind, _WRITE_REF)


# ---------------------------------------------------------------- the checks of `write`

def _tracked(root: Path) -> Tuple[Set[str], Set[str]]:
    """Every path in HEAD, and every folder that holds one."""
    code, out, err = _git(root, "ls-tree", "-r", "-z", "--name-only", "HEAD")
    if code != 0:
        raise Exit(4, "cannot list HEAD: %s" % _brief(err))
    names = {n for n in out.split("\0") if n}
    folders: Set[str] = set()
    for name in names:
        parts = name.split("/")
        for i in range(1, len(parts)):
            folders.add("/".join(parts[:i]))
    return names, folders


def _check_repository(root: Path, branch: str, worktree: Path) -> None:
    code, out, _err = _git(root, "rev-parse", "--show-toplevel")
    if code != 0 or os.path.realpath(out.strip()) != os.path.realpath(str(root)):
        raise Exit(4, "the project root must be the top level of a git repository")
    code, _out, _err = _git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    if code != 0:
        raise Exit(4, "the repository has no commit yet: commit once, then codify")
    code, _out, _err = _git(root, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch)
    if code == 0:
        raise Exit(4, "the branch %s exists; remove it or use another run" % branch)
    if _there(worktree):
        raise Exit(4, "%s exists; remove it first" % STATE_FOLDER + "/" + worktree.name)


def _keep_existing_companions(root: Path, files: List[Dict[str, str]], warnings: List[str]) -> None:
    """A generated file of the branch (the Playwright config, RUNNING.md) that the project already holds from an earlier codify is kept as it is: it leaves `files` and a warning says so (and says that the kept file describes an earlier
    run). `_plan` calls this, so the plan the human agrees to is the commit. Every other file that is already there is still a refusal (`_check_destinations`)."""
    names, _folders = _tracked(root)
    for item in [f for f in files if _is_companion(f) and f["dst"] in names]:
        files.remove(item)
        warnings.append("%s is already in the project: it is kept as it is and not written again, and it describes an earlier run" % mask_text(item["dst"]))


def _check_destinations(root: Path, files: Sequence[Dict[str, str]]) -> None:
    names, folders = _tracked(root)
    for item in files:
        dst = item["dst"]
        parts = dst.split("/")
        if dst in names or dst in folders or any("/".join(parts[:i]) in names for i in range(1, len(parts))):
            raise Exit(4, "%s is already in the project; codify never overwrites a file" % mask_text(dst))


def _fetch(run_dir: Path, item: Mapping[str, str], held: Optional[Mapping[str, bytes]] = None) -> Tuple[Optional[str], Optional[str]]:
    """`(text, None)` for a source that is readable as `write` needs it: a regular file inside the run folder (or a generated file held in memory), small, the SHA-256 of the plan when it has one, strict UTF-8;
    `(None, why)` with the message `write` stops on otherwise."""
    src = item["src"]
    if held is not None and src in held:
        data = held[src][:MAX_FILE_BYTES + 1]
    else:
        path = _regular(run_dir, src)
        if path is None:
            return None, "%s is missing, or is a link or not a regular file" % mask_text(src)
        with open(str(path), "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        return None, "%s is larger than %d bytes" % (mask_text(src), MAX_FILE_BYTES)
    if "sha256" in item and hashlib.sha256(data).hexdigest() != item["sha256"]:
        return None, "%s changed after it was checked" % mask_text(src)
    try:
        return data.decode("utf-8"), None
    except UnicodeDecodeError:
        return None, "%s is not UTF-8" % mask_text(src)


def _refused_sources(run_dir: Path, files: Sequence[Dict[str, str]], project: Optional[Path], held: Optional[Mapping[str, bytes]]) -> Dict[str, str]:
    """`{destination: reason}` for every file of `files` that `refusal` turns down: what `plan` lists under `refused` and `write` leaves out. A source that cannot be read (missing, too large, changed, not UTF-8) is not
    listed: `write` stops on it with its own message. With no project there is no secret value to look for, and `write` stops on that."""
    bad: Dict[str, str] = {}
    if project is None:
        return bad
    for item in files:
        text, _problem = _fetch(run_dir, item, held)
        if text is None:
            continue
        why = refusal(text, item["dst"], project)
        why = why if why is not None else _unsafe(item, text)
        if why is not None:
            bad[item["dst"]] = why
    return bad


def _read_sources(run_dir: Path, files: Sequence[Dict[str, str]], project: Optional[Path] = None, held: Optional[Mapping[str, bytes]] = None) -> Dict[str, bytes]:
    """The content to write for every destination, after the checks of a source: a regular file inside the run
    folder, small, UTF-8, passing `refusal` (`plan` has left out what it refuses, and this checks the bytes again). The fixture comes back with the policy requirement off. `project` is the project whose secret values are looked for
    (the one the run folder belongs to when not given); `held` holds the generated files of a pulled run, which are read from there and not from the folder."""
    project = project if project is not None else secrets_scrub.root_of(run_dir)
    if project is None:                     # the secret values come from the project's scope: with no project there is nothing to check by
        raise Exit(4, "the run folder is not <project>/.deep-qa/runs/<run id>: codify cannot tell which secret values to look for")
    out: Dict[str, bytes] = {}
    for item in files:
        src = item["src"]
        text, problem = _fetch(run_dir, item, held)
        if text is None:
            raise Exit(4, problem)
        why = refusal(text, item["dst"], project)
        why = why if why is not None else _unsafe(item, text)
        if why is not None:
            raise Exit(4, "%s %s" % (mask_text(src), why))
        if src.endswith("/" + FIXTURE):
            if text.count(_REQUIRE_TRUE) != 1:
                raise Exit(4, "%s must hold '%s' exactly once" % (mask_text(src), _REQUIRE_TRUE))
            text = text.replace(_REQUIRE_TRUE, _REQUIRE_FALSE)
        out[item["dst"]] = text.encode("utf-8")
    return out


# ---------------------------------------------------------------- commands

def _commands(worktree: str) -> List[str]:
    return ["git -C %s log -1 --stat" % shlex.quote(worktree), "git worktree remove %s" % shlex.quote(worktree)]


def _log_generated(root: Path, run_id: str, branch: str, files: Sequence[Dict[str, str]]) -> bool:
    """One `test.generated` entry per codified test file (a spec, a Hurl file or a Maestro flow, not the fixture, the policy or a subflow),
    with its surface and destination; True when every append worked."""
    ok = True
    for item in files:
        if item.get("surface") in flows.MOBILE_SURFACES:
            surface = item["surface"]
        elif item["src"].startswith(PROJECT + "/specs/") and ".spec." in posixpath.basename(item["src"]):
            surface = "web"
        elif item["dst"].startswith(HURL_DIR + "/"):
            surface = "api"
        elif is_tg_file(item["dst"]):
            surface = "telegram"
        elif item["dst"].startswith(MCP_DESTINATIONS):
            surface = "mcp"
        elif item["dst"].startswith(BATS_DIR + "/"):
            surface = "cli"
        else:
            continue
        code, _out, _err = RUNNER(guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event",
                                             "test.generated", "--surface", surface, "--detail",
                                             json.dumps({"path": item["dst"], "branch": branch})),
                                  cwd=str(root), timeout=60.0)
        ok = ok and code == 0
    return ok


def cmd_plan(args: argparse.Namespace) -> int:
    _say(plan(app_model._root(args), args.run, args.dir, args.mcp_framework, args.mcp_server))
    return 0


def _record_path(root: Path, run_id: str) -> Path:
    return Path(root) / STATE_FOLDER / (run_id + ".json")


def _write_record(root: Path, run_id: str, branch: str, worktree: Path, pulled_from: str, files: Sequence[Dict[str, str]], content: Mapping[str, bytes]) -> str:
    """`.deep-qa/codify/<run>.json`, the record of a `write --dir`: the files with the SHA-256 of what was committed, the branch and the pulled folder. It stands in for the ledger entries that a pulled ledger
    cannot take. Returns its path below the project."""
    record = _record_path(root, run_id)
    record.parent.mkdir(parents=True, exist_ok=True)
    if os.path.islink(str(record.parent)):
        raise OSError("the codify folder is a link")
    write_json_atomic(record, {"schema": RECORD_SCHEMA, "run": run_id, "branch": branch, "worktree": _shown(root, worktree), "pulled_from": pulled_from,
                               "files": [{"dst": item["dst"], "src": item["src"], "sha256": hashlib.sha256(content[item["dst"]]).hexdigest()} for item in files]})
    return "%s/%s.json" % (STATE_FOLDER, run_id)


def cmd_write(args: argparse.Namespace) -> int:
    root = app_model._root(args)
    result, held, run_dir, pulled = _plan(root, args.run, args.dir, args.mcp_framework, args.mcp_server)
    files = result["files"]
    for note in result["mcp"]["notes"]:                 # a Python test with no server fails on purpose: say so before anything is committed
        if note.startswith(mcp_codify.NO_SERVER):
            # Not `mask_text`: the note is built only from plain names (the target name is checked, modules, functions and parameters are Python identifiers) and fixed words, so it holds no value to hide. The log masker reads
            # `<key>:<rest>` with a sensitive stem in the key as a secret, and `module:function` is exactly that shape: `src.auth.server:build_server` became `src.auth.server:***` and took the candidates and the flag with it.
            sys.stderr.write("codify: warning: %s\n" % plain_text(note, 6000))
    branch, worktree = result["branch"], Path(result["worktree"])
    if not [f for f in files if not _is_companion(f)]:                 # a generated companion alone is not something left to write
        reasons = "; ".join("%s: %s" % (u["target"], u["reason"]) for u in result["mcp"]["unsupported"])
        waiting = [c["name"] for c in result["bats"]["candidates"]]
        held_back = "; ".join(("%s %s" % (r["file"], r["reason"])) if "file" in r else ("Maestro flow %s (%s)" % (r["flow"], r["reason"])) for r in result["refused"])
        raise Exit(4, "no passed web flow with a spec, no passed Hurl flow, no passed Maestro flow, no MCP test, no passed bats file and no passed Telegram seam test: nothing to codify"
                   + (" (%s)" % reasons if reasons else "")
                   + (" (refused: %s)" % held_back if held_back else "")
                   + (" (%d bats file(s) are staged and wait for `cli_cmd.py regress`: only a file that passed counts)" % len(waiting) if waiting else ""))
    if len(files) > MAX_FILES:
        raise Exit(4, "%d files is more than the %d codify copies at once" % (len(files), MAX_FILES))
    for line in result["warnings"]:                  # said before the consent question, so the human sees what the branch will not hold
        _warn(line)
    for item in files:                      # whatever flows.json or a report held, nothing leaves the run or the worktree
        if not (_clean_rel(item["src"]) and _clean_rel(item["dst"])):
            raise Exit(4, "refused: %s is not a plain relative path" % mask_text(repr(item["dst"]))[:100])
    if not args.yes:
        _say(dict(result, needs="--yes"))
        raise Exit(3, "write needs --yes, after the human agreed: it creates branch %s in a worktree and commits %d "
                      "files: %s" % (branch, len(files), ", ".join(f["dst"] for f in files)))

    _check_repository(root, branch, worktree)
    if pulled and _there(_record_path(root, args.run)):
        raise Exit(4, "%s/%s.json exists; remove it or use another run" % (STATE_FOLDER, args.run))
    _check_destinations(root, files)
    content = _read_sources(run_dir, files, root if pulled else None, held)         # a project's own run folder tells the project by its place; a pulled copy has none

    code, _out, err = _git(root, "worktree", "add", "-b", branch, str(worktree), "HEAD")
    if code != 0:
        raise Exit(1, "git worktree add failed: %s" % _brief(err))
    left = "the worktree %s and the branch %s are left for you" % (worktree, branch)
    destinations = [f["dst"] for f in files]
    try:
        for dst in destinations:
            target = worktree / dst
            target.parent.mkdir(parents=True, exist_ok=True)
            inside = os.path.realpath(str(worktree))
            if os.path.commonpath([inside, os.path.realpath(str(target.parent))]) != inside:
                raise Exit(1, "%s would land outside the worktree; %s" % (mask_text(dst), left))
            with open(str(target), "xb") as handle:
                handle.write(content[dst])
    except OSError as exc:
        raise Exit(1, "cannot write %s (%s); %s" % (mask_text(dst), type(exc).__name__, left))
    code, _out, err = _git(worktree, "add", "--", *destinations)
    if code != 0:
        raise Exit(1, "git add failed: %s; %s" % (_brief(err), left))
    code, _out, err = _git(worktree, "commit", "--no-verify", "-m", COMMIT_MESSAGE % args.run)
    if code != 0:
        raise Exit(1, "git commit failed: %s; %s" % (_brief(err), left))

    result["commands"] = _commands(str(worktree))
    if pulled:                              # a pulled ledger stays as it was pulled: a record stands in for the `test.generated` entries
        try:
            result["record"] = _write_record(root, args.run, branch, worktree, result["pulled"], files, content)
        except OSError as exc:
            raise Exit(1, "the tests are committed on %s but the record %s/%s.json could not be written (%s)" % (branch, STATE_FOLDER, args.run, type(exc).__name__))
        result["ledger"] = "not appended: the ledger of a pulled copy stays as it was pulled; %s lists the files with their SHA-256" % result["record"]
        _say(result)
        return 0
    _say(result)
    if not _log_generated(root, args.run, branch, files):
        raise Exit(1, "the tests are committed on %s but the ledger note could not be written" % branch)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="codify.py", description="Passed flows as the project's own tests, "
                                     "on a local branch in a worktree. Never pushes.", allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("plan", help="list the files that would be copied, and the dev dependencies to add", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--dir", metavar="DIR", help="read the run from this folder: a run folder of this project or a complete copy pulled below .deep-qa/remote (default: .deep-qa/runs/<run>)")
    p.add_argument("--mcp-framework", metavar="NAME", help="the MCP framework to generate for when the project holds servers in several (one of the names detect.py reports, such as mcp-python or mcp-ts)")
    p.add_argument("--mcp-server", metavar="MODULE:OBJECT", help="the server of a Python MCP test, when the search for it finds none or several: MODULE:OBJECT, or MODULE:FACTORY() for a function that builds it (dotted Python names only, at most 200 characters)")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("write", help="create branch deep-qa/<run> in a worktree under .deep-qa/codify and commit",
                      allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--dir", metavar="DIR", help="read the run from this folder (see plan); a pulled copy is never written and its ledger gets no entry: .deep-qa/codify/<run>.json records the files instead")
    p.add_argument("--mcp-framework", metavar="NAME", help="as for plan")
    p.add_argument("--mcp-server", metavar="MODULE:OBJECT", help="as for plan")
    p.add_argument("--yes", action="store_true", help="the human agreed to the branch and the files")
    p.set_defaults(func=cmd_write)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        with secrets_scrub.active(app_model._root(args)):          # every writer below scrubs by the project's secret values
            return int(args.func(args))
    except Exit as exc:
        if exc.message:
            sys.stderr.write("codify: %s\n" % mask_text(exc.message)[:2000])
        return exc.code
    except (paths.StateDirError, ValueError) as exc:
        sys.stderr.write("codify: %s\n" % mask_text(str(exc))[:500])
        return 5
    except OSError as exc:
        sys.stderr.write("codify: cannot read state: %s\n" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
