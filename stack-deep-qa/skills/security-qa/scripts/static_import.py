"""Static scanner results as finding candidates, and the triage decisions that turn candidates into findings.

`candidates` reads what `static_scan.py run` and `mobsec_cmd.py` left under `runs/<run>/evidence/security/<tool>/` (every `.sarif` file,
TruffleHog's `.ndjson` and MobSF's reduced report `mobsf.json`) and returns `{candidates, skipped, files, over_limit}` (plus `over_limit_by_severity` when the cap dropped
candidates). A second run, or a second surface's run, merges into the same candidates file by id: the candidates of both stay, and a fresh one replaces the earlier one of its id in place. The tool of a
result is the name of the folder it is in, never what the file says about itself, and only the tools of `ORACLE_OF` are read. A candidate has
the finding fields of `findings.CANDIDATE_FIELDS` plus `id` (`SEC-` and 8 hex digits of the sha16 of tool and
signature), `tool`, `oracle_level` 1 and `reproductions` `{"passed": 1, "attempts": 1}`. The signature is
`ruleId|file|startLine`, with `|MASTG-TEST-nnnn` after it when the tool gives the OWASP MASTG test of the rule (a SARIF rule that
names one in its properties or its help, and a MobSF rule that names one in its metadata): a secret value never takes part in it, and a secret candidate's title is the rule's name, never
the scanner's message, which some scanners fill with the match. A found secret is at least `high`, except that a generic rule (`_GENERIC_SECRET`: a generic key, a private key block, a password, a JWT) that the scanner could not verify is `low`, with the suffix
`FIXTURE_SUFFIX_TEXT` in its title, when its path is in a test, example or doc folder or is an example, sample or doc file (`_fixture_path`): a provider's own key shape, a cloud key id, a bot token or a verified
result keeps `high` wherever it sits. The candidate stays in the list with the same id, and a decision can rate it back with `severity`.

A dependency candidate (`sca`) whose message names its package (Trivy's `Package:` lines, OSV-Scanner's `Package 'NAME@V' is vulnerable to 'ID'`) is titled `NAME@V: <advisory id>` and carries `package`, `version`
and `fixed_version` (they stay out of findings, which keep `findings.CANDIDATE_FIELDS` only), and `expected` names the upgrade. Candidates of OSV-Scanner and Trivy that name the same package, version and file and share an advisory id
(compared case-insensitively) are one: the first by severity keeps its id and gains `also_reported_by` and `advisory_ids`, and `merged` counts the folded ones. A Trivy misconfiguration is titled by its rule's name.

A build made with `build_app.py --cleartext-sandbox` carries a test patch (`runs/<run>/mobile/build.json`, `test_patches` holding `cleartext-loopback`, and the `sha256` of the APK). The patch adds a
network security config with a cleartext domain-config for loopback hosts, so the two MobSF rows it causes (`manifest_analysis.has_network_security` and a `network_security` row about clear text whose
scope is a loopback host) are written with severity `info` and a title and text that start `Introduced by the test build (cleartext-loopback):`, never `high`, and the result names the patches in
`test_patches`. This is done only for a MobSF report of that very APK: `mobsec_cmd.py mobsf` records the sha256 of the file it scanned in `mobsf.json` (`scanned_sha256`) and it must equal the build's. Nothing
else is touched: not MobSF's `clear_text_traffic` rule (it fires on the app's own `usesCleartextTraffic="true"`, which the patch never writes), not a base-config row, not a row of another host, not mobsfscan
(it reads the owner's source, not the patched copy), not a scan of another APK of the run. A `build.json` that is missing, a link, too large or not that shape changes nothing.

Everything read here is untrusted: files are regular files that are not links, at most 32 MiB of strict UTF-8, nested at
most 64 levels, at most 50000 results per file and 2000 candidates in all (the most severe are kept); a file or line
that breaks a limit is skipped and counted, and every text passes `secrets_scrub.scrub` (`masking.mask_text` plus the value of every role and target secret).

`add` takes the triage decisions, `{"<candidate id>": {"decision": "accept|reject|known|duplicate", "reason": TEXT}}`: `accept` stores a finding with status `new` (through `findings.from_candidate` and
`findings.add`), `known` stores one with status `known`, `reject` stores nothing, and `duplicate` stores nothing and names the candidate it repeats in `of` (an existing id of the same kind). An entry of `accept`
or `known` may also carry `severity` (recorded as a step "Rated by the triage decision"), `title` (1 to 160 characters) and `expected` (1 to 300), which replace the scanner's in the stored finding; its reason is
kept in the finding as the step `Triage reason: <reason>`. A reason that states the length or prefix of a secret candidate's value is refused. A `DAST-` id of `candidates/*.json` (what `dast_import.py candidates`
wrote) can be rejected or marked a duplicate here, so the decision leaves a record; `accept` and `known` are refused for it, because a dynamic candidate needs two reproductions first (`dast_cmd.py replay`, then
`findings.py add --candidate`). Every decision with its masked reason goes to `runs/<run>/triage.json`. A decision file with one bad entry changes nothing.

Exit codes: 0 ok, 2 usage (a bad run, candidate id or decision), 5 no input could be read or the state cannot be written.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import ipaddress
import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, loads_bounded, paths, read_json, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import secrets_scrub  # noqa: E402

ORACLE_OF = {"opengrep": "sast", "osv-scanner": "sca", "trivy": "sca", "zizmor": "iac", "betterleaks": "secrets",
             "trufflehog": "secrets", "mobsfscan": "sast", "mobsf": "sast"}     # trivy: the default; `oracle_of` tells its IaC rules apart
MAX_CANDIDATES = 2000
LIMITS = {"file_bytes": 32 * 1024 * 1024, "line_bytes": 1024 * 1024, "depth": 64, "results_per_file": 50000,
          "decisions_bytes": 1024 * 1024}
DECISIONS = ("accept", "reject", "known", "duplicate")
ENTRY_KEYS = ("decision", "reason", "severity", "title", "expected", "of")
STORING = ("accept", "known")                                        # the decisions that store a finding
TEXT_CHARS = 300
TITLE_CHARS = 160
REASON_CHARS = 500
SEVERITY_RANK = {name: n for n, name in enumerate(findings.SEVERITIES)}
LEVELS = {"error": "high", "warning": "medium", "note": "low", "none": "info"}
SCHEMA = "deep-qa/static-triage@1"
ID_RE = re.compile(r"(?:SEC|DAST)-[0-9a-f]{8}", re.ASCII)     # a static candidate, or a dynamic one (`dast_import.py candidates`) that can only be rejected or marked a duplicate here
# a reason that states how long a secret is or how it begins leaks part of it
_SECRET_SIZE = re.compile(r"\b\d+[ -]?(?:chars?|characters?|bytes?|digits?|symbols?)\b|\blength\b|\b(?:starts?|starting|begins?|beginning)\s+with\b|\bprefix(?:ed)?\b|\bfirst\s+\d*\s*(?:chars?|characters?)\b", re.I)
MOBSF_SCHEMA = "deep-qa/mobsf-report@1"                    # the document `static_scan.reduce_mobsf` writes (a test keeps the two equal)
MOBSF_FILE = "mobsf.json"
BUILD_FILE = ("mobile", "build.json")                       # `build_app.py`'s result of the run: its `test_patches` name what was done to the copy that was built
INTRODUCED = "Introduced by the test build (%s): "
_CLEARTEXT_TEXT = re.compile(r"clear[ _-]?text", re.I)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MASTG = re.compile(r"MASTG-TEST-[0-9]{4}", re.ASCII)
_CWE_TAG = re.compile(r"cwe-0*([1-9][0-9]{0,5})(?![0-9])", re.I | re.ASCII)
_IAC_RULE = re.compile(r"(?:AVD-|DS-?[0-9]|KSV-?[0-9])")     # `DS-0002` (Trivy 0.69) and `DS002`; not `DSA-`, a Debian advisory
# Opengrep names a rule after the config path it was given (`rules.dq-python-pickle-load` for `/rules/dq-python-pickle-load.json`)
_OWN_RULE = re.compile(r"(?:[A-Za-z0-9_-]+\.)+(dq-[A-Za-z0-9-]+)")
_SPACE = re.compile(r"\s+")
# the dependency scanners' own message shapes: Trivy writes one `Name: value` line per field, OSV-Scanner one sentence
_TRIVY_LINE = {name: re.compile(pattern, re.M) for name, pattern in (
    ("package", r"^Package:[ \t]*(\S[^\n]*?)[ \t]*$"), ("version", r"^Installed Version:[ \t]*(\S[^\n]*?)[ \t]*$"),
    ("fixed", r"^Fixed Version:[ \t]*(\S[^\n]*?)[ \t]*$"), ("advisory", r"^Vulnerability(?:[ \t]+ID:?)?[ \t]+(\S+)[ \t]*$"),
    ("message", r"^Message:[ \t]*(\S[^\n]*?)[ \t]*$"))}
_OSV_SENTENCE = re.compile(r"Package '([^']+)@([^'@]+)' is vulnerable to '([^']+)'(?: \(also known as ([^)]*)\))?")
_QUOTED = re.compile(r"'([^']+)'")
_ADVISORY_ID = re.compile(r"(?<![A-Za-z0-9])(?:CVE-[0-9]{4}-[0-9]{4,}|GHSA(?:-[0-9a-z]{4}){3})(?![A-Za-z0-9])", re.I | re.ASCII)
# a secret in a test, example or doc path is a fixture far more often than a leak
FIXTURE_SEGMENTS = frozenset(("test", "tests", "__tests__", "spec", "fixtures", "fixture", "testdata", "mocks", "examples", "example", "docs", "samples"))
FIXTURE_SUFFIXES = (".example", ".sample", ".md", ".rst")
FIXTURE_SUFFIX_TEXT = " (path looks like a test, example or doc)"
# only a rule that matches any text of a kind (a generic key, a private key block, a password, a JWT) is rated down there: a provider's own key shape (a cloud key id, a bot token) keeps its rating
_GENERIC_SECRET = re.compile(r"generic|entropy|password|passwd|private[-_ ]?key|jwt|auth[-_ ]?header|basic[-_ ]?auth|^(?:uri|jdbc)$", re.I)
ADVISORY_TOOLS = ("osv-scanner", "trivy")                    # the two dependency scanners whose reports of one advisory are merged
MAX_ADVISORY_IDS = 10


class Exit(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- mapping

def oracle_of(tool: str, rule_id: str) -> str:
    """The oracle of a result: the tool's own, except that Trivy reports misconfigurations (`iac`) and packages (`sca`)."""
    if tool == "trivy" and _IAC_RULE.match(rule_id):
        return "iac"
    return ORACLE_OF[tool]


