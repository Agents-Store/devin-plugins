"""Dynamic scanner reports as finding candidates, with masked evidence.

`candidates TOOL FOLDER` reads what `zap_cmd.py` left in `runs/<run>/dast/zap/<n>/` (the `traditional-json-plus` report
`report.json`; when it cannot be read, the SARIF report `report.sarif.json`), what `nuclei_cmd.py` left in
`runs/<run>/dast/nuclei/<n>/` (`nuclei.jsonl`, one result per line) or what `dast_cmd.py` left of a dalfox run in
`runs/<run>/dast/dalfox/<n>/` (`dalfox.json`) and returns `{candidates, skipped, files, over_limit}`; the command prints that summary and `by_rule` (`{oracle: count}` of the candidates written, the 10 largest only) with `by_rule_more` (the number of other
oracles), because one cause often shows as many candidates. The tool of a result is the argument, never what a file says about itself. A candidate has the finding fields
of `findings.CANDIDATE_FIELDS` plus `id` (`DAST-` and 8 hex digits of the sha16 of `tool|oracle|method|route|param`), `tool`,
`oracle_level` 1, `reproductions` `{"passed": 1, "attempts": 1}` and an `invocation` of names only (the run's target, mode and
role, never a credential). The oracle is `zap-<plugin id>`, the severity comes from ZAP's `riskcode` (3 high, 2 medium, 1 low,
0 info), the CWE from `cweid`. A Nuclei result is `nuclei-<template id>` (lower case, every character outside a-z, 0-9 and `-` turned into
`-`; an id that was rewritten or cut to 63 characters ends in `-` and 6 hex digits of its sha256, so two ids never share an oracle), its severity is `info.severity`, its CWE the first of `info.classification.cwe-id`, its method the
one of the request it sent, its parameter `fuzzing_parameter`. One candidate stands for one rule, one method, one route and one
parameter: the same alert on other query strings or other `{id}` values of a route is one candidate.

A dalfox finding is a candidate only when dalfox verified it (type `V`: the payload reached an executable position of the page);
a reflected payload (`R`), an AST flow (`A`) and an informational line (`I`) are no exploit and are counted in `skipped`. Its oracle is
`dalfox-xss`, its severity and CWE come from the finding (CWE-79 when it names none), its method, route and parameter from the
finding's `method`, `data` (the proof-of-concept URL) and `param`.

A candidate that is seen once is only a candidate: it becomes a finding after two reproductions (`findings.is_confirmed`, spec
section 8.7: no exploit, no report), and that needs its evidence. The evidence of a candidate is written as
`evidence/dast/<tool>/<sig16>.json`: the masked request line, the names of the request headers (never their values), the status
and header names of the response, and a masked excerpt of at most 2000 characters of its body. A Nuclei result keeps instead the
masked raw request and the masked raw response, each cut to 2000 characters (the payload that showed the issue is in them), beside
the same line, names and status. What the report holds beyond that (cookies, authorization headers, the rest of the bodies) is
never copied.

Everything read here is untrusted: a file is a regular file that is not a link, at most 64 MiB of strict UTF-8, nested at most 64
levels, with at most 20000 alerts and 200 instances of an alert; at most 2000 candidates are kept (the most severe). A file or
alert that breaks a limit is skipped and counted, and every text passes `secrets_scrub.scrub` (`masking.mask_text` plus the value
of every role and target secret).

Exit codes: 0 ok, 2 usage (a bad run, tool or folder), 5 no report could be read or the state cannot be written.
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
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, loads_bounded, paths, write_json_atomic  # noqa: E402
from app_model import norm_path  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import secrets_scrub  # noqa: E402

TOOLS = ("zap", "nuclei", "dalfox")
MAX_CANDIDATES = 2000
LIMITS = {"file_bytes": 64 * 1024 * 1024, "depth": 64, "alerts": 20000, "instances": 200, "invocation_bytes": 65536,
          "line_bytes": 8 * 1024 * 1024}
HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
SEVERITY_OF_RISK = {3: "high", 2: "medium", 1: "low", 0: "info"}
SEVERITY_RANK = {name: n for n, name in enumerate(findings.SEVERITIES)}
SARIF_LEVELS = {"error": "high", "warning": "medium", "note": "low", "none": "info"}
CONFIDENCE_OF = {0: "false-positive", 1: "low", 2: "medium", 3: "high", 4: "confirmed"}
TEXT_CHARS = 300
TITLE_CHARS = 160
EXCERPT_CHARS = 2000
HEADER_NAMES = 60
ID_RE = re.compile(r"DAST-[0-9a-f]{8}", re.ASCII)
BY_RULE_SHOWN = 10                                           # the summary names the rules with the most candidates, and counts the other rules
ZAP_JSON, ZAP_SARIF = "report.json", "report.sarif.json"
NUCLEI_JSONL = "nuclei.jsonl"
SCAN_STATUS = "scan-status.json"
DALFOX_JSON = "dalfox.json"
ORACLE_CHARS = 63
MAX_PLAN_NOTES = 10
PLAN_NOTE_CHARS = 200
INVOCATION_KEYS = ("tool", "mode", "target", "route", "role", "openapi", "graphql", "ajax", "minutes", "input", "urls", "candidate")

_PLUGIN_RE = re.compile(r"[0-9]{1,9}", re.ASCII)
_SPACE = re.compile(r"\s+")
_CWE_TAG = re.compile(r"cwe-0*([1-9][0-9]{0,5})(?![0-9])", re.I | re.ASCII)
_STATUS_LINE = re.compile(r"HTTP/[0-9.]+\s+([0-9]{3})")
_REQUEST_LINE = re.compile(r"([A-Za-z]+)\s+(\S+)(?:\s+(HTTP/[0-9.]+))?")
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,80}")
_RULE_ID = re.compile(r"([0-9]{1,9})(?:-[0-9]+)?")
_TEMPLATE_CHARS = re.compile(r"[^a-z0-9-]+")
_EVIDENCE_PATH = re.compile(r"evidence/dast/(zap|nuclei|dalfox)/[0-9a-f]{16}\.json", re.ASCII)


class Exit(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- small readers of untrusted JSON

def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _int(value: object) -> Optional[int]:
    """An integer, from a JSON integer or from the digits ZAP writes as a string (`"3"`, `"-1"`)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,9}", value.strip()):
        return int(value.strip())
    return None


