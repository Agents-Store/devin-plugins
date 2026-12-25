# Flows and specs

A flow is one user journey in the run's `flows.json`; a spec is its Playwright code in
`.deep-qa/runs/<run>/web/project/specs/<flow>.spec.ts`. One flow, one role, one spec.

## Choosing and ordering flows

Plan in this order, because a bug here costs the most: `auth` (sign-up, log-in, reset, log-out, a second factor),
`payment`, `data` (create, edit, delete, import, export, file upload), `admin`, then everything else, then the
read-only pages. A flow without a risk goes last. `flows.py list --run "$RUN" --status planned --json` lists them
highest risk first. The flow's `class` is the lowest guard class its steps need (`observe` when it only reads, else
`mutate`). Add it with steps that name nodes of the app model:

Write this object to `.deep-qa/runs/<run>/explore/checkout.flow.json` with the Write tool (never as an argument: its text comes
from the page), then add it by file:

```json
{"id": "checkout", "surface": "web", "role": "buyer", "risk": ["payment"], "class": "mutate", "title": "Buyer pays an order", "steps": [{"node": "web:/checkout", "action": "pay", "data": null}]}
```

```bash
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/flows.py" --root "$ROOT" add --run "$RUN" --file "$FLOW_FILE"
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/flows.py" --root "$ROOT" list --run "$RUN" --status planned --json
```

Set the spec with `--spec specs/<flow>.spec.ts`: the path is relative to `web/project/`, and when the flow names no
spec `pw_project.py test` uses `specs/<flow>.spec.ts`. A spec path that does not start with `specs/` is refused.

## What a spec may not contain

`pw_project.py test` reads the spec and every helper it imports, and refuses (exit 2, naming the token) a spec that reaches around the browser policy. The rules, so that a spec is written right the first time:

