"""Schemathesis, CATS and Hurl output turned into finding candidates, and candidates turned into replays.

`candidates` reads what `api_cmd.py` left in one `runs/<run>/api/<tool>/<n>/` folder and returns
`{candidates, skipped, files, over_limit}`:

- Schemathesis: every `*.ndjson` file (`--report ndjson` writes `ndjson-<timestamp>.ndjson`). The reader does not
  depend on event names, which changed in 4.34.0: a check is any object with a `name` in `CHECK_ORACLES` and a
  `status` of `failure` or `failed`. Where the check keeps its context elsewhere, the reader takes it from there: the
  real `ScenarioFinished` event holds `recorder.checks[<case id>]` with the check and its `failure_info.failure`,
  `recorder.cases[<case id>].value` with the method and the path template, and `recorder.interactions[<case id>]` with
  the request and the response; the seed is in the `Initialize` line. A flat check that carries its own `label`,
  `message`, `request` and `response` reads too.
- CATS: every `Test<N>.json` (`result` `error` is a candidate, `warn` an observation, anything else is ignored).
- Hurl: `report.json`, one candidate per failed assert, signature `<file>:<line>`, where `<file>` is the project path the
  run's `invocation.json` records for the input (its name when a folder has none): two flow files of the same name in different
  folders do not share an id. The title names the request (`hurl-assert: GET /orders/{id} (orders.hurl:7)`) and the candidate carries one evidence file
  (`evidence/api/hurl/`): the request's method, path and query (no host, no header), the response status, its header names and a masked excerpt of the stored
  body, and the assert's message. `hurl_counts` reads how far a run got (files, requests, asserts, failed asserts) and `record_hurl_failure` leaves a failed result
  where Hurl wrote none (a parse error).
- An undocumented method (TRACE, OPTIONS) that a router answers 5xx on many paths is one candidate: signature `http-5xx|<METHOD> *|<class>`, the first path as its
  route, `grouped_paths` and a closing `; same answer for N other paths`; `low` when every answer was 501, `high` otherwise.
- Every `candidates` result carries `folding`: failures read, candidates kept, how many were folded into another and the key that merges them.
- Role matrix (`matrix_candidates`): what `role_matrix.py run` found, one candidate per denied cell that an actor was served.

Each candidate has the finding fields of `findings.CANDIDATE_FIELDS` plus `id` (`API-` and 8 hex digits of the signature's
sha16), `invocation` (what the folder's `invocation.json` says, names only), `oracle_level` 1, `reproductions`
`{"passed": 1, "attempts": 1}`, `seed` when Schemathesis printed one, and, for a failed Hurl assert, `source` (the
checked input that ran). `findings.from_candidate` turns a candidate into a finding. A security candidate (BOLA, ignored
auth, CATS authentication bypass and security headers) carries `evidence`: the masked check, case, request and response
(header names only) in `evidence/api/<tool>/<sig16>.json` of the run.

`replay` turns a candidate into the cheapest repeat that can reproduce it. A Hurl file `runs/<run>/api/replay/<id>.hurl` for
`http-5xx`, `ignored-auth`, `bola` and `hurl-assert` (`{"hurl": path}`, plus `"target"` when the run's `invocation.json` recorded
one (a staging host, or a sandbox port given as a URL: run it with `api_cmd.py hurl --target` of that origin), plus `"roles"` for `bola`: only the candidate's `actor`,
the role that was served, never the owner, who always gets a 2xx and would always "reproduce"; a `bola` candidate with no known
actor replays as the seeded Schemathesis command, which compares both peers itself); a role-matrix candidate replays as
`role_matrix.py check` for its cell; a replay file names the
base URL as `{{base_url}}` and the credential as `{{token}}`, never holds a value, and passes `api_cmd.check_hurl` before it
is written. Otherwise an `api_cmd.py` command line (`{"argv": [...]}`): a `cats` candidate (oracle `cats` or
`invocation.tool` `cats`) replays as `cats ... --paths <its path>`, since only CATS has its fuzzers; an `http-5xx`,
`ignored-auth` or `bola` candidate on POST, PUT or PATCH that has a Schemathesis invocation and a seed replays as the seeded
`schemathesis` command (a Hurl file would carry no body), with `--peers` from `invocation.peers` for `bola`; every other
oracle replays as `schemathesis`. Every `schemathesis` command passes `--checks` with the candidate's own check name. A command
carries `--service` and `--port` when the run recorded a sandbox service, `--target` (the same value) when it recorded a target; an
invocation with both, or with a target that is not a plain http(s) origin, is refused.

Everything read here is untrusted: tool output and candidate files are bounded in size, nesting, line length and number
of results, strict UTF-8, read only from regular files that are not symlinks, and every text passes `secrets_scrub.scrub` (`masking.mask_text` plus the role and target secret values).
`candidates --dir` must resolve inside `runs/<run>/api/`.

Exit codes: 0 ok, 2 usage (a folder outside the run's `api/`, a bad id, a candidate that cannot be replayed), 5 no input
could be read or the state cannot be written.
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
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from api_cmd import SPEC_KIND_DRAFTED, Refused, check_hurl  # noqa: E402
from app_model import norm_path  # noqa: E402
from common import auth_header, auth_scheme, confine_out, loads_bounded, paths, read_bounded_json, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
from masking import mask_text_keep_refs  # noqa: E402
import secrets_scrub  # noqa: E402

TOKEN_REFERENCE = "{{token}}"
# Query parameters that carry the caller's credential, by exact name: a replay sends the role's token as their value. Any other
# parameter whose name merely sounds secret (`sort_key`, `author`) is masked to `***` and is not replayed: a role token in it would
# not reproduce the request.
CREDENTIAL_PARAMETERS = frozenset(("token", "access_token", "id_token", "refresh_token", "api_key", "apikey", "auth", "jwt"))
_TOKEN_QUERY_VALUE = re.compile(r"=\{\{token\}\}(?=&|$)")

CHECK_ORACLES = {
    "not_a_server_error": "http-5xx",
    "status_code_conformance": "status-code",
    "response_schema_conformance": "schema-violation",
    "negative_data_rejection": "negative-data-accepted",
    "ignored_auth": "ignored-auth",
    "use_after_free": "use-after-free",
    "object_level_authorization": "bola",
}
SECURITY_CWE = {"ignored-auth": "CWE-287", "bola": "CWE-639", "bfla": "CWE-285"}
SEVERITY = {"http-5xx": "high", "bola": "high", "bfla": "high", "ignored-auth": "high", "use-after-free": "medium",
            "negative-data-accepted": "medium", "status-code": "low", "schema-violation": "low",
            "hurl-assert": "medium"}
EXPECTED = {
    "http-5xx": "no server error response",
    "status-code": "a status code the schema declares",
    "schema-violation": "a response that matches the declared schema",
    "negative-data-accepted": "invalid input is rejected with a client error",
    "ignored-auth": "401 or 403 for a request without valid credentials",
    "use-after-free": "404 for a resource that was deleted",
    "bola": "no role reads an object that another role owns",
    "bfla": "no role changes an object that another role owns",
}
MAX_CANDIDATES = 500
RATE_LIMITED = 429
# A run whose answers were this share 429 or more is `reduced`: most of its passes never reached the code under test. A seeded replay
# with this share or more is `inconclusive`: a replay that did not fail may only have been refused. Both are first guesses, and
# Task 16 calibrates them from the pilot runs.
REDUCED_SHARE = 0.10
INCONCLUSIVE_SHARE = 0.25
PEER_CHECK = "object_level_authorization"
# `line_bytes` and `nodes`: the line of a scenario that failed holds every case it generated (1.07 MB for 113 cases at
# Schemathesis 4.34.4, live run of plan 3), so a limit of 1 MB skipped exactly the lines that carry the failures
LIMITS = {"ndjson_bytes": 64 * 1024 * 1024, "line_bytes": 16 * 1024 * 1024, "depth": 64, "nodes": 2000000,
          "cats_files": 5000, "cats_bytes": 4 * 1024 * 1024, "hurl_bytes": 16 * 1024 * 1024, "hurl_files": 1000,
          "hurl_entries": 5000, "invocation_bytes": 65536, "candidates_bytes": 32 * 1024 * 1024,
          "folder_entries": 20000, "checks_per_case": 50, "spec_bytes": 16 * 1024 * 1024, "unmapped_names": 50}
# TRACE is here (and in `api_cmd.HURL_METHODS`) because a Schemathesis `not_a_server_error` failure can come from a TRACE request
# that the run sent for a GET operation, and a replay has to send what failed. CONNECT stays out.
HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE")
OPENAPI_DOCUMENT = "openapi.json"
DRAFT_NOTE = "responses are not checked: no schemas"       # what a candidate of a run on a drafted skeleton says in its evidence
DRAFT_SECURITY_NOTES = {                                    # what a role-matrix candidate says about where the security requirement came from
    "declared by the tester": "the security requirement was declared by the tester, not read from the app: that this route needs a credential is the tester's claim",
    "none": "the draft declares no security requirement"}
HURL_ORACLES = ("http-5xx", "ignored-auth", "bola", "hurl-assert")
BODY_ORACLES = ("http-5xx", "ignored-auth", "bola")
BODY_METHODS = ("POST", "PUT", "PATCH")
CHECK_NAMES = {oracle: check for check, oracle in CHECK_ORACLES.items()}
FAILED = ("failure", "failed")
FOLD_KEYS = {"schemathesis": "oracle, route and status class (an undocumented method: oracle, method, status class and, for a peer other than the run's role, its identity)",
             "cats": "fuzzer, route and status class", "hurl": "project file and the line of the assert"}      # what a candidate is keyed by, per tool
SEVERITY_RANK = {name: n for n, name in enumerate(findings.SEVERITIES)}
TOOLS = ("schemathesis", "cats", "hurl")
MATRIX_TOOL = "role-matrix"
MATRIX_ORACLES = ("bola", "bfla", "ignored-auth")
_CELL_RE = re.compile(r"M-[0-9a-f]{8}", re.ASCII)
TEXT_CHARS = 300
TITLE_CHARS = 160
EVIDENCE_TEXT = 2000
ID_RE = re.compile(r"API-[0-9a-f]{8}", re.ASCII)

_LABEL = re.compile(r"\s*([A-Za-z]+)\s+(/\S*)\s*")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_ROLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", re.ASCII)
_CATS_FILE = re.compile(r"Test[A-Za-z0-9_-]{0,60}\.json", re.ASCII)
_NDJSON_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}\.ndjson", re.ASCII)
_CATS_PATH = re.compile(r"/[A-Za-z0-9._~!$&'()*+;=:@%/{}-]{0,300}", re.ASCII)
_URL_TARGET = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@%/?\[\]-]{0,2000}", re.ASCII)   # `[]`: PHP-style `ids[]=1` (LEDGER:309)
_FILE_CHARS = re.compile(r"[^A-Za-z0-9._-]")
_PROJECT_PATH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]{0,298}", re.ASCII)


class _Skip(Exception):
    """A file or line that is not read."""


# ---------------------------------------------------------------- small readers of untrusted JSON

def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _int(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _status(value: object) -> Optional[int]:
    code = _int(value)
    return code if code is not None and 100 <= code <= 599 else None


def _clip(text: object, limit: int = TEXT_CHARS) -> str:
    """One masked line of at most `limit` characters."""
    return importkit.clip(text, limit)


_sha16 = importkit.sha16


def _fingerprint(signature: str, role: Optional[str]) -> str:
    """What a candidate's id and evidence name are hashed from: the signature, and the role of a run that had one (a run with no role keeps the ids it always had)."""
    return signature if role is None else "%s|role=%s" % (signature, role)


