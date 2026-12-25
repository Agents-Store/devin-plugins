"""Run the generated framework seam tests of a Telegram bot in the bot's own runner, with no network, and keep what they said: `runs/<run>/telegram/seams/<n>/result.json` for `tg_results.py`.

    tg_cmd.py seams --run R --framework F --service S --module M [--target bot:@NAME] [--case CASE ...] [--values FILE] [--timeout S] [--dry-run] [-- RUNNER...]
    tg_cmd.py down --run R

`seams` generates the test file of each case (`tg_gen.py`: fixed templates, every value a JSON literal), stages them in `runs/<run>/telegram/tests/` and runs them in the image of the bot's Compose service `S`
with the program `RUNNER` (a plain argument list, held to the rules of a scope `run`: no shell, no code string; default per framework: `node --test` with the JUnit reporter for grammY and Telegraf,
`python3 -m pytest --junitxml` for aiogram and python-telegram-bot). It is the hardened call path of `cli_cmd.py` and no second one: `target_run.argv` (a read-only root, no capability, `--network none`, a non-root
user, the project read-only), the generated tests read-only at `/qa/tests` beside it, the scratch folder `runs/<run>/telegram/scratch` as the only writable mount (the JUnit report is `/scratch/out/junit.xml`),
inside `qa_guard.py run --target bot:@NAME --surface telegram --class mutate`. The scratch folder is emptied before and after the call by descriptor, only after `docker rm -f` was confirmed; a container that is not
confirmed gone blocks the next call. `--dry-run` prints the guard command (one JSON list a line) and changes nothing.

The project's bot reaches the test through two things only: `--module M` (a project file for grammY and Telegraf, `/project/<M>`; a dotted module name for aiogram and python-telegram-bot, with `/project/<--source-root>`
on `PYTHONPATH`), handed over as the one variable `QA_BOT_MODULE`; and the fake token, which the test itself writes into the project's own token variable (`bot_env` of the values) before it imports the module. No
token is read from the environment, passed in an argument or logged.

What a run keeps (`schema: deep-qa/tg-seams@1`): `status` (`ok`, `failed`, `timeout`, `refused`, `not_cleaned`), `why`, `exit`, `complete`, `values` (the values that were emitted), and `files`, per generated file its
`case`, `sha256` (of the bytes that ran), `class` (`bot`, or `reference` for the webhook case, whose failure is the pinned framework changing, not the project), `passed` and its `tests`: per test id an `outcome` (`pass`,
`fail`, `skip`, `error` for a contract problem of the module that the test could not get past, `missing` when the report holds no such test), the `oracle` that `tg_results.py` reads (`stars-*` for a Stars behaviour,
`tg-seam-failure` for every other test) and the cleaned `message` of a failure. **A missing, unreadable, truncated or zero-test JUnit report is an incomplete run, never a pass**: `complete` is false and no file
is `passed`. A file passed only when its report holds every one of its tests, none failed, none had an error and none was skipped. The JUnit text and the logs are hostile input: they are parsed with `xmlsafe`, cleaned
by `termtext.clean` and masked on the parsed form (`importkit.mask_parsed`) before they are stored; the raw bytes go only to `runs/<run>/telegram/quarantine/` (mode 0600).

Exit codes: 0 a result was written for a run that finished (read `status` and `complete`), 2 usage, 4 refused, could not run or not cleaned, 5 bad state. `--dry-run` exits 4 when the runner refused a command.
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
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts", _HERE.parents[1] / "cli-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import write_json_atomic  # noqa: E402
import cli_cmd  # noqa: E402
import cli_discover  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import importkit  # noqa: E402
from masking import plain_text  # noqa: E402
import target_run  # noqa: E402
import termtext  # noqa: E402
import tg_gen  # noqa: E402
import xmlsafe  # noqa: E402

RUNNER: Any = None                    # patchable: runner(argv, *, env, cwd, timeout, ...) -> (code, out, err); None is `cli_cmd`'s, which is `cli_discover.RUNNER`

SURFACE = "telegram"
SCANNER = "tg-seams"                  # the scanner note name (PF-34)
ROLE = "seams"                        # the container is `qa-<run>-seams`
SCHEMA = "deep-qa/tg-seams@1"
SEAMS_FOLDER = "seams"                # runs/<run>/telegram/seams/<n>/result.json
TESTS_FOLDER = "tests"                # runs/<run>/telegram/tests/: the generated files, mounted read-only at /qa/tests
JUNIT_PATH = target_run.SCRATCH_DIR + "/out/junit.xml"
TESTS_MOUNT = target_run.TESTS_DIR
MAX_JUNIT_BYTES = 4 * 1024 * 1024
OUT_LIMIT = cli_cmd.OUT_LIMIT
DEFAULT_TIMEOUT = 300.0
MAX_TIMEOUT = 1800.0
MAX_MESSAGE = 300
MAX_TESTS = 200
CONTRACT_PREFIX = "QA-CONTRACT:"      # what a generated test starts the message of a contract problem with (the module could not be loaded or has no seam)
# pytest puts the exception class in front of the message (`test_x.ContractError: QA-CONTRACT: ...`); node:test does not
_CONTRACT_RE = re.compile(r"(?:[A-Za-z_][\w.]*: )?" + re.escape(CONTRACT_PREFIX))
TS_FRAMEWORKS = tuple(f for f in tg_gen.FRAMEWORKS if tg_gen.LANGUAGE[f] == "ts")
_MODULE_FILE_PART_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", re.ASCII)
_DOTTED_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}(\.[A-Za-z_][A-Za-z0-9_]{0,63}){0,7}", re.ASCII)
_SOURCE_ROOT_RE = re.compile(r"\.|[A-Za-z0-9][A-Za-z0-9._-]{0,63}(/[A-Za-z0-9][A-Za-z0-9._-]{0,63}){0,5}", re.ASCII)


# ---------------------------------------------------------------- the pure parts

def check_module(framework: str, value: str, root: Optional[Path] = None) -> str:
    """The value of `QA_BOT_MODULE` for `--module`: `/project/<file>` for a TypeScript framework (a plain relative path of the project, a regular file when `root` is given and no link on the way), the dotted
    module name itself for a Python one. ValueError otherwise."""
    if not isinstance(value, str) or not value:
        raise ValueError("--module names the module of the bot")
    if framework in TS_FRAMEWORKS:
        parts = value.split("/")
        if len(value) > 200 or not all(_MODULE_FILE_PART_RE.fullmatch(p) and p not in (".", "..") for p in parts) or parts[0] == ".deep-qa":
            raise ValueError("--module is a plain relative path of a file of the project (letters, digits and ._-)")
        if root is not None:
            try:
                fd = cli_cmd._open_chain(os.fspath(root), parts[:-1])
            except OSError:
                raise ValueError("--module is not a file of the project (a link on the way is not followed)") from None
            try:
                info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
            except OSError:
                raise ValueError("--module is not a file of the project") from None
            finally:
                os.close(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("--module is not a regular file of the project")
        return "%s/%s" % (tg_gen.MODULE_MOUNT, value)
    if _DOTTED_RE.fullmatch(value) is None:
        raise ValueError("--module is a dotted module name for a Python framework, such as app.bot")
    return value


def default_runner(framework: str, files: Sequence[str]) -> List[str]:
    """The bot's own runner by framework, the generated files as its arguments and the JUnit report at `JUNIT_PATH`."""
    paths = ["%s/%s" % (TESTS_MOUNT, name) for name in files]
    if framework in TS_FRAMEWORKS:
        return ["node", "--test", "--test-reporter=junit", "--test-reporter-destination=" + JUNIT_PATH] + paths
    return ["python3", "-m", "pytest", "-p", "no:cacheprovider", "-q", "--junitxml=" + JUNIT_PATH] + paths


