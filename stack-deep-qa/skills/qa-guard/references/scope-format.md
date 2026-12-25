# scope.yml

The human writes `.deep-qa/scope.yml`. The guard reads it on every decision and never writes it.
An agent may propose a draft with `scope draft`, which writes `.deep-qa/scope.draft.yml` (or a new
`.yml` file inside `.deep-qa/` given by `--out`); the human reviews it and saves it as `scope.yml`. Until that file exists, every decision is `scope-missing`.

The file is a strict subset of YAML: block mappings and lists, flow lists such as `[observe, mutate]`
and one-line flow mappings such as `{rps: 1, burst: 2}`, plain or quoted scalars, comments. Tabs,
anchors, block scalars, duplicate keys and other YAML features are refused. `yes`, `no`, `on` and
`off` are plain strings, not booleans. A structural mistake fails the whole scope and names the line.
A mistake inside one target drops that target and is reported by `scope validate`; because a dropped
target changes what the file means, the guard treats such a scope as invalid until it is fixed.

## Example

```yaml
version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
targets:
  - id: local
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan, exploit]
  - id: staging
    kind: url
    match: https://staging.example.test/api
    env: staging
    classes: [observe, mutate, active-scan]
    ownership: {method: well-known, token: deep-qa-example-token}
  - id: prod
    kind: host
    match: shop.example.test
    env: production
    classes: [observe, mutate]
    rate: {rps: 1, burst: 2}
  - id: lab
    kind: cidr
    match: 192.0.2.0/24
    env: staging
    classes: [observe]
  - id: app
    kind: app
    match: com.example.shop
    env: local
    classes: [observe, mutate, active-scan]
    platform: android
    backends: [https://shop.example.test]
  - id: shop-mcp
    kind: mcp
    match: shop-mcp
    env: local
    classes: [observe, mutate, active-scan]
    run: [node, dist/server.js]
    service: mcp
  - id: shop-mcp-http
    kind: mcp
    match: shop-mcp-http
    env: local
    classes: [observe, mutate, active-scan]
    transport: http
    service: shop-api
    port: 8080
    path: /mcp
  - id: shopctl
    kind: cli
    match: shopctl
    env: local
    classes: [observe, mutate]
    run: [shopctl]
    binary: dist/shopctl
third_party:
  - https://cdn.example.test
roles:
  - name: admin
    username: ${QA_ADMIN_USER}
    secret: ${QA_ADMIN_PASSWORD}
  - name: api-user
    token: ${QA_USER_TOKEN}
  - name: alice
    email: ${QA_ALICE_EMAIL}
    password: ${QA_ALICE_PASSWORD}
    token: ${QA_ALICE_TOKEN}
```

## Keys

| Key | Meaning |
|---|---|
| `version` | must be `1` |
| `project` | free text label |
| `capability_level` | `L0` (default), `L1` or `L2`; only `L2` allows `exploit` |
| `lease_budget_eur` | non-negative number, the spend limit for rented machines |
| `targets` | non-empty list; every `id` is unique |
| `third_party` | origins (scheme, host, optional port) that may be observed but never touched |
| `roles` | test accounts; every value except `name` is a `${VAR}` reference (name it without the `DEEP_QA_` prefix, which `remote.py secrets` never sends to a rented machine) |

A role may carry `token: ${VAR}`, a bearer token that `mcp_cmd.py` and `mcp_probe.py` present to an http MCP target with `--role NAME` (the value is read from the environment of the process that runs the
command and is never a word of a command line, host or container; [mcp-qa](../../mcp-qa/SKILL.md)). The server's own OAuth flow is not reached: the token is one the human obtained.

A role may carry any other keys as `${VAR}` references (`email`, `password`, `otp`): the scope format does not interpret them. `api_cmd.py login --fields email,password` sends the keys it is told to as a JSON login body, and the token the app answers with is stored for the variable the role's `token:` names, when the environment does not set it ([api-qa](../../api-qa/SKILL.md)).

Credentials are never literal values: a role value that is not `${NAME}` with an upper-case name makes the scope invalid.
`scope show` prints the references, never the values they resolve to.

A target has these keys, and no others:

| Key | Meaning |
|---|---|
| `id` | lower-case letters, digits and `-`, at most 63 characters, starting with a letter or digit |
| `kind` | `url`, `host`, `cidr`, `app`, `bot`, `mcp` or `cli` |
| `match` | what the target covers; may contain `${VAR}`, resolved from the environment (an unset variable drops the target) |
| `env` | `local`, `staging` or `production`; `local` is read from the address: a loopback, private (RFC 1918, link-local, unique-local) or reserved-name (`.test`, `.example`, `.invalid`, `.localhost`, `.local`, `.internal`, `.home.arpa`, and the one bare name `deep-qa-canary`, below) match, or a prefix kind, otherwise the target is dropped and the scope is invalid; the cloud metadata addresses `169.254.169.254` and `fd00:ec2::254`, and a CIDR that contains one, are never local |
| `classes` | non-empty list of the classes the target allows |
| `rate` | optional `{rps, burst}`: tokens per second and bucket size; default `2` and `5`. `scope draft` writes `rate: {rps: 5, burst: 10}` on every `local` `host` and `url` target (see below) |
| `ownership` | optional `{method, token}`; method `well-known` or `dns`, token at least 8 characters |
| `platform` | `app` targets only, optional: `android` or `ios` |
| `backends` | `app` targets only, optional: the origins the app talks to (`scheme://host[:port]`, nothing else, kept without a trailing slash; `${VAR}` allowed). Each must be covered by a `host` target of the scope (any scheme and port of that host) or share the scheme, host and port of a `url` target, else the app target is dropped and the scope is invalid |
| `run` | `mcp` and `cli` targets only, optional: the argument list that starts the server or the program, 1 to 32 strings of at most 256 characters, no control or format characters. It is data, never a shell line: the first word is the program and cannot be a shell (`bash`, `sh`, `zsh`, `env bash` and the like), no command string goes to a shell or an interpreter (see below), and `${VAR}` is not expanded. Quote a number or a yes/no word (`"8080"`). Needs `service` or `binary` |
| `service` | `mcp` and `cli` targets only: the Compose service whose image holds the program (`[a-z0-9_-]+`, at most 63 characters). With `run`, exactly one of `service` and `binary` |
| `binary` | `mcp` and `cli` targets only: a path inside the project, relative, no `..`, no absolute path, no link on the way (a leading `./` is dropped). With `run`, exactly one of `service` and `binary`. It need not exist yet when the scope is read, so a build can make it |
| `network` | `cli` targets only, optional: `none` (the default) or `sandbox`. With `sandbox` the target runner joins the internal networks the run's sandbox made for the project (the ones its publisher joins) instead of `--network none`; any other value is refused |
| `transport` | `mcp` targets only: `stdio` (the default, the server speaks on its standard streams) or `http` |
| `port` | `mcp` targets with `transport: http` only, required: the port the service listens on inside the sandbox, 1 to 65535 |
| `path` | `mcp` targets with `transport: http` only: the URL path of the endpoint, default `/mcp` |