def _has_control(text: str) -> bool:
    return any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in text)


def _regular(path: Path) -> bool:
    """A regular file that is not a symlink."""
    try:
        return stat.S_ISREG(os.lstat(str(path)).st_mode)
    except OSError:
        return False


def _open_regular(path: Path):
    """The file opened for reading without following a symlink, or None when it is not a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            return None
    except OSError:
        os.close(fd)
        return None
    return os.fdopen(fd, "rb")


def _files(folder: Path, pattern: "re.Pattern[str]") -> Tuple[List[Path], int]:
    """`(regular files of `folder` whose name matches, entries skipped)`: a symlink, a directory or a special file
    that carries a matching name is skipped and counted; non-matching names are ignored."""
    found: List[Path] = []
    skipped = 0
    try:
        with os.scandir(str(folder)) as entries:
            for seen, entry in enumerate(entries):
                if seen >= LIMITS["folder_entries"]:
                    skipped += 1
                    break
                if pattern.fullmatch(entry.name) is None:
                    continue
                try:
                    plain = entry.is_file(follow_symlinks=False) and not entry.is_symlink()
                except OSError:
                    plain = False
                if plain:
                    found.append(Path(entry.path))
                else:
                    skipped += 1
    except OSError:
        return [], 0
    found.sort(key=lambda p: (len(p.name), p.name))
    return found, skipped


def _inside_api(folder: Path, run_dir: Path) -> Path:
    """`folder` resolved; ValueError unless it lies inside `<run>/api/` (a symlink on the way is resolved first)."""
    api = (Path(run_dir) / "api").resolve()
    real = Path(folder).resolve()
    try:
        real.relative_to(api)
    except ValueError:
        raise ValueError("the folder must be inside the run's api/ folder") from None
    return real


# ---------------------------------------------------------------- routes, uris, evidence

def _route(method: object, path: object) -> Optional[str]:
    if not isinstance(method, str) or method.upper() not in HTTP_METHODS or not isinstance(path, str) or not path:
        return None
    try:
        return "%s %s" % (method.upper(), norm_path(path))
    except ValueError:
        return None


def _route_of_label(label: object) -> Optional[str]:
    found = _LABEL.fullmatch(label) if isinstance(label, str) and len(label) < 500 else None
    return _route(found.group(1), found.group(2)) if found else None


def _good_uri(uri: object) -> Optional[str]:
    """The masked absolute http(s) URL, or None when it is not one the findings accept."""
    if not isinstance(uri, str) or not uri or len(uri) > 2000:
        return None
    if "\\" in uri or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri):
        return None
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        return None
    return secrets_scrub.scrub(_query_references(uri), keep_refs=True)


def _query_references(uri: str) -> str:
    """`uri` with the value of every credential query parameter (`CREDENTIAL_PARAMETERS`, by exact name, any case) replaced by
    `{{token}}`, the reference a Hurl replay resolves from the role (`api_cmd.py hurl --role`). The candidate must not hold
    the value, and a replay must not send `***`: the masked URI of the finding keeps `***`, the candidate keeps the reference.
    Another parameter with a secret-sounding name is left for `mask_text`, which turns its value into `***`."""
    base, fragment = uri.split("#", 1) if "#" in uri else (uri, None)
    path, query = base.split("?", 1) if "?" in base else (base, None)
    if query is None:
        return uri
    pairs = []
    for pair in query.split("&"):
        name, equals, value = pair.partition("=")
        pairs.append("%s=%s" % (name, TOKEN_REFERENCE) if equals and value and name.lower() in CREDENTIAL_PARAMETERS else pair)
    return path + "?" + "&".join(pairs) + ("#" + fragment if fragment is not None else "")


def _status_class(code: Optional[int]) -> str:
    return "%dxx" % (code // 100) if code is not None else "none"


def _header_names(headers: object) -> List[str]:
    """Names only: a mapping's keys, or the `key` of each `{key, value}` or `{name, value}` pair."""
    names: List[str] = []
    if isinstance(headers, dict):
        names = [k for k in headers if isinstance(k, str)]
    elif isinstance(headers, list):
        for item in headers:
            item = _dict(item)
            name = item.get("key", item.get("name"))
            if isinstance(name, str):
                names.append(name)
    return sorted({_clip(n, 80) for n in names})[:60]


def _content_text(value: object) -> str:
    """A response body as masked text: a string, or Schemathesis's `{"$base64": ...}`."""
    text = ""
    if isinstance(value, str):
        text = value
    elif isinstance(value, dict) and isinstance(value.get("$base64"), str):
        try:
            text = base64.b64decode(value["$base64"][:200000], validate=True)[:EVIDENCE_TEXT * 4].decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            text = ""
    elif isinstance(value, (dict, list)):
        text = json.dumps(value, separators=(",", ":"))[:EVIDENCE_TEXT * 4]
    return secrets_scrub.scrub(text)[:EVIDENCE_TEXT]