def check_runner(words: Sequence[str]) -> List[str]:
    """A `RUNNER` of the user: it must read the generated tests and write the JUnit report where `tg_cmd.py` reads it. The words themselves are judged by `target_run` (the rules of a scope `run`)."""
    found = list(words)
    if not any(w == TESTS_MOUNT or w.startswith(TESTS_MOUNT + "/") for w in found) or not any(JUNIT_PATH in w for w in found):
        raise ValueError("the runner must read %s and write its JUnit report to %s" % (TESTS_MOUNT, JUNIT_PATH))
    return found


def seam_env(framework: str, module: str, source_root: str) -> Dict[str, str]:
    """The fixed, non-secret environment of the container: the module and, for Python, where it is found. Nothing here is a token."""
    env = {tg_gen.RUN_ENV_MODULE: module, "NO_COLOR": "1", "CI": "1"}
    if framework not in TS_FRAMEWORKS:
        env["PYTHONPATH"] = target_run.PROJECT_DIR + ("" if source_root == "." else "/" + source_root)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _clip(text: object) -> str:
    """The first line of a failure message, cleaned (hidden and control characters become visible tokens, counted) and at most `MAX_MESSAGE` characters."""
    first = str(text or "").split("\n", 1)[0]
    return termtext.clean(first, limit=MAX_MESSAGE * 4).text[:MAX_MESSAGE]


