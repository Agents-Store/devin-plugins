# State protocol

All state is files in `.deep-qa/` at the root of the project under test. Nothing is written to the
plugin's own folder, which changes when the plugin is updated. The scripts write JSON atomically (a
temporary file, then a rename) and take a lock for every file that several agents may write; a `.lock`
file next to a state file is the lock, not data.

## The tree

```text
.deep-qa/
├── .gitignore               written by `state.py init`
├── scope.yml                written by the human only
├── scope.draft.yml          written by `detect.py --draft` for the human to review
├── approvals/               apr-<8 hex>.json by `qa_guard.py approve grant` only; confirm-<run>-<16 hex>.json by `scope confirm` only
├── app-model.json           the app model; its schema is defined by plan 2
├── leases.json              rented machines (lease.py): one record per lease, no secret; the doctor reads it
├── leases/                  mode 0700: each live lease's known-hosts file and lock files, removed with the machine (the deadline's key file is NOT here: it is in ${XDG_STATE_HOME:-~/.local/state}/deep-qa/leases/<hash of the project root>/, outside the project)
├── cache/
│   ├── surfaces.json        written by `detect.py --write`
│   ├── doctor.json          written by `doctor.py --save`
│   ├── ownership.json       ownership proofs, one per target id, written by `ownership verify`
│   └── buckets/<run id>/    rate-limit state per target (`<target id>.json`), written by the guard; guarded state, like ownership.json
└── runs/<run id>/
    ├── plan.json            tasks, statuses, token budget
    ├── ledger.jsonl         append-only, hash-chained; written through the guard
    ├── findings.jsonl       one finding per line, written by `findings.py add`
    ├── evidence/            traces, screenshots, response bodies; referenced by findings (`android/` and `ios/` for a device)
    ├── device.json          the run's one device (mobile-qa): backend, serial or simulator id, app; no host, address or login
    ├── mobile/              the built app, Maestro and Monkey output, the traffic capture of the device (mobile-qa)
    ├── report.md            written by `report.py build`
    ├── findings.sarif       confirmed security findings, SARIF 2.1.0
    └── junit/deep-qa.xml    one test suite per surface
```

A run id is `YYYYMMDD-HHMMSS-xxxx` in UTC, with four hex digits. `.gitignore` holds exactly:

```text
*
!.gitignore
!scope.yml
```

so the human may commit `scope.yml` and nothing else leaves the machine through git.

## plan.json

Created by `state.py new-run`, changed by `plan add` and `plan set`, read by `plan show`, closed by `end-run`. The plan subcommands are `plan add --run R --surface S --title T` (it prints the task id), `plan set --run R --task ID --status S [--reason TEXT]` (`--run`, `--task` and `--status` are all required; `S` is one of `pending`, `running`, `done`, `skipped`, `failed` or `blocked`, which the help of `--status` lists) and `plan show --run R`; `plan list --run R` is an alias of `plan show` (the same JSON and exit codes). Task ids are
`t01`, `t02`, and so on, in the order they were added. `plan set` replaces the reason (omitting `--reason` clears it). `ended_at` appears after `end-run`. A run is
unfinished (and `resume` offers it) while it has no `ended_at` and has no tasks or a task that is
`pending` or `running`.

```json
{
  "schema": "deep-qa/plan@1",
  "run_id": "20261203-120000-abcd",
  "mode": "standard",
  "created_at": "2026-12-03T12:00:00Z",
  "token_budget": 8000000,
  "tasks": [
    {
      "id": "t01",
      "surface": "web",
      "title": "Check the web surface",
      "status": "skipped",
      "reason": "no Docker engine: the sandbox needs one",
      "updated_at": "2026-12-03T12:03:10Z"
    },
    {
      "id": "t02",
      "surface": "api",
      "title": "Check the API surface",
      "status": "pending",
      "reason": null,
      "updated_at": "2026-12-03T12:03:10Z"
    }
  ]
}
```

Statuses: `pending`, `running`, `done`, `skipped`, `failed`, `blocked`. Surfaces: `web`, `android`, `ios`,
`api`, `mcp`, `cli`, `telegram`, `security`. Token budgets by mode are in [modes](modes.md).

## cache/surfaces.json

Written by `detect.py --write` (and by `--draft`). `evidence` lists the files and signals that led to
a surface; `compose` lists compose files found; `truncated` is true when the walk stopped at its file
limit. `ids` holds the names the draft uses: `mcp`, `cli`, `android`, `ios`, and for a route-served endpoint `mcp_path` (the URL path of the MCP endpoint) and `openapi_path` (where a route serves the OpenAPI document).

```json
{
  "schema": "deep-qa/surfaces@1",
  "root": ".",
  "truncated": false,
  "surfaces": [
    {
      "surface": "web",
      "framework": "nextjs",
      "path": ".",
      "evidence": [{"file": "package.json", "signal": "npm:next"}],
      "ids": {}
    }
  ],
  "compose": []
}
```

## cache/doctor.json

Written by `doctor.py --save`. Shortened here to two checks and three capabilities; the real file has one entry
for every check and every capability (the security surface has two: `security-static` and `security-dynamic`). Check statuses are `ok`, `warn`, `missing`, `fail` and `n/a`; a
capability is `ok`, `limited` or `unavailable`. `skill_installed` says whether the surface skill is
present, which decides whether a task is skipped as "no surface skill in this version". Environment
variables are reported as set or not set, never with their values. The report folds the two security capabilities into its one `security` row: the static half's status, `limited` when the dynamic half is not ready.

