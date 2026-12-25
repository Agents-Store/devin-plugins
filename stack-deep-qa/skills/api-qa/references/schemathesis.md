# Schemathesis

Schemathesis 4.34.4 (tag `v4.34.4` of `schemathesis/schemathesis`, pinned in `tools.lock.json`) runs from its container
image, behind the guard at class `active-scan`, against a port of the run's sandbox or a staging host. Source paths below are
relative to the repository root at that tag.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/api_cmd.py" --root "$ROOT" schemathesis --run "$RUN" --service "$SERVICE" --port 3000 --spec-path /openapi.json --role alice --operation "GET /orders/{orderId}" --seed 7
```

`--port` is the service's container port as `sandbox.py ports` lists it; the container joins the run's forwarder and
reaches the app on the same loopback URL as the host. `--spec FILE` and `--spec-path PATH` are exclusive.

`--target URL` replaces `--service` and `--port` (the two forms are exclusive, one is required). A loopback origin that is one of the
sandbox's published ports takes the route above. Any other host goes through `scanrun.choose_route`: the guard must allow it for
`active-scan` (an ownership proof, the scope's classes, a confirmed scope; for production also an approval), the run starts its Squid
egress proxy for exactly that `host:port`, and the container joins `qa-<run>_egress_in` with `--proxy http://qa-<run>-egress:3128`. The
schema fetched by `--spec-path` goes through the same proxy. The proxy and its two networks are removed when the run ends, after the
tool's container. `--dry-run` shows the command and starts nothing.

Schemathesis (and CATS) is a heavy scanner: it holds `runs/<run>/scanner.lock` for the whole run, on the sandbox route too, so a second heavy scanner of the run exits 4 with `another scanner (zap, started 17:05) holds this run; wait or stop it` (exit 4 and no container). Hurl and the role matrix are light and never take it; a scanner and a role run on one key share that key's rate limit. A dry run takes no lock.

`--spec` names a file inside the project (a file elsewhere is refused with exit 2: copy it into the project first, for example under `.deep-qa/`): it is mounted read-only and
`invocation.json` records its path relative to the project, which a later `--spec` resolves to the same file. `--spec-path` is where the app serves
its schema (`/openapi.json`) and is recorded as `spec_path`, never beside `spec`.

## Every flag `api_cmd.py` passes

| Flag | Meaning | Source |
|---|---|---|
| `--config-file PATH` (before `run`) | a `schemathesis.toml` written in the run folder, only when `--peers` is given | `cli/commands/__init__.py` |
| `run LOCATION` | the mounted spec, or the base URL plus `--spec-path` | `cli/commands/run/__init__.py` |
| `-u/--url` | the sandbox's loopback base URL, or the `--target` origin | `cli/options.py` BASE_URL |
| `--proxy URL` | only for a staging host: `http://qa-<run>-egress:3128`. "Set the proxy for all network requests"; the schema fetch (`schema_request_kwargs`, `proxies`) and every test request take it, so no request leaves outside the proxy | `cli/options.py` `PROXY`; `config/_projects.py` `schema_request_kwargs`, `proxy_for` (read at the tag `v4.34.4`) |
| `--report json,ndjson,junit` and `--report-dir /out` | the report files; the NDJSON is the one `api_results.py` reads | `cli/options.py`; `config/_report.py` (`ReportFormat`, files are `<format>-<timestamp>.<ext>`) |
| `--rate-limit N/m` | `N` is the scope target's requests per second times 60; the slowest covering target wins, the default rate when none covers it (`common.pace_for`: 2 a second is `120/m`, a drafted sandbox rate of 5 is `300/m`, the owner's ceiling of 10 is `600/m`; the same number as the guard's bucket for the target) | `cli/options.py`; `core/rate_limit.py` |
| `--auth-wfc FILE`, `--auth-wfc-user NAME` | the role's token as an `Authorization` header (the scheme word of the login recipe, Bearer by default) in a private mode-0600 JSON file mounted at `/cfg/auth.json`; the user is `--role` | `cli/options.py`; `docs/guides/auth.md` |
| `[auth.wfc] path, peers` in `schemathesis.toml` | the peers of the BOLA check; at least two; only a TOML file can set it | `config/_auth.py`; `docs/guides/object-level-authorization.md` |
| `--phases` | any of `examples`, `coverage`, `fuzzing`, `stateful`. `stateful` follows OpenAPI **links**; a drafted skeleton (`x-deep-qa-draft`) has none, so `--phases` with `stateful` on a skeleton is exit 2 before anything starts: drop `stateful`, or give a spec that declares links | `cli/commands/run/__init__.py` |
| `--checks` | check names, such as `object_level_authorization` | `cli/options.py`; `docs/reference/checks.md` |
| `--max-examples`, `--seed` | the size of the run and the seed a replay repeats | `cli/options.py` |
| `--include-name 'METHOD /path'` | one operation by its path template (the `--operation` option; repeats are de-duplicated, as duplicates are a usage error) | `cli/commands/run/filters.py` (a hidden option, absent from `--help`; accepted by 4.34.4 on a live run) |
| `--exclude-name 'METHOD /path'` | one operation left out (the `--exclude-operation` option, repeatable; a bad value is exit 2, and naming the same operation in `--operation` is exit 2 too). `invocation.json` records it in `excluded` and the printed line says `excluded` | `cli/commands/run/filters.py` (`_with_filter(by="name", mode="exclude")`, a hidden option, at the tag `v4.34.4`) |
| `--exclude-path-regex REGEX` | with `--role` or `--peers`, `(?i)/(log-?out\|sign-?out\|log_out\|sign_out)(/\|$)` by default: a run that holds a session must not log it out half way (every later request would answer 401 and the run would prove little). Standard error says once that the default applied and the line says `excluded: ["default: logout"]`. `--keep-session-routes` turns it off, for a test of the logout route itself | same file (`by="path"`, `modifier="regex"`; the regex is searched in the path) |
| `--workdir /out` (docker) | a writable working folder under `--read-only`, because TraceCov writes `schema-coverage.html` into the cwd | `Dockerfile`; `docs/guides/coverage.md` |

