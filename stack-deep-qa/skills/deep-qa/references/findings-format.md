# Findings

A finding is one JSON object. `findings.py add` checks it, computes its identity, masks credentials in
its text and appends it as one line to `.deep-qa/runs/<run id>/findings.jsonl`. Everything else (the
report, SARIF, JUnit, the cost) is built from that file.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" add --run "$RUN" --file "$FINDING"
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" add --run "$RUN" --candidate "$ID" --reproductions 2 --attempts 3 --confidence medium --oracle-level 1
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" add --run "$RUN" --candidate "$ID" --reproductions 2 --attempts 3 --confidence medium --oracle-level 1 --severity low --kind observation
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" validate --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" list --run "$RUN" --status new
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" list --run "$RUN" --surface api --severity high --compact
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" update --run "$RUN" --id "$ID" --status muted --reason "not a defect: the demo cart is meant to be empty"
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" evidence --run "$RUN" --from api/hurl/1/log.txt --surface api --name hurl-1.log
```

`add` takes the object as a file (`--file`; `--json` exists for a small object you wrote yourself), at most 1 MiB, or a
candidate of the run by id (`--candidate`, an `API-`, `SEC-`, `DAST-`, `WEB-`, `MOB-`, `MCP-`, `CLI-` or `TG-` id: the candidate's fields, your numbers). Text that came
from a page, a tool or a target never goes on a command line, so write the object with a file tool and pass the file, or pass the
id. `--severity` and `--kind` (with `--candidate` only, both optional) are the verifier's own rating: an importer's severity is a first reading of a tool's output (a policy finding of a
scanner lands as `high`), and the verifier who reproduced it knows what it is worth. Each takes one of the values in the table below, replaces the candidate's own, and is recorded as a step ("Rated by
the verifier: severity low, was high."); an unknown value exits 2 and stores nothing. `add` prints
`{"id": ..., "created": true}`; a finding with the same fingerprint is stored once and answers
`"created": false`. When the finding is already stored, `add` also writes one line to standard error (`findings: DQ-x is already stored; findings.py update attaches evidence, steps or a new rating`); its output and exit code do not change. With `--candidate`, all four of `--reproductions`, `--attempts`, `--confidence` and `--oracle-level` are required (the help of each says so, and the refusal lists every one that is missing); the candidate's own `oracle_level` is in its file.
`validate` checks every stored line, names the first bad one and prints `{"findings": N, "missing_evidence": [...]}`: the list holds `"DQ-x: evidence/a.log"` for every evidence path of a stored finding that names no plain file under the run folder (a missing file, a folder or a link), and is empty when all exist; the exit code stays 0, so read the list. `list` prints the
stored findings as a JSON array, optionally for one status, surface, severity or kind (`--status`, `--surface`, `--severity`, `--kind`, combined with and; a value outside the lists exits 2); `--compact` prints one tab-separated line per finding instead (id, surface, kind, severity, status, oracle, route, title) for a run with many findings. Exit codes: 0 ok; 2 the input is not one
UTF-8 JSON object, the file cannot be read, the run does not exist, or a refusal of `update` or `evidence` below; 5 the finding is invalid (every
problem is printed and nothing is stored) or the state cannot be read, written or logged.

## Correcting a stored finding

A finding that was accepted by mistake, rated too high, or proved later is changed with `update`, never by editing `findings.jsonl`. It takes the finding by `--id`, a required `--reason` (1 to 500 characters, one line, masked like every text) and at least one change:

| Option | Effect |
|---|---|
| `--status new\|known\|muted` | a muted finding stays stored but leaves every list, count and the SARIF |
| `--severity LEVEL`, `--kind KIND` | the new rating |
| `--evidence PATH` (repeatable) | adds a path; it must be a plain file under the run's `evidence/` folder (no link), or the command exits 2 |
| `--step TEXT` (repeatable) | adds a step, before the closing one |
| `--reproductions N --attempts M` | together; replaces the pair (a live confirmation of a static lead, the replay of a passing flow) |
| `--duplicate-of DQ-yyyyyyyy` | the same weakness found twice (by reading code and by a live flow): `--id` is muted with the step `Duplicate of DQ-yyyyyyyy.` and the target gets `Also found as DQ-xxxxxxxx (surface, oracle).`; `--evidence` then goes to the target. Refused (exit 2, nothing written) when the target is unknown, is `--id`, is muted, or when `--status` is also given |

The id and the fingerprint never change (they come from surface, route, oracle and signature). The whole finding goes through the rules again, so `dedup_key` is recomputed and a security finding of a dynamic oracle still needs evidence (exit 5, nothing written). The last step becomes `Updated: <reason> (status muted; severity medium, was critical).`. The stored line is replaced under the lock through a temporary file and `os.replace`; every other line, a line that does not parse included, stays byte for byte. A ledger entry `note` with `{"event": "finding.updated", "id": ..., "changes": [...]}` is written after the change (a guard failure exits 5 after the write, as for `add`). It prints `{"id": ..., "updated": true, "changes": [...]}`. Refused with exit 2: an unknown id (`no finding DQ-...`), no change option, a bad option value, a reason that is empty, too long or has control characters, `--reproductions` without `--attempts`, and a request that would change nothing (every value given equals what the finding already holds, a repeated `--duplicate-of` to the same target included; the message starts `nothing to change`, and no step or ledger note is written).

Muting a wrongly accepted finding:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" update --run "$RUN" --id "$ID" --status muted --reason "reject: the helper is a test fixture that is never deployed"
```