def _bound(attrib: Mapping[str, str], stem: str) -> bool:
    """Whether a test case belongs to the generated file whose name starts with `stem`: when the report says which file it came from (`file`, or a `classname` other than the constant `test` that node:test writes),
    that must hold the stem. node:test names no file in the version this plugin was written against, so there the name is all there is (named in `references/frameworks.md`)."""
    where = attrib.get("file")
    if where is None:
        where = attrib.get("classname")
        if where is None or where == "test":
            return True
    return stem in str(where)


def parse_junit(text: str, framework: str) -> Dict[str, Dict[str, Any]]:
    """`{test id: {outcome, message}}` of the tests of the plugin's own set that a JUnit report names (any other name is not ours and is left out). A test case is `pass` with no child, `fail` for a `failure` or
    an `error` (`error` when its message starts with `CONTRACT_PREFIX`), `skip` for `skipped`; the worst of a name seen twice counts. `xmlsafe` reads the XML (no `<!DOCTYPE`, bounded depth and elements; ValueError
    for a document it refuses), and the messages are cleaned by `termtext.clean` only after parsing: the cleaned form holds tokens that are no XML."""
    ours = {tg_gen.test_name(framework, test_id): test_id for ids in tg_gen.TEST_IDS.values() for test_id in ids}
    stems = {test_id: tg_gen.file_name(framework, case).split(".", 1)[0] for case, ids in tg_gen.TEST_IDS.items() for test_id in ids}
    rank = {"pass": 0, "skip": 1, "fail": 2, "error": 3}
    found: Dict[str, Dict[str, Any]] = {}
    stack: List[Dict[str, Any]] = []
    try:
        for event, element, _depth in xmlsafe.events(text, max_depth=12, max_elements=100000):
            tag = xmlsafe.local(element.tag)
            if event == "start":
                stack.append({"tag": tag, "attrib": dict(element.attrib), "problem": None})
                continue
            node = stack.pop()
            if tag in ("failure", "error", "skipped") and stack:
                holder = stack[-1]
                message = element.attrib.get("message") or (element.text or "").strip().split("\n", 1)[0]
                if holder["problem"] is None or rank.get(tag, 0) > rank.get(holder["problem"][0], 0):
                    holder["problem"] = (tag, message)
            elif tag == "testcase":
                test_id = ours.get(str(node["attrib"].get("name", "")))
                if test_id is not None and not _bound(node["attrib"], stems[test_id]):
                    test_id = None                                               # a test of the project's own with the same name, run by a custom runner, is not ours
                if test_id is not None:
                    outcome, message = "pass", ""
                    if node["problem"] is not None:
                        kind, raw = node["problem"]
                        outcome = "skip" if kind == "skipped" else "fail"
                        message = _clip(raw)
                        if outcome == "fail" and _CONTRACT_RE.match(message):
                            outcome = "error"
                    old = found.get(test_id)
                    if old is None or rank[outcome] > rank[old["outcome"]]:
                        found[test_id] = {"outcome": outcome, "message": message}
            element.clear()
    except xmlsafe.XmlRefused as exc:
        raise ValueError(str(exc))
    return found


