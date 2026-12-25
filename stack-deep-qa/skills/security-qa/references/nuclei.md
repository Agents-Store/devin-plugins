# Nuclei

Nuclei 3.11.1 (MIT), the pinned image `projectdiscovery/nuclei`, run in `-dast` mode by `nuclei_cmd.py` on the pinned
`nuclei-templates` 10.5.4 (MIT). DAST mode takes requests that already have parameters (a URL with a query string, an operation
of an OpenAPI spec), puts each template's payloads into each parameter, and reports a result when the response shows the
issue. It does not crawl: the list of requests is its input. It is always class `active-scan` for the guard.

## Run it

```bash
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/provision.py" install --tool nuclei --yes
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/provision.py" install --tool nuclei-templates --yes
python3 "${CLAUDE_SKILL_DIR}/scripts/nuclei_cmd.py" --root "$ROOT" nuclei --run "$RUN" --target "http://shop.example.test/" --urls urls.txt --dry-run
python3 "${CLAUDE_SKILL_DIR}/scripts/nuclei_cmd.py" --root "$ROOT" nuclei --run "$RUN" --target "http://shop.example.test/" --openapi openapi.json --role alice --max-minutes 30
python3 "${CLAUDE_SKILL_DIR}/scripts/dast_import.py" --root "$ROOT" candidates --run "$RUN" --tool nuclei --dir ".deep-qa/runs/$RUN/dast/nuclei/1"
```

Install needs the human's yes (an image by digest, and a 10 MB archive that is checked against its sha256 and unpacked once).
`--dry-run` prints the guard command and creates nothing. Each run writes `runs/<run>/dast/nuclei/<n>/` (the input Nuclei read,
`invocation.json`, `nuclei.jsonl`, `run.log`), one ledger note `{"scanner": "nuclei", "status", "exit", "results", "seconds"}`,
and prints the same as JSON plus `input`, `urls`, `dropped` and `other_origins`, and the last counts of the run: `templates`, `requests`
(sent) and `errors` (see "What the run says about itself"). `candidates` turns the file into `DAST-`
candidates (`candidates/dast-nuclei.json`) with evidence under `evidence/dast/nuclei/`.

| Option | Meaning |
|---|---|
| `--target URL` | the one origin to scan; the guard is asked about exactly this URL |
| `--openapi FILE` | an OpenAPI 3 or Swagger 2 file inside the project (JSON, or YAML, which the pinned yq reads). Nuclei is given a copy that it can send: its servers are the target and nothing else (the servers of the file, of its paths and of its operations are removed), every parameter has a placeholder value (a required parameter with none ends the run), and `security` is removed (see below). The project's own file is not changed |
| `--urls FILE` | URLs inside the project, one per line, with their query strings (an app model's pages and requests). Only URLs on the target's own origin are scanned; the others are dropped, counted, and their origins printed so that another run can take them as its `--target` |
| `--role ROLE` | the role's token goes to Nuclei in a private secrets file, as `Authorization: Bearer ...` (or the scheme word of the role's login recipe), for the target's host and port only |
| `--max-minutes N` | time budget, 1 to 240 (default 20); the guard stops the container after it (exit 124, a `failed` note with 0 results; what Nuclei wrote before that stays in `nuclei.jsonl` and `candidates` can still read it). The printed JSON of a timeout has `partial_results`: the number of lines in `nuclei.jsonl` then (0 is said as 0), so a timed-out run is never mistaken for an empty one |

