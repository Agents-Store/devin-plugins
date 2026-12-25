# A Telegram run of Acme Corp's shop bot

Acme Corp's repository also holds a Telegram bot, `@acme_shop_bot`, written with aiogram, and a Mini App on `https://shop.example.test` that the bot opens. The human asks for a deep QA pass of the bot. The agent works
from the project root. Demo data only; outputs are abbreviated, `...` marks what is left out. The run `20261214-110000-abcd` is already created, the scope is saved and confirmed, and the sandbox is up. This machine has no
live Telegram account, and the public plugin makes none: Telegram's test DCs are closed to new accounts, so the layer that needs an account is skipped with that reason unless the user binds a `~~tg-user` driver. Paths are relative to the project.

## 1. The scope names the bot and the app

```yaml
version: 1
project: acme-shop
targets:
  - id: shop-bot
    kind: bot
    match: ${DEEP_QA_BOT_USERNAME}
    env: local
    classes: [observe, mutate, active-scan]
  - id: shop-app
    kind: url
    match: https://shop.example.test
    env: local
    classes: [observe, mutate, active-scan]
```

`env: local` is the Telegram test environment. A bot target with any other `env` is production, and the public core refuses to send to it.

## 2. The code, then the handlers, offline

```console
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_rules.py" --root . scan --run "$RUN" --source src
...
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_cmd.py" --root . seams --run "$RUN" --framework aiogram --service bot --module app.bot --source-root src
...
```

`scan` ran R1 to R7 in the pinned ast-grep with no network: R6 found a `callback_data` built from two values (a formula, not a length, confidence low) and nothing else. `seams` generated the test files from fixed
templates and ran them in the bot's own image with `--network none`: `handler-smoke` and the Stars cases passed, and `callback-data-bytes` failed for a 78-byte button. A pass means no check found a problem; it is not proof.

## 3. initData and the webhook, through the record relay

```console
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_relay.py" --root . up --run "$RUN" --mode record --service bot --env-name TG_API_ROOT
...
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_http.py" --root . run --run "$RUN" --target bot:@acme_shop_bot --url https://shop.example.test/ --case initdata-replay
...
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_http.py" --root . run --run "$RUN" --target bot:@acme_shop_bot --url https://shop.example.test/ --case webhook-secret
...
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_relay.py" --root . down --run "$RUN"
...
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_http.py" --root . judge --run "$RUN"
...
```

The record relay is a fake Bot API: no outbound network, every call the bot makes is appended to `recorded.jsonl`. The replay case accepted a 30-day-old signed string, so `auth-date-unchecked` is a candidate (high). The
webhook case ended `pending_log`, because the log is complete only once the relay has closed it; after `down`, `judge` read the closed log, found a side effect for the request with no secret header, and made a
`webhook-no-secret` candidate. A log that was absent or never closed would have kept the case `pending_log`, never clean. The signed strings stayed out of every result: `hash=***`.

## 4. The account layer is skipped, and the Mini App browser run is pending

The agent did not run the accounts layer: it is parked (Telegram's test DCs are closed to new accounts) and no `~~tg-user` driver is bound, so the layer is a skipped task with that reason, and the report says
"parked", never "passed". The Mini App projects were written (`tg_miniapp.py write-project`, three launch modes), but no browser ran on this machine, so the SDK boot and the stub routing are listed as UNVERIFIED too.

## 5. Candidates, the report, then the purge

```console
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_results.py" --root . candidates --run "$RUN" --dir ".deep-qa/runs/20261214-110000-abcd/telegram"
...
$ python3 "${CLAUDE_SKILL_DIR}/../telegram-qa/scripts/tg_purge.py" --root . purge --run "$RUN"
...
```

The verifier repeated the two HTTP cases twice and counted the reproductions itself; the seam failure was reproduced twice too. The report was built first. `purge` then removed the transcript, the operation results and
the message text of unconfirmed evidence, and kept the evidence of the confirmed findings. A failed removal would have exited 5.
