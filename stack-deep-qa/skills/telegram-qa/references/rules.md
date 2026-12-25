# Static rules for a Telegram bot's code (R1 to R7)

`scripts/tg_rules.py scan` runs seven confidence-labelled ast-grep rules over the bot's own code. The binary is the pinned ast-grep (the `ast-grep` tool of `tools.lock.json`, never installed from npm with scripts),
mounted read-only into `debian-slim` with the rules and the source: no network, no capability, a user that is never root; the bot's own code is read, never run. The rules are staged into
`runs/<run>/telegram/rules-scratch/` (their sha256 is in the result) and mounted from there. The registry's Telegram rules are not used (their licence, and a token pattern that asks for 35 characters where the
documentation's own examples have 34); Semgrep is not used.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_rules.py" --root . scan --run "$RUN" --source src
python3 "${CLAUDE_SKILL_DIR}/scripts/tg_rules.py" --root . scan --run "$RUN" --dry-run
```

`--source` is the folder to scan; the global `--root` before `scan` is the project. `--root` after `scan` still works as another name for `--source`, which is why it is not used in these commands. `node_modules`, virtual environments, `site-packages`, `vendor`, `dist`, `build`, `.git` and
`__pycache__` are not scanned: `@tma.js/init-data-node` compares its hash with `===` itself and is not the bot's code.

## The rules

ast-grep follows no scope, type or data flow, so **every rule is a heuristic**. Each carries `confidence: high|medium|low` in its file's `metadata` (a test holds the files equal to the table in `tg_rules.py`);
a finding says `verify: ...` and never "confirmed", and its oracle is a static one (`tg-rule-*`), which needs no execution evidence.

| Rule | File (documents) | Oracle | Confidence | Reads | Known false positives and negatives |
|---|---|---|---|---|---|
| R1 | `webhook-secret-js` (JavaScript, TypeScript), `webhook-secret-py` | `tg-rule-webhook-secret` | medium | grammY `webhookCallback`, Telegraf `webhookCallback` and `launch({webhook})`, aiogram `SimpleRequestHandler`, python-telegram-bot `run_webhook` and `start_webhook`, `set_webhook`, each with no `secretToken` / `secret_token` | a secret set by a wrapper or a settings object; a custom route that parses an `Update` itself is not seen (file-level absence is beyond ast-grep) |
| R2 | `initdata-compare` (JS, TS, Python) | `tg-rule-initdata` | medium | `==`, `!=`, `===` or `!==` on a hash, signature or digest inside a function that holds the string `WebAppData` | a hardening finding, not an exploit: Telegram's own library compares with `===`. A comparison with a literal, `null`, `undefined`, `None`, a `typeof` or a `.length` / `len()` (the shape checks of a safe validator) is skipped. A validator that never reads the hash is not seen |
| R3 | `auth-date-missing` | `tg-rule-auth-date` | low (JS, TS), medium (Python), high (`expiresIn: 0`) | a validator (`isValid`, `validate`, aiogram's `safe_parse_webapp_init_data`, ...) called in a function that never reads `auth_date` or sets an expiry; and a literal `expiresIn: 0` | `@tma.js/init-data-node` applies a 24-hour window by default (a false positive for it); aiogram's helpers check the hash only, so the Python finding is real unless the age is checked elsewhere |
| R4 | `parse-mode-html` | `tg-rule-parse-mode` | low | a call with `parse_mode` HTML (or `replyWithHTML`, `reply_html`) whose text is a template, f-string or concatenation holding a user field, with no escape call in the same call | no data flow: only the same expression; a value escaped earlier is a false positive, a value held in a variable is missed |
| R5 | `callback-owner` | `tg-rule-callback-owner` | low | a callback handler that reads the button data, loads or changes something by it (`get`, `find`, `delete`, `update`, ...) and never mentions `from`, `from_user`, `effective_user`, `owner` or `user_id` | the check may be in a helper; a handler that mentions the sender for another reason is missed |
| R6 | `callback-length` | `tg-rule-callback-length` | low | `callback_data` built from two or more values (template, f-string, `%`, `.format`, `+`) | the finding carries a **formula** (`literal bytes + values x 10 to 20 characters`), not an exact length; the limit is 64 bytes of UTF-8 |
| R7 | `token-literal` (Python, JS, TS, JSON, YAML) | `tg-rule-token` | medium | a string literal shaped like a bot token: `[0-9]{6,12}:[A-Za-z0-9_-]{34,}` not preceded by a digit | placeholders and fakes are skipped by wording (`replace`, `example`, `your-bot`, `fake`, `xxxx`, ...); `.env` and shell files are the secret scanners' job. The literal is never printed, quoted or quarantined |

## What a scan keeps

`runs/<run>/telegram/rules/<n>/result.json`, schema `deep-qa/tg-rules@1`: `complete`, `findings` (rule, rule id, oracle, confidence, file, line, a masked excerpt of the line, and for R6 the formula), `rules`
(per rule file: `ran` or `failed`, the hits), `problems`, `capped`, `rules_sha256`, `excluded`. The output of ast-grep is hostile input: it is cleaned by `termtext.clean`, read one bounded line at a time,
only the rule id (looked up in the table: the tool's own message and metadata are never believed), the file, the line and the masked excerpt are kept (a token-shaped run on a matched line, such as `Application.builder().token("...")` under R1, becomes `***` in the excerpt and in the raw copy; a raw copy is not kept at all when a hidden character splits the token), and a line that is not an object or a rule this scan did not
run is dropped and counted. A rule that did not run, an output that cannot be read and a cap of 500 findings make the result `complete: false`: **an incomplete scan is never a clean one**.

## Fixtures

`tests/fixtures/astgrep/telegram/{bad,good}/<rule file>--<framework>.<ext>` hold one tiny file per rule and framework (grammY, Telegraf, aiogram, python-telegram-bot, and plain Node and Python for R2 and
R3). A rule must match its bad files and none of its good ones; `hits/` holds ast-grep's recorded output for the bad files (taken from the real binary, 0.51.3). The bad fixture of R7 is written by the test
from fragments into a temporary folder and is never committed.

## Measured on small bots of all four frameworks (2026-12-16, task 20)

`tests/live/fixtures/tg_bot_clean`, `tg_bot_buggy` (aiogram, a real Compose project) and `tests/live/fixtures/tg_static/{grammy,telegraf,ptb}_{clean,buggy}` (a few dozen lines each, written the way a project would write
them), scanned by `tg_rules.py scan` in `debian-slim` with the pinned ast-grep (`rules-matrix.json`):

| Fixture | Rules that fired |
|---|---|
| the four clean bots | none: **0 false positives** from the eight rule files on four clean bots (callback owner checked, HTML escaped, constant-time compare with an age limit, secret token set) |
| aiogram buggy | R1, R2, R3, R4, R5, R6 |
| grammY buggy | R1, R2, R3 (the `expiresIn: 0` form), R4, R5, R6 |
| Telegraf buggy | R1 (twice: `launch({webhook})` and `webhookCallback`), R4, R5, R6 |
| python-telegram-bot buggy | R1, R4, R5, R6 |
| a token-shaped literal written at run time | R7; the literal is nowhere in the result |

Every seeded flaw was found (0 missed), at the confidence the table above gives. These are the fixtures' own counts, not a rate over real projects: a clean fixture of a few dozen lines cannot show the false positives that a large
code base would (a value escaped earlier, a check in a helper). The Semgrep alternatives were not run (not in the plan's installs), and `gh attestation verify` of the ast-grep release needs a call to GitHub from this machine,
which this run does not make: pending.
