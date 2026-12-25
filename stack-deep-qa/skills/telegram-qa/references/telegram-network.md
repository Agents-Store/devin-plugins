# The Telegram relay and its networks

A Telegram bot under test must be able to call the Bot API, and a test user's client must be able to reach the Telegram test data centres, and nothing else of the run may reach the
internet. The relay is the one container of a run, besides the publisher, with a route out. It can say only two things.

The public plugin runs the relay in **record mode** (a fake Bot API, no outbound network); that is its Telegram surface. The **forward mode**, its token binding and its SOCKS subnet are unchanged and stay for a driver that
can reach the test data centres: the test DCs are closed to new accounts (2026-12-17, [test-dc](test-dc.md)), so the plugin's own test-DC class that used them is parked and a live check goes through a driver bound to `~~tg-user`.

| What | Where it listens | What it allows |
|---|---|---|
| Bot API calls | `HTTP_PORT` (8081), on every network the relay joins | `GET` and `POST` of exactly `/bot<id>:<token>/test/<method>` **for the run's own test bot's token only**, to the Bot API host, nothing else |
| TCP through SOCKS5 | `SOCKS_PORT` (1080), forward mode, on the relay's address on `qa-<run>_tg_in` only | `CONNECT` with an IPv4 address to one of the three addresses and one of the two ports of `assets/telegram/test-dcs.json` |

`HTTP_PORT` and `SOCKS_PORT` are named constants of `tg_relay.py` (and defaults of `relay_server.py`; a test keeps the two equal).

## A bot that cannot be pointed at the relay

The bot must read its Bot API root from a setting of its own (the table of options in [frameworks](frameworks.md) lists the option of each framework), because the relay's override file sets exactly one variable of the
bot's Compose service and nothing else. A bot that hard-codes the Bot API root (an `api.telegram.org` literal with no setting, or a root read from no variable) never reaches the relay: the relay is plain http on `tgrelay`
and judges only the test path `/bot<id>:<token>/test/<method>`, so the bot's calls go to the real host, or fail, and the relay records nothing. Making the root a setting is a change of the project, and the project's
owner makes it: the plugin edits no project file. A search the caller can do first: `grep -rn "api.telegram.org"` over the bot's source finds a literal root.

Until then only the offline layers run: the code rules (R1 to R7), the seam cases, the Mini App initData cases and the `tg_http.py` cases that go to the app's own URL. The report of the run must name the layer that did
not run ("record mode: not run, the bot hard-codes the Bot API root") and never counts it as passed: a run in which the network layer did not run is not "the Telegram surface was tested".

## The commands

```bash
RUN=<run id>
python3 skills/telegram-qa/scripts/tg_relay.py up --run "$RUN" --mode forward --service bot --env-name TG_API_ROOT
python3 skills/deep-qa/scripts/sandbox.py up --run "$RUN" --compose compose.yaml --compose .deep-qa/runs/"$RUN"/telegram/relay.override.yml
python3 skills/telegram-qa/scripts/tg_relay.py allow-bot --run "$RUN" --token-env TG_TEST_BOT_TOKEN
python3 skills/telegram-qa/scripts/tg_relay.py attach --run "$RUN"
python3 skills/telegram-qa/scripts/tg_relay.py status --run "$RUN"
python3 skills/telegram-qa/scripts/tg_relay.py down --run "$RUN"
```

- Name the project's own compose file first (`compose.yaml` above; use the project's real file name): `--compose` replaces the default compose file, and the override sets one variable of one service and defines nothing else.
- `up` creates the networks, starts the relay and writes `runs/<run>/telegram/relay.json`. With `--service` it also writes `relay.override.yml`, which sets exactly one variable of that Compose
  service, `NAME=http://tgrelay:8081` (`--env-name`, default `TG_API_ROOT`; a name that is not a valid variable name, or that changes how a process starts or reaches the network, is refused).
  `--mode record` starts a fake Bot API instead: no outbound network, no SOCKS, every call the bot makes is appended to `recorded.jsonl`. `--dry-run` prints the docker commands and changes nothing.
