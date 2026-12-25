# First run on Acme Corp's shop

Acme Corp keeps a Next.js shop, an Expo mobile app and a grammY Telegram bot in one repository. The human
asks for a deep QA pass. The agent works in the repository root, so no `--root` is needed. Outputs below are
abbreviated; commands use the paths of the `deep-qa` skill.

## 1. Initialise and detect

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" init
.deep-qa
$ python3 "${CLAUDE_SKILL_DIR}/scripts/detect.py" --draft
{
  "schema": "deep-qa/surfaces@1",
  "root": ".",
  "truncated": false,
  "surfaces": [
    {"surface": "android", "framework": "expo", "path": ".", "evidence": [{"file": "package.json", "signal": "npm:expo"}], "ids": {}},
    {"surface": "ios", "framework": "expo", "path": ".", "evidence": [{"file": "package.json", "signal": "npm:expo"}], "ids": {}},
    {"surface": "telegram", "framework": "grammy", "path": ".", "evidence": [{"file": "package.json", "signal": "npm:grammy"}], "ids": {}},
    {"surface": "web", "framework": "nextjs", "path": ".", "evidence": [{"file": "package.json", "signal": "npm:next"}], "ids": {}}
  ],
  "compose": []
}
{
  "draft": ".deep-qa/scope.draft.yml"
}
```

Detection found four surfaces from one `package.json`. The surface list is also saved as
`.deep-qa/cache/surfaces.json`, and `.deep-qa/.gitignore` keeps everything but `scope.yml` out of git.

One thing a project needs before the sandbox can run it: the app under test must never see the guard's state. A Compose service that bind-mounts the
project root (`.:<target>`) gets an empty folder over `.deep-qa` inside its container, and that needs nothing from the project. A service that is
*built* from the project root (`build: .` with a `COPY . .`) would carry `.deep-qa` in its image, so the build context needs one line in its ignore file,
`.dockerignore` (or `<Dockerfile>.dockerignore` when that exists): `.deep-qa/`, as its last line. `sandbox.py up` asks BuildKit with a probe build and exits 4 with
the exact line to add when the folder would still be in the image.

## 2. The draft scope, reviewed by the human

The agent shows the surfaces and the draft, and asks the human to review it. The draft lists local targets
only; the two app targets and the bot hold `${VAR}` placeholders:

```yaml
version: 1
project: acme-shop
capability_level: L0
lease_budget_eur: 0
third_party: []
roles: []
targets:
  - id: local-host
    kind: host
    match: localhost
    env: local
    classes: [observe, mutate, active-scan]
  - id: android-app
    kind: app
    match: ${DEEP_QA_APP_ID}
    env: local
    classes: [observe, mutate]
  - id: telegram-bot
    kind: bot
    match: ${DEEP_QA_BOT_USERNAME}
    env: local
    classes: [observe, mutate]