A `#fragment` in the list is cut off and counted in `fragments` (an app's `/#/basket` is one request, `/`); a line that is not a plain
http(s) URL (user-info, a space or a double quote) is a usage error that names the line.

Exactly one of `--openapi` and `--urls` is required. A project with no spec feeds the list from its app model; HAR is not an input
at 3.11.1 (see the table below).


## What the run says about itself

The wrapper reads the log of the run (`-stats` lines, `Templates loaded for current scan`) and prints three numbers next to the result count, and one
line on standard error (`nuclei: 55 templates, 331 requests, 2 errors, 5 results`):

| Key | Meaning |
|---|---|
| `templates` | the templates loaded, from the last statistics line, else from `Templates loaded for current scan: N`; null when the log has neither |
| `requests` | the requests Nuclei had sent at its last statistics line (not the total it planned); null without a statistics line, which is not 0 |
| `errors` | the request errors at its last statistics line; null without one |
| `requests_planned`, `percent` | `total` and `percent` of the last statistics line when it is a JSON object (the shape the engine prints); null otherwise. With `percent` below 100 and a run that did not finish (a non-zero exit such as the 124 of the time limit, or an exit 0 whose log has no `Scan completed in` line), standard error says `nuclei stopped at N percent of its requests: results cover only part of the plan`; a run that exits 0 and prints `Scan completed in` says nothing of the kind, because the last statistics line before a normal finish is often below 100 |
| `with_query` | `--urls` only: the kept URLs that carry a query string. At 0, or below a tenth of the list, standard error says that the run tests little: Nuclei fuzzes parameters. A `[` or `]` after the host (`ids[]=1`) is percent-encoded before the scope check, which never decodes the host |
| `partial_results` | only for a timeout (exit 124): the lines `nuclei.jsonl` held when the budget ended, 0 included. They are real results Nuclei had found, and `candidates` reads them; the scan did not finish |

A run with `requests` far below what the input needs, or many `errors`, did not test what it was given: read them before calling a clean result a pass.
## Where the traffic goes

A loopback target must be one of the ports the run's sandbox publishes (`sandbox.py up` first); the container then shares the
forwarder's network (`container:qa-<run>-fwd`) and reaches the app as it is reached from the host, with no proxy. Any other host
is reached only through the run's egress proxy, for exactly the `host:port` pairs the guard allows for `active-scan`: the
container joins `qa-<run>_egress_in` and Nuclei's `-proxy` is `http://qa-<run>-egress:3128`. The proxy and its networks are removed
when the run ends, even when it fails; a guard timeout also removes the run's Nuclei container, by the labels `deep-qa.run=<run>`
and `deep-qa.tool=nuclei`, before the proxy. A host that is an IP literal, or that the guard does not allow, is refused with
exit 4 before anything starts.

Nuclei is a heavy scanner: it holds `runs/<run>/scanner.lock` for the whole run, on the sandbox route too, so a second heavy scanner of the run exits 4 with `another scanner (nuclei, started 17:05) holds this run; wait or stop it` (the name and the time are the holder's). The lock is per run, and a dry run takes none.

The other protocols of Nuclei (DNS, TCP, SSL, WHOIS, code, JavaScript) do not use an HTTP proxy, so `-pt http` runs HTTP templates
only; `-ni` removes the interactsh callback server, so no out-of-band request is sent.

## Facts checked at the pin

Sources are the Nuclei repository at tag `v3.11.1` (`cmd/nuclei/main.go` unless another file is named; line numbers are that
tag's), the page `authenticated-scans` of the Nuclei documentation, and the runs on this
machine (2026-12-09).

| What | Value |
|---|---|
| Image | `projectdiscovery/nuclei@sha256:582d5546902e67052097cb2d07296c642d50a1afc5e44623cb038845df9a32eb`, the multi-arch index (amd64 `9fd70528...`, arm64 `f1c96471...`). `v3.11.1` and `latest` both pointed at it on 2026-12-09: an anonymous token from the registry's auth service, then `HEAD /v2/projectdiscovery/nuclei/manifests/<tag>` with the OCI index and Docker manifest-list `Accept` types, and the `Docker-Content-Digest` header read. The image's entrypoint is `nuclei`, it has no `USER`, and it is Alpine with Chromium and `bind-tools` (Chromium is never started: no `-headless`) |
| Templates | the tag archive of `v10.5.4` (tag commit `e7a2f7f0267cc447568b0463bf398a85685e6793`), `https://github.com/projectdiscovery/nuclei-templates/archive/refs/tags/v10.5.4.tar.gz`. Its sha256 `403b5f3f...` equals the one in the release's own `nuclei-templates-10.5.4_checksums.txt`, re-read on 2026-12-09. It holds 15966 members, all files and folders, and unpacks to 87 MB; the lock raises the member cap for this one entry (`max_members`). `dast/` holds 251 files. GitHub does not promise that an archive's bytes stay the same: the checksum is the pin, and a mismatch stops the install |
| `-validate` | the flags of a run with `-validate` added and no input or output flags, in the pinned image with no network: "All templates validated successfully", exit 0; 249 templates are listed with `-tl`. 55 signed templates ran against the Juice Shop list (`-s low,medium,high,critical`) |
| Offline | `-duc` / `-disable-update-check` (line 492). With it the update block of `internal/runner/runner.go` (lines 130-170) does not run, so nothing is fetched or installed. `-t /templates/dast` names the folder (line 292). Never passed: `-pd`, `-cup`, `-auth` (cloud upload), `-turl`, `-wurl` (remote templates), `-ai`, `-prompt` (AI service), `-headless`, `-code`, `-ud` |
| Interactsh | `-ni` / `-no-interactsh` (line 393) |
| DAST | `-dast` (line 400); the loader then keeps DAST templates only |
| Protocols | `-pt http` / `-type http` (line 323) |
| Inputs | `-l FILE` (line 272) and `-im` / `-input-mode` (line 281), `list, burp, jsonl, yaml, openapi, swagger` (`pkg/input/provider`). HAR and Postman are not inputs at 3.11.1. The OpenAPI parser sends each request to a server of the spec's own `servers` and fails when there is none (`pkg/input/formats/openapi/generator.go` lines 36-37 and 77-92); the Swagger parser converts the document with kin-openapi and then does the same (`swagger/swagger.go`) |
| No probing | `-nh` / `-no-httpx` (line 452): no probing request that the guard did not see (every input is a full URL anyway) |
| Rate | `-rl N` is N requests per `-rld` (default one second; lines 422-425). `runner.go` lines 406-418: `-rlm` (deprecated) overrides both, a zero duration becomes a second, `GetRateLimiter(rate, duration)` builds the limiter. The limiter is `projectdiscovery/ratelimit` v0.0.88 (`go.mod`): "allows a burst of request during the defined duration", a window that is refilled every `duration` tick. So a whole number of requests a second is `-rl N`, and a slower pace is one request per window, `-rl 1 -rld <ms>ms`, which is never faster than the scope. Measured below |
| Concurrency | `-c 5 -bulk-size 5 -pc 5 -timeout 10 -retries 1` (lines 426-437). The long spelling of bulk size is deliberate: the guard's ledger hides the word after `-b` (curl's cookie flag), so `-bs 5` was written as `-b*** 5` |
| Severity | `-s low,medium,high,critical` (line 321) |
| Statistics | `-stats -si 20` (`STATISTICS` of `nuclei -h`): one line on stderr every 20 seconds, a JSON object (`{"errors":"2","percent":"97","requests":"331","templates":"55","total":"340",...}`) or a text line, `[0:00:40] \| Templates: 55 \| Hosts: 4 \| RPS: 8 \| Matched: 3 \| Errors: 2 \| Requests: 331/340 (97%)`, which lands in `run.log`. No JSON mode (`-sj`) and no metrics port (`-mp`) are used. UNVERIFIED live at the pin: the line shape is read from the source of the dev branch and may differ at 3.11.1; a log with no such line gives `requests` and `errors` as null |
| Output | `-jsonl` (line 334) with `-o FILE`; raw request and response stay in it (`-omit-raw` is not passed) |
| Exit code | 0 when the scan finished, with or without results; a fatal error exits 1 (`options.Logger.Fatal`). Seen: 0 on all runs, 124 (the guard) when the budget ended a run |
| Home | Nuclei writes its config and cache under `$HOME/.config/nuclei` and `$HOME/.cache/nuclei`: the lock gives it `home: /nuclei-home`, a memory folder owned by the container user (the publication gate refuses a path in a user's home folder). `-version` prints `Nuclei Config Directory: /nuclei-home/.config/nuclei` |
| Secrets file | `-sf` / `-secret-file` (line 520). Format of `pkg/authprovider/authx/file.go`: top-level `static:` list of secrets with `type` (`bearertoken` sets `Authorization: Bearer <token>`, `bearer_auth.go` lines 24-30), `domains` or `domains-regex`, and `token`; `Validate` refuses a missing `domains` or an empty token. A domain matches the request's `host[:port]` by case-insensitive equality after `:80` and `:443` are cut from the entry and from the address (`pkg/authprovider/file.go`, `init` and `LookupAddr`, lines 78-84 and 128-150), so the entry is the target's host, and its port when it is not the default one. The extension must be `.yaml`, `.yml` or `.json` (documentation, "Encrypting Secret Files") |

## Why the spec is rewritten, and when a run is `failed`

Read at 3.11.1 and on this machine (2026-12-09), with the spec as an ordinary project writes it:

| Spec | Nuclei with `-im openapi` | With `-sfv` |
|---|---|---|
| a required parameter with no default, example or enum (every `/items/{id}`) | `Found 1 missing parameters ...`, exit 1, nothing sent (`generator.go` lines 205-225 skip the request, lines 114-128 end with `os.Exit(1)`) | the request is skipped, exit 0 |
| `security` at the top or on an operation, no `-var` for its header | `missing global auth parameter: Authorization`, fatal, exit 1 (`generator.go` lines 49-63) | every request skipped, exit 0, an empty output file |

So the wrapper does not pass `-sfv` (it would turn both into a silent clean run). The copy it writes has a placeholder in every
parameter's schema (`example`; Swagger 2: `default`), by format (a UUID, a date, an e-mail), else by type (`1`, `true`, a list of
one); one that has a default, an example or an enum keeps it. `security` is removed at both levels, so the private secrets file of
`--role` alone supplies the header, per domain. The `securitySchemes` stay.

A run in which Nuclei sent nothing is `failed`, never `ran`: Nuclei prints `Targets loaded for current scan: N` when it scans, and
a run that skipped every request has no such line (`Scan completed in 6.8ms. No results found.`, exit 0, a 0-byte file), so a log
with no target, or with no template, makes the note `failed` with the reason. Nuclei 3.11.1 writes the `-o` file even when
there are no results (live: 0 bytes); if a version did not, a finished scan with targets loaded and no file is still `ran` with 0.

## The secrets file

`--role` writes, for a target `http://127.0.0.1:<port>/`, a file like this (a JSON string is a YAML string, so the token cannot break
the syntax whatever it holds):

```yaml
static:
  - type: bearertoken
    domains:
      - "127.0.0.1:<port>"
    token: "<the role's token>"
```

in its own folder (mode 0700) as `secret.yaml` (mode 0600), outside `.deep-qa/`, mounted read-only at `/cfg/secrets.yaml`, and
removed when the run ends. The token is on no command line, in no input file, and not in `invocation.json`. A wrapper that is
told to stop with SIGTERM or SIGHUP unwinds like one that failed (exit 143 or 129) and removes the file and the run's container
and proxy; only SIGKILL leaves the file in the temporary folder until the system removes it, the one case the wrapper cannot clean up.

A role whose login recipe has another scheme word (`api_cmd.py login --scheme JWT`) gets a `header` secret instead, because `bearertoken` can only say `Bearer`:
`type: header`, the same `domains`, and `headers: [{key: "Authorization", value: "JWT <token>"}]` (the `header` type of the same `authx` file format, from the documentation of the
secrets file; not yet checked against a live Nuclei run). The token itself comes from the environment or from the run's login store.

Live proof that the header is delivered (a server in the sandbox that prints, per request, only whether `Authorization` came, its
scheme and its length): a list run without a role sent 300 requests, none with a credential; the same list with `--role` sent 300,
every one `Authorization: Bearer` of the token's length. The token is in no line of the server's log and in no file of the run,
and Nuclei's own `nuclei.jsonl` shows `Authorization: ***` in each request.

## Pace, measured

The scope's rate for the target sets the limiter, through `common.pace_for` and nothing else, so `-rl N` is the guard's bucket for the target (2 a second is `-rl 2`, a drafted sandbox rate of 5 is `-rl 5`, the owner's ceiling of 10 is `-rl 10`). With the header-logging server as the target and the run ended by its
one-minute budget (the DAST templates send far more than a minute allows), the requests the server saw, by the engine's log
timestamps:

| Scope rate | Flags | Requests | Span | Average |
|---|---|---|---|---|
| 0.5 a second | `-rl 1 -rld 2000ms` | 21 | 57.9 s | 0.35 a second |
| 2 a second | `-rl 2` | 111 | 58.0 s | 1.9 a second |

Neither average is above its rate; the busiest clock second held 1 and 2 requests.

## What a result holds, and what is kept

A line of `nuclei.jsonl` is `{template-id, info: {name, severity, classification?}, type, host, matched-at, request, response,
extracted-results?, matcher-name?, fuzzing_method, fuzzing_parameter, fuzzing_position, ...}`. `dast_import.py` keeps: the oracle
`nuclei-<template id>` (lower case, the characters outside a-z, 0-9 and `-` turned into `-`, cut to 63), the severity from
`info.severity`, the CWE from the first of `info.classification.cwe-id` (the demo templates carry none), the method of the request
that was sent, the route (numeric and UUID path segments become `{id}`), the parameter `fuzzing_parameter`, and as evidence the
masked request line, the header names, the status, and the masked raw request and raw response, each cut to 2000 characters (the
cut comes after the masking, so a value is never cut in half). Header lines whose name says credential, cookie, key or session are
hidden whole; the role and target secret values are hidden wherever they appear. The `curl-command` field, which repeats the
headers, is never copied. The raw folder keeps the full file with the role and target secret values hidden by value (six characters or more, `masking.MIN_SECRET_LEN`); a cookie or
header the target never echoed is not a value the plugin knows, so treat the raw folder as sensitive.

A candidate is a candidate: a result seen once is not a finding. It becomes one after two reproductions (`findings.is_confirmed`),
by the confirmation step, which re-runs Nuclei on the single URL with the single template.

## Live results

Juice Shop v20.5.0 (pinned by digest in `tests/live/targets.json`), started in the run's own sandbox, reached through the run's
forwarder and `qa_guard.py run`: a list of four URLs (one more of another origin, dropped) took 12 s of scanning and returned 3
results, which are 2 candidates, `nuclei-sqli-error-based` (critical, `GET /rest/products/search`, parameter `q`, the response
carries `SQLITE_ERROR`) and `nuclei-open-redirect` (medium, `GET /redirect`, parameter `to`). The same list with a role returned
the same three. The recorded outputs are `tests/fixtures/nuclei/live/nuclei.jsonl` and `nuclei-role.jsonl` (rewritten by
`tests/live/record.py`; the template authors are not kept).
