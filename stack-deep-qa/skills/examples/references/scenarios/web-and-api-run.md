# A web and API run of Acme Corp's demo shop

Acme Corp keeps a small shop in one repository: a Next.js storefront and a REST API served by one Compose service
`web`, with its OpenAPI file at `openapi.json`. The human asks for a deep QA pass of the running app. The agent
works from the project root (the guard hook looks for `.deep-qa/` in the session's working directory), so no
`--root` is needed. Demo data only; outputs are abbreviated and `...` marks what is left out. The scope is already
saved as `.deep-qa/scope.yml` with a `sandbox-host` target for the loopback host and one role per test account,
each a `${VAR}` reference. This scenario has two confirmations from the human: the scope (step 3) and the branch
of regression tests (step 10). The tools are provisioned already.

## 1. Doctor and the provisioned tools

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/doctor.py" --save --format text
Checks
  python            ok       Python 3.12
  tools_python      ok       python3 3.12
  node              ok       node 24
  java              missing  java not found
  docker            ok       engine 29.8.2
  compose           ok       compose 2.40.3
  uv                ok       uv found
  tools             ok       all 18 provisioned tools installed
  gateway_isolation ok       internal network with an isolated gateway works (probe network removed)
  zap               ok       zap 2.17.1 image present; Firefox 128 in the image: pass --ajax for the AJAX spider
  nuclei            ok       nuclei 3.11.1 image and templates present
  dalfox            ok       dalfox 3.3.0 image present (confirms XSS candidates)
  egress            ok       squid 7.2-26.04 image present (the allow-list proxy for staging targets)
  ...
Capabilities
  web              ok           [-] node: node 24 (skill installed)
  api              ok           [-] node: node 24 (skill installed)
  security-static  ok           [-] docker available (skill installed)
  security-dynamic ok           [-] docker, the isolated scanner network and the zap, nuclei, dalfox, egress tools are ready (skill installed)
  ...
$ python3 "${CLAUDE_SKILL_DIR}/scripts/provision.py" status
web-node             ...          npm                installed ...
playwright-chromium  ...          playwright-browser installed ...
schemathesis         ...          pypi               installed ...
hurl                 ...          release            installed ...
...
```

Compose is new enough for the sandbox, `uv` is there, and every pinned tool is installed, so no `--yes` is
needed before the run. Had one been missing (`tools  warn  1 of 18 provisioned tools not installed: hurl`), the
agent would have named it and asked before `provision.py install --tool hurl --yes`.

## 2. The run

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" new-run --mode standard
{
  "run_id": "20261204-100000-abcd",
  "dir": "/tmp/acme-shop/.deep-qa/runs/20261204-100000-abcd"
}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan add --run "$RUN" --surface web --title "Check the web surface"
t01
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan add --run "$RUN" --surface api --title "Check the API surface"
t02
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" plan add --run "$RUN" --surface security --title "Scan the code"
t03
```

The directory is absolute, so an agent that changes its working directory still finds the run. The other
surfaces are not detected in this repository, so they get no task and the report says "not detected".

## 3. The human confirms the scope (first confirmation)

```console
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" scope show --format text
Scope of project acme-shop
capability level: L0
sha256: 8915c1b2...

Targets (id  kind  match  env  classes  rate  ownership-method  local):
  sandbox-host  host  127.0.0.1  local  observe,mutate,active-scan  2 rps burst 5  none  local: yes

Third parties (observe only):
  none

Roles (name: variables read):
  alice: SHOP_ALICE_USER, SHOP_ALICE_PASSWORD
  bob: SHOP_BOB_USER, SHOP_BOB_PASSWORD
```

The agent shows this to the human in the chat and asks: "Is this the scope I may test? It reaches only the
sandbox on this machine and the two test accounts." The human answers "Yes, that is the scope, go ahead." and the
agent records those words, not its own:

```console
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" scope confirm --run "$RUN" --answer "Yes, that is the scope, go ahead."
{
  "confirmed": true,
  "run_id": "20261204-100000-abcd",
  "scope_sha256": "8915c1b2..."
}
```

## 4. The sandbox

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" up --run "$RUN"
$ python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" ports --run "$RUN" --json
{
  "project": "qa-20261204-100000-abcd",
  "services": {"web": {"3000": 41873}},
  "forwarder": {...},
  "network": "..."
}
$ python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" seed --run "$RUN" --service web -- ./seed.sh --demo
```

The shop answers on a loopback port that `up` chose, through a forwarder. The web base URL and the API `BASE`
are that address for service `web`; the agent builds them from the `ports` output and never writes a port into
a file.

## 5. Model, exploration, flows

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/app_model.py" extract --src . --run "$RUN"
{"added": 31, "updated": 0, "skipped": 2}
```

In Claude Code the agent dispatches two `explorer` agents in parallel, one with `SURFACE=web` and one with
`SURFACE=api`, each with the project root, the run id and the plugin's `skills` folder
(`SKILLS="$(cd "${CLAUDE_SKILL_DIR}/.." && pwd)"`). They write flows, run the specs and the API tools behind the
guard, and leave candidates. They never pass `--yes`. Elsewhere the agent does the same work one surface after
the other.

The `api` explorer, for instance, runs one Hurl flow against the sandbox (`BASE`) and reads the tool's own folder (the tool names its folder in its output; `--dir` is always that folder, and a result tool never reads
another place):