def file_verdict(framework: str, case: str, report: Optional[Mapping[str, Mapping[str, Any]]], *, ran: bool) -> Dict[str, Any]:
    """The tests of one case against the report: a test the report does not name is `missing`. `passed` only when the run finished, the report was read, every test of the case is in it and every one is `pass`
    (a skipped test is not a pass: the case did not run all it should)."""
    tests: Dict[str, Dict[str, Any]] = {}
    for test_id in tg_gen.TEST_IDS[case]:
        row = (report or {}).get(test_id)
        outcome = row["outcome"] if row else "missing"
        tests[test_id] = {"outcome": outcome, "oracle": tg_gen.oracle_of(test_id), "message": row["message"] if row else "",
                          "contract": outcome == "error"}
    del framework
    return {"tests": tests, "passed": bool(ran and report is not None and all(t["outcome"] == "pass" for t in tests.values()))}


# ---------------------------------------------------------------- the context and the call

class TgCtx(cli_discover.Ctx):
    """The context of a seam run: `cli_discover.Ctx` with the bot as target and `runs/<run>/telegram/` as its surface folder (the scratch folder, the numbered results, the quarantine)."""

    @property
    def target(self) -> str:
        assert self.launch is not None
        return "bot:@%s" % self.launch.name

    @property
    def cli_dir(self) -> Path:
        return self.run_dir / SURFACE

    @property
    def tests_dir(self) -> Path:
        return self.cli_dir / TESTS_FOLDER


def _runner() -> Any:
    return RUNNER if RUNNER is not None else cli_cmd._runner()


def pick_bot(scope: Any, value: Optional[str]) -> str:
    """The `@name` of the bot target of the confirmed scope (`--target bot:@NAME`, or the only one). Stop 2 otherwise."""
    bots = sorted({t.match for t in getattr(scope, "targets", ()) if t.kind == "bot"})
    if value is None:
        if len(bots) != 1:
            raise Stop(2, "name the bot with --target bot:@NAME (the confirmed scope has %d bot targets)" % len(bots))
        return bots[0]
    if not isinstance(value, str) or not value.startswith("bot:@") or value[4:] not in bots:
        raise Stop(2, "--target is bot:@NAME, the name of a bot target of the confirmed scope")
    return value[4:]


def prepare(args: argparse.Namespace, root: Path, environ: Mapping[str, str], words: Sequence[str]) -> TgCtx:
    run_dir = cmdkit.need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    scope = cmdkit.need_scope(root)
    match = pick_bot(scope, args.target)
    try:
        launch = target_run.Launch(name=match[1:], run=tuple(words), service=args.service)
    except target_run.Refused as exc:
        raise Stop(4, plain_text(str(exc), 300))
    image = "sha256:" + "0" * 64
    if not args.dry_run:
        try:
            image = target_run.service_image(root, args.run, launch.service or "", runner=_runner())
        except target_run.Refused as exc:
            raise Stop(4, plain_text(str(exc), 300))
    ctx = TgCtx(root, args.run, run_dir, launch, lock, environ, image, args.framework, cmdkit.flow_arg(args.flow), bool(args.dry_run))
    ctx.runner = _runner()
    ctx.role = ROLE
    if not ctx.dry:
        ctx.cli_dir.mkdir(parents=True, exist_ok=True)
        cli_discover._stop_container(ctx)           # a container an earlier command left behind has the one fixed name: it is removed first, and one that cannot be confirmed gone blocks the call
    return ctx