def _mask_deep(value: Any, depth: int = 0) -> Any:
    if isinstance(value, str):
        return _clip(value, EVIDENCE_TEXT)
    if depth > 6:
        return None
    if isinstance(value, dict):
        return {_clip(k, 80): _mask_deep(v, depth + 1) for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        return [_mask_deep(v, depth + 1) for v in value[:40]]
    return value if value is None or isinstance(value, (bool, int, float)) else None


# ---------------------------------------------------------------- the candidate builder

class _Builder:
    """Collects candidates one per (oracle, route, signature) and writes the evidence of the ones that stay."""

    def __init__(self, tool: str, run_dir: Path, invocation: Dict[str, Any]) -> None:
        self.tool = tool
        self.run_dir = Path(run_dir)
        self.invocation = invocation
        self.drafted = invocation.get("spec_kind") == SPEC_KIND_DRAFTED       # the run used a skeleton drafted from the app model
        self.spec_security = invocation.get("spec_security") if self.drafted and invocation.get("spec_security") in DRAFT_SECURITY_NOTES else None
        self.found: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self.proof: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        self.over = 0
        self.invalid = 0
        self.seen = 0                                                           # failures offered to `add` or `fold`: the count before candidates merge them

    def fold(self) -> None:
        """One more failure that a candidate already stands for (a path of a grouped method): counted, never a candidate of its own."""
        self.seen += 1

    def folding(self, key: str) -> Dict[str, Any]:
        """What the candidate file says about the merge: failures read, candidates kept, how many failures were folded into another and by which key."""
        return {"failures": self.seen, "candidates": len(self.found), "folded": max(self.seen - len(self.found) - self.over, 0), "key": key}

    def add(self, *, oracle: str, route: str, signature: str, kind: str, severity: str, title: str, expected: str,
            actual: str, cwe: Optional[str] = None, rule_id: Optional[str] = None, uri: Optional[str] = None,
            method: Optional[str] = None, file: Optional[str] = None, line: Optional[int] = None,
            seed: Optional[int] = None, source: Optional[str] = None, proof: Optional[Dict[str, Any]] = None,
            invocation: Optional[Dict[str, Any]] = None, extra: Optional[Dict[str, Any]] = None) -> None:
        key = (oracle, route, signature)
        self.seen += 1
        if key in self.found:
            return
        if len(self.found) >= MAX_CANDIDATES:
            self.over += 1
            return
        location: Dict[str, Any] = {}
        if method in HTTP_METHODS:
            location["method"] = method
        if uri:
            location["uri"] = uri
        if file:
            location["file"] = file
        if line:
            location["line"] = line
        used = invocation if invocation is not None else self.invocation
        role = used.get("role") if isinstance(used.get("role"), str) else None
        fields: Dict[str, Any] = {
            "id": "API-" + _sha16(_fingerprint(signature, role))[:8], "title": re.sub(r"\s+", " ", title).strip()[:findings.MAX_TITLE],
            "surface": "api", "kind": kind, "severity": severity, "oracle": oracle, "route": route,
            "signature": signature, "expected": expected, "actual": actual, "oracle_level": 1,
            "reproductions": {"passed": 1, "attempts": 1}}
        if cwe:
            fields["cwe"] = cwe
        if rule_id:
            fields["rule_id"] = rule_id
        if location:
            fields["location"] = location
        if seed is not None:
            fields["seed"] = seed
        if source:
            fields["source"] = source
        fields["invocation"] = used
        if role is not None:
            fields["role"] = role                                 # part of the fingerprint: the same failure as two roles are two candidates
        fields.update(extra or {})
        self.found[key] = fields
        if proof is not None:
            self.proof[key] = proof

    def build(self) -> List[Dict[str, Any]]:
        built: List[Dict[str, Any]] = []
        for key, fields in self.found.items():
            if fields["kind"] == "security" or self.drafted or fields["oracle"] == "hurl-assert":      # a drafted run labels every candidate, a bug too, in its evidence; a failed Hurl assert may be a bypass, which needs a file under evidence/
                fields["evidence"] = [self.write_evidence(key, self.proof.get(key) or {})]
            try:
                findings.normalize(findings.from_candidate(fields, confidence="low", oracle_level=1, reproductions=1))
            except findings.FindingError:
                self.invalid += 1
                continue
            built.append(fields)
        built.sort(key=lambda c: (SEVERITY_RANK[c["severity"]], c["oracle"], c["signature"]))
        return built

    def write_evidence(self, key: Tuple[str, str, str], proof: Dict[str, Any]) -> str:
        oracle, route, signature = key
        role = self.found[key].get("role")
        name = _sha16(_fingerprint(signature, role)) + ".json"
        folder = self.run_dir / "evidence" / "api" / self.tool
        os.makedirs(str(folder), mode=0o755, exist_ok=True)
        document = {"tool": self.tool, "oracle": oracle, "route": _clip(route, 200), "signature": _clip(signature, 300)}
        if self.drafted:
            document.update({"spec": SPEC_KIND_DRAFTED, "note": DRAFT_NOTE})
            if self.spec_security is not None:
                document.update({"spec_security": self.spec_security, "security_note": DRAFT_SECURITY_NOTES[self.spec_security]})
        document.update(_mask_deep(proof))
        write_json_atomic(folder / name, document)
        return "evidence/api/%s/%s" % (self.tool, name)


# ---------------------------------------------------------------- Schemathesis

def _failed(node: Dict[str, Any]) -> bool:
    return isinstance(node.get("name"), str) and node["name"] in CHECK_ORACLES and node.get("status") in FAILED


def _nearest(link: Any, *keys: str) -> Optional[Dict[str, Any]]:
    """The nearest enclosing object that holds one of `keys`."""
    while link is not None:
        node, link = link
        if any(key in node for key in keys):
            return node
    return None


def _labels_up(link: Any) -> List[Any]:
    out: List[Any] = []
    while link is not None:
        node, link = link
        out.append(node.get("label"))
    return out


class _Answers:
    """The tally of the answers a Schemathesis run recorded (every `interactions` entry that holds a response): by class, how many
    were 429, and the requests that the peer-identity check re-sent as another identity. The requests are read where the run
    recorded them: a case that carries an `auth_identity` other than its parent's, whose parent (or itself) lists the
    `object_level_authorization` check, and that has an interaction with a status."""

    def __init__(self) -> None:
        self.total = 0
        self.by_class: Dict[str, int] = {}
        self.limited = 0
        self.sent = self.served = self.peers_limited = 0

    def count(self, status: Optional[int]) -> None:
        self.total += 1
        key = _status_class(status)
        self.by_class[key] = self.by_class.get(key, 0) + 1
        if status == RATE_LIMITED:
            self.limited += 1

    def recorder(self, node: Dict[str, Any]) -> None:
        """The answers of one recorder (a node with an `interactions` object), and its peer requests."""
        interactions, cases, checks = _dict(node.get("interactions")), _dict(node.get("cases")), _dict(node.get("checks"))
        for item in interactions.values():
            response = _dict(_dict(item).get("response"))
            if response:
                self.count(_status(response.get("status_code")))
        for case_id, case in cases.items():
            case = _dict(case)
            identity = _str(_dict(case.get("value")).get("auth_identity"))
            parent = _str(case.get("parent_id"))
            if not identity or parent not in cases \
                    or identity == _str(_dict(_dict(cases[parent]).get("value")).get("auth_identity")):
                continue
            if not (_lists(checks.get(parent), PEER_CHECK) or _lists(checks.get(case_id), PEER_CHECK)):
                continue
            status = _status(_dict(_dict(interactions.get(case_id)).get("response")).get("status_code"))
            if status is None:
                continue                                           # a request with no recorded answer was not really sent as far as the run says
            self.sent += 1
            self.served += 1 if 200 <= status < 300 else 0
            self.peers_limited += 1 if status == RATE_LIMITED else 0

    def to_json(self) -> Dict[str, Any]:
        share = round(self.limited / self.total, 4) if self.total else None
        peers = {"sent": self.sent, "served": self.served, "rate_limited": self.peers_limited} if self.sent else None
        out: Dict[str, Any] = {"total": self.total, "by_class": dict(sorted(self.by_class.items())), "rate_limited": self.limited,
                               "rate_limited_share": share, "peers": peers}
        if peers is None:
            out["peers_note"] = "not recorded: no case of the run's NDJSON carries a peer identity, so the cross-role requests cannot be counted"
        return out


def _lists(items: object, name: str) -> bool:
    """Whether a list of check entries holds one called `name`."""
    return any(isinstance(item, dict) and item.get("name") == name for item in _list(items))


def coverage_of(answers: Dict[str, Any]) -> str:
    """`full` or `reduced`: `reduced` when `REDUCED_SHARE` or more of the answers were 429, and when the run recorded no answer at
    all (nothing says its passes were real)."""
    share = answers.get("rate_limited_share")
    return "reduced" if share is None or share >= REDUCED_SHARE else "full"


def coverage_warning(answers: Dict[str, Any]) -> str:
    """The line for standard error when a result is `reduced`."""
    if answers.get("rate_limited_share") is None:
        return "coverage is reduced: the run recorded no answer, so nothing says that its passes were real"
    return ("coverage is reduced: %d of %d answers (%.0f%%) were HTTP 429, so a check that passed on one never reached the code under "
            "test; run again with a lower rate or a second key" % (answers["rate_limited"], answers["total"],
                                                                  100 * answers["rate_limited_share"]))


def replay_verdict(answers: Dict[str, Any], failed: bool) -> Dict[str, Any]:
    """What one seeded replay says: `{"verdict", "counts_as_attempt", "failure_recorded"}`. At `INCONCLUSIVE_SHARE` of 429 or more
    the verdict is `inconclusive: rate limited` and the run is no attempt (a replay that did not fail may only have been refused;
    one that did is still evidence, reported in `failure_recorded`); a run that recorded no answer at all (share `None`: the
    connection was refused, or the run was cut before any response) tested nothing and is `inconclusive: no answer recorded`, no
    attempt either; otherwise it is `reproduced` when a check failed again, else `not reproduced`, and it counts."""
    share = answers.get("rate_limited_share")
    if share is None:
        return {"verdict": "inconclusive: no answer recorded", "counts_as_attempt": False, "failure_recorded": failed}
    if share >= INCONCLUSIVE_SHARE:
        return {"verdict": "inconclusive: rate limited", "counts_as_attempt": False, "failure_recorded": failed}
    return {"verdict": "reproduced" if failed else "not reproduced", "counts_as_attempt": True, "failure_recorded": failed}


def _declared_responses(folder: Path) -> Tuple[Optional[Dict[str, frozenset]], str]:
    """`(route -> status keys, state)` from the OpenAPI document the run recorded in its tool folder (`openapi.json`, written by
    `api_cmd.py schemathesis` for a JSON spec of the project). `state` is `read`, `not recorded` (no such file: a YAML spec or a
    target-served one is not copied) or `unreadable` (not a regular file, too big, too deep or not JSON): then nothing is declared."""
    handle = _open_regular(Path(folder) / OPENAPI_DOCUMENT)
    if handle is None:
        try:
            return None, "unreadable" if importkit.present(Path(folder) / OPENAPI_DOCUMENT) else "not recorded"
        except importkit.Skip:
            return None, "unreadable"                 # a folder that cannot be searched says nothing about what it holds
    try:
        with handle:
            data = handle.read(LIMITS["spec_bytes"] + 1)
        if len(data) > LIMITS["spec_bytes"]:
            return None, "unreadable"
        document = loads_bounded(data.decode("utf-8"), LIMITS["depth"])
    except (OSError, ValueError, RecursionError):
        return None, "unreadable"
    declared: Dict[str, frozenset] = {}
    for path, item in list(_dict(_dict(document).get("paths")).items())[:LIMITS["nodes"] // 100]:
        for method, operation in _dict(item).items():
            route = _route(method, path) if isinstance(method, str) else None
            if route is not None:
                declared[route] = frozenset(str(key).upper() for key in _dict(_dict(operation).get("responses")))
    return declared, "read"


class _Schemathesis:
    def __init__(self, builder: _Builder) -> None:
        self.builder = builder
        self.seed: Optional[int] = None
        self.skipped = 0
        self.files = 0
        self.answers = _Answers()
        self.unmapped: Dict[str, int] = {}
        self.declared: Optional[Dict[str, frozenset]] = None     # route -> the status keys the run's OpenAPI document lists
        self.declared_hits: set = set()                           # (route, status) of the 5xx answers the document declares
        self.groups: Dict[Tuple[str, str], Dict[str, Any]] = {}   # (method, status class) of an undocumented method -> its candidate's key, the paths and the statuses seen

    def read(self, path: Path) -> None:
        handle = _open_regular(path)
        if handle is None:
            self.skipped += 1
            return
        self.files += 1
        total = 0
        with handle:
            while True:
                chunk = handle.readline(LIMITS["line_bytes"] + 1)
                if not chunk:
                    return
                total += len(chunk)
                if total > LIMITS["ndjson_bytes"]:
                    self.skipped += 1
                    return
                if len(chunk) > LIMITS["line_bytes"] and not chunk.endswith(b"\n"):
                    self.skipped += 1
                    while chunk and not chunk.endswith(b"\n"):          # drop the rest of the line, a block at a time
                        chunk = handle.readline(LIMITS["line_bytes"])
                        total += len(chunk)
                    continue
                if not chunk.strip():
                    continue
                try:
                    obj = loads_bounded(chunk.decode("utf-8"), LIMITS["depth"])
                    self.walk(obj)
                except (ValueError, RecursionError, _Skip):
                    self.skipped += 1

    def initialize(self, root: object) -> None:
        """The seed of the run: the `seed` of the `Initialize` event and of no other event (a later event, or an object nested in
        one, that carries a `seed` of its own would otherwise replace it and give a replay the wrong `--seed`)."""
        event = root.get("Initialize") if isinstance(root, dict) else None
        seed = _int(event.get("seed")) if isinstance(event, dict) else None
        if seed is not None and 0 <= seed < 2 ** 63:
            self.seed = seed

    def walk(self, root: object) -> None:
        self.initialize(root)
        handled: set = set()
        stack: List[Tuple[Any, Any]] = [(root, None)]
        visited = 0
        while stack:
            node, link = stack.pop()
            visited += 1
            if visited > LIMITS["nodes"]:
                raise _Skip("too many nodes")
            if isinstance(node, dict):
                if isinstance(node.get("interactions"), dict):
                    self.answers.recorder(node)
                checks = node.get("checks")
                if isinstance(checks, dict):
                    for case_id, items in checks.items():
                        for item in _list(items)[:LIMITS["checks_per_case"]]:
                            if isinstance(item, dict):
                                handled.add(id(item))
                                if _failed(item):
                                    self.check(item, case_id if isinstance(case_id, str) else "", node, link)
                                elif item.get("status") in FAILED and isinstance(item.get("name"), str):
                                    self.no_oracle(item["name"])
                if id(node) not in handled and _failed(node):
                    self.check(node, "", _nearest(link, "interactions", "cases"), link)
                inner = (node, link)
                for value in reversed(list(node.values())):
                    if isinstance(value, (dict, list)):
                        stack.append((value, inner))
            elif isinstance(node, list):
                for value in reversed(node):
                    if isinstance(value, (dict, list)):
                        stack.append((value, link))

    def is_declared(self, route: str, status: int) -> bool:
        """Whether the run's OpenAPI document lists this status for the route, as the code or as `5XX`: a failure the contract
        declares is no bug. `default` declares nothing (it says "any other answer", 5xx included or not). False without a document."""
        keys = (self.declared or {}).get(route)
        return keys is not None and (str(status) in keys or "5XX" in keys)

    def no_oracle(self, name: str) -> None:
        """A failed check that no oracle reads: counted by name (at most `unmapped_names` names, the rest under `other`), and in
        `skipped`, never a candidate."""
        key = name if _NAME.fullmatch(name) else "other"
        if key not in self.unmapped and len(self.unmapped) >= LIMITS["unmapped_names"]:
            key = "other"
        self.unmapped[key] = self.unmapped.get(key, 0) + 1
        self.skipped += 1

    def check(self, check: Dict[str, Any], case_id: str, scope: Optional[Dict[str, Any]], link: Any) -> None:
        oracle = CHECK_ORACLES[check["name"]]
        failure = _dict(_dict(check.get("failure_info")).get("failure")) or _dict(check.get("failure"))
        scope = scope or {}
        cases, interactions = _dict(scope.get("cases")), _dict(scope.get("interactions"))
        failing = _str(failure.get("case_id")) or case_id            # BOLA: the peer's request is the failing one
        case = _dict(_dict(cases.get(failing)).get("value")) or _dict(_dict(cases.get(case_id)).get("value"))
        route = _route_of_label(check.get("label")) or _route_of_label(failure.get("operation")) \
            or _route(case.get("method"), case.get("path")) or _route_of_label(scope.get("label")) \
            or next((r for r in (_route_of_label(x) for x in _labels_up(link)) if r), None)
        if route is None:
            self.skipped += 1
            return
        request = _dict(check.get("request")) or _dict(_dict(interactions.get(failing)).get("request")) \
            or _dict(_dict(interactions.get(case_id)).get("request"))
        response = _dict(check.get("response")) or _dict(_dict(interactions.get(failing)).get("response")) \
            or _dict(_dict(interactions.get(case_id)).get("response"))
        status = _status(response.get("status_code"))
        message = _clip(check.get("message") or failure.get("message") or failure.get("title") or "")
        method = route.split(" ", 1)[0]
        operation = None
        if oracle == "http-5xx":
            # the failing request, not the operation: a run that tests `GET /p` also sends other methods to it (TRACE, OPTIONS)
            actual = (_str(request.get("method")) or _str(case.get("method"))).upper()
            if actual in HTTP_METHODS and actual != method:
                operation, route, method = route, "%s %s" % (actual, route.split(" ", 1)[1]), actual
            if status is not None and 500 <= status <= 599 and self.is_declared(route, status):
                self.declared_hits.add((route, status))
                return
        uri = _good_uri(request.get("uri", request.get("url")))
        kind = "security" if oracle in SECURITY_CWE else "bug"
        where = "HTTP %s" % status if status is not None else "a response"
        proof = None
        if kind == "security":
            proof = {"check": {"name": check["name"], "status": _clip(check.get("status"), 20),
                               "failure": {k: failure.get(k) for k in ("type", "code", "operation", "title", "message",
                                                                       "case_id", "severity")}},
                     "case": {k: case.get(k) for k in ("id", "method", "path", "auth_identity")},
                     "request": {"method": request.get("method"), "uri": request.get("uri", request.get("url")),
                                 "header_names": _header_names(request.get("headers"))},
                     "response": {"status_code": status, "header_names": _header_names(response.get("headers")),
                                  "content": _content_text(response.get("content"))}}
        # the peer that was served is the identity of the failing case, named by the failure itself: without `failure.case_id`
        # the case is the owner's own, and a replay as the owner would always get its 2xx and always "reproduce"
        identity = _str(case.get("auth_identity")) if _str(failure.get("case_id")) else ""
        actor = {"actor": identity} if oracle == "bola" and _ROLE.fullmatch(identity) else None
        signature, severity, group = "%s|%s|%s" % (oracle, route, _status_class(status)), SEVERITY[oracle], None
        # the identity of a peer (a case sent as another role than the run's own) is part of the group: two roles that hit the same undocumented method are two causes
        # to look at, with their own id (the run's own role is in every id already, so it adds nothing)
        who = _str(case.get("auth_identity"))
        who = who if _ROLE.fullmatch(who) and who != (self.builder.invocation.get("role") or "") else ""
        if operation is not None:
            # a method the spec does not document (TRACE, OPTIONS) that the router answers the same way on every path is one cause, not
            # one candidate per path: keyed by the method and the status class, the first path names the route
            group = (method, _status_class(status), who)
            path = route.split(" ", 1)[1]
            known = self.groups.get(group)
            if known is not None:
                self.builder.fold()
                if len(known["paths"]) < MAX_CANDIDATES:
                    known["paths"].add(path)
                known["statuses"].add(status)
                return
            signature = "%s|%s *|%s%s" % (oracle, method, _status_class(status), "|as=" + who if who else "")
            severity = _grouped_severity({status})
        self.builder.add(
            oracle=oracle, route=route, signature=signature, kind=kind,
            severity=severity, title="%s: %s" % (oracle, route)[:TITLE_CHARS], rule_id=check["name"],
            expected=EXPECTED[oracle], actual=_clip("%s from %s%s" % (where, route, ": " + message if message else "")),
            cwe=SECURITY_CWE.get(oracle), uri=uri, method=method, seed=self.seed, proof=proof,
            extra={**(actor or {}), **({"operation": operation} if operation else {})} or None)
        if group is not None and (oracle, route, signature) in self.builder.found:
            self.groups[group] = {"key": (oracle, route, signature), "paths": {route.split(" ", 1)[1]}, "statuses": {status}}

    def finish(self) -> None:
        """After the last line: name the paths each grouped candidate stands for (`grouped_paths`, and a closing `; same answer for N other paths`), and
        rate it `low` when every answer was 501, the standard answer for a method the server does not know, and `high` as soon as one was not."""
        for group in self.groups.values():
            fields = self.builder.found[group["key"]]
            others = len(group["paths"]) - 1
            fields["grouped_paths"] = len(group["paths"])
            fields["severity"] = _grouped_severity(group["statuses"])
            if others > 0:
                tail = "; same answer for %d other path%s" % (others, "" if others == 1 else "s")
                fields["actual"] = _clip(fields["actual"], TEXT_CHARS - len(tail)) + tail


def _grouped_severity(statuses: "set[Optional[int]]") -> str:
    return "low" if statuses == {501} else SEVERITY["http-5xx"]


# ---------------------------------------------------------------- CATS

def _cats_security(fuzzer: str) -> Tuple[str, str, Optional[str]]:
    """`(kind, severity, cwe)` of an error of this fuzzer."""
    if "BypassAuthentication" in fuzzer:
        return "security", "high", "CWE-287"
    if "SecurityHeaders" in fuzzer:
        return "security", "low", "CWE-693"
    return "bug", "medium", None


def _cats_case(builder: _Builder, document: Dict[str, Any]) -> bool:
    result = _str(document.get("result")).lower()
    if result not in ("error", "warn"):
        return True
    fuzzer = _str(document.get("fuzzer"))
    if _NAME.fullmatch(fuzzer) is None:
        return False
    request, response = _dict(document.get("request")), _dict(document.get("response"))
    method = _str(request.get("httpMethod")).upper()
    if method not in HTTP_METHODS:
        method = _str(response.get("httpMethod")).upper()
    url = request.get("url") if isinstance(request.get("url"), str) else document.get("fullRequestPath")
    path = next((p for p in (document.get("contractPath"), document.get("path")) if isinstance(p, str)
                 and p.startswith("/")), None)
    if path is None and isinstance(url, str) and "://" in url:
        path = urlsplit(url).path or "/"
    route = _route(method, path)
    if route is None:
        return False
    code = _status(response.get("responseCode"))
    kind, severity, cwe = _cats_security(fuzzer) if result == "error" else ("observation", "info", None)
    reason, details = _clip(document.get("resultReason"), 120), _clip(document.get("resultDetails"))
    proof = None
    if kind == "security":
        proof = {"scenario": _clip(document.get("scenario")), "expected": _clip(document.get("expectedResult")),
                 "result": result, "reason": reason, "details": details, "fuzzer": fuzzer,
                 "request": {"method": method, "url": url, "header_names": _header_names(request.get("headers")),
                             "payload": _clip(request.get("payload"), EVIDENCE_TEXT)},
                 "response": {"status_code": code, "header_names": _header_names(response.get("headers")),
                              "content": _content_text(response.get("jsonBody"))}}
    builder.add(
        oracle="cats", route=route, signature="%s|%s|%s" % (fuzzer, route, _status_class(code)), kind=kind,
        severity=severity, title="cats %s: %s" % (fuzzer, route)[:TITLE_CHARS], rule_id=fuzzer,
        expected=_clip(document.get("expectedResult")) or "the response the contract describes",
        actual=_clip("%s%s%s" % ("HTTP %d: " % code if code is not None else "", reason, ": " + details if details else "")),
        cwe=cwe, uri=_good_uri(url), method=method, proof=proof)
    return True


def _read_cats(builder: _Builder, folder: Path) -> Tuple[int, int]:
    files, skipped = _files(folder, _CATS_FILE)
    if len(files) > LIMITS["cats_files"]:
        skipped += len(files) - LIMITS["cats_files"]
        files = files[:LIMITS["cats_files"]]
    read = 0
    for path in files:
        try:
            document = read_bounded_json(path, LIMITS["cats_bytes"], LIMITS["depth"])
        except (ValueError, OSError, RecursionError):
            skipped += 1
            continue
        read += 1
        if not isinstance(document, dict) or not _cats_case(builder, document):
            skipped += 1
    return read, skipped


# ---------------------------------------------------------------- Hurl

def _read_hurl(builder: _Builder, folder: Path, run_root: Path) -> Tuple[int, int]:
    project_paths = _project_paths(builder.invocation)
    path = folder / "report.json"
    if not _regular(path):
        try:
            return 0, 1 if importkit.present(path) else 0                # a report that cannot be checked is a skipped file, not an absent one
        except importkit.Skip:
            return 0, 1
    try:
        document = read_bounded_json(path, LIMITS["hurl_bytes"], LIMITS["depth"])
    except (ValueError, OSError, RecursionError):
        return 0, 1
    if not isinstance(document, list):
        return 0, 1
    skipped = 0
    for result in document[:LIMITS["hurl_files"]]:
        result = _dict(result)
        name = _FILE_CHARS.sub("_", _str(result.get("filename")).replace("\\", "/").rsplit("/", 1)[-1])[:100]
        if not name.strip("."):
            skipped += 1
            continue
        source = _hurl_source(folder, run_root, name)
        for entry in _list(result.get("entries"))[:LIMITS["hurl_entries"]]:
            entry = _dict(entry)
            call = _dict(_list(entry.get("calls"))[-1]) if _list(entry.get("calls")) else {}
            request = _dict(call.get("request"))
            method = _str(request.get("method")).upper()
            url = request.get("url")
            route = None
            if method in HTTP_METHODS and isinstance(url, str):
                try:
                    route = _route(method, urlsplit(url).path or "/")
                except ValueError:
                    route = None
            for assertion in _list(entry.get("asserts")):
                assertion = _dict(assertion)
                line = _int(assertion.get("line"))
                if assertion.get("success") is not False or line is None or line < 1:
                    continue
                signature = "%s:%d" % (project_paths.get(name, name), line)
                message = _clip(assertion.get("message") or "an assert failed")
                builder.add(
                    oracle="hurl-assert", route=route or "UNKNOWN /", signature=signature, kind="bug",
                    severity=SEVERITY["hurl-assert"], title="hurl-assert: %s (%s)" % (route or "UNKNOWN /", signature),
                    expected="every assert of the entry holds", actual=message, uri=_good_uri(url),
                    method=method if method in HTTP_METHODS else None, file=name, line=line, source=source,
                    proof=_hurl_proof(folder, method, url, _dict(call.get("response")), line, assertion.get("message")))
    return 1, skipped


def _hurl_proof(folder: Path, method: str, url: object, response: Dict[str, Any], line: int, message: object) -> Dict[str, Any]:
    """The evidence of a failed assert: the request's method, path and query (never the host or a header), the response's status, header names and a masked
    excerpt of the stored body, and the assert's own message. A credential in the query is its `{{token}}` reference; every text passes the masker."""
    proof: Dict[str, Any] = {}
    if method in HTTP_METHODS and isinstance(url, str) and len(url) <= 2000:
        try:
            parts = urlsplit(url)
        except ValueError:
            parts = None
        if parts is not None:
            target = _query_references((parts.path or "/") + ("?" + parts.query if parts.query else ""))
            proof["request"] = {"method": method, "path": _clip(target, 400)}
    if response:
        proof["response"] = {"status_code": _status(response.get("status")), "header_names": _header_names(response.get("headers")),
                             "content": _stored_body(folder, response.get("body"))}
    proof["assert"] = {"line": line, "message": _clip(message or "an assert failed", EVIDENCE_TEXT)}
    return proof


def _project_paths(invocation: Dict[str, Any]) -> Dict[str, str]:
    """`{file name: project path}` from the `spec` and `paths` lists of a Hurl `invocation.json` (parallel lists), for the
    entries whose path is a plain relative project path. Two flow files of one name in different folders have different
    paths, so the signature, and with it the candidate id, keeps them apart; a folder with no `paths` falls back to the name."""
    names, found = invocation.get("spec"), invocation.get("paths")
    if not isinstance(names, list) or not isinstance(found, list) or len(names) != len(found):
        return {}
    out: Dict[str, str] = {}
    for name, where in zip(names, found):
        if isinstance(name, str) and isinstance(where, str) and (where == name or where.endswith("/" + name)) \
                and _PROJECT_PATH.fullmatch(where) \
                and ".." not in where.split("/"):
            out[_FILE_CHARS.sub("_", name)[:100]] = where
    return out


def _hurl_source(folder: Path, run_root: Path, name: str) -> Optional[str]:
    """The path, relative to the run, of the checked input a Hurl run executed; None when it is not there."""
    copy = folder / "in" / name
    if not _regular(copy):
        return None
    try:
        return str(copy.resolve().relative_to(run_root))
    except ValueError:
        return None


def _stored_bytes(folder: Path, name: object, limit: int) -> Optional[bytes]:
    """The first `limit` bytes of the response body that Hurl stored under `folder`, or None when `name` names no regular file inside
    `folder` (an absolute name, a `..`, a link and a missing file are all refused)."""
    if not isinstance(name, str) or not name or len(name) > 300 or name.startswith("/") or ".." in name.split("/") \
            or _has_control(name):
        return None
    handle = _open_regular(Path(folder) / name)
    if handle is None:
        return None
    with handle:
        data = handle.read(limit)
    try:
        inside = (Path(folder) / name).resolve().relative_to(Path(folder).resolve())
    except ValueError:
        return None
    return data if inside.parts else None


def _stored_body(folder: Path, name: object) -> str:
    """A masked excerpt (`EVIDENCE_TEXT` characters) of the response body that Hurl stored under `folder`, or "" when it names
    no regular file inside `folder` (an absolute name, a `..`, a link and a missing file are all ignored)."""
    data = _stored_bytes(folder, name, EVIDENCE_TEXT * 4)
    return "" if data is None else _content_text(data.decode("utf-8", "replace"))


def _last_response(folder: Path) -> Optional[Dict[str, Any]]:
    """The response object of the last request of a Hurl run folder (`report.json`) that has a status, or None (no report, an unreadable
    one, or no response: a refused connection)."""
    path = Path(folder) / "report.json"
    if not _regular(path):
        return None
    try:
        document = read_bounded_json(path, LIMITS["hurl_bytes"], LIMITS["depth"])
    except (ValueError, OSError, RecursionError):
        return None
    for result in reversed(_list(document)[:LIMITS["hurl_files"]]):
        for entry in reversed(_list(_dict(result).get("entries"))[:LIMITS["hurl_entries"]]):
            calls = _list(_dict(entry).get("calls"))
            response = _dict(_dict(calls[-1]).get("response")) if calls else {}
            if _status(response.get("status")) is not None:
                return response
    return None


def _hurl_report(folder: Path) -> Optional[List[Any]]:
    """The parsed `report.json` of a Hurl run folder (a list), or None when there is none, it is no regular file, is too big or deep, or is no list."""
    path = Path(folder) / "report.json"
    if not _regular(path):
        return None
    try:
        document = read_bounded_json(path, LIMITS["hurl_bytes"], LIMITS["depth"])
    except (ValueError, OSError, RecursionError):
        return None
    return document if isinstance(document, list) else None


def hurl_counts(folder: Path) -> Dict[str, Optional[int]]:
    """How far a Hurl run got, from its `report.json`: `files` (results), `requests` (entries, one per request line), `asserts` and `asserts_failed`, with the same bounds as
    the candidate reader. All four are None when the folder holds no readable report (a parse error leaves none), so a run that stopped early is never read as a run of zero."""
    document = _hurl_report(folder)
    if document is None:
        return {"files": None, "requests": None, "asserts": None, "asserts_failed": None}
    files = requests = asserts = failed = 0
    for result in document[:LIMITS["hurl_files"]]:
        if not isinstance(result, dict):
            continue
        files += 1
        for entry in _list(result.get("entries"))[:LIMITS["hurl_entries"]]:
            requests += 1
            for assertion in _list(_dict(entry).get("asserts"))[:LIMITS["hurl_entries"]]:
                asserts += 1
                failed += 1 if _dict(assertion).get("success") is False else 0
    return {"files": files, "requests": requests, "asserts": asserts, "asserts_failed": failed}


def record_hurl_failure(folder: Path, names: Sequence[str], message: str) -> bool:
    """Leave a record of a Hurl run that ended before it wrote a report (a parse error, exit 2): a `report.json` in Hurl's own shape with one failed result per input
    file in `names` (`status` `error`, the scrubbed `message`, no entries), so the run has a result file that names what failed and the readers (`hurl_counts`, the candidate
    reader, `codify`) see a file that did not pass. An existing report is never replaced. True when the record was written."""
    path = Path(folder) / "report.json"
    try:
        if importkit.present(path):                                  # a result that cannot be told apart from none is not replaced either (Skip is caught below)
            return False
        results = [{"filename": "/in/" + name, "success": False, "status": "error", "message": _clip(message, EVIDENCE_TEXT),
                    "entries": [], "time": 0, "cookies": []} for name in list(names)[:LIMITS["hurl_files"]]]
        write_json_atomic(path, results)
    except (OSError, importkit.Skip):
        return False
    return True


def hurl_response(folder: Path) -> Dict[str, Any]:
    """`{"status": int or None, "excerpt": text}` for the last request of a Hurl run folder (`report.json` and its stored body):
    the response status, and a masked excerpt of at most `EVIDENCE_TEXT` characters of the body. `status` is None when the
    report is missing, unreadable or holds no response (a refused connection), and the excerpt is then empty. The excerpt is
    scrubbed of the project's secret values, so call this inside `secrets_scrub.active(root)`."""
    response = _last_response(folder)
    if response is None:
        return {"status": None, "excerpt": ""}
    return {"status": _status(response.get("status")), "excerpt": _stored_body(folder, response.get("body"))}


LOGIN_BODY_BYTES = 256 * 1024


def hurl_answer(folder: Path) -> Dict[str, Any]:
    """`{"status": int or None, "body": text}` for the last request of a Hurl run folder: the status and the RAW stored response body (at most
    `LOGIN_BODY_BYTES`, never masked). Only `api_cmd.py login` calls it, to read the token the app answered with before the folder is scrubbed;
    the caller keeps nothing of the body but the token it validates, and prints nothing of it."""
    response = _last_response(folder)
    if response is None:
        return {"status": None, "body": ""}
    data = _stored_bytes(folder, response.get("body"), LOGIN_BODY_BYTES)
    return {"status": _status(response.get("status")), "body": "" if data is None else data.decode("utf-8", "replace")}


def _beside_inside(folder: Path, target: Path) -> bool:
    """Whether the folder that holds `target` really is `folder` or below it (every link on the way resolved), so that unlinking `target` can
    touch nothing outside `folder`. `target` itself is never followed."""
    try:
        Path(os.path.realpath(str(target.parent))).relative_to(os.path.realpath(str(folder)))
    except (ValueError, OSError):
        return False
    return True


def _still_there(path: Path) -> bool:
    """Whether `path` (a link itself, never followed) is there; an error that is not "no such file" reads as there, so a clean-up that cannot look fails closed.
    A report body name that is a directory reads as "left" too: deliberate, fail closed (a folder in that place is not a file this clean-up wrote, and it is not for it to look inside)."""
    try:
        os.lstat(str(path))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


class NotCleaned(OSError):
    """`reduce_to_status` could not leave the status line only: `report.json` (with the response headers) or a stored body is still in the folder.
    The message names how many files, never one of their names or a byte of them."""


def _drop_stored_bodies(folder: Path) -> Tuple[int, List[str]]:
    """`drop_stored_bodies` and the names (inside `folder`) that are still there afterwards, whatever the reason: an error on a file is not
    an answer to "is it gone?", looking is."""
    folder = Path(folder)
    names = set()
    path = folder / "report.json"
    if _regular(path):
        try:
            document = read_bounded_json(path, LIMITS["hurl_bytes"], LIMITS["depth"])
        except (ValueError, OSError, RecursionError):
            document = []
        for result in _list(document)[:LIMITS["hurl_files"]]:
            for entry in _list(_dict(result).get("entries"))[:LIMITS["hurl_entries"]]:
                for call in _list(_dict(entry).get("calls"))[:LIMITS["hurl_entries"]]:
                    for side in ("request", "response"):
                        name = _dict(_dict(call).get(side)).get("body")
                        if isinstance(name, str) and name and len(name) <= 300 and not name.startswith("/") and ".." not in name.split("/") \
                                and not _has_control(name):
                            names.add(name)
    store = folder / "store"
    removed = 0
    try:
        if store.is_symlink():
            store.unlink()                                          # the link itself; what it points at is not ours
        elif store.is_dir():
            names.update("store/" + e.name for e in os.scandir(str(store)))
    except OSError:
        pass
    left = ["store"] if store.is_symlink() else []
    for name in sorted(names):
        target = folder / name
        if name != "report.json" and _beside_inside(folder, target):
            try:
                target.unlink()                                      # no look first: a file that vanishes between a look and the removal is still gone (a link goes itself, a folder stays and is reported below)
                removed += 1
            except OSError:
                pass
        if name != "report.json" and _beside_inside(folder, target) and _still_there(target):
            left.append(name)
    try:
        store.rmdir()
    except OSError:
        pass
    return removed, left


def drop_stored_bodies(folder: Path) -> int:
    """Delete the response bodies Hurl stored under `folder`: the files `report.json` points at (any call, request or response) and the files
    of its `store/` folder, then `store/` itself when it is empty (a `store` that is a link is removed as a link, never followed). Nothing is
    touched unless the folder that holds it resolves to `folder` or below. `report.json` is left as it is (see `reduce_to_status`). Only
    `api_cmd.py login` calls it: a 2xx body may hold a live credential under a key nobody can name (`jwt`, a refresh token), which the scrub's
    shapes do not hide, so it must not stay under `api/` for `remote.py pull` to copy. Returns how many files were removed; an error on one
    file is ignored here (`reduce_to_status` checks that nothing is left)."""
    return _drop_stored_bodies(folder)[0]


def _status_line(status: int) -> str:
    return json.dumps([{"entries": [{"calls": [{"response": {"status": status}}]}]}]) + "\n"


def reduce_to_status(folder: Path, status: Optional[int]) -> None:
    """Leave the status line of a login's own folder and nothing else of the app's answer: the stored bodies are deleted (`drop_stored_bodies`) and
    `report.json` is rewritten to the one status (Hurl's report also records the response headers, so a `Set-Cookie` or `X-Auth-Token` with a
    session token would stay), or removed when the run got no response. Only `api_cmd.py login` calls it, on every path.

    It fails closed: it looks at the folder afterwards, and raises `NotCleaned` when a stored body is still there or `report.json` is not
    the status line (or still there when there is no status), whatever the reason (a permission error, a patched file system)."""
    folder = Path(folder)
    _removed, left = _drop_stored_bodies(folder)
    path = folder / "report.json"
    try:
        if status is None:
            if path.is_symlink() or path.exists():
                path.unlink()
        else:
            if path.is_symlink():
                path.unlink()
            _write_text(path, _status_line(status))
    except (OSError, ValueError):
        try:
            path.unlink()                                           # a status line that cannot be written is better missing than the answer's headers
        except OSError:
            pass
    try:
        if _still_there(path):
            if status is None or path.is_symlink() or path.read_text(encoding="utf-8") != _status_line(status):
                left.append("report.json")
    except (OSError, ValueError):
        left.append("report.json")
    if left:
        raise NotCleaned("%d file%s of the login folder still hold%s the app's answer" % (len(left), "" if len(left) == 1 else "s", "s" if len(left) == 1 else ""))


# ---------------------------------------------------------------- invocation.json

def _plain(value: object, limit: int = 300) -> Optional[str]:
    if not isinstance(value, str) or not value or len(value) > limit or _has_control(value):
        return None
    return value


def _invocation(folder: Path) -> Dict[str, Any]:
    """The names `invocation.json` records, validated: a key whose value is not plain text is left out."""
    path = folder / "invocation.json"
    if not _regular(path):
        return {}
    try:
        document = _dict(read_bounded_json(path, LIMITS["invocation_bytes"], 16))
    except (ValueError, OSError, RecursionError):
        return {}
    out: Dict[str, Any] = {}
    for key in ("tool", "service", "spec_path", "role", "target", "cls"):
        text = _plain(document.get(key))
        if text is not None:
            out[key] = text
    if document.get("spec_kind") == SPEC_KIND_DRAFTED:
        out["spec_kind"] = SPEC_KIND_DRAFTED
    spec = document.get("spec")
    if isinstance(spec, list):
        names = [_plain(x) for x in spec[:100]]
        if all(n is not None for n in names):
            out["spec"] = names
        located = document.get("paths")
        if isinstance(located, list) and len(located) == len(spec):
            where = [_plain(x) for x in located[:100]]
            if all(w is not None for w in where):
                out["paths"] = where
    elif _plain(spec) is not None:
        out["spec"] = spec
    peers = document.get("peers")
    if isinstance(peers, list):
        roles = [_plain(p, 63) for p in peers[:20]]
        if all(r is not None for r in roles):
            out["peers"] = roles
    port = document.get("port")
    if _int(port) is not None and 0 < port < 65536:
        out["port"] = port
    elif isinstance(port, str) and port.isascii() and port.isdigit() and 0 < int(port) < 65536:
        out["port"] = int(port)
    return out


# ---------------------------------------------------------------- public: candidates

def candidates(tool: str, folder: Path, *, run_dir: Path) -> dict:
    """The candidates of one tool folder: `{candidates, skipped, files, over_limit}`.

    `skipped` counts what was not read: a line or file that is too big, nested too deep, not UTF-8 JSON or not the
    expected shape, a symlink or special file under a name the tool uses, and a check or case with no usable route.
    `files` is the number of input files that were opened, `over_limit` the candidates beyond `MAX_CANDIDATES`.
    ValueError for an unknown tool or a folder outside `<run>/api/`."""
    if tool not in TOOLS:
        raise ValueError("tool must be one of %s" % ", ".join(TOOLS))
    run_dir = Path(run_dir)
    real = _inside_api(folder, run_dir)
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        return _candidates(tool, real, run_dir)


def _candidates(tool: str, real: Path, run_dir: Path) -> dict:
    builder = _Builder(tool, run_dir, _invocation(real))
    skipped = 0
    opened = 0
    extra: Dict[str, Any] = {}
    if tool == "schemathesis":
        reader = _Schemathesis(builder)
        reader.declared, document = _declared_responses(real)
        names, skipped = _files(real, _NDJSON_FILE)
        for path in names:
            reader.read(path)
        reader.finish()
        skipped += reader.skipped
        opened = reader.files
        answers = reader.answers.to_json()
        extra = {"answers": answers, "coverage": coverage_of(answers), "unmapped_checks": dict(sorted(reader.unmapped.items())),
                 "declared_5xx": len(reader.declared_hits), "openapi_document": document}
    elif tool == "cats":
        opened, skipped = _read_cats(builder, real)
    else:
        opened, skipped = _read_hurl(builder, real, run_dir.resolve())
    built = builder.build()
    if builder.drafted:
        extra = {"spec": SPEC_KIND_DRAFTED, **extra}
    return {"candidates": built, "skipped": skipped + builder.invalid, "files": opened, "over_limit": builder.over,
            "folding": builder.folding(FOLD_KEYS[tool]), **extra}


def answer_tally(folder: Path) -> Optional[Dict[str, Any]]:
    """`{"answers", "coverage", "failed"}` read from the NDJSON files of one Schemathesis tool folder, or None when it holds none that
    can be read. `failed` is whether any check of an oracle failed. The same reader as `candidates`, with nothing written, for the
    command that runs the tool: call it inside `secrets_scrub.active`."""
    reader = _Schemathesis(_Builder("schemathesis", Path(folder), {}))
    reader.declared, _state = _declared_responses(Path(folder))
    names, _skipped = _files(Path(folder), _NDJSON_FILE)
    for path in names:
        reader.read(path)
    if reader.files == 0:
        return None
    answers = reader.answers.to_json()
    return {"answers": answers, "coverage": coverage_of(answers), "failed": bool(reader.builder.found)}


# ---------------------------------------------------------------- public: replay

def _need_text(value: object, what: str, limit: int = 400) -> str:
    """Plain one-line text that cannot be mistaken for an option; ValueError otherwise."""
    if not isinstance(value, str) or not value or len(value) > limit or _has_control(value) or value.startswith("-"):
        raise ValueError("%s is not usable text" % what)
    return value


def _target(candidate: Dict[str, Any]) -> Tuple[str, str]:
    """`(method, path and query)` of the request a replay sends; the host is never kept."""
    location = _dict(candidate.get("location"))
    route = _need_text(candidate.get("route"), "route")
    found = _LABEL.fullmatch(route)
    if found is None or found.group(1) not in HTTP_METHODS:
        raise ValueError("route is not 'METHOD /path'")
    method = location.get("method", found.group(1))
    if method not in HTTP_METHODS:
        raise ValueError("method is not one of %s" % ", ".join(HTTP_METHODS))
    uri = location.get("uri")
    if not isinstance(uri, str) or not uri or len(uri) > 2000:
        raise ValueError("the candidate holds no request URL to repeat")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri):         # urlsplit would silently drop \t \r \n
        raise ValueError("the request URL holds white space or a control character")
    try:
        parts = urlsplit(uri)
    except ValueError:
        raise ValueError("the request URL is not a URL") from None
    target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    if "***" in target:
        raise ValueError("the request URL holds a masked value (***): a replay cannot send it")
    plain = _TOKEN_QUERY_VALUE.sub("=x", target)              # a whole query value may be the role's token reference
    if (_URL_TARGET.fullmatch(plain) is None or not plain.startswith("/") or "{{" in plain or "}}" in plain
            or "{" in plain or "}" in plain):
        raise ValueError("the request path or query holds a character a replay does not carry")
    return method, target


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ValueError("the replay folder is a symlink")
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _replay_hurl(candidate: Dict[str, Any], cid: str, run_dir: Path) -> dict:
    oracle = candidate["oracle"]
    if oracle == "hurl-assert":
        text = _hurl_original(candidate, run_dir)
    else:
        method, target = _target(candidate)
        lines = ["%s {{base_url}}%s" % (method, target)]
        if oracle == "bola":
            lines.append(auth_header(None, _bola_actor(candidate), {}, token=TOKEN_REFERENCE,           # the word the actor's login recipe holds, else Bearer
                                     scheme=auth_scheme(run_dir, _bola_actor(candidate))))
        lines += ["HTTP *", "[Asserts]", "status < 500" if oracle == "http-5xx" else "status >= 400"]
        text = "\n".join(lines) + "\n"
        if mask_text_keep_refs(text) != text:
            raise ValueError("the replay would hold a credential value")
    try:
        check_hurl(text)
    except Refused as exc:
        raise ValueError("the replay file is refused by the Hurl gate: %s" % exc) from None
    target = _invocation_target(_dict(candidate.get("invocation")))
    out = Path(run_dir) / "api" / "replay" / (cid + ".hurl")
    _write_text(out, text)
    result: Dict[str, Any] = {"hurl": str(out)}
    if target is not None:
        result["target"] = target                           # the origin the run used: `api_cmd.py hurl --target` repeats it, route included
    if oracle not in ("hurl-assert", "bola") and TOKEN_REFERENCE in text:
        result["variables"] = ["token"]                       # the file reads {{token}}: run it with --role
    if oracle == "bola":
        result["roles"] = [_bola_actor(candidate)]
    return result


def _bola_actor(candidate: Dict[str, Any]) -> str:
    """The role a `bola` Hurl replay runs as: the candidate's own `actor`, the one that was served another role's object. It is
    never taken from the run's peers or its `role`, which include the object's owner: the owner always gets a 2xx, so a replay
    as the owner always fails its `status >= 400` assert and "reproduces". ValueError for an actor that is not a plain role
    name or, when the candidate lists the run's peers, is not one of them."""
    actor = candidate.get("actor")
    if not isinstance(actor, str) or _ROLE.fullmatch(actor) is None:
        raise ValueError("a bola replay needs the role that was served (actor): never the owner")
    peers = _dict(candidate.get("invocation")).get("peers")
    if isinstance(peers, list) and peers and actor not in peers:
        raise ValueError("the actor of a bola candidate is one of the run's peers")
    return actor


def _has_actor(candidate: Dict[str, Any]) -> bool:
    try:
        _bola_actor(candidate)
    except ValueError:
        return False
    return True


def _hurl_original(candidate: Dict[str, Any], run_dir: Path) -> str:
    """The text of the checked input a failed Hurl assert came from."""
    source = candidate.get("source")
    if not isinstance(source, str) or not source or _has_control(source) or source.startswith("-"):
        raise ValueError("the candidate names no Hurl input file to repeat")
    api = (Path(run_dir) / "api").resolve()
    path = (Path(run_dir) / source).resolve()
    try:
        path.relative_to(api)
    except ValueError:
        raise ValueError("the Hurl input must be inside the run's api/ folder") from None
    handle = _open_regular(path)
    if handle is None:
        raise ValueError("the Hurl input is not a regular file")
    with handle:
        data = handle.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("the Hurl input is larger than 1 MiB")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("the Hurl input is not UTF-8") from None


def _invocation_target(invocation: Dict[str, Any]) -> Optional[str]:
    """The `target` an `invocation.json` recorded (the `--target` of the run), or None when the run used a sandbox service. It must
    still be a plain http(s) origin (no user-info, query or fragment, no white space, not an option); ValueError otherwise, so a
    damaged value never reaches a command line."""
    target = invocation.get("target")
    if target is None:
        return None
    text = _need_text(target, "invocation.target", 300)
    try:
        parts = urlsplit(text)
        parts.port
    except ValueError:
        raise ValueError("invocation.target is an http(s) origin") from None
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or not text.isascii() or any(c.isspace() for c in text)):
        raise ValueError("invocation.target is an http(s) origin")
    return text