```

The draft also holds a `127.0.0.1` host target and an `ios-app` target, left out here for space. The agent
says: "Review `.deep-qa/scope.draft.yml`, fill in the app id and the bot name, and save it as
`.deep-qa/scope.yml`. I will not write that file myself, and until it exists I only read code and check this
machine." The human puts `com.example.shop` and `@acmeshopbot` in the placeholders and saves the file.
Then the agent validates it:

```console
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" scope validate
{
  "status": "ok",
  "errors": [],
  "targets": 5,
  "sha256": "668db0767e7123a7742038d7fe967c739182cfc9584774e68f8a43a3fb503032"
}
```

## 3. What this machine can test

This laptop has Node 24 and Git, but no Docker, no `uv` and no pinned tool yet:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/doctor.py" --save --format text
Checks
  python            ok       Python 3.12
  tools_python      ok       python3 3.12
  node              ok       node 24
  java              missing  java not found
  docker            missing  docker not found
  compose           missing  docker not found
  uv                warn     uv not found: mitmproxy, mitmproxy2swagger, mobsfscan install with it (mitmproxy needs Python 3.12; uv fetches it, else run provision.py with python3.12)
  tools             warn     18 of 18 provisioned tools not installed: web-node, playwright-chromium, ast-grep, mitmproxy2swagger, schemathesis, noir, osv-scanner, syft, trivy, zizmor and 8 more (provision.py install; DEEP_QA_TOOLS_DIR unset)
  gateway_isolation missing  docker not found
  zap               missing  docker not found
  nuclei            missing  docker not found
  dalfox            missing  docker not found
  egress            missing  docker not found
  inspector         missing  not installed: inspector 2.19.0, node 24.24.0, debian-slim trixie-slim (provision.py install --tool NAME for each; the human agrees)
  conformance       missing  not installed: conformance 0.2.0-alpha.12, node 24.24.0, debian-slim trixie-slim (provision.py install --tool NAME for each; the human agrees)
  mcp_proxy         missing  not installed: mcp-proxy 6.11.8, node 24.24.0, debian-slim trixie-slim (provision.py install --tool NAME for each; the human agrees)
  tui_test          missing  not installed: tui-test 0.1.1 (provision.py install --tool NAME for each; the human agrees)
  bats              missing  not installed: bats 1.14.0, bats-support 0.3.0, bats-assert 2.2.4, debian-slim trixie-slim (provision.py install --tool NAME for each; the human agrees)
  telethon          missing  not installed: telethon 1.46.0, python-slim 3.12-slim (provision.py install --tool NAME for each; the human agrees)
  hypothesis        missing  not installed: hypothesis 6.173.2, python-slim 3.12-slim (provision.py install --tool NAME for each; the human agrees)
  tma_node          missing  not installed: tma-node 3.3.0, node 24.24.0, debian-slim trixie-slim (provision.py install --tool NAME for each; the human agrees)
  telegram_creds    ok       TG_TEST_API_ID unset, TG_TEST_API_HASH unset, TG_TEST_BOT_TOKEN unset; for information only: the public test-DC layer is parked, and live Telegram runs through the private add-on
  kvm               missing  KVM not present
  disk              ok       245 GB free
  memory            ok       24.1 GB available
  browser_libs      ok       playwright-chromium is not installed here: no browser, so no library to check
  cpu_features      ok       the CPU has avx2, bmi1, bmi2, fma: CATS can run
  mac_ssh           missing  DEEP_QA_MAC_SSH not set
  kvm_ssh           missing  DEEP_QA_KVM_SSH not set
  scaleway          missing  keys not set
  lease_ssh_key     missing  DEEP_QA_SSH_KEY not set: a leased machine cannot be reached
  docker_host       missing  no Docker host can be rented: SCW_ACCESS_KEY, SCW_SECRET_KEY, SCW_DEFAULT_PROJECT_ID, DEEP_QA_SSH_KEY not set; no Docker host is open
  no_open_port      ok       this server opens no port: no container labelled deep-qa.* publishes one, no ssh forward of this plugin runs, no publisher record is open
  git               ok       git found
  state             ok       state folder writable
  guard             ok       guard doctor ok
  leases            ok       no leases recorded

Capabilities
  web              ok           [-] node: node 24; the Compose sandbox needs docker and compose, exploring a running target does not (skill installed)
  android          unavailable  [-] no emulator backend: local needs KVM, Java 17+; or set DEEP_QA_KVM_SSH or the Scaleway keys (skill installed)
  ios              limited      [static] iOS: static analysis only (skill installed)
  api              unavailable  [-] docker: an engine is needed, Schemathesis, CATS and Hurl run in containers (skill installed)
  mcp              limited      [-] docker: lint and probes only (the Inspector, conformance and the bridge run in containers) (skill installed)
  cli              limited      [-] no Docker (skill installed)
  telegram         limited      [-] offline layers (code rules, handlers, HTTP and seam cases, Mini App initData); a live account check goes through a driver bound to ~~tg-user (skill installed)
  security-static  unavailable  [-] docker: engine needed for the scanners (skill installed)
  security-dynamic unavailable  [-] docker: an engine is needed, every dynamic scanner runs in a container (skill installed)
```

Every surface skill is part of this version, and the doctor reports each as installed: web, API, security, mobile, MCP, CLI and Telegram.
The agent tells the human: "The API tools and the code scanners run in containers, and the sandbox for the project's
Compose app needs Docker too, which is not installed here; the web surface can still explore an app that is already running. Android cannot run (no KVM and no
Java, and no Scaleway keys to rent a machine), iOS could only be analysed statically and has no Mac, and the bot's runner, relay and code rules run in containers, so they need Docker too. The pinned tools
(`web-node`, `playwright-chromium` and the rest) are not installed either; I will download them only after your
yes, and I will not install an Android SDK or emulator images at all without it."

The human answers that Docker is not going to be installed today, so nothing is downloaded.

