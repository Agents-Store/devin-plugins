# Telegram security cases over HTTP: initData and the webhook secret

Four cases need no Telegram at all: the plugin signs a Mini App `initData` string itself (`scripts/initdata.py`) with the test bot's token and sends it to the app's own endpoints, and it posts synthetic
`Update` objects to the webhook route. `scripts/tg_http.py run` is class `active-scan` and goes through the guard like every other action on a target: the bot must be a `bot` target and the URL a `url`
target of the confirmed scope, and both need `active-scan` in their `classes`. Nothing here talks to `api.telegram.org`.

`run` builds the guard command and the guard starts `tg_http.py exec`, the process that sends. `exec` reads as `active-scan` to the guard's reader and the hook in every form (`python3 tg_http.py exec`, `-m tg_http`,
`-mtg_http`, `-Im tg_http`, `-m scripts.tg_http`, `uv run --module scripts.tg_http`, inside `bash -c` and over `ssh`): a hand start is denied, and the gate refuses it at a lower class. A hand start also asks the
guard's own judge (`qa_guard.Judge`, read-only) before it sends anything: the bot and the URL target must allow `active-scan`, the human must have confirmed this scope for this run, and a production target needs
the approval of the flow (`--flow`, which `run` hands to both the guard and the child). A refusal is exit 4 with nothing sent.