# The message fields of an alert instance in `traditional-json-plus`: ZAP 2.17.1 writes them with a hyphen (`request-header`);
# the spelling without one is read too, as a template written by hand or an older report has it.
MESSAGE_KEYS = (("request-header", "requestheader"), ("response-header", "responseheader"), ("response-body", "responsebody"))


def _field(node: Dict[str, Any], *names: str) -> Any:
    """The value of the first of `names` that the node has."""
    for name in names:
        if name in node:
            return node[name]
    return None


def _clip(text: object, limit: int = TEXT_CHARS) -> str:
    """One masked line of at most `limit` characters."""
    return importkit.clip(text, limit)


_sha16 = importkit.sha16


def _part(text: str) -> str:
    """A signature part: no `|`, never empty."""
    return _SPACE.sub(" ", text.replace("|", "_")).strip()[:200] or "-"


def _read_regular(path: Path) -> Optional[bytes]:
    """The bytes of a regular file that is not a link, at most `file_bytes` of them; None otherwise."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(LIMITS["file_bytes"] + 1)
    finally:
        os.close(fd)
    return None if len(data) > LIMITS["file_bytes"] else data


def _load(path: Path) -> Any:
    """The parsed report at `path`; ValueError when it is not a regular file within the limits, not UTF-8 or not JSON."""
    data = _read_regular(path)
    if data is None:
        raise ValueError("%s is not a regular file within the limits" % path.name)
    try:
        return loads_bounded(data.decode("utf-8"), LIMITS["depth"])
    except UnicodeDecodeError:
        raise ValueError("%s is not UTF-8" % path.name) from None
    except RecursionError:
        raise ValueError("%s is nested too deeply" % path.name) from None


def _inside_dast(folder: Path, run_dir: Path) -> Path:
    """`folder` resolved; ValueError unless it lies inside `<run>/dast/` (a symlink on the way is resolved first)."""
    base = (Path(run_dir) / "dast").resolve()
    real = Path(folder).resolve()
    try:
        real.relative_to(base)
    except ValueError:
        raise ValueError("the folder must be inside the run's dast/ folder") from None
    return real


def _invocation(folder: Path) -> Dict[str, Any]:
    """The names of the run that wrote `folder` (`invocation.json`): its target, mode and role, never a credential."""
    path = folder / "invocation.json"
    try:
        data = _read_regular(path)
        document = _dict(loads_bounded(data.decode("utf-8"), LIMITS["depth"])) if data is not None \
            and len(data) <= LIMITS["invocation_bytes"] else {}
    except (ValueError, UnicodeDecodeError, RecursionError):
        document = {}
    return {key: (_clip(value, 200) if isinstance(value, str) else value) for key, value in document.items()
            if key in INVOCATION_KEYS and (value is None or isinstance(value, (str, int, bool)))}


# ---------------------------------------------------------------- one request and response, masked

_PROSE_END = ",.:;)"


def _trim_prose(uri: str) -> str:
    """`uri` without the punctuation of the sentence it was lifted from: the ZAP spider reads links out of page text, so a route can end in `,` `.` `:` `;` or `)` that no server
    defined. A `)` stays when it closes a `(` of the address (`/wiki/Note_(draft)`)."""
    while uri and uri[-1] in _PROSE_END and not (uri[-1] == ")" and uri.count("(") >= uri.count(")")):
        uri = uri[:-1]
    return uri


def _good_uri(uri: object, *, spidered: bool = False) -> Optional[str]:
    """The masked absolute http(s) URL, or None when it is not one the findings accept. `spidered` (a ZAP instance, which a spider may have lifted out of prose) trims the punctuation of
    the sentence off its end first."""
    if not isinstance(uri, str) or not uri or len(uri) > 2000:
        return None
    if spidered:
        uri = _trim_prose(uri)
    if "\\" in uri or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in uri):
        return None
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        return None
    return secrets_scrub.scrub(uri, keep_refs=True)


def _header_names(block: str) -> List[str]:
    """The names, and only the names, of the header lines of a message head (its first line is the request or status line)."""
    names = set()
    for line in block.replace("\r", "").split("\n")[1:HEADER_NAMES * 4]:
        name, colon, _value = line.partition(":")
        if colon and _HEADER_NAME.fullmatch(name.strip()):
            names.add(name.strip())
    return sorted(names)[:HEADER_NAMES]


def _request_line(head: str, method: str, uri: str) -> str:
    """`METHOD /path?query HTTP/1.1`, masked: ZAP writes the absolute URL on the first line of a proxied request."""
    first = head.replace("\r", "").split("\n", 1)[0] if head else ""
    found = _REQUEST_LINE.fullmatch(first.strip())
    if found:
        target = found.group(2)
        if "://" in target:
            parts = urlsplit(target)
            target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        return _clip("%s %s %s" % (found.group(1).upper(), target, found.group(3) or "HTTP/1.1"), 400)
    parts = urlsplit(uri)
    return _clip("%s %s HTTP/1.1" % (method, (parts.path or "/") + ("?" + parts.query if parts.query else "")), 400)


def _excerpt(body: object) -> str:
    """A masked excerpt of a response body: masked as a whole before it is cut, so a value is never cut in half."""
    text = body if isinstance(body, str) else ""
    return secrets_scrub.scrub(text[:EXCERPT_CHARS * 4])[:EXCERPT_CHARS]


def _evidence_document(tool: str, base: Dict[str, Any], instance: Dict[str, Any], method: str, uri: str) -> Dict[str, Any]:
    """The evidence of one alert instance: no header value, no cookie, no body beyond the excerpt."""
    head, reply = _str(_field(instance, "request-header", "requestheader")), _str(_field(instance, "response-header", "responseheader"))
    status = _STATUS_LINE.match(reply.strip()) if reply else None
    document: Dict[str, Any] = dict(base)
    document["uri"] = uri
    document["method"] = method
    if any(_field(instance, *names) is not None for names in MESSAGE_KEYS):
        document["request"] = {"line": _request_line(head, method, uri), "header_names": _header_names(head)}
        document["response"] = {"status": int(status.group(1)) if status else None, "header_names": _header_names(reply),
                                "excerpt": _excerpt(_field(instance, "response-body", "responsebody"))}
    else:
        document["note"] = "this report carries no request or response: only the location of the alert"
    found = _clip(instance.get("evidence"), 200)
    if found:
        document["match"] = found
    param = _clip(instance.get("param"), 100)
    if param:
        document["param"] = param
    return document


# ---------------------------------------------------------------- the builder

class _Builder:
    """Collects candidates one per (oracle, method, route, parameter) and writes the evidence of the ones that stay."""

    def __init__(self, tool: str, run_dir: Path, invocation: Dict[str, Any], keep_evidence: bool = False) -> None:
        self.tool, self.run_dir, self.invocation, self.keep_evidence = tool, Path(run_dir), invocation, keep_evidence
        self.found: Dict[str, Dict[str, Any]] = {}
        self.proof: Dict[str, Dict[str, Any]] = {}
        self.invalid = 0
        self.over = 0
        self.instances = 0

    def add(self, *, oracle: str, title: str, severity: str, method: str, uri: str, param: str, cwe: Optional[str],
            actual: str, proof: Dict[str, Any]) -> None:
        self.instances += 1
        path = norm_path(urlsplit(uri).path or "/")
        route = "%s %s" % (method, path)
        # One string names the request: the id and the evidence file both come from its hash, so a candidate always points at
        # the evidence of its own request. The signature is the readable form (no `|` or run of spaces inside a part, parts cut at
        # 200 characters); when that changed anything, the hash is appended so that two requests never share a signature, and so
        # a finding's fingerprint.
        key = "%s|%s|%s|%s|%s" % (self.tool, oracle, method, path, param)
        digest = _sha16(key)
        signature = "|".join((self.tool, oracle, method, _part(path), _part(param)))
        if signature != "|".join((self.tool, oracle, method, path, param or "-")):
            signature += "|" + digest
        cid = "DAST-" + digest[:8]
        known = self.found.get(cid)
        if known is not None:
            if SEVERITY_RANK[severity] < SEVERITY_RANK[known["severity"]]:
                known["severity"] = severity
            return
        fields: Dict[str, Any] = {
            "id": cid, "tool": self.tool, "title": title, "surface": "security", "kind": "security", "severity": severity,
            "oracle": oracle, "route": route, "signature": signature, "rule_id": oracle, "oracle_level": 1,
            "reproductions": {"passed": 1, "attempts": 1}, "invocation": self.invocation,
            "location": {"method": method, "uri": uri, **({"parameter": param} if param else {})}}
        if actual:
            fields["actual"] = actual
        if cwe:
            fields["cwe"] = cwe
        fields["_sig16"] = digest
        self.found[cid] = fields
        self.proof[cid] = proof

    def build(self) -> List[Dict[str, Any]]:
        built: List[Dict[str, Any]] = []
        for cid, fields in self.found.items():
            fields["evidence"] = ["evidence/dast/%s/%s.json" % (self.tool, fields["_sig16"])]
            try:
                findings.normalize(findings.from_candidate(fields, confidence="low", oracle_level=1, reproductions=1))
            except findings.FindingError:
                self.invalid += 1
                continue
            built.append(fields)
        built.sort(key=lambda c: (SEVERITY_RANK[c["severity"]], c["oracle"], c["signature"]))
        self.over += max(0, len(built) - MAX_CANDIDATES)
        kept = built[:MAX_CANDIDATES]
        folder = self.run_dir / "evidence" / "dast" / self.tool
        for fields in kept:
            if self.keep_evidence and (folder / (fields["_sig16"] + ".json")).exists():
                continue                                    # a replay's import never rewrites the evidence of the candidate it replays
            os.makedirs(str(folder), mode=0o755, exist_ok=True)
            document = {"tool": self.tool, "oracle": fields["oracle"], "route": _clip(fields["route"], 200),
                        "signature": _clip(fields["signature"], 300)}
            document.update(self.proof[fields["id"]])
            write_json_atomic(folder / (fields["_sig16"] + ".json"), document)
        for fields in built:
            fields.pop("_sig16", None)
        return kept


# ---------------------------------------------------------------- ZAP

def _cwe(value: object) -> Optional[str]:
    number = _int(value)
    return "CWE-%d" % number if number is not None and 0 < number < 1000000 else None


def _risk(alert: Dict[str, Any]) -> Optional[str]:
    code = _int(alert.get("riskcode"))
    if code in SEVERITY_OF_RISK:
        return SEVERITY_OF_RISK[code]
    text = _str(alert.get("riskdesc")).split(" ", 1)[0].lower()
    return text if text in ("high", "medium", "low") else ("info" if text.startswith("info") else None)


def _read_zap_json(builder: _Builder, document: Any) -> int:
    """Alerts of a `traditional-json` or `traditional-json-plus` report. Returns the number of alerts skipped."""
    root = _dict(document)
    sites = root.get("site")
    if not isinstance(sites, list):
        raise ValueError("not a ZAP traditional report: no site list")
    skipped = 0
    seen = 0
    for site in sites:
        alerts = _list(_dict(site).get("alerts"))
        builder.over += max(0, len(alerts) - LIMITS["alerts"])
        for alert in alerts[:LIMITS["alerts"]]:
            alert = _dict(alert)
            plugin = _str(alert.get("pluginid")) or str(_int(alert.get("pluginid")) or "")
            severity = _risk(alert)
            if _PLUGIN_RE.fullmatch(plugin) is None or severity is None:
                skipped += 1
                continue
            instances = _list(alert.get("instances"))
            builder.over += max(0, len(instances) - LIMITS["instances"])
            title = _clip(alert.get("alert") or alert.get("name") or "ZAP alert %s" % plugin, TITLE_CHARS)
            base = {"alert": title, "pluginid": plugin, "severity": severity,
                    "confidence": CONFIDENCE_OF.get(_int(alert.get("confidence")) or -1, "unknown"),
                    "cwe": _cwe(alert.get("cweid"))}
            for instance in instances[:LIMITS["instances"]]:
                instance = _dict(instance)
                seen += 1
                method = _str(instance.get("method")).upper()
                uri = _good_uri(instance.get("uri"), spidered=True)
                if method not in HTTP_METHODS or uri is None:
                    skipped += 1
                    continue
                param = _clip(instance.get("param"), 100)
                other = _clip(instance.get("otherinfo"), TEXT_CHARS)
                builder.add(oracle="zap-" + plugin, title=title, severity=severity, method=method, uri=uri, param=param,
                            cwe=_cwe(alert.get("cweid")), actual=other or _clip(instance.get("evidence"), TEXT_CHARS) or title,
                            proof=_evidence_document(builder.tool, base, instance, method, uri))
    return skipped


def _sarif_cwe(rule: Dict[str, Any]) -> Optional[str]:
    """The CWE of a ZAP SARIF rule: the id of a relationship whose target belongs to the `CWE` taxonomy (ZAP 2.17.1), else a
    `CWE-n` tag."""
    for relation in _list(rule.get("relationships")):
        target = _dict(_dict(relation).get("target"))
        if _str(_dict(target.get("toolComponent")).get("name")).upper() == "CWE":
            found = _cwe(target.get("id"))
            if found:
                return found
    for tag in _list(_dict(rule.get("properties")).get("tags")):
        match = _CWE_TAG.search(tag) if isinstance(tag, str) else None
        if match:
            return "CWE-%d" % int(match.group(1))
    return None


def _sarif_proof(base: Dict[str, Any], result: Dict[str, Any], method: str, uri: str) -> Dict[str, Any]:
    """The evidence of a SARIF result: its `webRequest` and `webResponse` (ZAP writes both, with every header value and the
    body), reduced as for the other report: a request line, header names, a status and a masked excerpt."""
    request, reply = _dict(result.get("webRequest")), _dict(result.get("webResponse"))
    document: Dict[str, Any] = dict(base)
    document["uri"], document["method"] = uri, method
    if request or reply:
        parts = urlsplit(uri)
        target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        status = reply.get("statusCode")
        names = lambda headers: sorted({_clip(k, 80) for k in _dict(headers) if isinstance(k, str)
                                        and _HEADER_NAME.fullmatch(k)})[:HEADER_NAMES]
        document["request"] = {"line": _clip("%s %s HTTP/%s" % (method, target, _str(request.get("version")) or "1.1"), 400),
                               "header_names": names(request.get("headers"))}
        document["response"] = {"status": status if isinstance(status, int) and not isinstance(status, bool) else None,
                                "header_names": names(reply.get("headers")),
                                "excerpt": _excerpt(_dict(reply.get("body")).get("text"))}
    else:
        document["note"] = "this report carries no request or response: only the location of the alert"
    return document


def _read_zap_sarif(builder: _Builder, document: Any) -> int:
    """Results of a `sarif-json` report: the rule, the request and the response. Returns the skipped count."""
    runs = _dict(document).get("runs")
    if not isinstance(runs, list):
        raise ValueError("not a SARIF report: no runs list")
    skipped = 0
    for run in runs:
        run = _dict(run)
        rules = _list(_dict(_dict(run.get("tool")).get("driver")).get("rules"))
        by_id = {r["id"]: r for r in rules if isinstance(r, dict) and isinstance(r.get("id"), str)}
        results = _list(run.get("results"))
        builder.over += max(0, len(results) - LIMITS["alerts"])
        for result in results[:LIMITS["alerts"]]:
            result = _dict(result)
            rule_id = _str(result.get("ruleId"))
            found = _RULE_ID.fullmatch(rule_id)
            rule = by_id.get(rule_id) or (by_id.get(found.group(1)) if found else None) or {}
            request = _dict(result.get("webRequest"))
            location = _dict(_list(result.get("locations"))[0] if _list(result.get("locations")) else None)
            uri = _good_uri(request.get("target"), spidered=True) or _good_uri(
                _dict(_dict(location.get("physicalLocation")).get("artifactLocation")).get("uri"), spidered=True)
            method = _str(request.get("method")).upper() or "GET"
            if found is None or uri is None or method not in HTTP_METHODS:
                skipped += 1
                continue
            plugin = found.group(1)
            title = _clip(_str(rule.get("name")) or "ZAP alert %s" % plugin, TITLE_CHARS)
            level = result.get("level") if isinstance(result.get("level"), str) else _dict(rule.get("defaultConfiguration")).get("level")
            severity = SARIF_LEVELS.get(level, "medium") if isinstance(level, str) else "medium"
            base = {"alert": title, "pluginid": plugin, "severity": severity,
                    "confidence": _clip(_dict(rule.get("properties")).get("confidence"), 20) or "unknown",
                    "cwe": _sarif_cwe(rule)}
            builder.add(oracle="zap-" + plugin, title=title, severity=severity, method=method, uri=uri, param="",
                        cwe=_sarif_cwe(rule), actual=title, proof=_sarif_proof(base, result, method, uri))
    return skipped


def _zap(builder: _Builder, folder: Path) -> Tuple[int, int]:
    """`(files read, items skipped)`: the traditional report when it can be read, else the SARIF one."""
    skipped = 0
    for name, reader in ((ZAP_JSON, _read_zap_json), (ZAP_SARIF, _read_zap_sarif)):
        path = folder / name
        if not path.exists() and not path.is_symlink():
            continue
        try:
            document = _load(path)
            return 1, skipped + reader(builder, document)
        except (ValueError, RecursionError):
            skipped += 1
    return 0, skipped


# ---------------------------------------------------------------- Nuclei

def _nuclei_oracle(template_id: str) -> Optional[str]:
    """`nuclei-<template id>` as an oracle id (`paths.ID_RE`: lower case, digits and hyphens, at most 63 characters); None when the
    template id leaves nothing.

    A template id that is already lower case (or only differs in case, as `CVE-2024-0001` does) and fits keeps its readable form.
    One that had characters replaced (`sqli.error` and `sqli-error` would meet) or that was cut (two long ids that share their
    first 56 characters would meet) gets `-` and the first 6 hex digits of the sha256 of the original id, so two different template
    ids are two different oracles, and so two candidates with their own evidence."""
    lower = template_id.lower()
    clean = _TEMPLATE_CHARS.sub("-", lower).strip("-")
    if not clean:
        return None
    oracle = "nuclei-" + clean
    if clean == lower and len(oracle) <= ORACLE_CHARS:
        return oracle
    suffix = "-" + hashlib.sha256(template_id.encode("utf-8")).hexdigest()[:6]
    return oracle[:ORACLE_CHARS - len(suffix)].rstrip("-") + suffix


def _nuclei_cwe(info: Dict[str, Any]) -> Optional[str]:
    """The first CWE of `info.classification.cwe-id` (a list of `cwe-79` strings; a bare string or number is read too)."""
    listed = _dict(info.get("classification")).get("cwe-id")
    for item in (listed if isinstance(listed, list) else [listed]):
        found = _CWE_TAG.search(item) if isinstance(item, str) else None
        if found:
            return "CWE-%d" % int(found.group(1))
        number = _cwe(item) if not isinstance(item, str) else None
        if number:
            return number
    return None


def _nuclei_method(request: str, record: Dict[str, Any]) -> str:
    first = _REQUEST_LINE.match(request.replace("\r", "").split("\n", 1)[0].strip()) if request else None
    return (first.group(1) if first else _str(record.get("fuzzing_method"))).upper() or "GET"


def _nuclei_proof(base: Dict[str, Any], record: Dict[str, Any], method: str, uri: str, request: str, response: str) -> Dict[str, Any]:
    """The evidence of one result: the masked request and response as Nuclei kept them, each cut to `EXCERPT_CHARS`."""
    document: Dict[str, Any] = dict(base)
    document["uri"], document["method"] = uri, method
    if request or response:
        status = _STATUS_LINE.match(response.strip()) if response else None
        document["request"] = {"line": _request_line(request, method, uri), "header_names": _header_names(request),
                               "raw": _excerpt(request)}
        document["response"] = {"status": int(status.group(1)) if status else None, "header_names": _header_names(response),
                                "raw": _excerpt(response)}
    else:
        document["note"] = "this result carries no request or response: only the location of the issue"
    found = _clip(record.get("matched-line") or record.get("matcher-name"), 200)
    if found:
        document["match"] = found
    param = _clip(record.get("fuzzing_parameter"), 100)
    if param:
        document["param"] = param
    position = _clip(record.get("fuzzing_position"), 40)
    if position:
        document["position"] = position
    return document


def _read_nuclei_jsonl(builder: _Builder, data: bytes) -> int:
    """Results of a `-jsonl` file. Returns the number of lines skipped (too long, not a JSON object, not an HTTP result of a known
    template and severity, no usable URL)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("%s is not UTF-8" % NUCLEI_JSONL) from None
    skipped = 0
    lines = [line for line in text.split("\n") if line.strip()]
    builder.over += max(0, len(lines) - LIMITS["alerts"])
    for line in lines[:LIMITS["alerts"]]:
        if len(line) > LIMITS["line_bytes"]:
            skipped += 1
            continue
        try:
            record = loads_bounded(line, LIMITS["depth"])
        except (ValueError, RecursionError):
            skipped += 1
            continue
        record = _dict(record)
        info = _dict(record.get("info"))
        template = _str(record.get("template-id"))
        oracle = _nuclei_oracle(template[:200]) if template else None
        severity = _str(info.get("severity")).lower()
        kind = _str(record.get("type"))
        request, response = _str(record.get("request")), _str(record.get("response"))
        uri = _good_uri(record.get("matched-at"))
        method = _nuclei_method(request, record)
        if oracle is None or severity not in SEVERITY_RANK or uri is None or method not in HTTP_METHODS or kind not in ("", "http"):
            skipped += 1
            continue
        title = _clip(info.get("name") or template, TITLE_CHARS)
        cwe = _nuclei_cwe(info)
        extracted = record.get("extracted-results")
        actual = _clip(record.get("matcher-name") or (extracted[0] if isinstance(extracted, list) and extracted else None)
                       or record.get("matched-line"), TEXT_CHARS) or title
        base = {"alert": title, "template": _clip(template, 100), "severity": severity, "cwe": cwe}
        builder.add(oracle=oracle, title=title, severity=severity, method=method, uri=uri,
                    param=_clip(record.get("fuzzing_parameter"), 100), cwe=cwe, actual=actual,
                    proof=_nuclei_proof(base, record, method, uri, request, response))
    return skipped


