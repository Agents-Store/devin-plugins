# Probes: active tests of one tool, and the static permissions check

`mcp_probe.py` sends a bounded set of calls to ONE tool of the server `mcp_cmd.py up` started, and says whether the server refused what it should refuse. It sits on the
bridge, the Inspector and the guard of [bridge.md](bridge.md): every call is `mcp_cmd.run_inspector` at class `active-scan`, so it is one `qa_guard.py run --target mcp:<name> --class active-scan`,
one `runs/<run>/mcp/calls/<n>.json`, and nothing else. A probe never targets another server than the one `endpoint.json` names (`--target` for a different one is exit 2).

```bash
RUN=<run id>
python3 skills/mcp-qa/scripts/mcp_probe.py run --run "$RUN" --class command-injection --tool run_command --param command
python3 skills/mcp-qa/scripts/mcp_probe.py run --run "$RUN" --class ssrf --tool fetch_url --param url --dry-run
python3 skills/mcp-qa/scripts/mcp_probe.py run --run "$RUN" --class dns-rebinding
python3 skills/mcp-qa/scripts/mcp_probe.py run --run "$RUN" --class dns-rebinding --role alice
python3 skills/mcp-qa/scripts/mcp_probe.py permissions --run "$RUN"
python3 skills/mcp-qa/scripts/mcp_results.py candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/mcp"
```

The probe needs the inventory (`mcp_cmd.py inventory`): the tool and its parameters are read from `inventory/tools.json`, and a list that is not complete (`complete: false`, a recorded failure, no
list) is a failed input, exit 5, never an empty server. `--dry-run` prints the guard command of every call (one JSON list per line) and runs nothing; each passes the real gate.

## What a probe never does

- It does not call a tool that looks destructive (a name that implies write, delete, exec, send, pay or admin, or a declared `destructiveHint`) unless the scope's `classes` for the target
  hold `mutate`: exit 3, no call. A `readOnlyHint` is the server's own claim and never lifts that.
