# ZAP

OWASP ZAP 2.17.1 (Apache-2.0), the pinned image `ghcr.io/zaproxy/zaproxy`, run through its Automation Framework by
`zap_cmd.py`. It is the one dynamic scanner that crawls and attacks a running target on its own, so it is always class
`active-scan` for the guard, even for a plan that only crawls and watches.

## Run it

```bash
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/provision.py" install --tool zap --yes
python3 "${CLAUDE_SKILL_DIR}/scripts/zap_cmd.py" --root "$ROOT" zap --run "$RUN" --target "http://shop.example.test/" --mode baseline --dry-run
python3 "${CLAUDE_SKILL_DIR}/scripts/zap_cmd.py" --root "$ROOT" zap --run "$RUN" --target "http://shop.example.test/" --mode full --openapi openapi.json --role alice --max-minutes 20
python3 "${CLAUDE_SKILL_DIR}/scripts/dast_import.py" --root "$ROOT" candidates --run "$RUN" --tool zap --dir ".deep-qa/runs/$RUN/dast/zap/1"
```

Install needs the human's yes. `--dry-run` prints the guard command and creates nothing. Each run writes
`runs/<run>/dast/zap/<n>/` (the plan, `invocation.json`, the two reports, `run.log`), one ledger note
`{"scanner": "zap", "status", "exit", "results", "seconds"}`, and prints the same as JSON plus `complete`, `cut_by`, `cut`, `phases_timed`,
`unverified` and (full mode) `active_scan` (see "A scan that a cap ended"; `complete` is `true`, `false` or `null`, and a ZAP exit 0 or 2 with no report file is `false`, as the run is `failed`). `candidates` turns the report into
`DAST-` candidates (`candidates/dast-zap.json`) with evidence under `evidence/dast/zap/`, and repeats `complete` in its own summary. The spider lifts addresses out of page text, so an instance
address that ends in the punctuation of its sentence (`/docs.`, `/notes/7),`) loses the trailing `,` `.` `:` `;` and `)` before it becomes a route (a `)` that closes a `(` of the address stays); a second
`candidates` run merges into the file by candidate id (`--replace` writes only the fresh ones: see the findings format).

## A scan that a cap ended

`--max-minutes` is split between the phases (the spider and the AJAX spider a fifth each, the passive-scan wait a tenth up to 5 minutes, the
active scan the rest), and each phase has its own cap. A phase that used **95 % or more of its cap**, or whose job line in the log says it was
stopped, was cut by the cap: the printed JSON then says `"complete": false, "cut_by": "max-minutes"`, `cut` lists the phase with the minutes it
used and its cap (`{"phase": "active", "used_minutes": 21.0, "cap_minutes": 21}`), and a line on standard error says so. The exit code stays 0
(the scan ran), the ledger note keeps its five fields, and the same answer is kept in `scan-status.json` of the run's folder, which
`dast_import.py candidates` repeats in its summary and in the candidates file (`scan`). A run with no finding that was cut is not a pass: the
phase did not look at everything it was given time for.

The times come from the log's `Job <name> finished, time taken: H:MM:SS` lines (`phases_timed` says how many phases had one).
`complete` has three values: **true** only when the scan ended normally (exit 0 or 2) and the active phase of a full run (any phase of a baseline) has a time in the log;
**false** for a cut, a guard timeout, a guard exit (125 to 127), a crash and a plan error (exit 1); **null** when the log gives no time to decide, with `unverified`
saying why and a line on standard error. A null is not a pass: the wording of the log is the documented one and has not been seen on a live run. A full run also prints `active_scan`: `given_minutes` (what the plan gave the active scan), `used_minutes`
and `stopped_on_time` (true when the scan stayed within its cap plus a minute, also when it finished early; false only when ZAP ran past the cap; null when the log has no time for it). A run the guard
stopped (exit 124) is `complete: false, cut_by: "timeout"`. The log wording is the pinned 2.17.1's; a version that prints other lines gives
`phases_timed: 0` and `complete: null`, never a false "cut" and never a false "complete".