- **Imports are the deep-qa fixture only.** `import { test, expect } from '../deep-qa-fixture'` (the fixture sits in the project's top folder), a relative path that stays inside `specs/`, and a Node builtin that cannot open a connection or start a process
  (`node:crypto`, `node:path`). A package import (`@faker-js/faker`, `playwright`, `@playwright/test`) is refused, and so are the networking builtins (`http`, `https`, `net`, `child_process`, ...).
- **No `request` fixture** (and no `.request` property, no destructured `request`, `browser` or `playwright`): a spec drives the app through the `page`, never by an API call of its own. To make an object through the API, use `api_cmd.py hurl`.
- **No `newContext`, `launch`, `launchPersistentContext` or `connectOverCDP`**: the run's one browser context carries the guard's routes. Another role is another flow.
- **No Node-side network or code escape:** `fetch(`, `XMLHttpRequest` and `new WebSocket(` are allowed only inside the first argument of `page.evaluate` (which runs in the page); `process` is allowed only as `process.env`; `eval`, `Function`, `module`, `createRequire`,
  `getBuiltinModule`, `binding` and `import.meta` are refused. So are `require` and `fetch` used as a value (`const r = require`, `(0, require)(...)`, `[fetch][0](...)`), a computed member of `globalThis` or `global` (`globalThis['proc' + 'ess']`) or either of them taken as a value, and the whole-module forms of `fs`, `child_process`, `net`, `http`, `https`, `dgram`, `worker_threads` and `vm`: `import * as fs from 'node:fs'`, `import fs from 'node:fs'`, `require('fs')` and `import('node:fs')`. Name what you need instead: `import { readFileSync } from 'node:fs'`.
- **Nothing outside the spec project's own places.** Before every `test` the project must be the one `init` made: `playwright.config.ts`, `deep-qa-fixture.ts`, `policy.ts` and `package.json` must equal the plugin's copies (compared by SHA-256), `node_modules` must be the link `init` made to the provisioned install, `specs/` holds no link, and the project folder holds nothing but `specs/`, `results/`, `test-results/`, `heal/` and those files. The command refuses (exit 2) and names the file; `pw_project.py init` restores the copied files, and anything else you remove. Edit the config or the fixture in the plugin, never in a run's project.

### What the spec runs as

The scan above is a lint for honest mistakes, not a boundary. A name built at run time (`page['req' + 'uest']`, `globalThis[name]`) is not seen by a scanner that reads code, so a spec that wants to can still start a process, read or write a file or send a request from Node. A spec runs as Node on the controller host, as the user who runs `pw_project.py`, and Playwright loads it in-process. What the plugin does limit is what that Node can read: the spec child gets only `PATH`, a fresh `HOME` under the run's `web/home/`, `LANG`, `LC_ALL`, `TZ`, `PLAYWRIGHT_BROWSERS_PATH`, the four `DEEP_QA_*` names a spec reads (`DEEP_QA_POLICY`, `DEEP_QA_BASE_URL`, `DEEP_QA_ACTION_TIMEOUT_MS`, `DEEP_QA_MAIL_LINK_FILE`), every `DEEP_QA_DATA_*` variable (the one prefix an id or a path is handed over under) and the variables `scope.yml` references by `${VAR}`, as the file stands on disk: on Claude Code the guard hook asks the human before any change to `scope.yml`, and on other agents nothing asks. A name that only a flow's steps carry reaches nothing: the flows are written by the agent, and a name taken from them would let the agent widen what a spec can read. The other `DEEP_QA_*` names of the controller (`DEEP_QA_LEASE*`, `DEEP_QA_KVM_SSH`, `DEEP_QA_MAC_SSH`, `DEEP_QA_MAC_SUDO_PASSWORD`, `DEEP_QA_SSH_KEY`, the role passwords the plugin's own tools read, and any name added later) are withheld. Nothing else of the controller's environment (cloud keys, tokens, other roles' passwords) reaches it. Before every `test` the scan writes one ledger note on the web surface that lists the SHA-256 of the spec and of every helper it read (`{"spec_files": {"specs/<flow>.spec.ts": "<hex>"}}`), so a later change shows. A target you do not trust (an app of unknown origin, a repository whose text steers the explorer) is not tested from the controller host: run the session on a rented Docker host and test it there ([remote](../../deep-qa/references/remote.md)).

## Roles and credentials

The scope's `roles` name test accounts by `${VAR}` references, and a spec holds only the variable name:

```ts
const email = process.env.QA_BUYER_EMAIL!;
const password = process.env.QA_BUYER_PASSWORD!;
```

`pw_project.py test` gives the spec an allow-listed environment (see [What the spec runs as](#what-the-spec-runs-as)): the variables `scope.yml` names as `${VAR}` (the roles' and the targets'; a name that only an ownership token holds does not) reach it, as the file stands on disk and whether or not the human confirmed it, so they must be set where the agent runs; a `${VAR}` written only in a flow's step data does not. Any other variable of the controller is absent from `process.env` in the spec.
A spec never prints, attaches or asserts on a credential, and never calls `context.storageState()` or writes a state file:
it logs in with the form every time, in a helper under `specs/` if several flows need it. Another role is another flow
(and another context): never reuse one role's session for another.

## The first spec: a smoke check

After `sandbox.py up` and `seed`, run one small flow before the real ones, so that a sandbox that did not start, or a seed that did not take, is found in seconds and not after nine failed flows. It needs no new access: it is an ordinary `observe` or `mutate` flow (one sign-in per role, so it spends the sign-in budget below by one, and runs with `--attempts 1`) that checks that the sign-in page answers and that each role sees its seeded content:

```ts
// specs/smoke.spec.ts
import { test, expect } from '../deep-qa-fixture';

test('the sign-in page answers and the buyer sees the seeded order', async ({ page }) => {
  await page.goto('/login');
  await expect(page.getByRole('button', { name: 'Sign in' })).toBeVisible();
  await page.getByLabel('Email').fill(process.env.QA_BUYER_EMAIL!);
  await page.getByLabel('Password').fill(process.env.QA_BUYER_PASSWORD!);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await expect(page.getByTestId('order-row').first()).toBeVisible();      // seeded content of this role
});
```

Write one such `test` per role as a flow of its own (`smoke-buyer`, `smoke-admin`); a failure here is a sandbox or seed problem (`sandbox.py logs`, `seed --verify`), not an application finding.

## The sign-in budget

An app that limits sign-ins (a rate limiter, a lock-out after a few failures) counts every sign-in of every attempt: the number of `test` blocks that sign in, times `--attempts`, is the number of sign-ins a call makes. `--attempts N` signs in N times per `test` block, so a flow with three blocks and the default three attempts signs in nine times. Stay inside the limit:

- **Keep a whole flow in one `test`** and sign in once at its start; do not split one role's steps over several `test` blocks, each of which signs in again.
- **Never copy a session from one test or role to another** (`storageState` is refused): a copied session is a second sign-in by another route, and it hides the very bug of a session that does not carry over.
- Run a flow that signs in with `--attempts 1`, and raise the attempts only when the flow needs a reproduction and the limit allows it: a sign-in limit is met by one `test` per flow and few attempts.
- **Raise nothing without the human.** If the limit still stops the run, the fix is the sandbox's own setting (the app's limit in the sandbox's Compose environment, for example), asked of the human and never written into `scope.yml`; a spec never tries to get around a limiter (no waiting loops, no other address, no second account of the same role).

## A second role

The spec policy refuses `browser.newContext()`, `newContext(`, `launch(` and the `request` fixture (`page.request`, `context.request`): the run has one browser context and the policy routes it. So a second role is **another flow with its own spec**: `buyer-orders` signs in as the buyer, `admin-orders` signs in as the admin, each in one `test`. A check that spans both roles ("the admin sees what the buyer created") is two flows run in order, with the id handed over as below; do not try to hold two sessions in one test. To switch role inside one test, `await context.clearCookies()` and sign in again through the form: it costs a sign-in of the budget above and is the exception, not the pattern.

```ts
// specs/admin-orders.spec.ts: the admin reads the order the buyer flow made
import { test, expect } from '../deep-qa-fixture';

test('admin sees the buyer order', async ({ page }) => {
  await page.goto('/login');
  await page.getByLabel('Email').fill(process.env.QA_ADMIN_EMAIL!);
  await page.getByLabel('Password').fill(process.env.QA_ADMIN_PASSWORD!);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.goto('/admin/orders/' + process.env.DEEP_QA_DATA_ORDER_ID!);
  await expect(page.getByTestId('order-status')).toHaveText('Paid');
});
```

An anonymous flow or a sweep that visits pages without signing in (the unauthenticated pages, a link check, the accessibility scan of the public pages) uses the role name `anonymous` and any one node of the model as its step: `flows.py add` needs a role and at least one node, and the role `anonymous` signs nothing in.

## Handing an id from one flow to the next

A spec cannot call the API or read another flow's result, so the id of an object that flow A made reaches flow B by the orchestrator. After the buyer flow, read the id it made (from the spec's own `console.log` or an `expect` message in its log, `pw_results.py console`, or the sandbox's seed), then run the next flow with the id in the environment of the call:

```bash
export DEEP_QA_DATA_ORDER_ID="$ORDER_ID"
python3 "${CLAUDE_SKILL_DIR}/scripts/pw_project.py" --root "$ROOT" test --run "$RUN" --flow admin-orders --attempts 1
```

`DEEP_QA_DATA_*` variables of the call reach the spec (`pw_project.py test` builds the spec's environment from an allow-list: [What the spec runs as](#what-the-spec-runs-as); any other `DEEP_QA_*` name, such as `DEEP_QA_ORDER_ID`, does not), so the spec reads `process.env.DEEP_QA_DATA_ORDER_ID`. An id is not a secret, but it belongs to this run: never commit it, and never write it into the spec as a literal that outlives the run. Without the environment, write the literal id into the second spec for this run only.

## One-time codes

A spec does not call `totp.py` or `sandbox.py mail` (the scan refuses a process or a request from Node, and a spec that got around it would be outside the plugin's rules), so it computes or reads what it needs.

- **TOTP**: compute the code inside the spec with `node:crypto` from the secret variable (a helper such as the one below,
  which gives the same code as `totp.py code --secret-env NAME`; compare them once for the account in question). During
  exploration, type the code that `python3 ".../totp.py" code --secret-env NAME` prints.
- **Mail codes and links**: `sandbox.py mail --run "$RUN" --to ADDRESS` reads the newest message of the sandbox's
  Mailpit, which helps while exploring; a spec cannot do it. Prefer a seeded, verified test account
  (`sandbox.py seed`) so that the flow needs no mail. When the flow must follow a mailed link (a verification or
  a reset link), the orchestrator saves it for the spec: `sandbox.py mail --run "$RUN" --to ADDRESS --save-link "$RUN_DIR/web/links/verify.txt"`
  writes one line, the URL, to a new file inside the run folder (it refuses an existing file and a link whose host is not a service of the run). Pass that
  path to the spec in an environment variable (`DEEP_QA_MAIL_LINK_FILE`), and read the file **at test time**, after the
  mail was sent: `readFileSync(process.env.DEEP_QA_MAIL_LINK_FILE!, 'utf8').trim()` with `readFileSync` from `node:fs`,
  then `await page.goto(link)`. The link is a one-time credential: never write it into a spec or commit the file.

```ts
import { createHmac } from 'node:crypto';

// RFC 6238, SHA-1, 6 digits, 30 s
export function totp(secretVar: string, at: number = Date.now()): string {
  const secret = process.env[secretVar];
  if (!secret) throw new Error(secretVar + ' is not set');
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';
  let bits = '';
  for (const c of secret.replace(/[\s=-]/g, '').toUpperCase()) bits += alphabet.indexOf(c).toString(2).padStart(5, '0');
  const key = Buffer.from(bits.match(/.{8}/g)!.map((b) => parseInt(b, 2)));
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(at / 30000)));
  const mac = createHmac('sha1', key).update(counter).digest();
  const offset = mac[mac.length - 1] & 15;
  return String((mac.readUInt32BE(offset) & 0x7fffffff) % 1000000).padStart(6, '0');
}
```

## What a spec may and may not do

The fixture `../deep-qa-fixture` wraps Playwright: it routes every request through the browser policy, closes WebSockets
outside the scope, blocks service workers, and records page errors, 5xx responses and failed requests. So:

- Import `test`, `expect` and `checkA11y` only from `../deep-qa-fixture`, and use only the fixture's `page` and `context`.
  Taking `request`, `browser` or `playwright` from the test arguments, `page.request`, `context.request`,
  `newContext(`, `launch(`, `connectOverCDP(`, a package import (`@playwright/test` included), a network or process
  builtin (`http`, `https`, `net`, `tls`, `dns`, `child_process`, `worker_threads`, ...), a dynamic `require(` or
  `import(`, or Node's `fetch`, `XMLHttpRequest` or `new WebSocket(` outside a `page.evaluate`-style argument is refused
  by `pw_project.py test` (exit 2, naming the file and the token) before anything runs, and the fixture also denies API
  requests at run time. The scan reads code with comments and strings skipped; it is not a parser, so a name built at
  run time is not seen, and the fixture and the resolver rule are the other layers. It covers the spec and every
  helper under `specs/`.
- Specs never save `storageState`.
- A control inside a closed `<details>` (or a collapsed accordion) is hidden, so an action on it waits for visibility until the test timeout and the spec looks hung: click its `<summary>` by its text, assert it is open, then act.
- Use user-facing locators first: `getByRole`, `getByLabel`, `getByText`, `getByTestId`. Never a fixed sleep as a fix.
- Write each locator inline at the action (`await page.getByRole('button', { name: 'Pay' }).click()`, codegen style), not in a
  variable, a page-object field or a helper argument: `heal_check.py` lets a heal change only a locator that an action is
  called on directly, so a locator kept elsewhere cannot be healed (the heal is refused and becomes a candidate). Do not
  rename `expect` (`import { expect as e }`, destructuring, `expect.configure`): such a spec is refused whole.
- End with an `expect` that states the outcome the user cares about (the order is paid, the row is gone). Run
  `checkA11y(page)` on the key pages; it attaches `deep-qa-axe` and throws `axe canary failed` when the scan did not run.
- Keep a flow independent: it creates its own data and does not rely on another flow's leftovers.

```ts
import { test, expect, checkA11y } from '../deep-qa-fixture';

test('buyer pays an order', async ({ page }) => {
  await page.goto('/login');
  await page.getByLabel('Email').fill(process.env.QA_BUYER_EMAIL!);
  await page.getByLabel('Password').fill(process.env.QA_BUYER_PASSWORD!);
  await page.getByRole('button', { name: 'Sign in' }).click();
  await page.goto('/checkout');
  await checkA11y(page);
  await page.getByRole('button', { name: 'Pay' }).click();
  await expect(page.getByTestId('order-status')).toHaveText('Paid');
});
```

## Running

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/pw_project.py" --root "$ROOT" test --run "$RUN" --flow checkout --attempts 3
```

`test` refuses (exit 2) a spec that breaks the rules above, then runs the spec up to `--attempts` times (at most 10)
through `qa_guard.py run` at the flow's class, with `DEEP_QA_POLICY`, `DEEP_QA_BASE_URL` and the JSON report path in the
environment. Reports are `project/results/<flow>-<n>.json` and logs `<flow>-<n>.log`; screenshots of failures
are in `project/test-results/`. The exit code is the verdict when the attempts ran: 0 when every attempt passed, 1 when at least one
failed (the `verdict:` line on stderr names them; stdout is the same JSON in both cases); 3, 4 and 125 come from the guard
and stop the loop (3: it asks for an approval, 4: denied, 125: it did not start); 4 is also a missing tool, a base URL
outside the scope or a failed `sandbox.py reset`; 5 is bad state. The attempts of a flow above `observe` share the sandbox's
state, and `test` warns "attempts share state": the reproduction count means less, and nothing resets the sandbox by itself.
`--attempts N --reset-between` runs `sandbox.py reset` before every attempt after the first of the call so each starts from the same state;
the reset removes every tool container of the run (the orchestrator owns them), so it needs a run in which no scanner is
running (while a heavy scanner holds `scanner.lock` it refuses with exit 4, names the holder and changes nothing; otherwise it holds the lock itself from before the first reset to the last attempt, released on every exit path, so a scanner cannot start meanwhile), and it needs a sandbox (without one it says so and the attempts share state). Afterwards `flows.py set --status planned|running|passed|failed|blocked|skipped --result "..."` records the outcome: the result is a finding id, or `spec defect: <short reason>` when the spec was wrong (a locator that never matched, a step the page does not have): set the status of such a flow to `blocked`, so the report counts it under blocked and the flow is not counted as passed or as an application failure. Name flows for what they do (`checkout`, `admin-orders`); do not prefix them with `web-`, because the surface is a field of the flow and the id is also the spec's file name.

**Attempt numbers and replays.** The attempts are numbered after the newest result of the flow: a second `test --attempts 1` of the same flow writes `results/<flow>-<n+1>.json`, its `.log` and `test-results/<flow>-<n+1>/`, and never overwrites the first, so the reproductions of a flow that changes state can be merged. Read them with `pw_results.py candidates --report "$REPORT1" "$REPORT2"`, naming the `report` paths that `test` printed: both calls for a replay, only the call that ran the healed spec after a heal. Never use a glob such as `results/"$FLOW"-*.json`: it also reads every earlier attempt, so the reproductions are counted twice and stale heal items and assertion candidates come back. `--first-attempt N` (1 to 99) names the first number instead; a number that already has a result is refused with exit 2. `pw_results.py console --run "$RUN" --flow "$FLOW"` prints the log of the newest attempt, masked and bounded.

**Timeouts.** Playwright gives a test 30 seconds. `pw_project.py test --timeout SECONDS` (1 to 1800) raises it for the run, and `test.setTimeout(ms)` inside the spec raises it for one test; without either, nothing is passed and the 30 s stay. The project's config also gives every action (a click, a fill) its own limit of 10 seconds, so a click on an element that is not there fails after 10 s, not after the whole test: set `DEEP_QA_ACTION_TIMEOUT_MS` (a positive integer, in milliseconds) in the environment of the call to change it; anything else is ignored. A control inside a collapsed `<details>` or a closed menu is hidden, and a click on a hidden element waits until the timeout: open the container first (`await page.getByText('More options').click()`), then act on the control. What the message means: `Timeout 10000ms exceeded ... waiting for locator(...)` is a locator that matched nothing visible and actionable: `pw_results.py` files it as a heal item (reason `locator-timeout`, see [healing](healing.md)), not as a bug; `Test timeout of 30000ms exceeded` without a locator is `other` (the test as a whole was too slow: raise `--timeout` only after you know why).
