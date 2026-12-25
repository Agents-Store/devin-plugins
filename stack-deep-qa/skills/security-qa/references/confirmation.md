# Confirming a dynamic candidate

A `DAST-` candidate is what one scan saw once. It becomes a finding only after two reproductions from its evidence (spec section
8.7: no exploit, no report; `findings.is_confirmed` asks for 2 reproductions of a dynamic oracle), and it needs the masked evidence
of the request and response that showed the issue. `dast_cmd.py replay` is one attempt at one reproduction; the verifier agent
calls it twice (at most three times) and passes the counts to `findings.py add`.

There is no sqlmap (owner, 2026-12-09). A SQL injection is confirmed like every other candidate: by the scanner that found it,
run again on the single URL with the single rule. Strix is not part of 1.0.0 (an owner's decision), so no confirmation goes through it.

## Run it

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/dast_cmd.py" --root "$ROOT" replay --run "$RUN" --candidate "$ID" --dry-run
python3 "${CLAUDE_SKILL_DIR}/scripts/dast_cmd.py" --root "$ROOT" replay --run "$RUN" --candidate "$ID"
python3 "${CLAUDE_SKILL_DIR}/scripts/dast_cmd.py" --root "$ROOT" replay --run "$RUN" --candidate "$ID" --role alice --max-minutes 10
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/findings.py" --root "$ROOT" add --run "$RUN" --candidate "$ID" --reproductions 2 --attempts 2 --confidence high --oracle-level 1 --reproduced-by dalfox-xss
```

`--dry-run` prints the guard command (a JSON list; the private file of a role shows as `<private>`) and starts nothing. A role whose variable is not set stops it with exit 2; on a leased machine the
variable lives in the machine's `secrets.env`, which only `remote.py exec --with-secrets` loads, and the message says so.
`--role` replaces the role the candidate was found with (its `invocation.role`); a replay of a candidate found with a role is
run with that role unless told otherwise. `--max-minutes` is the time budget, 1 to 30, default 5; the guard stops the container
after it (exit 124).

`--reproduced-by` is the `reproduced_by` of the result, and it is only needed when it is not the candidate's own oracle.

The command is not an argv for the verifier to run: it runs the replay itself, through the same route, cleanup and scrub as a
scan, because a printed command would skip the egress proxy's life cycle and the scrub after the run. It prints one JSON line:

| Key | Meaning |
|---|---|
| `completed` | the replay ran to its end (the ledger note is `ran`, for dalfox the report does not say `incomplete`, and for a ZAP active plan the active scan was not cut by its time cap: the answer says `why`). Only a completed attempt counts in `--attempts` |
| `reproduced` | the new output holds the same oracle on the same route and parameter, or, for dalfox confirming another scanner's candidate, a verified dalfox finding on that route and parameter. False when the attempt did not complete |
| `replayer`, `scanner` | the tool that ran, and the scanner that raised the candidate |
| `fallback` | why a reflected-XSS candidate was not replayed by dalfox (only when it was not) |
| `reproduced_by` | the oracle that fired again (`dalfox-xss` for a ZAP candidate that dalfox confirmed); pass it to `findings.py add --reproduced-by`, and the finding records it as the step `Reproduced by the oracle ...` |
| `candidates_file` | the new output read by `dast_import.py`, `runs/<run>/verify/<candidate>-<n>.json`, where `<n>` is the **attempt number** of that candidate (1 for its first completed replay, 2 for the next; it is not the number of the `dast/<tool>/<n>/` folder, which counts every run of the tool). An attempt that did not complete writes no file and takes no number. For ZAP the file also has `attempt`: `{"plan": "passive" or "active", "zap_exit", "plan_notes"}` |
| `plan` | ZAP only: `passive` (no active scan job) or `active` |
| `evidence_strength`, `note` | only for a ZAP replay of a **passive** rule that reproduced: `evidence_strength` is `weak` and `note` says `a passive rule reads one response: reproducing it shows the response again, not an impact; judge the finding from its evidence and rate it down if it is only a header`. An active replay never carries them |
| `attempt_dir`, `status`, `exit`, `results`, `seconds` | the folder `runs/<run>/dast/<tool>/<n>/` (its `invocation.json` says `"mode": "replay"` and names the candidate), and what the ledger note says |

Every attempt is a ledger note `{"scanner", "status", "exit", "results", "seconds", "replay": true, "candidate"}`, whatever its
result, so the report never shows a replay as a scan or a failed attempt as a pass. A completed attempt that did not reproduce is
a real non-reproduction; a failed, refused or timed-out one is not, and is never counted as one. dalfox exit 2 is an error and
never "clean". The evidence files of the candidate are never rewritten by a replay.

Exit codes: 0 the attempt ran (read `completed`), 2 usage, 4 the candidate cannot be replayed or the target has no route or the
guard does not allow it, 5 bad state or a file that could not be cleaned of a secret, 124/125/126/127 as the guard reports them.

## What runs

| The candidate's oracle | The replay |
|---|---|
| `zap-<plugin id>` | ZAP with a one-request plan: a context of the URL's path, a `requestor` job that sends the URL (with its query) and the passive scan of that response. For an **active** rule the plan adds an active scan whose policy has `defaultThreshold: Off` and only the candidate's plugin on (threshold and strength Medium, the defaults of a scan). For a **passive** rule (`zap_cmd.PASSIVE_RULES`, the passive rules of ZAP 2.17.1) the plan has no active scan job at all: a passive rule's id is unknown to the active policy (ZAP answers `Unrecognised active scan rule ID` and exits 2), so the candidate counts as reproduced when the passive scan of the replayed request raises the same rule again, and as not reproduced when it does not. The passive rules read the response in both plans, so an alert of another rule may appear in the output; only the candidate's rule counts. Exit 1, an error in the plan, is not a completed attempt |
| `nuclei-<template id>` | Nuclei `-id <template> -u <url>` on the pinned `/templates/dast` folder, with `-ni -duc -dast -pt http`. The template id is read from the candidate's own evidence (the oracle holds a normalised copy), and no severity filter is passed |
| a reflected-XSS oracle: `zap-40012`, `dalfox-xss`, a `nuclei-*xss*` template whose id does not say stored, persistent, DOM or blind | dalfox `scan <url> -p <param>:query`, when the request is a GET and the parameter is in the URL's query string and the scope allows 1 request a second or more. Otherwise the scanner that found it runs again (`fallback` says why); a dalfox candidate has no other scanner and is blocked (exit 4) |
| a persistent or DOM-based XSS: `zap-40014`, `zap-40026`, a stored, persistent, DOM or blind Nuclei template | the scanner that found it, with its one rule or template, as for a SQL injection. dalfox is not used: it sends its own payload and looks for it in the reply to that same request, which shows a reflection and not a stored or a DOM flow, so it would confirm the wrong claim (a payload that is not reflected at once would also count as a non-reproduction of a real stored XSS) |

A candidate whose request is not a GET is blocked with exit 4: the evidence keeps a request line, header names and an excerpt, never
a request body, so a POST cannot be sent again from it (a POST replay is not built yet; it is planned for after the release). A Nuclei candidate whose evidence names no template is blocked for the same
reason. A blocked candidate stays a candidate, and a POST one can still be confirmed by hand: the operator writes a Hurl request from the candidate's method and route (and a body of their own choosing), the
controller puts the file in the project, and `api_cmd.py hurl --file ... --role ROLE` runs it as the role ([Hurl](../../api-qa/references/hurl.md)); its result confirms or rejects the candidate, and the verifier
counts it as an attempt only when the run completed.

If `replay` or `findings.py add` says that two candidates carry one id, a copy of a candidates file lies in `candidates/`: the message names both files. Keep copies outside `candidates/`; now that a second
`candidates` run merges into its own file, a copy is no longer needed.

dalfox is class `exploit`: the guard also needs `capability_level: L2` in scope.yml and `exploit` in the target's classes. ZAP and
Nuclei replays are `active-scan`. The guard is asked about the candidate's URL without its query string (a query holds the payload
and no host), once, for its origin; a loopback address is reached only when it is one of the run's sandbox ports (the forwarder's
network, no proxy), any other host only through the run's egress proxy for the pairs the guard allows, and a replay never gets
`bridge`.

## A rule that fires on a constant answer

A scanner rule can fire on a route that answers the same thing whatever it is sent: a feature-gated route that always says 501, a 404 page, a fixed
error body. The injection rule of a DAST engine once reported a SQL injection on such a route. Before a second reproduction, request the route once with a
harmless value in the parameter (a plain word or number, no payload). If its status and body are the same as the injected request's (a 501, 404 or fixed
error), the rule matched the answer and not the input: record the candidate as rejected with that reason, and do not spend a second reproduction on it. A
passive replay that reproduced is weak evidence for the same reason: it shows the response again (the `evidence_strength` row above).

## Before and after the run: three refusals

- **Evidence first.** A candidate whose evidence file is missing, unreadable or not listed is refused before anything runs (exit 4):
  `findings.py add` stores a dynamic finding only with evidence (no exploit, no report), so a replay would spend attempts that
  could not be used.
- **One folder, reserved once.** The attempt's folder `runs/<run>/dast/<tool>/<n>/` is reserved after every check has passed
  (route, guard, image, templates), and the mounts, the plan, `invocation.json` and the result all name that one folder, whatever
  another replay of the run does at the same time. A check that fails leaves no folder behind, and neither does a replay that the run's scanner
  lock refuses (a second heavy scanner: exit 4): the folder is removed again before anything is written into it.
- **A broken ZAP attempt is not counted.** An attempt counts only when ZAP ended normally, that is with exit 0 and no warning or error in its plan.
  Exit 2 (warnings), exit 1 (an error), a plan warning beside exit 0, or the one warning `Unrecognised active scan rule ID for job activeScan : <this
  plugin>` (an id that is a passive rule this list lacks, or no rule at all, given an active plan) makes the attempt `failed`, with the reason in
  `error` and the notes in `plan_notes`: a job that did not run may not have looked at what it was asked to look at, and nothing shows the rule
  ran. It is never counted as a reproduction or as a non-reproduction. The answer carries `exit` (ZAP's) and `plan_notes` so the attempt can be read.

## What a replay sends, and what it does not verify

- **A replay sends the original payload again.** The candidate's URL is the alert's own request, so it carries the payload that
  raised the alert; ZAP then replaces the parameter with its own payloads, dalfox with its own, and Nuclei with its template's. On
  a target that stores what it is sent (a comment form reached by a GET, a log, a counter) the replay stores a payload again, and each
  attempt stores one more. Replay on a sandbox or a staging copy; the guard's class (`active-scan`, `exploit`) is what says that is
  allowed, and no replay is a read-only action.
- **TLS is not verified, by default.** dalfox does not verify the target's certificate unless told: its help and `config.md` give
  `--insecure=false` (config key `insecure`), and `src/target_parser/mod.rs` (366-373 at `v3.3.0`) builds its target client with
  `danger_accept_invalid_certs(insecure)`. The wrapper does **not** pass `--insecure=false`: a staging host with a private CA would
  fail every replay (dalfox exit 2, `failed`), and the traffic goes through the run's own proxy tunnel. Nuclei 3.11.1 has no flag
  for it (`nuclei -h` of the pinned image lists only client certificates, `-sni` and `-tlsi`); its client does not verify, and
  nothing in the plugin changes that. ZAP's own setting is the image's default. A replay therefore confirms that the target
  answers like the candidate says, not who it is: that is the proxy's allow-list and the scanner network's job. Turning
  verification on for dalfox is one flag to add to `dalfox_argv`, at the cost of the private-CA case.

## dalfox at the pin

dalfox 3.3.0 (MIT, Rust), image `ghcr.io/hahwul/dalfox@sha256:d96c50f558c4162eb03d37cec226b4edb5765680f01a3a086ada140485702100`,
the multi-arch index. `v3.3.0` and `latest` both pointed at that digest on 2026-12-09: it was read from the registry's manifest
endpoint (`HEAD https://ghcr.io/v2/hahwul/dalfox/manifests/v3.3.0`, header `Docker-Content-Digest`, with an anonymous pull token
from `https://ghcr.io/token?service=ghcr.io&scope=repository:hahwul/dalfox:pull`) and the image was pulled by that digest. Its
config has `User: app`, `Cmd: ./dalfox`, a working folder that holds the binary and no entrypoint, so the wrapper runs the binary by its
full path (`dast_cmd.DALFOX_BIN`) with `scan ...` and passes `--user`. Sources: the repository at tag `v3.3.0`, `docs/content/reference/cli.md`, `config.md`, `environment.md` and
`docs/content/guide/output.md`; and the runs on this machine.

