# Framework seams: the four bot stacks, offline

Layer 1 of the Telegram surface needs no Telegram account, no network and no relay. For each of the four frameworks the plugin generates a test file that feeds synthetic updates to the project's own bot
object in the bot's own process and records every Bot API call the bot makes (`tg_gen.py`), and runs it in the bot's own runner with `--network none` (`tg_cmd.py seams`). A pass means "none of
these checks found a problem". It is not proof that the bot is right.

## Version drift guard

Every option string below was read on 2026-12-14 from the published source of the pinned version (the wheel or the tarball, unpacked in an empty folder and never run, except in the one-off check
that is recorded in the task report). Refresh the whole table on the day a pin moves: Bot API changes every few weeks.

| What | Pinned | Source read | State |
|---|---|---|---|
| Bot API | 10.5 (2026-11-22) | core.telegram.org/bots/api | from the research of 2026-12-13 |
| grammY | 1.48.0 | `out/core/client.js`, `client.d.ts`, `out/bot.js`, `out/convenience/webhook.js` | verified |
| aiogram | 3.34.0 | `aiogram/client/telegram.py`, `client/session/base.py`, `webhook/aiohttp_server.py` | verified; Python 3.11 or later (3.12.0 itself fails to import it: a Python bug, use a later 3.12) |
| python-telegram-bot | 22.8 | `telegram/_bot.py`, `ext/_applicationbuilder.py`, `ext/_utils/webhookhandler.py`, `request/_baserequest.py` | verified |
| Telegraf | 4.16.3 (2024-02-29) | `lib/core/network/client.js`, `lib/telegraf.js`, `lib/core/network/webhook.js` | verified. **Stale**: no release for about 21 months while the Bot API moved on to 10.5, so newer fields are probably untyped |
| `grammy-emulate` | optional, never required | single author, created 2026-10-17 | not used |

## The exact options of the test environment

A generated file carries these and no other spelling. A production API root (a path with no `/test`) is refused by the generator, whether the template or a value brings it in.

| Framework | The option |
|---|---|
| grammY | `new Bot(token, { client: { environment: "test", apiRoot } })`. `apiRoot` has no trailing `/`. The URL builder puts `test/` before the method |
| Telegraf | `new Telegraf(token, { telegram: { testEnv: true, apiRoot } })`; the URL is `<apiRoot>/bot<token>/test/<method>` |
| aiogram | `from aiogram.client.telegram import TEST` is the real test environment. For a custom root: `TelegramAPIServer(base=f"{root}/bot{{token}}/test/{{method}}", file=f"{root}/file/bot{{token}}/test/{{path}}")` |
| python-telegram-bot | `ApplicationBuilder().token(t).base_url("https://api.telegram.org/bot{token}/test").base_file_url("https://api.telegram.org/file/bot{token}/test")` (a callable or a `{token}` format since 21.11) |

