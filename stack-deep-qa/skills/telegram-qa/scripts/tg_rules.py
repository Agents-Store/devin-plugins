"""Seven static rules for a Telegram bot's own code, run with the pinned `ast-grep`: what the code says about its webhook secret, initData checks, HTML replies, callback buttons and token literals.

    tg_rules.py scan --run R [--source DIR] [--dry-run]

`scan` reads the folder `--source` (a folder of the project under test, default the project; `--root` after `scan` is the same option, kept so that older command lines work: the project is the `--root` before `scan`) and keeps `runs/<run>/telegram/rules/<n>/result.json` (schema `deep-qa/tg-rules@1`).
It starts no process of the bot's: the pinned `ast-grep` binary runs in `debian-slim` with the rules and the source mounted read-only, no network, no capability, a user that is never root (`provision.docker_argv`, the
path `cli_discover.py flags` uses); npm scripts never run. The rules are staged from `assets/ast-grep-security/` into `runs/<run>/telegram/rules-scratch/` (their sha256 is in the result) and mounted from there.
`node_modules`, virtual environments, `site-packages`, `vendor`, `dist`, `build` and `.git` are not scanned (`@tma.js` compares its hash with `===` itself); `.deep-qa` is hidden and skipped by ast-grep.

| Rule | File | Oracle | Confidence | What it reads |
|---|---|---|---|---|
| R1 | `webhook-secret-js`, `webhook-secret-py` | `tg-rule-webhook-secret` | medium | a webhook route or entry point (grammY, Telegraf, aiogram, python-telegram-bot) with no secret token |
| R2 | `initdata-compare` | `tg-rule-initdata` | medium | initData's hash compared with `==` or `===` in a function that builds the `WebAppData` HMAC |
| R3 | `auth-date-missing` | `tg-rule-auth-date` | low (`expiresIn: 0`: high; aiogram: medium) | a validator called in a function that never reads `auth_date`, and `expiresIn: 0` |
| R4 | `parse-mode-html` | `tg-rule-parse-mode` | low | `parse_mode` HTML with text built from user fields and no escape call in the same expression |
| R5 | `callback-owner` | `tg-rule-callback-owner` | low | a callback handler that loads or changes an object by the id in the button data and never mentions the sender |
| R6 | `callback-length` | `tg-rule-callback-length` | low | `callback_data` built from several values; the finding carries a length FORMULA, never an exact length |
| R7 | `token-literal` | `tg-rule-token` | medium | a string literal shaped like a bot token (the 34-character tails of the documentation's own examples included); the literal is never printed |

ast-grep follows no data flow, so every rule is a heuristic and carries `confidence: high|medium|low` (the table in this file, which a test holds equal to each rule file's `metadata`); a finding SAYS "verify" and
never "confirmed". The registry's Telegram rules are not used (their licence, and a token regex that misses the 34-character examples). Semgrep is not used.

The tool's JSON output is hostile input: it is cleaned by `termtext.clean`, read one bounded line at a time, only the rule id (looked up in the table), the file, the line and a masked excerpt are kept (the excerpt of
R7 is never kept), and the result is masked on its parsed form (`importkit.mask_parsed`); the raw output goes to `runs/<run>/telegram/quarantine/` (mode 0600). A rule that did not run, an output that is cut or
unreadable and a cap on the number of findings make the result `complete: false`: an incomplete scan is never a clean one.

Exit codes: 0 a result was written (read `complete`), 2 usage, 4 the pinned ast-grep or `debian-slim` is not installed or a rule did not run, 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts", _HERE.parents[1] / "cli-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import loads_bounded, write_json_atomic  # noqa: E402
import cli_discover  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import importkit  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
import termtext  # noqa: E402

RUNNER: Any = None                    # patchable: runner(argv, *, env, cwd, timeout) -> (code, out, err); None is `cli_discover`'s bounded runner
SURFACE = "telegram"
SCANNER = "tg-rules"                  # the scanner note name (PF-34)
SCHEMA = "deep-qa/tg-rules@1"
RULES_DIR = Path(__file__).resolve().parents[1] / "assets" / "ast-grep-security"
STAGED = "rules-scratch"              # runs/<run>/telegram/rules-scratch/: the rules as they were when the scan ran, mounted read-only
RESULTS = "rules"                     # runs/<run>/telegram/rules/<n>/result.json
RULES_MOUNT = "/rules"
SRC_MOUNT = "/src"
BINARY_MOUNT = "/tools/ast-grep"
AST_TIMEOUT = 300.0
MAX_AST_BYTES = 32 * 1024 ** 2
MAX_LINE = 1024 * 1024
MAX_FINDINGS = 500
EXCERPT = 160
# not scanned: what the project installs, builds or vendors (a library of ours that compares with `===` is not the bot's code)
EXCLUDE_GLOBS = ("!**/node_modules/**", "!**/.git/**", "!**/.venv/**", "!**/venv/**", "!**/site-packages/**", "!**/vendor/**", "!**/dist/**", "!**/build/**", "!**/__pycache__/**", "!**/.deep-qa/**")
VERIFY = "verify: "
ID_WIDTH_TYPICAL = 10                 # digits of a user id
ID_WIDTH_WORST = 20                   # a 64-bit id and a sign


class Rule(NamedTuple):
    rule: str                         # R1 .. R7
    file: str                         # the rule file's stem
    oracle: str
    confidence: str                   # high | medium | low
    title: str


# one entry per rule DOCUMENT of the files (a file holds one document per language); a test holds this table equal to each file's `metadata`
RULES: Dict[str, Rule] = {}


def _add(ids: Sequence[str], rule: str, file: str, oracle: str, confidence: str, title: str) -> None:
    for rule_id in ids:
        RULES[rule_id] = Rule(rule, file, oracle, confidence, title)


_add(("webhook-secret-js", "webhook-secret-ts"), "R1", "webhook-secret-js", "tg-rule-webhook-secret", "medium", VERIFY + "a webhook route or entry point with no secret token")
_add(("webhook-secret-py",), "R1", "webhook-secret-py", "tg-rule-webhook-secret", "medium", VERIFY + "a webhook route or entry point with no secret token")
_add(("initdata-compare-js", "initdata-compare-ts", "initdata-compare-py"), "R2", "initdata-compare", "tg-rule-initdata", "medium",
     VERIFY + "initData's hash is compared with == or === instead of a constant-time compare")
_add(("auth-date-missing-js", "auth-date-missing-ts"), "R3", "auth-date-missing", "tg-rule-auth-date", "low", VERIFY + "an initData validator is called in a function that never reads auth_date or sets an expiry")
_add(("auth-date-missing-py",), "R3", "auth-date-missing", "tg-rule-auth-date", "medium", VERIFY + "an initData validator is called in a function that never reads auth_date")
_add(("auth-date-zero-js", "auth-date-zero-ts"), "R3", "auth-date-missing", "tg-rule-auth-date", "high", VERIFY + "expiresIn is 0: the initData age check is off")
_add(("parse-mode-html-js", "parse-mode-html-ts", "parse-mode-html-py"), "R4", "parse-mode-html", "tg-rule-parse-mode", "low",
     VERIFY + "parse_mode HTML with text built from user-controlled fields and no escape call in the same expression")
_add(("callback-owner-js", "callback-owner-ts", "callback-owner-py"), "R5", "callback-owner", "tg-rule-callback-owner", "low",
     VERIFY + "a callback handler loads or changes an object by the id in the button data and never mentions the sender")
_add(("callback-length-js", "callback-length-ts", "callback-length-py"), "R6", "callback-length", "tg-rule-callback-length", "low",
     VERIFY + "callback_data is built from several values and may pass the 64-byte limit")
_add(("token-literal-py", "token-literal-js", "token-literal-ts", "token-literal-json", "token-literal-yaml"), "R7", "token-literal", "tg-rule-token", "medium",
     VERIFY + "a string literal has the shape of a Telegram bot token; if it is real, rotate it with BotFather")
RULE_FILES: Tuple[str, ...] = tuple(dict.fromkeys(r.file for r in RULES.values()))
TOKEN_RUN_RE = re.compile(r"[0-9]{6,12}:[A-Za-z0-9_-]{34,}")      # a token-shaped run anywhere in a line (no boundary: a token that the line is cut inside must still go)
TOKEN_RE = re.compile(r"(^|[^0-9])[0-9]{6,12}:[A-Za-z0-9_-]{34,}")          # digits, a colon, 34 or more characters: the tail of the documentation's own examples is 34, not the 35 some registries ask for


# ---------------------------------------------------------------- the length formula of R6

def _literals_and_values(expr: str) -> Optional[Tuple[int, int]]:
    """`(literal bytes, number of values)` of one `callback_data` expression: a template literal, an f-string, a `%` format, `.format(...)` or a `+` chain; None when the shape is not one of these."""
    text = expr.strip()
    quote = re.match(r"([fFrRbB]*)(`|\"|')", text)
    if text.startswith("`") or (quote is not None and "f" in quote.group(1).lower()):
        body = text[len(quote.group(1)) + 1:-1] if quote else text[1:-1]
        pattern = r"\$\{[^}]*\}" if text.startswith("`") else r"\{[^{}]*\}"
        values = len(re.findall(pattern, body))
        literal = re.sub(pattern, "", body)
        return len(literal.encode("utf-8", "replace")), values
    if re.search(r"%\s*\(?", text) and re.match(r"[rRbB]?['\"]", text):
        body = re.match(r"[rRbB]?(['\"])(.*?)\1\s*%", text, re.S)
        if body:
            values = len(re.findall(r"%[sdriuxXfc]", body.group(2)))
            return len(re.sub(r"%[sdriuxXfc]", "", body.group(2)).encode("utf-8", "replace")), values
    if ".format(" in text:
        body = re.match(r"['\"](.*?)['\"]\s*\.format", text, re.S)
        if body:
            return len(re.sub(r"\{[^{}]*\}", "", body.group(1)).encode("utf-8", "replace")), len(re.findall(r"\{[^{}]*\}", body.group(1)))
    parts, depth, current, quote_char = [], 0, "", ""
    for ch in text:
        if quote_char:
            current += ch
            if ch == quote_char:
                quote_char = ""
            continue
        if ch in "'\"":
            quote_char = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "+" and depth == 0:
            parts.append(current)
            current = ""
            continue
        current += ch
    parts.append(current)
    if len(parts) >= 2:
        literal = sum(len(p.strip()[1:-1].encode("utf-8", "replace")) for p in parts if re.fullmatch(r"\s*(['\"]).*\1\s*", p, re.S))
        return literal, sum(1 for p in parts if not re.fullmatch(r"\s*(['\"]).*\1\s*", p, re.S))
    return None


def callback_formula(match_text: str, data_text: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """The length formula of a `callback_data` match: `{literal_bytes, values, typical, worst, formula, over_64}` or None when the expression is not a shape this can count. `data_text` is the argument
    ast-grep captured (the second argument of `.text(...)`); without it the text after `callback_data` and its `:` or `=` is read. It is a FORMULA, not a length: a value is counted at the width of an id
    (10 characters typical, 20 worst), because the code cannot say what a value holds."""
    expression = data_text
    if expression is None:
        found = re.search(r"callback_data\s*[:=]\s*", match_text)
        if found is None:
            return None
        expression = match_text[found.end():]
    counted = _literals_and_values(expression)
    if counted is None:
        return None
    literal, values = counted
    typical, worst = literal + values * ID_WIDTH_TYPICAL, literal + values * ID_WIDTH_WORST
    return {"literal_bytes": literal, "values": values, "typical": typical, "worst": worst, "over_64": worst > 64,
            "formula": "%d literal bytes + %d values x %d to %d characters = %d to %d bytes (the limit is 64)" % (literal, values, ID_WIDTH_TYPICAL, ID_WIDTH_WORST, typical, worst)}


# ---------------------------------------------------------------- reading ast-grep's output

def mask_tokens(text: str) -> str:
    """`text` as a reader sees it (`termtext.visible`: a hidden character that splits a token is removed first) with every token-shaped run replaced by `***`. A hard-coded bot token on the line of a match of ANY
    rule (R1 to R6: `Application.builder().token("...").build().run_webhook(...)`) must not be copied into a finding or a quarantine file: the masker of `importkit` hides a value after a key, never a bare token."""
    return TOKEN_RUN_RE.sub("***", termtext.visible(text))


def quarantine_text(raw: str) -> Optional[str]:
    """The raw output of a rule as the quarantine file may keep it: every token-shaped run replaced by `***`; None (no raw copy at all) when a run is still there once each line is read as the JSON it is
    (a `\\u200b` escape is a character there) and hidden characters are cut: the case of a token that zero-width characters split. The text is otherwise kept as it came."""
    masked = TOKEN_RUN_RE.sub("***", raw)
    views = [masked]
    for line in masked.splitlines():
        try:
            views.append(json.dumps(loads_bounded(line, 32), ensure_ascii=False))
        except (ValueError, RecursionError):
            continue
    return None if any(TOKEN_RUN_RE.search(termtext.visible(view)) for view in views) else masked


def _line_of(item: Mapping[str, Any]) -> Optional[int]:
    rng = item.get("range") if isinstance(item.get("range"), dict) else {}
    start = rng.get("start") if isinstance(rng.get("start"), dict) else {}
    line = start.get("line")
    return line + 1 if isinstance(line, int) and not isinstance(line, bool) and 0 <= line < 10 ** 7 else None


def _file_of(item: Mapping[str, Any]) -> str:
    name = item.get("file")
    if not isinstance(name, str):
        return ""
    name = name[len(SRC_MOUNT) + 1:] if name.startswith(SRC_MOUNT + "/") else name.lstrip("/")
    return importkit.clip(mask_tokens(name), 200, values=False)


def read_hits(stream: str, file_rule: str, limit: int = MAX_FINDINGS + 1) -> Tuple[List[Dict[str, Any]], List[str]]:
    """`(findings, problems)` from `ast-grep scan --json=stream` output of one rule file. Each line is JSON read bounded (`loads_bounded`, at most `MAX_LINE` characters); a line that is not an object
    is a problem; the rule id must be one of this file's documents (an id the table does not know is dropped and counted: the tool's own message and metadata are never believed). The kept fields are
    the file, the line, a masked excerpt of the matched line (R7: none) and, for R6, the length formula. At most `limit` findings are built (a hostile output of a million matches costs a bounded
    amount of work): the caller reads more than `MAX_FINDINGS` as a cap."""
    findings: List[Dict[str, Any]] = []
    problems: List[str] = []
    unknown = 0
    for number, raw in enumerate(stream.splitlines(), 1):
        if not raw.strip():
            continue
        if len(raw) > MAX_LINE:
            problems.append("line %d is longer than %d characters" % (number, MAX_LINE))
            continue
        try:
            item = loads_bounded(raw, 32)
        except (ValueError, RecursionError):
            problems.append("line %d is not JSON" % number)
            continue
        if not isinstance(item, dict):
            problems.append("line %d is not an object" % number)
            continue
        rule_id = item.get("ruleId")
        rule = RULES.get(rule_id) if isinstance(rule_id, str) else None
        if rule is None or rule.file != file_rule:
            unknown += 1
            continue
        line = _line_of(item)
        if line is None:
            problems.append("line %d has no position" % number)
            continue
        meta = item.get("metaVariables") if isinstance(item.get("metaVariables"), dict) else {}
        single = meta.get("single") if isinstance(meta.get("single"), dict) else {}
        data = single.get("DATA") if isinstance(single.get("DATA"), dict) else {}
        found: Dict[str, Any] = {"rule": rule.rule, "rule_id": rule_id, "oracle": rule.oracle, "confidence": rule.confidence, "file": _file_of(item), "line": line, "message": rule.title}
        if rule.rule != "R7":
            source = item.get("lines") if isinstance(item.get("lines"), str) else ""
            found["excerpt"] = importkit.clip(mask_tokens(source), EXCERPT)           # masked BEFORE it is cut: a cut inside a token would leave a part of it
        if rule.rule == "R6":
            text = item.get("text") if isinstance(item.get("text"), str) else ""
            formula = callback_formula(text, data.get("text") if isinstance(data.get("text"), str) else None)
            if formula is not None:
                found["formula"] = formula
        found["signature"] = "%s %s %s" % (rule_id, found["file"], line)
        findings.append(found)
        if len(findings) >= limit:
            break
    if unknown:
        problems.append("%d match%s of a rule this scan did not run were dropped" % (unknown, "" if unknown == 1 else "es"))
    return findings, problems


# ---------------------------------------------------------------- staging and the command

def stage_rules(dest: Path) -> Dict[str, str]:
    """Copy the plugin's rule files (by name: the folder is not listed) into the run's scratch folder (a fresh folder, each file 0444) and return `{name: sha256}`. A rule file that is not a regular file is refused (ValueError)."""
    names = [f + ".yml" for f in RULE_FILES]
    if dest.exists():
        shutil.rmtree(str(dest))
    dest.mkdir(mode=0o700, parents=True)
    hashes: Dict[str, str] = {}
    for name in names:
        source = RULES_DIR / name
        if not stat.S_ISREG(os.lstat(str(source)).st_mode):
            raise ValueError("a rule file is not a regular file")
        data = source.read_bytes()
        target = dest / name
        target.write_bytes(data)
        os.chmod(str(target), 0o444)
        hashes[name] = hashlib.sha256(data).hexdigest()
    os.chmod(str(dest), 0o755)                  # the container user reads it: the files are read-only and the mount is read-only
    return hashes


def scan_command(run_id: str, lock: dict, binary: Path, rules: Path, source: Path, rule_file: str, dry_run: bool = False) -> List[str]:
    """`ast-grep scan -r /rules/<file>.yml --json=stream --globs ... /src` in `debian-slim`: the pinned binary, the rules and the source mounted read-only, no network, the run label on the container. A dry run makes nothing (the staged rules folder, and the binary of a machine that has not installed it, may not be there): `dry_run` plans them."""
    if rule_file not in RULE_FILES:
        raise ValueError("a rule file is one of the plugin's own")
    args = ["scan", "-r", "%s/%s.yml" % (RULES_MOUNT, rule_file), "--json=stream"]
    for glob in EXCLUDE_GLOBS:
        args += ["--globs", glob]
    args.append(SRC_MOUNT)
    return provision.docker_argv("debian-slim", args, lock=lock, mounts=[provision.Mount(binary, BINARY_MOUNT, "ro"), provision.Mount(rules, RULES_MOUNT, "ro"), provision.Mount(source, SRC_MOUNT, "ro")],
                                 entrypoint=BINARY_MOUNT, labels={provision.RUN_LABEL: run_id}, user=provision.unprivileged_user(),
                                 dry_run=dry_run)


def _runner() -> Any:
    if RUNNER is not None:
        return RUNNER
    return lambda argv, **kw: cli_discover.bounded_runner(argv, limit=MAX_AST_BYTES, **kw)


def _source(root: Path, value: Optional[str]) -> Path:
    base = Path(os.path.realpath(root))
    path = Path(os.path.realpath(base / value)) if value else base
    try:
        path.relative_to(base)
    except ValueError:
        raise Stop(2, "--source is a folder of the project under test")
    if not path.is_dir():
        raise Stop(2, "--source is not a folder")
    return path


# ---------------------------------------------------------------- scan

def cmd_scan(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    source = _source(root, args.scan_root)
    lock = cmdkit.lock_or_stop()
    runner = _runner()
    binary: Optional[Path] = None
    if not args.dry_run:
        try:
            if runner(["docker", "image", "inspect", provision.image_ref("debian-slim", lock)], env=None, cwd=str(root), timeout=60.0)[0] != 0:
                raise provision.NotInstalled("debian-slim: the image is missing: run provision.py install --tool debian-slim (the human must agree)")
            binary = provision.bin_path("ast-grep", "ast-grep", lock, environ)
        except provision.NotInstalled as exc:
            raise Stop(4, plain_text(str(exc), 300))
    else:
        binary = Path("/nonexistent/ast-grep")
    surface_dir = run_dir / SURFACE
    staged = surface_dir / STAGED
    if args.dry_run:
        for rule_file in RULE_FILES:
            sys.stdout.write(json.dumps(scan_command(args.run, lock, binary, staged, source, rule_file, dry_run=True)) + "\n")
        return 0
    surface_dir.mkdir(parents=True, exist_ok=True)
    try:
        hashes = stage_rules(staged)
    except (OSError, ValueError) as exc:
        raise Stop(5, "the rules cannot be staged: %s" % plain_text(str(exc), 120))
    began = time.monotonic()
    findings: List[Dict[str, Any]] = []
    rules: List[Dict[str, Any]] = []
    raw_parts: List[str] = []
    problems: List[str] = []
    capped = False
    for rule_file in RULE_FILES:
        command = scan_command(args.run, lock, binary, staged, source, rule_file)
        code, out, err = runner(command, env=None, cwd=str(root), timeout=AST_TIMEOUT)
        out = out or ""
        row: Dict[str, Any] = {"file": rule_file, "rules": sorted({r.rule for r in RULES.values() if r.file == rule_file}), "status": "ran", "hits": 0}
        if code not in (0, 1) or len(out.encode("utf-8", "replace")) > MAX_AST_BYTES:
            row.update(status="failed", why="exit %s%s" % (code, ", output too large" if len(out) > MAX_AST_BYTES else ""))
            problems.append("%s (%s)" % (rule_file, row["why"]))
            rules.append(row)
            continue
        if rule_file != "token-literal":                # the raw output of R7 holds the literal itself: it is kept nowhere
            kept = quarantine_text(out)
            if kept is not None:
                raw_parts.append(kept)
        cleaned = termtext.clean(out, limit=MAX_AST_BYTES)
        hits, trouble = read_hits(cleaned.text, rule_file)
        if trouble:
            row["notes"] = [plain_text(t, 120) for t in trouble[:5]]
        if any("not JSON" in t or "not an object" in t or "no position" in t or "longer than" in t for t in trouble):
            row["status"] = "failed"
            row["why"] = "the output could not be read"
            problems.append("%s (the output could not be read)" % rule_file)
        row["hits"] = len(hits)
        room = MAX_FINDINGS - len(findings)
        if len(hits) > room:
            capped = True
            hits = hits[:max(room, 0)]
        findings.extend(hits)
        rules.append(row)
    complete = not problems and not capped
    document = {"schema": SCHEMA, "n": 0, "source": os.path.relpath(source, Path(os.path.realpath(root))), "complete": complete, "findings": findings, "rules": rules,
                "problems": [plain_text(p, 160) for p in problems], "capped": capped, "rules_sha256": hashes, "excluded": list(EXCLUDE_GLOBS),
                "note": "heuristics: ast-grep follows no data flow, so each finding says verify"}
    n, folder = cmdkit.out_dir(surface_dir / RESULTS, True)
    document["n"] = n
    write_json_atomic(folder / "result.json", importkit.mask_parsed(document, root))
    if raw_parts:
        try:
            termtext.quarantine_next(surface_dir / "quarantine", "rules-%d.raw", "\n".join(raw_parts).encode("utf-8", "replace"))
        except (OSError, ValueError):
            pass
    cmdkit.ledger_note(root, args.run, {"scanner": SCANNER, "status": "ran" if complete else "failed", "exit": 0 if complete else 4, "results": len(findings), "seconds": round(time.monotonic() - began, 1),
                                         **({} if complete else {"error": plain_text(problems[0] if problems else "the findings were capped", 120)})}, surface=SURFACE)
    sys.stdout.write(json.dumps({"tool": SCANNER, "out": str(folder / "result.json"), "complete": complete, "findings": len(findings), "by_rule": {r: sum(1 for f in findings if f["rule"] == r) for r in sorted({f["rule"] for f in findings})}}) + "\n")
    if not complete:
        warn("the scan is incomplete (%s): it is not a clean scan" % plain_text(problems[0] if problems else "the findings were capped", 160))
    return 0 if complete else 4


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_rules.py", allow_abbrev=False, description="Run the seven static rules for a Telegram bot's code with the pinned ast-grep.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("scan", help="scan a folder of the project with rules R1 to R7", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--source", "--root", dest="scan_root", metavar="DIR", help="the folder of the project to scan, relative to the project (default: the project); `--root` after `scan` is the same option, not the project: "
                                                                          "the project is the `--root` before `scan`")
    p.add_argument("--dry-run", action="store_true", help="print the ast-grep commands (one JSON list a line) and run nothing")
    p.set_defaults(func=cmd_scan)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