def _invocation_args(candidate: Dict[str, Any], run_id: str, command: str, *, file_only: bool) -> List[str]:
    """`api_cmd.py <command> --run (--service --port | --target) (--spec | --spec-path) [--role]`, every value validated.

    A run of the sandbox recorded `service` and `port`; a run of a staging or production host (or of a sandbox port given as a URL)
    recorded `target`, and its replay passes the same `--target`, so the route is chosen again from the same origin. Both at once, or
    neither, is refused.

    `file_only`: the command takes a spec file only (`cats`), so `spec_path` is refused."""
    invocation = _dict(candidate.get("invocation"))
    if not invocation:
        raise ValueError("the candidate carries no invocation to repeat")
    target = _invocation_target(invocation)
    argv = [sys.executable, "-B", str(_HERE / "api_cmd.py"), command, "--run", run_id]
    if target is not None:
        if invocation.get("service") is not None or invocation.get("port") is not None:
            raise ValueError("invocation names a target and a sandbox service")
        argv += ["--target", target]
    else:
        service = invocation.get("service")
        if not isinstance(service, str) or _NAME.fullmatch(service) is None:
            raise ValueError("invocation.service is not a service name")
        port = invocation.get("port")
        if isinstance(port, str) and port.isascii() and port.isdigit():
            port = int(port)
        if _int(port) is None or not 0 < port < 65536:
            raise ValueError("invocation.port is not a port number")
        argv += ["--service", service, "--port", str(port)]
    has_spec, has_path = "spec" in invocation, "spec_path" in invocation
    if has_spec == has_path:
        raise ValueError("invocation names either spec or spec_path")
    if file_only and has_path:
        raise ValueError("this command takes a spec file, not a served spec path")
    if has_spec:
        argv += ["--spec", _need_text(invocation["spec"], "invocation.spec")]
    else:
        spec_path = _need_text(invocation["spec_path"], "invocation.spec_path")
        if not spec_path.startswith("/"):
            raise ValueError("invocation.spec_path starts with '/'")
        argv += ["--spec-path", spec_path]
    role = invocation.get("role")
    if role is not None:
        if not isinstance(role, str) or _ROLE.fullmatch(role) is None:
            raise ValueError("invocation.role is not a role name")
        argv += ["--role", role]
    return argv


