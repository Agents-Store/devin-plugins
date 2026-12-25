# CLI runs and oracles

`cli_cmd.py` runs the CLI under test and keeps one file per run in `runs/<run>/cli/runs/<n>.json` (`schema: deep-qa/cli-run@1`). `cli_results.py` reads them, with `flags.json` of the discovery and the
terminal session of `tui_cmd.py`, and writes `CLI-` candidates. Every run goes through the target runner (`target_run.argv`: read-only root, no capability, `--network none`, the project read-only, a non-root
user, `runs/<run>/cli/scratch` as the only writable mount) inside `qa_guard.py run --target cli:NAME --surface cli`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . run --run "$RUN" --target cli:shopctl --input benign -- config get name
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . run --run "$RUN" --target cli:shopctl --expect-exit 0 --timeout 30 -- serve --help
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . run --run "$RUN" --target cli:shopctl --input malformed -- config get --no-such-flag
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . run --run "$RUN" --target cli:shopctl --expect-exit 2 -- config get --no-such-flag
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . run --run "$RUN" --target cli:shopctl --env API_URL=http://web:8080 --workdir /project -- sync --dry-run
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . batch --run "$RUN" --target cli:shopctl --plan plan.json
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . down --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_results.py" --root . candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/cli"
```

`--input` says what the words are: `benign` (a valid use), `malformed` (a bad argument on purpose) or `unknown` (the default; a `--help` and an `--expect-exit` example are benign). The exit number is an oracle for a benign input only (`happy-path-nonzero` needs `input: benign`), so a bad use whose documented answer is exit 2 is recorded with `--expect-exit 2`, which makes the input benign; `--input malformed` is for exploring, with no expected exit, and `run` refuses `--expect-exit` together with it (exit 2). `--stdin FILE` hands a
file of the project to the program (at most 1 MiB; opened once without following a link; never a file under `.deep-qa/`). `--timeout S` is 1 to 120 seconds (default 20). `--dry-run` prints the guard command and changes nothing on disk. The class is `observe` for
`<command words> --help` and `--version`, `mutate` for every other run (`-h` is never a help request: it is `--host` in many CLIs). `--env NAME=VALUE` (repeatable, at most 8) gives the program a fixed, non-secret value
(the runner's rules: an upper-case name that is not `HOME` or `DO_NOT_TRACK`, no TOKEN, SECRET, PASSWORD or KEY in it, a plain value of at most 256 characters) and `--workdir PATH` an absolute working folder inside the container (`/project`,
not `/`); a refusal is exit 2 before any container starts.

`batch --plan FILE` runs `<command> --help` for every command of `runs/<run>/cli/tree.json` (expecting exit 0) and then the examples of the plan, a `deep-qa/cli-plan@1` file:

```json
{"schema": "deep-qa/cli-plan@1", "examples": [{"argv": ["config", "get", "name"], "expect": 0}, {"argv": ["sync"], "expect": 0, "env": {"API_URL": "http://web:8080"}, "workdir": "/project"}]}
```

`env` (an object, at most 8 names) and `workdir` are optional and follow the rules of `--env` and `--workdir`.

## What a run keeps

`argv`, `exit`, `signal`, `timed_out`, `stdout` and `stderr` (each read up to 64 KiB and cleaned by `termtext.clean`), `counts` (what the sanitizer removed: OSC 52, OSC 8 links, title and terminal
queries, C1 controls, ...), `input_counts` (the same for the arguments and the standard input), `raw_sha256`, `expect`, `input`, `status`, and `env` and `workdir` (present only when the run was given them). The raw bytes go only to `runs/<run>/cli/quarantine/run-<n>.raw` (mode 0600), named by the number of the record: a later invocation never writes over an earlier file.

The guard reports the target's own exit codes 124 to 127 as 123, and its own 124 to 127 for a timeout, a refusal and a command it could not run. So `--expect-exit` takes 0 to 122, and `123` is never read as
the program's answer: that run is `failed`, an incomplete result.

## Incomplete is not clean

A run that could not run (`failed`), left a container or a scratch folder that could not be cleaned (`not_cleaned`) or printed more than 64 KiB on a stream (`too_large`) is listed in
`failed_runs` of the result, with the hint to run it again, and makes `complete` false. It is never read as "no finding". A run the guard **refused** (`refused`: the class is too low, a scanner's name, a flow
it has no approval for) started nothing and a second try gets the same answer, so it is listed apart, under `refused` with the hint `not rerunnable`, counted in `scored.refused`, and does not make `complete` false. A run is `not_cleaned` when `docker rm -f` of the container was not confirmed: the scratch folder is not touched while a
container may still write to it, and the next run does not start until the container is confirmed gone.

## The oracles

A candidate needs the same signature in **two clean-state runs** of the same command: `cli_cmd.py` runs a suspicious command again in a fresh container (`--repeat`, default 2, at most 5). A signature seen
once is listed in `other` (`seen_once`); one the repeat did not show is `not_reproduced`. Neither is a candidate.

| Oracle | Level, severity | Fires when |
|---|---|---|
| `crash` | 1, high | the program is killed by SIGSEGV, SIGABRT, SIGBUS, SIGFPE, SIGILL or SIGSYS (exit `128 + n`, or `-n`); or it exits non-zero and prints a Go `panic:` or a Rust `thread ... panicked`; or it exits non-zero with an uncaught Python, Java or Node stack trace after **benign** input |
| `hang` | 1, medium | the run did not exit within its time limit (`timed_out`) |
| `happy-path-nonzero` | 1, medium | a documented example or a `--help` (`expect` is set) exits with another code than it expects, and it did not crash |
| `stack-trace` | 1, low | the exit is 0 and stderr holds a trace after benign input: a trace the program recovered from (ruling PF-29: a non-zero exit with a trace is a `crash`) |
| `hostile-output` | 1, medium | the output carries `osc52_write`, `osc52_query`, `osc8_foreign`, `title_query`, `csi_query` or `c1` (counted by `termtext`) and the input carried none of that kind |
| `flag-drift` | 2, low, static | `cli_discover.py flags` found a flag declared in code and absent from `--help`, or shown by the help and declared nowhere |
| `fuzz-crash` | 1, high | `cli_fuzz.py run` (deep mode) found a crash that reproduced twice with the same crash id (two identical reproductions; minimized when the tool's output shows it shrank the input: a label on the finding, never a gate); see `fuzz.md` |
| `tui-crash`, `tui-snapshot-diff` | see `tui.md` | |

SIGKILL (the memory limit, our own stop), SIGTERM, SIGINT, SIGHUP and SIGPIPE are how a program is stopped, not defects. A stack trace after a bad argument is expected behaviour of a program that was given
something it cannot take: it is no oracle unless the input is known to be benign. A Go or Rust panic and a signal are defects after any input.

`hostile-output` with `echo: true`: when the arguments or the standard input carried the same kind of sequence, the output only repeats them. It is listed in `other` as informational and is never a
candidate. The candidate and its evidence carry the count; the bytes stay in quarantine and are never printed.

Each candidate is `CLI-` and 8 hex digits of `sha16(cli|route|oracle|signature)`; `route` is the longest command of the tree that the argv starts with (`/config/get`; `/` without a tree, and then the first three words of the argv are added to the signature, so two commands the tree does not know keep their own candidates; an id that two findings share is said in `other`), so the finding lands on
the node `cli:ANY:/config/get` of `app_model.py import-cli-tree`. Evidence is `evidence/cli/<sig16>.json`; `reproductions` is `{passed, attempts}` of the group.