| What | Value |
|---|---|
| Command | `dalfox scan URL -p NAME:query --no-color --skip-mining --skip-reflection-header --skip-reflection-cookie --skip-reflection-path --timeout 10 --scan-timeout S -r N --workers 2 -f json --include-request --include-response [--proxy http://qa-<run>-egress:3128] [--config /cfg/dalfox.json] -o /out/dalfox.json`. Every flag is in `dalfox scan --help` of the pinned image (checked by the live suite) |
| Never passed | `--remote-payloads`, `--remote-wordlists`, `-b`/`--blind`, `--blind-oob` (with `-secret` and `-wait`), `--custom-blind-xss-payload` (each contacts a third party), `--analyze-external-js`, `--follow-redirects` (a redirect is never followed to another host). The unit tests assert the absence on every route |
| One parameter | `-p q:query` names the parameter. Without the three `--skip-reflection-*` flags and `--skip-mining` dalfox also probed headers, cookies, the path and parameter names: 21 requests against the demo page instead of 8, one of them with an `Authorization` header holding dalfox's own marker. A replay confirms one parameter and sends nothing else |
| Proxy | `--proxy` is mandatory on the staging route: dalfox ignores `HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` for scan traffic (`environment.md`, "Not environment variables"). A staging run without it has no route at all, because the scanner's network is internal (live check: task 16) |
| Pace | `-r` is whole requests per second, shared by all workers; the wrapper passes the scope's rate rounded down (1.5 a second is `-r 1`), with 2 workers. Measured on the demo page: 7 requests in 3.0 s at `-r 2`, 7 in 6.0 s at `-r 1`. Below 1 request a second no flag holds the pace: one worker with `--delay 2000` still sent 7 requests in 6 s (`--delay` spaces one worker's payload requests only). Such a scope replays an XSS candidate with the scanner that found it |
| Role | the token (after the scheme word of the role's login recipe, `Bearer` without one) travels in a private JSON config (mode 0600, mounted read-only at `/cfg/dalfox.json`, removed when the run ends): `{"scan": {"headers": ["Authorization: Bearer ..."]}}`, read through `--config`. dalfox has no environment variable or flag that keeps a header off the command line. Live: 18 of 18 requests carried the Bearer header with a role, none without |
| Report | `-f json -o`: `{"findings": [...], "meta": {...}}`. A finding has `type` (`V` verified, `A` AST flow, `R` reflected, `I` informational), `method`, `param`, `data` (the proof-of-concept URL), `payload`, `evidence`, `cwe`, `severity`, `inject_type`, `location`, and with `--include-request` and `--include-response` the raw `request` and `response`. `meta` has `incomplete`, `failed_requests`, `findings_count`, `total_requests`. The importer keeps `V` only: no exploit, no report |
| Exit codes | 0 completed, no finding; 1 completed with a finding of any type (seen live for a verified one); 2 an error, or a run with no finding that could not finish cleanly (all targets skipped, a crashed worker, 10 % or more of the requests lost, a lost session). Exit 2 is `failed`, never clean; an exit 0 whose report says `incomplete` and holds no verified finding is not a completed attempt either |
| Outbound calls | none but the target. Read at `v3.3.0`: no update check, version ping or analytics (`src/main.rs` starts the scan and builds no client; the HTTP clients are built in three places only: `src/target_parser/mod.rs:366` for the target (`.no_proxy()` at 370: scan traffic ignores `HTTP_PROXY`), `src/payload/remote.rs:300` for remote payloads and wordlists, `src/oob/interactsh/mod.rs:133` for blind-XSS callbacks). The one fixed outside host is the author's asset host, listed in `src/payload/remote.rs:166-184`, reached only with `--remote-payloads` or `--remote-wordlists` (`src/cmd/scan/startup.rs:378`); interactsh only with `--blind-oob`. The wrapper passes none of these, writes a config with no key but `headers`, and the container has no route to anything but the target (the forwarder's namespace or the internal egress network), so nothing needs switching off |
| Home | `/dalfox-home`, a memory folder: dalfox writes a default config there on its first run |
| Output | the raw report holds the request that was sent, header values included, until the wrapper hides the role and target secret values (six characters or more, `masking.MIN_SECRET_LEN`) by value in the whole attempt folder |
| Not confirmed | stored XSS (`--sxss`), blind XSS (needs a callback) and DOM-only flows that dalfox reports as `A`: dalfox never confirms them here (a persistent or DOM candidate goes to ZAP, see above) |

## Why it is built this way

- **Two reproductions, from the evidence.** The replay aims only at the candidate's own URL and parameter; the new output is read
  by the same importer as a scan, and the candidate is compared by route and parameter, never by what the output says about
  itself. A rule that fires on another route or another parameter does not reproduce this one.
- **The scanner that found it, for SQL injection.** A second ZAP or Nuclei run on the single URL with the single rule is a
  reproduction by the same oracle; it is weaker than an independent tool, and the finding says which tool produced both
  (`invocation`). That was the owner's call when sqlmap was dropped.
- **A replay is a scan of one request.** It has the same guard, route, pace, cleanup and scrub as a scan, so a replay that goes
  wrong leaves nothing behind that a scan would not.
