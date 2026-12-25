"""The finding format of deep-qa: validation, identity, dedup and the per-run `findings.jsonl`.

A finding is one JSON object per line in `<run>/findings.jsonl`. `normalize` is strict: it checks every
field, computes the identity (`fingerprint`, `id`, `dedup_key`) and refuses what could leak out of the run
(an evidence path outside `evidence/`, a URL that carries credentials). Free text is masked, not refused:
every credential value in `title`, `signature`, `route`, `expected`, `actual`, `rule_id`, each step, each
`env` value and the query of `location.uri` becomes `***` before the finding is checked or identified, so
nothing unmasked reaches `findings.jsonl`, the report, the SARIF or the JUnit. The shapes and names come from
the guard's `masking` module (the same text masker that writes wrapped command lines to the ledger); masking
is a fixed point. Exit codes: 0 ok, 2 bad input, 5 invalid finding or unreadable or unwritable state.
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
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import guard_argv, paths, read_bounded_json  # noqa: E402
from locking import locked  # noqa: E402
# the masker is shared with the guard (it lives in the guard's folder) and is never copied here
from masking import MASK, _mask_once, _stable, mask_text, redact_text  # noqa: E402,F401
import secrets_scrub  # noqa: E402

SCHEMA = "deep-qa/finding@1"
KINDS = ("bug", "security", "observation")
SEVERITIES = ("critical", "high", "medium", "low", "info")
CONFIDENCES = ("high", "medium", "low")
STATUSES = ("new", "known", "muted")
# Oracles that need no execution evidence: the static scanners, and (plan 5) the lint of an MCP server's descriptions and baseline (`rug-pull`: its evidence is
# the baseline diff file), the CLI flag and permission reads, and the Telegram rule reads of a project's own code. `code-review` is a weakness a reviewer read in
# the code with no scanner candidate behind it: it needs no evidence file but names the file it read (`location.file`).
STATIC_ORACLES = {"code-review", "sast", "sca", "secrets", "iac", "description-lint", "flag-drift", "excessive-permissions", "rug-pull", "tg-rule-webhook-secret",
                  "tg-rule-initdata", "tg-rule-auth-date", "tg-rule-parse-mode", "tg-rule-callback-owner", "tg-rule-callback-length", "tg-rule-token"}
# Oracles of plan 5 that are dynamic (a probe or a run produced them: they need evidence like any dynamic oracle); listed so that the names are one place.
DYNAMIC_ORACLES = ("tg-seam-failure", "initdata-in-url", "miniapp-foreign-origin-links")
DYNAMIC_ORACLE_PREFIXES = ("stars-",)
REQUIRED_TEXT = ("title", "surface", "kind", "severity", "confidence", "oracle", "route", "signature")
OPTIONAL_TEXT = ("expected", "actual", "rule_id")
FIELDS = frozenset(REQUIRED_TEXT + OPTIONAL_TEXT + (
    "oracle_level", "reproductions", "flow", "steps", "evidence", "env", "cwe", "location", "status"))
COMPUTED = ("schema", "fingerprint", "id", "dedup_key")
ENV_KEYS = ("commit", "browser", "device", "seed", "spec_revision", "protocol_era")
LOCATION_KEYS = ("uri", "method", "parameter", "file", "line")
URI_SCHEMES = ("http", "https", "ws", "wss")
MAX_TITLE = 200
MAX_INPUT_BYTES = 1024 * 1024
GUARD_TIMEOUT_S = 60
CANDIDATES_BYTES = 32 * 1024 * 1024
CANDIDATES_DEPTH = 64
CANDIDATE_PREFIXES = ("API", "SEC", "WEB", "DAST", "MOB", "MCP", "CLI", "TG")
CANDIDATE_ID_RE = re.compile(r"(?:%s)-[0-9a-f]{8}" % "|".join(CANDIDATE_PREFIXES), re.ASCII)

CWE_RE = re.compile(r"CWE-[1-9][0-9]{0,5}")
EVIDENCE_RE = re.compile(r"evidence/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")
CREDENTIAL_URL_RE = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z0-9+.-]+://[^/\s?#]*@")
DRIVE_RE = re.compile(r"[A-Za-z]:")


# ---------------------------------------------------------------- masking

def _masked(raw: Mapping) -> Dict[str, Any]:
    """A copy of `raw` with the free-text fields masked, by shape and by the value of every role and target secret of the
    project (`secrets_scrub`, inside `secrets_scrub.active`); values of the wrong type are left for validation."""
    scrub = secrets_scrub.scrub
    out: Dict[str, Any] = dict(raw)
    for key in ("title", "signature", "route", "expected", "actual", "rule_id"):
        if isinstance(out.get(key), str):
            out[key] = scrub(out[key])
    if isinstance(out.get("steps"), list):
        out["steps"] = [scrub(s) if isinstance(s, str) else s for s in out["steps"]]
    if isinstance(out.get("env"), dict):
        out["env"] = {k: scrub(v) if isinstance(v, str) else v for k, v in out["env"].items()}
    if isinstance(out.get("location"), dict) and isinstance(out["location"].get("uri"), str):
        out["location"] = dict(out["location"], uri=secrets_scrub.scrub_values(_stable(redact_text, out["location"]["uri"])))
    return out


class FindingError(ValueError):
    """A finding is invalid; `.problems` lists every reason."""

    def __init__(self, problems: List[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = list(problems)


# ---------------------------------------------------------------- validation

def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_control(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp") for c in text)


def _check_text(raw: Mapping, key: str, problems: List[str], required: bool) -> Optional[str]:
    if key not in raw:
        if required:
            problems.append("%s is required" % key)
        return None
    value = raw[key]
    if not isinstance(value, str) or (required and not value.strip()):
        problems.append("%s must be %s" % (key, "a non-empty string" if required else "a string"))
        return None
    return value


def _check_enum(value: Optional[str], key: str, allowed: Sequence[str], problems: List[str]) -> None:
    if value is not None and value not in allowed:
        problems.append("%s must be one of %s" % (key, ", ".join(allowed)))


def _uri_problem(uri: object) -> Optional[str]:
    if not isinstance(uri, str) or not uri:
        return "location.uri must be a non-empty string"
    if "\\" in uri or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri):
        return "location.uri must not contain spaces, control characters or backslashes"
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        return "location.uri is not a valid URL"
    if parts.scheme.lower() not in URI_SCHEMES or not parts.hostname:
        return "location.uri must be an absolute http, https, ws or wss URL"
    if "@" in parts.netloc:
        return "location.uri must not carry user info (a credential would be stored)"
    return None


def _file_problem(path: object) -> Optional[str]:
    if (not isinstance(path, str) or not path or path.startswith("/") or "\\" in path or DRIVE_RE.match(path)
            or _has_control(path) or any(seg in ("", ".", "..") for seg in path.split("/"))):
        return "location.file must be a relative path with / separators and no .. segment"
    return None


def _check_location(value: object, problems: List[str]) -> None:
    if not isinstance(value, dict):
        problems.append("location must be an object")
        return
    for key in value:
        if key not in LOCATION_KEYS:
            problems.append("location.%s is not a known field" % key)
    if "uri" in value:
        found = _uri_problem(value["uri"])
        if found:
            problems.append(found)
    if "file" in value:
        found = _file_problem(value["file"])
        if found:
            problems.append(found)
    for key in ("method", "parameter"):
        if key in value and (not isinstance(value[key], str) or not value[key]):
            problems.append("location.%s must be a non-empty string" % key)
    if "line" in value and (not _is_int(value["line"]) or value["line"] < 1):
        problems.append("location.line must be an integer of at least 1")


def _check_evidence(value: object, problems: List[str]) -> List[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        problems.append("evidence must be a list of strings")
        return []
    for item in value:
        if EVIDENCE_RE.fullmatch(item) is None or ".." in item.split("/") or len(item) > 255:
            problems.append("evidence path %r must be relative, inside evidence/, and use only letters, "
                            "digits, . _ - and /" % item[:80])
    return list(value)


def _check_reproductions(value: object, problems: List[str]) -> None:
    if not isinstance(value, dict) or sorted(value) != ["attempts", "passed"]:
        problems.append("reproductions must be an object with passed and attempts")
        return
    passed, attempts = value["passed"], value["attempts"]
    if not _is_int(passed) or not _is_int(attempts):
        problems.append("reproductions.passed and reproductions.attempts must be integers")
    elif attempts < 1 or passed < 0 or passed > attempts:
        problems.append("reproductions needs attempts >= 1 and 0 <= passed <= attempts")


def _check_env(value: object, problems: List[str]) -> None:
    if not isinstance(value, dict):
        problems.append("env must be an object")
        return
    for key, item in value.items():
        if key not in ENV_KEYS:
            problems.append("env.%s is not a known field" % key)
        elif not (isinstance(item, str) or _is_int(item)):
            problems.append("env.%s must be a string or an integer" % key)


def _normalise_uri(uri: str) -> str:
    """Scheme and host lower-cased, query pairs sorted, fragment dropped, path unchanged."""
    parts = urlsplit(uri)
    host = parts.hostname or ""
    netloc = ("[%s]" % host if ":" in host else host) + (":%d" % parts.port if parts.port is not None else "")
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, query, ""))


def _sha16(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _dedup_key(finding: Mapping) -> str:
    if finding["kind"] != "security":
        return finding["fingerprint"]
    location = finding.get("location") or {}
    if "uri" in location:
        where = _normalise_uri(location["uri"])
    elif "file" in location:
        where = location["file"] + (":%d" % location["line"] if "line" in location else "")
    else:
        where = finding["route"]
    what = finding.get("cwe") or finding.get("rule_id") or finding["oracle"]
    return _sha16("%s|%s|%s" % (what, where, location.get("parameter") or ""))


def normalize(raw: Mapping) -> dict:
    """The finding with its computed fields; FindingError lists every problem found."""
    if not isinstance(raw, Mapping):
        raise FindingError(["a finding must be an object"])
    raw = _masked(raw)
    problems: List[str] = []
    for key in raw:
        if key not in FIELDS and key not in COMPUTED:
            problems.append("%s is not a known field" % key)
    text = {key: _check_text(raw, key, problems, True) for key in REQUIRED_TEXT}
    for key in OPTIONAL_TEXT:
        _check_text(raw, key, problems, False)
    title = text["title"]
    if title is not None and (len(title) > MAX_TITLE or _has_control(title)):
        problems.append("title must be one line of at most %d characters" % MAX_TITLE)
    _check_enum(text["surface"], "surface", paths.SURFACES, problems)
    _check_enum(text["kind"], "kind", KINDS, problems)
    _check_enum(text["severity"], "severity", SEVERITIES, problems)
    _check_enum(text["confidence"], "confidence", CONFIDENCES, problems)
    if text["oracle"] is not None and paths.ID_RE.fullmatch(text["oracle"]) is None:
        problems.append("oracle must be a short id such as pageerror or http-5xx")
    if text["route"] is not None and CREDENTIAL_URL_RE.search(text["route"]):
        problems.append("route must not carry user info (a credential would be stored)")
    status = raw.get("status", "new")
    if status not in STATUSES:
        problems.append("status must be one of %s" % ", ".join(STATUSES))
    if "flow" in raw and (not isinstance(raw["flow"], str) or paths.FLOW_RE.fullmatch(raw["flow"]) is None):
        problems.append("flow must be a short id of letters, digits, . _ -")
    if "cwe" in raw and (not isinstance(raw["cwe"], str) or CWE_RE.fullmatch(raw["cwe"]) is None):
        problems.append("cwe must look like CWE-79")
    level = raw.get("oracle_level")
    if "oracle_level" not in raw:
        problems.append("oracle_level is required")
    elif not _is_int(level) or level not in (1, 2, 3):
        problems.append("oracle_level must be 1, 2 or 3")
    elif level == 3 and text["kind"] not in (None, "observation"):
        problems.append("a level 3 oracle may only report an observation")
    if "reproductions" not in raw:
        problems.append("reproductions is required")
    else:
        _check_reproductions(raw["reproductions"], problems)
    if "steps" in raw and (not isinstance(raw["steps"], list) or not all(isinstance(s, str) for s in raw["steps"])):
        problems.append("steps must be a list of strings")
    evidence = _check_evidence(raw["evidence"], problems) if "evidence" in raw else []
    if "env" in raw:
        _check_env(raw["env"], problems)
    if "location" in raw:
        _check_location(raw["location"], problems)
    if text["kind"] == "security" and text["oracle"] not in STATIC_ORACLES and not evidence:
        folder = "evidence/security/ or evidence/dast/" if text["surface"] == "security" else "evidence/%s/" % text["surface"]
        problems.append("no exploit, no report: a security finding from the oracle %s needs evidence, a file of the run's %s named in `evidence` "
                        "(only the static oracles of findings.STATIC_ORACLES, read from the code or a listing, need none)" % (text["oracle"], folder))
    if text["kind"] == "security" and text["oracle"] == "code-review":
        where = raw.get("location") if isinstance(raw.get("location"), dict) else {}
        if "file" not in where:
            problems.append("a code-review finding names the file it read: location.file is required")
    if problems:
        raise FindingError(problems)

    finding: Dict[str, Any] = {key: raw[key] for key in FIELDS if key in raw}
    finding["status"] = status
    finding["schema"] = SCHEMA
    finding["fingerprint"] = _sha16("%s|%s|%s|%s" % (finding["surface"], finding["route"], finding["oracle"],
                                                    finding["signature"]))
    finding["id"] = "DQ-" + finding["fingerprint"][:8]
    finding["dedup_key"] = _dedup_key(finding)
    mismatched = ["%s does not match the finding" % key for key in COMPUTED if key in raw and raw[key] != finding[key]]
    if mismatched:
        raise FindingError(mismatched)
    return finding


CANDIDATE_FIELDS = ("title", "surface", "kind", "severity", "oracle", "route", "signature", "expected", "actual",
                    "rule_id", "flow", "steps", "evidence", "env", "cwe", "location")


def from_candidate(candidate: Mapping, *, confidence: str, oracle_level: object, reproductions: int,
                   attempts: Optional[int] = None) -> dict:
    """The fields `normalize` accepts, taken from a candidate that an importer wrote (`api_results.py`,
    `static_import.py`): only `CANDIDATE_FIELDS` are kept, so `id`, `invocation`, `seed`, `role`, `source` and every
    other bookkeeping key are dropped, and `location` keeps its known keys only. `confidence` and `oracle_level` are
    the caller's verdict (a digit string such as "1" is read as the integer); `reproductions` is the number of
    replays that reproduced the bug. `attempts`, when given, is the number of replays that ran and is stored exactly
    (FindingError when it is not an integer, is below 1 or is below `reproductions`); when absent it is
    `reproductions` or the attempts the candidate recorded, whichever is larger (at least 1). Every free text is
    masked, so a candidate that somehow held a credential does not carry it into the finding. FindingError when
    `candidate` is not an object or `reproductions` is not a count."""
    if not isinstance(candidate, Mapping):
        raise FindingError(["a candidate must be an object"])
    if not _is_int(reproductions) or reproductions < 0:
        raise FindingError(["reproductions must be a count of at least 0"])
    raw: Dict[str, Any] = {key: candidate[key] for key in CANDIDATE_FIELDS if key in candidate}
    if isinstance(raw.get("location"), Mapping):
        raw["location"] = {key: value for key, value in raw["location"].items() if key in LOCATION_KEYS}
    if attempts is None:
        earlier = candidate.get("reproductions")
        recorded = earlier.get("attempts") if isinstance(earlier, Mapping) else None
        attempts = max(reproductions, recorded if _is_int(recorded) else 1, 1)
    elif not _is_int(attempts) or attempts < max(reproductions, 1):
        raise FindingError(["attempts must be a count of at least 1 and at least the reproductions"])
    level = int(oracle_level) if isinstance(oracle_level, str) and oracle_level.isascii() and oracle_level.isdigit() \
        else oracle_level
    raw.update(confidence=confidence, oracle_level=level,
               reproductions={"passed": reproductions, "attempts": attempts})
    return _masked(raw)


def rate(raw: Dict[str, Any], *, severity: Optional[str] = None, kind: Optional[str] = None, by: str = "the verifier") -> Dict[str, Any]:
    """`raw` (the fields of a finding taken from a candidate) with the verifier's own `severity` and `kind`, and a step that says so: "Rated by the verifier: severity high, was
    medium." `by` names who rated (the importer of triage decisions says "the triage decision": nobody ran a verifier). The importer's rating is a first reading of the tool's output (a policy finding of a scanner lands as high); the verifier who reproduced the finding knows what it is worth.
    FindingError for a value that is not one of `SEVERITIES` or `KINDS`. A value equal to the candidate's own is no change and adds nothing."""
    problems = []
    if severity is not None and severity not in SEVERITIES:
        problems.append("severity must be one of %s" % ", ".join(SEVERITIES))
    if kind is not None and kind not in KINDS:
        problems.append("kind must be one of %s" % ", ".join(KINDS))
    if problems:
        raise FindingError(problems)
    said: List[str] = []
    for name, value in (("severity", severity), ("kind", kind)):
        if value is not None and raw.get(name) != value:
            said.append("%s %s, was %s" % (name, value, raw.get(name)))
            raw[name] = value
    if said:
        raw["steps"] = list(raw.get("steps") or []) + ["Rated by %s: %s." % (by, "; ".join(said))]
    return raw


