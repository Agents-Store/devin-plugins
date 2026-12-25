# The `~~tg-user` contract

A test flow that needs a Telegram account (a user who writes to the bot, presses its buttons, forges a callback) is written once as a list of steps. Each step is one **operation** of this contract, and the
flow runs through whichever driver the `~~tg-user` chain of `CONNECTORS.md` selects. This file lists the operations, the result shapes and the capability flags once; the drivers and the tests read it.

**The public plugin cannot make the accounts (parked 2026-12-17).** Telegram's test DCs are closed to new accounts for 99966 numbers ([test-dc](test-dc.md) has the facts and the sources), so a live flow runs through a driver that
the user binds to `~~tg-user`, which brings its own accounts. The contract below is that driver's interface; the plugin's own driver keeps it, and its account commands are parked.

## Selection

- A driver answers `describe` with `{driver, environments, capabilities, pacing}`. `environments` is `["test"]` or `["production"]` (or both).
- The target's environment comes from the scope: a bot target with `env: local` lives on the Telegram **test** environment, any other `env` is **production**.
- The first driver of the chain whose `describe.environments` holds the target's environment is used. The chain is built by `tg_user.drivers_for` (the plugin's own driver, `tg_user.py describe`, first, then the drivers the user bound, in order) and read by `tg_user.select_driver`; `op` and `exec` use it.
- The plugin's own driver declares `["test"]` only and refuses a production bot target itself, exit 4: production is blocked by the public core. That refusal stays when another driver is bound
  (defence in depth).

## Operations

| Op | Arguments | Result |
|---|---|---|
| `describe` | none | `{driver, environments, capabilities, pacing}` |
| `open_dialog` | `bot`, `start_param?` | `{chat, message_id}` (sends `/start` or `/start <param>` as plain text) |
| `send_text` | `chat`, `text`, `reply_to?` | `{message_id}` |
| `press_button` | `chat`, `message_id`, `by: text\|data`, `value` | `{answer_text?, alert?, url?, new_messages: [message]}` |
| `read_last` | `chat`, `n?` | `{messages: [message]}` |
| `wait_reply` | `chat`, `after_message_id`, `timeout_s?`, `count?` | `{messages: [message], timed_out}` |
| `upload_file` | `chat`, `path`, `kind?`, `caption?` | `{message_id}` (`path` is the name of a file staged for the run, `kind` is `file`, `photo`, `voice` or `document`) |
| `read_entities` | `chat`, `message_id` | `{entities: [{type, offset, length, url?}]}` |
| `inline_query` | `bot`, `query` | `{results: [{id, type, title, description}]}` |

A `message` is `{message_id, from_bot, text, entities, buttons, edited, date, sha}`; `buttons` are rows of `{text, kind, data?, data_bytes?, url?}`; `sha` is a short hash of the kept text, which a later step's
`ctx.before_sha` is compared with. `press_button` by `text` is `Message.click(text=...)`; by `data` it is the RAW `GetBotCallbackAnswerRequest(peer, msg_id, data=bytes)`, which takes any bytes (a forged
`callback_data`) where `click(data=)` only matches a button the message really has.

An **error** is `{error, wait_seconds?, detail?}` with `error` one of `flood_wait`, `unsupported`, `timeout`, `not_in_scope`, `forbidden_tool` (`rpc_error`, `code_invalid` and `driver_failed` are the
plugin's own driver's further answers). Every driver answers the same shapes; a missing capability is `unsupported`, never a silent pass.

## Capability flags

`send_text`, `press_button_text`, `press_button_data`, `forged_callback_data`, `read_buttons`, `read_entities`, `wait_reply`, `upload_file`, `inline_query`, `edited_flag`, `answer_text`, `start_param`. A driver
lists the ones it implements; a step that needs one it lacks fails fast with `unsupported`.

## Pacing

One message a second to a chat. A `FloodWaitError` of at most 60 seconds is slept once and the call is made again; a longer one is returned (`flood_wait`, `wait_seconds`) and never retried in a loop. The
guard's own rate limit applies on top.

## Step bookkeeping (`ctx`)

The arguments of a step carry an optional `ctx` object that is never sent to Telegram and that `tg_results.py` judges the step by: `case` (a short id that groups the steps of one check), `step`
(`setup`, `control`, `probe`, `recheck`), `owner` (the role whose object a forged callback names), `marker` (text that only that object holds), `before_sha`, `repeat_of` and `clean_state` (a repeat of an
earlier step from a clean state), `canary` (`{kind, id}`, which fills the step's text from this run's canary of that id) and `start_param_kind`. A step's reply is read from the step itself and from the
`wait_reply` or `read_last` of the same role that carries the same `case` and `step`.

## The public driver's commands (parked: they need an account that cannot be made)

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_user.py" --root . describe
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_accounts.py" --root . provision --run "$RUN" --role a
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_accounts.py" --root . provision --run "$RUN" --role b --profile canary
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_accounts.py" --root . bot --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_user.py" --root . op --run "$RUN" --target bot:@demo_bot --role a --op send_text --json -
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_user.py" --root . op --run "$RUN" --target bot:@demo_bot --role a --op send_text --dry-run
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_results.py" --root . candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/telegram"
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_purge.py" --root . purge --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_accounts.py" --root . down --run "$RUN"
```

- One operation of a run runs at a time: `op` takes a lock on `runs/<run>/telegram/user/driver.lock` for the whole operation (args file, container, answer, pace file), a second `op`, `tg_accounts.py` step or `down` of the same run waits up to two minutes and then refuses saying why.
- The arguments of an operation are a JSON object on standard input (`--json -`) or in `runs/<run>/telegram/user/io/args.json` (mode 0600, written by the caller); they never stand on a command line, and the
  plugin removes the file when the operation is over. Argv carries only the operation and the role.
- Every `op` is class `mutate` for the one bot of the confirmed scope, through the guard. The plugin's own container (`qa-<run>-tguser`) has no route but `qa-<run>_tg_in` and the relay's SOCKS5 port.
- `tg_accounts.py` was written to take a fresh number (`99966XYYYY`, the documented code) and keep each session in a private file removed by `down`, and to make the test bot through BotFather (or take
  `TG_TEST_BOT_TOKEN`); the sign-up is parked, since the test DCs are closed to new accounts. `references/test-dc.md` has the flow and what is still to be verified.
- `tg_results.py` reads the transcript (`user/transcript.jsonl`), the seam, HTTP, rule and Mini App results and the relay's record, and writes the `TG-` candidates; `tg_purge.py` removes the message text
  after the report, except the evidence of confirmed findings (`references/tos.md`).

## Oracles of the transcript

| Oracle | What proves it | What it needs |
|---|---|---|
| `callback-idor` | account B's forged callback reveals (the owner's `marker` in the reply) or changes (`before_sha` differs on a later read) account A's object | a control: B on its own object succeeded |
| `handler-exception` | a bot reply that carries a stack trace or an exception name | none |
| `no-reply` | no answer, and no answer again after a clean-state repeat (level 2) | the repeat |
| `injection-canary` | a canary evaluated, a database or template error, or silence after markup, that a plain control of the same case did not get | a control of the same case |
| `start-param-abuse` | another user's data for a foreign id, a spent token accepted twice, a stack trace for an odd value | the control of a spent token |
| `callback-data-over-64` | a recorded call of the bot (relay in record mode) with a `callback_data` of more than 64 bytes | the relay's record log |
