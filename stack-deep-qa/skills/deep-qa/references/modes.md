# Run modes and budgets

These numbers began as hypotheses taken from the research. Five pilots calibrated the action limits
(spec section 6.5; the table of old values and evidence is in `LEARNINGS.md`); the token budgets are
still the first hypotheses, because no pilot logged tokens (see the next paragraph). `state.py` holds
the same numbers in `MODES` and `SURFACE_LIMITS`, and a test keeps this file and the code equal.

A run stops asking for model work when its token budget is exhausted. `state.py budget` exits 4
at that point, and with `--surface` it exits 4 when that surface's limit is reached.

Tokens count only when something logged them: any ledger entry of the run, or of a surface, that carries positive
`tokens` makes it measured (a `model.stage` entry written with `--tokens` is the usual one, see the Plan and budget
step of the deep-qa skill). When no entry of the run, or of a surface, carries tokens, `state.py budget` prints `null` with
`"tokens_measured": false` for them (and the report's cost section says `unmeasured`): that is not zero use, it is
no measurement.

| Mode | Run token budget | Covers |
|---|---|---|
| quick | 2,000,000 | detection, static analysis, smoke flows for the main roles |
| standard | 8,000,000 | every surface in scope |
| deep | 25,000,000 | plus fuzz stages, the deep AI security pass, cross-surface chains |

Per-surface limits count guarded actions (`action.start` entries plus the `count` of `actions`
entries in the run's ledger) and tokens. A dash means no limit. iOS takes Android's numbers
(the author's call).

The security budget of 80 actions counts the guarded dynamic runs only: one for each ZAP, Nuclei or dalfox run and
one for each replay of a candidate (a candidate needs two reproductions, so 80 covers about thirty candidates and the
scans around them). Static scanners and ledger notes are not actions.

| Surface | Actions | Tokens |
|---|---|---|
| web | 200 | 2,000,000 |
| android | 100 | 1,500,000 |
| ios | 100 | 1,500,000 |
| api | 500 | — |
| mcp | 400 | — |
| cli | 300 | — |
| telegram | 80 | — |
| security | 80 | — |
