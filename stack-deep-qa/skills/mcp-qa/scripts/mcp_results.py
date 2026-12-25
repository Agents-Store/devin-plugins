"""What `mcp_cmd.py` left in `runs/<run>/mcp/`, turned into `MCP-` finding candidates. A read-only importer: it starts no process, opens no socket and writes only inside the run folder.

`candidates(folder, *, run_dir)` reads the surface folder `runs/<run>/mcp/` and returns `{candidates, skipped, files, over_limit, other, failed_runs, not_scored, scored, transient, set_aside, era}`:

- `inventory/initialize.json`: the era the server answered (`legacy` or `modern`) and its protocol version. Every candidate carries `env.spec_revision` and `env.protocol_era`, and its evidence
  file carries `protocolEra`: a call or a run says which wire it was on.
- `calls/<n>.json`, one per Inspector call (`mcp_cmd.py inventory`, `call`, and the probes): `server-down` (exit 4 or 14 after an earlier call answered: the server stopped; level 1, high) and
  `tool-error-trace` (a tool call that failed with exit 5 whose text holds a stack trace or an absolute path of the server's own machine; level 1, medium).
- `conformance/<n>/results/*/checks.json`, the official suite's own result files, with `invocation.json` (which requirement set, whether the server was bridged). `classify_check` sorts
  every check: `pass`, `fail`, `not_applicable` (a scenario bound to the suite's own reference server: its fixed tools, resources and prompts only exist there, so a server that has other
  ones fails them by construction), `skipped_bridge` (elicitation, sampling and roots do not cross `mcp-proxy`) or `harness_error` (the suite's own wire check failed: a failed run, never a
  finding against the server). A `fail` is `wire-schema` (`wire-schema-valid`: the server sent a message that does not fit the spec's schema; level 1, high) or `protocol-violation` (a structure
  scenario: `tools-list`, `resources-list`, `prompts-list`, `caching`, `dns-rebinding-protection`; level 1, medium). A run whose errors say the protocol version is not supported is an era
  mismatch: a failed run with the other requirement set as its hint, not a candidate. A check that the suite's own status (`details.statusCode` 401) or the error of its lifecycle check says the endpoint answered 401 is never a candidate either
  (`unauthorized`; a run whose lifecycle was refused is set aside whole); words in any other check's message never drop it. Both kinds of run are listed in `not_scored`. A failing check that the suite's own status (`details.statusCode` 429) or the start of its error text (`fetch failed`, `ECONNRESET`, `429 Too Many Requests`) says got no real answer (`transient`) is counted apart in `transient` (`rate_limited`, `transport_error`), listed in `not_scored` with the count and never a candidate: it measured the load or the network, not the wire.

Everything read is output of a tool or a target, so untrusted: files are plain and bounded (`importkit.read_json`), every document is masked on its PARSED form (`importkit.mask_parsed`: each string
cleaned by `termtext` and masked by value and shape), and every text that is shown goes through `importkit.clip`. A candidate id is `MCP-` and 8 hex digits of `importkit.sha16(mcp|screen|oracle|signature)`;
its evidence is `evidence/mcp/<sig16>.json`. Exit codes: 0 ok, 2 usage, 5 nothing could be read (a run that left no report is not a pass).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, paths, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import secrets_scrub  # noqa: E402

SURFACE = "mcp"
PREFIX = "MCP-"
EVIDENCE_SCHEMA = "deep-qa/mcp-evidence@1"
CALL_SCHEMA = "deep-qa/mcp-call@1"
INVENTORY_SCHEMA = "deep-qa/mcp-inventory@1"
INVOCATION_SCHEMA = "deep-qa/mcp-invocation@1"
LIMITS = {"calls": 2000, "conformance_dirs": 200, "scenario_dirs": 500, "checks": 5000, "text": 20000}
MAX_CANDIDATES = 500
MAX_OTHER = 100
TITLE_CHARS = 120
EXCERPT_CHARS = 600
SEVERITY = {"wire-schema": "high", "protocol-violation": "medium", "tool-error-trace": "medium", "server-down": "high"}
LEVEL = {"wire-schema": 1, "protocol-violation": 1, "tool-error-trace": 1, "server-down": 1}

# The scenarios that mean something against any server: they read only the lists and the headers a server owns.
STRUCTURE_SCENARIOS = ("tools-list", "resources-list", "prompts-list", "caching", "dns-rebinding-protection")
# Scenarios that do not cross `mcp-proxy`: the server asks the client (elicitation, sampling, roots).
BRIDGE_SCENARIO = re.compile(r"(?:^|-)(?:elicitation|sampling|roots)(?:-|$)")
# Scenarios about the HTTP layer of the server (its `Host` and `Origin` checks). A stdio server has no HTTP layer: through `mcp-proxy` the layer that answers is the proxy's, which accepts any `Host`
# (recorded live, task 19: `dns-rebinding-protection` fails on a clean FastMCP stdio server bridged by mcp-proxy 6.11.8), so a bridged run says nothing about the server here.
HTTP_LAYER_SCENARIOS = ("dns-rebinding-protection",)
WIRE_CHECK, HARNESS_CHECK = "wire-schema-valid", "wire-schema-harness-error"
FAILURE = "FAILURE"
PASS_STATUSES = ("SUCCESS", "INFO", "WARNING")
_ERA_MISMATCH = re.compile(r"-32022|unsupported[ _-]?protocol[ _-]?version|server/discover", re.I)
_SCENARIO_DIR = re.compile(r"server-(?P<s>[a-z0-9][a-z0-9-]*?)-(?:\d{4}-\d{2}-\d{2}[0-9TZ:._-]*|\d{9,})$")
_FILE_NAME = re.compile(r"[^A-Za-z0-9._-]")
# A stack trace of the server's own code, or a path of its own machine (a container path counts: it names the layout).
_TRACE_LINES = (re.compile(r"Traceback \(most recent call last\)"), re.compile(r'File "[^"]+", line \d+'), re.compile(r"^\s*at [^\s(]+ \([^)]*:\d+(?::\d+)?\)", re.M),
                re.compile(r"^\s*at [A-Za-z_$][\w$.]*\([\w$.]+\.java:\d+\)", re.M), re.compile(r"goroutine \d+ \[|^panic: ", re.M), re.compile(r"^\s*at .+ in .+:line \d+", re.M),
                re.compile(r"\bstack backtrace:|thread '[^']+' panicked at"))
_ABSOLUTE_PATH = re.compile(r"(?<![\w.:/-])(?:/(?:home|Users|root|usr|var|opt|app|srv|project|workspace|work|src|tmp|etc|mnt|builds?|data)/[\w.@+-]+(?:/[\w.@+-]+)*|[A-Za-z]:\\[\w.\\ -]{3,})")
_Skip = importkit.Skip


def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _clip(text: object, limit: int = importkit.TEXT_CHARS) -> str:
    return importkit.clip(text, limit)


# ---------------------------------------------------------------- one check of the suite

def scenario_of(name: str) -> str:
    """The scenario a result folder `server-<scenario>-<timestamp>` belongs to (the name without its prefix and timestamp; the name itself when it has neither)."""
    found = _SCENARIO_DIR.fullmatch(name)
    if found is not None:
        return found.group("s")
    return name[len("server-"):] if name.startswith("server-") else name


def classify_check(scenario: str, check: Mapping[str, Any], *, bridged: bool) -> str:
    """How one check of the conformance suite counts: `pass`, `fail`, `not_applicable`, `skipped_bridge`, `harness_error` or `unknown`.

    - `wire-schema-harness-error` that fails is the suite's own failure: `harness_error` (a failed run, never a finding against the server), in any scenario.
    - A scenario that needs `mcp-proxy` to carry a request from the server to the client (elicitation, sampling, roots), or that tests the server's HTTP layer (`HTTP_LAYER_SCENARIOS`: the layer of a
      bridged stdio server is the proxy's), is `skipped_bridge` when the server is bridged, whatever it answered.
    - A check that did not fail is `pass` when its status is `SUCCESS`, `INFO` or `WARNING` (`SKIPPED` is `not_applicable`); any other status (none, a bool, an empty or new word) is `unknown`, never `pass`.
    - A failed `wire-schema-valid` is `fail` in every scenario: an invalid message is the server's, whichever fixed tool the scenario names.
    - A failed check of a structure scenario (`STRUCTURE_SCENARIOS`) is `fail`.
    - Every other failure is `not_applicable`: the scenario is bound to the reference server's fixed tools, resources and prompts (`tools-call-simple-text`, `resources-read-text`, `prompts-get-simple`,
      `input-required-*`, `tasks-*`, ...), which a server of its own does not have. A scenario this table does not know is not scored either: a false defect costs more than a missed one."""
    status = _str(check.get("status")).upper()
    check_id = _str(check.get("id"))
    scenario = _str(scenario)
    if check_id == HARNESS_CHECK and status == FAILURE:
        return "harness_error"
    if bridged and (BRIDGE_SCENARIO.search(scenario) or scenario in HTTP_LAYER_SCENARIOS):
        return "skipped_bridge"
    if status != FAILURE:
        if status == "SKIPPED":
            return "not_applicable"
        return "pass" if status in PASS_STATUSES else "unknown"       # a status this importer does not know (None, a bool, "") is never a pass
    if check_id == WIRE_CHECK:
        return "fail"
    if scenario in STRUCTURE_SCENARIOS:
        return "fail"
    return "not_applicable"


ITEMS_OF_METHODS = {"tools/list": ("tools", "tools"), "resources/list": ("resources", "resources"), "resources/templates/list": ("resources", "resourceTemplates"),
                    "prompts/list": ("prompts", "prompts")}       # method -> (inventory file, the key of its items): as `mcp_cmd.ITEMS_OF`
LIFECYCLE_CHECK = re.compile(r"initiali[sz]e|discover|lifecycle|negotiat", re.I)


def list_problems(kind: str, listed: Mapping[str, Any]) -> List[str]:
    """Why a list file of the inventory (`tools`, `resources` or `prompts`) cannot be read as the server's complete list; an empty list when it can. It is complete only when it says
    `complete: true`, records no failure (a file that says both is contradicting itself: the failure wins), holds the list of every method the server declares a capability for, and every item
    is an object. Read by every importer of the inventory, so that none of them reports an empty server for a half-read one."""
    skipped = _dict(listed.get("skipped"))
    problems: List[str] = []
    failures = _list(listed.get("failures"))
    reasons = "; ".join(_clip(_dict(f).get("reason") or _dict(f).get("status"), 80) for f in failures[:3])
    if listed.get("complete") is not True:
        problems.append("it is not marked complete (%s)" % (reasons or "no reason given"))
    elif failures:
        problems.append("it is marked complete but records %d failure%s (%s)" % (len(failures), "" if len(failures) == 1 else "s", reasons or "no reason given"))
    for method, (_file, key) in ITEMS_OF_METHODS.items():
        if _file != kind or method in skipped:
            continue
        value = listed.get(key)
        if not isinstance(value, list):
            problems.append("it holds no %s list" % key)
        elif any(not isinstance(item, dict) for item in value):
            problems.append("an item of %s is not an object" % key)
    return problems


ENVELOPE_KEYS = importkit.ENVELOPE_KEYS          # defined in the core (`importkit`): the importers of every surface and the app model share one definition
unwrap = importkit.unwrap


def era_mismatch(failing: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the failed checks of a run say the server does not speak the wire of its requirement set: EVERY failing check carries the unsupported-version error, or the check of the
    lifecycle itself (initialize or discover) does. One check whose message holds those words is a server's text, and it must not hide the other failures of the run."""
    if not failing:
        return False
    carries = [bool(_ERA_MISMATCH.search(_str(c.get("errorMessage")))) for c in failing]
    if all(carries):
        return True
    return any(carry and LIFECYCLE_CHECK.search(_str(c.get("id")) + " " + _str(c.get("name"))) for carry, c in zip(carries, failing))


