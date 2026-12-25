# The bridge, the inventory and the call files

`mcp_cmd.py` (`scripts/mcp_cmd.py`) puts the MCP server of the confirmed scope behind one HTTP endpoint, asks it what it offers and records every call. `mcp_results.py`
turns what it left behind into `MCP-` finding candidates. Both are described in `SKILL.md` terms elsewhere; this page is the contract of the files and the container layout.

```bash
RUN=<run id>
python3 skills/mcp-qa/scripts/mcp_cmd.py up --run "$RUN" --target mcp:shop-server
python3 skills/mcp-qa/scripts/mcp_cmd.py inventory --run "$RUN"
python3 skills/mcp-qa/scripts/mcp_cmd.py call --run "$RUN" --method tools/call --tool-name echo --args-json '{"text":"hello"}'
python3 skills/mcp-qa/scripts/mcp_cmd.py down --run "$RUN"
python3 skills/mcp-qa/scripts/mcp_results.py candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mcp"
```

Every command that touches the server goes through `qa_guard.py run --target mcp:<name> --surface mcp --class <class>`. `--dry-run` (on `up`, `inventory`, `call` and the
conformance run) prints the guard command, one JSON list per line, and starts nothing; every one of those commands passes the real gate of the guard. A dry run creates the
empty folders its mounts need, and for a `binary` target the run's own copy of the file.

## Which server, which container

| Transport in the scope | What `up` does | Where the Node tools run |
|---|---|---|
| `stdio` | starts `qa-<run>-mcp` from the image of the target's Compose service (or the project's binary in the plain Debian image), `--network none`, read-only root, no capability, the project read-only at `/project` and its own empty folder `runs/<run>/mcp/target/` at `/scratch`; runs the pinned Node with `mcp-proxy` mounted read-only: `--host <loopback> --port <BRIDGE_PORT> --server stream --upstreamProtocol <legacy|modern> -- <the target's run>` | `--network container:qa-<run>-mcp`: the bridge listens on the loopback of that container's own network namespace, so nothing else can reach it |
| `http` | starts nothing: the URL is the loopback port `env.json` publishes for the target's service, judged as a URL target (`scanrun.choose_route`) | `--network container:qa-<run>-fwd`, the run's forwarder |

`BRIDGE_PORT` is a named constant of `mcp_cmd.py` (the default `mcp-proxy` bind is every interface, so `--host` is always passed). The container names are
`qa-<run>-mcp` (the target), `qa-<run>-node-inspector` and `qa-<run>-node-conformance` (the Node tools) and, while a probe runs, `qa-<run>-canary` (the SSRF listener of [probes.md](probes.md)): the runner lets a container join `container:qa-<run>-mcp` only under
a `node-<tool>` name, or the `python-slim` canary under its one exact name, never by image. `down` removes the run's target and Node tool containers by label and never prunes.

The pinned Node is a tool of its own (`node` in `tools.lock.json`), and the Inspector, the conformance suite and `mcp-proxy` each declare `requires: ["node"]`: a missing `node` is exit 4 with `provision.py install --tool node` in the message, and `provision.py install --tool inspector` installs it first.

A glibc loader is needed: the pinned Node is a glibc build. `up` first runs the pinned Node's version in the target's image; if that fails (a musl image such as Alpine) it
stops with exit 4 and says so. The way out is `transport: http` from a Compose service, not spawning the server from the Inspector.

`up` never asks `mcp-proxy` to speak `auto` to a stdio server: the proxy's own era probe can spawn the target twice, and a server with side effects at start is not asked to do
that. The bridge speaks `legacy` to the server unless `--upstream legacy|modern` says otherwise (or an earlier inventory found the era: `inventory/initialize.json`); the era is
recorded in `endpoint.json` as `upstream`. A modern-only server is reached with `up --upstream modern`. When the inventory finds that the era does not fit, it ends as a failed run
whose hint names the next step, `mcp_cmd.py down`, then `mcp_cmd.py up --upstream modern` (or `legacy`), then the inventory again. Nothing restarts by itself. An `http` target has no
bridge and no `--upstream`.

