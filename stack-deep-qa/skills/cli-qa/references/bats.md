# Regression files for the CLI (bats)

`codify.py plan` turns what a run proved about the command line into `tests/bats/deep-qa/<name>.bats` files for the project's own CI. `cli_cmd.py regress` runs them in the runner, so that **only a file that
passed counts** (as a Hurl file counts only when its newest report says `success: true`).

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . run --run "$RUN" --target cli:shopctl --expect-exit 0 -- config get name
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/codify.py" --root . plan --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . regress --run "$RUN" --target cli:shopctl
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . regress --run "$RUN" --target cli:shopctl --dir tests/bats/deep-qa --timeout 600
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_cmd.py" --root . regress --run "$RUN" --dry-run
```

`regress` is also spelled `bats`; this page writes `regress` because the guard reads the word `bats` as the tool of its table wherever it stands among a command's words (a documented line must not carry one).

## What becomes a file

- **A CLI run whose expectation held**: a `runs/<n>.json` of `cli_cmd.py` with `status: ok`, an `expect` equal to its exit, benign input, no timeout, no standard input, and the same exit and the same
  output in every record of that command (a command that printed different things in different runs has no file, and a note says so). The file `run`s the argv (`run --separate-stderr -- "${QA_PROGRAM[@]}" 'word' ...`), asserts the exit (`assert_success` or `assert_failure N`) and the output (`assert_output -- 'text'`
  for a one-line output, `assert_output --partial -- 'first line'` for a longer one). The output is left out of the assertion, with a note, when it holds anything the sanitizer removed, a masked value, a
  secret value or a character that cannot be written (a tab, a carriage return).
- **A terminal session whose steps all passed** (the tui-test driver, a complete session, no crash at the end): the file starts the session with a plain `run "$TUI_TEST" --session S run --cols 120 --rows 40 -- "${QA_PROGRAM[@]}"` (`tui-test run` spawns the session in a daemon and returns, so there is no background job and bats' descriptor 3 is not held), runs each step with the commands of
  `TUI_COMMANDS` in `tui_cmd.py` (`run "$TUI_TEST" '--session' 'S' 'type' '--json' '--' 'text'` and `assert_success`; an `expect-exit N` step waits for the exit and then asserts `--regexp '"exited":N[,}]'` on `state` (a closing delimiter: a bare `"exited":1` also matches 10 to 19 and 127), because `expect exit-code` fails for a `run` session) and a `teardown` closes the session whatever happened. A tmux session has no bats form (a note says so). No tape is ever written.
- The program words come from the confirmed scope (`run` of the target). The file name is `cli-<12 hex>.bats` or `tui-<12 hex>.bats`.

## Everything the CLI said is data: one single-quoted word, or the case is dropped

A `.bats` file is shell that the user runs, and bats reads it line by line, so a value that reached it raw would be code. Every value (a program word, an argv word, an expected output, the text a step types) is
written by `shell_word` as one single-quoted word, a quote as `'\''`. A value with a NUL, a newline or carriage return, any other control character, a format character (zero width, bidi), a line or paragraph
separator, a surrogate or a private-use or unassigned code point, or one of more than 2,000 characters, **cannot be written**: the case is dropped with a reason in `plan["bats"]["dropped"]` (an expected
output that cannot be written only loses its assertion). File names, session names and the title of a test are letters, digits and `._:-` and never a value of the program; the run id in the header is a run id. No
file is written whose text the masker or a secret value of the project would change.

## The dependencies are not vendored

A file prints the pinned bats trio (bats-core v1.14.0, bats-support v0.3.0, bats-assert v2.2.4, each with its commit, read from `tools.lock.json`) and loads the two libraries with
`bats_load_library`, which looks in `BATS_LIB_PATH`. Install the three yourself and point `BATS_LIB_PATH` at the folder that holds `bats-support` and `bats-assert`; `plan` prints them as
`dev_dependencies`. Nothing of them is copied into the project.

## How `regress` runs them

In the runner, as every call to the CLI: a read-only root, no capability, `--network none`, a non-root user, the project read-only, class `mutate`. The pinned trio is mounted read-only under the runner's tool folder (`<tools>/bats`,
`<tools>/bats-support` and `<tools>/bats-assert`, the folder itself is `BATS_LIB_PATH`), the tui-test folder too when a file calls it (`TUI_TEST` names its binary). The scratch folder
`runs/<run>/cli/scratch` is the only writable mount: it holds a **copy of the project** (the working folder of the tests, so they may write; folders are 0700 and files 0600, 0700 where the source had an execute bit, so a private `.env` stays private and nothing is open to group or other; the scratch folder itself is narrowed to 0700 before the copy; a link is never followed and never copied, a socket or
pipe is left out, `.git`, `.deep-qa`, `node_modules` and caches are left out, at most 5,000 files, 2,000 folders and 64 MiB), the files that run and the JUnit report (`--report-formatter junit --output /scratch/out`).

The program under test runs in **its own image when that image has bash** (`test -x /bin/bash`, `observe`); otherwise the result is `unsupported: no bash in the image`. Only `test` missing (exit 126 or 127) or `test` finding no bash (exit 1) is that answer; an engine or image failure (123), a refusal by the guard and a timeout are an incomplete result. A `binary` target runs in the pinned
`debian-slim`. The container is removed and confirmed gone before the report is read; the folder is emptied before and after; a container that is not confirmed gone makes the run `not_cleaned` and no
file passes.

`runs/<run>/cli/bats/<n>/result.json` (`deep-qa/cli-bats@1`) holds, for each file, its SHA-256, the tests, failures and skips, and `passed`. A file passed only when the run finished, the report names it,
it ran at least one test and none failed or was skipped. `codify.py` copies a file only when the **newest** result that names it says it passed **with the same SHA-256** (an edited file is not the file that
passed); a newest result that cannot be read stops the search; a failing file is listed in `plan["bats"]["not_passed"] ` and is not copied.

## Recorded live (task 19)

bats-core 1.14.0 with bats-support 0.3.0 and bats-assert 2.2.4 (the pinned trio, mounted read-only into the program's own `python-slim` image, `--network none`) ran four generated files and all four passed:
three CLI files (`greet Eve`, `echo hello`, `config get name` of the clean fixture) and one terminal-session file (press `j`, expect `Customers`, press `q`, wait for the exit, expect exit code 0, with the pinned tui-test).
`bats_load_library bats-support` and `bats-assert` found the libraries through `BATS_LIB_PATH` (the trio's mount folder); the project copy in the scratch folder was readable and writable by the container user (the
host process was root and handed it over by descriptor); the JUnit report names each file (`files` of `result.json` is keyed by file name with its tests, failures and skips; `tests/fixtures/cli/live/bats-result.json`). The bats
run takes about a second. The terminal file the first generator wrote did not work against the real tui-test: it started `tui-test run` as a background job and asserted `expect exit-code`, and `run` returns while the
code is not tracked; the file now starts the session with a plain bats `run` and asserts `--regexp '"exited":N[,}]'` on `state` (a closing delimiter: a bare `"exited":1` also matches 10 to 19 and 127) (`tests/fixtures/cli/live/bats-tui-session.bats`). With no background job there is no descriptor 3 to hold.
Pending: a file for a program whose image has no bash (`unsupported: no bash in the image` is covered by unit tests only).