def _nuclei(builder: _Builder, folder: Path) -> Tuple[int, int]:
    """`(files read, lines skipped)` of the folder's `nuclei.jsonl`."""
    path = folder / NUCLEI_JSONL
    if not path.exists() and not path.is_symlink():
        return 0, 0
    data = _read_regular(path)
    if data is None:
        return 0, 1
    try:
        return 1, _read_nuclei_jsonl(builder, data)
    except ValueError:
        return 0, 1


# ---------------------------------------------------------------- dalfox

def _dalfox_cwe(value: object) -> str:
    """The CWE of a dalfox finding (`CWE-79`); XSS is CWE-79 when the finding names none."""
    found = _CWE_TAG.search(value) if isinstance(value, str) else None
    return "CWE-%d" % int(found.group(1)) if found else "CWE-79"


def _dalfox_proof(base: Dict[str, Any], finding: Dict[str, Any], method: str, uri: str) -> Dict[str, Any]:
    """The evidence of one verified finding: the request line, the names of the request headers, the status and header names of the
    response and a masked excerpt of each message as dalfox kept them (it keeps them only when run with `--include-request` and
    `--include-response`), the payload that showed the issue, the parameter, where it travels and why dalfox calls it verified."""
    request, reply = _str(finding.get("request")), _str(finding.get("response"))
    document: Dict[str, Any] = dict(base)
    document["uri"], document["method"] = uri, method
    document["request"] = {"line": _request_line(request, method, uri), "header_names": _header_names(request)}
    if request or reply:
        document["request"]["raw"] = _excerpt(request)
        status = _STATUS_LINE.match(reply.strip()) if reply else None
        document["response"] = {"status": int(status.group(1)) if status else None,
                                "header_names": _header_names(reply) if status else [], "raw": _excerpt(reply)}
    else:
        document["note"] = "this finding carries no raw request or response: dalfox did not keep them"
    found = _clip(finding.get("evidence"), 200)
    if found:
        document["match"] = found
    document["param"] = _clip(finding.get("param"), 100)
    payload = _clip(finding.get("payload"), 300)
    if payload:
        document["payload"] = payload
    position = _clip(finding.get("location"), 40)
    if position:
        document["position"] = position
    return document


