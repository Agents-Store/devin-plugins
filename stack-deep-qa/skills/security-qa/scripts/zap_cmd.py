"""OWASP ZAP through its Automation Framework: one plan, one container, behind the guard and the scanner network.

`zap_cmd.py zap --run R --target URL` writes a plan (`plan_yaml`) into `runs/<run>/dast/zap/<n>/`, mounts that folder at
`/zap/work` and runs `zap.sh -silent -notel -cmd -autorun` in the pinned image, as `provision.docker_argv` builds it
(read-only root, no capabilities, at most 4 CPUs and 6 GB, the run label `deep-qa.run=<run>` and `deep-qa.tool=zap`).
The plan always ends with two reports: `report.json` (the `traditional-json-plus` template, with every request and
response) and `report.sarif.json` (`sarif-json`). `dast_import.py` turns them into `DAST-` candidates.

ZAP is a heavy scanner: `scanrun.session` holds `runs/<run>/scanner.lock` for the whole run on every route (sandbox included), and a second heavy
scanner of the run exits 4 ("another scanner (nuclei, started 17:05) holds this run; wait or stop it"); a dry run takes no lock.

The network is the control, the guard the door. The one `qa_guard.py run` carries `--target URL --class active-scan
--surface security` (ZAP is always `active-scan`: even a passive plan crawls), and the plan names that origin only: its
context, its OpenAPI import (`targetUrl` is the guarded target whatever the spec's `servers` say) and its GraphQL endpoint
(both must be on that origin). A plan holds one origin; another origin is another run. The container never gets `bridge`:

- a local target (a loopback address that is one of the run's sandbox ports) is reached through the run's forwarder,
  `--network container:qa-<run>-fwd`, with no proxy;
- any other host goes through the run's egress proxy: `egress.allowed_for` keeps the `host:port` pairs the guard allows
  for `active-scan`, `egress.start` starts Squid for exactly those, the container joins `qa-<run>_egress_in` and the plan's
  `env.proxy` points at `qa-<run>-egress:3128`. The proxy and its networks are removed when the run ends, whatever its result.

Pace: the scope's rate for the target (`common.pace_for`) sets the active scan's `threadPerHost` (1 or 2) and `delayInMs`
(never faster than the scope), and a global per-host cap of the Network add-on (`network.ratelimit`, whole requests per
second) backs it for every job, the spiders and the OpenAPI import included. That cap cannot go below 1 request a second, so
a target whose scope rate is under 1 a second is refused: exit 4, a ledger note `{"scanner": "zap", "status": "refused",
"skipped": reason}`, no plan and no container. Raise the rate of that target in scope.yml, or use Nuclei.

A role whose credential the API may not take is named before the scan: when the OpenAPI file given with `--openapi` declares `components.securitySchemes` and none of them
can carry the `Authorization: <scheme> <token>` header the role sends (an `apiKey` in a query, a cookie or a header other than `Authorization`; an `http` scheme
that is neither `bearer` nor the role's word), standard error says `zap: role R sends an Authorization <scheme> header, but the spec declares <schemes>: the scan may stop at
the authentication layer` (`spec_auth_mismatch`; a JSON spec is read with `json`, a YAML one by a line scan of the block; a spec URL, a block it cannot read and an
entry it cannot tell say nothing). The scan itself is not stopped.

Secrets: ZAP reads its authentication header only from its process environment. `--role ROLE` puts
`ZAP_AUTH_HEADER_VALUE=<scheme> <token>` (the scheme word of the login recipe, Bearer by default) and `ZAP_AUTH_HEADER_SITE=<target host>` into a private file (mode 0600, outside
`.deep-qa/`) that `docker run --env-file` reads; the file is removed when the run ends, SIGTERM and SIGHUP included (`cmdkit.run_main` unwinds on them; only SIGKILL
leaves it). Nothing secret is on a command line,
in the plan or in `invocation.json`. What the target echoed (a token in a response body) is hidden by value in the run's
folder after the run (`secrets_scrub.scrub_tree`).

No add-on is installed or updated (`-addonupdate`, `-addoninstall` are never passed), nothing calls home (`-silent -notel`),
and ZAP's exit code is plan health, not findings: 0 clean, 1 an error in the plan, 2 warnings. The ledger note of a run is
`{"scanner": "zap", "status", "exit", "results", "seconds"}` (`status` `failed` for no report or another exit code).
`--ajax` adds the AJAX spider, which needs Firefox in the image and an executable home folder (it unpacks a browser driver
there and runs it; with the usual `noexec` memory folder it finds no URL and reports no error): the home folder is
mounted `exec` for that run and for no other. It is off by default.

A scan that a time cap ended is not complete: the printed JSON has `complete` (`true`, `false`, or `null` when the log gives no time to decide, with `unverified` saying why; a ZAP exit
0 or 2 that wrote no report is `false`, as the run is `failed`), `cut_by` (`max-minutes`, or `timeout` for a run the guard stopped), `cut`
(the phases that used 95 % of their cap or whose job was stopped, with the minutes they used and their cap), `phases_timed` and, in full mode, `active_scan`
(`given_minutes`, `used_minutes`, `stopped_on_time`: true when the scan stayed within its cap plus a minute, also when it finished early, false only when ZAP ran past the cap),
all read from the log's `Job <name> finished, time taken:` lines; the same is kept in `scan-status.json` of
the run's folder for `dast_import.py candidates`, and a cut phase is a line on standard error. The exit code stays 0.

A scan that found no page is not a clean one either: the spider, the OpenAPI import and the AJAX spider each carry a statistic test (`type: stats`,
`onFail: warn`, `>= 1` on the statistic ZAP documents for the job), and when every one of them failed, standard error says `zap: the spider found no page and no
import added a URL: only the start URL was scanned; a run with no finding is not a pass` (`found_no_page`; a plan with a GraphQL import, which has no statistic,
and a log that says the in-memory statistics were not initialised never say it). ZAP's own exit is then 2 (a plan warning); the wrapper's stays 0. A refused second heavy scanner (the run's
scanner lock) leaves no new numbered folder.

Exit codes: 0 the run finished (its own exit code is in the printed JSON), 2 usage, 4 the target has no route or the image is
missing, 5 bad state or a file that could not be cleaned of a secret, 124/125/126/127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import json
import re
import time
from pathlib import Path
from urllib.parse import urlsplit
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import common  # noqa: E402
from common import Pace, guarded, image_present, pace_for, role_token, write_json_atomic  # noqa: E402
from masking import plain_text  # noqa: E402
import dast_import  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import scanrun  # noqa: E402
from secret_file import private_file  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, need_run as _need_run, need_scope as _scope  # noqa: E402

ZAP_TOOL = "zap"
SURFACE = "security"
ACTION_CLASS = "active-scan"
MODES = ("baseline", "full")
DEFAULT_MINUTES = {"baseline": 10, "full": 60}
MAX_MINUTES = 240
WORK_DIR = "/zap/work"                  # not /zap/wrk: the guard reads `wrk` as the load tool of that name
SPEC_DIR = "/spec"
HOME_DIR = "/zap-home/.ZAP"
PLAN_NAME = "plan.yaml"
JSON_REPORT = "report"                  # the report job appends `.json`
SARIF_REPORT = "report.sarif"           # ... and `.json`: report.sarif.json
HEAP = "-Xmx3g"                         # the image sizes the heap from the host's memory, not the container's limit
CONTEXT = "target"
INVOCATION_SCHEMA = "deep-qa/dast-invocation@1"
AUTH_VALUE_ENV = "ZAP_AUTH_HEADER_VALUE"
AUTH_SITE_ENV = "ZAP_AUTH_HEADER_SITE"
MIN_PER_MINUTE = 60                     # the Network add-on's cap is whole requests per second: a slower scope is refused
PLAN_MARGIN_MINUTES = 5                 # the plan's hard stop is this long after its jobs' own caps
RUNNER_MARGIN_SECONDS = 180.0           # the runner waits this long after the plan's hard stop
MAX_SPEC_BYTES = 16 * 1024 * 1024
PLAN_EXIT_CODES = (0, 1, 2)             # ZAP: clean, an error in the plan, warnings
STATUS_SCHEMA = "deep-qa/scan-status@1"
STATUS_FILE = "scan-status.json"        # what the wrapper says about the run's completeness; `dast_import.py candidates` repeats it
CUT_SHARE = 0.95                        # a phase that used this share of its cap or more was cut by it
ON_TIME_SLACK_MINUTES = 1.0             # the active scan checks its cap between rules and requests: a minute over is still "on time"

RUNNER = provision.RUNNER               # patchable, as in provision.py: runner(argv, *, env, cwd, timeout) -> (code, out, err)

_PATH_CHARS_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*", re.ASCII)
_PLAIN_RE = re.compile(r"[A-Za-z0-9_./-]+", re.ASCII)
_PLUGIN_ID_RE = re.compile(r"[0-9]{1,9}", re.ASCII)
_RESERVED = frozenset(("true", "false", "null", "yes", "no", "on", "off", "y", "n"))
_NUMBER_RE = re.compile(r"[-+]?[0-9][0-9._eE+-]*", re.ASCII)
# `Job activeScan finished, time taken: 00:21:02.4` (the Automation Framework's own line at the pin, ZAP 2.17.1)
_JOB_TIME_RE = re.compile(r"^\s*Job (spider|spiderAjax|passiveScan-wait|activeScan) finished, time taken: ([0-9]+):([0-9]{2}):([0-9]{2}(?:\.[0-9]+)?)\s*$",
                          re.M | re.ASCII)
_JOB_STOPPED_RE = re.compile(r"^\s*Job (spider|spiderAjax|passiveScan-wait|activeScan)\b[^\n]*\b(?:stopped|duration limit|max(?:imum)? (?:scan )?duration|"
                             r"time limit)", re.M | re.I | re.ASCII)
# The passive scan rules of ZAP 2.17.1, by plugin id: the rules of type `Passive` at status release or beta in ZAP's alert list
# (the alert list of the ZAP documentation, read on 2026-12-21; a rule of status alpha, an add-on of the marketplace, is not in the image). A passive rule
# has no place in an active scan policy (ZAP answers `Unrecognised active scan rule ID` and exits 2), so a replay of one runs a plan with no
# active scan job: the passive scan reads the response of the replayed request and either raises the rule again or does not. An id that is
# not in this list gets the active plan, and when it is a passive rule after all, the warning makes that attempt `failed`, never a result.
PASSIVE_RULES = (2, 3, 10003, 10009, 10010, 10011, 10015, 10017, 10019, 10020, 10021, 10023, 10024, 10025, 10026, 10027, 10028, 10029,
                 10030, 10031, 10032, 10033, 10034, 10035, 10036, 10037, 10038, 10039, 10040, 10041, 10042, 10043, 10044, 10049, 10050,
                 10052, 10054, 10055, 10056, 10057, 10061, 10062, 10063, 10096, 10097, 10098, 10099, 10103, 10105, 10108, 10109, 10110,
                 10111, 10112, 10113, 10115, 10116, 10202, 20020, 90001, 90002, 90003, 90004, 90011, 90022, 90030, 90033)
# job type -> (the words of its test's name, the documented statistic of the URLs the job added); the AF's graphql job has none, so it has no test
URL_STATISTICS = {"spider": ("spider", "automation.spider.urls.added"), "openapi": ("openapi", "openapi.urls.added"),
                  "spiderAjax": ("ajax spider", "spiderAjax.urls.added")}
_URLS_FAILED_RE = re.compile(r"^\s*Job (spider|openapi|spiderAjax) test of type stats failed: deep-qa [a-z ]+ added a url \[0 < 1\]\s*$", re.M | re.ASCII)
_STATS_OFF_RE = re.compile(r"in memory stats haven't been initialised", re.I)
PHASES = (("spider", "spider"), ("spiderAjax", "ajax"), ("passiveScan-wait", "passive"), ("activeScan", "active"))   # job name, key of `budget`


# ---------------------------------------------------------------- URLs

_split, _origin, _show, _same_origin = cmdkit.split_url, cmdkit.origin_of, cmdkit.show_url, cmdkit.same_origin


# ---------------------------------------------------------------- the plan

def _scalar(value: object) -> str:
    """One YAML scalar in the plugin's strict subset: a plain token only when it cannot be read as another type."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    text = str(value)
    if _PLAIN_RE.fullmatch(text) and text.lower() not in _RESERVED and not _NUMBER_RE.fullmatch(text) \
            and not text.startswith("-"):
        return text
    return json.dumps(text)


