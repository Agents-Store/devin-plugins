# Triage

A candidate is a scanner's opinion about one rule at one file and line. A finding is what a person (or the triager agent)
decided to stand behind. Read the code at the candidate's `location` before deciding. Never decide from the title alone.

## Decisions

| Decision | When | Stored as |
|---|---|---|
| `accept` | the code is reachable in the shipped app and the weakness is real | a finding with status `new` |
| `known` | real, and the team already tracks it | a finding with status `known` |
| `reject` | not real or not shipped: a test fixture, a demo value, a rule that does not apply to this code | nothing; the reason goes to `triage.json` |
| `duplicate` | the same weakness as another candidate you decided on | nothing; `triage.json` records `of`, the id of the candidate it repeats (an existing candidate of the same kind, never itself) |

Write a reason of one sentence that names what you checked ("input reaches `subprocess.run` in app/jobs.py", "the file is
under tests/ and never deployed"). A reason is masked before it is saved, but never put a secret value in one. The importer
refuses a reason for a secret candidate that states its length or its first characters ("40 chars", "starts with ...").

An `accept` or `known` entry may also carry:

- `severity` (`critical`, `high`, `medium`, `low` or `info`): your rating, which replaces the scanner's and is recorded as the
  step "Rated by the triage decision".
- `title` (1 to 160 characters, one line) and `expected` (1 to 300 characters): a human title and a fix note for the stored
  finding, in place of the scanner's raw title.

The stored finding also keeps your reason as its last step, `Triage reason: <reason>`. Any other key in an entry is a usage error,
and so are `severity`, `title` or `expected` on a `reject` or `duplicate`, and `of` on anything but a `duplicate`.

### Dynamic candidates

`static_import.py add` also takes a `DAST-` id that `dast_import.py candidates` wrote to `candidates/*.json`, so a scanner's
noise (a missing header reported on thirteen routes) leaves a record. Only `reject` and `duplicate` are allowed for it; `accept`
and `known` are a usage error: confirm it first (`dast_cmd.py replay` twice, then `findings.py add --candidate`), because a
dynamic finding needs two reproductions. A `duplicate` of a `DAST-` id names another `DAST-` id in `of`.

## By oracle

- `sast` (Opengrep): follow the value. A `shell=True` call with a constant string is `reject`; one that takes a request
  field is `accept`. Our rules are listed in [rules](rules.md).
- `sca` (OSV-Scanner, Trivy): a vulnerable package that the app never loads (a build tool, a test dependency) is `known`
  or `reject`, with the reason. The candidate carries `package`, `version` and, when the scanner gives one, `fixed_version`, its
  title is `NAME@VERSION: <advisory id>` and its `expected` is the upgrade; the SARIF in `evidence/security/<tool>/` holds the
  full advisory. One advisory that both scanners report (a GHSA id from one, a CVE id from the other) is one candidate: it
  names the other scanner in `also_reported_by` and every id in `advisory_ids`, and the summary's `merged` counts the folded
  ones.
- `iac` (zizmor, Trivy misconfiguration): a Trivy candidate is titled `<rule id>: <the rule's name>`; Trivy reports line 1 for a
  Dockerfile misconfiguration whatever the instruction, so find the instruction in the file. A workflow or Dockerfile weakness counts when the file is used. Read the
  workflow trigger before you accept a template injection: a `push` to a protected branch is not an attacker.
- `secrets` (Betterleaks, TruffleHog): a placeholder, a documented example key or a test credential is `reject`
  ("demo value"). Anything that looks issued is `accept`, with severity `high` or more. A generic rule that the scanner did
  not verify (a generic key, a private key block, a password, a JWT) in a test, example or doc path (a folder named `test`,
  `tests`, `__tests__`, `spec`, `fixtures`, `testdata`, `mocks`, `examples`, `docs` or `samples`, or a file ending `.example`,
  `.sample`, `.md` or `.rst`) is rated `low` and its title ends with `(path looks like a test, example or doc)`. It stays in the
  list with the same id, so check it and rate it back with `severity` when the value is real. A provider's own key shape, a cloud
  key id, a bot token or a verified result keeps `high` wherever it sits.

## A secret is reported without its value

The scanners can quote the secret; the importer never does.

- A secret candidate's title is `Secret detected: <rule>`, its signature is `rule|file|line`, and the scanner's own message
  is dropped. Evidence holds no snippet and no `Raw`.
- In your reason, the report and the chat, name the file, the line and the rule. Do not paste, quote or retype the
  value, a prefix of it or its length.
- `known` and `accept` do not rotate anything. A credential that was committed is not fixed by editing the file: tell the
  human to revoke it at its source. Reading git history for older copies is not part of this surface.
- If a value ended up in a place it should not, mask it and say so in the report instead of copying the text around.

## Limits

`skipped` counts files and lines the importer could not read; `over_limit` counts results beyond 2000 candidates (the most
severe stay), and `over_limit_by_severity` says how severe the dropped candidates were: a dropped `high` or `critical` is a
reason to split the scan or ask the human. A rerun of `candidates` refreshes candidates of the same id in place; nothing is lost
and the decisions live in `triage.json`. A scanner that was skipped or whose output could not be read is not a pass: say which in the report.