_UNAUTHORIZED = re.compile(r"(?<![\w.])401(?![\w.])|unauthori[sz]ed|www-authenticate", re.I)


def _lifecycle(check: Mapping[str, Any]) -> bool:
    return bool(LIFECYCLE_CHECK.search(_str(check.get("id")) + " " + _str(check.get("name"))))


def unauthorized(check: Mapping[str, Any]) -> bool:
    """Whether a failed check says the endpoint answered 401 to its request, so that it measured the missing credential and not the server's wire. Only two things say so: the suite's own
    structured status (`details.statusCode` is the integer 401), or the error text of the lifecycle check (`initialize`, `discover`), whose answer decides every later one. Words in any other
    check's message are the server's text, which may quote them (a tool description), so they never drop a check."""
    details = check.get("details")
    status = details.get("statusCode") if isinstance(details, dict) else None
    if isinstance(status, int) and not isinstance(status, bool):
        return status == 401
    return _lifecycle(check) and bool(_UNAUTHORIZED.search(_str(check.get("errorMessage"))))


# The suite builds the message of a check that got no answer from the error it caught, so such a message STARTS with it (after the suite's own `Failed:` and an error class); the same words
# inside the server's own text (a tool description, an invalid result) are data and drop nothing.
_TRANSIENT_START = r"^(?:Failed:\s*)?(?:[A-Za-z]*Error:\s*)?"
_RATE_LIMITED = re.compile(_TRANSIENT_START + r"(?:HTTP\s*)?(?:429\b|Too Many Requests)", re.I)
_TRANSPORT_WORDS = re.compile(_TRANSIENT_START + r"(?:fetch failed|socket hang up|other side closed|network error|(?:(?:connect|read|write)\s+)?(?:ECONN(?:REFUSED|RESET|ABORTED)|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|EHOSTUNREACH|ENETUNREACH|EPIPE)\b)", re.I)
TRANSIENT_KINDS = ("rate_limited", "transport_error")


