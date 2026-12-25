# The Telegram test environment for user accounts: parked

**Parked on 2026-12-17.** Telegram's test DCs stopped provisioning accounts for 99966 numbers in 2026: they are closed to new accounts, so the public plugin cannot sign a test account up and its test-DC class
(`tests/live/test_live_telegram.py`, `TestDc`) skips with that reason, even when `TG_TEST_API_ID` and `TG_TEST_API_HASH` are set. The public plugin checks Telegram through its offline layers (relay record mode, HTTP and seam
cases, Mini App `initData`); a live check, a Telegram account that writes to the bot, goes through a driver bound to `~~tg-user` ([tg-user-contract](tg-user-contract.md)). The bodies of the class, the relay's forward mode, its
token binding and its SOCKS subnet stay for such a driver. The rest of this file is what the plugin's own driver was written against and what its one run saw; none of it is run now.

## Why it is parked

- **Observed here, 2026-12-17:** with the owner's own `api_id` and `api_hash`, Telethon over the relay reached DC 1, 2 and 3, requested a login code for fresh `99966XYYYY` numbers and for the documented one, and every code
  the documentation gives was answered `PHONE_CODE_INVALID`. No account was made.
- **Three independent sources say the same:** gotd/td's `telegram/dcs/test.go` ("as of 2026, the test DCs no longer auto-provision accounts for randomly generated 99966X test phone numbers"; a real, pre-registered test
  account is needed), mctl-telegram #854 (an issue, checked 2026-10-31 on DC 1 to 3) and #987 (its pull request: the test DCs do not deliver login codes to real numbers either), and a TDLib issue of 2026-10-26 (DC 2, `22222`, an SMS of five digits).
- **What would resume it:** an account that already exists, supplied by the operator through a driver bound to `~~tg-user`, or a Telegram change that makes the reserved numbers work again. Then set `PARKED = False` in
  `tests/live/test_live_telegram.py` and read the table below first.

Facts below are from Telegram's own pages (read 2026-12-13) and are out of date for the sign-up; what is not verified is marked.

## What Telegram says

- Reserved phone numbers for testing: `99966XYYYY`, with `X` the data centre (1 to 3) and `YYYY` random digits. Such a number always gets the login code `XXXXX` (the data-centre digit, repeated five times).
  When a number meets a flood limit, choose another number (change `YYYY`). A number has a small number of login attempts a day.
- The test environment is completely separate from production: a new account and a new bot are needed there (`@BotFather` of the test environment). Flood limits are not raised and may be stricter.
- Do not keep anything private in a test account: the information is wiped periodically and anyone can sign in to such a number.
- The test data centres' addresses are published in one data file of the plugin with their sources (`assets/telegram/test-dcs.json`); nothing else is a route for the driver.

## The flow of the plugin's own driver (parked)

1. `tg_relay.py up --mode forward`: the relay (the one container with a route out) and the networks `qa-<run>_tg_in` and `qa-<run>_tg_out`.
2. `tg_accounts.py provision --role a` (and `b` for the checks that need two accounts): the driver (`qa-<run>-tguser`) signs a fresh number up through the relay's SOCKS5 port. The code is the digit five
   times, six when the first is rejected (UNVERIFIED, and refused by the test DCs on 2026-12-17: see the table below); a flood wait on the number picks a new number. The session is written to a private file, mode 0600, outside any `.deep-qa` folder, removed at `down`.
3. `tg_accounts.py bot`: a scripted dialogue with the test BotFather (`/newbot`, a name, a username made from the run's nonce ending in `bot`) and the token parsed from the reply into a private file. When it
   fails, the human-supplied `TG_TEST_BOT_TOKEN` is the fallback; with neither, ask the owner once. Either way the relay is then told which bot is the run's (its id and the token's SHA-256, `tg_relay.py allow-bot`): it
   forwards that token and no other.
4. `tg_user.py op ...` for each step, through the guard as `mutate` for the one bot.
5. `tg_purge.py purge` after the report, then `tg_accounts.py down`.

The application's own `api_id` and `api_hash` (`TG_TEST_API_ID`, `TG_TEST_API_HASH`, from the Telegram developer tools of the operator) reach the container by name only.

## What the live checks settled, and what stays pending, UNVERIFIED (task 20)