Attaching the proof of a live replay to a finding that a static scan raised, with the replay's real count:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" evidence --run "$RUN" --from api/hurl/2/log.txt --surface api --name search-replay.log
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" update --run "$RUN" --id "$ID" --evidence evidence/api/search-replay.log --reproductions 2 --attempts 2 --step "Replayed against the sandbox: the payload came back unencoded" --reason "a live replay confirmed the static lead"
```

Marking one weakness that was found twice:

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" update --run "$RUN" --id "$ID_READ_FROM_CODE" --duplicate-of "$ID_LIVE" --reason "same weakness, confirmed by the live replay"
```

## Citing a log

Evidence paths must sit under `evidence/`, but a run's logs (a Hurl log under `api/hurl/<n>/`, a web test log, a scanner's output) live elsewhere in the run folder. `findings.py evidence --run R --from RELATIVE_PATH --surface S [--name NAME]` copies one into `evidence/<S>/<name>`. `--from` is relative to the run folder: a plain file with no link on the way, at most 1 MiB, valid UTF-8 text (a binary file exits 2, `not text`). The text is cleaned and masked the way the importers mask a string, and written atomically; `S` is a surface name; `NAME` defaults to the source's base name with every character other than letters, digits and `._-` replaced by `-`. An existing file with other content is never overwritten (exit 2, the message names the path); the same content again is no change. It prints `{"evidence": "evidence/api/hurl-1.log", "bytes": N, "masked": true|false}`, and that path goes straight into the `evidence` of `add --file` or into `update --evidence`. The copy takes the lock `evidence-copy.lock` beside the run's other locks (none is left in `evidence/<surface>/`) and checks that the target is absent under it. The cap stays at 1 MiB; masking a log above 256 KiB takes noticeable time (about half a minute for a repetitive 1 MiB one), so the command says so on standard error before it starts and has not hung. A passing flow is recorded the same way: copy its log, then add an `observation` that cites it with `0` of `1` reproductions; the report lists it under Observations.

## Candidate files

Every importer's `candidates` command (`api_results.py`, `dast_import.py`, `static_import.py`, `pw_results.py`, `cli_results.py`, `tg_results.py`; `mcp_probe.py` has always done the same)
writes one file in the run's `candidates/` and **merges** into it by candidate id: a fresh candidate replaces the one with the same id, a candidate that only the old file holds stays, and the summary
prints `kept_from_earlier` and `replaced` next to `candidates`, which is the number of candidates the file now holds. A rerun therefore never loses what an earlier pass found; `--replace` writes only the
fresh candidates over the file (the old overwrite). An id that another file of `candidates/` already holds is not written again: the summary counts it as `already_listed` and the note on standard error
names that file, because `findings.py add --candidate` and `dast_cmd.py replay` refuse an id that two files carry (the message names both files and says whether their content is identical or differs).
Keep a copy of a candidates file outside `candidates/`: a copy there makes every id in it a duplicate. An `api` candidate from a run that had a role carries a `role` field, and the role is part of its
id and its evidence file name, so the same failure found as two roles is two candidates; a run with no role keeps the ids it always had, and a finding keeps its own id (`DQ-`).