class _Out:
    def __init__(self) -> None:
        self.lines: List[str] = []

    def add(self, depth: int, text: str) -> None:
        self.lines.append("  " * depth + text)

    def mapping(self, depth: int, values: Mapping[str, object], first_dash: bool = False) -> None:
        for number, (key, value) in enumerate(values.items()):
            lead = "- " if first_dash and number == 0 else ("  " if first_dash else "")
            self.add(depth, "%s%s: %s" % (lead, key, _scalar(value)))


def min_minutes(mode: str, ajax: bool) -> int:
    """The least time budget a plan can keep: every job it runs is capped at one minute at least (spider, passive-scan wait, the
    AJAX spider with `--ajax`, the active scan in `full` mode), so a smaller budget would spend more than it says."""
    if mode not in MODES:
        raise ValueError("mode is one of %s" % ", ".join(MODES))
    return 2 + (1 if ajax else 0) + (1 if mode == "full" else 0)


def budget(mode: str, ajax: bool, minutes: Optional[int]) -> Dict[str, int]:
    """The caps of one plan, in minutes (`plan_seconds` in seconds): the jobs share `minutes`, and the plan's own hard stop
    comes `PLAN_MARGIN_MINUTES` after them, so it is never what ends a normal run (reports are the last job). A budget below
    `min_minutes(mode, ajax)` is a ValueError naming that floor: the plan would spend the floor, not what was asked."""
    floor = min_minutes(mode, ajax)
    total = DEFAULT_MINUTES[mode] if minutes is None else minutes
    if isinstance(total, bool) or not isinstance(total, int) or not 1 <= total <= MAX_MINUTES:
        raise ValueError("the time budget is 1 to %d minutes" % MAX_MINUTES)
    if total < floor:
        raise ValueError("the time budget of a %s plan%s is at least %d minutes (each job is capped at one minute at least), not %d"
                         % (mode, " with the AJAX spider" if ajax else "", floor, total))
    spider = max(1, total // 5)
    ajax_minutes = max(1, total // 5) if ajax else 0
    passive = max(1, min(5, total // 10))
    active = max(1, total - spider - ajax_minutes - passive) if mode == "full" else 0
    spent = spider + ajax_minutes + passive + active
    return {"spider": spider, "ajax": ajax_minutes, "passive": passive, "active": active, "total": spent,
            "plan_seconds": (spent + PLAN_MARGIN_MINUTES) * 60}


def pacing(rate: Pace) -> Tuple[int, int]:
    """`(threads, delay in ms)` of the active scan: each thread waits `delay` between its requests, so the pace is
    `threads * 60000 / delay` a minute and never above the rate."""
    threads = 1 if rate.per_minute < 120 else 2
    return threads, -(-threads * 60000 // rate.per_minute)


def _job(out: "_Out", kind: str, parameters: Mapping[str, object], tests: Sequence[Mapping[str, object]] = ()) -> None:
    out.add(1, "- type: %s" % _scalar(kind))
    out.add(2, "parameters:")
    out.mapping(3, parameters)
    if tests:
        out.add(2, "tests:")
        for test in tests:
            out.mapping(3, test, first_dash=True)


def _urls_test(job_kind: str) -> Dict[str, object]:
    """The statistic test of a URL-finding job (the Automation Framework's job tests, `type: stats`): it fails, as a plan warning, when the job added no
    URL. The statistic is the one ZAP documents for the job (the internal statistics list); the count is the job's own (the test reads the change
    since the job started). `onFail: warn` makes the failure a plan warning, which ZAP prints as `Job <job> test of type stats failed: <name> [0 < 1]`."""
    kind, statistic = URL_STATISTICS[job_kind]
    return {"name": "deep-qa %s added a url" % kind, "type": "stats", "statistic": statistic, "operator": ">=", "value": 1, "onFail": "warn"}


def _plan_env(out: "_Out", urls: Sequence[str], *, auth: bool, proxy: Optional[str], plan_seconds: int) -> None:
    """The `env` block every plan starts with: one context for `urls`, the plan's own limits, the egress proxy, and `jobs:`."""
    out.add(0, "env:")
    out.add(1, "contexts:")
    out.add(2, "- name: %s" % _scalar(CONTEXT))
    out.add(3, "urls:")
    for url in urls:
        out.add(4, "- %s" % _scalar(url))
    out.add(3, "includePaths:")
    for url in urls:
        out.add(4, "- %s" % _scalar(re.escape(url) + ".*"))
    if auth:
        out.add(3, "authentication:")
        out.add(4, "method: manual")
    out.add(1, "parameters:")
    out.mapping(2, {"failOnError": False, "failOnWarning": False, "continueOnFailure": True, "progressToStdout": True,
                    "maxDuration": plan_seconds})
    if proxy is not None:
        host, port = cmdkit.proxy_parts(proxy)
        out.add(1, "proxy:")
        out.mapping(2, {"hostname": host, "port": port})
    out.add(0, "jobs:")


def _report_jobs(out: "_Out") -> None:
    """The two reports every plan ends with: the JSON one with requests and responses, and the SARIF one."""
    for template, name in (("traditional-json-plus", JSON_REPORT), ("sarif-json", SARIF_REPORT)):
        _job(out, "report", {"template": template, "reportDir": WORK_DIR, "reportFile": name, "reportTitle": "deep-qa ZAP",
                             "displayReport": False})


def plan_yaml(targets: Sequence[str], *, mode: str, openapi: Optional[str], graphql: Optional[str], rate: Pace, auth: bool,
              proxy: Optional[str], ajax: bool = False, max_minutes: Optional[int] = None) -> str:
    """The Automation Framework plan for `targets`, which are URLs of one origin (ValueError for none or for several).

    `mode` is `baseline` (OpenAPI and GraphQL imports, spider, AJAX spider when `ajax`, passive-scan wait, reports) or `full`
    (plus an active scan). `openapi` is a container path (`/spec/<file>`) or a URL on the target's origin; `graphql` is the
    endpoint URL on that origin. `auth` sets the context's authentication method to `manual`: the header itself comes from
    ZAP's process environment. `proxy` is `http://host:port` of the egress proxy. Every job is capped by the time budget."""
    if mode not in MODES:
        raise ValueError("mode is one of %s" % ", ".join(MODES))
    if not isinstance(targets, (list, tuple)) or not targets:
        raise ValueError("a plan needs at least one target")
    urls = [_show(*_split(t, "a target")) for t in targets]
    for url in urls[1:]:
        _same_origin(url, urls[0], "a target")                  # one origin per plan, or the guard did not see the rest
    caps = budget(mode, ajax, max_minutes)
    spider_threads = 1 if rate.per_minute < 120 else 2
    full = mode == "full"
    out = _Out()
    _plan_env(out, urls, auth=auth, proxy=proxy, plan_seconds=caps["plan_seconds"])
    job = lambda kind, parameters, tests=(): _job(out, kind, parameters, tests)

    if openapi is not None:
        if isinstance(openapi, str) and openapi.startswith("/"):
            if _PATH_CHARS_RE.fullmatch(openapi) is None or ".." in openapi.split("/"):
                raise ValueError("a spec path is a plain container path")
            where = {"apiFile": openapi}
        else:
            where = {"apiUrl": _same_origin(openapi, urls[0], "the OpenAPI URL")}
        job("openapi", {**where, "targetUrl": urls[0], "context": CONTEXT}, tests=[_urls_test("openapi")])       # never the spec's own `servers`
    if graphql is not None:
        job("graphql", {"endpoint": _same_origin(graphql, urls[0], "the GraphQL endpoint"), "context": CONTEXT})
    job("spider", {"context": CONTEXT, "maxDuration": caps["spider"], "maxDepth": 5, "threadCount": spider_threads,
                   "parseRobotsTxt": True, "parseSitemapXml": True, "processForm": True, "postForm": full}, tests=[_urls_test("spider")])
    if ajax:
        job("spiderAjax", {"context": CONTEXT, "maxDuration": caps["ajax"], "numberOfBrowsers": 1, "inScopeOnly": True,
                           "browserId": "firefox-headless"}, tests=[_urls_test("spiderAjax")])
    job("passiveScan-wait", {"maxDuration": caps["passive"]})
    if full:
        job("activeScan", _active_parameters(rate, caps["active"]))
    _report_jobs(out)
    return "\n".join(out.lines) + "\n"


def _active_parameters(rate: Pace, minutes: int) -> Dict[str, object]:
    """The parameters of an active scan job: the scope's pace and a cap of `minutes` for the scan (a rule gets at most 5)."""
    threads, delay = pacing(rate)
    return {"context": CONTEXT, "threadPerHost": threads, "delayInMs": delay, "maxRuleDurationInMins": min(5, minutes),
            "maxScanDurationInMins": minutes, "maxAlertsPerRule": 25, "handleAntiCSRFTokens": False,
            "injectPluginIdInHeader": False, "scanHeadersAllRequests": False}


def is_passive_rule(plugin: object) -> bool:
    """Whether `plugin` (a plugin id as text) is a passive scan rule of ZAP 2.17.1 (`PASSIVE_RULES`): False for anything else, a non-id included."""
    return isinstance(plugin, str) and _PLUGIN_ID_RE.fullmatch(plugin) is not None and int(plugin) in PASSIVE_RULES


def replay_plan_yaml(url: object, plugin: object, *, rate: Pace, auth: bool, proxy: Optional[str], minutes: object,
                     passive: bool = False) -> str:
    """The plan of a replay: one URL (with its query string), one request to it, and an active scan whose policy has every rule
    off but `plugin`, the rule that raised the candidate (`defaultThreshold: Off`; the rule at `Medium`, the threshold of a default
    scan, so it reports what the default scan would). No spider, no import, no AJAX spider: ZAP sends the one request that puts
    the URL into its site tree and attacks that node. The passive scanner reads the response, as in any plan (its alerts are
    other rules' and do not matter to a replay). The context holds the URL's path without its query string: ZAP's active scan finds
    nothing to attack in a context whose URL regex ends in a query (checked live on 2026-12-09: the scan ended in 0 seconds with no
    request, with the default policy too), while the requestor's one request, with the query, is in the tree under that path. `minutes` caps the run (1 to `MAX_MINUTES`; the passive wait takes 1 of them) and
    the reports are the same two as a scan's. ValueError for a URL that is not one plain http(s) URL, a plugin id that is not 1 to
    9 digits, a budget out of range or a bad proxy.

    With `passive` (the rule is a passive one, `is_passive_rule`) the plan has no active scan job and no policy: the requestor job and the passive
    scan wait are the whole attack, and the report holds the alert only when the passive scan flagged the response again."""
    scheme, host, port, path = _split(url, "the URL", query=True)
    shown = _show(scheme, host, port, path)
    bare = _show(scheme, host, port, urlsplit(path).path or "/")      # the context holds the URL without its query (see below)
    if not isinstance(plugin, str) or _PLUGIN_ID_RE.fullmatch(plugin) is None:
        raise ValueError("a ZAP rule is its plugin id, 1 to 9 digits")
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= MAX_MINUTES:
        raise ValueError("the time budget is 1 to %d minutes" % MAX_MINUTES)
    active = max(1, minutes - 1)
    out = _Out()
    _plan_env(out, [bare], auth=auth, proxy=proxy, plan_seconds=(minutes + PLAN_MARGIN_MINUTES) * 60)
    out.add(1, "- type: requestor")
    out.add(2, "requests:")
    out.add(3, "- url: %s" % _scalar(shown))
    out.add(4, "method: GET")
    _job(out, "passiveScan-wait", {"maxDuration": 1})
    if not passive:
        _job(out, "activeScan", _active_parameters(rate, active))
        out.add(2, "policyDefinition:")
        out.mapping(3, {"defaultStrength": "Medium", "defaultThreshold": "Off"})
        out.add(3, "rules:")
        out.mapping(4, {"id": int(plugin), "threshold": "Medium", "strength": "Medium"}, first_dash=True)
    _report_jobs(out)
    return "\n".join(out.lines) + "\n"


def auth_env(token: str, host: str, scheme: str = "Bearer") -> bytes:
    """The private environment file of a role run: ZAP reads its authentication header only from its process environment, and
    sends it to the hosts whose name contains `host`. `scheme` is the word of the role's login recipe (`Bearer` without one)."""
    return ("%s=%s\n%s=%s\n" % (AUTH_VALUE_ENV, common.auth_value(scheme, token), AUTH_SITE_ENV, host)).encode("utf-8")


def rate_limit_args(host: str, rate: Pace) -> List[str]:
    """`-config` pairs for the Network add-on's per-host cap: whole requests per second for every request ZAP sends to
    `host`, whatever the job. The add-on takes whole numbers only, so `cmd_zap` never runs a scope rate under 1 a second."""
    base = "network.ratelimit.rules.rule(0)."
    pairs = (("description", "deep-qa-scope-rate"), ("enabled", "true"), ("matchStr", host), ("regex", "false"),
             ("reqsPerSec", str(rate.rps)), ("groupBy", "HOST"))
    args: List[str] = []
    for key, value in pairs:
        args += ["-config", "%s%s=%s" % (base, key, value)]
    return args


def zap_args(rate: Pace, host: str) -> List[str]:
    """The command inside the container: ZAP silent, without telemetry, on its own home folder (the image's user may have no
    passwd entry), running the plan; no add-on is installed or updated."""
    return ["zap.sh", HEAP, "-silent", "-notel", "-cmd", "-dir", HOME_DIR, *rate_limit_args(host, rate),
            "-autorun", "%s/%s" % (WORK_DIR, PLAN_NAME)]


# ---------------------------------------------------------------- how complete a run was

def job_seconds(log: str) -> Dict[str, float]:
    """The seconds each job of the plan took, from the Automation Framework's `Job <name> finished, time taken: H:MM:SS.f` lines of `log`
    (only the jobs the budget caps: the spiders, the passive wait and the active scan). A job that printed none is not in the answer."""
    found: Dict[str, float] = {}
    for name, hours, minutes, seconds in _JOB_TIME_RE.findall(log):
        found[name] = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    return found


def scan_state(log: str, caps: Mapping[str, int], *, mode: str, ajax: bool, code: int) -> Dict[str, object]:
    """What the run's own log says about whether a time cap ended a phase: `{complete, cut_by, cut, phases_timed, unverified, active_scan}`.

    A phase is cut when it used `CUT_SHARE` of its cap or more, or when the log says the job was stopped (a cap, a limit). `cut` lists those
    phases with the minutes they used and their cap; `cut_by` is `max-minutes` then (and `timeout` for a run the guard stopped, which has no
    log to read), else None. `phases_timed` is how many phases the log gave a time for. `complete` is True only when the scan ended normally (its exit code is one ZAP uses
    for a finished plan, and not 1) and the active phase of a full run (a phase of a baseline) has a time in the log; with no time it is None and
    `unverified` says why; a guard exit, a crash and a plan error are False with `unverified` naming the exit.
    `active_scan` (a full run only) says the minutes the active scan was given, the minutes it used and whether it stopped on time
    (`stopped_on_time`: true when it stayed within its cap plus a minute, also when it finished early; false only when ZAP ran past the cap; None when the log has no time for it)."""
    times = job_seconds(log)
    stopped = {m.group(1) for m in _JOB_STOPPED_RE.finditer(log)}
    cut: List[Dict[str, object]] = []
    for job, key in PHASES:
        cap = caps.get(key, 0)
        if cap <= 0:
            continue
        used = times.get(job)
        if job in stopped or (used is not None and used >= CUT_SHARE * cap * 60):
            cut.append({"phase": key, "used_minutes": round(used / 60.0, 1) if used is not None else None, "cap_minutes": cap})
    complete: Optional[bool] = True
    unverified: Optional[str] = None
    if cut or code == 124:
        complete = False
    elif code not in PLAN_EXIT_CODES:                                  # a guard refusal or failure (125-127), a crash: the plan did not run to its end
        complete, unverified = False, "the scan did not end normally (exit %d)" % code
    elif code == 1:                                                    # ZAP's own "an error in the plan": a job may not have run
        complete, unverified = False, "ZAP reported an error in its plan (exit 1): a job may not have run"
    else:
        wanted = "activeScan" if mode == "full" and caps.get("active", 0) > 0 else None
        if wanted is not None and wanted not in times:
            complete, unverified = None, "the log has no job time for %s: a cut cannot be told from a finish" % wanted
        elif wanted is None and not times and any(caps.get(key, 0) > 0 for _job, key in PHASES):
            complete, unverified = None, "the log has no job time for any phase: a cut cannot be told from a finish"
    state: Dict[str, object] = {"complete": complete, "cut_by": "max-minutes" if cut else ("timeout" if code == 124 else None),
                                "cut": cut, "phases_timed": len(times), "unverified": unverified}
    if mode == "full":
        used = times.get("activeScan")
        minutes = round(used / 60.0, 1) if used is not None else None
        state["active_scan"] = {"given_minutes": caps["active"], "used_minutes": minutes,
                                "stopped_on_time": None if minutes is None else minutes <= caps["active"] + ON_TIME_SLACK_MINUTES}
    return state


def fold_report(state: Dict[str, object], folder: Path, code: int) -> None:
    """A ZAP exit that is a finished plan (0 or 2) with no JSON report is a failed run (`scanrun.finish` says `failed`), so `scan-status.json` must not say
    `complete: true` for it: the state is made False, with `unverified` saying that the report is missing. A state that is already False keeps its reason."""
    if code in PLAN_EXIT_CODES and state["complete"] is not False and not (folder / (JSON_REPORT + ".json")).is_file():
        state["complete"] = False
        state["unverified"] = "ZAP exited %d but wrote no report file %s.json: the run failed" % (code, JSON_REPORT)


def _say_cut(state: Mapping[str, object]) -> None:
    """One line on standard error for each cut phase, and one for the run: a scan that a cap ended is not a complete one."""
    for item in state["cut"]:                                                                # type: ignore[union-attr]
        used = item["used_minutes"]
        cmdkit.warn("zap: the %s scan used %s of its %d minutes (its cap, from --max-minutes): it was cut short"
                    % (item["phase"], "%.1f" % used if used is not None else "all", item["cap_minutes"]))
    if state["cut"] or state["cut_by"] == "timeout":
        cmdkit.warn("zap: the scan is not complete (%s): a run with no finding is not a pass; raise --max-minutes or narrow the target"
                    % state["cut_by"])
    elif state["complete"] is not True:
        cmdkit.warn("zap: the scan is %s (%s): a run with no finding is not a pass" % ("not complete" if state["complete"] is False else "not verified as complete", state["unverified"]))


# ---------------------------------------------------------------- the spec's security schemes against the role's header

_BEARER_WORDS = ("bearer", "jwt", "token")             # the scheme words of a role's login recipe (`common.valid_scheme`): all three ride in `Authorization`
_YAML_COMMENT_RE = re.compile(r"\s+#.*$")
_YAML_KEY_RE = re.compile(r"^([^\s#:][^:]*):(?:\s+(.*))?$")


def _yaml_value(text: str) -> str:
    return _YAML_COMMENT_RE.sub("", text or "").strip().strip("'\"")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _yaml_schemes(text: str) -> Optional[List[Dict[str, object]]]:
    """The `components.securitySchemes` of a YAML spec by a plain line scan (the block, its entries and each entry's `type`, `scheme`, `in` and `name` fields),
    or None when there is no such block. An entry written in flow style or as a `$ref` has no fields here, so it is unknown to the caller."""
    lines = [l.rstrip() for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    start = next((i for i, l in enumerate(lines) if _indent(l) == 0 and re.match(r"components:\s*(#.*)?$", l)), None)
    if start is None:
        return None
    block: List[str] = []
    for line in lines[start + 1:]:
        if _indent(line) == 0:
            break
        block.append(line)
    heads = [i for i, l in enumerate(block) if re.match(r"securitySchemes:\s*(#.*)?$", l.strip()) and _indent(l) == min(_indent(x) for x in block)]
    if not heads:
        return None
    inner: List[str] = []
    for line in block[heads[0] + 1:]:
        if _indent(line) <= _indent(block[heads[0]]):
            break
        inner.append(line)
    if not inner:
        return None
    entry_indent = min(_indent(l) for l in inner)
    schemes: List[Dict[str, object]] = []
    field_indent: Optional[int] = None
    for line in inner:
        found = _YAML_KEY_RE.match(line.strip())
        if found is None:
            continue
        if _indent(line) == entry_indent:
            schemes.append({} if not _yaml_value(found.group(2) or "") else {"type": None})      # `key: {type: ...}` or a scalar: flow style, unknown
            field_indent = None
        elif schemes:
            if field_indent is None:
                field_indent = _indent(line)
            if _indent(line) == field_indent and found.group(1) in ("type", "scheme", "in", "name"):
                schemes[-1][found.group(1)] = _yaml_value(found.group(2) or "")
    return schemes


def _declared_schemes(text: str) -> Optional[List[Dict[str, object]]]:
    """The security schemes a spec declares, as dicts of what the entry says (`type`, `scheme`, `in`, `name`), or None when the text has none or is not a spec."""
    try:
        document = json.loads(text)
    except ValueError:
        return _yaml_schemes(text)
    components = document.get("components") if isinstance(document, dict) else None
    schemes = components.get("securitySchemes") if isinstance(components, dict) else None
    if not isinstance(schemes, dict) or not schemes:
        return None
    return [value if isinstance(value, dict) else {} for value in schemes.values()]


def spec_auth_mismatch(text: str, scheme: str) -> Optional[str]:
    """The declared security schemes of the OpenAPI spec `text`, as a short list, when none of them can carry the `Authorization: <scheme> <token>` header a
    role sends; None when one can, when there is no `components.securitySchemes`, and when any entry cannot be told (an unknown type, a missing field, a
    `$ref`, flow style in YAML). An `apiKey` in a query, a cookie or a header other than `Authorization` cannot; an `http` scheme can when it is the role's
    word or `bearer` (the three scheme words ride alike); `oauth2` and `openIdConnect` send a bearer token and can."""
    declared = _declared_schemes(text) if isinstance(text, str) else None
    if not declared:
        return None
    word = str(scheme).lower()
    said: List[str] = []
    for entry in declared:
        kind = entry.get("type")
        if kind == "apiKey" and isinstance(entry.get("in"), str) and isinstance(entry.get("name"), str) and entry["in"] and entry["name"]:
            if entry["in"] == "header" and str(entry["name"]).lower() == "authorization":
                return None
            said.append("apiKey in %s %s" % (plain_text(str(entry["in"]), 20), plain_text(str(entry["name"]), 40)))
        elif kind == "http" and isinstance(entry.get("scheme"), str) and entry["scheme"]:
            name = str(entry["scheme"]).lower()
            if name == word or (name == "bearer" and word in _BEARER_WORDS):
                return None
            said.append("http %s" % plain_text(str(entry["scheme"]), 20))
        else:
            return None                    # oauth2 and openIdConnect (a bearer token), or an entry that cannot be told: nothing is said
    return ", ".join(dict.fromkeys(said))


def _say_spec_auth(spec: Optional[Path], role: Optional[str], scheme: str) -> None:
    """Before the scan: one line when the role's `Authorization` header has no scheme of the spec to be taken as (a scan sent that way is answered 401 throughout)."""
    if spec is None or not role:
        return
    try:
        text = spec.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    declared = spec_auth_mismatch(text, scheme)
    if declared:
        cmdkit.warn("zap: role %s sends an Authorization %s header, but the spec declares %s: the scan may stop at the authentication layer"
                    % (plain_text(role, 60), plain_text(scheme, 20), declared))


def found_no_page(log: str, *, openapi: bool, graphql: bool, ajax: bool) -> bool:
    """True when the run's log says that every job of the plan that finds URLs (the spider, the OpenAPI import, the AJAX spider) added none: each of their
    tests failed. Only a failed test says it (the test is what counts the URLs), so a log without those lines, a plan with a GraphQL import (which has no
    statistic: it may have added pages) and a log that says the statistics were not initialised (a count of 0 is then not a count) all say False."""
    if graphql or _STATS_OFF_RE.search(log):
        return False
    failed = set(_URLS_FAILED_RE.findall(log))
    wanted = {"spider"} | ({"openapi"} if openapi else set()) | ({"spiderAjax"} if ajax else set())
    return wanted <= failed


def _say_no_page(log: str, *, openapi: bool, graphql: bool, ajax: bool) -> None:
    if found_no_page(log, openapi=openapi, graphql=graphql, ajax=ajax):
        cmdkit.warn("zap: the spider found no page and no import added a URL: only the start URL was scanned; a run with no finding is not a pass")


# ---------------------------------------------------------------- state, scope and the route

def _per_second(rate: Pace) -> str:
    return ("%.2f" % (rate.per_minute / 60.0)).rstrip("0").rstrip(".")


def _judge(root: Path, run_id: str, flow: Optional[str] = None):
    """The guard's own judge for this run: what it allows is what the egress proxy lets through."""
    return scanrun.judge_for(root, run_id, flow)


def _spec_file(root: Path, value: str) -> Path:
    """The OpenAPI file of the project that `--openapi` names (inside the project, a plain name the container can carry)."""
    path = cmdkit.file_arg(root, value, "--openapi", MAX_SPEC_BYTES)
    cmdkit.container_name(path, "--openapi")
    return path


def _route(root: Path, run_id: str, scope: object, urls: Sequence[str], flow: Optional[str] = None) -> scanrun.Route:
    """Where `urls` (the target first, then the spec and GraphQL URLs, all on one origin) can be reached from (`scanrun`)."""
    return scanrun.choose_route(root, run_id, scope, urls, ACTION_CLASS, _judge(root, run_id, flow))


# ---------------------------------------------------------------- the run folder

def _out_dir(run_dir: Path, create: bool) -> Tuple[int, Path]:
    """The next `runs/<run>/dast/zap/<n>/`; created only when `create` is set."""
    return cmdkit.out_dir(run_dir / "dast" / ZAP_TOOL, create)


def _labels(run_id: str) -> Dict[str, str]:
    return scanrun.labels(run_id, ZAP_TOOL)


# ---------------------------------------------------------------- the command

def cmd_zap(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    flow = cmdkit.flow_arg(getattr(args, "flow", None))
    run_dir = _need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    try:
        urls = [_show(*_split(args.target, "--target"))]
        caps = budget(args.mode, args.ajax, args.max_minutes)
    except ValueError as exc:
        raise Stop(2, str(exc))
    target = urls[0]
    _scheme, host, _port = _origin(target, "--target")
    openapi: Optional[str] = None
    spec: Optional[Path] = None
    graphql: Optional[str] = None
    try:
        if args.openapi is not None:
            if args.openapi.startswith(("http://", "https://")):
                openapi = _same_origin(args.openapi, target, "--openapi")
                urls.append(openapi)
            else:
                spec = _spec_file(root, args.openapi)
                openapi = "%s/%s" % (SPEC_DIR, spec.name)
        if args.graphql is not None:
            graphql = _same_origin(args.graphql, target, "--graphql")
            urls.append(graphql)
    except ValueError as exc:
        raise Stop(2, str(exc))
    scope = _scope(root)
    rate = pace_for(scope, target)
    if rate.per_minute < MIN_PER_MINUTE:
        reason = ("the scope allows %s requests a second for %s, and ZAP's network rate limit holds whole requests per second: "
                  "below 1 a second the spiders and the OpenAPI import would outrun the scope. Instead, raise the rate of that target "
                  "in scope.yml to at least 1 request a second, or use Nuclei, which paces by the minute"
                  % (_per_second(rate), plain_text(host, 80)))
        if not args.dry_run:
            scanrun.note(root, args.run, {"scanner": ZAP_TOOL, "status": "refused", "skipped": reason})
        raise Stop(4, "zap refused: " + reason)
    token = None
    if args.role:
        try:
            token = role_token(scope, args.role, environ, root, args.run)
        except ValueError as exc:
            raise Stop(2, plain_text(str(exc), 200))
    _say_spec_auth(spec, args.role, common.auth_scheme(run_dir, args.role) if args.role else "Bearer")
    route = _route(root, args.run, scope, urls, flow)
    dry = args.dry_run
    if not dry and not image_present(root, ZAP_TOOL, lock, environ, RUNNER):
        raise Stop(4, "the zap image is missing: run provision.py install --tool zap (the human must agree)")
    try:
        text = plan_yaml([target], mode=args.mode, openapi=openapi, graphql=graphql, rate=rate, auth=token is not None,
                         proxy=route.proxy, ajax=args.ajax, max_minutes=args.max_minutes)
    except ValueError as exc:
        raise Stop(2, str(exc))
    runner_timeout = caps["plan_seconds"] + RUNNER_MARGIN_SECONDS
    n, folder = _out_dir(run_dir, create=not dry)
    mounts = [Mount(folder, WORK_DIR, "rw")]
    if spec is not None:
        mounts.insert(0, Mount(spec, openapi, "ro"))  # type: ignore[arg-type]
    private: Optional[bytes] = None
    if token is not None:
        private = auth_env(token, host, common.auth_scheme(run_dir, args.role))

    def build(env_file: Optional[Path], network: str) -> List[str]:
        command = provision.docker_argv(ZAP_TOOL, zap_args(rate, host), lock=lock, network=network, mounts=mounts,
                                        labels=_labels(args.run), env_file=env_file,
                                        exec_tmpfs=[lock["tools"][ZAP_TOOL]["home"]] if args.ajax else (), dry_run=dry)
        return guarded(root, target, ACTION_CLASS, args.run, SURFACE, runner_timeout, command, flow)

    if dry:
        with private_file(b"", suffix=".env") as stand_in:         # an empty private file of the same kind, only to build the command
            shown = build(stand_in if private is not None else None, route.network)
        sys.stdout.write(json.dumps([w.replace(str(stand_in), "<private>") for w in shown]) + "\n")
        return 0
    started = time.monotonic()
    with contextlib.ExitStack() as held:
        try:
            live = held.enter_context(scanrun.session(root, args.run, route, lock=lock, runner=RUNNER, tool=ZAP_TOOL))
        except BaseException:
            cmdkit.drop_empty_folder(folder)                  # refused (a second heavy scanner, no proxy): no new numbered folder is left
            raise
        (folder / PLAN_NAME).write_text(text, encoding="utf-8")
        write_json_atomic(folder / "invocation.json", {
            "schema": INVOCATION_SCHEMA, "tool": ZAP_TOOL, "mode": args.mode, "target": target, "route": route.kind,
            "openapi": args.openapi, "graphql": graphql, "role": args.role, "ajax": args.ajax, "minutes": caps["total"],
            "rate_per_minute": rate.per_minute})
        with contextlib.ExitStack() as stack:
            env_file = stack.enter_context(private_file(private, suffix=".env")) if private is not None else None
            argv = build(env_file, live.network)
            code, out, err = RUNNER(argv, env=scanrun.guard_env(environ), cwd=str(root), timeout=runner_timeout)
            live.code = code
    seconds = round(time.monotonic() - started, 1)
    state = scan_state("%s\n%s" % (out, err), caps, mode=args.mode, ajax=args.ajax, code=code)
    fold_report(state, folder, code)
    write_json_atomic(folder / STATUS_FILE, {"schema": STATUS_SCHEMA, **state})
    _say_cut(state)
    _say_no_page("%s\n%s" % (out, err), openapi=openapi is not None, graphql=graphql is not None, ajax=args.ajax)
    return scanrun.finish(
        root, args.run, tool=ZAP_TOOL, label="ZAP", surface=SURFACE, folder=folder, code=code, out=out, err=err, seconds=seconds,
        ok_codes=PLAN_EXIT_CODES, count=lambda: dast_import.count_results(ZAP_TOOL, folder),
        reported=lambda where, log: (where / (JSON_REPORT + ".json")).is_file(), missing_text="no report file %s.json" % JSON_REPORT,
        timeout_note="zap timed out (exit 124): its container was removed", summary_extra=state,
        notes=lambda exit_code: dast_import.plan_notes(ZAP_TOOL, folder) if exit_code in (1, 2) else [])


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zap_cmd.py", description="OWASP ZAP through its Automation Framework.",
                                     allow_abbrev=False)
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("zap", help="run one ZAP plan against one target", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", required=True, metavar="URL", help="the origin to scan; the guard sees exactly this")
    p.add_argument("--openapi", metavar="FILE|URL", help="an OpenAPI file of the project, or a URL on the target's origin")
    p.add_argument("--graphql", metavar="URL", help="the GraphQL endpoint, on the target's origin")
    p.add_argument("--role", help="a role of scope.yml: ZAP sends its token as an Authorization header (the scheme word of the login recipe, Bearer by default) to the target host only")
    p.add_argument("--mode", choices=MODES, default="full", help="baseline: no active scan; full (default): with one")
    p.add_argument("--ajax", action="store_true", help="also run the AJAX spider (needs Firefox in the image)")
    p.add_argument("--max-minutes", type=int, metavar="N",
                   help="time budget of the plan, 1 to %d (default %s); below the floor of the jobs it is refused (exit 2): %s"
                   % (MAX_MINUTES, ", ".join("%s %d" % kv for kv in DEFAULT_MINUTES.items()),
                      ", ".join("%s %d" % (m, min_minutes(m, False)) for m in MODES) + ", one more with --ajax"))
    p.add_argument("--flow", metavar="FLOW", help="the flow whose human approval lets a production target run (`qa_guard.py approve grant --flow`); without a granted one a production run stays refused")
    p.add_argument("--dry-run", action="store_true", help="print the guard command as JSON and create nothing")
    p.set_defaults(func=cmd_zap)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
