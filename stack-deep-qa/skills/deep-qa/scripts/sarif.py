"""SARIF 2.1.0 export of confirmed security findings, and the merge of SARIF files from several tools.

The export carries only what a code-scanning service can act on: confirmed `security` findings. The
merge keeps every run of every input in order and drops a result that an earlier position already holds: the same
tool, the same rule and the same fingerprint (or the same file and line). Two tools that report one spot keep both
results, because they are two opinions; one tool's repeat is dropped. The export keeps one result per `dedup_key`.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import common  # noqa: E402,F401  (puts the guard scripts on sys.path)
from findings import SEVERITIES, is_confirmed  # noqa: E402

SARIF_VERSION = "2.1.0"
SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
TOOL_NAME = "stack-deep-qa"
INFORMATION_URI = "https://github.com/Agents-Store/claude-plugins"
FINGERPRINT_KEY = "deepQa/v1"
LEVEL = {"critical": "error", "high": "error", "medium": "warning", "low": "note", "info": "note"}
SECURITY_SEVERITY = {"critical": "9.5", "high": "8.0", "medium": "5.5", "low": "3.0", "info": "0.0"}


def _rule_id(finding: Mapping) -> str:
    return finding.get("rule_id") or finding.get("cwe") or finding["oracle"]


def _locations(finding: Mapping) -> List[dict]:
    location = finding.get("location") or {}
    if "file" in location:
        physical: Dict[str, Any] = {"artifactLocation": {"uri": location["file"]}}
        if "line" in location:
            physical["region"] = {"startLine": location["line"]}
        return [{"physicalLocation": physical}]
    if "uri" in location:
        return [{"physicalLocation": {"artifactLocation": {"uri": location["uri"]}}}]
    return []


def _new_document(runs: List[dict]) -> dict:
    return {"$schema": SARIF_SCHEMA, "version": SARIF_VERSION, "runs": runs}


def findings_to_sarif(findings: List[dict], *, tool_version: str) -> dict:
    """One SARIF run holding the confirmed security findings; the rules carry the worst severity seen."""
    rules: Dict[str, dict] = {}
    results: List[dict] = []
    seen_keys = set()
    for finding in findings:
        if finding.get("kind") != "security" or not is_confirmed(finding):
            continue
        if finding["dedup_key"] in seen_keys:           # the first finding of a dedup key is the one that is reported
            continue
        seen_keys.add(finding["dedup_key"])
        rule_id = _rule_id(finding)
        rank = SEVERITIES.index(finding["severity"])
        rule = rules.get(rule_id)
        if rule is None:
            tags = ["security"] + ([finding["cwe"]] if finding.get("cwe") else [])
            rule = rules[rule_id] = {"id": rule_id, "shortDescription": {"text": finding["title"]},
                                     "properties": {"tags": tags, "security-severity": SECURITY_SEVERITY[finding["severity"]]},
                                     "_rank": rank}
        elif rank < rule["_rank"]:
            rule["_rank"] = rank
            rule["properties"]["security-severity"] = SECURITY_SEVERITY[finding["severity"]]
        result: Dict[str, Any] = {"ruleId": rule_id, "level": LEVEL[finding["severity"]],
                                  "message": {"text": finding["title"]},
                                  "partialFingerprints": {FINGERPRINT_KEY: finding["dedup_key"]}}
        locations = _locations(finding)
        if locations:
            result["locations"] = locations
        results.append(result)
    driver = {"name": TOOL_NAME, "version": tool_version, "informationUri": INFORMATION_URI,
              "rules": [{k: v for k, v in rule.items() if k != "_rank"} for rule in rules.values()]}
    return _new_document([{"tool": {"driver": driver}, "results": results}])


# ---------------------------------------------------------------- merge

def _artifact_uri(location: object, run: Mapping) -> Optional[str]:
    """The artifact URI of a SARIF location, resolving `index` through the run's artifacts."""
    if not isinstance(location, dict):
        return None
    physical = location.get("physicalLocation")
    artifact = physical.get("artifactLocation") if isinstance(physical, dict) else None
    if not isinstance(artifact, dict):
        return None
    uri = artifact.get("uri")
    if isinstance(uri, str):
        return uri
    index, artifacts = artifact.get("index"), run.get("artifacts") if isinstance(run, dict) else None
    if isinstance(index, int) and not isinstance(index, bool) and isinstance(artifacts, list) \
            and 0 <= index < len(artifacts) and isinstance(artifacts[index], dict):
        located = artifacts[index].get("location")
        if isinstance(located, dict) and isinstance(located.get("uri"), str):
            return located["uri"]
    return None


def _hashable(value: object) -> object:
    return value if value is None or isinstance(value, (str, int, float)) else repr(value)


def _driver_name(run: object) -> object:
    tool = run.get("tool") if isinstance(run, dict) else None
    driver = tool.get("driver") if isinstance(tool, dict) else None
    name = driver.get("name") if isinstance(driver, dict) else None
    return name if isinstance(name, str) else None


def _fingerprint(result: dict) -> Optional[str]:
    """The first partial fingerprint that holds a value: a scanner that leaves one empty (Betterleaks writes an
    empty `commitSha` for a folder scan) must not make every result of a rule the same finding."""
    fingerprints = result.get("partialFingerprints")
    if isinstance(fingerprints, dict):
        for value in fingerprints.values():
            if value is not None and str(value) != "":
                return str(value)
    return None


def result_key(result: dict, run: dict) -> tuple:
    """What makes two results the same finding: `(tool name, ruleId, fingerprint)`, or `(tool name, ruleId, (uri,
    line))` when the result carries no fingerprint. The tool and the rule come first: two tools, or two rules, that
    point at one line are two findings."""
    tool, rule = _driver_name(run), _hashable(result.get("ruleId"))
    fingerprint = _fingerprint(result)
    if fingerprint is not None:
        return (tool, rule, fingerprint)
    locations = result.get("locations")
    first = locations[0] if isinstance(locations, list) and locations else None
    uri = _artifact_uri(first, run)
    physical = first.get("physicalLocation") if isinstance(first, dict) else None
    region = physical.get("region") if isinstance(physical, dict) else None
    line = region.get("startLine") if isinstance(region, dict) else None
    return (tool, rule, (uri, _hashable(line)))


def merge(docs: Sequence[dict]) -> dict:
    """All runs of all inputs, in order, without a result that an earlier position already holds."""
    seen = set()
    runs: List[dict] = []
    for index, doc in enumerate(docs):
        if not isinstance(doc, dict) or not isinstance(doc.get("runs"), list):
            raise ValueError("input %d is not a SARIF document with a runs list" % index)
        for run in doc["runs"]:
            if not isinstance(run, dict):
                raise ValueError("input %d holds a run that is not an object" % index)
            results = run.get("results")
            if not isinstance(results, list):
                runs.append(run)
                continue
            kept = []
            for result in results:
                if isinstance(result, dict):
                    key = result_key(result, run)
                    if key in seen:
                        continue
                    seen.add(key)
                kept.append(result)
            runs.append(dict(run, results=kept))
    return _new_document(runs)