```json
{
  "schema": "deep-qa/doctor@1",
  "checks": {
    "kvm": {"status": "missing", "detail": "KVM not present"},
    "docker": {"status": "ok", "detail": "engine 29.8.2"}
  },
  "capabilities": {
    "android": {
      "status": "unavailable",
      "backends": [],
      "reason": "no emulator backend: local needs KVM, Java 17+; or set DEEP_QA_KVM_SSH or the Scaleway keys",
      "skill_installed": false
    },
    "security-static": {
      "status": "ok",
      "backends": [],
      "reason": "docker available",
      "skill_installed": false
    },
    "security-dynamic": {
      "status": "limited",
      "backends": [],
      "reason": "not ready: zap, nuclei, dalfox, egress; provision.py install --tool NAME for each (the human must agree)",
      "skill_installed": false
    }
  },
  "guard": {"schema": "deep-qa/guard-doctor@1", "lock_selftest": "ok"}
}
```

## ledger.jsonl

One JSON object per line. Every entry has `seq`, `ts`, `event`, `prev` and `hash`; the hash covers the
previous hash and the entry, so an edited or removed entry in the middle breaks the chain (cutting
entries off the end does not). The guard writes `action.check`, `action.start`, `action.end`,
`action.refused`, `approval.granted`, `ownership.verified`, `ownership.failed` and `backoff`; the
agent adds the events below through `qa_guard.py ledger append`. The guard's own events are refused
there. Field lists of the guard's events: [guard-contract](../../qa-guard/references/guard-contract.md).

| Event | Added by | Fields the report and the budget read |
|---|---|---|
| `run.start`, `run.end` | `state.py new-run`, `end-run` | `detail` (mode, token budget, task counts) |
| `model.stage` | the agent | `model`, `surface`, `tokens`, `usd`, `eur`, `detail` |
| `actions` | the agent | `surface`, `count` (actions taken outside `run`) |
| `blocked_by_policy` | the agent | `surface`, `detail` (the stage) |
| `budget.stop` | the agent | `surface`, `detail` |
| `finding.added` | `findings.py add` | `surface`, `detail` (id, kind, severity) |
| `test.generated` | the agent | `surface`, `detail.path` |
| `lease.created`, `lease.deleted` | `lease.py` | `surface` (the lease record's own: `android` for Elastic Metal, `ios` for a Mac; an entry already written in a hash-chained ledger stays as it was, so a run of an earlier build shows `android` for an iOS lease), `eur` (reserved at creation; the actual cost at deletion), `detail` (`lease`, `kind`, `zone`, `offer`, `server_id`, `deadline_at`, times); the report's `Machines` section and the run budget read them |
| `note` | the agent | `detail` |

`surface`, `model`, `tokens`, `count` (non-negative integers), `usd` and `eur` (not negative) and `detail`
(a JSON object) are stored when given. Tokens count against the budget per run and per surface; actions
are the `action.start` entries plus the `count` of `actions` entries. A run or a surface whose entries carry no
tokens is unmeasured, not zero: `state.py budget` prints `tokens: null` with `tokens_measured: false` for it, as
`modes.md` says. A stage entry with its cost looks
like this:

```json
{
  "seq": 2,
  "ts": "2026-12-03T12:04:30Z",
  "event": "model.stage",
  "surface": "web",
  "model": "example-model",
  "tokens": 120000,
  "usd": 0.84,
  "detail": {"stage": "flows"},
  "prev": "6c51ab2b8fd2b7be1aed3d026020e30412259e5e7263afe8fe468ff3eb4a310c",
  "hash": "28ae108e79f59ba4a779e50186940aa7021c24541bf5b5940595a4b6894ee1fe"
}
```

## Approvals

`approvals/apr-<8 hex>.json` is written by `qa_guard.py approve grant` and by nothing else. It binds one
human answer to one run, one target id, one action class, one flow and one scope hash. The default
lifetime is 120 minutes, at most 24 hours. Editing `scope.yml` changes the hash and so ends every
approval. `answer` is the human's own words.

```json
{
  "id": "apr-7c01ea31",
  "run_id": "20261203-120000-abcd",
  "target_id": "prod",
  "action_class": "mutate",
  "flow": "checkout",
  "answer": "Yes, run the checkout flow on production with the test account only.",
  "granted_at": "2026-12-03T12:10:13Z",
  "expires_at": "2026-12-03T14:10:13Z",
  "scope_sha256": "9a5da0dad44b00a4bafda0963b65aa0891829818ca7c521952138395ab0159b2"
}
```

## Ownership proofs

`active-scan` and `exploit` on a target that is not local need proof that the human controls it. The
proof is cached for a day in `cache/ownership.json`, keyed by target id, and is valid only for the same
target id, match, method and token. The file holds the hash of the token, never the token.

```json
{
  "staging": {
    "target_id": "staging",
    "method": "well-known",
    "ok": true,
    "checked_at": 1796342543.2,
    "match": "https://staging.example.test/api",
    "token_sha256": "3f786850e387550fdab836ed7e6dc881de23001b3f786850e387550fdab836ed",
    "detail": "token found at https://staging.example.test/.well-known/deep-qa.txt"
  }
}
```

## What is never stored

No secret value: scope credentials are `${VAR}` references, wrapped command lines are redacted before
they reach the ledger, and free text of findings is masked ([findings-format](findings-format.md)). No
absolute path of the machine in a finding. Nothing outside `.deep-qa/`.
