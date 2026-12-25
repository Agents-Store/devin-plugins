# Mini Apps under test: a stubbed Telegram client in a browser

A Mini App is a web page that Telegram opens in a WebView and hands a signed string, `initData`. Layer 3 tests it without Telegram: the plugin plays the client. A generated Playwright spec answers the
client script with a **stub**, gives the page **signed fake initData** in one of the **three launch modes**, records every method the page calls on the client, and watches where the page sends initData.
Nothing here needs a Telegram account, an `api_id` or a network beyond the app. The spec runs in the web-qa spec project, so the browser is held to the scope's origin policy like any web flow.

```bash
python3 "${CLAUDE_SKILL_DIR}/../web-qa/scripts/pw_project.py" --root . init --run "$RUN" --base https://shop.example.test
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_miniapp.py" --root . write-project --run "$RUN" --url https://shop.example.test --mode direct-link --out web/project --start-param promo-7
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_miniapp.py" --root . write-project --run "$RUN" --url https://shop.example.test --mode keyboard-button --out web/project --steps miniapp-steps.json
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_miniapp.py" --root . write-project --run "$RUN" --url https://shop.example.test --mode attachment-menu --out web/project --sdk --dry-run
python3 "${CLAUDE_SKILL_DIR}/../web-qa/scripts/pw_project.py" --root . test --run "$RUN" --flow miniapp-direct
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_miniapp.py" --root . collect --run "$RUN" --flow miniapp-direct --attempt 1
```

Register the flow as a web flow of the run whose `spec` is `specs/tg-miniapp-<mode>.spec.ts` (`flows.py add --file`); `pw_project.py test` runs it through the guard at the flow's class (`observe` for a page
that only reads, `mutate` for one that submits). `pw_project.py test` runs flows of the `web` surface only, so a Mini App flow is registered with `surface: web`. A Telegram flow of the `telegram` surface names its
own flow file, `telegram/flows/<name>.yaml` (`flows.py` accepts exactly that path for a `telegram` flow and refuses a web path), and that file is the Telethon driver's.

## What `write-project` writes

`--out` is a folder below `web/` or `telegram/` of the run (plain names, no `..`); `web/project` is the project `pw_project.py init` made. The files are written with the plugin's safe write (no link is followed,
a target that is not a regular file is refused); `--dry-run` writes nothing.

| File | What it is |
|---|---|
| `playwright.config.ts`, `deep-qa-fixture.ts`, `policy.ts`, `package.json` | the same bytes `pw_project.py init` writes: the fixture holds the browser to the scope |
| `specs/tg-miniapp-<mode>.spec.ts` | the generated spec: a fixed template with two JSON literals, `TITLE` and `CONFIG` (the URL, the launch data, the steps) |
| `specs/tg-miniapp-lib.ts` | the fixed library the spec imports: routes, init scripts, request watching, steps, the result. Scanned by `pw_project.py test` like any helper |
| `miniapp/stub-webapp.js` | the stub of `telegram-web-app.js`: `window.Telegram.WebApp` with `initData`, `initDataUnsafe`, `version`, `platform`, `ready`, `expand`, `close`, `MainButton`, `BackButton`, `onEvent`, `themeParams`, `sendData` and the usual rest |
| `miniapp/launch-env.js` | the launch environment of an SDK app: calls `mockTelegramEnv({ launchParams, onEvent, resetPostMessage })` once |
| `miniapp/tma-sdk.iife.js` | with `--sdk` only: the pinned SDK's browser build, copied from the `tma-node` install |

**A generated file is code the user runs.** A value from the scope, the run, a steps file or the app (the URL, `start_param`, `chat_type`, `chat_instance`, selectors, typed text) enters a file only inside
a JSON literal that `json.dumps` made (all ASCII, `<`, `>` and `&` escaped) at the one place of the template made for it, never as a name, an import or a path. A value with a control, format, line-separator,
surrogate, private-use or unassigned character, or one that is too long, drops the case with a note and exit 4. The substitution runs once, so `{{TITLE}}` inside a value stays text. The steps are data for the
fixed interpreter of the library, from a set of seven operations (`click`, `fill`, `press`, `expect-text`, `expect-visible`, `expect-call`, `fire`), never code.

## The stub and the launch environment

