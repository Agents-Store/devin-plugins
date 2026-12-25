# The pipeline of a run

Ten steps, in order. Steps 3 to 9 repeat per surface and belong to the surface skills; the
orchestrator ([SKILL.md](../SKILL.md)) owns steps 1, 2 and 10 and keeps the plan, the ledger and the
budget around all of them. "Plan" below is the delivery plan of the plugin (the series in the design
spec, section 13), not a run plan.

A step may need the network only through the guard. Until `.deep-qa/scope.yml` exists, only steps that
read the code or run locally without network (steps 1 and the static part of 4) may run.

| Step | Reads | Writes | Delivered by |
|---|---|---|---|
| 1. Detect surfaces | manifests, dependency files, compose files | `cache/surfaces.json` | plan 1 (`detect.py`) |
| 2. Scope | `cache/surfaces.json` | `scope.draft.yml`, then `scope.yml` by the human | plan 1 (draft, guard) |
| 3. Environment | `scope.yml` | nothing in the project; an ephemeral test environment | plan 2 (local compose project or the URL the human gives); plan 3 adds the scanner networks and the egress proxy for a staging host; plan 4 adds rented machines (`lease.py`) for the Android emulator and the iOS simulator; plan 6 adds remote Docker hosts |
| 4. App model | code, schemas, the live interface | `app-model.json` | plan 2 (schema); later plans add surfaces |
| 5. Flows | `app-model.json`, `scope.yml` roles | flows in the plan and in the model | plan 2 for web and API; plan 4 mobile; plan 5 builds MCP, CLI and Telegram |
| 6. Execution | flows, `scope.yml` | `evidence/`, ledger entries, `junit/` | the surface skills, same plans as step 5; plan 3 adds the dynamic scanners (ZAP, Nuclei) and the role matrix |
| 7. Verification | evidence of a candidate finding | `findings.jsonl` | plan 1 (format and rules); plan 2 (verifier agent); plan 3 (replay of `DAST-` and role-matrix candidates, dalfox) |
| 8. Codification | confirmed flows and bugs | regression tests in a branch of the project | plan 2 |
| 9. Top-up | coverage, ledger | new flows | plan 2; plan 6 calibrates the limits |
| 10. Report | plan, findings, ledger, caches | `report.md`, `findings.sarif`, `junit/deep-qa.xml` | plan 1 (`report.py`) |

This version delivers the web, API and security surfaces (static and dynamic), the mobile pair (plan 4) and the MCP, CLI and Telegram surfaces (plan 5), so a run does every step above for them. The LLM
surfaces of the target (garak, PyRIT, promptfoo) are plan 6. A detected surface whose skill is not installed is marked `skipped` with the reason `no surface skill in this version`, and a part that
the machine cannot run is skipped with its own reason. The report lists the dynamic scanners in their own section.
The capability check comes first: `doctor.py` runs the guard's own `doctor` under a fixed 10 second timeout like
every command it starts, so a stuck guard shows as a failed check instead of a hang.

## 1. Detect surfaces

`detect.py` reads manifests and dependency files (npm, Python, Gradle, Podfile, compose files and the
like) and names the surfaces: web framework, mobile framework (Expo, React Native, Flutter, native),
OpenAPI, GraphQL or gRPC, MCP SDK, CLI parser, Telegram framework (grammY, aiogram, telegraf,
python-telegram-bot), compose file. It never follows a symlink and skips dependency and build folders.
`--write` saves the result as `.deep-qa/cache/surfaces.json`; `--draft` implies it.

