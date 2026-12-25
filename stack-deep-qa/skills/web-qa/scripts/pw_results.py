"""Playwright JSON reports of a flow turned into finding candidates.

`candidates` reads the JSON reports that `pw_project.py test` wrote (`project/results/<flow>-<n>.json`, one per
attempt) and returns `{candidates, heal, blocked, skipped, refused_paths, other}`:

- `candidates`: finding candidates at oracle level 1, one per distinct (oracle, route, signature): a failed
  `expect` (`assertion`, high), the fixture's `deep-qa-oracles` (`pageerror` medium, `http-5xx` high,
  `request-failed` low) and `deep-qa-axe` violations (critical/high, serious/medium, moderate/low, minor/info).
  A test may attach several `deep-qa-axe` and `deep-qa-oracles` (one per `checkA11y` call or recorded page): all are read, their
  entries together capped at `MAX_ENTRIES` a test. An axe candidate is per rule and page (the attachment's `url`, a path).
  `reproductions` is `{"passed": reports in which the signature appears, "attempts": reports read}`. Every candidate has an
  `id`, `WEB-` and 8 hex digits of the sha256 of flow, oracle, route and signature, so the verifier stores it by id
  (`findings.py add --candidate WEB-...`) and no text of the page is ever put on a command line.
  `noise` (`{"request-aborted": N}`, only when N > 0) counts the `net::ERR_ABORTED` request failures, which are never candidates, and `expected`
  counts the 5xx entries that a repeatable `--expect-status "METHOD /path STATUS"` declared a designed refusal (also never candidates).
- `heal`: failures to find an element outside an `expect` (a locator timeout, a strict-mode violation) with the
  spec file and line; the healer works on these, they are never candidates.
- `blocked`: the browser requests the origin policy blocked, as `{origin, method}`.
- `skipped`: the reports that were not read (too big, not UTF-8 JSON, nested too deep, too many tests, wrong shape) and the
  evidence files that were not copied because they hold a secret value or would take the run's evidence over `MAX_EVIDENCE_BYTES`.
- `refused_paths`: distinct attachment paths that were not copied (outside `web/project/`, a symlink, not a regular
  file, over `copy_bytes`).
- `other`: failures that are neither (a test timeout, a navigation timeout, `axe canary failed`) and candidates that
  did not validate, so that nothing disappears silently.

Reports are tool output and so untrusted: bounded size, strict UTF-8, bounded nesting, bounded test count; every text
goes through `secrets_scrub.scrub` (`masking.mask_text` plus the value of every role and target secret). Evidence files (screenshots only: `.png`, `.jpg`, `.jpeg`; a trace or a video holds the typed
passwords and the request headers, so no other attachment is ever copied) are copied from the project folder to
`evidence/web/<flow>/<signature>/` of the run and nowhere else. `console` prints the masked, bounded console log of an attempt (`results/<flow>-<n>.log`, the newest by number unless `--attempt N`). Exit codes: 0 ok, 2 usage, 5 no report could be read.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import base64
import binascii
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, loads_bounded, paths, read_bounded_json, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import secrets_scrub  # noqa: E402
import termtext  # noqa: E402

LIMITS = {"bytes": 33554432, "depth": 64, "tests": 5000, "attachments": 200, "copy_bytes": 104857600}
BODY_BYTES = 1048576
MAX_ENTRIES = 1000
MAX_CANDIDATES = 1000
MAX_EVIDENCE = 12
MAX_EVIDENCE_BYTES = 200 * 1024 ** 2             # every evidence file of the run, as copies, together
EVIDENCE_SUFFIXES = (".png", ".jpg", ".jpeg")      # a trace or a video holds typed values and request headers: never evidence
LOG_READ_BYTES = 262144                          # `pw_project.py test` keeps at most this much of a log
CONSOLE_CHARS = 65536                            # what `console` prints: the last part of the log
SIGNATURE_CHARS = 200
TITLE_CHARS = 120
TEXT_CHARS = 300
ORACLE_ATTACHMENT, AXE_ATTACHMENT = "deep-qa-oracles", "deep-qa-axe"
SEVERITY = {"assertion": "high", "pageerror": "medium", "http-5xx": "high", "request-failed": "low"}
AXE_SEVERITY = {"critical": "high", "serious": "medium", "moderate": "low", "minor": "info"}
SEVERITY_RANK = {name: n for n, name in enumerate(findings.SEVERITIES)}
FAILED = ("failed", "timedOut", "interrupted")

_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s\"'<>`)\]]+", re.I)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_TIME = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?\b")
_HEX = re.compile(r"\b(?:0x[0-9a-f]+|(?=[0-9a-f]*\d)[0-9a-f]{6,})\b", re.I)
_NUMBER = re.compile(r"(?<![A-Za-z_\d])\d+(?:\.\d+)?")
_QUOTED = re.compile(r"(?<![\w])([\"'`])(?:(?!\1).){0,200}\1(?!\w)")
_PATH = re.compile(r"(^|\s)(/[^\s]*)")
_ID_SEGMENT = re.compile(r"\d+|[0-9a-f]{8,}|[0-9a-f]{8}-[0-9a-f-]{27}", re.I)
_EXPECT = re.compile(r"\bexpect(?:\.(?:soft|poll))?\(")
_ACTION_TIMEOUT = re.compile(r"(?:Test timeout of \d+ms exceeded|Timeout \d+ms exceeded)")
_WAITING_FOR = re.compile(r"waiting for (?:locator\(|getBy\w+\(|frameLocator\(|selector\b|['\"])")
_FILE_NAME = re.compile(r"[^A-Za-z0-9._-]")


class _Skip(Exception):
    """A report that is not read."""


# ---------------------------------------------------------------- signatures

def _url_path(match: "re.Match[str]") -> str:
    url = match.group(0)
    rest = url.split("://", 1)[1]
    path = "/" + rest.split("/", 1)[1] if "/" in rest else "/"
    path = re.split(r"[?#]", path, 1)[0]
    return "/".join("{id}" if _ID_SEGMENT.fullmatch(seg) else seg for seg in path.split("/"))


def _id_segments(match: "re.Match[str]") -> str:
    return match.group(1) + "/".join("{id}" if _ID_SEGMENT.fullmatch(seg) else seg for seg in match.group(2).split("/"))


def _plain(segment: str) -> str:
    segment = _PATH.sub(_id_segments, segment)
    segment = _UUID.sub("N", segment)
    segment = _TIME.sub("N", segment)
    segment = _HEX.sub("N", segment)
    return _NUMBER.sub("N", segment)


def _normalise(line: str) -> str:
    """One line with URLs cut to their path and times, numbers, hex ids and UUIDs written as N; quoted text stays."""
    line = _URL.sub(_url_path, line)
    out: List[str] = []
    pos = 0
    for quoted in _QUOTED.finditer(line):
        out.append(_plain(line[pos:quoted.start()]))
        out.append(quoted.group(0))
        pos = quoted.end()
    out.append(_plain(line[pos:]))
    return "".join(out)


def signature(oracle: str, text: str) -> str:
    """A stable signature of a failure: the first line of `text`, plus its `Expected:` and `Received:` lines for an
    assertion, with ANSI codes stripped, URLs cut to their path (`{id}` for id segments), and times, numbers, hex ids
    and UUIDs written as N (quoted values stay). Cut to 200 characters and masked."""
    lines = [secrets_scrub.scrub(line.strip()) for line in secrets_scrub.scrub_values(termtext.visible(text)).split("\n")]
    lines = [line for line in lines if line]
    if not lines:
        return "empty"
    picked = [lines[0]]
    if oracle == "assertion":
        if not _EXPECT.search(lines[0]):                       # `expect(x, 'message')`: the message is the first line, the matcher follows it
            picked += [line for line in lines[1:3] if _EXPECT.search(line)]
        picked += [line for line in lines[1:] if line.startswith(("Expected:", "Received:")) and line not in picked]
    joined = " | ".join(re.sub(r"\s+", " ", _normalise(line)) for line in picked)
    return secrets_scrub.scrub(joined[:SIGNATURE_CHARS])


def _clip(text: object, limit: int = TEXT_CHARS) -> str:
    return importkit.clip(text, limit)


def _heading(text: str) -> str:
    """The first line of `text` as a title shows it: masked, URLs cut to their path, nothing else rewritten (a number, a time or a hex
    id stays, unlike in the signature, which is the identity), cut to `TITLE_CHARS`."""
    for line in secrets_scrub.scrub_values(termtext.visible(text)).split("\n"):
        if line.strip():
            return secrets_scrub.scrub(re.sub(r"\s+", " ", _URL.sub(_url_path, line.strip())))[:TITLE_CHARS]
    return ""


def _normal_path(path: str) -> str:
    """A request path as the signature writes it: no query or fragment, id segments written `{id}`."""
    return "/".join("{id}" if _ID_SEGMENT.fullmatch(seg) else seg for seg in re.split(r"[?#]", path, 1)[0].split("/"))


def parse_expect_status(values: Sequence[str]) -> Set[Tuple[str, str, int]]:
    """`--expect-status "METHOD /path STATUS"` values as `(METHOD, normalised path, STATUS)`; ValueError names a malformed one."""
    found: Set[Tuple[str, str, int]] = set()
    for value in values:
        parts = value.split()
        if (len(parts) != 3 or not parts[0].isalpha() or not parts[1].startswith("/") or not re.fullmatch(r"5\d\d", parts[2])):
            raise ValueError('--expect-status takes "METHOD /path STATUS" with a 5xx status, for example "POST /api/checkout 503": got "%s"'
                             % _clip(value, 60))
        found.add((parts[0].upper(), _normal_path(parts[1]), int(parts[2])))
    return found


def _joined(documents: List[Dict[str, Any]], key: str) -> List[Any]:
    """The `key` lists of the attachments of one result, one after the other, `MAX_ENTRIES` entries in all."""
    out: List[Any] = []
    for document in documents:
        out.extend(_list(document.get(key))[:MAX_ENTRIES - len(out)])
    return out


def _page_path(raw: object) -> str:
    """The path of the page an axe scan ran on: the `url` of the attachment (a path, as the fixture writes it), without a query or
    a fragment, id segments written `{id}`, masked; "" when the attachment names none (a report of an older fixture)."""
    if not isinstance(raw, str) or not raw.startswith("/"):
        return ""
    return secrets_scrub.scrub(_normal_path(raw[:500]))[:200]


# ---------------------------------------------------------------- small readers of untrusted JSON

def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _tests(document: object) -> List[Tuple[Dict[str, Any], Dict[str, Any], List[str]]]:
    """`(spec, test, describe titles)` of every test of a report; _Skip when the shape is wrong or there are too many."""
    root = _dict(document)
    if not isinstance(root.get("suites"), list):
        raise _Skip("not a Playwright JSON report")
    found: List[Tuple[Dict[str, Any], Dict[str, Any], List[str]]] = []
    stack: List[Tuple[Dict[str, Any], List[str], int]] = [(_dict(s), [], 0) for s in reversed(root["suites"])]
    visited = 0
    while stack:
        suite, titles, depth = stack.pop()
        visited += 1
        if visited > LIMITS["tests"] * 4 or depth > LIMITS["depth"]:
            raise _Skip("too many suites")
        for spec in _list(suite.get("specs")):
            spec = _dict(spec)
            for test in _list(spec.get("tests")):
                found.append((spec, _dict(test), titles))
                if len(found) > LIMITS["tests"]:
                    raise _Skip("too many tests")
        title = _str(suite.get("title"))
        inner = titles + [title] if depth > 0 and title else titles
        for child in reversed(_list(suite.get("suites"))):
            stack.append((_dict(child), inner, depth + 1))
    return found


# ---------------------------------------------------------------- paths and evidence

def _file_in_project(project: Path, raw: object) -> Tuple[str, Optional[Path]]:
    """`("ok", path)` for a regular file inside the project with no symlink on the way, `("missing", None)` for a
    path inside it that does not exist, `("refused", None)` for everything else."""
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return "refused", None
    candidate = raw if os.path.isabs(raw) else os.path.join(str(project), raw)
    lexical = Path(os.path.normpath(candidate))
    base = Path(os.path.normpath(str(project)))
    try:
        relative = lexical.relative_to(base)
    except ValueError:
        return "refused", None
    if not relative.parts:
        return "refused", None
    current = base
    info = None
    for part in relative.parts:
        current = current / part
        try:
            info = os.lstat(str(current))
        except FileNotFoundError:
            return "missing", None
        except OSError:
            return "refused", None
        if stat.S_ISLNK(info.st_mode):
            return "refused", None
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > LIMITS["copy_bytes"]:
        return "refused", None
    return "ok", lexical


def _attachment_json(project: Path, attachment: Dict[str, Any], refused: Set[str]) -> Optional[Dict[str, Any]]:
    """The JSON object of a `deep-qa-*` attachment: its base64 body, else the file it points to inside the project."""
    body = attachment.get("body")
    try:
        if isinstance(body, str):
            if len(body) > BODY_BYTES * 3:
                return None
            data = base64.b64decode("".join(body.split()), validate=True)       # wrapped base64 reads too
            if len(data) > BODY_BYTES:
                return None
            parsed = loads_bounded(data.decode("utf-8"), LIMITS["depth"])
        elif isinstance(attachment.get("path"), str):
            verdict, path = _file_in_project(project, attachment["path"])
            if verdict == "refused":
                refused.add(attachment["path"])
            if path is None:
                return None
            parsed = read_bounded_json(path, BODY_BYTES, LIMITS["depth"])
        else:
            return None
    except (ValueError, binascii.Error, OSError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _plain_size(path: Path) -> int:
    """The size of a regular file, 0 for anything else (missing, a link, a folder)."""
    try:
        info = os.lstat(str(path))
    except OSError:
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def _tree_bytes(folder: Path) -> int:
    """The size of the plain files below `folder`, never following a link."""
    total = 0
    for here, dirs, files in os.walk(str(folder), followlinks=False):
        for name in files:
            try:
                info = os.lstat(os.path.join(here, name))
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(source), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as handle, open(str(target), "wb") as out:
        while True:
            block = handle.read(1 << 20)
            if not block:
                break
            out.write(block)
    os.chmod(str(target), 0o600)


# ---------------------------------------------------------------- one report

class _Seen:
    """What one candidate looked like where it was first seen."""

    def __init__(self, fields: Dict[str, Any], files: List[Path]) -> None:
        self.fields = fields
        self.files = files
        self.reports = 0


def _spec_name(raw: str, project: Path) -> str:
    text = raw.replace("\\", "/")
    base = str(project).replace("\\", "/").rstrip("/") + "/"
    if text.startswith(base):
        text = text[len(base):]
    elif text.startswith("/") or re.match(r"[A-Za-z]:/", text):
        cut = text.rfind("/specs/")
        text = text[cut + 1:] if cut >= 0 else "specs/" + text.rsplit("/", 1)[-1]
    parts = [_FILE_NAME.sub("_", p) for p in text.split("/") if p not in ("", ".", "..")]
    if not parts or parts[0] != "specs":
        parts.insert(0, "specs")
    return "/".join(parts)


def _route_of(message: str, title: str) -> str:
    found = _URL.search(message)
    if found:
        path = _url_path(found)
        if path:
            return secrets_scrub.scrub(path)[:200]
    return _clip(title, 200) or "unknown"


def _classify(message: str) -> Tuple[str, str]:
    """`("assertion", "")`, `("heal", reason)` or `("other", "")` for one error message (ANSI already stripped)."""
    lines = [line for line in message.split("\n") if line.strip()]
    first = lines[0] if lines else ""
    if "strict mode violation" in message:
        return "heal", "strict-mode"
    if _EXPECT.search(first) or any(_EXPECT.search(line) for line in lines[1:3]):       # `expect(x, 'message')`: the message comes first, the matcher line next
        return "assertion", ""
    if _ACTION_TIMEOUT.search(message) and _WAITING_FOR.search(message):
        return "heal", "locator-timeout"
    return "other", ""


def _location(result: Dict[str, Any], error: Dict[str, Any], spec: Dict[str, Any]) -> Tuple[str, int]:
    for place in (result.get("errorLocation"), error.get("location")):
        place = _dict(place)
        if isinstance(place.get("file"), str):
            line = place.get("line")
            return place["file"], line if isinstance(line, int) and not isinstance(line, bool) and line > 0 else 1
    line = spec.get("line")
    return _str(spec.get("file")), line if isinstance(line, int) and not isinstance(line, bool) and line > 0 else 1


class _Collector:
    def __init__(self, run_dir: Path, flow: str, expected: Optional[Set[Tuple[str, str, int]]] = None) -> None:
        self.run_dir = run_dir
        self.flow = flow
        self.expected = expected or set()           # (METHOD, normalised path, status) the flow's writer declared a designed refusal
        self.expected_seen = 0
        self.aborted = 0                            # `net::ERR_ABORTED` entries: the browser's own cancel, counted and never a candidate
        self.project = run_dir / "web" / "project"
        self.seen: Dict[Tuple[str, str, str], _Seen] = {}
        self.heal: Dict[Tuple[str, int, str, str], Dict[str, Any]] = {}
        self.other: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.blocked: Set[Tuple[str, str]] = set()
        self.refused: Set[str] = set()
        self.reports = 0
        self.evidence_skipped = 0
        self.evidence_bytes = _tree_bytes(run_dir / "evidence" / "web")      # everything already kept, every flow, every call

    def note(self, key: Tuple[str, str, str], fields: Dict[str, Any], files: List[Path], here: Set) -> None:
        if len(self.seen) >= MAX_CANDIDATES and key not in self.seen:
            return
        entry = self.seen.setdefault(key, _Seen(fields, files))
        if key not in here:
            here.add(key)
            entry.reports += 1
        for path in files:
            if path not in entry.files and len(entry.files) < MAX_EVIDENCE:
                entry.files.append(path)

    def read(self, report: Path) -> None:
        document = read_bounded_json(report, LIMITS["bytes"], LIMITS["depth"])
        tests = _tests(document)
        here: Set[Tuple[str, str, str]] = set()
        for spec, test, titles in tests:
            title = " > ".join(titles + [_str(spec.get("title"))])
            for result in _list(test.get("results")):
                self.result(_dict(result), spec, title, here)
        self.reports += 1

    def result(self, result: Dict[str, Any], spec: Dict[str, Any], title: str, here: Set) -> None:
        oracle_docs: List[Dict[str, Any]] = []
        axe_docs: List[Dict[str, Any]] = []
        files: List[Path] = []
        for attachment in _list(result.get("attachments"))[:LIMITS["attachments"]]:
            attachment = _dict(attachment)
            name = _str(attachment.get("name"))
            if name == ORACLE_ATTACHMENT:                      # a test may attach one of each per call: every one is read
                found = _attachment_json(self.project, attachment, self.refused)
                if found:
                    oracle_docs.append(found)
            elif name == AXE_ATTACHMENT:
                found = _attachment_json(self.project, attachment, self.refused)
                if found:
                    axe_docs.append(found)
            elif isinstance(attachment.get("path"), str) and attachment["path"].lower().endswith(EVIDENCE_SUFFIXES):
                verdict, path = _file_in_project(self.project, attachment["path"])
                if verdict == "refused":
                    self.refused.add(attachment["path"])
                elif path is not None and path not in files:
                    files.append(path)
        for blocked in _joined(oracle_docs, "blocked"):
            blocked = _dict(blocked)
            if isinstance(blocked.get("origin"), str) and isinstance(blocked.get("method"), str):
                self.blocked.add((_clip(blocked["origin"], 200), _clip(blocked["method"], 20)))
        for entry in _joined(oracle_docs, "oracles"):
            self.oracle(_dict(entry), title, files, here)
        taken = 0
        for document in axe_docs:                              # the page of each scan comes from its own attachment
            page = _page_path(document.get("url"))
            for violation in _list(document.get("violations"))[:MAX_ENTRIES - taken]:
                taken += 1
                self.violation(_dict(violation), title, files, here, page)
        if result.get("status") in FAILED:
            errors = _list(result.get("errors")) or [result.get("error")]
            for error in errors[:20]:
                self.failure(_dict(error), result, spec, title, files, here)

    def candidate(self, oracle: str, sig: str, route: str, files: List[Path], here: Set, severity: str,
                  heading: str = "", **extra: Any) -> None:
        fields = {"title": ("%s: %s" % (oracle, heading or sig))[:TITLE_CHARS], "surface": "web", "kind": "bug",
                  "severity": severity, "oracle": oracle, "route": route, "signature": sig, "oracle_level": 1,
                  "flow": self.flow, "env": {"browser": "chromium"}, "steps": ["run flow %s: %s" % (self.flow, route)]}
        fields.update({k: v for k, v in extra.items() if v})
        self.note((oracle, route, sig), fields, files, here)

    def oracle(self, entry: Dict[str, Any], title: str, files: List[Path], here: Set) -> None:
        kind = _str(entry.get("oracle"))
        if kind == "pageerror":
            message = _clip(entry.get("message"))
            self.candidate(kind, signature(kind, message), _clip(title, 200), files, here, SEVERITY[kind],
                           expected="no uncaught exception in the page", actual=message)
        elif kind == "http-5xx":
            method, path, status = _clip(entry.get("method"), 20), _clip(entry.get("path"), 200), entry.get("status")
            if (method.upper(), _normal_path(path), status) in self.expected:
                self.expected_seen += 1                           # a refusal the flow's writer declared (`--expect-status`): counted, not a bug
                return
            where = "%s %s %s" % (method, path, status if isinstance(status, int) else "")
            self.candidate(kind, signature(kind, where.strip()), _clip(title, 200), files, here, SEVERITY[kind],
                           expected="no server error response", actual=_clip("HTTP %s from %s %s" % (status, method, path)))
        elif kind == "request-failed":
            method, path = _clip(entry.get("method"), 20), _clip(entry.get("path"), 200)
            error, origin = _clip(entry.get("error"), 100), _clip(entry.get("origin"), 100)
            if error == "net::ERR_ABORTED":
                self.aborted += 1                                 # a navigation cut by the spec, a prefetch, a fetch the next page cancelled: the browser's own cancel, not a bug
                return
            self.candidate(kind, signature(kind, "%s %s %s" % (method, path, error)), _clip(title, 200), files, here,
                           SEVERITY[kind], expected="every request completes",
                           actual=_clip("%s %s%s failed: %s" % (method, origin, path, error)))

    def violation(self, violation: Dict[str, Any], title: str, files: List[Path], here: Set, page: str = "") -> None:
        rule = _FILE_NAME.sub("-", _str(violation.get("id")))[:60] or "unknown-rule"
        severity = AXE_SEVERITY.get(_str(violation.get("impact")), "low")
        nodes = [_dict(n) for n in _list(violation.get("nodes"))[:10]]
        targets = ", ".join(_clip(" ".join(str(t) for t in _list(n.get("target"))), 60) for n in nodes)
        where = ("on %s: " % page) if page else ""
        self.candidate("axe", signature("axe", rule), page or _clip(title, 200), files, here, severity, rule_id=rule,
                       expected="no accessibility violation of rule %s" % rule,
                       actual=_clip("%s%s: %s" % (where, violation.get("help", ""), targets)))

    def failure(self, error: Dict[str, Any], result: Dict[str, Any], spec: Dict[str, Any], title: str,
                files: List[Path], here: Set) -> None:
        message = termtext.visible(_str(error.get("message")))
        kind, reason = _classify(message)
        first = _clip(next((ln for ln in message.split("\n") if ln.strip()), ""))
        if kind == "assertion":
            sig = signature("assertion", message)
            lines = message.split("\n")
            expected = next((ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("Expected:")), "")
            actual = next((ln.split(":", 1)[1].strip() for ln in lines if ln.startswith("Received:")), "")
            self.candidate("assertion", sig, _route_of(message, title), files, here, SEVERITY["assertion"],
                           heading=_heading(message), expected=_clip(expected), actual=_clip(actual))
            return
        raw_file, line = _location(result, error, spec)
        if kind == "heal":
            waiting = next((ln.strip() for ln in message.split("\n") if "waiting for" in ln), "")
            note = _clip("%s %s" % (first, waiting))
            file = _spec_name(raw_file, self.project)
            key = (file, line, reason, signature("heal", note))
            entry = self.heal.setdefault(key, {"file": file, "line": line, "test": _clip(title, 200), "reason": reason,
                                               "message": note, "reports": 0})
            entry["reports"] += 1
        else:
            key = (title, signature("other", first))
            entry = self.other.setdefault(key, {"test": _clip(title, 200), "message": first, "reports": 0})
            entry["reports"] += 1

    # ------------------------------------------------------------ output

    def evidence(self, key: Tuple[str, str, str], entry: _Seen) -> List[str]:
        folder = importkit.sha16(*key)
        base = self.run_dir / "evidence" / "web" / self.flow / folder
        out: List[str] = []
        taken: Set[str] = set()
        for source in entry.files:
            name = _FILE_NAME.sub("_", source.name)[:100]
            if not name.strip("."):
                name = "file"
            n, stem = 1, name
            while name in taken:
                n += 1
                name = "%d-%s" % (n, stem)
            try:
                size = os.lstat(str(source)).st_size
                kept = _plain_size(base / name)                   # a copy that is overwritten is not counted twice
                if self.evidence_bytes - kept + size > MAX_EVIDENCE_BYTES or secrets_scrub.file_holds_value(source):
                    self.evidence_skipped += 1                    # over the cap, or a secret value inside: never copied
                    continue
                _copy(source, base / name)
                self.evidence_bytes += size - kept
            except OSError:
                continue
            taken.add(name)
            out.append("evidence/web/%s/%s/%s" % (self.flow, folder, name))
        return out

    def build(self) -> dict:
        attempts = self.reports
        built: List[dict] = []
        for key, entry in self.seen.items():
            passed = entry.reports
            raw = dict(entry.fields)
            identity = "|".join((self.flow,) + key)
            raw["reproductions"] = {"passed": passed, "attempts": max(attempts, passed)}
            raw["confidence"] = "high" if passed == attempts and attempts >= 2 else "medium" if passed >= 2 else "low"
            files = self.evidence(key, entry)
            if files:
                raw["evidence"] = files
            try:
                item = findings.normalize(raw)
                item["id"] = "WEB-" + importkit.sha16(identity)[:8]
                built.append(item)
            except findings.FindingError as exc:
                self.other[("invalid", "|".join(key))] = {"test": raw["route"], "message": _clip("candidate refused: %s" % exc),
                                                           "reports": passed}
        built.sort(key=lambda c: (SEVERITY_RANK[c["severity"]], c["oracle"], c["signature"]))
        out = {"candidates": built,
               "heal": sorted(self.heal.values(), key=lambda h: (h["file"], h["line"], h["reason"])),
               "blocked": [{"origin": o, "method": m} for o, m in sorted(self.blocked)],
               "refused_paths": len(self.refused),
               "other": sorted(self.other.values(), key=lambda o: (o["test"], o["message"]))}
        if self.aborted:
            out["noise"] = {"request-aborted": self.aborted}
        if self.expected_seen:
            out["expected"] = self.expected_seen
        return out


def candidates(reports: List[Path], *, run_dir: Path, flow: str, expect_status: Sequence[str] = ()) -> dict:
    """The candidates, heal list and blocked requests of the reports of one flow; see the module docstring. `expect_status` holds
    `"METHOD /path STATUS"` values (ValueError when one is malformed)."""
    run_dir = Path(run_dir)
    collector = _Collector(run_dir, flow, parse_expect_status(expect_status))
    skipped = 0
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        for report in reports:
            try:
                collector.read(Path(report))
            except (_Skip, ValueError, OSError, RecursionError):
                skipped += 1
        out = collector.build()
    out["skipped"] = skipped + collector.evidence_skipped
    out["attempts"] = collector.reports
    return out


# ---------------------------------------------------------------- command line

def cmd_candidates(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = paths.run_dir(root, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    if paths.FLOW_RE.fullmatch(args.flow) is None:
        sys.stderr.write("flow must be a short id of letters, digits, . _ -\n")
        return 2
    out = confine_out(run_dir, args.out or str(run_dir / "candidates" / ("web-%s.json" % args.flow)))
    try:
        result = candidates([Path(r) for r in args.report], run_dir=run_dir, flow=args.flow, expect_status=args.expect_status or [])
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    try:
        settled = importkit.settle(run_dir, out, result, replace=args.replace)
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, result)
    sys.stdout.write(json.dumps({"out": str(out), "candidates": len(result["candidates"]), "heal": len(result["heal"]),
                                 "blocked": len(result["blocked"]), "other": len(result["other"]),
                                 "skipped": result["skipped"], "refused_paths": result["refused_paths"],
                                 **{key: result[key] for key in ("noise", "expected") if key in result},
                                 **{key: settled[key] for key in ("already_listed", "kept_from_earlier", "replaced")}}) + "\n")
    for note in importkit.settle_notes(settled, out):
        sys.stderr.write(note + "\n")
    if result["skipped"] and result["attempts"] == 0:
        sys.stderr.write("no report could be read\n")
        return 5
    return 0


def _log_numbers(results: Path, flow: str) -> List[int]:
    """The attempt numbers of the `<flow>-<n>.log` files in `results/`, ascending."""
    pattern = re.compile(re.escape(flow) + r"-([1-9]\d{0,5})\.log")
    try:
        names = os.listdir(str(results))
    except OSError:
        return []
    return sorted(int(m.group(1)) for m in (pattern.fullmatch(name) for name in names) if m)


def cmd_console(args: argparse.Namespace) -> int:
    """Print the console log of one attempt of a flow (the newest by number, or `--attempt N`): read as bytes from a plain file of the
    spec project, cut to the last `CONSOLE_CHARS` characters, escape sequences removed, masked. Nothing is written."""
    run_dir = paths.run_dir(args.root_path, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    if paths.FLOW_RE.fullmatch(args.flow) is None:
        sys.stderr.write("flow must be a short id of letters, digits, . _ -\n")
        return 2
    if args.attempt is not None and args.attempt < 1:
        sys.stderr.write("--attempt must be 1 or more\n")
        return 2
    project = run_dir / "web" / "project"
    numbers = _log_numbers(project / "results", args.flow)
    wanted = args.attempt if args.attempt is not None else (numbers[-1] if numbers else None)
    if wanted is None or wanted not in numbers:
        sys.stderr.write("no console log of flow %s%s: run pw_project.py test first%s\n" % (
            args.flow, "" if args.attempt is None else " attempt %d" % args.attempt,
            "" if not numbers else " (attempts with a log: %s)" % ", ".join(str(n) for n in numbers)))
        return 2
    relative = "results/%s-%d.log" % (args.flow, wanted)
    verdict, path = _file_in_project(project, relative)
    if path is None:
        sys.stderr.write("the log %s is not a plain file inside the spec project: not read\n" % relative)
        return 2
    with open(str(path), "rb") as handle:                                   # a plain file (checked above): at most what the writer keeps, plus one byte to see a longer one
        data = handle.read(LOG_READ_BYTES + 1)
    text = secrets_scrub.scrub(secrets_scrub.scrub_values(termtext.visible(data[:LOG_READ_BYTES].decode("utf-8", "replace"))))
    shown = text[-CONSOLE_CHARS:]
    sys.stderr.write("attempt %d of %s%s\n" % (wanted, args.flow, "" if len(shown) == len(text) else
                                              ": the last %d of %d characters" % (len(shown), len(text))))
    sys.stdout.write(shown if shown.endswith("\n") or not shown else shown + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pw_results.py", description="Playwright JSON reports as finding candidates.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn the reports of one flow into candidates, heal items and blocked requests")
    p.add_argument("--run", required=True)
    p.add_argument("--flow", required=True)
    p.add_argument("--report", required=True, nargs="+", metavar="FILE", help="JSON reports, one per attempt")
    p.add_argument("--out", metavar="FILE", help="default: candidates/web-<flow>.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.add_argument("--expect-status", action="append", metavar='"METHOD /path STATUS"',
                   help='a designed refusal of the flow (for example "POST /api/checkout 503"): a matching 5xx is counted as `expected`, not a candidate; repeatable')
    p.add_argument("--replace", action="store_true", help="write only the fresh candidates over the file (the default merges them with the candidates it already holds, by id)")
    p.set_defaults(func=cmd_candidates)
    p = sub.add_parser("console", help="print the masked, bounded console log of an attempt of a flow (the newest, or --attempt N)")
    p.add_argument("--run", required=True)
    p.add_argument("--flow", required=True)
    p.add_argument("--attempt", type=int, metavar="N", help="the attempt number (default: the newest log)")
    p.set_defaults(func=cmd_console)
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
