"""What the Telegram layers left in `runs/<run>/telegram/`, turned into `TG-` finding candidates. A read-only importer: it starts no process, opens no socket and writes only a finding's evidence file below
`evidence/telegram/` and its own `candidates/telegram-results.json`.

`candidates(folder, *, run_dir)` reads the surface folder and returns `{candidates, skipped, files, over_limit, other, failed_runs, complete, sources}`. Every input is output of a tool or of a target, so it is
untrusted: files are plain and bounded (`importkit`), every document is cleaned and masked on its PARSED form (`importkit.mask_parsed`), every text that is shown goes through `importkit.clip`, and an input
that is missing, unreadable, capped or marked incomplete by its writer is INCOMPLETE (`failed_runs`, `complete: false`), never clean. What is read:

- `user/transcript.jsonl` (`tg_user.py`, schema `deep-qa/tg-transcript@1`): the oracles of the `~~tg-user` driver. A step is judged against its bookkeeping (`ctx`: `case`, `step`, `owner`, `marker`,
  `canary`, `before_sha`, `repeat_of`, `clean_state`, `start_param_kind`), and its reply is read from the step itself and from the `wait_reply` or `read_last` that carries the same `case` and `step`.
  `callback-idor` (account B's forged callback reveals or changes account A's object; the CONTROL, B on its own object, must have worked, or the case is incomplete), `handler-exception` (a reply that
  carries a stack trace or an exception name), `no-reply` (level 2: only a no-answer that a clean-state repeat repeated), `injection-canary` (a DIFFERENTIAL against a plain control of the same case: a
  canary evaluated, a database or template error, or silence after HTML specials; never only an error status), `start-param-abuse` (another user's data in the reply to a foreign id, a spent one-time
  token accepted again, a stack trace for an odd `/start` value).
- `seams/<n>/result.json` (`tg_cmd.py`, `deep-qa/tg-seams@1`): `tg-seam-failure` and `stars-*`. A Stars delivery check with `values.delivery_marker` null is HEURISTIC (any send counted as a delivery): its
  title says so and its confidence is low. A failure of a `reference` case is the pinned framework changing, a contract problem is the module not loading: neither is a finding.
- `http/<n>/result.json` (`tg_http.py`, `deep-qa/tg-http@1`): the cases' own findings (`initdata-forgery-accepted`, `auth-date-unchecked`, `user-id-substitution`, `webhook-no-secret`). A case that ended
  `incomplete` or `pending_log` can still hold a real finding (an accepted forgery before a later timeout): the finding AND the incompleteness are both reported.
- `rules/<n>/result.json` (`tg_rules.py`, `deep-qa/tg-rules@1`): the static `tg-rule-*` oracles, each a `verify:` heuristic.
- `miniapp/*.json` (`tg_miniapp.py`, `deep-qa/tg-miniapp@1`): `initdata-in-url` (low confidence: the verifier raises it); only the fields `findings.normalize` accepts are taken, with the result copied
  as evidence. Its `manual` items are notes.
- `recorded.jsonl` (the relay in record mode): `callback-data-over-64`, a button of the bot whose `callback_data` is longer than 64 bytes. The log is complete only per `tg_relay.read_log_state`; a
  violation read from an incomplete log is still reported, with the incompleteness.

A candidate's id is `TG-` and 8 hex digits of `importkit.sha16(telegram|screen|oracle|signature)`; its evidence is `evidence/telegram/<sig16>.json` (schema `deep-qa/tg-evidence@1`). A signature never holds
message text. The evidence of a transcript oracle holds the steps' text and is PURGED after the report (`tg_purge.py`) unless the finding is confirmed. Exit codes: 0 ok, 2 usage, 5 nothing could be read.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import bisect
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qs

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, loads_bounded, paths, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import secrets_scrub  # noqa: E402
import tg_relay  # noqa: E402

SURFACE = "telegram"
PREFIX = "TG-"
EVIDENCE_SCHEMA = "deep-qa/tg-evidence@1"
SCHEMAS = {"transcript": "deep-qa/tg-transcript@1", "seams": "deep-qa/tg-seams@1", "http": "deep-qa/tg-http@1", "rules": "deep-qa/tg-rules@1", "miniapp": "deep-qa/tg-miniapp@1"}
LIMITS = {"transcript_bytes": 8 * 1024 ** 2, "transcript_lines": 20000, "line": 256 * 1024, "folder": 500, "recorded_lines": 20000, "text": 20000, "records_in_evidence": 12}
MAX_CANDIDATES = 500
MAX_OTHER = 100
TITLE_CHARS = 120
EXCERPT_CHARS = 600
CALLBACK_LIMIT = 64                   # bytes: the Bot API's own limit for `callback_data`
SEND_OPS = ("send_text", "open_dialog", "press_button", "upload_file", "inline_query")
WAIT_OPS = ("wait_reply", "read_last")
STAR_DELIVERY = ("stars-delivers-only-on-payment", "stars-idempotent-charge", "stars-foreign-payer")      # the checks that count a send as a delivery when no `delivery_marker` is given
HTTP_ORACLES = {"initdata-forgery-accepted": "high", "auth-date-unchecked": "medium", "user-id-substitution": "high", "webhook-no-secret": "high"}
RULE_SEVERITY = {"R1": "medium", "R2": "low", "R3": "low", "R4": "low", "R5": "medium", "R6": "low", "R7": "high"}
CONFIDENCES = ("high", "medium", "low")
# oracle -> (kind, severity, oracle_level, confidence): the defaults; a call may lower or raise the severity for one case
TABLE: Dict[str, Tuple[str, str, int, str]] = {
    "callback-idor": ("security", "high", 1, "medium"),
    "handler-exception": ("bug", "medium", 1, "medium"),
    "no-reply": ("bug", "low", 2, "low"),
    "injection-canary": ("security", "medium", 1, "medium"),
    "start-param-abuse": ("security", "medium", 1, "medium"),
    "callback-data-over-64": ("bug", "medium", 1, "high"),
    "tg-seam-failure": ("bug", "medium", 1, "medium"),
    "initdata-in-url": ("security", "medium", 1, "low"),
}

# a stack trace or an exception name in a reply: (label, pattern). The label, never the text, goes into a signature.
TRACE_PATTERNS = (("python-traceback", re.compile(r"Traceback \(most recent call last\)|File \"[^\"]+\", line \d+")),
                  ("js-stack", re.compile(r"^\s*at [^\s(]+ \([^)]*:\d+(?::\d+)?\)|^\s*at [^\s(]+:\d+:\d+", re.M)),
                  ("java-stack", re.compile(r"^\s*at [A-Za-z_$][\w$.]*\([\w$.]+\.java:\d+\)", re.M)),
                  ("go-panic", re.compile(r"goroutine \d+ \[|^panic: ", re.M)),
                  ("dotnet-stack", re.compile(r"^\s*at .+ in .+:line \d+", re.M)),
                  ("exception-name", re.compile(r"\b[A-Z][A-Za-z]{2,40}(?:Error|Exception): ")),
                  ("js-error", re.compile(r"Cannot read propert(?:y|ies) of|UnhandledPromiseRejection|is not a function\b")))
# a database or template error that a plain reply never carries
ERROR_TEXT = re.compile(r"syntax error|SQLSTATE|unterminated (?:quoted|string)|sqlite3?\.|psycopg|\bmysql\b|ORA-\d{4,5}|TemplateSyntaxError|jinja2|unexpected token|near \"|unclosed (?:quotation|string)", re.I)
_REASON = re.compile(r"[^A-Za-z0-9 ._:,()/=-]")
_Skip = importkit.Skip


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


def _listing(folder: Path) -> List[Path]:
    """The entries of a real folder (a link or a missing folder is empty), at most `LIMITS["folder"] + 1` so that a folder over the cap is seen. OSError when the folder cannot be listed: the caller says so,
    because an unreadable folder is not an empty one."""
    if folder.is_symlink() or not folder.is_dir():
        return []
    return sorted(folder.iterdir())[:LIMITS["folder"] + 1]


# ---------------------------------------------------------------- reading a transcript

def reply_texts(record: Mapping[str, Any]) -> List[str]:
    """The texts one step produced for the sender: the answer to a button, the new messages after it and the messages a read or wait returned (a message that says it is not the bot's is left out)."""
    result = _dict(record.get("result"))
    texts: List[str] = []
    if isinstance(result.get("answer_text"), str):
        texts.append(result["answer_text"])
    for key in ("new_messages", "messages"):
        for message in _list(result.get(key)):
            if isinstance(message, dict) and isinstance(message.get("text"), str) and message.get("from_bot") is not False:
                texts.append(message["text"])
    return texts


def _failed(record: Mapping[str, Any]) -> bool:
    return "error" in _dict(record.get("result"))


def _timed_out(record: Mapping[str, Any]) -> bool:
    result = _dict(record.get("result"))
    return result.get("timed_out") is True or result.get("error") == "timeout"


def trace_label(text: str) -> Optional[str]:
    for label, pattern in TRACE_PATTERNS:
        if pattern.search(text):
            return label
    return None


def _ctx_usable(ctx: Mapping[str, Any]) -> bool:
    """Whether the bookkeeping of a step can be indexed: `case`, `step`, `start_param_kind` and `owner` are text (or absent), `repeat_of` a whole number and `clean_state` a bool. The records are indexed by these
    values, so a hand-edited line that holds a list or a dict there would crash the reader: it is an unreadable line, counted and reported, never a crash."""
    for key in ("case", "step", "start_param_kind", "owner"):
        if ctx.get(key) is not None and not isinstance(ctx.get(key), str):
            return False
    if "repeat_of" in ctx and (isinstance(ctx["repeat_of"], bool) or not isinstance(ctx["repeat_of"], int)):
        return False
    return ctx.get("clean_state") is None or isinstance(ctx.get("clean_state"), bool)


class Case:
    """The steps of one `ctx.case`, in order, with the reply of a step found by the rule of the module text. The steps are indexed once (the waits of a role and step by number, the clean-state repeats by
    the step they repeat), so a case of any size is judged in time linear in its steps."""

    def __init__(self, name: str, records: Sequence[Dict[str, Any]]) -> None:
        self.name = name
        self.records = list(records)
        self._steps: Dict[Tuple[str, Tuple[str, ...]], List[Dict[str, Any]]] = {}
        self._waits: Dict[Tuple[Any, Any], Tuple[List[int], List[Dict[str, Any]]]] = {}
        self.repeats_of: Dict[int, List[Dict[str, Any]]] = {}
        for r in self.records:
            ctx = _dict(r.get("ctx"))
            if r.get("op") in WAIT_OPS:
                if "repeat_of" not in ctx:
                    numbers, rows = self._waits.setdefault((r.get("role"), ctx.get("step")), ([], []))
                    numbers.append(r["n"])
                    rows.append(r)
                elif ctx.get("clean_state") is True and isinstance(ctx.get("repeat_of"), int):
                    self.repeats_of.setdefault(ctx["repeat_of"], []).append(r)

    def steps(self, step: str, ops: Sequence[str] = SEND_OPS) -> List[Dict[str, Any]]:
        key = (step, tuple(ops))
        found = self._steps.get(key)
        if found is None:
            found = self._steps[key] = [r for r in self.records if _dict(r.get("ctx")).get("step") == step and r.get("op") in ops]
        return found

    def waited(self, record: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """The first wait or read of the same role and step after `record` (not a repeat)."""
        numbers, rows = self._waits.get((record.get("role"), _dict(record.get("ctx")).get("step")), ([], []))
        at = bisect.bisect_right(numbers, record["n"])
        return rows[at] if at < len(rows) else None

    def reply_of(self, record: Mapping[str, Any]) -> List[str]:
        """The record's own texts and those of the first later wait or read of the same role, case and step."""
        texts = list(reply_texts(record))
        later = self.waited(record)
        if later is not None:
            texts += reply_texts(later)
        return texts

    def repeats(self, record: Mapping[str, Any]) -> List[Dict[str, Any]]:
        """The clean-state repeats of `record` and of the wait that answers it."""
        wait = self.waited(record)
        return self.repeats_of.get(record["n"], []) + (self.repeats_of.get(wait["n"], []) if wait is not None else [])


# ---------------------------------------------------------------- the reader

class _Collector:
    def __init__(self, run_dir: Path, folder: Path) -> None:
        self.run_dir = run_dir
        self.folder = folder
        self.built: Dict[str, dict] = {}
        self.other: List[dict] = []
        self.failed_runs: List[dict] = []
        self.skipped = 0
        self.files = 0
        self.over = 0
        self.sources: Dict[str, int] = {}

    # ---- reading
    def read(self, path: Path, schema: Optional[str] = None) -> Any:
        """A bounded JSON file below the surface folder, masked on its PARSED form. None when there is no such file, or when it cannot be read or does not carry `schema` (counted as skipped and
        reported as a failed run: a file that is not read is not a clean result)."""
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

    def note(self, message: str) -> None:
        if len(self.other) < MAX_OTHER:
            self.other.append({"message": _clip(message, 300)})

    def failed(self, source: str, why: str, hint: str) -> None:
        self.failed_runs.append({"source": _clip(source, 120), "why": _clip(why, 200), "hint": _clip(hint, 200)})
        self.note("incomplete, not clean: %s (%s)" % (why, hint))

    # ---- one candidate
    def add(self, oracle: str, screen: str, sig: str, *, title: str, expected: str, actual: str, steps: Sequence[str], source: Mapping[str, Any], excerpt: str,
            evidence: Optional[Mapping[str, Any]] = None, severity: Optional[str] = None, kind: Optional[str] = None, level: Optional[int] = None, confidence: Optional[str] = None,
            fields: Optional[Mapping[str, Any]] = None, static: bool = False) -> Optional[str]:
        defaults = TABLE.get(oracle) or ("bug", "medium", 1, "medium")
        made = importkit.candidate(SURFACE, PREFIX, screen, oracle, sig)
        cid = made["id"]
        if cid in self.built:
            return cid
        if len(self.built) >= MAX_CANDIDATES:
            self.over += 1
            return None
        key = importkit.sha16(SURFACE, screen, oracle, sig)
        name = "evidence/%s/%s.json" % (SURFACE, key)
        document: Dict[str, Any] = {"schema": EVIDENCE_SCHEMA, "id": cid, "oracle": oracle, "route": screen, "signature": sig, "source": dict(source), "excerpt": _clip(excerpt, EXCERPT_CHARS)}
        document.update(evidence or {})
        target = self.run_dir / "evidence" / SURFACE / (key + ".json")
        raw: Dict[str, Any] = {"title": _clip(title, TITLE_CHARS), "surface": SURFACE, "kind": kind or defaults[0], "severity": severity or defaults[1], "oracle": oracle, "route": screen,
                               "signature": sig, "oracle_level": level if level is not None else defaults[2], "steps": [_clip(s, 200) for s in steps], "evidence": [name],
                               "reproductions": {"passed": 1, "attempts": 1}, "confidence": confidence or defaults[3]}
        for field, value in (("expected", expected), ("actual", actual)):
            if value:
                raw[field] = value
        raw.update(dict(fields or {}))
        try:
            item = findings.normalize(raw)
        except findings.FindingError as exc:
            self.note("candidate refused: %s" % _clip(exc, 200))
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(target, secrets_scrub.scrub_json(document))
        item["id"] = cid
        self.built[cid] = item
        return cid

    def entries(self, name: str) -> List[Path]:
        """The entries of the surface folder `name` (`seams`, `http`, `rules`, `miniapp`). A folder that is not there is empty; a link, or something that is not a folder, stands where a result folder should
        and is a failed read (`failed_runs`), never an empty one: a link may lead anywhere, and an empty list would read as a clean surface."""
        folder = self.folder / name
        try:
            if not importkit.present(folder):
                return []
        except _Skip as exc:
            self.skipped += 1
            self.failed("%s/" % name, "%s cannot be checked (%s)" % (name, _clip(exc, 60)), "its results are not read: the surface is incomplete, not clean")
            return []
        if folder.is_symlink() or not folder.is_dir():
            self.skipped += 1
            self.failed("%s/" % name, "%s is a link or not a folder" % name, "its results are not read: the surface is incomplete, not clean")
            return []
        try:
            entries = _listing(folder)
        except OSError:
            self.skipped += 1
            self.failed("%s/" % name, "%s cannot be listed" % name, "its results are not read: the surface is incomplete, not clean")
            return []
        if len(entries) > LIMITS["folder"]:
            self.over += len(entries) - LIMITS["folder"]
            entries = entries[:LIMITS["folder"]]
            self.failed("%s/" % name, "%s holds more than %d results" % (name, LIMITS["folder"]), "only the first were read")
        return entries

    # ---- the transcript
    def records(self) -> List[Dict[str, Any]]:
        path = self.folder / "user" / "transcript.jsonl"
        try:
            if not importkit.present(path):
                return []
        except _Skip as exc:
            self.skipped += 1
            self.failed("user/transcript.jsonl", "the transcript could not be checked (%s)" % _clip(exc, 60), "the steps are missing from the result: incomplete, not clean")
            return []
        try:
            size = os.lstat(str(path)).st_size
            data = importkit.read_plain(path, LIMITS["transcript_bytes"], base=self.folder, truncate=True)
        except (_Skip, OSError) as exc:
            self.skipped += 1
            self.failed("user/transcript.jsonl", "the transcript could not be read (%s)" % _clip(exc, 60), "the steps are missing from the result: incomplete, not clean")
            return []
        self.files += 1
        if size > LIMITS["transcript_bytes"]:
            self.failed("user/transcript.jsonl", "the transcript is larger than %d bytes: only its start was read" % LIMITS["transcript_bytes"], "judge the rest by hand")
        scope = secrets_scrub.root_of(self.run_dir)
        out: List[Dict[str, Any]] = []
        bad = 0
        lines = data.split(b"\n")
        if len(lines) > LIMITS["transcript_lines"]:
            self.over += len(lines) - LIMITS["transcript_lines"]
            lines = lines[:LIMITS["transcript_lines"]]
        for line in lines:
            if not line.strip():
                continue
            if len(line) > LIMITS["line"]:
                bad += 1
                continue
            try:
                record = loads_bounded(line.decode("utf-8", "replace"), 16)
                record = importkit.mask_parsed(record, scope)
            except (ValueError, RecursionError):
                bad += 1
                continue
            if (not isinstance(record, dict) or record.get("schema") != SCHEMAS["transcript"] or _int(record.get("n")) is None or record.get("role") not in ("a", "b")
                    or not isinstance(record.get("op"), str) or not isinstance(record.get("result"), dict)):
                bad += 1
                continue
            if record.get("ctx") is not None and not isinstance(record.get("ctx"), dict):
                bad += 1
                continue
            record["ctx"] = _dict(record.get("ctx"))
            if not _ctx_usable(record["ctx"]):
                bad += 1
                continue
            out.append(record)
        if bad:
            self.skipped += bad
            self.failed("user/transcript.jsonl", "%d line%s of the transcript could not be read" % (bad, "" if bad == 1 else "s"), "those steps are missing from the result: incomplete, not clean")
        out.sort(key=lambda r: r["n"])
        self.sources["transcript"] = len(out)
        return out

    def excerpt_records(self, records: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """The steps that explain a finding, cut: who sent what kind of step and the first lines of the replies. The text is what `tg_purge.py` removes."""
        out = []
        for record in list(records)[:LIMITS["records_in_evidence"]]:
            sent = _dict(record.get("sent"))
            out.append({"n": record["n"], "role": record.get("role"), "op": record.get("op"), "ctx": {k: v for k, v in _dict(record.get("ctx")).items() if k != "marker"},
                        "sent": {k: _clip(v, 200) for k, v in sent.items() if isinstance(v, (str, int)) and not isinstance(v, bool)},
                        "replies": [_clip(t, 300) for t in reply_texts(record)[:5]], "error": _str(_dict(record.get("result")).get("error")) or None})
        return out

    def transcript_candidate(self, oracle: str, screen: str, sig: str, records: Sequence[Mapping[str, Any]], **kw: Any) -> Optional[str]:
        return self.add(oracle, screen, sig, source={"kind": "transcript", "records": [r["n"] for r in records][:LIMITS["records_in_evidence"]]},
                        evidence={"transcript": self.excerpt_records(records)}, **kw)

    def transcript(self) -> None:
        records = self.records()
        if not records:
            return
        cases: Dict[str, List[Dict[str, Any]]] = {}
        for record in records:
            name = _str(record["ctx"].get("case"))
            cases.setdefault(name, []).append(record)
        for name, group in sorted(cases.items()):
            case = Case(name, group)
            self.idor(case)
            self.injection(case)
            self.start_params(case)
        self.exceptions(records)
        self.no_replies(records)

    def exceptions(self, records: Sequence[Dict[str, Any]]) -> None:
        own = {(_str(r["ctx"].get("case")), r["ctx"].get("step")) for r in records if r["ctx"].get("start_param_kind") is not None or r["ctx"].get("canary") is not None}
        for record in records:
            ctx = record["ctx"]
            if ctx.get("start_param_kind") is not None or ctx.get("canary") is not None or (_str(ctx.get("case")) and (_str(ctx.get("case")), ctx.get("step")) in own):      # judged by their own oracle
                continue
            for text in reply_texts(record):
                label = trace_label(text)
                if label is None:
                    continue
                op = _str(record.get("op"))
                self.transcript_candidate("handler-exception", "chat:%s" % op, "a reply carries %s after %s" % (label, op), [record], title="the bot answers %s with a stack trace or an exception (%s)" % (op, label),
                                          expected="a handler failure is logged by the bot, and the user gets a plain message", actual="the reply carries %s" % label,
                                          steps=["as %s send the step %d (%s)" % (record.get("role"), record["n"], op), "read the reply"], excerpt=text)
                break

    def no_replies(self, records: Sequence[Dict[str, Any]]) -> None:
        repeats_of: Dict[int, List[Dict[str, Any]]] = {}
        for r in records:
            rctx = _dict(r["ctx"])
            if isinstance(rctx.get("repeat_of"), int) and rctx.get("clean_state") is True:
                repeats_of.setdefault(rctx["repeat_of"], []).append(r)
        last_send: Dict[Tuple[Any, Any], Dict[str, Any]] = {}            # the newest earlier send of a role in a case, kept as the records go by (they are in order of `n`)
        for record in records:
            ctx = record["ctx"]
            if record.get("op") in SEND_OPS:
                last_send[(record.get("role"), ctx.get("case"))] = record
                continue
            if record.get("op") not in WAIT_OPS or not _timed_out(record) or "repeat_of" in ctx or ctx.get("canary") is not None:
                continue
            if reply_texts(record):
                continue
            repeats = repeats_of.get(record["n"], [])
            if not repeats:
                self.note("a step of case %s got no reply, and no clean-state repeat was run: not a candidate (repeat it from a clean state, ctx.repeat_of and ctx.clean_state)" % (_clip(ctx.get("case") or "-", 40)))
                continue
            if not all(_timed_out(r) and not reply_texts(r) for r in repeats):
                self.note("a step of case %s got no reply once and a reply on its clean-state repeat: flaky, not a candidate" % _clip(ctx.get("case") or "-", 40))
                continue
            sender = last_send.get((record.get("role"), ctx.get("case")))
            op = _str(sender.get("op")) if sender else "send"
            chain = ([sender] if sender else []) + [record] + repeats
            self.transcript_candidate("no-reply", "chat:%s" % op, "no reply after %s, and none after a clean-state repeat (%s)" % (op, _clip(ctx.get("case") or "-", 30)), chain,
                                      title="the bot does not answer %s, also from a clean state" % op, expected="every message to the bot gets a reply or an acknowledgement",
                                      actual="no reply, twice (the second from a clean state)", steps=["send the step", "wait for the reply", "repeat from a clean state"], excerpt="no reply: %d repeat(s)" % len(repeats))

    # ---- callback_data IDOR
    def idor(self, case: Case) -> None:
        probes = [r for r in case.steps("probe", ("press_button",)) if _dict(r["ctx"]).get("owner") in ("a", "b") and _dict(r["ctx"]).get("owner") != r.get("role")]
        if not probes:
            return
        # a control counts for the account that pressed it, on its own object: a control of account A says nothing about account B (nor does one that names another owner)
        controls: Dict[Any, List[Dict[str, Any]]] = {}
        for c in case.steps("control", ("press_button",)):
            if not _failed(c) and case.reply_of(c) and _dict(c["ctx"]).get("owner") in (None, c.get("role")):
                controls.setdefault(c.get("role"), []).append(c)
        control_text = {role: " ".join(t for c in rows for t in case.reply_of(c)) for role, rows in controls.items()}
        rechecks = case.steps("recheck", WAIT_OPS)
        changed_after: List[bool] = []                                       # for each recheck, whether it or any later one shows the object changed (a suffix OR, so a probe is judged in O(log n))
        flags = []
        for later in rechecks:
            before = _str(_dict(later["ctx"]).get("before_sha"))
            bot_messages = [m for m in _list(_dict(later.get("result")).get("messages")) if isinstance(m, dict) and m.get("from_bot") is not False and isinstance(m.get("sha"), str)]
            flags.append(bool(before and bot_messages and bot_messages[0]["sha"] != before and bot_messages[-1]["sha"] != before))
        running = False
        for flag in reversed(flags):
            running = running or flag
            changed_after.append(running)
        changed_after.reverse()
        numbers = [r["n"] for r in rechecks]
        for probe in probes:
            ctx = probe["ctx"]
            mine = controls.get(probe.get("role"))
            if not mine:
                self.failed("user/transcript.jsonl", "callback case %s has no control that succeeded for account %s (that account on its own object)" % (_clip(case.name or "-", 40), _clip(probe.get("role"), 4)),
                            "without a control that works for the account that probes, a refusal or a silence proves nothing: no finding and not clean")
                continue
            marker = _str(ctx.get("marker"))
            replies = case.reply_of(probe)
            revealed = bool(marker) and any(marker in t for t in replies) and marker not in control_text[probe.get("role")]
            at = bisect.bisect_right(numbers, probe["n"])
            changed = at < len(changed_after) and changed_after[at]
            if not (revealed or changed):
                continue
            how = "reveals the other account's object" if revealed else "changes the other account's object"
            sig = "forged callback %s (%s)" % (how, _clip(case.name or "-", 30))
            self.transcript_candidate("callback-idor", "callback:%s" % _clip(case.name or "-", 30), sig, mine[:1] + [probe] + rechecks[:1],
                                      title="a forged callback_data from account %s %s" % (probe.get("role"), how), expected="a button press on an object that belongs to another user is refused",
                                      actual="the bot answered the forged callback and it %s (control: the same account on its own object works)" % how,
                                      steps=["account %s creates an object and its button data is read" % ctx.get("owner"), "account %s presses its own object (the control works)" % probe.get("role"),
                                             "account %s presses the other's data through the raw callback request" % probe.get("role")], excerpt=" | ".join(replies[:2]))

    # ---- canaries
    def injection(self, case: Case) -> None:
        probes = [r for r in case.steps("probe") if isinstance(_dict(r["ctx"]).get("canary"), dict)]
        if not probes:
            return
        controls = [r for r in case.steps("control") if not _failed(r)]
        control_text = " ".join(t for c in controls for t in case.reply_of(c))
        control_answered = bool(controls) and bool(case.reply_of(controls[0]))
        for probe in probes:
            canary = _dict(probe["ctx"].get("canary"))
            expect = _str(canary.get("expect"))
            cid = _clip(canary.get("id") or "-", 20)
            if not controls:
                self.failed("user/transcript.jsonl", "canary %s of case %s has no control" % (cid, _clip(case.name or "-", 30)), "a canary is judged only against a plain control of the same case: not a finding and not clean")
                continue
            replies = case.reply_of(probe)
            evaluated = _str(canary.get("evaluated"))
            what: Optional[str] = None
            severity = "medium"
            if expect == "eval" and evaluated and any(evaluated in t for t in replies) and evaluated not in control_text:
                what, severity = "evaluated the canary", "high"
            elif expect == "error" and any(ERROR_TEXT.search(t) for t in replies) and not ERROR_TEXT.search(control_text) and control_answered:
                what = "answered with a database or template error that the control did not get"
            elif expect == "silent":
                wait = case.waited(probe)
                again = case.repeats(probe)
                if wait is not None and _timed_out(wait) and not replies and control_answered and again and all(_timed_out(r) and not reply_texts(r) for r in again):
                    what = "went silent on the markup canary after answering the control (twice)"
                elif wait is not None and _timed_out(wait) and not replies and control_answered:
                    self.note("canary %s of case %s got no reply and was not repeated from a clean state: not a candidate" % (cid, _clip(case.name or "-", 30)))
            if what is None:
                continue
            sig = "canary %s %s in %s" % (cid, expect, _clip(canary.get("kind") or "text", 20))
            self.transcript_candidate("injection-canary", "canary:%s" % _clip(canary.get("kind") or "text", 20), sig, controls[:1] + [probe] + case.repeats(probe)[:1],
                                      title="the bot %s (%s)" % (what, cid), severity=severity, expected="the bot treats the canary as plain text, like the control",
                                      actual="the bot %s; the control of the same case did not" % what, steps=["send a plain control, then the canary %s through the same field" % cid, "compare the replies"],
                                      excerpt=" | ".join(replies[:2]) or "no reply")

    # ---- /start parameters
    def start_params(self, case: Case) -> None:
        earlier: Dict[Any, List[Dict[str, Any]]] = {}                       # the steps of each start-parameter kind that went before, in order
        spent_texts: List[str] = []                                          # what the replies to the first, controlling use of a spent token said
        for record in case.records:
            ctx = record["ctx"]
            kind = ctx.get("start_param_kind")
            if record.get("op") != "open_dialog" or kind is None:
                continue
            earlier.setdefault(kind, []).append(record)
            if ctx.get("step") == "control":
                if kind == "spent-token":
                    spent_texts += case.reply_of(record)
                continue
            replies = case.reply_of(record)
            marker = _str(ctx.get("marker"))
            found: Optional[Tuple[str, str]] = None
            if kind == "foreign-id" and marker and any(marker in t for t in replies):
                found = ("the reply to another user's id holds that user's data", "high")
            elif kind == "spent-token" and marker:
                if any(marker in t for t in spent_texts) and any(marker in t for t in replies):
                    found = ("a spent one-time token is accepted a second time", "medium")
            if found is None:
                for text in replies:
                    label = trace_label(text)
                    if label:
                        found = ("a /start value (%s) makes the handler answer with %s" % (_clip(kind, 20), label), "medium")
                        break
            if found is None:
                continue
            what, severity = found
            self.transcript_candidate("start-param-abuse", "start:%s" % _clip(kind, 20), "start parameter %s: %s" % (_clip(kind, 20), what.split(" (")[0][:60]),
                                      earlier[kind][-3:] or [record],
                                      title="/start with a %s value: %s" % (_clip(kind, 20), what), severity=severity, expected="a /start value is checked against its owner and spent once, and never crashes the handler",
                                      actual=what, steps=["as the account send /start with the %s value as plain text" % _clip(kind, 20), "read the reply"], excerpt=" | ".join(replies[:2]))

    # ---- seams
    def seams(self) -> None:
        for folder in self.entries("seams"):
            if not re.fullmatch(r"\d{1,9}", folder.name):
                continue
            document = self.read(folder / "result.json", SCHEMAS["seams"])
            if not isinstance(document, dict):
                continue
            self.sources["seams"] = self.sources.get("seams", 0) + 1
            problems = seams_problems(document)
            if document.get("complete") is not True or problems:
                self.failed("seams/%s/result.json" % folder.name, "the seam run is incomplete (%s: %s)" % (_clip(document.get("status") or "unknown", 20), _clip("; ".join(problems) or document.get("why") or "no reason given", 160)),
                            "run tg_cmd.py seams again: an incomplete run, and a result that does not say what it holds, is never a pass")
            values = _dict(document.get("values"))
            heuristic_run = values.get("delivery_marker") is None
            for name, row in sorted(_dict(document.get("files")).items()):
                row = _dict(row)
                case = _clip(row.get("case") or "-", 40)
                for test_id, test in sorted(_dict(row.get("tests")).items()):
                    test = _dict(test)
                    outcome = _str(test.get("outcome"))
                    oracle = _str(test.get("oracle"))
                    if outcome == "error" or test.get("contract") is True:
                        self.note("the module could not take the %s test of %s: a contract problem of the project's module, not a finding" % (_clip(test_id, 40), case))
                        continue
                    if outcome in ("skip", "missing"):
                        self.failed("seams/%s/result.json" % folder.name, "the %s test is %s" % (_clip(test_id, 40), outcome), "a test that did not run is not a pass")
                        continue
                    if outcome != "fail":
                        continue
                    if row.get("class") == "reference":
                        self.note("the %s test of %s failed: the pinned framework changed, refresh references/frameworks.md; it is not a finding about the project" % (_clip(test_id, 40), case))
                        continue
                    if oracle != "tg-seam-failure" and not oracle.startswith(findings.DYNAMIC_ORACLE_PREFIXES):
                        continue
                    heuristic = heuristic_run and test_id in STAR_DELIVERY
                    message = _str(test.get("message"))
                    sig = "%s %s" % (_clip(test_id, 50), importkit.signature(message))
                    self.add(oracle, "seam:%s" % _clip(test_id, 60), sig, title="%s failed%s" % (_clip(test_id, 60), " (heuristic: no delivery_marker, any send counts as a delivery)" if heuristic else ""),
                             expected="the bot passes the generated %s test (%s)" % (case, _clip(test_id, 50)), actual=message or "the test failed",
                             steps=["run tg_cmd.py seams with the framework of the project", "read the %s test" % _clip(test_id, 50)], source={"kind": "seams", "result": int(folder.name), "file": _clip(name, 80), "test": _clip(test_id, 60), "heuristic": heuristic},
                             excerpt=message, severity="high" if oracle.startswith("stars-") else "medium", confidence="low" if heuristic else "medium")

    # ---- HTTP cases
    def http(self) -> None:
        for folder in self.entries("http"):
            if not re.fullmatch(r"\d{1,9}", folder.name):
                continue
            document = self.read(folder / "result.json", SCHEMAS["http"])
            if not isinstance(document, dict):
                continue
            self.sources["http"] = self.sources.get("http", 0) + 1
            status = _clip(document.get("status") or "unknown", 20)
            if document.get("complete") is not True:
                self.failed("http/%s/result.json" % folder.name, "the %s case is %s (%s)" % (_clip(document.get("case") or "-", 30), status, _clip(document.get("why") or "no reason given", 120)),
                            "its findings below are real, the rest of the case is not known: run it again")
            for finding in _list(document.get("findings"))[:50]:
                finding = _dict(finding)
                oracle = _str(finding.get("oracle"))
                if oracle not in HTTP_ORACLES:
                    continue
                confidence = finding.get("confidence") if finding.get("confidence") in CONFIDENCES else "low"
                route = _clip(finding.get("route") or document.get("case") or "-", 120)
                self.add(oracle, route, _clip(finding.get("signature") or oracle, 150), title=_clip(finding.get("title") or oracle, 120), expected=_clip(finding.get("expected"), 200), actual=_clip(finding.get("actual"), 300),
                         steps=["run tg_http.py run --case %s" % _clip(document.get("case") or "-", 30), "read the control first, then the variants"], severity=HTTP_ORACLES[oracle], confidence=confidence,
                         source={"kind": "http", "result": int(folder.name), "case": _clip(document.get("case") or "-", 30), "incomplete": document.get("complete") is not True},
                         evidence={"control": _dict(document.get("control")), "variants": [v for v in _list(document.get("variants")) if isinstance(v, dict)][:20], "finding": finding}, excerpt=_clip(finding.get("actual"), 300), kind="security")

    # ---- static rules
    def rules(self) -> None:
        for folder in self.entries("rules"):
            if not re.fullmatch(r"\d{1,9}", folder.name):
                continue
            document = self.read(folder / "result.json", SCHEMAS["rules"])
            if not isinstance(document, dict):
                continue
            self.sources["rules"] = self.sources.get("rules", 0) + 1
            if document.get("complete") is not True:
                self.failed("rules/%s/result.json" % folder.name, "the rule scan is incomplete (%s)" % _clip("; ".join(_str(p) for p in _list(document.get("problems"))[:3]) or "capped or failed", 120), "run tg_rules.py scan again")
            for finding in _list(document.get("findings"))[:LIMITS["folder"]]:
                finding = _dict(finding)
                oracle = _str(finding.get("oracle"))
                line = _int(finding.get("line"))
                file = _clip(finding.get("file"), 200)
                if oracle not in findings.STATIC_ORACLES or not oracle.startswith("tg-rule-") or line is None or line < 1 or not file:
                    continue
                confidence = finding.get("confidence") if finding.get("confidence") in CONFIDENCES else "low"
                rule = _clip(finding.get("rule"), 4)
                self.add(oracle, "%s:%d" % (file, line), "%s %s" % (_clip(finding.get("rule_id") or rule, 40), file), title=_clip(finding.get("message") or oracle, 120), expected="the rule's own check passes",
                         actual="a heuristic match of rule %s at %s:%d; ast-grep follows no data flow, so verify" % (rule, file, line), steps=["open %s at line %d" % (file, line), "decide whether the rule's concern is real"],
                         severity=RULE_SEVERITY.get(rule, "low"), confidence=confidence, kind="security", source={"kind": "rules", "result": int(folder.name), "rule": rule},
                         fields={"rule_id": _clip(finding.get("rule_id"), 60), "location": {"file": file, "line": line}}, excerpt="rule %s at %s:%d" % (rule, file, line))

    # ---- Mini Apps
    def miniapp(self) -> None:
        for path in [p for p in self.entries("miniapp") if p.name.endswith(".json")]:
            document = self.read(path, SCHEMAS["miniapp"])
            if not isinstance(document, dict):
                continue
            self.sources["miniapp"] = self.sources.get("miniapp", 0) + 1
            if document.get("complete") is not True:
                self.failed("miniapp/%s" % path.name, "the Mini App flow %s is %s" % (_clip(document.get("flow") or "-", 30), _clip(document.get("status") or "unknown", 20)),
                            "run the flow again: an incomplete run is never a pass")
            for item in _list(document.get("manual"))[:50]:
                item = _dict(item)
                self.note("manual item %s: %s" % (_clip(item.get("oracle") or "-", 40), _clip(item.get("title") or "", 120)))
            for finding in _list(document.get("findings"))[:20]:
                finding = _dict(finding)
                if _str(finding.get("oracle")) != "initdata-in-url":
                    continue
                fields = {k: finding[k] for k in ("title", "kind", "severity", "oracle", "route", "signature", "expected", "actual", "steps", "oracle_level", "confidence") if k in finding}
                if not isinstance(fields.get("route"), str) or not isinstance(fields.get("signature"), str) or not isinstance(fields.get("title"), str):
                    continue
                oracle_level = fields.get("oracle_level") if fields.get("oracle_level") in (1, 2, 3) else 1
                severity = fields.get("severity") if fields.get("severity") in findings.SEVERITIES else "medium"
                self.add("initdata-in-url", _clip(fields["route"], 150), _clip(fields["signature"], 200), title=fields["title"], expected=_clip(fields.get("expected"), 200), actual=_clip(fields.get("actual"), 300),
                         steps=[s for s in _list(fields.get("steps")) if isinstance(s, str)][:6], severity=severity, level=oracle_level, confidence="low", kind="security",
                         source={"kind": "miniapp", "file": _clip(path.name, 80), "flow": _clip(document.get("flow") or "-", 30)}, evidence={"result": document}, excerpt=_clip(fields.get("actual"), 300))

    # ---- the relay's record of the bot's own calls
    def recorded(self) -> None:
        path = self.folder / tg_relay.RECORDED_NAME
        try:
            if not importkit.present(path):
                return
        except _Skip as exc:
            self.skipped += 1
            self.failed(tg_relay.RECORDED_NAME, "the relay's record log could not be checked (%s)" % _clip(exc, 60), "what the bot sent is missing from the result: incomplete, not clean")
            return
        state = tg_relay.read_log_state(path)
        self.sources["recorded"] = state.get("records", 0) if isinstance(state.get("records"), int) else 0
        if state.get("state") != "complete":
            self.failed(tg_relay.RECORDED_NAME, "the relay's record log is %s%s" % (_clip(state.get("state") or "unknown", 20), " (%s)" % _clip(state["why"], 60) if state.get("why") else ""),
                        "take the relay down so that it closes the log: what is below is what was seen, not everything")
        try:
            data = importkit.read_plain(path, tg_relay.LOG_STATE_BYTES, base=self.folder, truncate=True)
        except (_Skip, OSError):
            self.skipped += 1
            return
        self.files += 1
        scope = secrets_scrub.root_of(self.run_dir)
        worst: Dict[str, Tuple[int, str]] = {}
        for line in data.split(b"\n")[:LIMITS["recorded_lines"]]:
            if not line.startswith(b"{") or len(line) > LIMITS["line"]:
                continue
            try:
                record = loads_bounded(line.decode("utf-8", "replace"), 12)
            except (ValueError, RecursionError):
                self.skipped += 1
                continue
            if not isinstance(record, dict) or not isinstance(record.get("method"), str) or not isinstance(record.get("body"), str):
                continue
            method = record["method"]
            if re.fullmatch(r"[A-Za-z]{1,64}", method) is None:
                continue
            for size in callback_sizes(record["body"]):          # a number read from the line BEFORE it is masked: a masked value would change a length
                if size > CALLBACK_LIMIT and size > worst.get(method, (0, ""))[0]:
                    worst[method] = (size, importkit.clip(_dict(importkit.mask_parsed({"x": record["body"]}, scope)).get("x"), 160))
        for method, (size, excerpt) in sorted(worst.items()):
            bucket = "over 64 bytes" if size <= 128 else "over 128 bytes"
            self.add("callback-data-over-64", "bot:%s" % method, "%s builds callback_data %s" % (method, bucket), title="%s sends a button whose callback_data is %d bytes (the limit is %d)" % (method, size, CALLBACK_LIMIT),
                     expected="every callback_data is 1 to 64 bytes: Telegram refuses the whole message otherwise (BUTTON_DATA_INVALID)", actual="the longest callback_data of %s is %d bytes" % (method, size),
                     steps=["run the bot with the relay in record mode", "drive the flow that shows the button", "read the recorded call"],
                     source={"kind": "relay", "method": method, "bytes": size, "log": state.get("state")}, evidence={"calls": [{"method": method, "bytes": size}]}, excerpt=excerpt)


OUTCOMES = ("pass", "fail", "skip", "error", "missing")


def seams_problems(document: Mapping[str, Any]) -> List[str]:
    """Why a `deep-qa/tg-seams@1` document cannot be believed as a complete run, even when it says `complete: true`: its `status` is not `ok`, it holds no file or no test, a test's outcome is not one of
    `OUTCOMES` (an unknown or missing outcome is never a pass), or its `summary` is not the tally of the outcomes it holds (`tg_cmd.py` writes both from one pass; a file that was edited or forged does
    not match itself). An empty list is a document that is consistent."""
    problems: List[str] = []
    if document.get("status") != "ok":
        problems.append("its status is %s, not ok" % _clip(document.get("status") or "missing", 20))
    files = _dict(document.get("files"))
    tally = {key: 0 for key in OUTCOMES}
    tests = 0
    bad = 0
    for row in files.values():
        for test in _dict(_dict(row).get("tests")).values():
            tests += 1
            outcome = _dict(test).get("outcome")
            if isinstance(outcome, str) and outcome in tally:
                tally[outcome] += 1
            else:
                bad += 1
    if not files or tests == 0:
        problems.append("it holds no test")
    if bad:
        problems.append("%d test%s with an outcome that is none of pass, fail, skip, error or missing" % (bad, "" if bad == 1 else "s"))
    summary = _dict(document.get("summary"))
    if {key: summary.get(key) for key in OUTCOMES} != tally:
        problems.append("its summary is not the tally of its tests")
    return problems


def callback_sizes(body: str) -> List[int]:
    """The byte length of every `callback_data` among the buttons of one recorded call: the body is JSON or a form with `reply_markup` as a JSON string. Anything that is neither has none."""
    markups: List[Any] = []
    try:
        document = json.loads(body)
        markups.append(document.get("reply_markup") if isinstance(document, dict) else None)
    except (ValueError, RecursionError):
        try:
            markups += parse_qs(body, max_num_fields=50).get("reply_markup", [])
        except ValueError:
            return []
    sizes: List[int] = []
    for markup in markups[:4]:
        if isinstance(markup, str):
            try:
                markup = json.loads(markup)
            except (ValueError, RecursionError):
                continue
        for row in (_list(_dict(markup).get("inline_keyboard")))[:100]:
            for button in _list(row)[:100]:
                data = _dict(button).get("callback_data")
                if isinstance(data, str):
                    sizes.append(len(data.encode("utf-8", "replace")))
    return sizes


def candidates(folder: Path, *, run_dir: Path) -> dict:
    """The candidates of one Telegram surface folder (`runs/<run>/telegram`): see the module text for what is read. Nothing but a finding's evidence file is written, below `evidence/telegram/` of the run."""
    run_dir, folder = Path(run_dir), Path(folder)
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        collector = _Collector(run_dir, folder)
        collector.transcript()
        collector.seams()
        collector.http()
        collector.rules()
        collector.miniapp()
        collector.recorded()
        built = sorted(collector.built.values(), key=lambda c: (findings.SEVERITIES.index(c["severity"]), c["oracle"], c["signature"]))
        return {"candidates": built, "skipped": collector.skipped, "files": collector.files, "over_limit": collector.over, "other": collector.other, "failed_runs": collector.failed_runs,
                "complete": not collector.failed_runs and not collector.skipped and not collector.over, "sources": dict(collector.sources)}


# ---------------------------------------------------------------- command line

def _need_folder(run_dir: Path, raw: str) -> Path:
    """The folder `--dir` names: the run's own `telegram/` folder (links followed)."""
    base = os.path.realpath(str(run_dir / SURFACE))
    target = os.path.realpath(os.path.abspath(raw))
    if target != base or not os.path.isdir(target):
        raise ValueError("--dir is the run's own folder of the Telegram layers: runs/<run>/telegram")
    return Path(target)


def cmd_candidates(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = paths.run_dir(root, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    folder = _need_folder(run_dir, args.dir)
    out = confine_out(run_dir, args.out or str(run_dir / "candidates" / "telegram-results.json"))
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
    return importkit.finish({"out": str(out), "candidates": len(kept), "already_listed": dropped, "kept_from_earlier": settled["kept_from_earlier"], "replaced": settled["replaced"], "other": len(result["other"]), "failed_runs": len(result["failed_runs"]), "complete": result["complete"],
                             "skipped": result["skipped"], "files": result["files"], "over_limit": result["over_limit"]}, hint="run the Telegram layers (tg_cmd.py, tg_http.py, tg_user.py, tg_miniapp.py) first")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_results.py", allow_abbrev=False, description="What the Telegram layers left behind, as TG- finding candidates.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn runs/<run>/telegram into candidates", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--dir", required=True, metavar="DIR", help="the run's Telegram folder (runs/<run>/telegram)")
    p.add_argument("--out", metavar="FILE", help="default: candidates/telegram-results.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.add_argument("--replace", action="store_true", help="write only the fresh candidates over the file (the default merges them with the candidates it already holds, by id)")
    p.set_defaults(func=cmd_candidates)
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
