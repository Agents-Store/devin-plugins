# CATS

CATS 15.6.0 (tag `cats-15.6.0` of `Endava/cats`, pinned in `tools.lock.json`) is a native binary that the guard runs inside a
`debian-slim` container, mounted read-only at `/tools/cats`, at class `active-scan`, against a sandbox port or a staging host. Source
paths below are relative to the repository root at that tag.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/api_cmd.py" --root "$ROOT" cats --run "$RUN" --service "$SERVICE" --port 3000 --spec openapi.json --role alice --paths /orders,/orders/{orderId}
```

`--target URL` replaces `--service` and `--port` (exclusive; one is required): a loopback port of the sandbox takes the forwarder, any
other host must be one the guard allows for `active-scan` and is reached through the run's egress proxy (`qa-<run>_egress_in` and the
two proxy options below). See [schemathesis](schemathesis.md) for the route.

CATS needs response schemas. A `--spec` that is a skeleton drafted from the app model (`x-deep-qa-draft: true`, see [no-spec](no-spec.md)) has none, so `cats` exits 4 with "CATS needs response schemas: a drafted skeleton has none", also with `--dry-run`, and runs nothing.

CATS needs a CPU with AVX2, BMI1, BMI2 and FMA (x86-64 only). The doctor's `cpu_features` row says whether this machine has them, and warns when CATS is in the plan and a flag is missing; [leases](../../deep-qa/references/leases.md) says to pick such a CPU for a rented machine. When CATS exits non-zero and wrote no `Test*.json` and no `cats-summary-report.json`, `cats` ends **4** and names the first failing line of the run's log (`cats failed (exit 132) and wrote no report: ...`); the summary line with the tool's own exit code is printed first, and `invocation.json` and `run.log` stay. A run that wrote a report is a result whatever CATS exited with. `api_results.py candidates --tool cats` on such a folder ends 5 and writes **no** `candidates/api-cats.json` (its summary says `"out": null`), so an empty file is never read as a clean run.

`--spec` names a file inside the project (a link that leads out does not count; a file elsewhere is refused with exit 2: copy it into the project first, for example under `.deep-qa/`); it is mounted read-only. `--paths` narrows the run to contract paths.

## Every flag `api_cmd.py` passes

| Flag | Meaning | Source |
|---|---|---|
| `-c/--contract`, `-s/--server` | the mounted spec and the sandbox base URL, or the `--target` origin | `args/ApiArguments.java` |
| `--proxyHost H`, `--proxyPort P` | only for a staging host: `qa-<run>-egress` and `3128`. CATS builds an HTTP `Proxy` from the two and gives it to its OkHttp client, so every request goes to the proxy (the contract is a local file, so nothing is fetched). CATS has no `--proxy` URL option and ignores `HTTP_PROXY` | `args/AuthArguments.java` (`isProxySupplied`, `getProxy`); `io/ServiceCaller.java` (`.proxy(authArguments.getProxy())`), read at the tag `cats-15.6.0` |
| `--maxRequestsPerMinute` | the scope target's rate times 60 | `args/ApiArguments.java` |
| `--profile security` | the security fuzzers | `args/FilterArguments.java`; `src/main/resources/fuzzer-profiles.yml` |
| `--skipFuzzers A,B` | the payload-bomb fuzzers below (names are class names without `Fuzzer`) | `args/FilterArguments.java`; `util/ConsoleUtils.java` |
| `-p/--paths` | comma-separated contract paths | `args/FilterArguments.java` |
| `-o/--output`, `--reportFormat JUNIT` | the report folder `/out`; `JUNIT` writes `Test<N>.json` and `cats-summary-report.json`, and no JS assets (the XML is never parsed) | `args/ReportingArguments.java`; `report/TestCaseExporter.java` |
| `-H Authorization=$$DQ_AUTH` | the token, expanded from the environment of the guard child (`DQ_AUTH=<scheme> <token>`, the scheme word of the login recipe, Bearer by default); CATS has no secrets file for headers | `dsl/CatsDSLParser.java` (`$$` prefix), `dsl/impl/EnvVariableParser.java`, `io/ServiceCaller.java` |
| `--no-checkUpdate` | no release lookup; the `--no-` spelling is picocli's default negation of a negatable option, accepted by the binary (live run of plan 3) | `args/ReportingArguments.java` |

## Rulings

- **Skipped fuzzers.** `PAYLOAD_BOMB_FUZZERS` are the 290 annotated fuzzer classes of the tag whose name holds `VeryLarge`, or
  `Large` together with `Headers`, `Values` or `Strings`: `LargeNumberOfRandomAlphanumericHeaders`,
  `LargeNumberOfRandomHeaders`, `VeryLargeDecimalsInNumericFields`, `VeryLargeIntegersInNumericFields`,
  `VeryLargeStringsInFields`, `VeryLargeStringsInHeaders`, `VeryLargeUnicodeStringsInFields`,
  `VeryLargeUnicodeStringsInHeaders`. The list comes from the source and `cats list -f` of the pinned binary shows the same eight names (live run, plan 3
  task 3); regenerate it at the next CATS pin.
- **Overflow fuzzers stay active.** `OverflowArraySizeFields` and `OverflowMapSizeFields` are size based but test whether the
  API enforces `maxItems`, which is a validation finding and not a payload bomb.
- **Report format.** `HTML_ONLY`, `HTML_JS`, `HTML_JS_CLUSTERS` and `JUNIT` all write the summary and the test files. `WFC_REPORT`
  writes `report.json` and the test files but no summary, so it is not used.
- **Verified on a live run** (plan 3, task 3): the native binary runs inside `debian-slim` as the caller's user with a read-only
  root and no home (no shared library is missing), and `--no-checkUpdate` is accepted. CATS empties its `-o` folder when it starts,
  so `api_cmd.py` writes `invocation.json` again when the run is over. A Docker exit 125 (the engine could not start the container)
  is reported as 123, never as the guard's own 125 (a refusal); the message of `api_cmd.py` says so and carries Docker's text.
- **Through the egress proxy** (staging): Squid answers its own `PURGE` method with 403 whatever its configuration lists, so CATS loses that one request.
- A spec is a file inside the project and is mounted read-only as given (a file outside it is refused with exit 2); a name must match `[A-Za-z0-9._-]` because it becomes a
  container path.

## What the reader takes from the per-test JSON

`api_results.py candidates --tool cats` reads `Test*.json` files of the folder: at most 5000, each at most 4 MiB, regular files
only (a symlink or a special file under that name is skipped and counted). Each file is one test case written by Gson
(`model/CatsTestCase.java`, `model/CatsRequest.java`, `model/CatsResponse.java`):

```json
{"testId": "Test 12", "scenario": "...", "expectedResult": "...", "result": "error",
 "resultReason": "Missing recommended security headers", "resultDetails": "...",
 "request": {"headers": [{"key": "Accept", "value": "application/json"}], "payload": "{}", "httpMethod": "GET",
             "url": "http://shop.example.test/orders"},
 "response": {"responseCode": 200, "jsonBody": {}, "headers": [{"key": "Content-Type", "value": "application/json"}]},
 "path": "/orders", "fuzzer": "CheckSecurityHeadersFuzzer", "contractPath": "/orders"}
```

- `result` `error` is a candidate, `warn` an observation (severity info), anything else (`success`, `skipped`) is ignored.
- The route is the request method and the normalised `contractPath` (else `path`, else the URL's path).
- A fuzzer whose name holds `BypassAuthentication` is security CWE-287, severity high; one holding `SecurityHeaders` is security
  CWE-693, severity low; any other error is a bug of medium severity. Security candidates carry evidence with header names only.
- The oracle is `cats` and `rule_id` is the fuzzer, so two scanners that report one hole agree on the dedup key. The signature is
  `fuzzer|METHOD path|status class`.

## Fixtures

`tests/fixtures/cats/Test12.json` (an error) and `Test13.json` (a success) have the field set and the pretty-printed layout of
`TestCaseExporter.writeJsonTestCase` (`serializeNulls`, header pairs as `{key, value}`), trimmed. Sources: the three model classes
and `report/TestCaseExporter.java` at the tag.

## Replays

A `cats` candidate replays as `api_cmd.py cats ... --spec <file> [--role] --paths <its path>` from its own invocation:
Schemathesis has no CATS fuzzer check, so it could never reproduce one. The path must not hold a comma, `--paths` is a
comma-separated list, and the run needs `spec` (a file), not `spec_path`.