A web app may serve an MCP endpoint or its OpenAPI document from a route, which no dependency file shows. `detect.py` reads the first 16 KiB of source files (`.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.mts`, `.cts`, `.py`; at most 2000 files, never under `tests/`, `examples/`, `docs/`, `scripts/`, `tools/` and the like, never a `*.test.*` or `*.spec.*` file) for two things:
- **An MCP endpoint.** A file that has an `import`, `export ... from` or `require` line for `@modelcontextprotocol/sdk` (a mention in a comment or a string is none) and is a Next.js App Router `route.{ts,js}` file under `app/` or `src/app/`, a Pages Router file under `pages/api/`, or a file that imports `express`, `hono` or `fastify` and mounts a path (`app.post("/mcp", ...)`, `.use`, `.all`, `.route`, `url: "/mcp"`). It is the surface `mcp`, framework `mcp-route`, with the route file as evidence (signal `route:next-app`, `route:next-pages` or `route:express`, `route:hono`, `route:fastify`) and `ids.mcp_path` (the URL path: route groups `(x)` add nothing, a dynamic folder `[x]` becomes `CHANGE-ME`; with several mounts the first that names `mcp`, else the only one, else `CHANGE-ME`). The draft writes one `transport: http` target for it, with `path` from the route and `service: CHANGE-ME` and `port: CHANGE-ME` for the human to fill in; `scope validate` names the target until they do.
- **An OpenAPI document.** A route folder named like the document (`app/openapi.json/route.ts`), a Pages Router file named like it (`pages/api/openapi.json.ts`), or a line that registers it as a route (`app.get("/openapi.json", ...)`, `router.get`, `@app.route`; a client's `axios.get(...)` is none). It is the surface `api` with the evidence signal `route:openapi` and `ids.openapi_path`; the draft carries a comment that the document is fetched from the running stack at that path, never read from a file.

An MCP server or a CLI also gets a name in `ids` (`ids.mcp` from the package's own name: the npm name without its scope, the PyPI
project name or the last element of the Go module; `ids.cli` from the first script or `bin` entry), which the draft uses as the
`mcp:<name>` or `cli:<name>` target. The CLI frameworks it names are `cobra`, `urfave-cli` (v3), `clap`, `click`, `typer`,
`argcomplete`, `commander`, `yargs`, and `argparse` (a Python file that imports it, attributed to its project, only when the project declares a console entry point or the folder of the import holds
a `__main__.py`, `cli.py` or `main.py` at a package or project root; files under `tests/`, `docs/`, `scripts/`, `tools/`, `migrations/`, `bench*/` and the like, and
`setup.py`, `conftest.py`, `noxfile.py` and `manage.py`, never count); the TUI frameworks are `ink`, `bubbletea`, `ratatui` and `textual`. `detect.CLI_DISCOVERY` maps each framework to how the
CLI is explored: Cobra, argcomplete, urfave v3 and clap are asked for their own completions (`cobra-complete`, `argcomplete`,
`urfave-completion`, `clap-registration`), click, typer, argparse, commander and yargs are read from `--help` only (`help-only`), a TUI is
driven (`tui`). When one project names several, the strongest mode wins, in the order of `detect.CLI_DISCOVERY_ORDER` (`cobra-complete`, `urfave-completion`, `argcomplete`, `clap-registration`, `help-only`, `tui`; equal modes: the name that sorts first, `detect.strongest_cli_framework`); the framework name is what the CLI discovery is told (`cli_discover.py tree --framework NAME`).

## 2. Scope

The plugin drafts `scope.yml` from the surfaces found; the human edits it and saves it. Nothing above
`observe` runs without a saved scope, and only the human edits it. A scope edit ends every approval.

## 3. Environment

An ephemeral Docker Compose project for the target (`sandbox.py up --run "$RUN"`; `ports` prints where each
service answers, `reset` rebuilds it between attempts and `down` removes it), or the URL the human gave. Never a
shared dev database or a production database. Sessions and databases are reset between flows, not between the attempts of one flow, unless `pw_project.py test --reset-between` asks for it (the reset removes every tool container of the run). Ports are
published as `127.0.0.1::PORT` and the run removes only what it created.

When the engine is not on this machine, the whole run moves to a leased Docker host: the environment, the execution and the verification run there through `remote.py exec` (the steps RS1 to RS6 of the orchestrator), the run is pulled back before the report, and this server opens no port ([remote](remote.md)).

## 4. App model

A static skeleton (routes and endpoints, roles and permissions, entities from schemas and migrations,
the CLI command tree, MCP tools) reconciled with the live interface (UI crawl, screen hierarchy dumps,
`tools/list`, recursive `--help`, bot commands). Every node is marked `static`, `dynamic` or `both`.
The schema of `app-model.json` is defined by plan 2.

## 5. Flows

Entity life cycles by role, paths by role, cross-surface chains (created in the web, seen in the bot and
the API), negative and boundary variants. Every flow step refers to a node of the app model. Priority
follows risk: authorization, payments, data changes, admin.

## 6. Execution

The surface skills run the flows under the roles in `scope.yml`. Every action above `observe` goes
through `qa_guard.py run`; actions outside it (browser, device, bot) are counted with
`ledger append --event actions`. Evidence goes under `evidence/` of the run.

**One heavy scanner per run.** ZAP, Nuclei, Schemathesis, CATS and dalfox (and `dast_cmd.py replay` when it starts one of them) take an exclusive lock on `runs/<run>/scanner.lock` for the whole of their run, on every route, the sandbox included. A second heavy scanner of the same run exits 4 with `another scanner (zap, started 17:05) holds this run; wait or stop it` and starts nothing, so the explorers run them one after the other. The lock is the kernel's (`flock`): it is per run, so two runs on one machine can scan in parallel, a wrapper killed by any signal frees it, and a leftover file with no live lock is not a holder. Hurl, the role matrix and `curl` are light and never take it; a heavy scanner and a role run on one key share that key's rate limit, so read the share of `429` answers before you raise a rate. A dry run takes no lock.

## 7. Verification

A finding is accepted after it reproduces from a clean state at least 2 times out of 3 and after an
independent look at its evidence. Static-tool findings count at 1. See [findings-format](findings-format.md).
The verification of a web flow above `observe` runs `pw_project.py test --attempts 3 --reset-between` (the reset is what makes the state clean), so it runs when no heavy scanner of the run is running (it holds the run's `scanner.lock` for the whole series, so none can start meanwhile): on the refusal (exit 4) the verifier waits for the scanner to end, or reports that it could not verify from a clean state, and never verifies without the reset.
Where subagents exist, a separate verifier without access to the explorer's reasoning does the second
look; elsewhere the same agent re-reads the evidence in a second pass.

## 8. Codification

Confirmed flows and bugs become regression tests in the native places of the project's tools, on a
separate branch, and only after asking the human. Each one is logged as a `test.generated` ledger entry whose `detail` holds its `path`, and listed in the
report.

## 9. Top-up

Coverage by flow and by code, where it can be measured. New flows go where coverage stops growing. The
model joins the exploration only where the deterministic walk no longer adds anything.

## 10. Report

`report.py build` writes `report.md`, `findings.sarif` and `junit/deep-qa.xml`. The agent adds the verdict
in the user's language. The report holds the verdict, the coverage table (checked, or skipped with the
reason; a surface whose scanners all failed is `failed`, not checked; and the line that an IP-literal redirect is a residual risk), the flows by status, the origins the
browser policy blocked, one row per static scanner, one row per dynamic scanner (ZAP, Nuclei, dalfox, the role matrix; a replay shows as a replay of its scanner) with
the limits the run cannot see past, findings by severity with evidence, unconfirmed findings,
observations, generated tests, the cost and the cost per confirmed bug, and the policy counts (refusals, denied
checks, ledger state).

## Dispatching the agents

Moved here from the deep-qa skill, which keeps the short form.

In Claude Code, steps 6 to 9 of the run use the plugin's agents. Dispatch one `explorer` for web and one for api in parallel, and when
step 8 applies one for security after the web and api explorers have finished: a second start of the egress proxy would replace the
first, so the wrapper refuses it (exit 4, a lock on the run), and everything that goes through the run's egress proxy (`api_cmd.py`, `zap_cmd.py`, `nuclei_cmd.py`, `dast_cmd.py`, and the role matrix, which sends its cells through `api_cmd.py`'s Hurl run) runs one at a time per run, and a ZAP full scan changes the state that web flows share between attempts. Every heavy scanner (ZAP, Nuclei, Schemathesis, CATS, dalfox), on the sandbox route too, also holds `runs/<run>/scanner.lock`: a second one exits 4 and names the holder, so the explorers start them one after the other. The web explorer and verifier do not use the proxy. Each explorer gets `ROOT` (the project root), `RUN`, `SKILLS`, its `SURFACE` and that surface's facts (the base URL;
for api the service, its container port, the spec and the roles; for security the target `BASE`, the spec or the URL list and the
roles; for `android` or `ios` the device backend `DEVICE`, the origins the app talks to `BACKEND`, the app's id `APP_ID` and the built file `APK`). A mobile explorer starts only when
the device is up, and one at a time: a run has one device. The `mcp` explorer gets `MCP_TARGET` (`mcp:<name>`) and, after an `era_mismatch`, `ERA` (`legacy` or `modern`); the `cli` explorer gets `CLI_TARGET` (`cli:<name>`)
and, when the orchestrator knows it, `CLI_FRAMEWORK`; the `telegram` explorer gets `TG_BOT` (`bot:@<name>`), `BASE` (the app's own origin, when it has a Mini App or a webhook) and `ROLE_A` and `ROLE_B`, the roles of the two
accounts of a bound `~~tg-user` driver, when the run has one. These three use no egress proxy, so they can run beside the web and api explorers; each starts only when its server, relay or runner is ready (7a to 7c). When the explorers are done, dispatch one `verifier`
for the web flows, one for the API candidate ids, one for the `DAST-` candidate ids, one for the `MOB-` ids of the platform whose device is still up, and one each for the dynamic `MCP-`, `CLI-` and `TG-` ids, the API and `DAST-` ones one after the other (their replays use the proxy); each gets `ROOT`, `RUN`, `SKILLS`, the flow or the candidate ids
and `BASE`, the base URL its Hurl replays target (the forwarded API address from `sandbox.py ports`, or the scope's
target outside the sandbox). The verifier is told which candidates to check, never what the explorer concluded.
Dispatch the `triager` with `ROOT`, `RUN` and `SKILLS` once `static_scan.py` and `static_import.py candidates` have run, and after `mcp_lint.py scan`, `mcp_probe.py permissions`, `cli_discover.py flags` and `tg_rules.py scan` and their importers
have left the static `MCP-`, `CLI-` and `TG-` candidates.
The agents never pass `--yes`; you do, after the human's yes.