## Fields

Required:

| Field | Value |
|---|---|
| `title` | one line, at most 200 characters |
| `surface` | `web`, `android`, `ios`, `api`, `mcp`, `cli`, `telegram` or `security` |
| `kind` | `bug`, `security` or `observation` |
| `severity` | `critical`, `high`, `medium`, `low` or `info` |
| `confidence` | `high`, `medium` or `low` |
| `oracle` | a short id of what detected it, such as `pageerror`, `http-5xx`, `assertion`, `reflected-xss`; lower-case letters, digits, `-` |
| `oracle_level` | `1`, `2` or `3` (see the rules) |
| `route` | the route, screen, command or tool the finding belongs to |
| `signature` | a stable description of the failure, the same on every run; no timestamps or generated ids |
| `reproductions` | `{"passed": N, "attempts": M}` with `M >= 1` and `0 <= N <= M` |

Optional:

| Field | Value |
|---|---|
| `expected`, `actual` | text |
| `rule_id` | the scanner rule, text |
| `flow` | the flow id: letters, digits, `.`, `_`, `-` |
| `steps` | a list of strings, the way to reproduce |
| `evidence` | a list of paths of the form `evidence/<name>` relative to the run folder, letters, digits, `.`, `_`, `-` and `/` only, no `..` |
| `env` | `commit`, `browser`, `device`, `seed`, `spec_revision` (the MCP spec revision), `protocol_era` (the MCP protocol era); text or an integer each, no other key |
| `cwe` | `CWE-79` and the like |
| `location` | `uri` (absolute http, https, ws or wss URL without user info), `method`, `parameter`, `file` (relative path with `/`, no `..`), `line` (integer from 1) |
| `status` | `new` (the default), `known` or `muted` |

No other field is accepted. `route` and `location.uri` must not carry user info; the finding is refused
(exit 5), not masked.

## Computed keys

Never write these; they are computed, and a value that does not match is refused.

| Key | Meaning |
|---|---|
| `schema` | `deep-qa/finding@1` |
| `fingerprint` | the first 16 hex digits of a SHA-256 over surface, route, oracle and signature |
| `id` | `DQ-` and the first 8 digits of the fingerprint |
| `dedup_key` | for a `bug` or an `observation`, the fingerprint; for `security`, a hash of the CWE (else the rule id, else the oracle), the normalised URL (else `file:line`, else the route) and the parameter, so two scanners that report one hole agree |

## Rules

1. **Oracle levels.** Level 1 is a hard signal: an exception, `pageerror`, 5xx, crash, schema violation,
   a failing assertion, a security finding with proof. Level 2 needs confirmation first: a visual diff on a
   stable baseline, a metamorphic or differential check. Level 3 is model judgement of text or layout and
   may only report an `observation`; it never becomes a bug.