def is_confirmed(f: Mapping) -> bool:
    """A bug or security finding, not muted, reproduced once (static oracle) or twice (any other)."""
    if f.get("kind") not in ("bug", "security") or f.get("status") == "muted":
        return False
    passed = (f.get("reproductions") or {}).get("passed", 0)
    return passed >= (1 if f.get("oracle") in STATIC_ORACLES else 2)


# ---------------------------------------------------------------- storage

def _findings_path(run_dir: Path) -> Path:
    return Path(run_dir) / "findings.jsonl"


def _layout(run_dir: Path) -> Tuple[Path, str]:
    """The project root and run id of `<root>/.deep-qa/runs/<run id>`; ValueError for any other folder."""
    run_dir = Path(run_dir)
    try:
        root = run_dir.parents[2]
    except IndexError:
        raise ValueError("not a deep-qa run folder") from None
    if paths.RUN_ID_RE.fullmatch(run_dir.name) is None or run_dir.parent != paths.runs_dir(root):
        raise ValueError("not a deep-qa run folder")
    return root, run_dir.name


def _lines(data: bytes) -> List[bytes]:
    parts = data.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()
    return parts


def _parse_line(raw: bytes) -> dict:
    """The normalized finding on one stored line; ValueError names the first reason it is not one."""
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("not valid JSON") from None
    try:
        return normalize(obj)
    except FindingError as exc:
        raise ValueError(exc.problems[0]) from None


