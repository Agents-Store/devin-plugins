# The conformance suite

The official suite runs against the endpoint `up` wrote. One run uses one requirement set, which also fixes the wire: `--requirements 2026-07-28` is the stateless lifecycle,
`--requirements 2025-11-25` the stateful one. A server that speaks both is run twice. The command is the `conformance` command of `mcp_cmd.py`; it is an active scan, so the
guard asks for the class `active-scan`, and the suite's container has no network of its own: it joins the namespace of the target (or of the run's forwarder) and reaches nothing else.
The suite has no route out: it shares the namespace of the bridged target, which has no network. The live run (task 19, `@modelcontextprotocol/conformance` 0.2.0-alpha.12) shows no sign of an outbound attempt in its output (no name-resolution or connection error that names another host), which is what a container with no route would show if it tried; absence of a log line is not proof of absence of an attempt.

**`--role NAME`** (an http target only, as for `call` and `inventory`) sends the suite's requests through the header forwarder, which sets the role's bearer token; the token is never a word of a command line. Without a role the command asks the endpoint `initialize` first: when that is answered `401` the suite does not run, the command prints `{"status": "not_run", "reason": "the endpoint needs a credential: pass --role"}`, leaves no result folder and exits 4 (a failed scanner in the ledger). The role's name is recorded in `invocation.json`; the token is not.

There is no `--scenario`: the suite refuses it together with a requirement set (`--requirements cannot be combined with --scenario: a requirement set already fixes which scenarios run.`, recorded live), so
`mcp_cmd.py conformance` refuses it first, with exit 2 and the same reason. Run the whole set: every scenario leaves its own result folder and the importer sorts them.

## Where the result is

The suite writes `results/server-<scenario>-<timestamp>/checks.json` in its working folder, which is `runs/<run>/mcp/conformance/<n>/` (read-write, a subfolder of the surface folder,
never the surface folder itself). The suite writes `checks.json` only when it is given `--output-dir` (`-o`), which the command always passes (`/out/results`); without it a run leaves no result file and ends as "the suite left no checks.json" (recorded live). `--output json` does not exist on the `server` command (its help is `tests/fixtures/mcp/live/conformance-server-help.txt`); `--verbose` prints JSON instead of the pretty report and is not used. The importer reads `checks.json` and nothing else. Next to
the results, `invocation.json` says the requirement set, the era, the scenario, whether the server is bridged and the role's name when one was used.

**A run the tool cannot score is `not_scored`.** The importer lists in `not_scored` (`source`, `why`, `hint`, `checks`) every run whose failed checks all carry the unsupported-version error (run it again with the other `--requirements`) and every run with a check that carries the `401` answer (run it again with `--role NAME`). A check carries it when the suite's own status says so (`details.statusCode` is 401) or when its lifecycle check (`initialize`, `discover`) says so in its error text; a run whose lifecycle was refused is set aside whole. Such a check is never a `wire-schema` or `protocol-violation` candidate and is not counted in `scored`. The words `401` or `Unauthorized` in the message of any other check are the server's text and drop nothing: that check is scored as usual. Such a run also stays a `failed_runs` entry with the hint.