## Rulings

- `--include-name` exists at 4.34.4, so no `--include-method` plus `--include-path` fallback is needed. It matches the
  spec's own path template, and `app_model.norm_path` keeps a named placeholder such as `{orderId}` as written, so a
  candidate's `route` goes back into `--operation` unchanged.
- The rate-limit flag exists; there is no `--workers` fallback.
- A role needs no extra mechanism: `--auth-wfc` and `--auth-wfc-user` exist.
- There is no telemetry or update-check option at 4.34.4 (searched in `src`); `DO_NOT_TRACK=1` is set anyway.
- The default report sanitization replaces credential headers with `[Filtered]`; the reader masks every text on top of that.

## What the reader takes from the NDJSON report

`api_results.py candidates --tool schemathesis` reads every `*.ndjson` file of the folder, line by line (64 MiB per file,
1 MiB per line, nesting at most 64, strict UTF-8). A line that fails is skipped and counted. It does not depend on event
names, which changed in 4.34.0. A check is any object with a `name` in the table below and a `status` of `failure` or
`failed`. The real `ScenarioFinished` event (`reporting/ndjson.py`, `engine/recorder.py`) keeps the context beside it:

```json
{"ScenarioFinished": {"label": "GET /orders/{id}", "status": "failure", "recorder": {
  "label": "GET /orders/{id}",
  "cases": {"c1a2b3": {"value": {"method": "GET", "path": "/orders/{id}", "id": "c1a2b3"}}},
  "checks": {"c1a2b3": [{"name": "not_a_server_error", "status": "failure",
                         "failure_info": {"failure": {"operation": "GET /orders/{id}", "case_id": "c1a2b3"}}}]},
  "interactions": {"c1a2b3": {"request": {"method": "GET", "uri": "http://shop.example.test/orders/7"},
                              "response": {"status_code": 500}}}}}}
```

- The route is the method and the normalised path template of the check's label, else the failure's `operation`, else the
  case's method and path, else the scenario's label.
- The status code is `interactions[<failing case id>].response.status_code`; the failing case of a BOLA failure is the
  peer's probe, the one in `failure.case_id`.
- The seed is the `seed` of the `Initialize` line and of no other event, kept for every candidate that follows: a later event or
  a nested object that carries a `seed` of its own does not replace it. A candidate with a seed can be replayed with the same
  `--seed`.
- A `bola` candidate carries `actor`, the `auth_identity` of the failing case (the peer that was served), when the failure names
  that case in `failure.case_id`. Without it the candidate has no actor.
- A flat object that carries its own `label`, `message`, `request` and `response` reads too.
- Response and request bodies are `{"$base64": ...}`; only a masked prefix of the response goes into the evidence file.

| Check | Oracle | Kind | CWE | Severity |
|---|---|---|---|---|
| `not_a_server_error` | `http-5xx` | bug | | high |
| `object_level_authorization` | `bola` | security | CWE-639 | high |
| `ignored_auth` | `ignored-auth` | security | CWE-287 | high |
| `use_after_free` | `use-after-free` | bug | | medium |
| `negative_data_rejection` | `negative-data-accepted` | bug | | medium |
| `status_code_conformance` | `status-code` | bug | | low |
| `response_schema_conformance` | `schema-violation` | bug | | low |