def load(run_dir: Path) -> List[dict]:
    """Every stored finding of a run, validated; ValueError names the first bad line (`line N: ...`)."""
    path = _findings_path(run_dir)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    found = []
    with secrets_scrub.active(secrets_scrub.root_of(Path(run_dir))):
        for number, raw in enumerate(_lines(data), 1):
            try:
                found.append(_parse_line(raw))
            except ValueError as exc:
                raise ValueError("line %d: %s" % (number, exc)) from None
    return found


def _stored(data: bytes, fingerprint: str) -> Optional[dict]:
    for raw in _lines(data):
        try:
            finding = _parse_line(raw)
        except ValueError:
            continue
        if finding["fingerprint"] == fingerprint:
            return finding
    return None


def _guard_append(root: Path, run_id: str, event: str, surface: str, detail: Mapping) -> None:
    argv = guard_argv("--root", str(root), "ledger", "append", "--run", run_id, "--event", event,
                      "--surface", surface, "--detail", json.dumps(detail))
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=GUARD_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("guard did not run: %s" % type(exc).__name__) from None
    if result.returncode != 0:
        raise RuntimeError("guard refused %s (exit %d): %s" % (event, result.returncode, result.stderr.strip()))


def _guard_added(root: Path, run_id: str, finding: Mapping) -> None:
    _guard_append(root, run_id, "finding.added", finding["surface"],
                  {"id": finding["id"], "kind": finding["kind"], "severity": finding["severity"]})