A bot that builds one of these with a literal root, and reads the root from no setting, cannot be pointed at the relay: see [A bot that cannot be pointed at the relay](telegram-network.md#a-bot-that-cannot-be-pointed-at-the-relay).

**Do not use `TelegramAPIServer.from_base(root)` for the test environment.** In aiogram 3.34.0 it builds `{root}/bot{token}/{method}` and `{root}/file/bot{token}/{path}`: no `/test/`, so it points at the
production shape of whatever root it is given (ruling PF-16). The generated aiogram file spells `base=` and `file=` out. The root of a generated file is `http://api.example.test`, which never resolves: the
session answers every call in process.

The project reads its own API root and token from its own variables. In the live fixture (`tests/live/fixtures/tg_bot_clean`, `tg_bot_buggy`) it is `TG_API_ROOT`: the relay's override file (`tg_relay.py up --service bot --env-name TG_API_ROOT`) sets exactly that one variable, the bot builds `TelegramAPIServer(base=root + "/bot{token}/test/{method}", file=...)` from it, and its first call reached the relay as `/bot<id>:***/test/getMe` (settled 2026-12-16, PF-16). The plugin sets no variable of its own; a project names its variable with `--env-name`.

## What the seam is, and what the project must export

| Framework | Seam | What the test records | The project exports (`--module`) |
|---|---|---|---|
| grammY | `bot.api.config.use(transformer)`, then `bot.handleUpdate(update)` with `botInfo` preset | the `(method, payload)` the transformer sees | a file that exports `bot`, or `createBot(token, { client })` returning a `Bot` |
| aiogram | a generated `RecordingSession(BaseSession)`, then `dp.feed_update(bot, update)` on a `Bot` the test builds | `method.__api_method__` and `model_dump()` of every method object | a dotted module name that exports `dp`, an aiogram `Dispatcher` (handlers must use the injected bot: `message.answer`, or a `bot` argument) |
| python-telegram-bot | a recording `BaseRequest`, then `application.process_update(update)` | the URL's method and `request_data.parameters` | a dotted module name that exports `register(application)` (preferred: the test builds the `Application` with the options above) or `application` (its request object is swapped; the private attribute `_request` is UNVERIFIED beyond 22.8) |
| Telegraf | `Telegram.prototype.callApi` stubbed (every update gets a new client, so an instance stub is never seen), then `bot.handleUpdate(update)` with `botInfo` preset | the `(method, payload)` of the stub | a file that exports `bot`, or `createBot(token, { telegram })` returning a `Telegraf` |

The aiogram sdist has a `MockedSession` in `tests/mocked_bot.py` and the wheel does not; the plugin never imports it and generates its own session.

The test sets the project's own token variable (`bot_env`, default `BOT_TOKEN`) to the fake token **before** it imports the module, so a bot that reads its token at import works. The fake token is
`111111:fake-test-token`: visibly fake, not token-shaped, low entropy. A generated test never reads a token from the environment. The one variable it reads is `QA_BOT_MODULE`.

A module that cannot be imported, or that exports none of the above, is a **contract problem**: the test fails with a message that starts with `QA-CONTRACT:` (pytest puts the exception class in front of it, and the
parser accepts that), the result keeps it as `error`, and the run is incomplete. It is never reported as a defect of the bot. A bot that prints `QA-CONTRACT:` itself can only make its own run incomplete, never a pass.

**The bot is the code under test, so its own report is not trusted beyond the oracles.** It runs in the same process as the test and can write `/scratch/out/junit.xml` itself (the scratch folder is its writable mount).
What comes back is read with `xmlsafe`, bound to the plugin's own test names (and, when the report names a file or a module, to the generated file's name: node:test names none, so there the name is all there is),
cleaned and masked, and a pass is only "no check found a problem". A project test of the same name run by a custom `RUNNER` cannot fill a missing test of ours when the report names its module.

## The cases

| Case | Tests (the id is the test name; Python tests are `test_<id with underscores>`) | What it asserts |
|---|---|---|
| `handler-smoke` | `handler-answers` | the start text is handled with no exception and the bot sends something (and the expected text, when `expect_text` is set) |
| `callback-data-length` | `callback-data-bytes` | every `callback_data` of every keyboard the bot sends for `menu_text` is 1 to 64 **bytes**: a two-byte character counts twice. No inline keyboard is a skip |
| `stars-precheckout`, `stars-successful-payment` | seven behaviours, see `stars.md` | synthetic Telegram Stars updates |
| `webhook-secret-config` | `webhook-unset-default`, `webhook-secret-enforced` | what the pinned framework does with a webhook request when no secret is configured, and when one is. It reads the framework, not the project: a failure means the pinned version changed (`class: reference` in the result) |

Values a test takes, all optional, from one JSON file (`--values`): `bot_env`, `user_id`, `other_user_id`, `username`, `start_text`, `menu_text`, `buy_text`, `expect_text`, `delivery_marker`,
`refund_text`, `payload` and `amount` (given together or not at all), `charge_id`. Each reaches the file as one literal that `json.dumps` made, at the one place of the template meant for it, and as nothing
else. A value with a control, format, surrogate, private-use, unassigned or line-separator character, one that is too long or of the wrong type, or one that names the production Bot API host, drops its case
and a note says which key and which rule.

## The webhook secret, by framework

| Framework | Setting | When it is not set | Comparison |
|---|---|---|---|
| grammY | `webhookCallback(bot, adapter, { secretToken })` | "If no token is configured, accept all requests" | a hand-written constant-time loop |
| Telegraf | `webhookCallback(path, { secretToken })`, `launch({ webhook: { secretToken } })` | no check | `safe-compare` |
| aiogram | `SimpleRequestHandler(dispatcher, bot, secret_token=...)` | `verify_secret` returns `True` | `secrets.compare_digest` |
| python-telegram-bot | `Application.run_webhook(secret_token=...)`, `Updater.start_webhook(secret_token=...)` | `if self.secret_token is not None` guards the whole check | `token != self.secret_token`, plain `!=` |