def _read_dalfox_json(builder: _Builder, document: Any) -> int:
    """Findings of a `-f json` report. Returns the number skipped: those dalfox did not verify (type other than `V`) and those with
    no usable URL, method, parameter or severity."""
    items = _dict(document).get("findings")
    if not isinstance(items, list):
        raise ValueError("not a dalfox report: no findings list")
    builder.over += max(0, len(items) - LIMITS["alerts"])
    skipped = 0
    for item in items[:LIMITS["alerts"]]:
        finding = _dict(item)
        method = _str(finding.get("method")).upper()
        uri = _good_uri(finding.get("data"))
        param = _clip(finding.get("param"), 100)
        severity = _str(finding.get("severity")).lower()
        if _str(finding.get("type")) != "V" or uri is None or method not in HTTP_METHODS or not param or severity not in SEVERITY_RANK:
            skipped += 1
            continue
        inject = _clip(finding.get("inject_type"), 40) or "inHTML"
        title = _clip("Cross-site scripting (%s) in parameter %s" % (inject, param), TITLE_CHARS)
        cwe = _dalfox_cwe(finding.get("cwe"))
        base = {"alert": title, "severity": severity, "cwe": cwe}
        builder.add(oracle="dalfox-xss", title=title, severity=severity, method=method, uri=uri, param=param, cwe=cwe,
                    actual=_clip(finding.get("evidence") or finding.get("message_str"), TEXT_CHARS) or title,
                    proof=_dalfox_proof(base, finding, method, uri))
    return skipped