def _route_parts(candidate: Dict[str, Any]) -> Tuple[str, str, str]:
    """`(route, method, path)` of a candidate's `METHOD /path` route."""
    route = _need_text(candidate.get("route"), "route", 300)
    found = _LABEL.fullmatch(route)
    if found is None or found.group(1) not in HTTP_METHODS or not found.group(2).isascii():
        raise ValueError("route is not 'METHOD /path'")
    return route, found.group(1), found.group(2)


def _replay_cats(candidate: Dict[str, Any], run_id: str) -> dict:
    """The CATS run for the candidate's own contract path: Schemathesis has no CATS fuzzer, so only CATS can repeat it."""
    _, _, path = _route_parts(candidate)
    if _CATS_PATH.fullmatch(path) is None:
        raise ValueError("the route path holds a character the CATS --paths list does not carry (or a comma)")
    argv = _invocation_args(candidate, run_id, "cats", file_only=True)
    return {"argv": argv + ["--paths", path]}


def _replay_argv(candidate: Dict[str, Any], run_id: str) -> dict:
    """The seeded Schemathesis run that repeats the operation, limited to the candidate's own check."""
    check = CHECK_NAMES.get(candidate.get("oracle"))
    if check is None:
        raise ValueError("no Schemathesis check repeats this oracle")
    route, _, _ = _route_parts(candidate)
    operation = candidate.get("operation")           # the operation the run was testing, when the failing request had another method
    if operation is not None:
        operation = _need_text(operation, "operation", 300)
        found = _LABEL.fullmatch(operation)
        if found is None or found.group(1) not in HTTP_METHODS or not found.group(2).isascii():
            raise ValueError("operation is not 'METHOD /path'")
    argv = _invocation_args(candidate, run_id, "schemathesis", file_only=False)
    argv += ["--operation", operation or route, "--checks", check]
    if candidate["oracle"] == "bola":
        peers = _dict(candidate.get("invocation")).get("peers")
        if (not isinstance(peers, list) or not peers or any(not isinstance(r, str) or _ROLE.fullmatch(r) is None
                                                          for r in peers)):
            raise ValueError("a bola replay needs the peer roles: invocation.peers")
        argv += ["--peers", ",".join(dict.fromkeys(peers))]
    seed = candidate.get("seed")
    if seed is not None:
        if _int(seed) is None or not 0 <= seed < 2 ** 63:
            raise ValueError("seed is not a number")
        argv += ["--seed", str(seed)]
    return {"argv": argv}