| Option | Meaning |
|---|---|
| `--target URL` | the one origin to scan; the guard is asked about exactly this URL |
| `--mode baseline` | OpenAPI and GraphQL imports, spider, passive-scan wait, reports. Form posts are off |
| `--mode full` | the same plus an active scan (the default) |
| `--openapi FILE` or `URL` | an OpenAPI file inside the project (a file elsewhere is refused with exit 2: copy it into the project first, for example under `.deep-qa/`; it is mounted read-only) or a URL on the target's origin. The import's `targetUrl` is the target: the spec's own `servers` are ignored |
| `--graphql URL` | a GraphQL endpoint on the target's origin (introspection) |
| `--role ROLE` | the role's token goes to ZAP as `Authorization: Bearer ...` (or the scheme word of the role's login recipe, as `JWT`), for the target host only |
| `--ajax` | add the AJAX spider (Firefox in the image: the doctor's `zap` row says whether the pinned image has it, from a no-network `firefox-esr --version` run, so pass `--ajax` only when it does); off by default, because it is slow and a plain crawl is enough for most APIs. It makes ZAP's home folder executable for that run (see below) |
| `--max-minutes N` | time budget, 1 to 240 (baseline 10, full 60); every job is capped and the plan has a hard stop after them. Every job is capped at one minute at least, so a budget below the jobs' floor is refused with exit 2 and a message naming the floor (baseline 2, full 3, one more with `--ajax`): the plan would otherwise spend the floor, not the minutes you asked for |

## Where the traffic goes

A loopback target must be one of the ports the run's sandbox publishes (`sandbox.py up` first); the container then shares the
forwarder's network (`container:qa-<run>-fwd`) and reaches the app as it is reached from the host. Any other host is reached
only through the run's egress proxy, for exactly the `host:port` pairs the guard allows for `active-scan` (ownership proven for
a staging host, an approval for production, which the human grants for one flow and the run names with `--flow F`; `nuclei_cmd.py` and
`dast_cmd.py replay` take the same option); the container's own network has no other route. A host that is an IP literal, or
that the guard does not allow, is refused with exit 4 before anything starts. The proxy and its two networks are removed when
the run ends, even when it fails. A run that the guard stops at its timeout (exit 124) also removes the run's ZAP container, by
the labels `deep-qa.run=<run>` and `deep-qa.tool=zap`, never by name or without a filter.

ZAP is a heavy scanner: it holds `runs/<run>/scanner.lock` for the whole run, on the sandbox route too, so a second heavy scanner of the run (Nuclei, Schemathesis, CATS, dalfox, another ZAP) exits 4 with `another scanner (zap, started 17:05) holds this run; wait or stop it`. The lock is per run, and a dry run takes none.

## Facts checked at the pin