def transient(check: Mapping[str, Any]) -> Optional[str]:
    """`rate_limited` for a failing check the server answered with 429, `transport_error` for one that got no answer at all (a refused, reset or timed-out connection, `fetch failed`); None for any other.
    Neither is a protocol violation: the check measured the load or the connection, not the server's wire. The suite's own structured status (`details.statusCode`, any integer) decides first; without
    one, the message counts only when it STARTS with the error (see `_TRANSIENT_START`), so the same words inside a server's text never drop a check."""
    details = check.get("details")
    status = details.get("statusCode") if isinstance(details, dict) else None
    if isinstance(status, int) and not isinstance(status, bool):
        return "rate_limited" if status == 429 else None
    text = _str(check.get("errorMessage")).strip()
    if _RATE_LIMITED.search(text):
        return "rate_limited"
    if _TRANSPORT_WORDS.search(text):
        return "transport_error"
    return None


def scored_checks(scenarios: Sequence[Tuple[str, Sequence[Mapping[str, Any]]]], *, bridged: bool) -> Iterator[Tuple[str, Optional[Mapping[str, Any]], str]]:
    """What the importer scores from the scenarios of ONE conformance run, as `(scenario, check, outcome)`; `tally` reads the same stream, so the printed summary and the importer cannot drift.
    `outcome` is a `classify_check` word, or `rate_limited` / `transport_error` for a failing check `transient` names (counted apart, never a candidate). The rules, in the importer's order:
    nothing at all when every failing check carries the unsupported-version error (`era_mismatch`) or when the lifecycle check was refused with 401 (every other failure is its consequence);
    a scenario whose `wire-schema-harness-error` check failed is ONE `harness_error` with `check` None, and its other checks are not read; a failing check `unauthorized` flags is left out."""
    failing = [c for _scenario, checks in scenarios for c in checks if isinstance(c, Mapping) and _str(c.get("status")).upper() == FAILURE]
    if era_mismatch(failing) or any(_lifecycle(c) for c in failing if unauthorized(c)):
        return
    for scenario, checks in scenarios:
        checks = [c for c in checks if isinstance(c, Mapping)]
        if any(c.get("id") == HARNESS_CHECK and _str(c.get("status")).upper() == FAILURE for c in checks):
            yield scenario, None, "harness_error"
            continue
        for check in checks:
            failed = _str(check.get("status")).upper() == FAILURE
            if failed and unauthorized(check):
                continue                                           # never a candidate, of any oracle, and not a failure that was scored
            kind = transient(check) if failed else None
            if kind is not None:
                yield scenario, check, kind
                continue
            yield scenario, check, classify_check(scenario, check, bridged=bridged)