2. **No exploit, no report.** A `security` finding from any oracle that is not in the static list below needs at least one `evidence`
   path; the refusal names the oracle and the folder (`evidence/security/` or `evidence/dast/` for the security surface, `evidence/<surface>/` for the others). Static oracles (`sast`, `sca`, `secrets`, `iac`, `code-review`, and from the MCP, CLI and Telegram surfaces `description-lint`, `flag-drift`, `excessive-permissions`, `rug-pull` and the `tg-rule-*` reads) do not. `code-review` is for a weakness a reviewer read in the code with no scanner candidate behind it (do not file it under a scanner's oracle): a `security` finding from it needs no evidence file but must name where it was read, `location.file` (`location.line` is allowed), or it is refused with `a code-review finding names the file it read: location.file is required`; one reading confirms it, like the other static oracles. The dynamic names of the Telegram surface are `tg-seam-failure`, `stars-*`, `initdata-in-url` and `miniapp-foreign-origin-links`.
3. **Confirmation.** A finding is confirmed when it is a `bug` or `security`, not `muted`, and reproduced
   from a clean state at least twice (`passed >= 2`); a static oracle needs once (the triager stores the static `SEC-`, `MCP-`, `CLI-` and `TG-` candidates; the verifier stores the others, by its own count). Everything else stays in
   the report as unconfirmed or as an observation. Only confirmed findings count.
4. **Status.** `new` and `known` findings are reported; `muted` ones are stored but left out of every
   list and count (`findings.py update --status muted` sets it). Flaky means it passed on a retry from a clean environment; record it with the real
   numbers, do not round up.
5. **Evidence paths stay inside the run.** Put evidence under the run's `evidence/` folder and refer to
   it by the relative path.

## Masking

Before a finding is checked or stored, credential values in its free text are replaced by `***`. This
covers `title`, `signature`, `route`, `expected`, `actual`, `rule_id`, every entry of `steps`, every
text value of `env` and the query of `location.uri`. Masked: user info in a URL, `Bearer` and `Basic`
credentials, the values of secret-named query parameters, the value after a secret-sounding name in
`NAME=value`, `NAME: value` and `"name": "value"` form (a quoted value, a plain token, an object or
array, or a whole `Authorization` or `Cookie` header line), and the value after a command-line flag that
carries a secret. The words `true`, `false` and `null` stay. Masking is repeatable: masking masked text
changes nothing. The masked text is what is stored, reported and exported, and the fingerprint is computed
from it.

Next to the shapes, the values themselves are hidden: the value behind every `${VAR}` of a role in `scope.yml` and of a
target's `ownership.token` is replaced by `***` wherever text that a tool produced is written (findings, candidates,
evidence, ledger fields, the report, SARIF and JUnit), in its plain, URL-encoded, base64 and JSON-escaped spelling. A value
shorter than six characters is not hidden (it would hide ordinary words). A token the target echoes back in an error body
therefore never reaches a finding.

The limit is on length, not on meaning: a role value that is an ordinary word of six or more characters (a demo password such
as `sunshine`) is rewritten to `***` wherever it appears, in prose and in route text too. The fingerprint is computed from the
masked text, so two findings that differed only by that word can merge into one through the masked fingerprint, and a finding
can read oddly where the word was an ordinary one. Give a role a value that is not a word.

So name a secret by its variable (`$API_TOKEN`), never by its value. A pasted value is replaced by `***`,
and the recorded step no longer reproduces. A harmless value after a name that merely sounds secret can be
masked too; word the step differently if the value matters.

## Examples

A bug found by a failing assertion:

```json
{
  "title": "Order total shows 0.00 after a coupon is applied",
  "surface": "web",
  "kind": "bug",
  "severity": "high",
  "confidence": "high",
  "oracle": "assertion",
  "oracle_level": 1,
  "route": "/checkout",
  "signature": "total-zero-after-coupon",
  "flow": "checkout-coupon",
  "steps": [
    "Sign in as the customer role",
    "Add one item to the cart",
    "Apply coupon SAVE10",
    "Open the checkout page"
  ],
  "expected": "Total shows 49.90",
  "actual": "Total shows 0.00",
  "evidence": ["evidence/checkout-coupon/trace.zip", "evidence/checkout-coupon/total.png"],
  "reproductions": {"passed": 3, "attempts": 3},
  "env": {"commit": "a1b2c3d", "browser": "chromium", "seed": 42},
  "location": {"uri": "https://shop.example.test/checkout", "method": "POST"}
}
```

A weakness read in the code, stored with `add --file` (no scanner candidate, so no evidence file; the file it read is named):

```json
{
  "title": "Search term is concatenated into a SQL string",
  "surface": "security",
  "kind": "security",
  "severity": "high",
  "confidence": "medium",
  "oracle": "code-review",
  "oracle_level": 1,
  "route": "app/search.py",
  "signature": "search-sql-concatenation",
  "cwe": "CWE-89",
  "steps": ["Read app/search.py: the q parameter is formatted into the query text"],
  "reproductions": {"passed": 1, "attempts": 1},
  "location": {"file": "app/search.py", "line": 7}
}
```