def _is_cats(candidate: Dict[str, Any]) -> bool:
    return candidate.get("oracle") == "cats" or _dict(candidate.get("invocation")).get("tool") == "cats"


def _needs_the_body(candidate: Dict[str, Any]) -> bool:
    """A body-less Hurl file cannot repeat this one: POST, PUT or PATCH with a Schemathesis invocation and a seed."""
    invocation = _dict(candidate.get("invocation"))
    if not invocation or invocation.get("tool") not in (None, "schemathesis") or candidate.get("seed") is None:
        return False
    location = _dict(candidate.get("location"))
    method = location.get("method")
    if method is None:
        found = _LABEL.fullmatch(candidate["route"]) if isinstance(candidate.get("route"), str) else None
        method = found.group(1) if found else None
    return method in BODY_METHODS


def replay(candidate: dict, *, run_dir: Path) -> dict:
    """The repeat of a candidate: `{"hurl": path}` (and `"roles"` for `bola`), or `{"argv": [...]}` (`cats`, or
    `schemathesis` with `--checks`; see the module text for which candidate gets which).

    ValueError, nothing written, for a candidate that is not a mapping, an id that is not `API-` and 8 lowercase hex
    digits, a method outside `HTTP_METHODS`, a path or query that holds a control character, white space, a brace or
    anything else a URL does not carry, a route or invocation value that is not plain text or starts with `-`, and a
    `bola` candidate with no peer role. Only the path and query of `location.uri` are kept, so the host is always
    `{{base_url}}`."""
    if not isinstance(candidate, dict):
        raise ValueError("a candidate is an object")
    cid = candidate.get("id")
    if not isinstance(cid, str) or ID_RE.fullmatch(cid) is None:
        raise ValueError("a candidate id is API- and 8 lowercase hex digits")
    oracle = candidate.get("oracle")
    if not isinstance(oracle, str):
        raise ValueError("a candidate has an oracle")
    run_dir = Path(run_dir)
    if paths.RUN_ID_RE.fullmatch(run_dir.name) is None:
        raise ValueError("not a deep-qa run folder")
    result = _replay(candidate, cid, oracle, run_dir)
    if _dict(candidate.get("invocation")).get("spec_kind") == SPEC_KIND_DRAFTED:
        said = _dict(candidate.get("invocation")).get("spec_security")
        result = {**result, "spec": SPEC_KIND_DRAFTED, **({"spec_security": said} if said in DRAFT_SECURITY_NOTES else {})}                   # the repeat also checks no response against a schema
    return result