| What | Value |
|---|---|
| Image | `ghcr.io/zaproxy/zaproxy@sha256:d0fa70b1d435b883ed66ab97f8b50a5406dc75e9fbaeef80a8884293c8f9437c`, the multi-arch index of 2.17.1 (`stable`, `2.17.1` and `zaproxy/zap-stable` on Docker Hub pointed at it on 2026-12-09). The image has no entrypoint; its user is `zap` (uid 1000), `HOME=/zap-home/` |
| Command | `zap.sh -Xmx3g -silent -notel -cmd -dir /zap-home/.ZAP -autorun /zap/work/plan.yaml`. `-notel` is a real option (a bogus one is refused, exit 1); `-silent` stops the update check and the call-home add-on. `-addonupdate`, `-addoninstall` and `-addoninstallall` are never passed |
| `-Xmx` | the image's `zap.sh` takes a quarter of the host's memory (from `/proc/meminfo`), not of the container's limit; a fixed `-Xmx3g` keeps the heap inside the 6 GB limit |
| `-dir` | the container user need not have a passwd entry (the caller's uid), so ZAP's home is the memory folder `/zap-home` explicitly |
| Add-ons present | automation 0.62.0, spider 0.20.0, spiderAjax 23.33.0, pscan 0.6.0, openapi 58.0.0, graphql 0.35.0, reports 0.46.0, network 0.33.0 (plus authhelper, callhome, client, oast and others the plans do not use); Firefox ESR is in the image |
| Reports | the two report jobs write `report.json` (`traditional-json-plus`) and `report.sarif.json` (`sarif-json`); ZAP appends `.json` to the `reportFile`, so the names must differ |
| Exit codes | with `-cmd -autorun`: 0 clean, 1 an error in the plan, 2 warnings. Plan health, not findings; the plan has no `exitStatus` job. The report's `afPlanErrors` and `afPlanWarns` say which |
| Role and spec | with `--role` and an OpenAPI file, a spec that declares `components.securitySchemes` of which none can carry `Authorization: <scheme> <token>` (an `apiKey` in a query, a cookie or another header; `http` `basic` while the role sends `Bearer`) is named before the scan: `zap: role R sends an Authorization <scheme> header, but the spec declares <schemes>: the scan may stop at the authentication layer`. The wrapper does not yet say after the scan that the target refused the role's token (ZAP keeps `stats.code.<code>` per site, but the site key and a threshold are not verified without a live run): when a role scan finds nothing, look at the response statuses in `report.json`, and check that the token is the kind of credential the API takes |
| Job tests | a job's `tests:` list (`type: stats`, `statistic`, `operator`, `value`, `onFail`; `AutomationStatisticTest` at `automation-v0.62.0`) compares the change of a statistic over the job with a value; `onFail: warn` makes a failed test a plan warning (exit 2, `afPlanWarns`, and in the log `Job <type> test of type stats failed: <name> [<count> <inverse operator> <value>]`, from `automation.tests.fail` in the add-on's `Messages.properties`). The plan puts one on the spider (`automation.spider.urls.added`), on the OpenAPI import (`openapi.urls.added`) and on the AJAX spider (`spiderAjax.urls.added`), each `>= 1`, named `deep-qa <job> added a url`; the GraphQL job has no statistic. When all of them failed, the wrapper warns that only the start URL was scanned. In-memory statistics are on by default (`stats.inmemory`); a log that says they were not initialised (`automation.tests.stats.nullInMemoryStats`) turns the warning off, as a count of 0 is then no count. The message formats come from the add-on source; no live run of them is recorded yet, so the fixtures `tests/fixtures/zap/log-no-pages*.txt` are written from that source |
| Authentication | ZAP reads `ZAP_AUTH_HEADER_VALUE` and `ZAP_AUTH_HEADER_SITE` (the header goes only to hosts whose name contains it) from the process environment, not from the plan: they are written to a mode-0600 file that `docker run --env-file` reads, removed after the run (also when the wrapper is stopped with SIGTERM or SIGHUP, which unwind it like a failure; only SIGKILL leaves the file in the temporary folder until the system removes it) ; the live suite proves it reaches the target: a server in the sandbox that logs only the presence, scheme and length of the header saw it on every request of a `--role` run and on none of a run without one |
| Duration keys | Every key checked in the add-on source at its tag (`zap-extensions`, paths under `addOns/`). `env.parameters.maxDuration` is in **seconds**: `automation/src/main/java/org/zaproxy/addon/automation/ExtensionAutomation.java` lines 589-608 at `automation-v0.62.0` schedule the plan's stop with `TimeUnit.SECONDS` (the plan, reports included, ends there, so it is set after the sum of the job caps). `spider` `maxDuration` is in **minutes**: `spider/.../automation/SpiderJob.java` lines 245-249 at `spider-v0.20.0` (`TimeUnit.MINUTES`). `spiderAjax` `maxDuration` is in minutes: `spiderAjax/.../automation/AjaxSpiderJob.java` lines 353-357 at `spiderAjax-v23.33.0`. `passiveScan-wait` `maxDuration` is in minutes: `pscan/.../automation/jobs/PassiveScanWaitJob.java` lines 80-82 at `pscan-v0.6.0`. `activeScan` `maxScanDurationInMins` is in minutes, with 5 seconds of leeway before the job stops the scan: `automation/.../jobs/ActiveScanJob.java` lines 261-268 at `automation-v0.62.0`; `maxRuleDurationInMins` is a field of the same parameters object, applied to the scanner options by name (`OPTIONS_METHOD_NAME`, line 55). A key ZAP does not know is a plan warning (exit 2), and every live plan exited 0 with no `afPlanWarns`, so none of the keys is ignored. The guard's `--timeout` stays the hard limit: it is the plan's stop plus 150 seconds, and the runner's is 30 seconds after that |
| Pace | the same number as the guard's bucket for the target, from `common.pace_for` (the scope's requests per second times 60: `rate_per_minute` 120 in `invocation.json` is the default 2 a second, 300 a drafted sandbox rate of 5, 600 the owner's ceiling of 10; `reqsPerSec` is that rate in whole seconds and the threads and the delay give the same per-minute figure). The active scan's `threadPerHost` (1 for a scope rate under 2 requests a second, else 2) and `delayInMs` (`threads * 60000 / requests a minute`, rounded up), plus the Network add-on's per-host cap, `network.ratelimit.rules.rule(0)` through `-config` (whole requests per second, at least 1), which also holds the spiders and the OpenAPI import (they have no delay setting). A scope rate under 1 request a second cannot be held by the cap, so `zap_cmd.py` refuses it (exit 4, ledger note with status `refused`): raise the target's rate in scope.yml or use Nuclei. The cap works in windows, so one clock second can hold up to twice the rate at a window edge, within the scope's burst; the average holds |
| AJAX spider | the spider unpacks a browser driver into ZAP's home folder and runs it from there. With the memory folder `noexec` that every container gets, it starts, finds 0 URLs and reports no error (live check, 2026-12-09); with `--ajax` the home folder is mounted `exec` (never `suid`), and the same page gives its links |
| Mount folder | `/zap/work`, not `/zap/wrk`: the guard reads the word `wrk` in a command line as the load tool of that name and refuses the run as mixed |