**The scope needs a loopback host target.** The commands of the bridge and of the Inspector name the loopback address of the target's own namespace, and the guard judges it like any host: a scope with only the
`mcp` target refuses them with `argv-out-of-scope` (recorded live). The scope of a live run holds `- id: local-ip`, `kind: host`, `match` the loopback address, `env: local`, the classes of the target
(`tests/live/mcp_cli_live.py`, `LOOPBACK_TARGET`).

## Files

`runs/<run>/mcp/` holds:

- `endpoint.json`: `{schema, url, transport, container, target}`. The Node tools join `container:<container>`; later commands default `--target` to `target`.
- `inventory/{initialize,tools,resources,prompts}.json`: the server's own answers, sanitized. `initialize.json` has `era`, `protocol_version` (also `spec_revision`), `asked_era`,
  `server_info`, `capabilities` and the number of the call that made it. A list file has the merged items of every page (`tools`; `resources` and `resourceTemplates`;
  `prompts`), `pages`, `skipped` (a method the server does not declare a capability for is not asked) and `failures`.
- `calls/<n>.json`: one file per Inspector call, from `inventory`, `call` and the probes: `{schema, n, method, era, class, target, transport, argv, exit, status, result,
  stderr, counts, hidden, seconds}`. `argv` has the flags and no values of data flags (`--server-url`, `--tool-args-json`, `--uri`, `--cursor`, ...); `status` is
  `classify_exit` of the exit code; `counts` are the sizes of the lists and of `content`; `hidden` are the counts the sanitizer found in the server's text (C1 controls,
  OSC 52, hidden format characters): evidence that a server sends terminal-active text, never the characters. The call files are the verifier's evidence.
- `target/`: the one folder the target may write (`/scratch` in its container); the probes' marker files live there and nothing else of it is trusted. `canary/`: the listener's own script, mounted read-only.
- `quarantine/call-<n>.stdout` and `.stderr`: the raw bytes of the Inspector, mode 0600 in a folder of mode 0700. Never printed, never read by an importer.
- `conformance/<n>/`: see [conformance.md](conformance.md).

Everything in `inventory/` and `calls/` is sanitized on the PARSED form: the output is parsed first, then every string goes through `termtext` (escape sequences, C1 controls
and hidden format characters become visible tokens such as `<C1 9B>`) and through the value and shape masks. A server that returns `\u009b31m` in a tool description
leaves `<C1 9B>31m` in the file.

## Exit codes of the Inspector, as `status` of a call