def _properties(node: object) -> Dict[str, Any]:
    props = node.get("properties") if isinstance(node, dict) else None
    return props if isinstance(props, dict) else {}


def _score(node: object) -> Optional[float]:
    value = _properties(node).get("security-severity")
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def severity_of(result: dict, rule: dict) -> str:
    """`security-severity` of the result, else of its rule (9.0 critical, 7.0 high, 4.0 medium, above 0 low); without
    one, the `level` of the result, else the rule's default level, else SARIF's default `warning`."""
    score = _score(result)
    if score is None:
        score = _score(rule)
    if score is not None:
        for floor, name in ((9.0, "critical"), (7.0, "high"), (4.0, "medium")):
            if score >= floor:
                return name
        if score > 0:
            return "low"
    level = result.get("level") if isinstance(result, dict) else None
    if not isinstance(level, str):
        default = rule.get("defaultConfiguration") if isinstance(rule, dict) else None
        level = default.get("level") if isinstance(default, dict) else None
    return LEVELS.get(level, "medium") if isinstance(level, str) else "medium"


def cwe_of(rule: dict) -> Optional[str]:
    """The first `CWE-n` or `external/cwe/cwe-n` among the rule's tags."""
    tags = _properties(rule).get("tags")
    if isinstance(tags, list):
        for tag in tags:
            found = _CWE_TAG.search(tag) if isinstance(tag, str) else None
            if found:
                return "CWE-%d" % int(found.group(1))
    return None