All four accept every request when no secret is configured. "Webhook without a secret" is therefore a default-configuration finding; the HTTP layer tests the project's own route for it.

## Running it

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_gen.py" --root . generate --run "$RUN" --framework grammy --case handler-smoke --case callback-data-length --out generated
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_cmd.py" --root . seams --run "$RUN" --framework grammy --service bot --module src/bot.ts
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_cmd.py" --root . seams --run "$RUN" --framework aiogram --service bot --module app.bot --source-root src --values qa-values.json
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_cmd.py" --root . seams --run "$RUN" --framework python-telegram-bot --service bot --module app.bot -- python3 -m pytest -p no:cacheprovider --junitxml=/scratch/out/junit.xml /qa/tests
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_cmd.py" --root . down --run "$RUN"
```

- The target is the bot of the confirmed scope (`bot:@name`; `--target` names it when there are several) and every run is guarded as `--class mutate` on the `telegram` surface: the code under test runs.
- `RUNNER` (after `--`) is the bot's own runner, a plain argument list held to the rules of a scope `run`. It must read `/qa/tests` and write its JUnit report to `/scratch/out/junit.xml`. Without one
  the default is `node --test` with the JUnit reporter (Node 22.18 or later runs the TypeScript files) or `python3 -m pytest --junitxml`. The image of `--service` must hold the runner (pytest for the Python
  frameworks) and the project's dependencies.
- The tests are mounted read-only at `/qa/tests` beside the project at `/project`; the scratch folder is the only writable mount. `--dry-run` prints the guard command and changes nothing.
- The result is `runs/<run>/telegram/seams/<n>/result.json`, schema `deep-qa/tg-seams@1`: per file the case, its SHA-256, the class (`bot` or `reference`) and per test an `outcome` (`pass`, `fail`, `skip`,
  `error`, `missing`), the oracle `tg_results.py` reads (`stars-*`, or `tg-seam-failure`) and the cleaned first line of the failure message. A report that is missing, unreadable, truncated or empty of our tests
  makes the run incomplete and no file passed.
- `codify.py plan` copies the files that passed into the project's own test folder (`tests/deep_qa/` for Python, `tests/deep-qa/` for TypeScript) and prints the dev dependency (pytest, or Node 22.18 or later).
  Nothing is vendored. To run a copied file the project sets `QA_BOT_MODULE` itself.

## What the live check of 2026-12-16 settled (task 20), and what stays pending

| Item | State | Answer, or why pending |
|---|---|---|
| The variable the project's aiogram fixture reads for its API root (PF-16) | settled | `TG_API_ROOT`, see above. `TelegramAPIServer.from_base(root)` builds `{root}/bot{token}/{method}` with no `/test/`, as the table says (`aiogram-api-server-urls.json`) |
| The bot's own image holds pytest and its dependencies | settled | the seam tests ran in the bot's image (`seams-aiogram-clean.json`: four tests passed; `seams-aiogram-buggy.json`: `callback-data-bytes` failed for a 78-byte button). The image was built by hash from the wheels that were pinned |
| aiogram 3.34.0 and the answer of `getMe` | **defect found and fixed** | `getMe` returns `BotFullInfo`, which requires nine flags more than the relay's fake bot and the generated aiogram test had; the bot's own `get_me` raised `ClientDecodeError` and was retried for a minute. Both now carry every required flag (`aiogram-getme-required.json`) |
| Webhook secret on aiogram 3.34.0 | settled for the pinned version | a webhook built with `secret_token` answered 401 to a request with no header and to a wrong one and 200 to the right one; built without, it answered 200 to all three (`http-clean-webhook-secret.json`, `http-buggy-webhook-secret.json`) |
| Webhook-secret probes beyond the pinned versions; python-telegram-bot's `_request` swap beyond 22.8; `block=False` handlers; PTB's public `Updater.start_webhook(secret_token=...)` (the `webhook-secret-enforced` case sets the attribute of the tornado handler and calls its private `_validate_post`, 22.8; a rename in a later version makes it a contract error, not a finding) | pending, UNVERIFIED | python-telegram-bot is not among the approved installs of this run and has no live fixture (LGPL, never shipped); the other frameworks have only the static fixtures of the rules |
| grammY, Telegraf seams run live | pending | Node bots need packages outside the approved installs; their static rules are measured (`rules.md`) |