A security finding with proof, reproduced twice out of three tries:

```json
{
  "title": "Search parameter is reflected without encoding",
  "surface": "web",
  "kind": "security",
  "severity": "medium",
  "confidence": "high",
  "oracle": "reflected-xss",
  "oracle_level": 1,
  "route": "/search",
  "signature": "q-reflected-in-results-page",
  "cwe": "CWE-79",
  "evidence": ["evidence/search/response.html"],
  "reproductions": {"passed": 2, "attempts": 3},
  "location": {"uri": "https://shop.example.test/search?q=test", "method": "GET", "parameter": "q"}
}
```

## When `add` exits 5 after storing the line

`add` stores the line first and then logs a `finding.added` entry through the guard. If the guard cannot
log it, `add` exits 5 with a message such as `guard refused finding.added` or `guard did not run`. The
finding is stored but the ledger has no entry for it, and a second `add` answers `"created": false` and
logs nothing. Repair it by hand: read the id from the stored findings, then append the entry yourself.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/findings.py" list --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/../qa-guard/scripts/qa_guard.py" ledger append --run "$RUN" --event finding.added --surface "$SURFACE" --detail "$DETAIL"
```

`$DETAIL` is a JSON object with the finding's `id`, `kind` and `severity` (here those of the first example above):

```json
{"id": "DQ-5ca7aa19", "kind": "bug", "severity": "high"}
```

If the message lists field problems instead, the finding was refused and nothing was stored: fix the
object and add it again.

## Outputs

`report.py build --run "$RUN"` writes three files into the run folder from the findings, the plan and the
ledger. It stops without writing when a stored finding is invalid, and writes the files anyway (and exits
5) when the ledger chain is broken, noting the break in the report.

**report.md.** The verdict marker, a one-line summary, the coverage table (every surface: detected,
capability, status, and the reason when it was not checked) with the line naming the IP-literal redirect as a residual risk,
the flows by status, the blocked origins (at most 50, from `candidates/web-*.json`), one row per
static scanner and one row per dynamic scanner (ZAP, Nuclei, dalfox and the role matrix; a replay shows as a replay of its scanner),
both from the ledger notes, with the limits a dynamic run cannot see past, confirmed findings by severity with evidence links, unconfirmed
findings, observations, generated tests, the cost and the policy counts. Text from
findings is flattened to one line, escaped and cut to 200 characters.

**findings.sarif** (SARIF 2.1.0). Only confirmed `security` findings. The rule id is `rule_id`, else `cwe`,
else `oracle`. `critical` and `high` map to level `error`, `medium` to `warning`, `low` and `info` to
`note`; a rule's `security-severity` is 9.5, 8.0, 5.5, 3.0 or 0.0 for the worst severity seen. The `dedup_key`
goes into `partialFingerprints` under `deepQa/v1`. The location is `location.file` (with `line` as the start
line) when given, else `location.uri`.

**junit/deep-qa.xml.** One test suite per surface (`deep-qa.<surface>`) and one test case per plan task. A
`skipped` or `blocked` task is a skipped case with its reason, a `failed` task is an error, and a task
that is not finished is skipped as "not finished". Every confirmed finding is a `failure` (its type is the
severity) on the surface's first `done` case, or on a case named `findings` when the surface has none, so a
finding never disappears behind a green task.

## Cost per confirmed bug

The report adds up the ledger: `tokens` of every entry, `usd` and `eur` of every entry that carries them
(anything that is not a positive finite number counts as zero). The cost per confirmed bug is the USD
total of the whole run divided by the number of confirmed findings, or `n/a` when there are none.
Observations, unconfirmed and muted findings are not in the divisor, and the spend of work that found
nothing stays in the dividend. Record `--tokens` and `--usd` on `model.stage` entries (see the Run section
of [SKILL.md](../SKILL.md)); without them the cost reads zero.