The case keeps the scope's pace whole (one request every `1 / rps` seconds, and never slower than one a minute: the scope's own floor). `run` sizes the guard's `--timeout` from it: the default is the worst case
(the waits, every request at its 20-second deadline, the webhook's settle time, the guard's own 30 seconds of slack and a 10-second headroom), up to 900 seconds. It refuses (exit 4, nothing sent) only when the
LEAST the case needs (every answer instant) does not fit `--timeout` or the 900-second limit, so a short `--timeout` is fine at a fast scope. Raise the rate of the URL target in the scope, or `--timeout`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_http.py" --root . run --run "$RUN" --target bot:@demo_bot --url https://shop.example.test/ --case initdata-forgery
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_http.py" --root . run --run "$RUN" --target bot:@demo_bot --url https://shop.example.test/ --case initdata-replay
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_http.py" --root . run --run "$RUN" --target bot:@demo_bot --url https://shop.example.test/ --case user-substitution --spec .deep-qa/runs/$RUN/telegram/http-cases.json
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_http.py" --root . run --run "$RUN" --target bot:@demo_bot --url https://shop.example.test/ --case webhook-secret --dry-run
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_http.py" --root . judge --run "$RUN"
```

## The cases, their controls and their oracles

Every finding needs its **control**: a request that must succeed first. A failed control makes the case `incomplete` (no finding, not clean, and nothing else is sent). The **negative control** is the same
request with no initData at all: it must not succeed, or the spec's `success` rule cannot tell a forged string from none (the case is incomplete, with that reason).

| Case | What is sent | Control | Oracle |
|---|---|---|---|
| `initdata-forgery` | seven variants of a valid string: `user` edited with the old hash, `hash` dropped, signed with another token, `signature` swapped, two `user` fields (edited first and last) | the valid fresh string | `initdata-forgery-accepted` (high) for each variant that is a success. **The two repeated-`user` strings are judged together and by the answer:** a parser that reads one of two repeated fields accepts exactly one of the two (the one whose signed field it reads) and serves the string's own user, which is no forgery (the live run of 2026-12-16 showed a correct last-wins bot do that). So: both accepted is a finding (the hash cannot cover `user`); an answer that names the EDITED user's id is a finding, whatever the spec's success rule says about the id; an accepted answer that names the signed id is a note; an accepted answer that names neither is a LOW-confidence finding that says "verify: ... does not echo the user" (never a clean result: have the endpoint echo the user id to settle it) |
| `initdata-forgery` (control) | the same fields reordered (hash first, fields reversed): Telegram promises no order, so a server MUST accept it | | a rejection is a note ("the server does not sort the fields"), never a finding |
| `initdata-replay` | `auth_date` 24 h plus a margin (25 h) and 30 days old, validly signed; and the identical fresh string sent again | the valid fresh string | `auth-date-unchecked`: high when 30 days is accepted (no check at all), medium when only 25 h is (a window longer than a day). The identical string inside the window is reported as the window length, never as a bypass |
| `user-substitution` | the test user's own initData with a request that names another user's id (`{user_id}` in the path, query, JSON or form of the spec's request) | the same initData with the user's own id | `user-id-substitution` (high when the success rule holds the id, else medium) |
| `webhook-secret` | a synthetic update to the webhook route with the right header, no header, a wrong header of the right length, and a 300-character header with a character Telegram does not allow | the right header must have produced a side effect | `webhook-no-secret` (high) |

The strings are built at run time from a signed valid one (`initdata.forge_variants`, `initdata.stale_variants`); no payload is stored. The probes of the webhook case carry a chat id of their own (derived
from the run's nonce), so the side effect of each is told apart without a clock.

## The spec: `runs/<run>/telegram/http-cases.json`

Read bounded and typed (schema `deep-qa/tg-http-cases@1`, at most 64 KiB, unknown keys refused). It says where the app takes initData and what a success looks like; it never holds a credential.

```json
{
  "schema": "deep-qa/tg-http-cases@1",
  "token_env": "TG_TEST_BOT_TOKEN",
  "user": {"id": 1001, "first_name": "Alice", "username": "alice_demo"},
  "other_user": {"id": 1002, "first_name": "Bob"},
  "request": {
    "method": "POST",
    "path": "/api/users/{user_id}/orders",
    "query": {},
    "headers": {"X-Client": "qa"},
    "json": {"action": "list"},
    "init_data": {"in": "header", "name": "Authorization", "prefix": "tma "},
    "success": {"status": [200], "contains": "\"ok\": true", "not_contains": "error"}
  },
  "substitution": {"in": "path", "name": "user_id"},
  "webhook": {"path": "/telegram/webhook", "secret_env": "TG_TEST_HOOK_PHRASE", "settle_seconds": 2, "effect_methods": ["sendMessage"], "text": "/start"}
}
```

- `init_data.in` is `header`, `json` or `form`. **initData in a URL is refused** (a path or query is logged by proxies and servers): a spec that puts it there, or names a query key such as `initData` or
  `tgWebAppData`, is not read. A `GET` request carries it in a header.
- **Reserved header names.** The plugin sets these itself, so `request.headers` and `init_data.name` never name one (exit 2, and the refusal lists them): `Connection`, `Content-Length`, `Content-Type`, `Expect`, `Host`,
  `Proxy-Authorization`, `TE`, `Trailer`, `Transfer-Encoding` and `Upgrade`. The body's `Content-Type` follows from `json` (`application/json`) or `form` (`application/x-www-form-urlencoded`); the header that carries
  initData is named once, in `init_data`, and not again in `headers`.
- **Layer 2 needs `active-scan`** on the bot target and on the URL target. Only the human adds that class to `scope.yml`: a drafted bot target carries `observe` and `mutate` only, and the scope examples show the class after the human added it. A refused run prints the guard's reason, the scope target and
  the class it lacks.
- `{user_id}` is replaced by the test user's id (the control) or the other user's id (the substitution probe) in the path, query values, JSON strings, form values and `success.contains`.
- `success` is judged on the status list (default 200 to 204), the text that must appear and the text that must not. Make it strict enough that a request with no initData fails it.
- `token_env` names the environment variable that holds the bot token which signs initData (default `TG_TEST_BOT_TOKEN`); `webhook.secret_env` names the one that holds the secret the app was configured with.
  A name must start with `TG_TEST_` or `QA_`, or be one the scope lists as `${NAME}`: any other name (an ambient `GITHUB_TOKEN` or `AWS_SECRET_ACCESS_KEY`) is refused with exit 2, because the value is sent to the scope's URL.
  Both are read in the child process only, by name: **a token is never an argument, a log line, a note or a result**. With no webhook secret configured, leave `secret_env` out: the control then sends a value
  of the run's own, which an app that ignores the header accepts.

## The webhook case reads the relay

`webhook-secret` judges **side effects only**, from `runs/<run>/telegram/recorded.jsonl` of the relay in record mode (`tg_relay.py up --mode record --service bot`: the bot's Bot API root is the relay, which
answers a fake API and records every call). The log is complete only once the relay has closed it, so `run` ends with status `pending_log`; take the relay down, then judge:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_relay.py" down --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_http.py" --root . judge --run "$RUN"
```