def add(run_dir: Path, raw: Mapping) -> Tuple[dict, bool]:
    """Store a finding unless its fingerprint is already there; returns `(finding, created)`."""
    root, run_id = _layout(run_dir)
    with secrets_scrub.active(root):
        finding = normalize(raw)
    path = _findings_path(run_dir)
    with locked(path):
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            data = b""
        known = _stored(data, finding["fingerprint"])
        if known is not None:
            return known, False
        line = json.dumps(finding, sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n"
        if data and not data.endswith(b"\n"):
            line = b"\n" + line
        with open(str(path), "ab") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        _guard_added(root, run_id, finding)
    return finding, True


class Refused(ValueError):
    """A request that is wrong as asked (an unknown id, a bad option, a file that may not be cited): the command answers exit 2 and writes nothing."""


FINDING_ID_RE = re.compile(r"DQ-[0-9a-f]{8}", re.ASCII)
MAX_REASON = 500
EVIDENCE_COPY_BYTES = 1024 * 1024
EVIDENCE_SLOW_BYTES = 256 * 1024         # masking a log larger than this takes noticeable time (about half a minute for a repetitive 1 MiB one): `evidence` says so on stderr first
EVIDENCE_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
EVIDENCE_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def evidence_is_file(run_dir: Path, rel: str) -> bool:
    """Whether the evidence path `rel` (relative to the run folder) names a plain file: every folder on the way and the file itself are looked at with `lstat`, and a link anywhere
    (or a folder, or a missing name) is not a file."""
    here = Path(run_dir)
    parts = rel.split("/")
    for index, part in enumerate(parts):
        here = here / part
        try:
            mode = os.lstat(str(here)).st_mode
        except (OSError, ValueError):
            return False
        if stat.S_ISLNK(mode):
            return False
        if index < len(parts) - 1 and not stat.S_ISDIR(mode):
            return False
        if index == len(parts) - 1:
            return stat.S_ISREG(mode)
    return False


def missing_evidence(run_dir: Path, found: Sequence[Mapping]) -> List[str]:
    """`"DQ-x: evidence/a.log"` for every evidence path of `found` that does not name a plain file under the run folder."""
    return ["%s: %s" % (f["id"], rel) for f in found for rel in f.get("evidence", []) if not evidence_is_file(run_dir, rel)]


def _write_replacing(path: Path, data: bytes) -> None:
    """`data` written to a temporary file next to `path` and renamed over it (mode kept)."""
    mode = stat.S_IMODE(os.stat(str(path)).st_mode) if os.path.exists(str(path)) else 0o600
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _check_reason(reason: object) -> str:
    if not isinstance(reason, str) or not reason.strip() or len(reason) > MAX_REASON or _has_control(reason):
        raise Refused("--reason is required: one line of 1 to %d characters, no control characters" % MAX_REASON)
    return reason.strip()


def _update_step(reason: str, said: Sequence[str]) -> str:
    return "Updated: %s (%s)." % (reason, "; ".join(said)) if said else "Updated: %s." % reason


def update(run_dir: Path, finding_id: str, *, reason: str, status: Optional[str] = None, severity: Optional[str] = None,
           kind: Optional[str] = None, evidence: Sequence[str] = (), steps: Sequence[str] = (),
           reproductions: Optional[Tuple[int, int]] = None, duplicate_of: Optional[str] = None) -> List[Tuple[dict, List[str]]]:
    """Change a stored finding in place; returns `(finding, changes)` for every finding that was rewritten (the named one, and the target of `duplicate_of`).

    `status`, `severity`, `kind`, `evidence` (paths added to the finding's list), `steps` (added before the closing one), `reproductions` (`(passed, attempts)`, replacing the pair) are
    the changes; at least one is needed, or `duplicate_of`. The last step is always `Updated: <reason> (<what changed>).`. With `duplicate_of` the named finding is muted with the step
    `Duplicate of <target>.` and the target gets `Also found as <id> (<surface>, <oracle>).`; `evidence` then goes to the target. The finding goes through `normalize` again (identity is
    kept, `dedup_key` is recomputed); the stored line is replaced under the lock by a temporary file and `os.replace`, every other line stays as it is, a line that does not parse too.
    Refused (`Refused`, nothing written): an unknown id, a missing change, a bad value, an evidence path that is not a plain file under the run's `evidence/`, a `duplicate_of` that is unknown, is the
    finding itself, is muted, or comes with `status`. FindingError (nothing written) when the changed finding is no longer valid. RuntimeError after the write when the guard fails."""
    root, run_id = _layout(run_dir)
    run_dir = Path(run_dir)
    reason = _check_reason(reason)
    for label, value in (("--id", finding_id), ("--duplicate-of", duplicate_of)):
        if value is not None and FINDING_ID_RE.fullmatch(value) is None:
            raise Refused("%s must look like DQ-0a1b2c3d" % label)
    for label, value, allowed in (("--status", status, STATUSES), ("--severity", severity, SEVERITIES), ("--kind", kind, KINDS)):
        if value is not None and value not in allowed:
            raise Refused("%s must be one of %s" % (label, ", ".join(allowed)))
    if reproductions is not None and not (_is_int(reproductions[0]) and _is_int(reproductions[1])
                                          and reproductions[1] >= 1 and 0 <= reproductions[0] <= reproductions[1]):
        raise Refused("--reproductions and --attempts need attempts >= 1 and 0 <= reproductions <= attempts")
    if not (status or severity or kind or evidence or steps or reproductions or duplicate_of):
        raise Refused("nothing to change: give --status, --severity, --kind, --evidence, --step, --reproductions with --attempts, or --duplicate-of")
    if duplicate_of is not None:
        if status is not None:
            raise Refused("--duplicate-of mutes the finding itself: do not give --status as well")
        if duplicate_of == finding_id:
            raise Refused("--duplicate-of names the finding itself")
        status = "muted"
    for rel in evidence:
        if not isinstance(rel, str) or EVIDENCE_RE.fullmatch(rel) is None or ".." in rel.split("/") or len(rel) > 255:
            raise Refused("--evidence %r must be a path inside the run's evidence/ folder" % str(rel)[:80])
    steps = list(steps)
    for text in steps:
        if not isinstance(text, str) or not text.strip() or _has_control(text):
            raise Refused("--step must be one line of text")

    path = _findings_path(run_dir)
    with locked(path):
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            data = b""
        lines = _lines(data)
        held: Dict[str, int] = {}
        stored: Dict[int, dict] = {}
        with secrets_scrub.active(root):
            for index, raw in enumerate(lines):
                try:
                    found = _parse_line(raw)
                except ValueError:
                    continue
                stored[index] = found
                held.setdefault(found["id"], index)
        for wanted in (finding_id, duplicate_of):
            if wanted is not None and wanted not in held:
                raise Refused("no finding %s" % wanted)
        for rel in evidence:
            if not evidence_is_file(run_dir, rel):
                raise Refused("--evidence %s is not a plain file under the run (no link, a file that exists)" % rel)
        subject = stored[held[finding_id]]
        target = stored[held[duplicate_of]] if duplicate_of is not None else None
        if target is not None and target["status"] == "muted":
            raise Refused("%s is muted itself: name the finding that stays" % duplicate_of)

        # what the finding already holds is not a change: a value equal to the stored one, an evidence path already listed, the same reproductions are dropped, and a request with nothing left is
        # refused, so a repeated call never adds an "Updated" step or a ledger note for nothing
        if duplicate_of is None and status == subject["status"]:
            status = None
        severity = None if severity == subject["severity"] else severity
        kind = None if kind == subject["kind"] else kind
        listed = (target if target is not None else subject).get("evidence", [])
        evidence = [e for n, e in enumerate(evidence) if e not in listed and e not in evidence[:n]]
        if reproductions is not None and reproductions == (subject["reproductions"]["passed"], subject["reproductions"]["attempts"]):
            reproductions = None
        repeated = duplicate_of is not None and subject["status"] == "muted" and "Duplicate of %s." % duplicate_of in subject.get("steps", [])
        if not (status and duplicate_of is None or severity or kind or evidence or steps or reproductions or (duplicate_of is not None and not repeated)):
            raise Refused("nothing to change: the finding already holds every value that was given (status, severity, kind, evidence, reproductions, duplicate-of)")

        edits: List[Tuple[int, dict, List[str]]] = []
        with secrets_scrub.active(root):
            subject_raw, said, changed = {k: v for k, v in subject.items() if k != "dedup_key"}, [], []              # the dedup key depends on the kind: normalize computes it again
            if status is not None:
                subject_raw["status"] = status
                said.append("status %s" % status)
                changed.append("status")
            for name, value in (("severity", severity), ("kind", kind)):
                if value is not None:
                    said.append("%s %s, was %s" % (name, value, subject[name]))
                    subject_raw[name] = value
                    changed.append(name)
            new_steps = list(subject.get("steps", []))
            if duplicate_of is not None:
                new_steps.append("Duplicate of %s." % duplicate_of)
            if evidence and target is None:
                subject_raw["evidence"] = list(subject.get("evidence", [])) + [e for e in evidence if e not in subject.get("evidence", [])]
                said.append("evidence +%d" % len(evidence))
                changed.append("evidence")
            if reproductions is not None:
                was = subject["reproductions"]
                subject_raw["reproductions"] = {"passed": reproductions[0], "attempts": reproductions[1]}
                said.append("reproductions %d of %d, was %d of %d" % (reproductions[0], reproductions[1], was["passed"], was["attempts"]))
                changed.append("reproductions")
            if steps:
                changed.append("steps")
            subject_raw["steps"] = new_steps + steps + [_update_step(reason, said)]
            edits.append((held[finding_id], normalize(subject_raw), changed))
            if target is not None:
                target_raw, changed = {k: v for k, v in target.items() if k != "dedup_key"}, ["steps"]
                target_raw["steps"] = list(target.get("steps", [])) + ["Also found as %s (%s, %s)." % (subject["id"], subject["surface"], subject["oracle"])]
                if evidence:
                    target_raw["evidence"] = list(target.get("evidence", [])) + [e for e in evidence if e not in target.get("evidence", [])]
                    changed.append("evidence")
                edits.append((held[duplicate_of], normalize(target_raw), changed))

        for index, found, _ in edits:
            lines[index] = json.dumps(found, sort_keys=True, separators=(",", ":")).encode("utf-8")
        _write_replacing(path, b"\n".join(lines) + b"\n")
        for _, found, changed in edits:
            _guard_append(root, run_id, "note", found["surface"], {"event": "finding.updated", "id": found["id"], "changes": changed})
    return [(found, changed) for _, found, changed in edits]


def copy_evidence(run_dir: Path, source: str, surface: str, name: Optional[str] = None) -> Dict[str, Any]:
    """Copy a text file of the run (a Hurl log, a test log, a scanner's output) into `evidence/<surface>/<name>` so that a finding can cite it; returns `{"evidence": path, "bytes": N,
    "masked": bool}`.

    `source` is relative to the run folder: a plain file with no link on the way, at most 1 MiB, valid UTF-8 text. The text is cleaned and masked as the importers mask a string
    (`importkit.mask_string`) and written atomically; `name` defaults to the source's base name with every other character than letters, digits and `._-` turned into `-`. `Refused` for
    anything else, and for an existing file with other content (the same content again is no change)."""
    import importkit                                                        # imported here: importkit itself imports this module
    import termtext
    root, _ = _layout(run_dir)
    run_dir = Path(run_dir)
    if surface not in paths.SURFACES:
        raise Refused("--surface must be one of %s" % ", ".join(paths.SURFACES))
    parts = source.split("/") if isinstance(source, str) else [""]
    if (not source or source.startswith("/") or "\\" in source or DRIVE_RE.match(source) or _has_control(source)
            or any(part in ("", ".", "..") for part in parts)):
        raise Refused("--from must be a path relative to the run folder, with / separators and no .. segment")
    if name is None:
        name = EVIDENCE_UNSAFE_RE.sub("-", parts[-1])[:100]
    if EVIDENCE_NAME_RE.fullmatch(name) is None or name in (".", ".."):
        raise Refused("--name must be 1 to 100 characters of letters, digits and . _ -, and not . or ..")
    try:
        raw = importkit.read_plain(run_dir.joinpath(*parts), EVIDENCE_COPY_BYTES, base=run_dir)
    except importkit.Skip as exc:
        raise Refused("--from %s is not read: %s (a plain file of at most %d bytes, no link on the way)" % (source, exc, EVIDENCE_COPY_BYTES)) from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("--from %s is not text (it is not valid UTF-8)" % source) from None
    if "\x00" in text:
        raise Refused("--from %s is not text (it holds NUL bytes)" % source)
    if len(raw) > EVIDENCE_SLOW_BYTES:
        print("findings: masking %d bytes of %s takes a while (a log near the 1 MiB cap can take half a minute); it has not hung" % (len(raw), source), file=sys.stderr, flush=True)
    with secrets_scrub.active(root):
        shown = importkit.mask_string(text)
    rel = "evidence/%s/%s" % (surface, name)
    folder = run_dir / "evidence" / surface
    for here in (run_dir / "evidence", folder):
        try:
            if not stat.S_ISDIR(os.lstat(str(here)).st_mode):
                raise Refused("%s is a link or a file: evidence is not written through it" % here.relative_to(run_dir).as_posix())
        except FileNotFoundError:
            break
        except OSError as exc:
            raise Refused("cannot check %s: %s" % (here.relative_to(run_dir).as_posix(), exc.strerror or type(exc).__name__)) from None
    data = shown.encode("utf-8")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    with locked(run_dir / "evidence-copy"):                                  # the lock file sits beside the run's other locks, not in the folder that a report cites
        try:
            held = importkit.present(target)                                 # asked under the lock: two copies to one name cannot both read "absent"
        except importkit.Skip as exc:
            raise Refused("cannot check %s: %s" % (rel, exc)) from None
        if held:
            if not evidence_is_file(run_dir, rel):
                raise Refused("%s exists and is not a plain file" % rel)
            if target.read_bytes() != data:
                raise Refused("%s exists with other content: choose another --name" % rel)
        else:
            _write_replacing(target, data)
    return {"evidence": rel, "bytes": len(data), "masked": shown != termtext.clean(text).text}      # "masked": a secret was hidden (cleaning a control character is not that)


def find_candidate(run_dir: Path, wanted: str) -> dict:
    """The one candidate with id `wanted` in the regular `*.json` files of `<run>/candidates/` (each `{"candidates":
    [...]}`; a link is not read). ValueError when the id is malformed, no candidate or more than one has it, or a
    candidate file cannot be read as bounded UTF-8 JSON."""
    if not isinstance(wanted, str) or CANDIDATE_ID_RE.fullmatch(wanted) is None:
        raise ValueError("a candidate id is API-, SEC-, DAST-, WEB-, MOB-, MCP-, CLI- or TG- and 8 lowercase hex digits")
    folder = Path(run_dir) / "candidates"
    names: List[str] = []
    try:
        with os.scandir(str(folder)) as entries:
            for entry in entries:
                try:
                    plain = entry.name.endswith(".json") and entry.is_file(follow_symlinks=False) \
                        and not entry.is_symlink()
                except OSError:
                    plain = False
                if plain:
                    names.append(entry.name)
    except OSError:
        raise ValueError("no candidates/ folder in the run") from None
    matches: List[dict] = []
    held_by: List[str] = []
    for name in sorted(names):
        try:
            document = read_bounded_json(folder / name, CANDIDATES_BYTES, CANDIDATES_DEPTH)
        except (ValueError, OSError, RecursionError):
            raise ValueError("candidates/%s cannot be read" % name) from None
        items = document.get("candidates") if isinstance(document, dict) else None
        if isinstance(items, list):
            found = [c for c in items if isinstance(c, dict) and c.get("id") == wanted]
            matches += found
            held_by += [name] * len(found)
    if not matches:
        raise ValueError("no candidate %s in candidates/*.json" % wanted)
    if len(matches) > 1:
        same = len({json.dumps(m, sort_keys=True) for m in matches}) == 1
        raise ValueError("%d candidates carry the id %s: candidates/%s (%s); a copy of a candidates file belongs outside candidates/, and a second `candidates` run merges into its own file "
                         "(--replace overwrites it)" % (len(matches), wanted, ", candidates/".join(held_by), "identical content" if same else "the content differs"))
    return matches[0]


# ---------------------------------------------------------------- CLI

class Exit(Exception):
    def __init__(self, code: int, message: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_run(args: argparse.Namespace) -> Tuple[Path, Path]:
    """`(root, run folder)` for `--root` and `--run`; checked before anything is read or written."""
    root = Path(args.root) if args.root else Path.cwd()
    if not root.is_dir():
        raise Exit(2, "--root is not a directory")
    try:
        paths.check_state_dir(root)            # a redirected state folder would send every read and write elsewhere
    except paths.StateDirError as exc:
        raise Exit(5, str(exc))
    if paths.RUN_ID_RE.fullmatch(args.run) is None:
        raise Exit(2, "invalid run id")
    run = paths.run_dir(root, args.run)
    if not run.is_dir():
        raise Exit(2, "no such run")
    return root, run


def emit(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2) + "\n")


def _read_object(args: argparse.Namespace) -> Mapping:
    """The one JSON object given by `--json` or `--file`; Exit 2 for anything else."""
    if args.json is not None:
        data = args.json.encode("utf-8", "replace")
    else:
        try:
            with open(args.file, "rb") as f:
                data = f.read(MAX_INPUT_BYTES + 1)
        except OSError:
            raise Exit(2, "cannot read --file") from None
    if len(data) > MAX_INPUT_BYTES:
        raise Exit(2, "the finding is larger than %d bytes" % MAX_INPUT_BYTES)
    try:
        obj = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Exit(2, "the finding is not UTF-8 JSON") from None
    if not isinstance(obj, dict):
        raise Exit(2, "the finding must be one JSON object")
    return obj


VERDICT_OPTIONS = ("reproductions", "attempts", "confidence", "oracle_level")


def _candidate_finding(args: argparse.Namespace, run: Path) -> Mapping:
    """The finding for `--candidate`: the candidate through `from_candidate`, with the caller's verdict."""
    missing = [name for name in VERDICT_OPTIONS if getattr(args, name) is None]
    if missing:
        raise Exit(2, "--candidate needs --%s (all four of --reproductions, --attempts, --confidence, --oracle-level are required with --candidate; "
                   "the candidate's own oracle_level is in its file)" % ", --".join(name.replace("_", "-") for name in missing))
    try:
        candidate = find_candidate(run, args.candidate)
    except ValueError as exc:
        raise Exit(2, str(exc))
    raw = dict(from_candidate(candidate, confidence=args.confidence, oracle_level=args.oracle_level,
                              reproductions=args.reproductions, attempts=args.attempts))
    if args.severity is not None or args.kind is not None:
        try:
            rate(raw, severity=args.severity, kind=args.kind)                        # the one place that knows the allowed values
        except FindingError as exc:
            raise Exit(2, "; ".join(exc.problems)) from None
    if args.reproduced_by is not None:
        if paths.ID_RE.fullmatch(args.reproduced_by) is None:
            raise Exit(2, "--reproduced-by is an oracle id: lower case letters, digits and hyphens, at most 63 characters")
        # the oracle that fired again may be another tool's (dalfox confirms a ZAP candidate): the finding says which one it was
        raw["steps"] = list(raw.get("steps") or []) + ["Reproduced by the oracle %s." % args.reproduced_by]
    return raw


def cmd_add(args: argparse.Namespace) -> int:
    root, run = resolve_run(args)
    with secrets_scrub.active(root):
        if args.candidate is not None:
            raw = _candidate_finding(args, run)
        else:
            stray = [name for name in VERDICT_OPTIONS + ("reproduced_by", "severity", "kind") if getattr(args, name) is not None]
            if stray:
                raise Exit(2, "--%s goes with --candidate only" % stray[0].replace("_", "-"))
            raw = _read_object(args)
        finding, created = add(run, raw)
    if not created:
        sys.stderr.write("findings: %s is already stored; findings.py update attaches evidence, steps or a new rating\n" % finding["id"])
    emit({"id": finding["id"], "created": created})
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    _, run = resolve_run(args)
    found = load(run)
    emit({"findings": len(found), "missing_evidence": missing_evidence(run, found)})
    return 0


def cmd_update(args: argparse.Namespace) -> int:
    root, run = resolve_run(args)
    if (args.reproductions is None) != (args.attempts is None):
        raise Exit(2, "--reproductions and --attempts go together")
    pair = None if args.reproductions is None else (args.reproductions, args.attempts)
    try:
        with secrets_scrub.active(root):
            changed = update(run, args.id, reason=args.reason, status=args.status, severity=args.severity, kind=args.kind,
                             evidence=args.evidence, steps=args.step, reproductions=pair, duplicate_of=args.duplicate_of)
    except Refused as exc:
        raise Exit(2, str(exc)) from None
    first = changed[0]
    out: Dict[str, Any] = {"id": first[0]["id"], "updated": True, "changes": first[1]}
    if args.duplicate_of is not None:
        out["duplicate_of"] = args.duplicate_of
    emit(out)
    return 0


def cmd_evidence(args: argparse.Namespace) -> int:
    root, run = resolve_run(args)
    try:
        with secrets_scrub.active(root):
            emit(copy_evidence(run, args.source, args.surface, args.name))
    except Refused as exc:
        raise Exit(2, str(exc)) from None
    return 0


def _one_line(text: object, limit: int = 100) -> str:
    shown = "".join(" " if unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp", "Cf") else c for c in str(text))
    return shown if len(shown) <= limit else shown[:limit - 3] + "..."


def compact_line(f: Mapping) -> str:
    """One tab-separated line for `list --compact`: id, surface, kind, severity, status, oracle, route, title."""
    return "\t".join([f["id"]] + [_one_line(f[key], 60) for key in ("surface", "kind", "severity", "status", "oracle", "route")] + [_one_line(f["title"])])


def cmd_list(args: argparse.Namespace) -> int:
    if args.status is not None and args.status not in STATUSES:
        raise Exit(2, "status must be one of %s" % ", ".join(STATUSES))
    for flag, value, allowed in (("surface", args.surface, paths.SURFACES), ("severity", args.severity, SEVERITIES), ("kind", args.kind, KINDS)):
        if value is not None and value not in allowed:
            raise Exit(2, "%s must be one of %s" % (flag, ", ".join(allowed)))
    _, run = resolve_run(args)
    wanted = [f for f in load(run) if all(value is None or f[key] == value for key, value in (
        ("status", args.status), ("surface", args.surface), ("severity", args.severity), ("kind", args.kind)))]
    if args.compact:
        sys.stdout.write("".join(compact_line(f) + "\n" for f in wanted))
    else:
        emit(wanted)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="findings.py", description="deep-qa findings of a run")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("add", help="store a finding; prints its id and whether it was new")
    p.add_argument("--run", required=True)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--json", help="the finding as one JSON object")
    source.add_argument("--file", help="a file holding the finding as one JSON object")
    source.add_argument("--candidate", metavar="ID",
                        help="an API-, SEC-, DAST-, WEB-, MOB-, MCP-, CLI- or TG- candidate of the run's candidates/*.json, stored as a finding")
    p.add_argument("--reproductions", type=int, metavar="N", help="with --candidate: replays that reproduced it; required with --candidate")
    p.add_argument("--attempts", type=int, metavar="M", help="with --candidate: replays that ran; required with --candidate")
    p.add_argument("--confidence", metavar="LEVEL", help="with --candidate: %s; required with --candidate" % ", ".join(CONFIDENCES))
    p.add_argument("--oracle-level", metavar="N", help="with --candidate: 1, 2 or 3 (the candidate's own oracle_level, as read from its file); required with --candidate")
    p.add_argument("--severity", metavar="LEVEL", help="with --candidate, optional: the verifier's own rating, one of %s; replaces the candidate's and is recorded as a step "
                   "(\"Rated by the verifier\")" % ", ".join(SEVERITIES))
    p.add_argument("--kind", metavar="KIND", help="with --candidate, optional: %s; replaces the candidate's, recorded the same way" % ", ".join(KINDS))
    p.add_argument("--reproduced-by", metavar="ORACLE", help="with --candidate, optional: the oracle that reproduced it when it is not the "
                   "candidate's own (dalfox-xss for a ZAP candidate); stored as a step of the finding")
    p.set_defaults(func=cmd_add)
    p = sub.add_parser("validate", help="check every stored finding; exit 5 names the first bad line; prints missing_evidence")
    p.add_argument("--run", required=True)
    p.set_defaults(func=cmd_validate)
    p = sub.add_parser("list", help="print the stored findings as a JSON array (or one line each with --compact)")
    p.add_argument("--run", required=True)
    p.add_argument("--status", help="only findings with this status: %s" % ", ".join(STATUSES))
    p.add_argument("--surface", help="only findings of this surface: %s" % ", ".join(paths.SURFACES))
    p.add_argument("--severity", help="only findings of this severity: %s" % ", ".join(SEVERITIES))
    p.add_argument("--kind", help="only findings of this kind: %s" % ", ".join(KINDS))
    p.add_argument("--compact", action="store_true", help="one tab-separated line per finding (id, surface, kind, severity, status, oracle, route, title) instead of JSON")
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("update", help="withdraw, mute, re-rate or correct a stored finding, attach evidence or steps, or mark it a duplicate; the id and the fingerprint stay")
    p.add_argument("--run", required=True)
    p.add_argument("--id", required=True, metavar="DQ-xxxxxxxx", help="the stored finding")
    p.add_argument("--reason", required=True, help="why, 1 to %d characters; stored as the last step (\"Updated: <reason> (...)\")" % MAX_REASON)
    p.add_argument("--status", metavar="STATUS", help="%s" % ", ".join(STATUSES))
    p.add_argument("--severity", metavar="LEVEL", help="%s" % ", ".join(SEVERITIES))
    p.add_argument("--kind", metavar="KIND", help="%s" % ", ".join(KINDS))
    p.add_argument("--evidence", action="append", default=[], metavar="PATH", help="a plain file under the run's evidence/ folder to add to the finding (repeatable; `evidence` copies a log there)")
    p.add_argument("--step", action="append", default=[], metavar="TEXT", help="a step to add (repeatable)")
    p.add_argument("--reproductions", type=int, metavar="N", help="replays that reproduced it; with --attempts, replaces the pair")
    p.add_argument("--attempts", type=int, metavar="M", help="replays that ran; with --reproductions")
    p.add_argument("--duplicate-of", metavar="DQ-yyyyyyyy", help="mute --id as a duplicate of this finding, which stays and gets a step naming --id; --evidence goes to it")
    p.set_defaults(func=cmd_update)
    p = sub.add_parser("evidence", help="copy a text file of the run (a log) masked into evidence/<surface>/ so that a finding can cite it; prints its path")
    p.add_argument("--run", required=True)
    p.add_argument("--from", dest="source", required=True, metavar="RELATIVE_PATH", help="a plain text file of at most 1 MiB, relative to the run folder")
    p.add_argument("--surface", required=True, help="one of %s" % ", ".join(paths.SURFACES))
    p.add_argument("--name", help="the file name (letters, digits and . _ -; default: the source's base name)")
    p.set_defaults(func=cmd_evidence)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        return int(args.func(args))
    except Exit as exc:
        if exc.message:
            sys.stderr.write("findings: %s\n" % exc.message)
        return exc.code
    except FindingError as exc:
        for problem in exc.problems:
            sys.stderr.write("findings: %s\n" % problem)
        return 5
    except OSError as exc:
        sys.stderr.write("findings: cannot read or write state: %s\n" % type(exc).__name__)
        return 5
    except (ValueError, RuntimeError) as exc:
        sys.stderr.write("findings: cannot use the run state: %s\n" % exc)
        return 5


if __name__ == "__main__":
    sys.exit(main())