**The drafted rate.** At the default of 2 requests a second and a burst of 5 a scanner run on a sandbox is slow, and the sandbox is the project's own copy, so `scope draft` writes `rate: {rps: 5, burst: 10}` on every `env: local` `host` and `url` target (the host targets for a web, API or MCP surface and the loopback target of an Android-only draft; an `app`, `bot`, `mcp` or `cli` target gets none). The number is provisional. The owner's ceiling for a sandbox is **10 requests a second**: raise `rps` up to 10 for a sandbox that can take it, and read the share of `429` answers in the API results before you do (an app with a limit per key answers more of them as the rate grows; a scanner and a role run on one key share that key's limit). The header of the draft says this too. A target without a `rate` keeps `2` and `5`, and the doctor's `scope_rate` row names a `local` target that has none. The rate belongs to the target, not to the draft: a human who changes `env` to `staging` or `production` must also lower the rate to `2` or less, and a staging or production host is never drafted with a rate above the default. `scope confirm` re-reads `env` and the rate with the rest of the file.

Every scanner derives its own pace flag from the target's rate through `common.pace_for`, so the number in its command line is the guard's bucket for that target: 2 a second is ZAP's `reqsPerSec=2` (two threads), Nuclei's `-rl 2` and Schemathesis's `--rate-limit 120/m`.

A draft that detects an MCP endpoint served by a route of a web app writes `transport: http`, the route's `path`, and `service: CHANGE-ME` and `port: CHANGE-ME` (a dynamic route folder becomes a `CHANGE-ME` path segment). `CHANGE-ME` in `service`, `port` or `path` is refused by name (`port still holds CHANGE-ME`), so the scope stays invalid until a human fills it in.

## Kinds and matching

The guard judges the host a client would really reach. A target string is normalised first: host
in lower case, a trailing dot dropped, IDNA converted, IPv4-mapped IPv6 unwrapped. It is refused
(`target-unparseable`; the decision carries a `detail` that names the cause) when it holds a backslash, whitespace or a control character, a path with
dot segments, encoded separators, a `;` or an encoded percent sign (`%25`), or a numeric host that is not a plain IP address. Userinfo
(`https://good.example.test@evil.example.test`) is ignored when choosing the host.

- `url`: scheme, host and effective port must equal the match; the path must equal the match path or
  continue it at a `/` boundary (`/api` covers `/api/orders`, not `/apix`). No query, fragment or
  credentials in the match.
- `host`: the exact host name, any scheme and port; `*.example.test` covers subdomains only, never
  the bare domain and never an IP address. The IPv6 loopback is a host target too: `match: "::1"` (or `"[::1]"`) covers `http://[::1]:8080/` and every other port.
- `cidr`: IP literals inside the range (IPv4 or IPv6).
- `app`, `bot`, `mcp`, `cli`: written as `app:com.example.shop`, `bot:@shopbot`, `mcp:name`,
  `cli:name` in a target argument; a bot name starts with `@` and compares without case. For an `app` the
  match is the package or bundle id; the device host is never in the scope file. `platform` and `backends`
  are refused on any other kind. An Android draft for a project with no web, API or MCP surface also writes `device-loopback`
  (`host` `127.0.0.1`, classes `observe` and `mutate`): the host loopback a capture proxy listens on (`mitmdump --listen-host`), judged like any
  IP literal on a command line; it is not an emulator address and no `10.0.2.2` target is written. When the draft already holds the `local-ip` target
  (it does for a web, API or MCP surface), that target covers `127.0.0.1` with a superset of classes and `device-loopback` is not written: a second,
  weaker target on the same host would refuse every active scan there, because the strictest verdict wins.

An `mcp` or `cli` target names its program: `match` is a name of 1 to 64 letters, digits, dots, hyphens and underscores that starts with a letter, a digit or an underscore (`mcp:shop-mcp`,
`cli:shopctl`), never a path. The name is all the guard judges; the launch keys below tell the plugin how to start the program.

When several targets match, the strictest verdict wins (deny over ask over allow). A weaker target on the same address therefore cancels the classes of a stronger one: `scope validate` prints a `warnings` line for
each pair of `host` or `url` targets with the same `match` (and of `app` targets with the same `match` and platform) whose classes differ, and a `class-not-allowed` refusal that more than one target caused lists them all
in its `detail`.

`--surface android|ios` picks the `app` target of that platform: for `app:ID`, only the targets whose `platform` is that surface, or that have none, count as matching, so one package or bundle id can have an Android and an
iOS target with different classes. With no `--surface` (or another surface) every app target of the id matches and the strictest wins. `--surface` is declared by the caller, like the class: it chooses which of the
scope's own targets judges the action and widens nothing the scope does not list.

## Starting an MCP server or a CLI

The target runner starts a stdio server or a CLI from `run` and runs it only in a hardened container: no network, a read-only project,
limits on processes, CPUs and memory. `run` is passed as an argument list, so nothing in it is interpreted by a shell, and the file that holds
the program is the `service` image or the `binary` (mounted read-only into a plain image).

- stdio: `run` plus `service` or `binary`, as in `shop-mcp` and `shopctl` above.
- http: `transport: http`, the `service` that already serves the endpoint, its `port` and `path`; `run` is optional (it starts the server
  inside that service) and `binary` does not apply, because the plugin reaches the service by its Compose name.
- A target with none of these keys is still valid, and the guard still judges it by name; nothing can then start it.
- network (`cli` targets): `network: sandbox` lets a CLI whose real work is talking to the project's server reach it. The runner joins the internal networks recorded in `runs/<run>/env.json` by `sandbox.py up` (the scan
  network first, then the project's own), one `--network` flag each (several networks on one `docker run` need Docker Engine 25 or later: `docker version`), and the CLI reaches the services by their Compose names. It never joins the publish network, a network with a gateway or a route out (each is inspected
  first), another run's network, the default bridge or the host network; the run's sandbox must be up, or the wrappers stop with exit 2 and the reason. A `binary` script still needs an image with its interpreter, so use a
  `service` whose image has it (a pinned Node runner image is deferred).

No command string reaches a shell or an interpreter. For a shell, `python` (any version), `node`, `nodejs`, `ruby`, `perl`, `php`, `bun`, `deno`, `tsx`,
`ts-node`, `lua`, `awk`, `gawk`, `tclsh`, `Rscript` and `osascript` (read through `env`, `sudo`, `nice` and the other wrappers the guard knows), `run` is
refused when an option before the script or module word is `-c`, `-e`, `-E`, `-p`, `-r`, `--eval`, `--print` or `--command`, alone, glued
(`-cSTRING`, `--eval=STRING`) or in a cluster (`-ic`, `-pe`), or when the first word after the program is `eval` (`deno eval`). `python -m pty` and a
bare `busybox` are refused too, and so is `env -S`. For python only `-c` counts (`-E` and `-I` are ordinary flags). Every other program may take
`-c`: `["server", "-c", "cfg.yml"]` is fine, and so is an option after the script (`["node", "server.js", "-e", "x"]`).