def _dalfox(builder: _Builder, folder: Path) -> Tuple[int, int]:
    """`(files read, findings skipped)` of the folder's `dalfox.json`."""
    path = folder / DALFOX_JSON
    if not path.exists() and not path.is_symlink():
        return 0, 0
    try:
        return 1, _read_dalfox_json(builder, _load(path))
    except (ValueError, RecursionError):
        return 0, 1


# ---------------------------------------------------------------- public

def candidates(tool: str, folder: Path, *, run_dir: Path, keep_evidence: bool = False) -> dict:
    """The candidates of one tool folder: `{candidates, skipped, files, over_limit}`.

    `files` is the number of report files that were read, `skipped` the files and alerts that were not (too big, too deep, not
    UTF-8 JSON, not the shape, no usable URL or rule) and `over_limit` the alerts and candidates beyond the limits. Evidence is
    written under `<run>/evidence/dast/<tool>/`; `keep_evidence` leaves a file that is already there as it is (what a replay's import
    sets, so that reading a replay never rewrites the evidence of the candidate it replays). ValueError for an unknown tool or a
    folder outside `<run>/dast/`."""
    if tool not in TOOLS:
        raise ValueError("tool must be one of %s" % ", ".join(TOOLS))
    run_dir = Path(run_dir)
    real = _inside_dast(folder, run_dir)
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        builder = _Builder(tool, run_dir, _invocation(real), keep_evidence)
        files, skipped = {"zap": _zap, "nuclei": _nuclei, "dalfox": _dalfox}[tool](builder, real)
        built = builder.build()
        return {"candidates": built, "skipped": skipped + builder.invalid, "files": files, "over_limit": builder.over}