def seam_command(ctx: TgCtx, env: Mapping[str, str]) -> List[str]:
    """The runner's `docker run` of the seam run: the hardened command of `target_run.argv` with the generated tests read-only at `/qa/tests` and the project as the working folder."""
    if not ctx.dry:
        for folder in (ctx.scratch, ctx.tests_dir):                 # the runner mounts folders that exist; `stage` empties and fills them once the container is confirmed gone
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            cli_cmd.tighten_folder(folder)
    return target_run.argv(ctx.launch, [], root=ctx.root, run_id=ctx.run_id, lock=ctx.lock, name=target_run.name(ctx.run_id, ROLE), network="none", scratch=ctx.scratch, tests=ctx.tests_dir,
                           image=ctx.image, environ=ctx.environ, env=dict(env), workdir=target_run.PROJECT_DIR, dry_run=ctx.dry)


def make_stage(files: Mapping[str, str]) -> Any:
    """`stage(ctx)` for `cli_cmd.call_built`: the generated files in a new, empty `telegram/tests/` (0400 files, the folder and each file handed by descriptor to the container user when this process is root) and the
    empty `scratch/out/` the report goes to."""
    def stage(ctx: TgCtx) -> None:
        owner = cli_cmd.scratch_owner()
        folder = ctx.tests_dir
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        left = cli_discover._clear_scratch(folder)
        if left is not None:
            raise cli_cmd.StageError("the folder of the generated tests was not emptied: %s" % left)
        fd = os.open(os.fspath(folder), cli_cmd._DIR_OPEN)
        try:
            os.fchmod(fd, 0o700)
            cli_cmd.hand_fd(fd, owner)
            for name, text in files.items():
                cli_cmd._write_new(fd, name, text.encode("utf-8"), 0o400, owner)
        finally:
            os.close(fd)
        scratch = os.open(os.fspath(ctx.scratch), cli_cmd._DIR_OPEN)
        try:
            os.mkdir("out", 0o700, dir_fd=scratch)
            inner = os.open("out", cli_cmd._DIR_OPEN, dir_fd=scratch)
            try:
                os.fchmod(inner, 0o700)
                cli_cmd.hand_fd(inner, owner)
            finally:
                os.close(inner)
        finally:
            os.close(scratch)
    return stage


def harvest_report(ctx: TgCtx) -> Optional[bytes]:
    """The JUnit report, read after the container was confirmed gone: a plain file (no link on the way, not a link itself), at most `MAX_JUNIT_BYTES`. None when there is none."""
    try:
        return importkit.read_plain(ctx.scratch / "out" / "junit.xml", MAX_JUNIT_BYTES, base=ctx.run_dir)
    except importkit.Skip:
        return None