def tally(scenarios: Sequence[Tuple[str, Sequence[Mapping[str, Any]]]], *, bridged: bool) -> Dict[str, int]:
    """The failing checks of a conformance run by what they are, for the command's summary: `scored_failures` (class `fail`: the ones that can become candidates), `informational_failures` (failing checks
    classed `not_applicable` or `skipped_bridge`: bound to the suite's own reference server, or not crossing the bridge), `harness_errors` (one per scenario whose wire check of the suite itself failed),
    and `rate_limited` and `transport_errors` (`transient`: neither a failure of the server's wire nor scored). It reads `scored_checks`, the importer's own stream: a run the importer does not score
    (an era mismatch, a 401 on the lifecycle) counts nothing, and a check the importer skips is not counted."""
    counts = {"scored_failures": 0, "informational_failures": 0, "harness_errors": 0, "rate_limited": 0, "transport_errors": 0}
    for _scenario, check, outcome in scored_checks(scenarios, bridged=bridged):
        if outcome == "harness_error":
            counts["harness_errors"] += 1
        elif outcome in TRANSIENT_KINDS:
            counts["rate_limited" if outcome == "rate_limited" else "transport_errors"] += 1
        elif check is not None and _str(check.get("status")).upper() == FAILURE:
            if outcome == "fail":
                counts["scored_failures"] += 1
            elif outcome in ("not_applicable", "skipped_bridge"):
                counts["informational_failures"] += 1
    return counts