def count_results(tool: str, folder: Path) -> int:
    """The number of alert instances (ZAP) or result lines (Nuclei) a tool's report in `folder` holds (what the ledger note of a
    run calls `results`); ValueError when no report can be read. An empty `nuclei.jsonl` is a scan that found nothing: 0. Nothing
    is written."""
    if tool not in TOOLS:
        raise ValueError("tool must be one of %s" % ", ".join(TOOLS))
    folder = Path(folder)
    if tool == "dalfox":
        items = _dict(_load(folder / DALFOX_JSON)).get("findings")
        if not isinstance(items, list):
            raise ValueError("%s is not a dalfox report" % DALFOX_JSON)
        return len(items)
    if tool == "nuclei":
        data = _read_regular(folder / NUCLEI_JSONL)
        if data is None:
            raise ValueError("%s is not a regular file within the limits" % NUCLEI_JSONL)
        total = 0
        for line in data.decode("utf-8", "replace").split("\n")[:LIMITS["alerts"]]:
            if line.strip():
                try:
                    total += isinstance(_dict(loads_bounded(line, LIMITS["depth"])).get("template-id"), str)
                except (ValueError, RecursionError):
                    pass
        return total
    for name in (ZAP_JSON, ZAP_SARIF):
        path = folder / name
        if not path.exists():
            continue
        document = _load(path)
        if name == ZAP_JSON:
            sites = _dict(document).get("site")
            if not isinstance(sites, list):
                raise ValueError("%s is not a ZAP report" % name)
            return sum(len(_list(_dict(a).get("instances"))) for s in sites for a in _list(_dict(s).get("alerts")))
        runs = _dict(document).get("runs")
        if not isinstance(runs, list):
            raise ValueError("%s is not a SARIF report" % name)
        return sum(len(_list(_dict(r).get("results"))) for r in runs)
    raise ValueError("no ZAP report in the folder")