`0 ok`, `1 error`, `2 no_app`, `3 auth`, `4 unreachable`, `5 tool_error` (`isError` or a JSON-RPC error), `6 strict`, `7` to `10 verdict`, `11 rate_limited`, `12 guard_refused`
(the Inspector's own OAuth destination guard, not ours), `13 nothing_to_verify`, `14 stdio_down`. Two readings come before the exit code: a misspelled Inspector flag is forwarded
to the server and exits 0 with a warning on stderr (`misspelled_flag`, a failed step), and an error envelope that names `-32022` or a failed `server/discover` is `era_mismatch`.

`inventory` stops with a failed run (exit 4, a ledger note `failed`, a hint) for `unreachable`, `stdio_down`, `auth`, `rate_limited`, `era_mismatch` and `misspelled_flag` on the first call. The hint of an `unreachable`, `error` or `unknown` call on an http endpoint names the Host the plugin sends, `Host: 127.0.0.1:<port>` (a published loopback port of the sandbox): a server that allow-lists hosts refuses it with 421 or 403 until the test environment allows that Host (a project setting for the run, never the plugin's).

A first call that cannot be answered is never a finding. `inventory` also fails, and never reports an empty list, when an answer cannot be trusted as complete:

| `status` of the call | Meaning |
|---|---|
| `unparsed` | exit 0, but the output is empty, over the size limit, nested deeper than the limit or not JSON |
| `output_too_large` | the JSON holds more values than the tree limit allows |
| `incomplete` (in `failures`) | a list that ended any way but a last page, or a reply that parses but holds no list (`no tools list in the reply`: no `tools`, `resources`, `resourceTemplates` or `prompts` key, a value that is not a list, an item that is not an object; an explicit empty list is a complete empty list), a kind the run never reached after a fatal stop (`not reached`), a `nextCursor` and the like: a `nextCursor` that cannot be passed on a command line (`unusable cursor`), a repeated cursor, the page limit (`MAX_PAGES`) or the deadline for one inventory (`INVENTORY_DEADLINE`, all calls together) |

A list file of such an inventory has `complete: false` and its `failures`; the ledger note is `failed`, the exit code 4, and `mcp_results.py` reports the file as a failed run. The excerpt of an
unparsed answer and the stderr of every call are masked in every form a secret can hide in, like every string of a parsed answer.

A server that answered once and then did not is `server-down`. The probes of [probes.md](probes.md) add `candidates/mcp-probe.json`.

`mcp_cmd.py call` exits 0 when a call file was written, which is not the same as the call having worked: read the `status` of `calls/<n>.json` (or of the JSON line `call` prints). `unreachable`, `stdio_down`, `auth` and `rate_limited`
are what the server did, so they exit 0 (the probes need them as data) and `call` prints a hint for each on stderr; `tool_error` is an answer of the server and prints nothing. It exits 4, with the same call file, when there is
no answer to read: `unparsed`, `output_too_large`, a wrong era (`era_mismatch`) or a misspelled Inspector flag (`misspelled_flag`). The probes of `mcp_probe.py` call in the same process and read the `status`, never the exit code. `call --print-text` adds the masked text of the answer to the printed line as `text`, and `call --expect-text SUBSTR` adds `expect: {text, found}` and exits 4 (call file written) when the text lacks SUBSTR: the supported way to assert on the words of a refused call. One Inspector container of a run runs at a time (`qa-<run>-node-inspector`): a second `call` of the same run waits on `runs/<run>/mcp/inspector.lock` for the first, and gives up with exit 4 after about four and a half minutes. The header forwarder (`qa-<run>-authproxy`, started by `--role` and by the `dns-rebinding` probe) is one container of the run too: a command that needs it holds `runs/<run>/mcp/authproxy.lock` for its whole length, so a second command of the run with `--role` waits for the first instead of removing its forwarder mid-call, and gives up with exit 4 after fifteen minutes.

## What the importer makes of the calls

| Oracle | When | Level | Severity |
|---|---|---|---|
| `server-down` | an exit 4 or 14 after an earlier call of the run was answered | 1 | high |
| `tool-error-trace` | a `tools/call` that failed with exit 5 whose text holds a stack trace or an absolute path of the server's own machine | 1 | medium |

Every candidate carries `env.spec_revision` and `env.protocol_era` and an evidence file `evidence/mcp/<sig16>.json` with `protocolEra`.

## Recorded live (task 19)

- The Inspector 2.19.0 installed with `npm ci --ignore-scripts` works: its `postinstall` never ran, and a `tools/list` call with the plugin's environment (`inspector_env`, `HOME` a real folder instead of the tmpfs) left nothing
  in that folder: no `.mcp-inspector`, no secrets file with the `memory` store (`tests/fixtures/mcp/live/inspector-home-listing.txt`). So `npm_scripts` stays false in the lock.
- The clean FastMCP 4.2.9 server behind the bridge: 5 Inspector calls for a full inventory (about 3 seconds), conformance 2026-07-28 about 7 seconds (178 checks, 50 scenarios) and 2025-11-25 about 1 second (33 scenarios).
- A tool of the buggy server whose name or parameter reads as free-form input (`run_command`, `execute_sql(sql)`) is an `excessive-permissions` candidate (E3, E7); `read_file(path)` is E9; a tool with no annotations is E8. The
  clean server's tools carry `readOnlyHint` and plain names, and the permissions check finds nothing on it.