A log that is absent, empty, capped, never closed or unreadable keeps the case `pending_log` (exit 4): it is never read as clean and never as a finding. The records are hostile input (whatever the bot sent):
they are read line by line, bounded, and only the method and the chat id are kept. A control that produced no recorded call is `incomplete` (the bot may not use the relay as its Bot API root).

## What a run keeps

`runs/<run>/telegram/http/<n>/result.json`, schema `deep-qa/tg-http@1`: `status` (`clean`, `findings`, `incomplete`, `pending_log`, `refused`), `complete`, `why`, `control`, `baseline` (the negative control),
`variants` (one row per request: `verdict` `accepted`, `rejected` or `no_answer`, `status`, a cleaned excerpt of the body, its sha256 and the counts of what was hidden), `findings` (oracle, confidence, control,
variants, expected, actual), `notes`, and for the webhook `sent` (the shape, the chat id, the status and the effects). **A signed initData is a working credential for up to 24 hours**: results keep it as
`hash=***` and `signature=***`, and every response body is searched for the token, the secret and each string that was sent before an excerpt is kept. Response bodies are hostile input: `termtext.clean`
cuts what a terminal would act on, the result is masked on its parsed form, redirects are never followed and a body is read to at most 256 KiB in at most 20 seconds.

## Checked against the pinned library (PF-26)

Telegram's page (core.telegram.org/bots/webapps) gives the algorithm and the shape of the data-check-string but no numeric example. The known answer in `tests/fixtures/telegram/initdata-vector.json` is the
output of `@tma.js/init-data-node` 2.0.8 (the pin of the `tma-node` tool) for a fixed input and a fake token, run once in a scratch folder installed with `npm ci --ignore-scripts`; `initdata.sign` gives
the same hash. The same run showed that the library accepts a valid string and the reordered one, rejects the six forged variants, and rejects the two stale ones with its default 24-hour window and
accepts them with `expiresIn: 0` (the `auth-date-unchecked` case).

## What the live check settled (2026-12-16, task 20) and what is still open

The cases ran against a seeded pair of aiogram 3.34.0 bots (`tests/live/fixtures/tg_bot_clean`, `tg_bot_buggy`) behind the relay in record mode, started by the plugin's own `tg_http.py run` in a labelled container on the run's internal network (the bot's
port is published nowhere, and the plugin's publisher is not used on this machine). Results are in `tests/fixtures/telegram/live/http-*.json`:

- the clean bot (secret token on the webhook, hash compared in constant time, `auth_date` held to a day): every case `clean` and complete;
- the buggy bot (no secret token; aiogram's `safe_parse_webapp_init_data`, which checks the hash only): `webhook-no-secret` and `auth-date-unchecked` (high: a 30-day-old string is accepted) and nothing else; its forgery case is clean, because its hash check is right.

The live run also proved one case wrong, now fixed: a correct last-wins parser accepted `duplicate-keys-first` and was reported as a high-confidence forgery (see the table). The webhook case read the relay's closed record log
(`pending_log`, then `tg_relay.py down`, then `tg_http.py judge`) and found the side effects of the three probes of the buggy bot and of one for the clean bot.

**Still open:** a real framework app other than aiogram, the Telegram test environment (the same cases need the owner's test application), and a real app's answer to a malformed header (a 400 or a 500 rather than a 401 is read as
"rejected"; a server error is recorded in `status` for the human). Whether a bot answers a synthetic update with a recorded call depends on its handlers (`webhook.text` is the update's text). `user-substitution` was not run live: the
fixture has no route that names a user id.