The signature is `oracle|route|status class` (`5xx`, `2xx`, or `none`), so a route that fails with 500 for a hundred inputs is
one candidate. For `http-5xx` the route is the **failing request's**, not the operation's: a run that tests `GET /notes/{id}` also
sends other methods to the path (TRACE, OPTIONS), and when one of them gets the 5xx the candidate is `TRACE /notes/{id}`, with
that method in `location.method`, in `actual` and in the operation the run was testing in `operation`. A Hurl
replay of it sends that method (`TRACE` is in the gate's methods as a `mutate` request); a `schemathesis` replay still names the
operation (`--operation`), because `--include-name` matches the operation's own name.

**An undocumented method is one candidate for all its paths.** When the failing request is a method the operation does not document
and a router answers 5xx to it on every path, the signature is `http-5xx|<METHOD> *|<class>`: one candidate per method and status
class, with the first path as its route, `grouped_paths` (how many paths answered the same way, at most the candidate limit) and a closing
`; same answer for N other paths` in `actual`. It is `low` when every answer was 501 (the server says it does not implement the method)
and `high` otherwise. Candidate ids of these runs differ from those of a run before this grouping.

**Folding is stated.** A run with a hundred failures reads as fifteen candidates because failures that share a key are one. Every
`candidates` result (the printed line and `candidates/api-<tool>.json`) carries `folding`: `{"failures": N, "candidates": M, "folded": N - M, "key": "..."}`, where `key` names what merges them (Schemathesis: oracle, route and status class, and for an undocumented method on many paths the method, the status class and, when the case was sent as a peer other than the run's role, that peer's identity; CATS: fuzzer, route and status class; Hurl: project file and the line of the assert). Report both numbers, never only the smaller one. The JSON and JUnit reports are not read: the NDJSON holds the same checks, and XML is never parsed.

## The Host header, and a run that takes long

`--service` and `--target` both send the **loopback origin** the container reaches (`http://127.0.0.1:<port>` for the sandbox) as the request's Host. An app that redirects to a canonical host, or that keeps a Host allow-list, therefore answers a redirect or a refusal to every request, and a run of that app proves little. Give `--target` an origin the app accepts (a staging host the scope names), or test a route that does not look at the host, and say in the report which one was done.

Schemathesis 4.34.4 has no progress option and its output is read when it ends, so a run of minutes would print nothing. The wrapper therefore writes `schemathesis still running, N s` to standard error every 60 seconds (`cats` and `hurl` too, with their own name). It is a sign of life, not a progress figure.

## The answer tally and `coverage`

A target that rate-limits one key answers many requests 429, and a check that "passed" on a 429 never reached the code under
test: the run looks green and proves little. So the reader also counts every answer the NDJSON recorded (each `interactions` entry
that holds a response), and `candidates --tool schemathesis` puts the tally in its result, in `candidates/api-schemathesis.json` and
in the line it prints:

```json
{"answers": {"total": 25, "by_class": {"2xx": 11, "4xx": 12, "5xx": 2}, "rate_limited": 8, "rate_limited_share": 0.32,
             "peers": {"sent": 4, "served": 0, "rate_limited": 2}},
 "coverage": "reduced"}
```

- `coverage` is `reduced` when 10 % or more of the answers were 429, and also when the run recorded no answer at all (then
  `rate_limited_share` is `null`: nothing says its passes were real; that holds for an NDJSON file that was read and holds no answer). Otherwise it is `full`.
  A `reduced` result writes a warning to
  standard error. A run that left **no NDJSON file at all** prints no `answers`, no `coverage` and, for a seeded run, no `verdict`: it is not a result. When it also
  exited outside 0 and 1 (an engine error, a crash, a bad spec) the command warns with the first failing line of the log and exits 4, as `cats` does;
  Schemathesis's own exit 1 ("a check failed") with no NDJSON stays 0, so read `exit` and the missing `coverage` together. Read `coverage` before calling a check green: on a `reduced` run, run again with a lower rate (`--rate-limit` is the
  scope target's `rate`) or with a second key, and say in the report that the first run was reduced.
- `api_cmd.py schemathesis` prints the same `answers` and `coverage` when it ends, read from the NDJSON of its own folder, so the
  share is in the result and not only in `run.log`.
- `peers` counts the cross-role requests of the `object_level_authorization` check that the run really sent: cases whose
  `auth_identity` differs from their parent's, whose parent lists that check, and that have a recorded answer. `served` is the 2xx
  ones, `rate_limited` the 429 ones. When the NDJSON carries no such case (a run without `--peers`, or a Schemathesis version that
  does not record the peer requests of passing cases) the field is `null` and `peers_note` says "not recorded": the NDJSON carried no peer
  identity. That is not "no cross-role request was sent": the check may have run and cannot be counted, which is not the same as 0.
- **A replay under rate limiting is not a "not reproduced".** A seeded `schemathesis` run (every `argv` replay of a candidate carries
  `--seed`) also prints `verdict`, `counts_as_attempt` and `failure_recorded`. With 25 % or more of its answers 429 the verdict is
  `inconclusive: rate limited` and `counts_as_attempt` is `false`: a replay that did not fail again may only have been refused. Run it
  again alone, with a lower rate or later. `failure_recorded` says whether a check failed in that run anyway (still evidence, but the
  attempt is not counted either way). A run that recorded no answer at all (`rate_limited_share` is `null`: connection refused, or cut
  before any response) is `inconclusive: no answer recorded` and no attempt either: it tested nothing. Below 25 % the verdict is `reproduced` or `not reproduced` and the attempt counts.
- **Checks nobody reads.** A failed check that has no oracle in the table (`content_type_conformance`, say) used to vanish. It is
  now counted by name in `unmapped_checks` (`{"content_type_conformance": 1}`), added to `skipped`, and never becomes a candidate:
  say in the report that the run reported a failure the reader cannot judge. `unmapped_checks` counts **occurrences** (a check that
  failed on ten cases is 10); `declared_5xx` below counts **distinct** route and status pairs (ten failures of one declared 501 are 1).
  The two numbers are not comparable, and the report names which is which.
- **Declared 5xx.** A `not_a_server_error` failure whose status the run's OpenAPI document lists for that operation (`501`, or
  `5XX`; `default` declares nothing) is the contract, not a bug: it is no candidate and is counted in `declared_5xx` (distinct
  route and status pairs). The reader takes the document from `openapi.json` in the tool folder. `api_cmd.py schemathesis` copies a
  JSON `--spec` there (at most 16 MiB, the reader's own cap; a copy that was already in the folder is replaced, never kept). A `.yaml` or `.yml` spec is read through the plugin's hardened yq reader (`app_model.yaml_to_json`, the same one the role matrix uses) and written as JSON; if yq or its image is missing or the document cannot be read, nothing is written and standard error says "the YAML spec could not be read (...): declared 5xx answers are not excused for this run". A spec over the cap and a `--spec-path` served by the target are not copied (and leave no old copy), and then
  `openapi_document` says `not recorded` (`read` and `unreadable` are the other values) and nothing is declared. An undeclared 5xx
  is a high candidate as before.
- **A drafted skeleton.** A `--spec` that carries `x-deep-qa-draft: true` (a skeleton `app_model.py export-openapi` wrote from the app model: paths and methods, `default` responses only) is recorded as `"spec_kind": "drafted"` in `invocation.json`,
  and the run's printed line, `candidates` and `replay` say `"spec": "drafted"`, and every candidate's evidence file says "responses are not checked: no schemas". The draft is the run's `openapi.json`, so `declared_5xx` is 0 and every 5xx is a high
  candidate. Schemathesis has no schema to check a response against, so it can find crashes only; say so in the report.
- Only Schemathesis has the tally; the CATS and Hurl results carry none.
- The thresholds (10 % here, 25 % for a replay) are first guesses; Task 16 calibrates them.

## Fixture

`tests/fixtures/schemathesis/events.ndjson` is the shape above, trimmed to what the tests need and written the way the
serializer writes it (sources: `reporting/ndjson.py`, `engine/recorder.py`, `core/failures.py` at the tag). Two choices differ
from a real run: ids are short placeholders, and request headers are unsanitized (`Bearer x`) so that the masking tests have a
credential to find. `tests/fixtures/schemathesis/events-rate-limited.ndjson` is a demo notes API run in which a third of the
answers are 429, with peer requests; it has the kinds of failure the tally and the reader tests need (sections below).

## Replays

A run with `--target` records `target` (and `service` and `port` as null) in `invocation.json`; its replay passes `--target` with the
same value, so the same route is chosen again. A run of `--service` and `--port` replays with those.

A replay of a Schemathesis candidate passes `--operation 'METHOD /path'`, `--seed` and `--checks` with the candidate's own check
(`not_a_server_error`, `ignored_auth`, `object_level_authorization`, ...), plus `--peers` for `bola`. POST, PUT and PATCH candidates of
`http-5xx`, `ignored-auth` and `bola` use this command instead of a body-less Hurl file, and so does a `bola` candidate with no
`actor`. A `bola` candidate that has an `actor` replays as a Hurl file run only as that role (`"roles": [actor]`): never as the
object's owner, who is always served and would make every replay "reproduce".