The offline class ran on this machine on 2026-12-16 (the relay in record mode, a seeded pair of aiogram bots, no outbound traffic). The test-DC class ran for the first time on **2026-12-17**, with the owner's own
`TG_TEST_API_ID` and `TG_TEST_API_HASH`, the relay in forward mode and Telethon 1.46.0 in the pinned `python-slim` 3.12 image. **It stopped at the login:** the test data centres rejected every login code the
documentation gives, so no account, no bot and no callback was made, and all five tests of the class failed at the sign-up step. Every item that needs an account is **pending**, never passed. The tests are in
`tests/live/test_live_telegram.py`; what the run saw is written down in the 2026-12-17 entry of `LEARNINGS.md` (no fixture was recorded: a recording is written only by a passing test).

| Item | State | Answer, or why pending |
|---|---|---|
| Telethon over the relay's SOCKS5 with `rdns` off | settled 2026-12-17 | the driver made its auth key, read `help.getConfig` and asked for a login code through the relay on DC 1, 2 and 3 (the relay's route for it is the pinned addresses only); the plain TCP forward fallback is not needed |
| Login on port 443 or only 80 | settled for the connection 2026-12-17 | DC 2 answered on 443 and on 80 at its pinned address; DC 3 on 443; DC 1 answered on 443 at its pinned address and on 80 at the address that the test environment's own `help.getConfig` lists for DC 1 (with port 80 only) |
| Five or six digits in the code | the announced length is settled; the accepted code is pending | Telegram announces `SentCodeTypeSms` with length 5 on all three DCs. `XXXXX` and `XXXXXX` (X the DC digit) were answered `PHONE_CODE_INVALID` on DC 1, 2 and 3, for fresh numbers and for the documented `9996621234`; on DC 2 the repeated digits 0 to 4 were rejected too, and the sixth wrong attempt on one code hash was `PHONE_CODE_EXPIRED`. The documentation (core.telegram.org/api/auth, Telethon's test-server page) still says `XXXXX`. A report by another project from 2026-10-26 (TDLib, DC 2, `22222`, an SMS of 5 digits, `PHONE_CODE_INVALID`) shows the same, so the cause is not this driver. The rule that works is not known |
| `sign_up` of a fresh number with the operator's `api_id`; FloodWait values for sends and BotFather | pending | not reached: no code was accepted. About thirty code requests in one session met no flood wait |
| Python 3.12 | settled | Telethon 1.46.0 imports under the pinned `python-slim` 3.12, holds every name the driver uses (`telethon-1.46.0-api-names.json`: `TelegramClient` with `proxy`, `flood_sleep_threshold`, `timeout`; `errors.FloodWaitError`, `PhoneNumberUnoccupiedError`, `PhoneCodeInvalidError`, `PhoneCodeEmptyError`; `functions.messages.GetBotCallbackAnswerRequest(peer, msg_id, game, data, password)`; `Message.click(text=, data=)`; `session.set_dc(dc_id, server_address, port)`; `sign_up(code, first_name, last_name, phone, phone_code_hash)`; python-socks 3.2.2) and, on 2026-12-17, connected and requested a code. Python 3.13 and 3.14 not tried |
| Whether Telethon learns further DC addresses from `help.getConfig` | partly settled 2026-12-17; a DC switch is pending | `relay.refused.jsonl` stayed empty over the connect, the config read, the code request and the sign-in on DC 2: Telethon asked for no address outside the pins. The config says `test_mode` true and lists DC 1 at an address that is not the pin (port 80 only), DC 2 at its pin on 443 and DC 3 at its pin on 443 and 80, so the pin of DC 1 is an older address that still answers. No run switched data centres, so a switch to an unpinned address is not ruled out |
| The test BotFather's wording | pending | not reached: it needs an account. The parser still looks for the token shape only and falls back to `TG_TEST_BOT_TOKEN` |
| `getUpdates` on `/test/` for the update types of a flow; `setWebhook` and its secret header on test; a forged `GetBotCallbackAnswerRequest` | pending | not reached: no bot token exists without BotFather. Nothing about whether a forged callback answer is accepted was observed |
| Docker's single-file session mount on a read-only root | settled | a file mounted alone into a `--read-only` container can be written in place and the host sees it; nothing else can be created beside it (`single-file-session-mount.json`). The driver writes the session in place, never by rename |
| The wipe period of the test environment | pending | |