- `allow-bot` tells the forward relay which test bot is the run's: it reads the token from the environment, by name (default `TG_TEST_BOT_TOKEN`; a name starts with `TG_TEST_` or `QA_`), and writes
  `runs/<run>/telegram/relay-bind/allowed-bot.json` (mode 0600): the bot's id and the SHA-256 of its token, never the token. The folder is mounted read-only into the relay at `/bind`, the variable
  `TG_RELAY_BOT_FILE` names the file (nothing about the bot is on a command line), and the relay reads it again on every request, so a bot made after the relay is up is picked up at once. `up` does the same
  when `TG_TEST_BOT_TOKEN` is already set, and `tg_accounts.py bot` does it once it holds the BotFather's token. `--clear` forgets the bot. A run has one test bot: a second call replaces the first.
- `attach` joins the relay, as `tgrelay`, to every internal network of the Compose project. It is idempotent and is run after `sandbox.py up` and after `sandbox.py reset` (a reset takes the relay
  off the old networks itself, because a network with an endpoint cannot be removed). It refuses a project network that is not internal and gateway-isolated, and one on which another container
  already answers to `tgrelay`.
- `down` removes the relay container and both networks, each only when it carries the run's label, and clears `relay.json` and the override only after it has confirmed they are gone. The test
  user's container (`qa-<run>-tguser`) must be gone first: a network with it on it cannot be removed, and `down` says so and keeps the state. Nothing is pruned.

## The networks and who may join them

| Network | Kind | Who joins (`provision._check_network`, `provision._check_connect`) |
|---|---|---|
| `qa-<run>_tg_in` | internal, gateway-isolated, run label | the relay `qa-<run>-tgrelay` and the test user's container `qa-<run>-tguser` of the same run |
| `qa-<run>_tg_out` | plain bridge, run label | the relay alone |
| each project network | internal (Compose) | the relay as `tgrelay`, by `attach` |

The relay joins the bot's network for the Bot API port alone. **SOCKS is bound to the relay's own address on `tg_in`** (`--socks-listen auto`: the address the container's host name resolves to, which Docker
writes when it creates the container on `tg_in`, its first network, and does not change when the container joins another one) **and only when that address lies inside the subnet of `tg_in`**: `tg_relay.py up` reads the subnet from `docker network inspect` after it creates the network and passes it as `--socks-subnet`; the relay exits 2 at start
when the address is outside it (or no subnet is given), and never falls back to another address, so a container on the bot's network finds nothing listening on the SOCKS port
and cannot use the relay as a second route to the three test data centres.

A scanner, the bot's own service, a publisher, a container of another run, a name that differs in case or by a suffix (`-tgrelay2`, `-tgrelay-x`) and an empty name are refused both.

## What the relay refuses (the bot is hostile input)

- **A token that is not the run's test bot's.** Until `allow-bot` (or `up` with `TG_TEST_BOT_TOKEN`, or `tg_accounts.py bot`) has told it which bot is the run's, forward mode refuses every Bot API path with a
  403; afterwards it forwards a request only when the token's id and the SHA-256 of the whole token (compared in constant time) are the bound bot's, and answers every other `<id>:<token>` with a 403 before anything
  leaves the machine. Each distinct refusal is one line of `relay.refused.jsonl` (`{"kind": "bot-token", "why": "no-bot-allowed" or "not-the-runs-bot", "bot_id": ..., "method": ..., "reply": 403}`): the id of the
  refused bot, never the secret part. A hostile bot on the internal network therefore cannot use the relay to send the read-only project mount, or anything else, to a test chat of its own. What stays: a bot that
  holds the run's own token (it is the run's bot) can call any `/test/` Bot API method for itself.
- A path that is not exactly `/bot<id>:<token>/test/<method>` (`ROUTE_RE`, judged on the raw request target before any decoding): no `/file/...`, no path without `/test/`, no `..`, no `%2f`, `%2F`
  or `%5c`, no doubled slash, no other host. An absolute-URI request target and a `Host` header change nothing: the upstream is the constant Bot API host on port 443 with a verified certificate and
  SNI, an upstream redirect is returned as it came and never followed, and the address the host resolves to must be public.