The route is registered on the page, so it answers before the context's policy route and **no request reaches telegram.org**. It matches by a predicate over the parsed URL, not a glob: the scheme is `https`, the host `telegram.org`, no port and the pathname exactly `/js/telegram-web-app.js` (the tag's query, `?65` or `?v=a/b`, does not matter). A glob would miss a query that holds a `/` and would also answer `.map` files, other hosts and an app's own `/static/telegram-web-app.js`; a copy that an app serves itself is the app's code and is not replaced: **a vendored classic script runs for real**, `initData` reaches it through the launch parameters, and its method calls are not recorded (use `--sdk` for an app built with the SDK); `telegram.org` is not added to `third_party`
(only an app that must load the real script from there would need it, and then it is not a hermetic run). The init script sets `window.__tgLaunch` (`mode`, `initData`, `version`, `platform`,
`themeParams`, `launchParams`) before any script of the page.

Both browser files record calls in `window.__tgCalls` as `{n, m, a, x?}`: a sequence number, `Object.Method` (`MainButton.show`, `openInvoice`, `sendData`, `sdk.web_app_ready`), at most four arguments and a note.
The record is bounded (500 calls, 200 characters a text, depth 3, 20 keys or items), and `window.__tgDropped` counts what did not fit. **The page chooses every byte of it: it is hostile input.** Neither file sends
anything: no `fetch`, no connection, no `postMessage`, no beacon. `window.__tgFire(event, payload)` runs the handlers the app registered, the way the client would (`mainButtonClicked`, `backButtonClicked`,
`themeChanged`, `invoiceClosed`, ...); a handler that throws stays an error of the page (the fixture's `pageerror` oracle sees it). `sendData` follows the client's own script: an empty payload or one over 4096 bytes throws
`WebAppDataInvalid`, and outside a keyboard-button launch the call is recorded with the note `ignored: not a keyboard-button launch` (a real client ignores it).

An app that moves its submit action to Telegram's main button shows no button in the page. The stub records `MainButton.setParams` and `MainButton.show` in `window.__tgCalls` and keeps the handler the app gave to `MainButton.onClick` (or to `Telegram.WebApp.onEvent('mainButtonClicked', ...)`): after checking that the recorded calls show the button visible and active, a spec presses it with `await page.evaluate(() => window.__tgFire('mainButtonClicked'))`.

## The three launch modes

The three modes are the ones that change initData (`init_data_for`, `launch_params`). The user is the demo user of `initdata.py`.

| `--mode` | initData | What an app must do |
|---|---|---|
| `direct-link` | `user`, `chat_type` (default `sender`), `chat_instance`, `start_param` when given, `auth_date`, `signature`, `hash` | read the start parameter, accept any `chat_type` |
| `attachment-menu` | the same plus `receiver` (the chat partner), `chat_type` default `private` | handle `receiver` and a private chat |
| `keyboard-button` | none: `initData` is `""`, `initDataUnsafe` is `{}`, `tgWebAppData` is left out of the launch parameters | work without a user, and use `sendData` (the only call that works) |

`--start-param`, `--chat-type` and `--chat-instance` change the first two modes only; given for `keyboard-button` they drop the case. `--platform` (default `tdesktop`) and `--client-version` (default `9.0`) set the
client the page sees.

**initData is signed locally with a fake token**, `111111:fake-miniapp-token` (`tg_miniapp.FAKE_TOKEN`: visibly fake, not token-shaped), by `initdata.sign`, and every build cross-checks it with `initdata.verify`.
Give the app under test the same fake token (its bot-token setting) for the run. `auth_date` is the time of writing: an app that checks freshness rejects it after 24 hours, so write the project again. The
`signature` field is a **placeholder** of the right shape (`FAKE_SIGNATURE`): `@tma.js/sdk` 3.3.0 refuses initData without one (checked against the real build), and only Telegram can sign it. An app that verifies
`signature` against Telegram's public key therefore rejects every locally signed string; verifying `hash` with the bot token is what this layer tests, and the live check on the test environment covers the other.

## Giving the app the fake token

The app verifies `hash` with its own bot-token setting, and the generated project signs with `tg_miniapp.FAKE_TOKEN` alone, so the app under test must hold exactly that value for the run, `111111:fake-miniapp-token`.
`sandbox.py up` can hand it to the Compose app in two ways; the value reaches every `docker compose` call of the run through the environment, never a command line, a note or `env.json` (which keeps the path of the file only).

1. **The project's Compose file reads the token as `${BOT_TOKEN}`.** Put the pair in a private file (a regular file you own, mode 0600, not a link, for example under `.deep-qa/`, which git ignores) and start the sandbox with it:

   ```bash
   (umask 077; printf 'BOT_TOKEN=111111:fake-miniapp-token\n' > .deep-qa/qa-bot.env)
   python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/sandbox.py" --root . up --run "$RUN" --env-file .deep-qa/qa-bot.env
   ```

2. **The Compose file sets the token itself.** Write a second Compose file inside the project (not committed) with an `environment:` entry for the app service, and pass both files with `--compose` (repeat the flag). With `--compose` the
   project's own file is no longer the default, so name it too:

   ```yaml
   services:
     app:
       environment:
         BOT_TOKEN: "111111:fake-miniapp-token"
   ```

   ```bash
   python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/sandbox.py" --root . up --run "$RUN" --compose compose.yaml --compose compose.qa.yaml
   ```

`sandbox.py` accepts `BOT_TOKEN` as a name and the fake token as its value (a test holds the value in this document equal to `tg_miniapp.FAKE_TOKEN`, so the two cannot drift); a name that changes how a command runs
(`PATH`, `LD_*`, `DOCKER_*`, `COMPOSE_*` and the like) is refused. A project that cannot take its token from the environment or from a Compose file cannot be logged in by this layer. Say so in the report, as
"Mini App login: not run, the app cannot take the fake token": that is neither a pass nor a finding. (Signing with the app's own test token is not supported.)

## Step 0: the `@tma.js/sdk@3.3.0` build listing, and an IIFE build

The exact pinned tarball (`npm pack @tma.js/sdk@3.3.0`, in a scratch folder; its sha512 and the one of `@tma.js/bridge@2.3.3` equal the integrity values of `assets/npm/tma-node/package-lock.json`) holds, in
`dist/`:

```text
index.cjs  index.js  index.iife.js  (each with a .map)  dts/  (types)
```

**An IIFE build exists**: `dist/index.iife.js` (90,481 bytes, no imports), which defines the global `tmajs.sdk` (`this.tmajs.sdk = function (...) {...}`) and includes `mockTelegramEnv`. It is not listed in the
package's `exports` map, so it is read by its path in the `tma-node` install (`node_modules/@tma.js/sdk/dist/index.iife.js`). Running it in a Node `vm` context with a minimal window, the launch environment
mocked the environment and `tmajs.sdk.retrieveRawInitData()` returned the initData it was given. The route to the SDK is therefore the browser build, injected with `addInitScript`: `mockTelegramEnv`
is exported for `require` and for `import`, but a spec cannot load it in Node, because `pw_project.py test` refuses `createRequire` and any import that is not the fixture, a helper under `specs/` or a Node
builtin. (The `createRequire` route that the preflight carried is closed for that reason.)

`launch-env.js` calls `mockTelegramEnv` **once**: it wraps `postMessage` on every call, hence `resetPostMessage: true`. Its `onEvent` records the method and never calls `next`, so nothing is posted to a
parent window. A page that runs the file twice still calls the SDK once. `--sdk` needs the `tma-node` install (`provision.py install --tool tma-node --yes`, the owner's yes); without it `write-project` exits
4 and names the tool, and the script installs nothing. What is injected into the page must be the pinned file, so before it copies anything the command checks that the install marker names the pinned version, reads the file below the install folder with no link on the way, and compares its size and sha256 with the `files` pin of the `tma-node` entry of `tools.lock.json` (90,481 bytes of `dist/index.iife.js`, taken from the tarball whose integrity the lockfile holds); a file that differs is exit 5 and nothing is written. An app built with the SDK needs no `telegram-web-app.js` tag; an app that has both gets both.

## What a run checks

| Check | How | Where it lands |
|---|---|---|
| initData goes to the server in a header or the body | every request is searched for the initData string and its `hash`; the place is the header name or the JSON or form field | `auth_call`: the call `tg_http.py` takes as its spec's `request` (`init_data.in`, `name`, `prefix`) for the forgery cases |
| initData in a URL | the same search finds it in a path or a query value | oracle `initdata-in-url` in `findings`: a candidate of low confidence and medium severity, which the verifier raises or drops |
| recorded method calls | `window.__tgCalls`, and `expect-call` steps assert on them | `calls`, `call_counts`; a failed `expect-call` is an assertion candidate of `pw_results.py` |
| links to other origins | every `a[href]`, `iframe[src]` and `form[action]` of the page after the steps, and every `openLink` and `openTelegramLink` call | the manual item `miniapp-foreign-origin-links` in `manual`, never a candidate |

Bot API 10.2 origin hardening (a real client refuses Mini App methods from an origin other than the original one unless the bot opts out) is not reproduced by a stub: that is why foreign links are a
manual item to read by hand. A request carrying initData to another origin is recorded with `same_origin: false` and is not the app's `auth_call`.

## The result: `runs/<run>/telegram/miniapp/<flow>-<n>.json`

`collect` reads `<project>/results/<flow>-<n>.json` (the Playwright JSON report of attempt `n`), takes the `deep-qa-miniapp` attachment of the last result, and writes the file below (`deep-qa/tg-miniapp@1`).
Everything in it comes from the page, so it is typed and bounded, every string is cleaned by `termtext` (escape sequences and hidden characters become visible `<U+XXXX>` tokens) and masked on the parsed form
(`importkit.mask_parsed`); a value of initData never appears (the `hash` and `signature` are `***`). `tg_results.py` reads these files through `importkit` and does not trust them either. A run that left no report is exit 5.

| Key | Meaning |
|---|---|
| `schema` | `deep-qa/tg-miniapp@1` |
| `tool` | `tg-miniapp`, the scanner note name |
| `flow`, `attempt` | the flow id and the attempt number |
| `mode` | `direct-link`, `attachment-menu` or `keyboard-button` |
| `sdk` | whether the SDK launch environment was used |
| `app_origin` | the origin of the app under test |
| `test_status` | the Playwright status of the test (`passed`, `failed`, `timedOut`, ...) |
| `status` | `findings`, `clean` or `incomplete` (the test did not pass or the launch environment reported an error, and nothing was found) |
| `complete` | true when the test passed and the launch environment did not fail |
| `launch` | `{platform, version, has_init_data, init_data (masked), launch_error}` |
| `calls` | at most 500 `{m, a, x?}`: the method, at most 4 arguments (text at most 200 characters, depth 3, 20 keys or items) and a note |
| `call_counts` | method to count, at most 80 methods |
| `calls_dropped` | calls that did not fit the page's own record |
| `requests_seen` | how many requests the page made |
| `init_data_requests` | at most 50 `{method, same_origin, path, where, name, prefix}` where the request carried initData in a header, a JSON or form field or a body |
| `in_url` | the same shape for initData found in a `path` or a `query` |
| `auth_call` | the first same-origin request that carried initData in a header, JSON or form field: `{method, path, in, name, prefix}`, or null |
| `findings` | at most 20 candidates of `initdata-in-url`, written as the other importers write one (`importkit.candidate`): `id` (`TG-` and 8 hex digits), `surface`, `route` (`METHOD path`), `oracle`, `signature`, `title`, `kind` `security`, `severity` `medium`, `oracle_level` 1, `confidence` `low` (the verifier raises it), `expected`, `actual`, `steps`, and `where`, `name`, `method`, `path`, `same_origin`. No `evidence`: `tg_results.py` (Task 17) copies the result below `evidence/telegram/`, adds that path as `evidence`, and calls `findings.normalize` (which refuses a dynamic security finding without evidence) |
| `manual` | `[{oracle: "miniapp-foreign-origin-links", title, origins: [{origin, via, count, telegram_own}]}]`, at most 50 origins |
| `notes` | plain sentences: the launch error, a test that did not pass |

The scanner note is `tg-miniapp` (`status` `ran` or `failed`, `results` the number of findings). The oracle names are registered in `findings.DYNAMIC_ORACLES`.

## Not verified here (state of 2026-12-16)

The live check (task 20) wrote the three Playwright projects against a plain fixture page (`tests/live/fixtures/tg_miniapp/site/index.html`, which loads `https://telegram.org/js/telegram-web-app.js` and sends initData in a header,
never in a URL) with the pinned `tma-node` install: all three modes wrote their spec and the two injected assets, `keyboard-button` with an empty initData string, the other two with a masked one, and the pinned SDK's browser build
matched the lock's size and sha256 (`miniapp-write-project.json`). The pinned `@tma.js/init-data-node` 2.0.8 gave the committed vector's hash, accepted it, and the empty `signature=` field IS part of the data-check-string (the hash
without that line is another one; `tma-init-data-node-vector.json`).

**Still pending, with the reason:** no browser ran. Playwright's Chromium is not among the approved installs of this run, and the page would need a port the owner's rule forbids opening, so these stay UNVERIFIED: that the SDK's own
boot (`init()`, `miniApp.mount()`) completes against this launch environment, which answers no Mini Apps method (it records them and replies to none; an SDK call that waits for a reply, such as `web_app_request_theme`, would wait);
that a page's own `telegram-web-app.js` tag is served by the route in Chromium (the route predicate accepts the tag's URL, checked by running it on parsed URLs, but no browser ran; Playwright passes a `URL` to a predicate); the
`request.allHeaders()` view of an `Authorization` header; and a real client opening the Mini App from a local HTTP URL on the Telegram test environment, with initData whose `signature` validates against the test key (a manual check,
not automated here). The fallback for an SDK app whose boot waits for replies is the stub path (`telegram-web-app.js` only), which is complete without them.