## What a report holds, and what is kept

`traditional-json-plus` is `{site: [{alerts: [{pluginid, alert, riskcode, confidence, cweid, instances: [{uri, method, param,
attack, evidence, otherinfo, request-header, request-body, response-header, response-body}]}]}], afPlanErrors, afPlanWarns,
insights, statistics}`: every request and response in full. `sarif-json` has the rule, the level, `webRequest` and `webResponse`.
`dast_import.py` reads the first when it can and the second otherwise, and keeps only: the oracle `zap-<plugin id>`, the severity
from `riskcode` (3 high, 2 medium, 1 low, 0 info), the CWE, the method, the route (numeric and UUID path segments become
`{id}`), the parameter, a masked request line, header names (never values), the response status, and a masked excerpt of the
response body (2000 characters). Cookies, the `Authorization` header and every other header value are not copied. The raw
folder keeps the full reports with the credential fields of the roles and the target secrets hidden by value when they are six characters or more (`secrets_scrub.scrub_tree`, `masking.MIN_SECRET_LEN`; a shorter value is not hidden; a role's identifier fields, `username`, `user`, `login`, `email` and `account`, stay visible unless they look like a credential, `masking.IDENTIFIER_FIELDS`); a header
secret the target never echoed is not a value the plugin knows, so treat the raw folder as sensitive.

A candidate is a candidate: the same alert seen once is not a finding. It becomes one after two reproductions
(`findings.is_confirmed`), by the confirmation step, which re-runs ZAP on the single URL with the single rule.