def seams_document(ctx: TgCtx, outcome: "cli_cmd.Outcome", generated: Mapping[str, Tuple[str, str]], values: Mapping[str, Any], notes: Sequence[str]) -> Dict[str, Any]:
    """The `deep-qa/tg-seams@1` document. `generated` maps a file name to `(case, text)`. Masked on its parsed form; a run that did not finish, a report that cannot be read, one with no test of ours
    and a container that was not cleaned make no file pass."""
    status, why = outcome.status, outcome.why
    report_bytes = outcome.harvested if isinstance(outcome.harvested, (bytes, bytearray)) else None
    report: Optional[Dict[str, Dict[str, Any]]] = None
    if status == "ok":
        problem = ""
        if report_bytes is None:
            problem = "the runner wrote no JUnit report"
        else:
            try:
                report = parse_junit(bytes(report_bytes).decode("utf-8", "replace"), ctx.framework or "")
            except ValueError as exc:
                problem = "the JUnit report cannot be read (%s)" % plain_text(str(exc), 80)
            if report is not None and not report:
                report, problem = None, "the JUnit report holds none of the generated tests"
        if problem:
            status, why = "failed", problem
    ran = status == "ok"
    files: Dict[str, Any] = {}
    for name, (case, text) in sorted(generated.items()):
        verdict = file_verdict(ctx.framework or "", case, report, ran=ran)
        files[name] = {"case": case, "class": "reference" if case in tg_gen.REFERENCE_CASES else "bot", "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), **verdict}
    counts = {key: 0 for key in ("pass", "fail", "skip", "error", "missing")}
    for row in files.values():
        for test in row["tests"].values():
            counts[test["outcome"]] += 1
    complete = ran and counts["missing"] == 0 and counts["error"] == 0
    tail = termtext.clean(outcome.out, limit=OUT_LIMIT).text[-cli_cmd.BATS_TAIL:]
    document = {"schema": SCHEMA, "target": ctx.target, "framework": ctx.framework, "n": 0, "status": status, "why": why, "exit": outcome.code if outcome.status == "ok" else None, "seconds": outcome.seconds,
                "complete": complete, "files": files, "summary": counts, "values": dict(values), "notes": list(notes)[:20], "stdout": tail}
    return importkit.mask_parsed(document, ctx.root)


def store(ctx: TgCtx, document: Dict[str, Any]) -> int:
    n, folder = cmdkit.out_dir(ctx.cli_dir / SEAMS_FOLDER, True)
    document["n"] = n
    write_json_atomic(folder / "result.json", document)
    return n


def _timeout(args: argparse.Namespace) -> float:
    value = args.timeout if args.timeout is not None else DEFAULT_TIMEOUT
    if not 10 <= value <= MAX_TIMEOUT:
        raise Stop(2, "--timeout is 10 to %d seconds" % MAX_TIMEOUT)
    return float(value)


def _words(args: argparse.Namespace) -> List[str]:
    words = list(args.argv)
    if words[:1] == ["--"]:
        words = words[1:]
    try:
        return cli_cmd.check_argv(words)
    except ValueError as exc:
        raise Stop(2, str(exc))


def cmd_seams(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    timeout = _timeout(args)
    cmdkit.need_run(root, args.run)
    try:
        module = check_module(args.framework, args.module, root)
    except ValueError as exc:
        raise Stop(2, str(exc))
    if not _SOURCE_ROOT_RE.fullmatch(args.source_root) or ".." in args.source_root.split("/"):
        raise Stop(2, "--source-root is a plain relative folder of the project (default .)")
    values = tg_gen._read_values(root, args.values)
    cases = list(dict.fromkeys(args.case or tg_gen.CASES))
    generated: Dict[str, Tuple[str, str]] = {}
    notes: List[str] = []
    effective: Dict[str, Any] = {}
    for case in cases:
        built = tg_gen.build(args.framework, case, values)
        notes.extend(built.notes)
        for name, text in built.files.items():
            generated[name] = (case, text)
            effective = built.values
    for note in notes:
        warn(note)
    if not generated:
        raise Stop(4, "no test could be generated: " + "; ".join(notes)[:300])
    user_words = _words(args)
    try:
        words = check_runner(user_words) if user_words else default_runner(args.framework, sorted(generated))
    except ValueError as exc:
        raise Stop(2, str(exc))
    ctx = prepare(args, root, environ, words)
    began = time.monotonic()
    outcome = cli_cmd.Outcome("not_run", why="dry run")
    try:
        try:
            command = seam_command(ctx, seam_env(args.framework, module, args.source_root))
        except (ValueError, target_run.Refused) as exc:
            raise Stop(4, "the runner refused the command: %s" % plain_text(str(exc), 200))
        outcome = cli_cmd.call_built(ctx, command, cls="mutate", timeout=timeout, stage=make_stage({n: t for n, (_c, t) in generated.items()}), harvest=harvest_report, surface=SURFACE, runner=_runner())
    finally:
        if not ctx.dry:
            left = cli_discover.settle(ctx)
            if left is not None:
                warn("the target's container or scratch folder may be left behind: %s (tg_cmd.py down removes the run's containers by label)" % left)
    if ctx.dry:
        return 0
    document = seams_document(ctx, outcome, generated, effective, notes)
    n = store(ctx, document)
    if outcome.raw:
        try:
            termtext.quarantine_next(ctx.cli_dir / "quarantine", "seams-%d.raw", outcome.raw)
        except (OSError, ValueError):
            pass
    if isinstance(outcome.harvested, (bytes, bytearray)):
        try:
            termtext.quarantine_next(ctx.cli_dir / "quarantine", "seams-%d.xml", bytes(outcome.harvested))
        except (OSError, ValueError):
            pass
    complete = document["complete"]
    cmdkit.ledger_note(root, ctx.run_id, {"scanner": SCANNER, "status": "ran" if complete else "failed", "exit": 0 if complete else 4, "results": document["summary"]["pass"] + document["summary"]["fail"],
                                         "seconds": round(time.monotonic() - began, 1), **({} if complete else {"error": plain_text(document["why"] or "the run is incomplete", 120)})}, surface=SURFACE)
    passed = sorted(name for name, row in document["files"].items() if row["passed"])
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(ctx.cli_dir / SEAMS_FOLDER / str(n) / "result.json"), "status": document["status"], "complete": complete, "passed": passed,
                                 "failed": sorted(set(document["files"]) - set(passed)), "summary": document["summary"]}) + "\n")
    if document["status"] != "ok":
        warn("the seam run did not finish (%s): no file counts as passed" % plain_text(document["why"], 160))
        return 4
    if not complete:
        warn("the seam run is incomplete (a missing test or a contract problem of the bot module): read %s" % (ctx.cli_dir / SEAMS_FOLDER / str(n) / "result.json"))
    return 0