- A request line over 9 KiB, a query over 8 KiB, a body over 20 MiB, more than 64 headers, a header value with a CR, LF, NUL or other control character, a folded header, two lengths or an unknown
  transfer coding. Reads time out, and the relay holds at most 32 connections of each kind and 64 MiB in memory.
- SOCKS: only "no authentication", then `CONNECT` (`BIND` and `UDP ASSOCIATE` are answered 7) with an IPv4 address (a domain name and IPv6 are answered 8) that is in the table, on a port that is in
  it (anything else is answered 2). The table is read once from `test-dcs.json`; a refused destination is appended to `relay.refused.jsonl` for the human (address, port, time) and never widens it.
  Whether Telethon learns further DC addresses from `help.getConfig`: its base client calls `GetConfigRequest` and reads `dc_options`, so it may (read in the source, 2026-12-16); the live test-DC run has to read `relay.refused.jsonl` to know. Pending.

## The bot token and the logs

The token never reaches a log, a record, the refused log, an error message, a command line, a container's environment or `docker inspect`: the relay reads it from the request path and logs the path
only through `mask_path` (`/bot<id>:***/test/<method>`). The forward mode logs no request body.

`recorded.jsonl` (record mode) is **hostile input for every later reader**: it holds whatever the bot sent, escaped as JSON, with the token replaced inside it. The importer cleans and masks it on read
(`termtext`, `importkit`) and never trusts it. Each log is one session (an earlier one is kept as `recorded.<n>.jsonl`), is capped (8 MiB, 20000 records) and says how it ended: a log that reached its cap has
a `{"incomplete": true}` line, and a log that was closed cleanly ends with `{"end": true, "records": n, "dropped": d}`. `tg_relay.py status` and `read_log_state` call a log complete only when it ends with
that line, `dropped` is 0 and no `incomplete` line is in it; every other log is incomplete, and a reader never treats it as the whole story.

## The test data centres

`assets/telegram/test-dcs.json` names the three public test addresses, the ports and where they were read (Kurigram 2.2.28, `@mtcute/core` 0.32.9, the Telethon docs, on 2026-12-13). They are routable
public addresses, and the publication gate's strict scope reports them (`public-ip`); the exception is the owner's call in a gate pull request, and the numbers are never rewritten to avoid the scanner.

## What the live check of 2026-12-16 settled (task 20, record mode only)

- `docker network connect --alias tgrelay` on every project network works: a bot in the Compose project resolved `tgrelay` and reached the relay (`attach` printed `"alias": "tgrelay"`), the bot's own `getMe` arrived as `/bot<id>:***/test/getMe`, and the token never appeared in the log.
- The record log is a single file mounted alone into a `--read-only` container: the host read it while the relay was running (appended records visible at once), and `tg_relay.py down` (a `docker stop`) closed it with the `{"end": true, "records": n, "dropped": 0}` line (`relay-record-clean.jsonl`, `relay-record-buggy.jsonl`). `read_log_state` called both logs complete.
- Compose does not adopt a network of a derived name that it did not make: with `qa-demo_tg_out` present and a project that names `tg_out`, `compose up` stopped with `network ... was found but has incorrect label set to ""`; the sandbox refuses such a project before that (`compose-existing-network.txt`).
- The fake `getMe` of the record mode was not a valid answer for aiogram 3.34.0 (nine required flags missing, `ClientDecodeError`): fixed, see `frameworks.md`. Record mode answers `true` for every method that is not `getMe`, `getUpdates` or a send, edit, copy or forward call, so a bot that reads a result from another method gets a bare `true`. **Only aiogram's required `getMe` fields are pinned** by a recorded list (`aiogram-getme-required.json`); the `BOT_INFO` of the grammY, Telegraf and python-telegram-bot test templates has no such check, and their pinned versions were not run live.
- Not tried, UNVERIFIED and pending: the forward mode's traffic, SOCKS5 with Telethon (all outbound, test-DC class only). What the offline class does show of the forward relay, with no byte leaving the machine (`tests/live/test_live_telegram.py`, `ForwardRelay`): it refuses every token before a bot is bound and a foreign token after, it logs the refusals masked in `relay.refused.jsonl`, and a container on the bot's network cannot reach the SOCKS port while one on `tg_in` can.