def read_evidence(run_dir: Path, candidate: object) -> Optional[Dict[str, Any]]:
    """The evidence document of a candidate (`evidence/dast/<tool>/<sig16>.json` of the run), or None when the candidate names
    none, the path is not that shape, the file is not a regular file that is not a link, or it is not bounded UTF-8 JSON. A
    replay reads the template a Nuclei candidate came from out of it. Nothing is written."""
    listed = _dict(candidate).get("evidence")
    name = listed[0] if isinstance(listed, list) and len(listed) == 1 else None
    if not isinstance(name, str) or _EVIDENCE_PATH.fullmatch(name) is None:
        return None
    data = _read_regular(Path(run_dir) / name)
    if data is None or len(data) > LIMITS["invocation_bytes"] * 16:
        return None
    try:
        document = loads_bounded(data.decode("utf-8"), LIMITS["depth"])
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    return document if isinstance(document, dict) else None


def run_state(tool: str, folder: Path) -> Optional[Dict[str, Any]]:
    """How a dalfox run says it ended (`meta.incomplete`, `meta.failed_requests` of its JSON report): a run that found nothing and
    is `incomplete` did not look at everything, so it is no clean result. None for another tool, for a report that cannot be read
    and for one without a `meta` object. Nothing is written."""
    if tool != "dalfox":
        return None
    try:
        meta = _dict(_dict(_load(Path(folder) / DALFOX_JSON)).get("meta"))
    except (ValueError, OSError, RecursionError):
        return None
    if not meta:
        return None
    failed = _int(meta.get("failed_requests"))
    return {"incomplete": meta.get("incomplete") is True, "failed_requests": failed if failed is not None and failed >= 0 else 0}