# ---------------------------------------------------------------- small readers of untrusted JSON

def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _int(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _clip(text: str, limit: int) -> str:
    return importkit.clip(text, limit, values=False)


def _part(text: str) -> str:
    """A signature part: no `|`, never empty."""
    return _SPACE.sub(" ", text.replace("|", "_")).strip()[:200] or "-"


_sha16 = importkit.sha16


def relative_path(uri: str) -> str:
    """The project-relative path of an artifact URI: `file://` and the container's `/src/` are not part of it, and
    empty, `.` and `..` segments are dropped."""
    text = uri[7:] if uri.startswith("file://") else uri
    text = text.replace("\\", "/")
    if text == "/src" or text.startswith("/src/"):
        text = text[4:]
    return "/".join(s for s in text.split("/") if s not in ("", ".", ".."))


def _fixture_path(file: str) -> bool:
    """Whether a project-relative path sits in a folder named like a test, example or doc folder (`FIXTURE_SEGMENTS`) or ends like an example, sample or doc file (`FIXTURE_SUFFIXES`)."""
    parts = file.lower().split("/")
    return any(part in FIXTURE_SEGMENTS for part in parts[:-1]) or parts[-1].endswith(FIXTURE_SUFFIXES)


def _norm_id(text: str) -> str:
    """An advisory id as it is compared and shown: `CVE-` ids in upper case, `GHSA-` ids with the lower-case rest GitHub issues them with."""
    text = text.strip()
    return "GHSA-" + text[5:].lower() if text.upper().startswith("GHSA-") else text.upper()


def _advisory(tool: str, message: str) -> Optional[Dict[str, Any]]:
    """What a dependency scanner's result message says about the advisory: `{package, version, fixed (or None), advisory (the id it names, or None), ids}` (`ids`: every advisory id the
    message names, normalised, in order), read from Trivy's `Package:`, `Installed Version:`, `Fixed Version:` and `Vulnerability` lines or OSV-Scanner's `Package 'NAME@V' is vulnerable to 'ID'
    (also known as 'ID2')`. None for any other message, or when the package or its version is not there: the caller then keeps the scanner's own text."""
    if tool == "trivy":
        found = {name: (pattern.search(message).group(1) if pattern.search(message) else None) for name, pattern in _TRIVY_LINE.items()}
        if not found["package"] or not found["version"]:
            return None
        package, version, fixed, advisory = found["package"], found["version"], found["fixed"], found["advisory"]
        named = [advisory] if advisory else []
    elif tool == "osv-scanner":
        sentence = _OSV_SENTENCE.search(message)
        if sentence is None:
            return None
        package, version, advisory, fixed = sentence.group(1), sentence.group(2), sentence.group(3), None
        named = [advisory] + _QUOTED.findall(sentence.group(4) or "")
    else:
        return None
    ids: List[str] = []
    for text in named + _ADVISORY_ID.findall(message):
        text = _norm_id(_clip(text, 60))
        if text and text not in ids:
            ids.append(text)
    return {"package": package, "version": version, "fixed": fixed, "advisory": advisory, "ids": ids}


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


# ---------------------------------------------------------------- building candidates

class _Builder:
    def __init__(self) -> None:
        self.found: Dict[str, Dict[str, Any]] = {}
        self.invalid = 0
        self.over = 0
        self.merged = 0                                      # dependency candidates folded into another scanner's report of the same advisory
        self.merged_ids: List[str] = []                      # the ids of those folded candidates (an earlier candidates file may still hold them: `cmd_candidates` drops them there)
        self.advisories: Dict[str, List[str]] = {}           # candidate id -> the advisory ids its result named (kept for the merge only: never written)
        self.over_by_severity: Dict[str, int] = {}              # the candidates the cap dropped, by severity (a result beyond `results_per_file` is in `over` only: it was never read)
        self.scanned = ""                                    # the sha256 of the file MobSF scanned, as `mobsec_cmd.py mobsf` recorded it ("" when the evidence has none)

    def add(self, tool: str, rule_id: str, file: str, line: Optional[int], *, severity: str, message: str,
            cwe: Optional[str], mastg: Optional[str] = None, summary: str = "", verified: bool = False) -> None:
        oracle = oracle_of(tool, rule_id)
        secret = oracle == "secrets"
        if secret and SEVERITY_RANK[severity] > SEVERITY_RANK["high"]:
            severity = "high"
        if secret and cwe is None:
            cwe = "CWE-798"
        fixture = secret and not verified and _GENERIC_SECRET.search(rule_id) is not None and _fixture_path(file)
        if fixture:
            severity = "low"
        signature = "%s|%s|%d" % (_part(rule_id), _part(file), line or 0) + ("|" + mastg if mastg else "")
        cid = "SEC-" + _sha16("%s|%s" % (tool, signature))[:8]
        known = self.found.get(cid)
        if known is not None:
            if SEVERITY_RANK[severity] < SEVERITY_RANK[known["severity"]]:
                known["severity"] = severity
            return
        shown = _clip(rule_id, 100) or "-"
        # a scanner's message can hold the match: a secret candidate never quotes it
        title = "Secret detected: %s%s" % (shown, FIXTURE_SUFFIX_TEXT if fixture else "") if secret else (_clip(message, TITLE_CHARS) or shown)
        fields: Dict[str, Any] = {
            "id": cid, "tool": tool, "title": title, "surface": "security", "kind": "security", "severity": severity,
            "oracle": oracle, "route": file or "(project)", "signature": signature, "rule_id": shown,
            "oracle_level": 1, "reproductions": {"passed": 1, "attempts": 1}}
        if not secret:
            fields["actual"] = _clip(message, TEXT_CHARS) or shown
        if oracle == "sca":
            self._describe_package(fields, tool, shown, message, summary)
        elif oracle == "iac" and tool == "trivy":
            # Trivy reports line 1 for a Dockerfile misconfiguration whatever the instruction: the location stays what the scanner gives. The title is the rule's name, not the scanner's message.
            said = _TRIVY_LINE["message"].search(message)
            text = _clip(summary or (said.group(1) if said else "") or shown, 100)
            fields["title"] = shown if text == shown else "%s: %s" % (shown, text)
        if cwe:
            fields["cwe"] = cwe
        location: Dict[str, Any] = {}
        if file:
            location["file"] = file
            if line:
                location["line"] = line
        if location:
            fields["location"] = location
        try:
            findings.normalize(findings.from_candidate(fields, confidence="medium", oracle_level=1, reproductions=1))
        except findings.FindingError:
            self.invalid += 1
            return
        self.found[cid] = fields

    def _describe_package(self, fields: Dict[str, Any], tool: str, shown: str, message: str, summary: str) -> None:
        """A dependency candidate names its package, installed and fixed version and advisory, when the scanner's message does: the title is `NAME@V: <advisory id>`, `expected` the upgrade, `actual` the
        advisory's first sentence (the rule's own short description). A message of another shape changes nothing."""
        advisory = _advisory(tool, message)
        if advisory is None:
            return
        fields["package"], fields["version"] = _clip(advisory["package"], 100), _clip(advisory["version"], 100)
        fields["title"] = _clip("%s@%s: %s" % (fields["package"], fields["version"], advisory["advisory"] or shown), TITLE_CHARS)
        if advisory["fixed"]:
            fields["fixed_version"] = _clip(advisory["fixed"], 100)
            fields["expected"] = _clip("Upgrade %s to %s or later" % (fields["package"], fields["fixed_version"]), TEXT_CHARS)
        if summary:
            fields["actual"] = _clip(re.split(r"(?<=[.!?])\s", summary.strip(), maxsplit=1)[0], TEXT_CHARS) or fields["actual"]
        self.advisories[fields["id"]] = list(dict.fromkeys([_norm_id(_clip(shown, 60))] + advisory["ids"]))

    def _merge_advisories(self) -> None:
        """One advisory that both dependency scanners report (a GHSA id from one, a CVE id from the other) is one candidate: those of `ADVISORY_TOOLS` that name the same package, version and file
        and share an advisory id are folded into the first of them by severity, then tool order, which keeps its id and gains `also_reported_by` and `advisory_ids`."""
        groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for candidate in self.found.values():
            if candidate["tool"] in ADVISORY_TOOLS and candidate["id"] in self.advisories and candidate.get("package") and candidate.get("version"):
                groups.setdefault((candidate["package"], candidate["version"], candidate["route"]), []).append(candidate)
        for members in groups.values():
            members.sort(key=lambda c: (SEVERITY_RANK[c["severity"]], c["tool"], c["signature"]))
            ids = [set(self.advisories[m["id"]]) for m in members]
            root = list(range(len(members)))

            def find(i: int) -> int:
                while root[i] != i:
                    root[i] = root[root[i]]
                    i = root[i]
                return i

            for i in range(len(members)):
                for j in range(i + 1, len(members)):
                    if members[i]["tool"] != members[j]["tool"] and ids[i] & ids[j]:
                        root[find(j)] = find(i)
            parts: Dict[int, List[int]] = {}
            for i in range(len(members)):
                parts.setdefault(find(i), []).append(i)
            for part in parts.values():
                if len(part) < 2:
                    continue
                kept = members[min(part)]
                others = [members[i] for i in sorted(part) if members[i] is not kept]
                reported_by = sorted({o["tool"] for o in others} - {kept["tool"]})
                if reported_by:
                    kept["also_reported_by"] = reported_by
                kept["advisory_ids"] = sorted(set().union(*(ids[i] for i in part)))[:MAX_ADVISORY_IDS]
                for other in others:
                    del self.found[other["id"]]
                    self.merged += 1
                    self.merged_ids.append(other["id"])

    def build(self) -> List[Dict[str, Any]]:
        self._merge_advisories()
        ordered = sorted(self.found.values(), key=lambda c: (SEVERITY_RANK[c["severity"]], c["tool"], c["signature"]))
        self.over += max(0, len(ordered) - MAX_CANDIDATES)
        for dropped in ordered[MAX_CANDIDATES:]:
            self.over_by_severity[dropped["severity"]] = self.over_by_severity.get(dropped["severity"], 0) + 1
        return ordered[:MAX_CANDIDATES]


def _texts(node: object, depth: int = 4) -> List[str]:
    """Every string of a small JSON value (a rule's properties), at most four levels down."""
    if isinstance(node, str):
        return [node]
    if depth and isinstance(node, list):
        return [t for item in node[:100] for t in _texts(item, depth - 1)]
    if depth and isinstance(node, dict):
        return [t for item in list(node.values())[:100] for t in _texts(item, depth - 1)]
    return []


def mastg_of(*nodes: object) -> Optional[str]:
    """The first OWASP MASTG test id (`MASTG-TEST-0235`) that a rule names in the strings of `nodes` (its properties and tags, its help text)."""
    for node in nodes:
        for text in _texts(node):
            found = _MASTG.search(text)
            if found:
                return found.group(0)
    return None


def _read_sarif(builder: _Builder, tool: str, data: bytes) -> None:
    document = _dict(loads_bounded(data.decode("utf-8"), LIMITS["depth"]))
    for run in _list(document.get("runs")):
        run = _dict(run)
        rules = _list(_dict(_dict(run.get("tool")).get("driver")).get("rules"))
        by_id = {r["id"]: r for r in rules if isinstance(r, dict) and isinstance(r.get("id"), str)}
        results = _list(run.get("results"))
        builder.over += max(0, len(results) - LIMITS["results_per_file"])
        for result in results[:LIMITS["results_per_file"]]:
            result = _dict(result)
            rule_id = _str(result.get("ruleId"))
            index = _int(result.get("ruleIndex"))
            rule = by_id.get(rule_id) or (_dict(rules[index]) if index is not None and 0 <= index < len(rules) else {})
            rule_id = rule_id or _str(_dict(rule).get("id"))
            if tool == "opengrep":
                own = _OWN_RULE.fullmatch(rule_id)
                rule_id = own.group(1) if own else rule_id
            if not rule_id:
                builder.invalid += 1
                continue
            location = _dict(_list(result.get("locations"))[0] if _list(result.get("locations")) else None)
            physical = _dict(location.get("physicalLocation"))
            uri = _dict(physical.get("artifactLocation")).get("uri")
            line = _int(_dict(physical.get("region")).get("startLine"))
            cwe = cwe_of(rule) or (cwe_of({"properties": {"tags": [rule_id]}}) if rule_id.upper().startswith("CWE-")
                                   else None)
            builder.add(tool, rule_id, relative_path(uri) if isinstance(uri, str) else "", line if line and line > 0 else None,
                        severity=severity_of(result, rule), message=_str(_dict(result.get("message")).get("text")),
                        cwe=cwe, mastg=mastg_of(_properties(rule), _dict(rule.get("help")).get("text")),
                        summary=_str(_dict(rule.get("shortDescription")).get("text")),
                        verified=any(_properties(result).get(key) is True for key in ("verified", "validated")))


def _read_mobsf(builder: _Builder, data: bytes) -> None:
    """The findings of `mobsf.json`, the reduced report (`static_scan.reduce_mobsf`): one candidate per rule, file and line (a rule with no file is one
    candidate for the app). A document of another schema is refused (ValueError)."""
    document = _dict(loads_bounded(data.decode("utf-8"), LIMITS["depth"]))
    if document.get("schema") != MOBSF_SCHEMA:
        raise ValueError("not a MobSF evidence document")
    scanned = document.get("scanned_sha256")
    builder.scanned = scanned if isinstance(scanned, str) and _SHA256.fullmatch(scanned) else ""
    rows = _list(document.get("findings"))
    builder.over += max(0, len(rows) - LIMITS["results_per_file"])
    for row in rows[:LIMITS["results_per_file"]]:
        row = _dict(row)
        rule = _str(row.get("rule"))
        severity = _str(row.get("severity"))
        if not rule or severity not in SEVERITY_RANK:
            builder.invalid += 1
            continue
        cwe = _str(row.get("cwe"))
        mastg = _str(row.get("mastg"))
        where = [(_str(_dict(f).get("file")), _list(_dict(f).get("lines"))) for f in _list(row.get("files"))] or [("", [])]
        for file, lines in where:
            numbers = [n for n in lines if _int(n) and n > 0] or [None]            # one candidate per line, one for a file with none
            for number in numbers:
                builder.add("mobsf", "%s.%s" % (_str(row.get("section")), rule) if row.get("section") else rule, relative_path(file), number,
                            severity=severity, message=_str(row.get("description")),
                            cwe=cwe if _CWE_TAG.fullmatch(cwe) else None, mastg=mastg if _MASTG.fullmatch(mastg) else None)


def _read_trufflehog(builder: _Builder, data: bytes) -> int:
    """Results of a TruffleHog NDJSON file: the detector, the file and the line, and nothing else. Returns the number
    of lines that were not a result."""
    bad = 0
    lines = data.split(b"\n")
    for raw in lines:
        if not raw.strip():
            continue
        try:
            if len(raw) > LIMITS["line_bytes"]:
                raise ValueError("line too long")
            row = _dict(loads_bounded(raw.decode("utf-8"), LIMITS["depth"]))
        except (ValueError, UnicodeDecodeError):
            bad += 1
            continue
        where = _dict(_dict(_dict(row.get("SourceMetadata")).get("Data")).get("Filesystem"))
        detector = _str(row.get("DetectorName"))
        file, line = _str(where.get("file")), _int(where.get("line"))
        if not detector or not file:
            bad += 1
            continue
        builder.add("trufflehog", detector, relative_path(file), line if line and line > 0 else None, severity="high",
                    message="", cwe=None, verified=row.get("Verified") is True)
    return bad


def _build_record(run_dir: Path) -> Tuple[List[str], str]:
    """`(the names in runs/<run>/mobile/build.json's test_patches that this module knows, its sha256)`; `([], "")` for a file that is missing, a link, too large, not JSON, not that shape or with no sha256."""
    data = _read_regular(Path(run_dir).joinpath(*BUILD_FILE))
    if data is None:
        return [], ""
    try:
        document = _dict(loads_bounded(data.decode("utf-8"), LIMITS["depth"]))
    except (ValueError, UnicodeDecodeError, RecursionError):
        return [], ""
    names, sha = document.get("test_patches"), document.get("sha256")
    if not isinstance(names, list) or not isinstance(sha, str) or _SHA256.fullmatch(sha) is None:
        return [], ""
    return sorted({n for n in names if n == "cleartext-loopback"}), sha


def _loopback(host: str) -> bool:
    """`localhost`, an IPv4 address of 127.0.0.0/8 or `::1`, spelled exactly so (the hosts the patch allows)."""
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip == ipaddress.IPv6Address("::1") if ip.version == 6 else ip.is_loopback


def _caused_by_cleartext_patch(candidate: Dict[str, Any]) -> bool:
    """Whether the cleartext patch itself causes `candidate`, which is only ever a MobSF row: the rule that the app has a network security config (the patch added one; it refuses an app that had
    one), or a row of the network security section about clear text whose scope is a loopback host (the patch's own domain-config). Never `clear_text_traffic`, which MobSF raises for the app's own
    `usesCleartextTraffic="true"`."""
    if candidate.get("tool") != "mobsf":
        return False
    rule = str(candidate.get("rule_id") or "")
    if rule == "manifest_analysis.has_network_security":
        return True
    if not rule.startswith("network_security."):
        return False
    return _loopback(rule[len("network_security."):]) and _CLEARTEXT_TEXT.search(str(candidate.get("actual") or "")) is not None


def _mark_patched(found: Dict[str, Dict[str, Any]], patch: str) -> bool:
    """Mark the candidates the patch causes; True when there was one."""
    prefix = INTRODUCED % patch
    marked = False
    for candidate in found.values():
        if _caused_by_cleartext_patch(candidate):
            candidate["severity"] = "info"
            candidate["title"] = _clip(prefix + candidate["title"], TITLE_CHARS)
            candidate["actual"] = _clip(prefix + str(candidate.get("actual") or candidate["title"]), TEXT_CHARS)
            marked = True
    return marked


def candidates(run_dir: Path) -> dict:
    """The candidates of every scanner folder of `runs/<run>/evidence/security/`: `{candidates, skipped, files,
    over_limit}`. `files` is the number of input files that were read, `skipped` the files and lines that were not,
    `over_limit` the results beyond the limits. `over_limit_by_severity` (`{severity: count}`, only the severities with a count, absent when the cap dropped
    nothing) says how severe the candidates were that the cap of `MAX_CANDIDATES` dropped."""
    with secrets_scrub.active(secrets_scrub.root_of(Path(run_dir))):
        return _candidates(Path(run_dir))


def _candidates(run_dir: Path) -> dict:
    base = Path(run_dir).joinpath(*("evidence", "security"))
    builder = _Builder()
    skipped = files = 0
    try:
        folders = sorted(base.iterdir()) if base.is_dir() else []
    except OSError:
        folders = []
    for folder in folders:
        try:
            names = sorted(folder.iterdir()) if folder.is_dir() and not folder.is_symlink() else []
        except OSError:
            names = []
        for path in names:
            if not (path.suffix in (".sarif", ".ndjson") or (folder.name == "mobsf" and path.name == MOBSF_FILE)):
                continue
            if folder.name not in ORACLE_OF:
                skipped += 1
                continue
            data = _read_regular(path)
            try:
                if data is None:
                    raise ValueError("not a regular file within the limits")
                if path.name == MOBSF_FILE:
                    _read_mobsf(builder, data)
                elif path.suffix == ".sarif":
                    _read_sarif(builder, folder.name, data)
                elif folder.name == "trufflehog":
                    skipped += _read_trufflehog(builder, data)
                else:
                    raise ValueError("not a SARIF file")
            except (ValueError, UnicodeDecodeError, RecursionError):
                skipped += 1
                continue
            files += 1
    patches, build_sha = _build_record(run_dir)
    if "cleartext-loopback" in patches and builder.scanned and builder.scanned == build_sha:      # the report is of the APK that the patched build made
        _mark_patched(builder.found, "cleartext-loopback")
    else:
        patches = []
    built = builder.build()
    result = {"candidates": built, "skipped": skipped + builder.invalid, "files": files, "over_limit": builder.over}
    if builder.merged:
        result["merged"] = builder.merged
        result["merged_ids"] = sorted(builder.merged_ids)       # for `cmd_candidates` only: it is taken off the result before the file is written
    if builder.over_by_severity:
        result["over_limit_by_severity"] = {name: builder.over_by_severity[name] for name in findings.SEVERITIES if name in builder.over_by_severity}
    if patches:
        result["test_patches"] = patches
    return result


# ---------------------------------------------------------------- commands

def _run(root: Path, run_id: str) -> Path:
    try:
        folder = paths.run_dir(root, run_id)
    except ValueError:
        raise Exit(2, "invalid run id")
    if not folder.is_dir():
        raise Exit(2, "no such run: %s" % run_id)
    return folder


def cmd_candidates(args: argparse.Namespace) -> int:
    run_dir = _run(args.root_path, args.run)
    out = confine_out(run_dir, args.out or str(run_dir / "candidates" / "security-static.json"))
    result = candidates(run_dir)
    try:
        settled = importkit.settle(run_dir, out, result, replace=args.replace)
    except ValueError as exc:
        raise Exit(2, str(exc))
    folded = set(result.pop("merged_ids", None) or [])
    if folded:
        # the old file may hold a candidate this run folded into another scanner's report of the same advisory (the scanners' evidence arrived in two imports): `settle` kept it as an
        # earlier candidate, and it would count the advisory twice again
        survivors = [c for c in result["candidates"] if c.get("id") in folded]
        if survivors:
            result["candidates"] = [c for c in result["candidates"] if c.get("id") not in folded]
            settled["kept_from_earlier"] = max(0, settled["kept_from_earlier"] - len(survivors))
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, result)
    summary = {"out": str(out), "candidates": len(result["candidates"]), "skipped": result["skipped"],
               "files": result["files"], "over_limit": result["over_limit"]}
    summary["merged"] = result.get("merged", 0)
    if "over_limit_by_severity" in result:
        summary["over_limit_by_severity"] = result["over_limit_by_severity"]
    summary.update({key: settled[key] for key in ("already_listed", "kept_from_earlier", "replaced")})
    sys.stdout.write(json.dumps(summary) + "\n")
    for note in importkit.settle_notes(settled, out):
        sys.stderr.write(note + "\n")
    if settled["replaced"] > 0 and not args.replace:
        sys.stderr.write("%d candidate(s) were already in %s with the same ids and were refreshed in place; nothing was lost, and decisions live in triage.json\n"
                         % (settled["replaced"], out.name))
    dropped = result.get("over_limit_by_severity")
    if dropped:
        worst = next(name for name in findings.SEVERITIES if name in dropped)
        sys.stderr.write("%d candidate(s) beyond the cap of %d were dropped, the most severe dropped is %s; the rest of the list is kept most severe first\n"
                         % (sum(dropped.values()), MAX_CANDIDATES, worst))
        if worst in ("critical", "high"):
            sys.stderr.write("dropped candidates include high or critical ones: split the scan or raise the question with the human\n")
    if result["files"] == 0:
        sys.stderr.write("no scanner output could be read: run static_scan.py run first; a scan that did not report "
                         "is not a pass\n")
        return 5
    return 0