Known gaps, which this check does not close: an interpreter's option that takes a value, other than python's `-W` and `-X`, hides the script word
(`node --title x -e 1`); the program text of `awk 'BEGIN{...}'` is a positional word; a launcher that starts a shell by its own arguments (`tmux new sh`,
`yarn sh`, `make -f`, `git -c core.sshCommand=...`) is not read. The boundary behind the check is the target container (no network, read-only project,
dropped capabilities) and the human's confirmation of the scope, not this list.

A `run` word is one argument. `run: [acme, --name, "a b"]` passes `a b` as one word. A word with `: ` or one that starts with a
punctuation character needs quotes, and so does a number.

`CHANGE-ME` is the draft's placeholder. A target whose `run`, `service` or `binary` still holds it is dropped and `scope validate` names it,
so a drafted scope stays unconfirmed until the human replaces every one.

## Decision rules, in order

1. A class that is not one of the five: deny `unknown-class`.
2. No scope file: deny `scope-missing`; an invalid scope: deny `scope-invalid`.
3. A target string that cannot be parsed: deny `target-unparseable`.
4. No target matches: on a `third_party` origin, `observe` is allowed (`third-party-observe`) and any
   other class is denied (`third-party-observe-only`); anywhere else deny `out-of-scope`, with a `detail` that names each target tried and why it did not cover the address (`staging (port differs)`; ids and fixed words only).
5. For each matching target:
   1. the class is not in its `classes`: deny `class-not-allowed`
   2. `load` on production: deny `load-on-production`
   3. `active-scan` or `exploit` on a production target that is not a `url` and not a `host` without
      `*`: deny `production-needs-named-host`
   4. `active-scan` or `exploit` on a non-local target without a valid ownership proof: deny
      `ownership-unproven`
   5. `exploit` while `capability_level` is not `L2`: deny `capability-level`
   6. `mutate`, `active-scan` or `exploit` on production, and every `load`: ask `approval-required`
      unless a valid approval covers this run, target, class and flow
   7. otherwise allow `allowed`

`run` adds checks before and after the decision: `shell-wrapper`, `driver-code`, `class-too-low`,
`argv-out-of-scope` and `rate-limited`. All reason codes are listed in `guard-contract.md`.

## Drafting and checking

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/qa_guard.py" scope draft --surfaces "$SURFACES"
python3 "${CLAUDE_SKILL_DIR}/scripts/qa_guard.py" scope validate
python3 "${CLAUDE_SKILL_DIR}/scripts/qa_guard.py" --root "$PROJECT" scope show
```

### Covering the SSRF canary of an http MCP target

The `ssrf` probe of `mcp-qa` on an `http` MCP target starts a listener container on the run's internal sandbox networks under the fixed network alias `deep-qa-canary` (no published port, no route
out, labelled, removed at the end) and sends the server URLs such as `http://deep-qa-canary:6281/<nonce>/canary-name`. The guard judges every one of those calls like any other address, so the scope must
cover the alias, or each call is refused (exit 125 for that call, listed under `refused_by_the_guard`, never counted as a pass). Add a local `host` target for it; the name `deep-qa-canary` is the one
bare name that `env: local` accepts:

```yaml
  - id: canary
    kind: host
    match: deep-qa-canary
    env: local
    classes: [observe, active-scan]
```

The draft writes this target (id `canary`, with the draft's usual `rate`) once, whenever it writes an `mcp` target with `transport: http`; a draft for a stdio or manifest-only MCP server does not get it, because the canary listener of a stdio target shares the target's own network namespace
and is never reached by the alias.

A draft lists local targets only, at level `L0`, never `exploit` and never `production`. The human
adds staging and production targets, ownership tokens and role references. When detection finds an MCP server or a CLI, the draft
writes an `mcp:<name>` or `cli:<name>` target (the name from the project's own manifest, else `${DEEP_QA_MCP_NAME}` or
`${DEEP_QA_CLI_NAME}`) with `run: [CHANGE-ME]` and `service: CHANGE-ME`; the human edits both, or deletes the target. The guard reads
the scope with the project root, so a `binary` behind a link makes the target invalid.