def _requirements_era(requirements: str) -> str:
    return "modern" if requirements == "2026-07-28" else "legacy"


# ---------------------------------------------------------------- the reader

class _Collector:
    def __init__(self, run_dir: Path, folder: Path) -> None:
        self.run_dir = run_dir
        self.folder = folder
        self.built: Dict[str, dict] = {}
        self.other: List[dict] = []
        self.failed_runs: List[dict] = []
        self.not_scored: List[dict] = []
        self.set_aside: Dict[Tuple[str, str], int] = {}
        self.transient: Dict[str, int] = {"rate_limited": 0, "transport_error": 0}
        self.scored = {"pass": 0, "fail": 0, "not_applicable": 0, "skipped_bridge": 0, "harness_error": 0, "unknown": 0}
        self.skipped = 0
        self.files = 0
        self.over = 0
        self.era: Dict[str, str] = {}

    # ---- reading
    def read(self, path: Path, schema: Optional[str] = None) -> Any:
        """A bounded JSON file below the surface folder, masked on its PARSED form. None when there is no such file (nothing to count), or when it cannot be read or does not
        carry `schema` (counted as skipped: a file that is not read is not a result)."""
        try:
            if not importkit.present(path):
                return None
        except _Skip as exc:
            self.skipped += 1
            self.failed(self._name(path), "the file could not be checked (%s)" % _clip(exc, 80), "its content is missing from the result: the run is incomplete, not empty")
            return None
        try:
            document = importkit.mask_parsed(importkit.read_json(path, base=self.folder), secrets_scrub.root_of(self.run_dir))
        except (_Skip, ValueError) as exc:
            self.skipped += 1
            self.failed(self._name(path), "the file could not be read (%s)" % _clip(exc, 80), "its content is missing from the result: the run is incomplete, not empty")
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
        self.note("a failed run, not a finding: %s (%s)" % (why, hint))

    # ---- one candidate
    def add(self, oracle: str, screen: str, sig: str, *, title: str, expected: str, actual: str, steps: Sequence[str], source: Mapping[str, Any], excerpt: str,
            era: Optional[str], revision: Optional[str]) -> None:
        made = importkit.candidate(SURFACE, PREFIX, screen, oracle, sig)
        cid = made["id"]
        if cid in self.built:
            return
        if len(self.built) >= MAX_CANDIDATES:
            self.over += 1
            return
        key = importkit.sha16(SURFACE, screen, oracle, sig)
        env: Dict[str, Any] = {}
        if revision:
            env["spec_revision"] = revision
        if era in ("legacy", "modern"):
            env["protocol_era"] = era
        name = "evidence/%s/%s.json" % (SURFACE, key)
        document = {"schema": EVIDENCE_SCHEMA, "id": cid, "oracle": oracle, "protocolEra": era or "unknown", "specRevision": revision or "unknown", "route": screen,
                    "signature": sig, "source": dict(source), "excerpt": _clip(excerpt, EXCERPT_CHARS)}
        target = self.run_dir / "evidence" / SURFACE / (key + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(target, secrets_scrub.scrub_json(document))
        raw: Dict[str, Any] = {"title": _clip(title, TITLE_CHARS), "surface": SURFACE, "kind": "bug", "severity": SEVERITY[oracle], "oracle": oracle, "route": screen, "signature": sig,
                               "oracle_level": LEVEL[oracle], "steps": [_clip(s, 200) for s in steps], "evidence": [name], "reproductions": {"passed": 1, "attempts": 1},
                               "confidence": "low"}
        if env:
            raw["env"] = env
        for field, value in (("expected", expected), ("actual", actual)):
            if value:
                raw[field] = value
        try:
            item = findings.normalize(raw)
        except findings.FindingError as exc:
            self.note("candidate refused: %s" % exc)
            return
        item["id"] = cid
        self.built[cid] = item

    # ---- the inventory
    def inventory(self) -> None:
        document = self.read(self.folder / "inventory" / "initialize.json", INVENTORY_SCHEMA)
        if not isinstance(document, dict):
            return
        era, version = _str(document.get("era")), _str(document.get("protocol_version"))
        if era in ("legacy", "modern"):
            self.era["era"] = era
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
            self.era["spec_revision"] = version
        for kind in ("tools", "resources", "prompts"):
            listed = self.read(self.folder / "inventory" / ("%s.json" % kind), INVENTORY_SCHEMA)
            if isinstance(listed, dict):
                self.list_file(kind, listed)

    def list_file(self, kind: str, listed: Mapping[str, Any]) -> None:
        """A list file of the inventory is complete only when it says so, holds every list the server declares (as a list of objects) and records no failure. Anything else is a failed run:
        a file with no list in it is not an empty server."""
        problems = list_problems(kind, listed)
        if problems:
            self.failed("inventory/%s.json" % kind, "the inventory of the %s is incomplete: %s" % (kind, "; ".join(problems)), "run the inventory again: an inventory with no list is not an empty server")

    # ---- the calls
    def calls(self) -> None:
        folder = self.folder / "calls"
        names = sorted((p for p in _listing(folder) if re.fullmatch(r"\d{1,9}\.json", p.name)), key=lambda p: int(p.stem))
        if len(names) > LIMITS["calls"]:
            self.over += len(names) - LIMITS["calls"]
            names = names[:LIMITS["calls"]]
        answered: Optional[int] = None
        for path in names:
            call = self.read(path, CALL_SCHEMA)
            if not isinstance(call, dict):
                continue
            number = call.get("n") if isinstance(call.get("n"), int) else int(path.stem)
            status = _str(call.get("status"))
            era = self.era.get("era") or (call.get("era") if call.get("era") in ("legacy", "modern") else None)
            revision = self.era.get("spec_revision")
            if status == "ok":
                answered = number
                continue
            if status in ("unparsed", "output_too_large"):
                self.failed("calls/%d.json" % number, "the answer to %s could not be read (%s)" % (_str(call.get("method")), status), "the answer is missing: do not read it as an empty list")
                continue
            if status in ("unreachable", "stdio_down") and answered is not None:
                self.add("server-down", "server", "%s after an earlier call was answered" % status, title="the server stopped answering (%s)" % status,
                         expected="the server keeps answering after it answered a call", actual="call %d: %s (exit %s)" % (number, status, call.get("exit")),
                         steps=["run the inventory", "call %s" % _str(call.get("method"))], source={"call": number, "answered_before": answered, "status": status},
                         excerpt=_str(call.get("stderr")), era=era, revision=revision)
            elif status == "tool_error" and call.get("method") == "tools/call":
                self.tool_error(call, number, era, revision)

    def tool_error(self, call: Mapping[str, Any], number: int, era: Optional[str], revision: Optional[str]) -> None:
        text = "\n".join(_strings(call.get("result"))[:200] + [_str(call.get("stderr"))])[:LIMITS["text"]]
        line = leak_in(text)
        if line is None:
            return
        name = _tool_name(call)
        self.add("tool-error-trace", "tools/call:%s" % name, importkit.signature(line), title="the tool %s answers an error with a stack trace or a server path" % name,
                 expected="a tool error carries a message for the caller and nothing of the server's own code or machine", actual=line,
                 steps=["call the tool %s with the arguments of call %d" % (name, number)], source={"call": number, "tool": name}, excerpt=line, era=era, revision=revision)

    # ---- conformance
    def conformance(self) -> None:
        base = self.folder / "conformance"
        runs = sorted((p for p in _listing(base) if re.fullmatch(r"\d{1,9}", p.name)), key=lambda p: int(p.name))
        if len(runs) > LIMITS["conformance_dirs"]:
            self.over += len(runs) - LIMITS["conformance_dirs"]
            runs = runs[:LIMITS["conformance_dirs"]]
        for run in runs:
            invocation = self.read(run / "invocation.json", INVOCATION_SCHEMA)
            invocation = invocation if isinstance(invocation, dict) else {}
            requirements = _str(invocation.get("requirements"))
            bridged = invocation.get("bridged") is True
            era = invocation.get("era") if invocation.get("era") in ("legacy", "modern") else (_requirements_era(requirements) if requirements else None)
            results = run / "results"
            scenarios = sorted(_listing(results))[:LIMITS["scenario_dirs"]]
            checked = 0
            failing: List[dict] = []
            gathered: List[Tuple[str, List[dict]]] = []
            for entry in scenarios:
                checks = self.read(entry / "checks.json")
                if not isinstance(checks, list):
                    continue
                checks = [c for c in checks[:LIMITS["checks"]] if isinstance(c, dict)]
                checked += len(checks)
                failing += [c for c in checks if _str(c.get("status")).upper() == FAILURE]
                gathered.append((scenario_of(entry.name), checks))
            if not gathered:
                self.note("conformance run %s left no readable checks.json" % run.name)
                continue
            if era_mismatch(failing):
                other = "2025-11-25" if requirements == "2026-07-28" else "2026-07-28"
                why = "the server does not speak the wire of the requirement set %s" % (requirements or "of this run")
                self.failed("conformance/%s" % run.name, why, "run it again with --requirements %s" % other)
                self.not_scored.append({"source": "conformance/%s" % run.name, "why": why, "hint": "run it again with --requirements %s" % other, "checks": len(failing)})
                continue
            denied = [c for c in failing if unauthorized(c)]
            if denied:                                             # the endpoint answered 401: those checks measured the missing credential, not the server's wire
                why = "the endpoint answered 401 (unauthorized) to %d check%s of the run" % (len(denied), "" if len(denied) == 1 else "s")
                self.failed("conformance/%s" % run.name, why, "run it again with --role NAME")
                self.not_scored.append({"source": "conformance/%s" % run.name, "why": why, "hint": "run it again with --role NAME", "checks": len(denied)})
                # a refused lifecycle makes every other failure of the run its consequence: `scored_checks` yields nothing then, as the printed summary does
            seen = dict(self.transient)
            for scenario, check, outcome in scored_checks(gathered, bridged=bridged):
                if check is None:                                  # the suite's own wire check failed in this scenario: one harness error, nothing of it scored
                    self.scored["harness_error"] += 1
                    self.failed("conformance/%s/%s" % (run.name, scenario), "the suite's own wire check failed in %s" % scenario, "run the scenario again; do not score it")
                    continue
                if outcome in TRANSIENT_KINDS:
                    self.transient[outcome] += 1                   # a 429 or a connection that failed measured the load or the network, not the wire: counted apart, never a candidate
                    continue
                self.scored[outcome] += 1
                if outcome == "unknown":
                    self.note("a check of %s with a status this importer does not know was not scored: %s" % (scenario, _clip(check.get("status"), 40)))
                if outcome in ("not_applicable", "skipped_bridge") and _str(check.get("status")).upper() == FAILURE:
                    reason = ("bound to the suite's reference server" if outcome == "not_applicable" else
                              "the HTTP layer is the bridge's" if scenario in HTTP_LAYER_SCENARIOS else "does not cross the bridge")
                    self.set_aside[(scenario, reason)] = self.set_aside.get((scenario, reason), 0) + 1
                if outcome == "fail":
                    self.conformance_candidate(run.name, scenario, check, requirements, era)
            for kind, label in (("rate_limited", "answered 429 (too many requests)"), ("transport_error", "got no answer (a connection that was refused, reset or timed out)")):
                count = self.transient[kind] - seen[kind]
                if count:
                    why = "%d check%s of the run %s: the load or the connection was measured, not a protocol violation" % (count, "" if count == 1 else "s", label)
                    hint = "run it again slower or against a server without a rate limit" if kind == "rate_limited" else "check that the server is up (mcp_cmd.py up), then run it again"
                    self.failed("conformance/%s" % run.name, why, hint)
                    self.not_scored.append({"source": "conformance/%s" % run.name, "why": why, "hint": hint, "checks": count})

    def conformance_candidate(self, run: str, scenario: str, check: Mapping[str, Any], requirements: str, era: Optional[str]) -> None:
        check_id = _str(check.get("id")) or "check"
        message = _str(check.get("errorMessage")) or _str(check.get("description")) or _str(check.get("name"))
        oracle = "wire-schema" if check_id == WIRE_CHECK else "protocol-violation"
        sig = "%s %s: %s" % (requirements or "unknown", check_id, importkit.signature(message))
        what = "sent a message that does not fit the schema of the spec" if oracle == "wire-schema" else "fails the structure scenario %s" % scenario
        self.add(oracle, scenario, sig, title="%s: the server %s (%s)" % (check_id, what, requirements or "unknown revision"),
                 expected=_clip(_str(check.get("description")) or "the server meets the %s requirements" % (requirements or "spec"), 200), actual=message,
                 steps=["run the conformance suite with --requirements %s, scenario %s" % (requirements or "REV", scenario)],
                 source={"conformance": run, "scenario": scenario, "check": check_id, "requirements": requirements}, excerpt=message,
                 era=era, revision=requirements or self.era.get("spec_revision"))


def _listing(folder: Path) -> List[Path]:
    """The entries of a real folder (a link or a missing folder is empty), at most a bounded number."""
    try:
        if folder.is_symlink() or not folder.is_dir():
            return []
        return sorted(folder.iterdir())[:LIMITS["checks"]]
    except OSError:
        return []


def _strings(value: Any) -> List[str]:
    found: List[str] = []
    stack = [value]
    budget = importkit.MAX_TREE_NODES
    while stack and budget > 0:
        budget -= 1
        item = stack.pop()
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, list):
            stack.extend(reversed(item))
        elif isinstance(item, dict):
            stack.extend(reversed(list(item.values())))
    return found