def _replay(candidate: Dict[str, Any], cid: str, oracle: str, run_dir: Path) -> dict:
    if _is_matrix(candidate):
        return _replay_matrix(candidate, run_dir.name)
    if _is_cats(candidate):
        return _replay_cats(candidate, run_dir.name)
    if oracle in HURL_ORACLES and not (oracle in BODY_ORACLES and _needs_the_body(candidate)) \
            and not (oracle == "bola" and not _has_actor(candidate)):
        return _replay_hurl(candidate, cid, run_dir)
    return _replay_argv(candidate, run_dir.name)


def _is_matrix(candidate: Dict[str, Any]) -> bool:
    return _dict(candidate.get("invocation")).get("tool") == MATRIX_TOOL


def _replay_matrix(candidate: Dict[str, Any], run_id: str) -> dict:
    """`role_matrix.py check` for the candidate's own cell: it runs the actor and the owner again and prints
    `{"reproduced": ...}`. A write cell passes `--writes` (the check still refuses a base that is not the run's sandbox)."""
    invocation = _dict(candidate.get("invocation"))
    cell = invocation.get("cell")
    if candidate.get("oracle") not in MATRIX_ORACLES or not isinstance(cell, str) or _CELL_RE.fullmatch(cell) is None:
        raise ValueError("a role-matrix candidate names its oracle and its cell (M- and 8 hex digits)")
    target = _need_text(invocation.get("target"), "invocation.target", 300)
    try:
        parts = urlsplit(target)
        valid = parts.scheme in ("http", "https") and bool(parts.hostname) and parts.username is None \
            and parts.path in ("", "/") and not parts.query and not parts.fragment
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("invocation.target is an http(s) origin")
    method = _route_parts(candidate)[1]
    argv = [sys.executable, "-B", str(_HERE / "role_matrix.py"), "check", "--run", run_id, "--base", target, "--cell", cell]
    if method not in ("GET", "HEAD", "OPTIONS"):
        argv.append("--writes")
    return {"argv": argv}