## 4. The run

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" new-run --mode standard
{
  "run_id": "20261203-120000-abcd",
  "dir": "/tmp/acme-shop/.deep-qa/runs/20261203-120000-abcd"
}
```

The agent adds one task per surface found (`t01` web, `t02` android, `t03` ios, `t04` telegram, `t05`
security). When the planning stage ends, it records the model that did the planning and the tokens it
spent. Planning belongs to no surface, so the entry has no `--surface` and counts against the run's
budget only; the stage of a surface is recorded the same way when that stage ends, with the surface's
own `--surface`, `--model` and `--tokens`:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan add --run "$RUN" --surface web --title "Check the web surface"
t01
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" ledger append --run "$RUN" --event model.stage --model "$MODEL" --tokens 18000
{
  "seq": 2,
  "event": "model.stage",
  "model": "example-model",
  "tokens": 18000,
  ...
}
```

Nothing can run on this machine, so each task is set to skipped with its own reason. The web, security, android and ios
surfaces have skills but lack Docker, a device or a machine to rent:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan set --run "$RUN" --task t01 --status skipped --reason "no Docker engine: the sandbox needs one"
{
  "id": "t01",
  "surface": "web",
  "title": "Check the web surface",
  "status": "skipped",
  "reason": "no Docker engine: the sandbox needs one",
  "updated_at": "2026-12-03T12:00:30Z"
}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan set --run "$RUN" --task t02 --status skipped --reason "no device: no KVM, no host and no Scaleway keys"
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan set --run "$RUN" --task t05 --status skipped --reason "docker: engine needed for the scanners"
```

Task `t03` is set like `t02` (`no device: no Mac and no machine to rent`) and `t04`, the bot, with the reason `no Docker engine: the bot's runner and the relay need one`. The run never reaches the scope confirmation, the sandbox or the
agents: those steps start once the doctor has no blocker for a surface. For the whole sequence on a machine
that has Docker, see [web-and-api-run](web-and-api-run.md).

## 5. The report

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/report.py" build --run "$RUN" --lang en
{
  "report": ".deep-qa/runs/20261203-120000-abcd/report.md",
  "sarif": ".deep-qa/runs/20261203-120000-abcd/findings.sarif",
  "junit": ".deep-qa/runs/20261203-120000-abcd/junit/deep-qa.xml"
}
```

The top of `report.md`. The first line under the title is the verdict marker, which the agent replaces with
a verdict in the user's language:

```markdown
# Deep QA report 20261203-120000-abcd

<!-- verdict: written by the agent in the user's language -->
Confirmed: none. Observations: 0. Checked: none. Not done: web, android, ios, telegram, security.

## Coverage

| Surface | Detected | Capability | Status | Reason |
|---|---|---|---|---|
| web | yes | ok | skipped | no Docker engine: the sandbox needs one |
| android | yes | unavailable | skipped | no device: no KVM, no host and no Scaleway keys |
| ios | yes | limited | skipped | no device: no Mac and no machine to rent |
| api | no | ok | not run | not detected |
| mcp | no | ok | not run | not detected |
| cli | no | limited | not run | not detected |
| telegram | yes | limited | skipped | no Docker engine: the bot's runner and the relay need one |
| security | yes | unavailable | skipped | docker: engine needed for the scanners |

- residual risk, IP-literal redirect: the guard reads command lines, not responses, so only the browser's host-resolver rule and the sandbox network stop a redirect from an allowed host to an IP literal

## Flows

none

## Blocked origins

none

## Static scanners

none

## Dynamic scanners

none

- limit: a candidate whose request is not a GET cannot be replayed from its evidence in this version, so it is never confirmed and stays unconfirmed
```

The coverage table is the point of this run: nothing was tested, and the report says so surface by
surface, with the reason each time, instead of showing an empty list of findings. The agent writes a verdict
such as "Nothing was tested: this machine has no Docker, which the web sandbox and the code scanners need, and the
bot's runner and the relay need it as well. Detection and the scope are in place; install Docker and run
again." Then it checks the ledger and closes the run:

```console
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" ledger verify --run "$RUN"
{
  "ok": true,
  "entries": 2,
  "bad_seq": null,
  "message": "chain intact"
}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" end-run --run "$RUN"
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" resume
```

`resume` prints nothing and exits 1: there is no unfinished run. Had the session stopped at step 4,
`resume` would have printed `20261203-120000-abcd` and the agent would have continued from `plan show`.