def _read_decisions(source: str) -> Dict[str, Any]:
    limit = LIMITS["decisions_bytes"]
    try:
        if source == "-":
            data = sys.stdin.buffer.read(limit + 1)
        else:
            with open(source, "rb") as handle:
                data = handle.read(limit + 1)
    except OSError:
        raise Exit(2, "cannot read --decisions")
    if len(data) > limit:
        raise Exit(2, "--decisions is larger than %d bytes" % limit)
    try:
        document = loads_bounded(data.decode("utf-8"), LIMITS["depth"])
    except (ValueError, UnicodeDecodeError):
        raise Exit(2, "--decisions is not UTF-8 JSON")
    if not isinstance(document, dict):
        raise Exit(2, "--decisions is one JSON object of candidate ids")
    return document


def _text(value: object, limit: int, *, lines: bool) -> bool:
    """Whether `value` is 1 to `limit` characters of text with no control character (a line break and a tab only when `lines`)."""
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit and \
        not any(ord(c) < 32 and not (lines and c in "\n\t") for c in value)


def _dynamic_lookup(run_dir: Path) -> Any:
    """The reader of a `DAST-` candidate in the run's `candidates/*.json` (`findings.find_candidate`): Exit 2 for an id that no file, or more than one, carries."""
    def lookup(cid: str) -> Dict[str, Any]:
        try:
            return findings.find_candidate(run_dir, cid)
        except ValueError as exc:
            raise Exit(2, _clip(str(exc), 400))
    return lookup