def matrix_candidates(run_dir: Path, hits: Sequence[Dict[str, Any]], *, cells: int, spec_kind: Optional[str] = None,
                      spec_security: Optional[str] = None) -> dict:
    """The candidates of a role-matrix run, `{candidates, skipped, files, over_limit}` as `candidates` returns them (`files` is
    the number of cell results that were read). A hit is a cell whose denied actor was served: `{cell, oracle, operation, method,
    path, base, actor, owner, owner_status, actor_status, owner_excerpt, actor_excerpt}`. Its id is `API-` and 8 hex digits of
    the signature `role-matrix|<oracle>|<cell>`, and the evidence file is named by the same hash, as the importers do. Every
    text passes the value scrub; `oracle` is `bola` (a read), `bfla` (a write) or `ignored-auth` (anonymous). `spec_kind`
    `"drafted"` (the matrix was built from a skeleton drafted from the app model) goes into every candidate's invocation, its
    evidence file and the result; `spec_security` (`declared by the tester` or `none`) goes with it, and the evidence says that the
    security requirement was declared by the tester, not read from the app."""
    run_dir = Path(run_dir)
    kind = {"spec_kind": SPEC_KIND_DRAFTED} if spec_kind == SPEC_KIND_DRAFTED else {}
    if kind and spec_security in DRAFT_SECURITY_NOTES:        # where the requirement came from travels with the candidate: the tester's claim, not the app's
        kind["spec_security"] = spec_security
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        builder = _Builder(MATRIX_TOOL, run_dir, dict(kind))
        for hit in hits:
            oracle, cell = hit["oracle"], hit["cell"]
            if oracle not in MATRIX_ORACLES or _CELL_RE.fullmatch(cell) is None:
                builder.invalid += 1
                continue
            actor, owner, route = hit["actor"], hit["owner"], hit["operation"]
            builder.add(
                oracle=oracle, route=route, signature="role-matrix|%s|%s" % (oracle, cell), kind="security",
                severity=SEVERITY[oracle], rule_id=cell, cwe=SECURITY_CWE[oracle], method=hit["method"],
                title=_clip("%s: %s as %s on an object of %s" % (oracle, route, actor, owner), TITLE_CHARS),
                expected="a non-2xx answer for %s on an object that %s owns" % (actor, owner),
                actual=_clip("HTTP %s for %s; the owner got HTTP %s" % (hit["actor_status"], actor, hit["owner_status"])),
                uri=_good_uri(hit["base"].rstrip("/") + hit["path"]),
                invocation={"tool": MATRIX_TOOL, "target": hit["base"].rstrip("/"), "cell": cell, **kind},
                extra={"cell": cell, "actor": actor, "owner": owner},
                proof={"cell": cell, "actor": actor, "owner": owner,
                       "request": {"method": hit["method"], "path": hit["path"]},
                       "owner_response": {"status": hit["owner_status"], "content": hit["owner_excerpt"]},
                       "actor_response": {"status": hit["actor_status"], "content": hit["actor_excerpt"]}})
        built = builder.build()
    return {"candidates": built, "skipped": builder.invalid, "files": cells, "over_limit": builder.over,
            **({"spec": SPEC_KIND_DRAFTED} if kind else {}), **({"spec_security": kind["spec_security"]} if "spec_security" in kind else {})}


# ---------------------------------------------------------------- command line

class Exit(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _run(root: Path, run_id: str) -> Path:
    if paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise Exit(2, "invalid run id")
    run_dir = paths.run_dir(root, run_id)
    if not run_dir.is_dir():
        raise Exit(2, "no such run: %s" % run_id)
    return run_dir


def cmd_candidates(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = _run(root, args.run)
    folder = Path(args.dir) if os.path.isabs(args.dir) else root / args.dir
    try:
        out = confine_out(run_dir, args.out or str(run_dir / "candidates" / ("api-%s.json" % args.tool)))
        result = candidates(args.tool, folder, run_dir=run_dir)
    except ValueError as exc:
        raise Exit(2, str(exc))
    unread = result["files"] == 0 and args.tool == "cats"    # CATS failed before it wrote a report: an empty candidates file would read as a clean run
    settled: Dict[str, Any] = {}
    if not unread:
        try:
            settled = importkit.settle(run_dir, out, result, replace=args.replace)
        except ValueError as exc:
            raise Exit(2, str(exc))
        out.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(out, result)
    summary = {"out": None if unread else str(out), "candidates": len(result["candidates"]), "skipped": result["skipped"], "files": result["files"],
               "over_limit": result["over_limit"]}
    summary.update({key: settled[key] for key in ("already_listed", "kept_from_earlier", "replaced") if key in settled})
    summary.update({key: result[key] for key in ("spec", "answers", "coverage", "unmapped_checks", "declared_5xx", "openapi_document", "folding") if key in result})
    sys.stdout.write(json.dumps(summary) + "\n")
    for note in importkit.settle_notes(settled, out):
        sys.stderr.write(note + "\n")
    if result["files"] == 0:
        sys.stderr.write("no %s output could be read in %s\n" % (args.tool, _clip(args.dir, 100)))
        default = Path(os.path.realpath(str(run_dir / "candidates")), "api-%s.json" % args.tool)      # built the way `confine_out` builds `out`: under a linked run root both are the resolved path
        if unread and out == default and default.is_file() and not default.is_symlink():
            default.unlink()                                  # a file of an earlier pass would read as this run's answer: it goes, and the line says so
            sys.stderr.write("the file of an earlier pass, candidates/%s, was removed: this run read nothing\n" % _clip(default.name, 100))
        return 5
    if result.get("coverage") == "reduced":
        sys.stderr.write(coverage_warning(result["answers"]) + "\n")
    return 0


def _find_candidate(run_dir: Path, wanted: str) -> Dict[str, Any]:
    base = run_dir / "candidates"
    files, _skipped = _files(base, re.compile(r"api-[a-z]+\.json")) if base.is_dir() else ([], 0)
    for path in files:
        try:
            document = _dict(read_bounded_json(path, LIMITS["candidates_bytes"], LIMITS["depth"]))
        except (ValueError, OSError, RecursionError):
            continue
        for item in _list(document.get("candidates")):
            if isinstance(item, dict) and item.get("id") == wanted:
                return item
    raise Exit(2, "no candidate %s in candidates/api-*.json" % wanted)


def cmd_replay(args: argparse.Namespace) -> int:
    run_dir = _run(args.root_path, args.run)
    if ID_RE.fullmatch(args.candidate) is None:
        raise Exit(2, "a candidate id is API- and 8 lowercase hex digits")
    try:
        result = replay(_find_candidate(run_dir, args.candidate), run_dir=run_dir)
    except ValueError as exc:
        raise Exit(2, str(exc))
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="api_results.py", description="API tool output as finding candidates and replays.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn one tool folder of runs/<run>/api/ into candidates")
    p.add_argument("--run", required=True)
    p.add_argument("--tool", required=True, choices=TOOLS)
    p.add_argument("--dir", required=True, metavar="DIR", help="a folder inside runs/<run>/api/")
    p.add_argument("--out", metavar="FILE", help="default: candidates/api-<tool>.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.add_argument("--replace", action="store_true", help="write only the fresh candidates over the file (the default merges them with the candidates it already holds, by id)")
    p.set_defaults(func=cmd_candidates)
    p = sub.add_parser("replay", help="a Hurl file or an api_cmd.py command line that repeats a candidate")
    p.add_argument("--run", required=True)
    p.add_argument("--candidate", required=True, metavar="ID", help="API- and 8 hex digits")
    p.set_defaults(func=cmd_replay)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    try:
        if not root.is_dir():
            raise Exit(2, "--root is not a directory")
        paths.check_state_dir(root)
        with secrets_scrub.active(root):
            return int(args.func(args))
    except Exit as exc:
        sys.stderr.write("%s\n" % exc.message)
        return exc.code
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