def plan_notes(tool: str, folder: Path) -> List[str]:
    """What ZAP itself says about the plan it ran (`afPlanErrors` and `afPlanWarns` of the traditional report), masked, one
    line each, at most `MAX_PLAN_NOTES` of at most `PLAN_NOTE_CHARS` characters, as `error: ...` and `warning: ...`. Empty when
    there is no readable report. The caller is inside `secrets_scrub.active`."""
    if tool not in TOOLS:
        raise ValueError("tool must be one of %s" % ", ".join(TOOLS))
    if tool != "zap":
        return []                                   # only ZAP runs a plan that can have errors and warnings of its own
    try:
        document = _dict(_load(Path(folder) / ZAP_JSON))
    except (ValueError, OSError, RecursionError):
        return []
    notes: List[str] = []
    for key, label in (("afPlanErrors", "error"), ("afPlanWarns", "warning")):
        for item in _list(document.get(key)):
            if isinstance(item, str) and len(notes) < MAX_PLAN_NOTES:
                notes.append("%s: %s" % (label, _clip(item, PLAN_NOTE_CHARS - len(label) - 2)))
    return notes


# ---------------------------------------------------------------- command line

def _run(root: Path, run_id: str) -> Path:
    try:
        folder = paths.run_dir(root, run_id)
    except ValueError:
        raise Exit(2, "invalid run id")
    if not folder.is_dir():
        raise Exit(2, "no such run: %s" % run_id)
    return folder


def scan_status(folder: Path) -> Optional[Dict[str, Any]]:
    """What the wrapper wrote about how complete a ZAP run was (`scan-status.json` of the run's folder): `{complete, cut_by, cut, unverified}` (`complete` is true, false or null: null is "not proven either way"), or None
    for a folder without one (an older run, or a hand-made folder: nothing is claimed) or with one that is not a bounded JSON object of that shape."""
    data = _read_regular(Path(folder) / SCAN_STATUS)
    if data is None or len(data) > LIMITS["invocation_bytes"]:
        return None
    try:
        document = loads_bounded(data.decode("utf-8"), LIMITS["depth"])
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    if not isinstance(document, dict) or not (document.get("complete") is None and "complete" in document or isinstance(document.get("complete"), bool)):
        return None
    cut_by = document.get("cut_by")
    cut = [{"phase": _clip(c.get("phase"), 20), "used_minutes": c.get("used_minutes") if isinstance(c.get("used_minutes"), (int, float)) else None,
            "cap_minutes": c.get("cap_minutes") if isinstance(c.get("cap_minutes"), int) else None}
           for c in _list(document.get("cut"))[:10] if isinstance(c, dict)]
    unverified = document.get("unverified")
    return {"complete": document["complete"], "cut_by": _clip(cut_by, 20) if isinstance(cut_by, str) else None, "cut": cut,
            "unverified": _clip(unverified, 200) if isinstance(unverified, str) else None}


def cmd_candidates(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = _run(root, args.run)
    folder = Path(args.dir) if os.path.isabs(args.dir) else root / args.dir
    try:
        out = confine_out(run_dir, args.out or str(run_dir / "candidates" / ("dast-%s.json" % args.tool)))
        result = candidates(args.tool, folder, run_dir=run_dir)
    except ValueError as exc:
        raise Exit(2, str(exc))
    out.parent.mkdir(parents=True, exist_ok=True)
    state = scan_status(folder) if args.tool == "zap" else None
    if state is not None:
        result["scan"] = state
    try:
        settled = importkit.settle(run_dir, out, result, replace=args.replace)
    except ValueError as exc:
        raise Exit(2, str(exc))
    write_json_atomic(out, result)
    summary = {"out": str(out), "candidates": len(result["candidates"]), "skipped": result["skipped"],
               "files": result["files"], "over_limit": result["over_limit"]}
    summary.update({key: settled[key] for key in ("already_listed", "kept_from_earlier", "replaced")})
    by_rule: Dict[str, int] = {}
    for candidate in result["candidates"]:
        by_rule[candidate["oracle"]] = by_rule.get(candidate["oracle"], 0) + 1      # one cause often shows as many candidates (a missing header on every route)
    biggest = sorted(by_rule.items(), key=lambda item: (-item[1], item[0]))
    summary["by_rule"] = dict(biggest[:BY_RULE_SHOWN])
    summary["by_rule_more"] = max(0, len(biggest) - BY_RULE_SHOWN)
    for note in importkit.settle_notes(settled, out):
        sys.stderr.write(note + "\n")
    if state is not None:
        summary.update(state)
        if state["complete"] is False:
            sys.stderr.write("the %s run is not complete (%s): a scan with no candidate in it is not a pass\n"
                             % (args.tool, ("cut by %s" % state["cut_by"]) if state["cut_by"] else state["unverified"] or "it did not end normally"))
        elif state["complete"] is None:
            sys.stderr.write("the %s run is not verified as complete (%s): a scan with no candidate in it is not a pass\n" % (args.tool, state["unverified"]))
    sys.stdout.write(json.dumps(summary) + "\n")
    if result["files"] == 0:
        sys.stderr.write("no %s report could be read in %s: a scan that did not report is not a pass\n"
                         % (args.tool, _clip(args.dir, 100)))
        return 5
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dast_import.py", description="Dynamic scanner reports as finding candidates.",
                                     allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn the report of a scanner run into candidates and evidence", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--tool", required=True, choices=TOOLS)
    p.add_argument("--dir", required=True, metavar="DIR", help="the scanner's folder under the run's dast/ folder")
    p.add_argument("--out", metavar="FILE", help="default: candidates/dast-<tool>.json in the run folder; any path must lie in "
                                                 "the run's candidates/ or verify/")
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