def _check_decisions(document: Dict[str, Any], known: Dict[str, Dict[str, Any]], dynamic: Any = None) -> Dict[str, Dict[str, Any]]:
    """The decisions of `document`, checked, each `{decision, reason, severity, title, expected, of}` (None for what the entry did not give) with the reason, title and expected text masked, and
    `candidate` (the candidate it rules on). `known` holds the static candidates by id and `dynamic(id)` reads a `DAST-` candidate (Exit 2 when there is none). Exit 2 for anything wrong: one bad entry changes nothing."""
    checked: Dict[str, Dict[str, Any]] = {}
    for cid, entry in document.items():
        if ID_RE.fullmatch(cid) is None:
            raise Exit(2, "%s is not a candidate id (SEC- or DAST- and 8 hex digits)" % _clip(cid, 40))
        if cid.startswith("DAST-"):
            candidate = dynamic(cid) if dynamic is not None else None
            if candidate is None:
                raise Exit(2, "no candidate %s: run dast_import.py candidates again" % cid)
        elif cid in known:
            candidate = known[cid]
        else:
            raise Exit(2, "no candidate %s: run candidates again" % cid)
        if not isinstance(entry, dict) or not {"decision", "reason"} <= set(entry) <= set(ENTRY_KEYS):
            raise Exit(2, "%s: a decision is {\"decision\": ..., \"reason\": ...} and may carry \"severity\", \"title\", \"expected\" and \"of\"" % cid)
        decision, reason, severity = entry["decision"], entry["reason"], entry.get("severity")
        if decision not in DECISIONS:
            raise Exit(2, "%s: decision is one of %s" % (cid, ", ".join(DECISIONS)))
        if cid.startswith("DAST-") and decision in STORING:
            raise Exit(2, "%s: a dynamic candidate is rejected or marked a duplicate here, never accepted: confirm it first: dast_cmd.py replay twice, then findings.py add --candidate" % cid)
        if not _text(reason, REASON_CHARS, lines=True):
            raise Exit(2, "%s: reason is 1 to %d characters of text" % (cid, REASON_CHARS))
        if candidate.get("oracle") == "secrets" and _SECRET_SIZE.search(reason):
            raise Exit(2, "%s: a reason may not state the length or prefix of a secret (that leaks part of the value): name the file, the line and the rule only" % cid)
        if "severity" in entry:
            if severity not in findings.SEVERITIES:
                raise Exit(2, "%s: severity is one of %s" % (cid, ", ".join(findings.SEVERITIES)))
            if decision not in STORING:
                raise Exit(2, "%s: a %s candidate is not stored, so it has no severity to set" % (cid, "rejected" if decision == "reject" else "duplicate"))
        for key, limit in (("title", TITLE_CHARS), ("expected", TEXT_CHARS)):
            if key in entry:
                if decision not in STORING:
                    raise Exit(2, "%s: a %s candidate is not stored, so it has no %s to set" % (cid, "rejected" if decision == "reject" else "duplicate", key))
                if not _text(entry[key], limit, lines=False):
                    raise Exit(2, "%s: %s is 1 to %d characters of text on one line" % (cid, key, limit))
        original = entry.get("of")
        if decision == "duplicate":
            if not isinstance(original, str) or ID_RE.fullmatch(original) is None or original[:3] != cid[:3]:
                raise Exit(2, "%s: a duplicate names the candidate it repeats in \"of\" (an id of the same kind, %s)" % (cid, "DAST-" if cid.startswith("DAST-") else "SEC-"))
            if original == cid:
                raise Exit(2, "%s: a candidate is not a duplicate of itself" % cid)
            if original.startswith("DAST-"):
                dynamic(original)
            elif original not in known:
                raise Exit(2, "no candidate %s: run candidates again" % original)
        elif "of" in entry:
            raise Exit(2, "%s: \"of\" belongs to a duplicate decision only" % cid)
        checked[cid] = {"decision": decision, "reason": secrets_scrub.scrub(reason.strip()), "severity": severity, "of": original,
                        "title": secrets_scrub.scrub(entry["title"].strip()) if "title" in entry else None,
                        "expected": secrets_scrub.scrub(entry["expected"].strip()) if "expected" in entry else None, "candidate": candidate}
    return checked