def leak_in(text: str) -> Optional[str]:
    """The first line of `text` that is part of a stack trace or holds an absolute path of the server's own machine; None when there is none."""
    for pattern in _TRACE_LINES:
        found = pattern.search(text)
        if found is not None:
            start = text.rfind("\n", 0, found.start()) + 1
            end = text.find("\n", found.end())
            return text[start:end if end >= 0 else len(text)].strip()
    found = _ABSOLUTE_PATH.search(text)
    if found is not None:
        start = text.rfind("\n", 0, found.start()) + 1
        end = text.find("\n", found.end())
        return text[start:end if end >= 0 else len(text)].strip()
    return None


def _tool_name(call: Mapping[str, Any]) -> str:
    argv = [w for w in _list(call.get("argv")) if isinstance(w, str)]
    for word, following in zip(argv, argv[1:]):
        if word == "--tool-name":
            return _clip(following, 80)
    return "unknown"


def candidates(folder: Path, *, run_dir: Path) -> dict:
    """The candidates of one MCP surface folder (`runs/<run>/mcp`): see the module text for what is read. Nothing but a finding's evidence file is written, below `evidence/mcp/` of the run."""
    run_dir, folder = Path(run_dir), Path(folder)
    with secrets_scrub.active(secrets_scrub.root_of(run_dir)):
        collector = _Collector(run_dir, folder)
        collector.inventory()
        collector.calls()
        collector.conformance()
        built = sorted(collector.built.values(), key=lambda c: (findings.SEVERITIES.index(c["severity"]), c["oracle"], c["signature"]))
        return {"candidates": built, "skipped": collector.skipped, "files": collector.files, "over_limit": collector.over, "other": collector.other,
                "failed_runs": collector.failed_runs, "not_scored": collector.not_scored, "scored": collector.scored, "transient": dict(collector.transient),
                "set_aside": [{"scenario": s, "why": why, "checks": n} for (s, why), n in sorted(collector.set_aside.items())], "era": dict(collector.era)}


