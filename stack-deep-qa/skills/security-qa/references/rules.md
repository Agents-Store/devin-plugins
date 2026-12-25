# Our Opengrep rules

Twelve rules ship in `assets/opengrep/<id>.json`, one rule per file, the file name equal to the rule id. `static_scan.py`
mounts the folder read-only at `/rules` and passes each file with `--config` (a folder would load `.yaml` files only; see
[scanners](scanners.md)). Each rule has samples in `tests/fixtures/opengrep/<id>/`: `bad.<ext>` must match and
`good.<ext>` must not. The samples show the vulnerable call with a harmless value (`ls`, `SELECT 1`, `example.com`).

| Rule id | Finds | CWE |
|---|---|---|
| `dq-python-subprocess-shell-true` | `subprocess.run`, `call`, `check_call`, `check_output`, `Popen` with `shell=True` | 78 |
| `dq-python-sql-string-build` | SQL built with `%`, `.format` or an f-string inside `.execute` | 89 |
| `dq-python-yaml-unsafe-load` | `yaml.load` without `SafeLoader` | 502 |
| `dq-python-pickle-load` | `pickle.load` and `pickle.loads` | 502 |
| `dq-python-requests-verify-false` | a `requests` call with `verify=False` | 295 |
| `dq-python-flask-debug-true` | `run(debug=True)` | 489 |
| `dq-js-eval-non-literal` | `eval` of anything but a string literal | 95 |
| `dq-js-child-process-exec-concat` | `exec` of a concatenated or template string | 78 |
| `dq-js-react-dangerous-inner-html` | `dangerouslySetInnerHTML` from a variable | 79 |
| `dq-js-jwt-verify-none` | `jwt.verify` that lists the `none` algorithm | 347 |
| `dq-js-cors-credentials-wildcard` | `cors` with origin `*` or `true` and `credentials: true` | 942 |
| `dq-js-express-redirect-query` | `res.redirect` of a query-string value | 601 |

## Syntax

The rules use only what Opengrep 2.1.0 documents in its rule parser: the rule keys `id`, `languages`, `message`,
`severity` (`ERROR`, `WARNING`, `INFO`), `metadata`, and the operators `pattern`, `patterns`, `pattern-either`,
`pattern-not`, `pattern-inside`, `pattern-not-inside`, `pattern-regex`, `metavariable-regex` (sources:
`src/parsing/Parse_rule.ml`, `src/parsing/Parse_rule_formula.ml`, `src/rule/Lang.ml`). `tests/test_opengrep_rules.py` checks
every rule against that list. `metadata.cwe` is `CWE-<n>` and nothing else, so the importer reads it from the SARIF tags.

## Adding a rule

1. Write `assets/opengrep/<id>.json` as `{"rules": [ {...} ]}` with one rule whose `id` is the file name. Prefix the id
   `dq-<language>-`.
2. Add `tests/fixtures/opengrep/<id>/bad.<ext>` and `good.<ext>`. The bad sample is the vulnerable call with a harmless
   value; the good sample is the safe form of the same code.
3. Run `python3 -B -m unittest discover -s tests -p 'test_opengrep_rules.py' -v` from the plugin folder. With Opengrep
   installed (`provision.py install --tool opengrep --yes`) the same test also scans every sample.
4. A rule that cannot be written with the operators above waits until the list is extended and checked at the pin.

The rules were written without a binary on hand. The live run of plan 3 (task 3) scanned every sample with Opengrep 2.1.0 in
`debian-slim`: all twelve match their bad sample and not their good one. Opengrep propagates constants, so a bad sample must
not take its value from a literal in the same file (`const code = "1 + 1"; eval(code);` is `eval("1 + 1")` to `pattern-not`).
Its findings name a rule after the config path (`rules.dq-...`); the importer strips that prefix.