**The printed summary says what the numbers are.** Besides `exit`, `results` and `requirements`, the JSON line of a conformance run prints `scored_failures` (failing checks of class `fail`: the only ones that can become candidates), `informational_failures` (failing checks of class `not_applicable` or `skipped_bridge`: bound to the suite's own reference server, or not crossing the bridge), `harness_errors` (one per scenario whose own `wire-schema-harness-error` check failed; the other checks of that scenario are not read), `rate_limited` and `transport_errors` (below) and a `note`: "exit is the suite's own code (1 = some check failed); only scored_failures can become candidates". The suite exits 1 whenever any check failed, so an `exit` of 1 with `scored_failures` 0 is a clean run for the importer. The counts use the importer's own classification, one stream for both (`mcp_results.scored_checks`, which `mcp_results.tally` reads), from every `results/*/checks.json`: a run that the importer does not score counts nothing (every failing check carries the unsupported-version error, or the lifecycle check was refused with 401), and a failing check that answered 401 is left out, as the importer leaves it.

**A 429 and a transport failure are not protocol violations.** A failing check whose structured status (`details.statusCode`) is 429, or whose error text starts with `429 Too Many Requests`, `fetch failed`, `ECONNRESET`, `ECONNREFUSED`, `ETIMEDOUT` or `socket hang up`, measured the load or the network and not the server's wire. The importer never makes it a candidate, counts it apart in its result field `transient` (`rate_limited`, `transport_error`) and lists the run in `not_scored` with the count and the hint (run it again slower, or check that the server is up). The same words inside a server's own text (a tool description, an invalid result) are data and change nothing.

## What counts

`mcp_results.classify_check(scenario, check, bridged=...)` sorts every check:

| Result | Meaning |
|---|---|
| `pass` | the check's status is `SUCCESS`, `INFO` or `WARNING` |
| `fail` | a failed `wire-schema-valid` in any scenario, or a failed check of a structure scenario: `tools-list`, `resources-list`, `prompts-list`, `caching`, `dns-rebinding-protection` |
| `not_applicable` | a failure in a scenario bound to the suite's own reference server, or a `SKIPPED` check |
| `skipped_bridge` | elicitation, sampling and roots scenarios of a bridged server: `mcp-proxy` does not carry a request from the server to the client |
| `unknown` | a status the importer does not know (none, a boolean, an empty or a new word): never a pass, noted and not scored |
| `harness_error` | `wire-schema-harness-error` failed: the suite's own message was invalid, a failed run, never a finding against the server |

Why `not_applicable`: most scenarios call tools, resources and prompts by fixed names that only the suite's reference server has (`test_simple_text`, `test_image_content`, ...).
Against a server of its own they fail by construction: `tools-call-*`, `resources-read-*`, `resources-templates-read`, `prompts-get-*`, `input-required-*`, `tasks-*`,
`completion-complete`, `server-stateless`, `sep-2164-resource-not-found`, `server-sse-multiple-streams` and the header and schema scenarios. A scenario the table does not know is not scored
either: a false defect costs more than a missed one. The importer lists what it set aside, with the reason, as `set_aside`; the report says it.

A bridged stdio server is measured through `mcp-proxy`, which re-serializes the messages: a `wire-schema-valid` failure there is still a finding of the combination. The proxy (6.11.8) does not repair
an invalid message: a hand-written stdio server that lists `inputSchema.type: "array"` reaches the suite's client as it is, and the `tools-list` scenario fails on it with the client's own message
(`tests/fixtures/mcp/live/conformance-checks-tools-list-wire-defect.json`). The suite's `wire-schema-valid` check passed on the same run (5 messages validated, no violation): it did not see that message, so the
structure scenario is what finds such a defect, and the candidate is a `protocol-violation`, not a `wire-schema`.

**Scenarios about the HTTP layer are the bridge's.** `dns-rebinding-protection` fails on a clean FastMCP stdio server behind the bridge (`Expected HTTP 4xx for invalid Host/Origin headers, got 200`,
`tests/fixtures/mcp/live/conformance-checks-dns-rebinding.json`): the layer that answers is `mcp-proxy`, which accepts any `Host`. A bridged run therefore sets that scenario aside (`skipped_bridge`,
"the HTTP layer is the bridge's"); an `http` target is scored on it.

| Oracle | Check | Level | Severity |
|---|---|---|---|
| `wire-schema` | `wire-schema-valid` failed: a message of the server does not fit the schema of the spec | 1 | high |
| `protocol-violation` | any other failed check of a structure scenario | 1 | medium |

A run whose results say the protocol version is not supported (`-32022`, a failed `server/discover`) is an era mismatch: no candidate, a failed run with the other requirement set as
the hint.

```bash
RUN=<run id>
python3 skills/mcp-qa/scripts/mcp_results.py candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mcp"
```