def cmd_down(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    removed = target_run.cleanup(root, args.run, _runner())
    sys.stdout.write(json.dumps({"tool": SCANNER, "removed": removed}) + "\n")
    return 0


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_cmd.py", allow_abbrev=False, description="Run the generated framework seam tests of a Telegram bot in its own runner, offline.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("seams", help="generate, stage and run the seam tests; keep the result for tg_results.py", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", metavar="bot:@NAME", help="the bot target of the confirmed scope (default: the only one)")
    p.add_argument("--framework", required=True, choices=tg_gen.FRAMEWORKS)
    p.add_argument("--service", required=True, metavar="SERVICE", help="the Compose service whose image holds the bot and its test runner")
    p.add_argument("--module", required=True, metavar="MODULE", help="grammy, telegraf: a file of the project that exports `bot` or `createBot`; aiogram, python-telegram-bot: a dotted module name")
    p.add_argument("--source-root", default=".", metavar="DIR", help="Python only: the folder of the project that holds the module (put on PYTHONPATH; default .)")
    p.add_argument("--case", action="append", choices=tg_gen.CASES, help="a case to run; repeat the option for more (default: all %d)" % len(tg_gen.CASES))
    p.add_argument("--values", metavar="FILE", help="a JSON file of the project with the values a test takes (see references/frameworks.md)")
    p.add_argument("--timeout", type=float, metavar="S", help="seconds the whole run may take (default %d, 10 to %d)" % (DEFAULT_TIMEOUT, MAX_TIMEOUT))
    p.add_argument("--flow", help="the flow whose approval a production action needs")
    p.add_argument("--dry-run", action="store_true", help="print the guard command (one JSON list) and run nothing")
    p.add_argument("argv", nargs=argparse.REMAINDER, help="-- RUNNER...: the bot's own test runner (default per framework)")
    p.set_defaults(func=cmd_seams)
    p = sub.add_parser("down", help="remove the run's target containers by label", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_down)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {target_run.Refused: 4, target_run.StartFailed: 4, tg_gen.TemplateError: 5})


if __name__ == "__main__":
    sys.exit(main())