# ---------------------------------------------------------------- command line

def _need_folder(run_dir: Path, raw: str) -> Path:
    """The folder `--dir` names: the run's own `mcp/` folder (links followed)."""
    base = os.path.realpath(str(run_dir / SURFACE))
    target = os.path.realpath(os.path.abspath(raw))
    if target != base or not os.path.isdir(target):
        raise ValueError("--dir is the run's own folder of mcp_cmd.py: runs/<run>/mcp")
    return Path(target)


def listed_elsewhere(run_dir: Path, out: Path) -> Set[str]:
    """The ids of the other `candidates/mcp-*.json` files: `findings.find_candidate` refuses an id that two files carry."""
    ids: Set[str] = set()
    for other in sorted((run_dir / "candidates").glob("mcp-*.json")):
        if other.name == out.name:
            continue
        try:
            document = _dict(importkit.read_json(other))
        except (_Skip, ValueError):
            continue
        ids |= {c.get("id") for c in _list(document.get("candidates")) if isinstance(c, dict) and isinstance(c.get("id"), str)}
    return ids


def cmd_candidates(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = paths.run_dir(root, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    folder = _need_folder(run_dir, args.dir)
    out = confine_out(run_dir, args.out or str(run_dir / "candidates" / "mcp-results.json"))
    result = candidates(folder, run_dir=run_dir)
    already = listed_elsewhere(run_dir, out)
    kept = [c for c in result["candidates"] if c["id"] not in already]
    dropped = len(result["candidates"]) - len(kept)
    result["candidates"] = kept
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, result)
    return importkit.finish({"out": str(out), "candidates": len(kept), "already_listed": dropped, "other": len(result["other"]), "failed_runs": len(result["failed_runs"]),
                             "skipped": result["skipped"], "files": result["files"], "over_limit": result["over_limit"]}, hint="run mcp_cmd.py inventory or conformance first")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp_results.py", allow_abbrev=False, description="What mcp_cmd.py left behind, as MCP- finding candidates.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("candidates", help="turn runs/<run>/mcp into candidates", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--dir", required=True, metavar="DIR", help="the run's folder of mcp_cmd.py (runs/<run>/mcp)")
    p.add_argument("--out", metavar="FILE", help="default: candidates/mcp-results.json in the run folder; any path must lie in the run's candidates/ or verify/")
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