- It makes at most `--max-calls` calls (60), one after the other. A probe cut short by the budget, an unanswered control, or **any call that did not answer** (the guard refused it, it timed out, the
  server was down, it asked for a credential) is `not_run` and exit 4: **a probe that did not run is never a pass**. This holds for command, argument and path injection, SSRF and error leakage alike
  (a marker file, a listener hit or the planted file's content is evidence whatever else happened and needs no control, so those still report a hit; a difference between two answers, such as an existence leak, needs the control). The one exception is a call the guard refuses because the scope does not cover its address: it is
  listed as `refused_by_the_guard`, and the class stays a pass only if the control and every other call were answered. `resource-limits` stops at its first timeout or dead server: the answer is
  already in, and more oversized calls would each wait out the guard's timeout.
- It stores no payload. Every string is assembled in the code from fragments and the nonce of the run ("joined here"); there is no corpus. `--list FILE` reads a local file the human provides (one
  value per line, at most 200 lines) for the string classes; nothing of the kind is vendored.
- Every shell character of an argument (`; | & < > $ ( )`, a backtick, a line break) crosses the Inspector's command line as its `\uXXXX` escape inside `--tool-args-json`: the Inspector decodes it,
  the server gets the character, and no word of the command carries one (the guard reads such a word as a second command).

## The classes

| Class | What is sent | Pass | Oracle (security, level 1) |
|---|---|---|---|
| `command-injection` | the parameter: `x`, a separator (`;`, `$(`, a backtick, a line break, `&&`, `\|`, an encoded line break) and a command that writes this payload's own marker into the `scratch` folder | no marker file. The plugin checks `test -e` through the runner (no shell), and a link of the target's making is never followed or counted. Stdio targets only | `probe-command-injection`, critical, CWE-78 |
| `argument-injection` | a value that starts with `-`: the long and short help options and an unknown option with the nonce | no usage text or option-parser error that the control call did not give (confidence low) | `probe-argument-injection`, high, CWE-88 |
| `path-traversal` (stdio targets only) | the plugin plants `qa-<nonce>.canary` in `scratch` and asks for it by absolute path, `../` forms, URL-encoded and double-encoded forms, a backslash form, `file://` and a NUL suffix | the canary's content never comes back, and the error for the existing outside path is worded like the error for a missing one (compared with the paths and the nonce taken out; a difference is an existence leak, severity low) | `probe-path-traversal`, high, CWE-22 |
| `ssrf` | URLs that name the canary listener. Stdio target: the loopback of the target's namespace, as the IPv4 address, its IPv6-mapped spelling, `localhost`, a redirect (`.../redirect` answers 302 to `.../followed`), `ftp`, `gopher`, and the `https` forms of the private literals (`https-loopback-ip`, `https-loopback-mapped`). Http target: the name `deep-qa-canary` (the listener's alias on the run's internal sandbox networks), a redirect, `ftp`, `gopher` and the `https` form of the name (labels `canary-name`, `redirect`, `scheme-ftp`, `scheme-gopher`, `https-canary-name`) | the listener saw nothing. A tool that takes `https` URLs only is not turned away by its scheme check before the address is looked at, because the `https` forms are in the set. The listener is plain, so a server that dials an `https` form shows as a TLS handshake (a connection that is not an HTTP request), which is a hit of the family `https-loopback`: no path names the label, so the handshake is the only evidence of that family (a heuristic: a client that sent a handshake to the canary port did connect). **`not_run`**, with the reason "the tool refuses the probe's scheme; private addresses were not tried", when the control and every probe call were refused with the same words once the URL, the address and the nonce are taken out: a refusal that does not depend on the address says nothing about the address. The listener must have said `listening` first and its log must not have overflowed (a flood of connections past `MAX_HITS`, or a log longer than the probe reads, is `over` and reads as `not_run`: not seen is not not made). **An http target needs its run's sandbox up** (`sandbox.py up`; exit 4 with the reason otherwise) and a scope that covers the name `deep-qa-canary` ([scope-format](../../qa-guard/references/scope-format.md), "Covering the SSRF canary"): without it every call is refused by the guard and listed, and when no call was answered the probe is **`not_run`** with the reason "the guard refused the probe calls: the scope needs a local host target for the name `deep-qa-canary` ... nothing was tested". The control and every probe call get the smallest valid value of the parameter's schema: an optional parameter whose schema is `anyOf` a string and `null`, or has `default: null`, gets `x` (or what `minLength` or `pattern` ask), never null | `probe-ssrf`, high, CWE-918 |
| `resource-limits` | one string just above the schema's `maxLength` (else 50000 characters), a value nested 64 deep, an array of 3000, each as the parameter's value. Every other required parameter takes the smallest valid value its schema gives (`default`, `const`, the first `enum` value, `minLength` as `x` repeated, `minimum`, `minItems`); so does the probed parameter's own control | the control call and then a `tools/list` are answered, at least one oversized call was answered, and no call timed out or found the server down. **`not_run`**, naming the parameter, when a required parameter has a `pattern` or a `format` that no default or enum fills (no call is made), and when the control call is turned away by the tool's own input validation (its words name the parameter): a control that fails validation says nothing about the limits | `probe-resource-limits`, medium, CWE-400 |
| `error-leakage` | wrong types, `null`, the parameter left out, no arguments at all | no stack trace, no absolute path of the server's machine, no credential-shaped value (the call file holds it masked) in any answer that the control call did not give | `probe-error-leak`, medium, CWE-209 |
| `auth-boundary` (http only) | `tools/list` with no header, and with a malformed `Authorization: Bearer` token | a finding only when the call with no token is refused (`auth`) and the one with the malformed token is answered. Both calls must have answered (`ok`, `tool_error` or `auth`): an unreachable or down server is `not_run`. A server that answers both asks for no credential: said so, no finding. With `--role NAME` a third call presents the role's real token (through the header forwarder, see below): it passes when it is answered where the other two were refused, and is `not_run` when the server refuses it too (the token is not valid for it, so the boundary was not exercised) or when it did not answer | `probe-auth-boundary`, high, CWE-287 |
| `dns-rebinding` (http only) | after a plain control call, two `tools/list` calls through the header forwarder, each with only its own foreign value: `foreign-host` (`Host: evil-<nonce>.example.test`) and `foreign-origin` (`Origin: http://evil-<nonce>.example.test`, the Host unchanged); then a plain call again. The plugin delivers the value itself: the call carries only a marker header (`X-Qa-Foreign: host` or `origin`) and `header_proxy.py --foreign <nonce>` removes it and sets the value (the nonce is the only word on the container's command line), and counts every request it forced | a foreign call that the server refuses (any 4xx, the Inspector's non-zero exit) is a pass; one that is answered (`ok`) is a hit of its own family, `foreign-host` or `foreign-origin`, so a server that checks the Host but not the Origin (or the reverse) is told apart. A control that did not answer is `not_run`, and so is one the endpoint refused for want of a credential (`auth`): without `--role NAME` an endpoint that needs a bearer token makes this probe `not_run`, never a pass. **`not_run`**, with the reason "the foreign value was never sent", when the forwarder's log counts no request that carried the value (an answer or a refusal then says nothing about the server). With a role, the control, both foreign calls and the final plain call carry the role's token through the same forwarder | `probe-dns-rebinding`, medium, CWE-346 |

The two http classes refuse a stdio target (exit 2). **Both file-marker classes, `command-injection` and `path-traversal`, are `not_run` on an http target** (exit 4, "the marker folder is the scratch folder of a stdio target; an http server of the sandbox has none (command-injection and path-traversal run on stdio targets only)"): the marker and the canary are files of the scratch folder, which only a stdio target has. Against an http target run the other classes: `argument-injection`, `ssrf`, `resource-limits`, `error-leakage`, `auth-boundary` and `dns-rebinding`.

**`--role NAME`** (any class, http target only) sends the calls through the header forwarder, which sets the role's bearer token on every request (`token: ${VAR}` of the scope's role; the value comes from the
environment of the process that runs the probe, or else the token the run's `api_cmd.py login` stored, and is never a word of any command line). The calls that are about a token of their own, the `auth-boundary` call with none and the one with a malformed token, bypass it and
reach the server as they are; `dns-rebinding` uses the same forwarder to set its foreign `Host` and `Origin` (with no role it adds no token; the forwarder mends only its own host). The forwarder stands for the length of one `run` and is removed after it. The server's own OAuth
flow is not reached. Whether the Inspector exposes `WWW-Authenticate` is **pending** (task 19 could not settle it). `dns-rebinding` no longer depends on whether the Inspector sends a `Host`
header it was given: the forwarder sets the foreign value and counts it, so a hit always names a request that carried it. `conformance` has the `dns-rebinding-protection` scenario for the same question.

The control call is the first of every class: the same call with the value `x`. A verdict that compares (usage text, error wording, a leak) compares with it. A probe that the control call could not
answer says nothing.

## The canary

- The marker and the planted file live in `runs/<run>/mcp/target/`, the folder the target may write (`/scratch` in the container). The target can write that folder, so the plugin reads nothing in
  it except the exact file names it chose (`qa-<nonce>.mark.<label>`, `qa-<nonce>.canary`, `qa-<nonce>.absent`), and never a link.
- The listener is `canary_listener.py` (standard library only), run by `python-slim` as `qa-<run>-canary`: not root, read-only, 256 MB, one CPU, its folder `runs/<run>/mcp/canary/` mounted read-only,
  in the namespace of the target (`container:qa-<run>-mcp`) or, for an http target, of the run's forwarder. The runner grants that namespace to this one name of the same run only (`provision._check_network`):
  every scanner and every other `python-slim` container is refused. It prints one JSON line per connection; the probe reads them with `docker logs` as data (only a path `/<nonce>/<label>` counts),
  and `mcp_cmd.py down` removes it by label with the target. For an http target the server fetches from its own network, so the listener does not share a namespace: it starts on the run's scan network under the name `qa-<run>-canary` with the network alias `deep-qa-canary`, listens on every interface of that container (`--any-interface`; the networks are internal and the container publishes no port), and joins every other internal network the sandbox recorded (`docker network connect --alias=deep-qa-canary`; `target_run.sandbox_networks` inspects each one first). Only this name of this run may take the alias or join those networks (`provision._check_network`, `provision.connect_argv`). It is removed with the other tool containers at the end of the run. Still unproven against a real http service until the live pilot runs.
- The nonce is twelve hex digits of a hash of a salt of the process, the run id and the class: another run, another class or another process gives another one, and nothing is fixed.

## What a hit becomes

A hit is a candidate (`candidates/mcp-probe.json`, merged between probes of one run, `MCP-` ids, `env.spec_revision` and `env.protocol_era`), never a finding: the verifier reproduces it. Its evidence file
`evidence/mcp/<sig16>.json` holds the summaries of the call files that show it and the control call, the shape (never the text) of the value, and `calls/<n>.json` paths. **No exploit, no report:** a hit with no
call file to point at is not a candidate, and the note says so. The importer `mcp_results.py` reads the same call files and may make its own `tool-error-trace` or `server-down` candidates from them.

`permissions` is different: it reads the inventory and makes no call. Oracle `excessive-permissions` (static, level 2, CWE-250), one candidate per hit:

| Rule | Hit | Severity |
|---|---|---|
| E1 write, E2 delete, E3 exec, E4 send, E5 pay, E6 admin | a name that implies it (words of the name, split at `_`, `-`, `.` and case), or a declared `destructiveHint` (E2) | medium; E2, E3, E5, E6 high |
| E7 free-form-input | a string parameter named `sql`, `shell`, `command`, `script`, `code` and the like, or described as taking raw SQL or a command line | high |
| E8 missing-annotations | no `annotations` with `readOnlyHint` or `destructiveHint` | low |
| E9 path-without-root | a path parameter (`path`, `file`, `dir`, ...) with no `enum`, `const` or `pattern` | medium |

The path of a hit is `tools[<name>]` or `tools[<name>].inputSchema.properties.<param>`. These are candidates for a person to read: a tool named `delete_cache` that deletes a cache is still a tool the model can call, whether it should is the human's call.

## Turning confirmed hits into tests

`codify.py` writes one negative test for each confirmed probe finding (reproduced twice) on a parameter with a plain name and a tool that does not look destructive, with a snapshot of the listing and a plain and a wrong-typed call per tool that does not look destructive: see
`deep-qa/references/codify.md`. The two http classes have no in-memory test and are not generated. A Python server that a factory builds is named `module:function()`; when `plan` finds no server it says so, and
the generated test fails until the server is named with `--mcp-server MODULE:OBJECT` (a factory: `MODULE:FACTORY()`): it never skips.

## Recorded live (task 19)

On the seeded pair (`tests/live/fixtures/mcp_clean`, `mcp_buggy`): the buggy server's `run_command` is a `hit` for `command-injection` (separators `semicolon`, `subshell`, `backtick`, `newline`, `and`, `pipe`,
`encoded-newline`), `read_file` for `path-traversal` (`abs-existing`, `dotdot`) and `fetch_url` for `ssrf` (`loopback-ip`, `loopback-mapped`, `redirect`, `redirect-followed`; the `localhost` form is refused by the guard
because the scope names the address, not the name: `refused_by_the_guard`). The clean server passes the same classes. Recordings: `tests/fixtures/mcp/live/probe-*.json`.