```console
$ python3 "${CLAUDE_SKILL_DIR}/../api-qa/scripts/api_cmd.py" hurl --run "$RUN" --target "$BASE" --file flows/orders-list.hurl --role alice
$ python3 "${CLAUDE_SKILL_DIR}/../api-qa/scripts/api_results.py" candidates --run "$RUN" --tool hurl --dir ".deep-qa/runs/$RUN/api/hurl/1"
```

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/flows.py" list --run "$RUN"
checkout-coupon          failed   payment            observe   Apply a coupon at checkout
browse-catalog           passed   -                  observe   Browse the catalogue
orders-list              passed   data               mutate    List own orders over the API
admin-export             blocked  admin              mutate    Export orders as an administrator
```

`admin-export` is blocked: no administrator account is in the scope. The browser policy also blocked one
request of the web run, a POST to `https://tracker.example.com`, which the report lists below.

## 6. Static security

```console
$ python3 "${CLAUDE_SKILL_DIR}/../security-qa/scripts/static_scan.py" run --run "$RUN"
$ python3 "${CLAUDE_SKILL_DIR}/../security-qa/scripts/static_import.py" candidates --run "$RUN"
```

Opengrep ran and reported two results; Trivy was skipped because its database is not downloaded, which the
human has not agreed to. The triager rejects both Opengrep candidates (test fixtures) and decides nothing
else, so the static half adds no finding; the report shows the skipped scanner as a skipped row, not as a pass.

## 7. Verification

The agent dispatches a `verifier` with the project root, the run id, `SKILLS`, the flow `checkout-coupon` and
`BASE`. It repeats the flow three times from a clean sandbox and reads the reports into a scratch file. The
failure reproduced three times out of three, and the verifier stores the candidate by its `WEB-` id with the numbers it measured:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" add --run "$RUN" --candidate "$ID" --reproductions 3 --attempts 3 --confidence high --oracle-level 1
{"id": "DQ-5ca7aa19", "created": true}
```

The finding is the one from the [findings format](../../../deep-qa/references/findings-format.md): "Order total
shows 0.00 after a coupon is applied", severity high, reproductions 3 of 3. For an API candidate the verifier
would have used `findings.py add --run "$RUN" --candidate "$ID" --reproductions 2 --attempts 3 --confidence
medium --oracle-level 1`; the one Schemathesis candidate of this run reproduced in none of its 2 replays and is
stored that way, as an unconfirmed finding that the counts leave out.

## 8. The human agrees to the regression tests (second confirmation)

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/codify.py" plan --run "$RUN"
{
  "branch": "deep-qa/20261204-100000-abcd",
  "files": [
    {"src": "web/project/specs/browse-catalog.spec.ts", "dst": "e2e/deep-qa/specs/browse-catalog.spec.ts"},
    {"src": "web/project/deep-qa-fixture.ts", "dst": "e2e/deep-qa/deep-qa-fixture.ts"},
    {"src": "web/project/policy.ts", "dst": "e2e/deep-qa/policy.ts"},
    {"src": "api/hurl/1/in/orders-list.hurl", "dst": "tests/hurl/deep-qa/orders-list.hurl"}
  ],
  ...
}
```

A Hurl file is taken from the copy that the passing `api_cmd.py hurl` run kept under `api/hurl/<n>/in/` (never from `api/flows/`), and is
refused when that copy is missing, a link or too big; a spec is copied only against the digest note of the run that passed it.

The agent asks once: "Create the local branch `deep-qa/20261204-100000-abcd` with these 2 regression tests (and
the fixture they share)? Nothing is pushed." The human says "Yes, create it." Only then the agent passes `--yes`;
in Claude Code the guard hook asks the human a second time before the command runs:

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/codify.py" write --run "$RUN" --yes
```

The passing flows are codified, the failing `checkout-coupon` is not: a regression test for a bug that is still
there would go red in the project's own CI. The branch holds the two tests, one `test.generated` ledger entry
each, and the project's own `package.json` is untouched.

## 9. The report, the sandbox, the end

```console
$ python3 "${CLAUDE_SKILL_DIR}/scripts/report.py" build --run "$RUN" --lang en
{
  "report": ".deep-qa/runs/20261204-100000-abcd/report.md",
  "sarif": ".deep-qa/runs/20261204-100000-abcd/findings.sarif",
  "junit": ".deep-qa/runs/20261204-100000-abcd/junit/deep-qa.xml"
}
```

The tables the four new sections add to `report.md`, after the coverage table and its closing line:

```markdown
- residual risk, IP-literal redirect: the guard reads command lines, not responses, so only the browser's host-resolver rule and the sandbox network stop a redirect from an allowed host to an IP literal

## Flows

| Status | Flows |
|---|---|
| passed | 2 |
| failed | 1 |
| blocked | 1 |

## Blocked origins

| Origin | Method |
|---|---|
| https://tracker.example.com | POST |

## Static scanners

| Scanner | Status | Results | Seconds |
|---|---|---|---|
| opengrep | ran, exit 1 | 2 | 14 |
| trivy | skipped: database not downloaded | - | - |

## Dynamic scanners

none

- limit: a candidate whose request is not a GET cannot be replayed from its evidence in this version, so it is never confirmed and stays unconfirmed
```

The coverage table shows web, api and security as checked and every other surface as not run or skipped with
its reason. Under Findings the report lists DQ-5ca7aa19, and under Generated tests the two codified files
(`web: e2e/deep-qa/specs/browse-catalog.spec.ts`, `api: tests/hurl/deep-qa/orders-list.hurl`). The agent replaces
the verdict marker with a verdict in the user's language, checks the ledger, takes the sandbox down and closes the
run:

```console
$ python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" ledger verify --run "$RUN"
$ python3 "${CLAUDE_SKILL_DIR}/scripts/sandbox.py" down --run "$RUN"
$ python3 "${CLAUDE_SKILL_DIR}/scripts/state.py" end-run --run "$RUN"
```

`down` removes this run's containers, volumes and forwarder and nothing else; `end-run` marks the run ended, so
`state.py resume` finds nothing to continue.
