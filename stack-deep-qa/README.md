# stack-deep-qa (Devin plugin)

Deep autonomous QA and security testing of an application: web, Android, APIs and security, iOS (simulator when a Mac is available, static otherwise), MCP servers, command-line and terminal programs, and Telegram bots (their offline layers, with Mini Apps). Derives user flows from the code and the live interface, runs them as a user would, tests security inside a human-written scope, and leaves plain regression tests behind. Heavy work runs in a remote session on a leased Docker host. Open-source engines; every action above observing is checked, rate-limited and logged by a stdlib guard.

## Install

Copy this directory's contents into your Devin plugin directory. The manifest (`.devin-plugin/plugin.json`) is metadata only — Devin discovers `skills/` from disk, not from a manifest pointer.

## Skills (10)

- `api-qa` — API QA of the run's sandbox or a staging host: finds or makes an OpenAPI spec, runs Schemathesis and CATS, writes and runs Hurl flows (login, then the calls that need it), turns output into finding candidates. Use for 'fuzz my API', 'script a login flow in Hurl', 'test BOLA between two roles'.
- `cli-qa` — Command-line and terminal-UI surface of a deep QA run: finds every command and flag (--help, completion: cobra, click, clap), runs it in a sandbox, fuzzes it for crashes and hangs, drives full-screen programs, writes bats tests. Use for 'test my CLI', 'fuzz my console tool', 'test my TUI'.
- `deep-qa` — Deep QA and security testing of a whole application across web, Android, iOS, APIs, MCP servers, CLIs and Telegram bots, also when one request names two or more of them (a shop, its app, its API). Use for 'run a deep QA pass', 'test my app end to end', 'find bugs before release'.
- `examples` — Worked examples of deep QA runs with stack-deep-qa, from detection to the report and through a production approval. Use for 'show an example deep QA run', 'what does a deep QA report look like', 'how do approvals work in deep QA'.
- `mcp-qa` — MCP server surface of a deep QA run: lists what the server offers, lints tool descriptions for tool poisoning and rug pulls, checks tool permissions, probes tools, runs the conformance suite. Use for 'test my MCP server', 'check my MCP tool permissions', 'run MCP conformance'.
- `mobile-qa` — Mobile surface of a deep QA run: an Android emulator on a KVM machine or an iOS simulator. Runs Maestro flows and Monkey, takes screenshots and the view hierarchy, reads the app statically (MobSF, mobsfscan), captures its API. Use for 'test my Android app', 'test my iOS app', 'start the emulator'.
- `qa-guard` — Gatekeeper of a deep QA run. Checks each test action against the human-written scope, runs scanners rate-limited, records approvals the human gives and the backoff after a 429 or a Telegram flood wait. Use for 'is this host in scope', 'approve this step on production', 'verify the QA ledger'.
- `security-qa` — Security scanning for a deep QA run: static scanners over code, dependencies, secrets and CI workflows (Opengrep, OSV-Scanner, Trivy, Betterleaks, TruffleHog, zizmor), plus ZAP and Nuclei on a live target. Use for 'scan for known CVEs in dependencies', 'run ZAP', 'find leaked secrets'.
- `telegram-qa` — Telegram bot surface of a deep QA run, through its offline layers: handler tests, Mini App initData and webhook checks, bot code rules; live checks go through a driver bound to ~~tg-user. Use for 'test my Telegram bot', 'check my Mini App initData', 'check the webhook secret'.
- `web-qa` — Browser QA of a web app: explores it with playwright-cli under the guard, writes and runs Playwright tests for a flow, turns failures into finding candidates, heals broken locators. Use for 'test my web app in a browser', 'explore the UI', 'write Playwright tests for my login flow'.

## Not carried over

- 3 agent(s) — Devin plugins do not support agents
- hooks — Devin plugins do not support hooks

## Source

Canonical: https://github.com/agents-store/claude-public-plugins/tree/main/plugins/stack-deep-qa
