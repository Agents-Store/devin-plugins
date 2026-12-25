"""Replay and confirmation of a dynamic candidate: `replay --run R --candidate DAST-xxxxxxxx` runs the replay itself.

A `DAST-` candidate from ZAP, Nuclei or dalfox is only a candidate. It becomes a finding after two reproductions from its
evidence (spec section 8.7: no exploit, no report, `findings.is_confirmed`), and this command is one attempt at one reproduction.
The verifier calls it once per attempt and passes the counts to `findings.py add --candidate DAST-... --reproductions N
--attempts M`. There is no sqlmap (owner, 2026-12-09): a SQL injection is confirmed by running the scanner that found it again
on the single URL with the single rule.

What runs, by the candidate's oracle, always on the candidate's single URL and never on another:

- `zap-<plugin id>`: a ZAP plan with one request and an active-scan policy that has every rule off but the candidate's plugin
  (`zap_cmd.replay_plan_yaml`);
- `nuclei-<template id>`: Nuclei with `-id <template> -u <url>` on the pinned templates (`nuclei_cmd.nuclei_argv`); the real
  template id is read from the candidate's own evidence file, because the oracle holds a normalised copy of it;
- a reflected-XSS oracle (`zap-40012`, a `nuclei-*xss*` template that is not stored, persistent, DOM or blind, `dalfox-xss`): dalfox
  on the URL and the parameter, when the request is a GET and the parameter is in its query string; otherwise the scanner that found
  it runs again. A persistent XSS (`zap-40014`) or a DOM-based one (`zap-40026`) is always replayed by ZAP, as a SQL injection is:
  dalfox sends its own payload and looks for it in the reply to that same request, which shows a reflection and not a stored or
  DOM flow, and would confirm the wrong claim.

A replay goes through `scanrun`, like a scan: the route (the run's forwarder for a sandbox target, the per-run egress proxy for
a staging host, never `bridge`), one guarded run for the candidate's origin (`--class active-scan`, and `exploit` for dalfox,
which also needs `capability_level: L2` in scope.yml), the container removed by its labels and the proxy with its networks when
the run ends, the role and target secret values scrubbed from the attempt's folder, and a ledger note
`{"scanner", "status", "exit", "results", "seconds", "replay": true, "candidate"}` for every attempt. The attempt's folder is
`runs/<run>/dast/<tool>/<n>/` with an `invocation.json` that says `"mode": "replay"`.

The result is one JSON line. `completed` says that the replay ran to its end (the ledger note is `ran`): only a completed attempt
counts in `--attempts`; a refused, timed-out or failed one (dalfox exit 2 is never "clean") is blocked, not a non-reproduction.
`reproduced` is true only when the new output holds a candidate on the same route and parameter with the same oracle, or, for
a dalfox replay of another scanner's candidate, a verified dalfox finding on that route and parameter; `reproduced_by` then names the
oracle that fired (`findings.py add --reproduced-by` records it). `candidates_file` is the
new output read by `dast_import.py` (`runs/<run>/verify/<candidate>-<n>.json`); the evidence files of the candidate are left as
they are.

A candidate whose evidence file is missing or unreadable is refused before anything runs (exit 4): `findings.py add` could not store it,
so the attempts would be spent for nothing. The request body of a POST is not kept in a candidate's evidence (a request line, header names and an excerpt only), so a candidate
whose request is not a GET cannot be replayed from its evidence: exit 4, it stays a candidate.

Secrets: a role (the candidate's own, or `--role`) reaches a container only through a private file of mode 0600 that the
container reads (ZAP: its environment file; Nuclei: its secrets file; dalfox: a JSON config with a `headers` entry, because dalfox
has no environment variable or flag for a header that keeps the value off the command line). Nothing secret is on a command
line, in the plan or in `invocation.json`.

Exit codes: 0 the attempt ran (read `completed` and `reproduced`), 2 usage, 4 the candidate cannot be replayed, the target has no
route, the guard does not allow it or an image is missing, 5 bad state or a file that could not be cleaned of a secret,
124/125/126/127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import common  # noqa: E402
from common import GUARD_SLACK, Pace, guarded, image_present, pace_for, role_token, write_json_atomic  # noqa: E402
from masking import plain_text  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, need_run as _need_run, need_scope as _scope  # noqa: E402
import dast_import  # noqa: E402
import findings  # noqa: E402
import nuclei_cmd  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import scanrun  # noqa: E402
from secret_file import private_file  # noqa: E402
import zap_cmd  # noqa: E402

SURFACE = "security"
SCANNER_CLASS = "active-scan"
DALFOX_TOOL = "dalfox"
DALFOX_CLASS = "exploit"
DEFAULT_MINUTES = 5
MAX_MINUTES = 30
INVOCATION_SCHEMA = "deep-qa/dast-invocation@1"
DALFOX_BIN = "/".join(("", "app", "dalfox"))    # the image has no entrypoint: its command is `./dalfox` in its working folder
DALFOX_OUT = "/out/dalfox.json"
DALFOX_CONFIG = "/cfg/dalfox.json"
SECRETS_PATH = nuclei_cmd.SECRETS_PATH
# dalfox confirms a REFLECTED XSS: it sends its own payload and looks for it in the response of that same request. A persistent
# (stored) or DOM-based XSS is not shown by that, and a reflection would confirm the wrong claim, so those candidates are replayed
# by the scanner that found them, as a SQL injection is.
REFLECTED_XSS_ORACLES = frozenset(("zap-40012", "dalfox-xss"))                  # ZAP's "Cross Site Scripting (Reflected)"
_NOT_REFLECTED_WORDS = ("stored", "persistent", "dom", "blind")
_XSS_NUCLEI_RE = re.compile(r"nuclei-.*xss", re.ASCII)
_ZAP_ORACLE_RE = re.compile(r"zap-([0-9]{1,9})", re.ASCII)
_NUCLEI_ORACLE_RE = re.compile(r"nuclei-[a-z0-9-]{1,100}", re.ASCII)
_PARAM_RE = re.compile(r"[A-Za-z0-9_.\[\]-]{1,100}", re.ASCII)

RUNNER = provision.RUNNER               # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)


# ---------------------------------------------------------------- what a candidate asks for

@dataclass(frozen=True)
class Plan:
    """What one replay runs: the tool (`zap`, `nuclei` or `dalfox`), the URL with its query, the guard's target (the same URL
    without its query), and what the tool needs to know besides (the plugin, the template, the parameter, the role)."""
    candidate: str
    tool: str
    scanner: str
    url: str
    target: str
    method: str
    param: Optional[str]
    plugin: Optional[str] = None
    template: Optional[str] = None
    role: Optional[str] = None
    fallback: Optional[str] = None            # why an XSS candidate is not confirmed by dalfox
    passive: bool = False                     # a ZAP replay of a passive rule: a plan with no active scan job (`zap_cmd.PASSIVE_RULES`)


def _is_reflected_xss(oracle: str, template: Optional[str]) -> bool:
    """Whether dalfox's own check (the payload comes back executable in the reply to the request that carried it) is the claim of
    this candidate: ZAP's reflected-XSS rule, dalfox's own oracle, and a Nuclei template about XSS whose id does not say it is
    stored, persistent, DOM-based or blind. `zap-40014` (persistent) and `zap-40026` (DOM) are not."""
    if oracle in REFLECTED_XSS_ORACLES:
        return True
    if _XSS_NUCLEI_RE.match(oracle) is None and not (template is not None and "xss" in template.lower()):
        return False
    words = re.split(r"[^a-z0-9]+", (template or oracle).lower())
    return not any(word in words for word in _NOT_REFLECTED_WORDS)


SLOW_WHY = ("the scope allows less than 1 request a second for this host, and dalfox's rate limit holds whole requests per second, so "
            "it could not keep to the pace")


def plan_replay(candidate: Mapping[str, Any], evidence: Optional[Mapping[str, Any]], *, role: Optional[str] = None,
                slow: bool = False) -> Plan:
    """The replay a candidate asks for. ValueError for a candidate that is not a well-formed `DAST-` one (a usage error), `Cannot`
    for a well-formed one that cannot be replayed from its evidence (exit 4). `evidence` is the candidate's own evidence document
    (`dast_import.read_evidence`) or None; `role` replaces the role the candidate was found with; `slow` says that the scope's rate
    for the target is under 1 request a second, which dalfox cannot keep to (its limit is whole requests per second), so an XSS
    candidate is replayed by the scanner that found it instead."""
    if not isinstance(candidate, Mapping):
        raise ValueError("a candidate is an object")
    cid, scanner, oracle = candidate.get("id"), candidate.get("tool"), candidate.get("oracle")
    if not isinstance(cid, str) or dast_import.ID_RE.fullmatch(cid) is None or scanner not in dast_import.TOOLS \
            or not isinstance(oracle, str):
        raise ValueError("only a DAST- candidate of ZAP, Nuclei or dalfox can be replayed here (a SEC- candidate is a static one; "
                         "an API- or WEB- candidate is replayed by its own surface)")
    location = candidate.get("location")
    location = location if isinstance(location, Mapping) else {}
    method, uri, param = location.get("method"), location.get("uri"), location.get("parameter")
    try:
        parts = cmdkit.split_url(uri, "the candidate's URL", query=True)
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    if method != "GET":
        raise Cannot("the candidate's request is a %s: its body is not kept in the evidence (a request line, header names and an "
                     "excerpt only), so it cannot be replayed from it. It stays a candidate" % plain_text(str(method), 12))
    url = cmdkit.show_url(*parts)
    scheme, host, port, path = parts
    bare = cmdkit.show_url(scheme, host, port, urlsplit(path).path or "/")
    param = param if isinstance(param, str) and param else None
    invocation = candidate.get("invocation")
    found_with = invocation.get("role") if isinstance(invocation, Mapping) else None
    use_role = role if role is not None else (found_with if isinstance(found_with, str) and found_with else None)
    template = None
    if isinstance(evidence, Mapping) and isinstance(evidence.get("template"), str):
        template = evidence["template"]
    base = dict(candidate=cid, scanner=scanner, url=url, target=bare, method="GET", param=param, role=use_role)
    plugin = None
    if _ZAP_ORACLE_RE.fullmatch(oracle):
        plugin = _ZAP_ORACLE_RE.fullmatch(oracle).group(1)               # type: ignore[union-attr]
    elif _NUCLEI_ORACLE_RE.fullmatch(oracle):
        if template is None or nuclei_cmd._TEMPLATE_ID_RE.fullmatch(template) is None:
            raise Cannot("the candidate's evidence does not name its Nuclei template, so the one template cannot be run again")
    elif oracle != "dalfox-xss":
        raise ValueError("the oracle %s is not a ZAP, Nuclei or dalfox oracle" % plain_text(oracle, 40))
    fallback = None
    if _is_reflected_xss(oracle, template):
        names = [name for name, _value in parse_qsl(urlsplit(path).query, keep_blank_values=True)]
        usable = param is not None and _PARAM_RE.fullmatch(param) is not None and param in names
        if usable and not slow:
            return Plan(tool=DALFOX_TOOL, plugin=plugin, template=template, **base)
        fallback = SLOW_WHY if usable else "the parameter is not in the URL's query string, which is where dalfox can aim at it"
        if scanner == DALFOX_TOOL:
            raise Cannot("a dalfox candidate is replayed by dalfox, and %s" % fallback)
    if scanner == "zap":
        return Plan(tool="zap", plugin=plugin, fallback=fallback, passive=zap_cmd.is_passive_rule(plugin), **base)
    if scanner == "nuclei":
        return Plan(tool="nuclei", template=template, fallback=fallback, **base)
    raise Cannot("a dalfox candidate is replayed by dalfox on a parameter of the query string")


class Cannot(Exception):
    """A well-formed candidate that cannot be replayed from its evidence (exit 4)."""


def same_issue(original: Mapping[str, Any], new: Mapping[str, Any], replayer: str) -> bool:
    """Whether `new`, a candidate of the replay's output, is the same issue as `original`: the same route and parameter, and the
    same oracle when the replay is the original's own tool, or a verified dalfox finding (`dalfox-xss`) when dalfox confirms the
    candidate of another scanner."""
    old_location = original.get("location") if isinstance(original.get("location"), Mapping) else {}
    new_location = new.get("location") if isinstance(new.get("location"), Mapping) else {}
    if new.get("route") != original.get("route") or old_location.get("parameter") != new_location.get("parameter"):
        return False
    if replayer == original.get("tool"):
        return new.get("oracle") == original.get("oracle")
    return new.get("oracle") == "dalfox-xss"


# ---------------------------------------------------------------- the commands inside the containers

def dalfox_rate_flags(rate: Pace) -> List[str]:
    """The pace for dalfox: a global cap (`-r`, whole requests a second, rounded down so it never exceeds the scope's) over two
    workers. Under 1 request a second there is no flag that holds the pace (`--delay` spaces one worker's payload requests only:
    measured live, a single worker with `--delay 2000` still sent 7 requests in 6 seconds), so it is a ValueError: `plan_replay`
    does not choose dalfox for such a scope."""
    if rate.per_minute < 60:
        raise ValueError("dalfox keeps to whole requests a second at least; the scope allows less")
    return ["-r", str(rate.per_minute // 60), "--workers", "2"]


def dalfox_argv(*, url: str, param: str, rate: Pace, proxy: Optional[str], config: Optional[Path], out: Path,
                scan_seconds: int) -> List[str]:
    """The command inside the dalfox image: `dalfox scan URL -p PARAM:query ...` (the binary by its full path, `DALFOX_BIN`).

    Never passed: `--remote-payloads`, `--remote-wordlists`, `-b`/`--blind`, `--blind-oob` and `--custom-blind-xss-payload` (they
    contact third parties), `--analyze-external-js` and `--follow-redirects` (a redirect is never followed to another host). `--proxy` is the egress proxy on the staging route: dalfox ignores HTTP_PROXY, so it must be a flag,
    and a staging run without it would find no route at all (the network is the control). `config` is the private JSON file
    that carries a role's header. The three `--skip-reflection-*` flags and `--skip-mining` keep it on the one parameter: dalfox
    would otherwise also probe the request's headers, cookies and path, and mine parameter names, which are other requests to the
    same target and other parameters than the one the candidate named. The report is JSON with the raw request and response of every
    verified finding."""
    shown = cmdkit.show_url(*cmdkit.split_url(url, "the URL", query=True))
    if not isinstance(param, str) or _PARAM_RE.fullmatch(param) is None:
        raise ValueError("a parameter is 1 to 100 letters, digits, '.', '_', '[', ']' and '-'")
    if isinstance(scan_seconds, bool) or not isinstance(scan_seconds, int) or not 10 <= scan_seconds <= 86400:
        raise ValueError("the scan timeout is 10 to 86400 seconds")
    args = [DALFOX_BIN, "scan", shown, "-p", "%s:query" % param, "--no-color", "--skip-mining", "--skip-reflection-header",
            "--skip-reflection-cookie", "--skip-reflection-path", "--timeout", "10",
            "--scan-timeout", str(scan_seconds), *dalfox_rate_flags(rate), "-f", "json", "--include-request", "--include-response"]
    if proxy is not None:
        host, port = cmdkit.proxy_parts(proxy)
        args += ["--proxy", "http://%s:%d" % (host, port)]
    if config is not None:
        args += ["--config", cmdkit.container_path(config, "the config file")]
    return args + ["-o", cmdkit.container_path(out, "the output file")]


def dalfox_config(token: str, scheme: str = "Bearer") -> bytes:
    """The private config file of a role run: dalfox reads a `headers` list under `[scan]` (JSON is accepted for a `.json` path),
    so the token travels in a file and not on the command line. JSON strings keep any character of a token as one string."""
    return (json.dumps({"scan": {"headers": ["Authorization: %s" % common.auth_value(scheme, token)]}}) + "\n").encode("utf-8")


def _zap_unknown_rule(plugin: Optional[str]) -> str:
    """The one warning a ZAP replay may carry: the candidate's rule id is not an active scan rule (it is a passive one: the active
    policy cannot name it, the passive scan still reads the response)."""
    return "Unrecognised active scan rule ID for job activeScan : %s" % plugin


def zap_plan_reasons(folder: Path, plugin: Optional[str]) -> List[str]:
    """Why a ZAP replay that exited 0 or 2 is not a completed attempt: its report holds a plan error or a plan warning. Exit 2 is only 'warnings',
    but a replay with a warning (a job that did not run, a rule that was not set, a rule id the active scan policy does not know) may not have
    looked at what it was asked to look at, so it is not counted, either as a reproduction or as a non-reproduction. The warning for an id the
    active policy does not know is the one a passive rule gets when the replay was given an active plan (`zap_cmd.PASSIVE_RULES` lacks it): the
    reason says so. The caller is inside `secrets_scrub.active`."""
    reasons: List[str] = []
    for note in dast_import.plan_notes("zap", folder):
        kind, _colon, text = note.partition(": ")
        if kind == "warning" and text == _zap_unknown_rule(plugin):
            reasons.append("ZAP does not know rule %s as an active scan rule: the replay did not run it (a passive rule that "
                           "zap_cmd.PASSIVE_RULES lacks, or no rule at all)" % plugin)
            continue
        reasons.append("ZAP %s in its plan: %s" % ("reported an error" if kind == "error" else "warned", text[:120]))
    return reasons[:3]


# ---------------------------------------------------------------- one job, whatever the tool

@dataclass
class Job:
    """What `run` needs of one replay: the files to write into the attempt's folder, how to build the guarded command for a
    network and a private file, and how to read the end of the run."""
    tool: str
    label: str
    action_class: str
    files: Dict[str, str]
    ok_codes: Tuple[int, ...]
    build: Callable[[Optional[Path], str], List[str]]
    private: Optional[bytes]
    private_suffix: str
    timeout: float
    reported: Callable[[Path, str], bool]
    missing_text: str
    timeout_note: str
    log_reasons: Optional[Callable[[str], List[str]]] = None
    notes: Optional[Callable[[int], List[str]]] = None
    count: Callable[[Path], int] = field(default=lambda folder: 0)


def _make_job(plan: Plan, *, root: Path, run_id: str, lock: dict, rate: Pace, route: scanrun.Route, folder: Path, minutes: int,
              flow: Optional[str],
              token: Optional[str], environ: Mapping[str, str], dry: bool, scheme: str = "Bearer") -> Job:
    host = cmdkit.origin_of(plan.target, "the target")[1]
    labels = scanrun.labels(run_id, plan.tool)
    if plan.tool == "zap":
        try:
            text = zap_cmd.replay_plan_yaml(plan.url, plan.plugin, rate=rate, auth=token is not None, proxy=route.proxy, minutes=minutes,
                                            passive=plan.passive)
        except ValueError as exc:
            raise Stop(2, str(exc))
        mounts = [Mount(folder, zap_cmd.WORK_DIR, "rw")]
        timeout = (minutes + zap_cmd.PLAN_MARGIN_MINUTES) * 60 + zap_cmd.RUNNER_MARGIN_SECONDS

        def build_zap(secret: Optional[Path], network: str) -> List[str]:
            command = provision.docker_argv(zap_cmd.ZAP_TOOL, zap_cmd.zap_args(rate, host), lock=lock, network=network, mounts=mounts,
                                            labels=labels, env_file=secret, dry_run=dry)
            return guarded(root, plan.target, SCANNER_CLASS, run_id, SURFACE, timeout, command, flow)

        return Job(tool="zap", label="ZAP", action_class=SCANNER_CLASS, files={zap_cmd.PLAN_NAME: text}, ok_codes=(0, 2), build=build_zap,
                   private=zap_cmd.auth_env(token, host, scheme) if token is not None else None, private_suffix=".env", timeout=timeout,
                   reported=lambda where, log: (where / (zap_cmd.JSON_REPORT + ".json")).is_file(),
                   missing_text="no report file %s.json" % zap_cmd.JSON_REPORT,
                   timeout_note="zap timed out (exit 124): its container was removed",
                   notes=lambda exit_code: dast_import.plan_notes("zap", folder) if exit_code in (1, 2) else [],
                   log_reasons=lambda log: zap_plan_reasons(folder, plan.plugin),
                   count=lambda where: dast_import.count_results("zap", where))
    if plan.tool == "nuclei":
        templates = nuclei_cmd.templates_folder(lock, environ, dry)
        mounts = [Mount(templates, nuclei_cmd.TEMPLATES_DIR, "ro"), Mount(folder, nuclei_cmd.OUT_DIR, "rw")]
        timeout = minutes * 60 + GUARD_SLACK

        def build_nuclei(secret: Optional[Path], network: str) -> List[str]:
            inside = nuclei_cmd.nuclei_argv(url=plan.url, template_id=plan.template, rate=rate, proxy=route.proxy,
                                            secrets=Path(SECRETS_PATH) if secret is not None else None,
                                            out=Path("%s/%s" % (nuclei_cmd.OUT_DIR, nuclei_cmd.JSONL)))
            command_mounts = list(mounts) + ([Mount(secret, SECRETS_PATH, "ro")] if secret is not None else [])
            command = provision.docker_argv(nuclei_cmd.NUCLEI_TOOL, inside, lock=lock, network=network, mounts=command_mounts, labels=labels, dry_run=dry)
            return guarded(root, plan.target, SCANNER_CLASS, run_id, SURFACE, timeout, command, flow)

        return Job(tool="nuclei", label="Nuclei", action_class=SCANNER_CLASS, files={}, ok_codes=nuclei_cmd.RUN_EXIT_CODES, build=build_nuclei,
                   private=nuclei_cmd.secrets_yaml(token, plan.target, scheme) if token is not None else None, private_suffix=".yaml",
                   timeout=timeout, reported=nuclei_cmd._reported, missing_text="no output file %s" % nuclei_cmd.JSONL,
                   timeout_note="nuclei timed out (exit 124, the budget was %d minutes): its container was removed" % minutes,
                   log_reasons=nuclei_cmd.log_reasons, count=nuclei_cmd._count)
    # dalfox
    mounts = [Mount(folder, nuclei_cmd.OUT_DIR, "rw")]
    timeout = minutes * 60 + GUARD_SLACK
    scan_seconds = max(10, minutes * 60 - 60)

    def build_dalfox(secret: Optional[Path], network: str) -> List[str]:
        inside = dalfox_argv(url=plan.url, param=plan.param or "", rate=rate, proxy=route.proxy,
                             config=Path(DALFOX_CONFIG) if secret is not None else None, out=Path(DALFOX_OUT), scan_seconds=scan_seconds)
        command_mounts = list(mounts) + ([Mount(secret, DALFOX_CONFIG, "ro")] if secret is not None else [])
        command = provision.docker_argv(DALFOX_TOOL, inside, lock=lock, network=network, mounts=command_mounts, labels=labels, dry_run=dry)
        return guarded(root, plan.target, DALFOX_CLASS, run_id, SURFACE, timeout, command, flow)

    return Job(tool=DALFOX_TOOL, label="dalfox", action_class=DALFOX_CLASS, files={}, ok_codes=(0, 1), build=build_dalfox,
               private=dalfox_config(token, scheme) if token is not None else None, private_suffix=".json", timeout=timeout,
               reported=lambda where, log: (where / dast_import.DALFOX_JSON).is_file(),
               missing_text="no output file %s" % dast_import.DALFOX_JSON,
               timeout_note="dalfox timed out (exit 124, the budget was %d minutes): its container was removed" % minutes,
               count=lambda where: dast_import.count_results(DALFOX_TOOL, where))


# ---------------------------------------------------------------- the command

def _judge(root: Path, run_id: str, flow: Optional[str] = None):
    return scanrun.judge_for(root, run_id, flow)


@dataclass
class Prepared:
    plan: Plan
    job: Job
    route: scanrun.Route
    rate: Pace
    minutes: int
    n: int
    folder: Path
    lock: dict


def _layout(run_dir: Path) -> Tuple[Path, str]:
    run_dir = Path(run_dir)
    try:
        return run_dir.parents[2], run_dir.name
    except IndexError:
        raise ValueError("not a deep-qa run folder") from None


def _candidate(run_dir: Path, wanted: str) -> Dict[str, Any]:
    try:
        return findings.find_candidate(run_dir, wanted)
    except ValueError as exc:
        raise Stop(2, str(exc))


def prepare(root: Path, run_id: str, candidate: Mapping[str, Any], environ: Mapping[str, str], *, role: Optional[str] = None,
            minutes: Optional[int] = None, dry: bool = False, flow: Optional[str] = None) -> Prepared:
    """Everything one replay needs, decided and checked. `dry` writes nothing and only names the attempt's folder; otherwise the
    folder is reserved here, once, after every check has passed (a missing image included), and the job is built for that folder:
    the mounts, the plan and the result all name the same one, whatever another replay does at the same time. Stop 2 for a usage
    error, 4 for a candidate that cannot be replayed (its evidence file is missing or unreadable, so that the finding could never be
    stored: the attempts would be spent for nothing), a target with no route, or an image that is not there."""
    run_dir = cmdkit.need_run(root, run_id)
    lock = cmdkit.lock_or_stop()
    budget = DEFAULT_MINUTES if minutes is None else minutes
    if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= MAX_MINUTES:
        raise Stop(2, "the time budget is 1 to %d minutes" % MAX_MINUTES)
    try:
        evidence = dast_import.read_evidence(run_dir, candidate)
        if evidence is None:
            raise Cannot("the candidate's evidence file is missing or unreadable, and a finding needs it (no exploit, no report): "
                         "replaying would spend attempts that findings.py add could not use")
        plan = plan_replay(candidate, evidence, role=role)
    except Cannot as exc:
        raise Stop(4, str(exc))
    except ValueError as exc:
        raise Stop(2, plain_text(str(exc), 300))
    scope = _scope(root)
    rate = pace_for(scope, plan.target)
    if plan.tool == DALFOX_TOOL and rate.per_minute < 60:
        try:
            plan = plan_replay(candidate, evidence, role=role, slow=True)
        except Cannot as exc:
            raise Stop(4, "%s: raise the rate of this target in scope.yml to at least 1 request a second" % plain_text(str(exc), 300))
    token = None
    if plan.role is not None:
        try:
            token = role_token(scope, plan.role, environ, root, run_id)
        except ValueError as exc:
            hint = ("; on a leased machine the variable comes from its secrets.env: run this command through `remote.py exec --with-secrets`, which loads it"
                    if " is not set" in str(exc) else "")
            raise Stop(2, plain_text(str(exc) + hint, 400))
    action_class = DALFOX_CLASS if plan.tool == DALFOX_TOOL else SCANNER_CLASS
    route = scanrun.choose_route(root, run_id, scope, [plan.target], action_class, _judge(root, run_id, flow))
    if not dry and not image_present(root, plan.tool, lock, environ, RUNNER):
        raise Stop(4, "the %s image is missing: run provision.py install --tool %s --yes (the human must agree)" % (plan.tool, plan.tool))
    n, folder = cmdkit.out_dir(run_dir / "dast" / plan.tool, create=not dry)
    try:
        job = _make_job(plan, root=root, run_id=run_id, lock=lock, rate=rate, route=route, folder=folder, minutes=budget, flow=flow,
                        token=token, environ=environ, dry=dry,
                        scheme=common.auth_scheme(run_dir, plan.role) if plan.role else "Bearer")
    except BaseException:
        if not dry:
            with contextlib.suppress(OSError):
                folder.rmdir()                                  # nothing was written into it yet
        raise
    return Prepared(plan, job, route, rate, budget, n, folder, lock)


def replay(candidate: Mapping[str, Any], *, run_dir: Path, role: Optional[str] = None, minutes: Optional[int] = None,
           environ: Optional[Mapping[str, str]] = None, flow: Optional[str] = None) -> Dict[str, Any]:
    """What a replay of `candidate` would run, without running anything: `{"argv": [...], "tool", "replayer", "url", "target",
    "route", "fallback"}`. `argv` is the guarded command (`qa_guard.py run ...`) with a stand-in for the private file; nothing
    is written, no container is started and no network is asked. Raises `Stop` as the command does."""
    root, run_id = _layout(run_dir)
    prepared = prepare(root, run_id, candidate, os.environ if environ is None else environ, role=role, minutes=minutes, dry=True, flow=cmdkit.flow_arg(flow))
    return _shown(prepared)


def _shown(prepared: Prepared) -> Dict[str, Any]:
    job, plan, route = prepared.job, prepared.plan, prepared.route
    with private_file(b"", suffix=job.private_suffix) as stand_in:        # an empty private file of the same kind, only to build the command
        argv = job.build(stand_in if job.private is not None else None, route.network)
    shown = [word.replace(str(stand_in), "<private>") for word in argv]
    return {"argv": shown, "tool": job.tool, "replayer": job.tool, "scanner": plan.scanner, "url": plan.url, "target": plan.target,
            "route": route.kind, "fallback": plan.fallback}


def cmd_replay(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    flow = cmdkit.flow_arg(getattr(args, "flow", None))
    run_dir = _need_run(root, args.run)
    candidate = _candidate(run_dir, args.candidate)
    prepared = prepare(root, args.run, candidate, environ, role=args.role, minutes=args.max_minutes, dry=args.dry_run, flow=flow)
    plan, job, route = prepared.plan, prepared.job, prepared.route
    if args.dry_run:
        sys.stdout.write(json.dumps(_shown(prepared)) + "\n")
        return 0
    folder = prepared.folder
    started = time.monotonic()
    with contextlib.ExitStack() as held:
        try:
            live = held.enter_context(scanrun.session(root, args.run, route, lock=prepared.lock, runner=RUNNER, tool=job.tool))
        except BaseException:
            cmdkit.drop_empty_folder(folder)                  # refused (a second heavy scanner, no proxy): the folder `prepare` reserved goes again
            raise
        for name, text in job.files.items():
            (folder / name).write_text(text, encoding="utf-8")
        write_json_atomic(folder / "invocation.json", {
            "schema": INVOCATION_SCHEMA, "tool": plan.tool, "mode": "replay", "target": plan.target, "route": route.kind,
            "role": plan.role, "candidate": plan.candidate, "minutes": prepared.minutes, "rate_per_minute": prepared.rate.per_minute})
        with contextlib.ExitStack() as stack:
            secret = stack.enter_context(private_file(job.private, suffix=job.private_suffix)) if job.private is not None else None
            argv = job.build(secret, live.network)
            code, out, err = RUNNER(argv, env=scanrun.guard_env(environ), cwd=str(root), timeout=job.timeout)
            live.code = code
    seconds = round(time.monotonic() - started, 1)

    def after(ran: bool) -> Dict[str, object]:
        return _outcome(run_dir, candidate, plan, folder, ran, code, log="%s\n%s" % (out, err), minutes=prepared.minutes)

    return scanrun.finish(
        root, args.run, tool=job.tool, label=job.label, surface=SURFACE, folder=folder, code=code, out=out, err=err, seconds=seconds,
        ok_codes=job.ok_codes, count=lambda: job.count(folder), reported=job.reported, missing_text=job.missing_text,
        timeout_note=job.timeout_note, summary_extra={"candidate": plan.candidate, "replayer": job.tool, "scanner": plan.scanner,
                                                      "attempt_dir": str(folder), **({"fallback": plan.fallback} if plan.fallback else {})},
        log_reasons=job.log_reasons, notes=job.notes, note_fields={"replay": True, "candidate": plan.candidate}, after=after)


def _attempt_file(run_dir: Path, candidate: str) -> Path:
    """The next `verify/<candidate>-<n>.json`, where `n` is the attempt number of that candidate: one more than the highest number already
    there (1 for the first). The file is claimed with an exclusive create, so two replays that finish together never share a number; the
    caller writes the document over it. A replay that did not complete writes no file and takes no number."""
    folder = run_dir / "verify"
    folder.mkdir(parents=True, exist_ok=True)
    pattern = re.compile(re.escape(candidate) + r"-([0-9]+)\.json", re.ASCII)
    taken = [int(m.group(1)) for m in (pattern.fullmatch(p.name) for p in folder.iterdir()) if m]
    n = max(taken, default=0) + 1
    while True:
        path = folder / ("%s-%d.json" % (candidate, n))
        try:
            os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644))
            return path
        except FileExistsError:
            n += 1


def _active_scan_cut(log: str, minutes: int, code: int) -> bool:
    """Whether the log of an active ZAP replay says its active scan was cut by the time cap (`zap_cmd.scan_state`: it used 95% of its cap or more, or the job was stopped).
    The replay plan gives the active scan `minutes - 1` minutes (`zap_cmd.replay_plan_yaml`); the other jobs of a replay do not matter here."""
    caps = {"spider": 0, "ajax": 0, "passive": 0, "active": max(1, minutes - 1)}
    state = zap_cmd.scan_state(log, caps, mode="full", ajax=False, code=code)
    return any(item["phase"] == "active" for item in state["cut"])                   # type: ignore[union-attr]


PASSIVE_NOTE = ("a passive rule reads one response: reproducing it shows the response again, not an impact; "
                "judge the finding from its evidence and rate it down if it is only a header")


def _outcome(run_dir: Path, original: Mapping[str, Any], plan: Plan, folder: Path, ran: bool, code: int, *, log: str,
             minutes: int) -> Dict[str, object]:
    """`completed`, `reproduced` and `candidates_file` of one attempt: the new output read by `dast_import` (the folder is clean
    by now), written to `verify/<candidate>-<n>.json` (`n` is the attempt number, see `_attempt_file`), and compared with the candidate.
    A ZAP attempt counts only when ZAP ended normally (exit 0) and, for an active plan, its active scan was not cut by the time cap
    (`log` is what the run printed): its exit code and plan notes are in the answer and in the file's `attempt`. A passive plan that reproduced
    also says `evidence_strength: "weak"` and a `note`: a passive rule reads one response, so seeing it again adds no confidence about impact."""
    kind = ("passive" if plan.passive else "active") if plan.tool == "zap" else None
    if not ran:
        return {"completed": False, "reproduced": False}
    state = dast_import.run_state(plan.tool, folder)
    notes = dast_import.plan_notes(plan.tool, folder)
    shown: Dict[str, object] = {"plan": kind} if kind else {}
    if plan.tool == "zap" and code != 0:
        return {"completed": False, "reproduced": False, **shown,
                "why": "ZAP did not end normally (exit %d: %s), so nothing it saw counts either way" % (
                    code, "warnings in its plan" if code == 2 else "an error in its plan")}
    if kind == "active" and _active_scan_cut(log, minutes, code):
        return {"completed": False, "reproduced": False, **shown,
                "why": "ZAP's active scan was cut by its time cap; the replay does not count"}
    try:
        found = dast_import.candidates(plan.tool, folder, run_dir=run_dir, keep_evidence=True)
    except ValueError:
        return {"completed": False, "reproduced": False, **shown}
    matching = [c for c in found["candidates"] if same_issue(original, c, plan.tool)]
    reproduced = bool(matching)
    if not reproduced and state is not None and state["incomplete"]:
        # dalfox found nothing and says it did not look at everything: that is no clean result
        return {"completed": False, "reproduced": False, "why": "dalfox says its run was incomplete (%d failed requests)"
                                                              % state["failed_requests"]}
    out = _attempt_file(run_dir, plan.candidate)
    if kind:
        found = {**found, "attempt": {"plan": kind, "zap_exit": code, "plan_notes": notes}}
    write_json_atomic(out, found)
    answer: Dict[str, object] = {"completed": True, "reproduced": reproduced, "candidates_file": str(out), **shown}
    if reproduced:
        answer["reproduced_by"] = matching[0]["oracle"]               # the oracle that fired again: the finding records it (findings.py add --reproduced-by)
        if kind == "passive":
            answer["evidence_strength"] = "weak"
            answer["note"] = PASSIVE_NOTE
    return answer


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dast_cmd.py", description="Replay a dynamic candidate on its single URL.", allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("replay", help="run one replay of a DAST- candidate and say whether it reproduced", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--candidate", required=True, metavar="DAST-ID", help="a DAST- candidate of the run's candidates/*.json")
    p.add_argument("--role", help="a role of scope.yml, instead of the one the candidate was found with")
    p.add_argument("--max-minutes", type=int, metavar="N", help="time budget, 1 to %d (default %d); the guard stops the container after it"
                   % (MAX_MINUTES, DEFAULT_MINUTES))
    p.add_argument("--flow", metavar="FLOW", help="the flow whose human approval lets a production target run (`qa_guard.py approve grant --flow`); without a granted one a production run stays refused")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and run nothing")
    p.set_defaults(func=cmd_replay)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