def cmd_add(args: argparse.Namespace) -> int:
    with secrets_scrub.active(args.root_path):
        return _add(args)


def _add(args: argparse.Namespace) -> int:
    run_dir = _run(args.root_path, args.run)
    known = {c["id"]: c for c in candidates(run_dir)["candidates"]}
    decisions = _check_decisions(_read_decisions(args.decisions), known, _dynamic_lookup(run_dir))
    raws: Dict[str, Dict[str, Any]] = {}
    for cid, entry in decisions.items():
        if entry["decision"] not in STORING:
            continue
        raw = findings.from_candidate(known[cid], confidence="medium", oracle_level=1, reproductions=1)
        if entry["severity"] is not None:
            findings.rate(raw, severity=entry["severity"], by="the triage decision")
        for key in ("title", "expected"):
            if entry[key] is not None:
                raw[key] = entry[key]
        raw["steps"] = list(raw.get("steps") or []) + ["Triage reason: %s" % entry["reason"]]
        if entry["decision"] == "known":
            raw["status"] = "known"
        try:
            findings.normalize(raw)
        except findings.FindingError as exc:
            raise Exit(2, "%s cannot be stored: %s" % (cid, exc))
        raws[cid] = raw
    stored: Dict[str, str] = {}
    created = 0
    try:
        for cid, raw in raws.items():
            finding, was_new = findings.add(run_dir, raw)
            stored[cid] = finding["id"]
            created += 1 if was_new else 0
    except RuntimeError as exc:
        raise Exit(5, str(exc))
    path = run_dir / "triage.json"
    try:
        document = _dict(read_json(path, {}))
    except ValueError:
        raise Exit(5, "triage.json is not valid JSON")
    table = _dict(document.get("decisions"))
    for cid, entry in decisions.items():
        table[cid] = {"decision": entry["decision"], "reason": entry["reason"], "tool": entry["candidate"].get("tool"),
                      "signature": entry["candidate"].get("signature"), "finding": stored.get(cid)}
        if entry["severity"] is not None:
            table[cid]["severity"] = entry["severity"]
        if entry["of"] is not None:
            table[cid]["of"] = entry["of"]
    write_json_atomic(path, {"schema": SCHEMA, "decisions": table})
    counts = {name: sum(1 for e in decisions.values() if e["decision"] == name) for name in DECISIONS}
    sys.stdout.write(json.dumps({"triage": str(path), "findings_created": created, **counts}) + "\n")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="static_import.py",
                                     description="Static scanner results as finding candidates, and triage decisions.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn the scanner results of a run into candidates", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--out", metavar="FILE", help="default: candidates/security-static.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.add_argument("--replace", action="store_true", help="write only the fresh candidates over the file (the default merges them with the candidates it already holds, by id)")
    p.set_defaults(func=cmd_candidates)
    p = sub.add_parser("add", help="store the accepted candidates as findings and record every decision",
                       allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--decisions", required=True, metavar="FILE|-",
                   help="a JSON object {candidate id: {decision, reason[, severity, title, expected, of]}}; - reads standard input; decision is accept, known, reject or duplicate; "
                        "severity (critical, high, medium, low or info), title and expected are the triager's own and replace the scanner's for a stored finding; a duplicate names the "
                        "candidate it repeats in of; a DAST- id can only be rejected or marked a duplicate (confirm it first: dast_cmd.py replay twice, then findings.py add --candidate)")
    p.set_defaults(func=cmd_add)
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
