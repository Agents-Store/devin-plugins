# A CLI run of Acme Corp's `shopctl`

Acme Corp's repository also holds a command-line program, `shopctl`, written in Go with Cobra and built to `dist/shopctl`, and a full-screen order browser behind `shopctl ui`. The human asks for a deep QA pass in
deep mode. The agent works from the project root. Demo data only; outputs are abbreviated, `...` marks what is left out. The run `20261214-100000-abcd` is already created, the scope is saved and confirmed. Paths are
relative to the project.

## 1. The scope names the program

```yaml
version: 1
project: acme-shop
targets:
  - id: shopctl
    kind: cli
    match: shopctl
    env: local
    classes: [observe, mutate, active-scan]
    run: [shopctl]
    binary: dist/shopctl
```

`run` is an argument list, never a shell line; `binary` is a path inside the project that the runner mounts read-only into a plain image. `detect.py` named the framework `cobra` for the `cli` surface.

## 2. Discover every command

```console
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/cli_discover.py" --root . tree --run "$RUN" --target cli:shopctl --framework cobra
...
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/cli_discover.py" --root . flags --run "$RUN" --source ./cmd --framework cobra
...
$ python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/app_model.py" --root . import-cli-tree --file ".deep-qa/runs/20261214-100000-abcd/cli/tree.json"
...
```

The agent passed `--framework cobra`, the name detection gave, so the tree came from Cobra's own completion protocol (`__complete`) instead of `--help` alone: twelve commands, `completion` and `help` included. `flags`
read the parser's source with ast-grep and found a hidden `--debug-dump` flag that the help does not show: a `flag-drift` candidate of level 2. The import made every command a node `cli:ANY:/<command path>`. The tree is
`complete`; had a command name carried a hidden character, the tree would have said it is not.

## 3. Run it with benign and with malformed input

```console
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/cli_cmd.py" --root . run --run "$RUN" --target cli:shopctl --input benign --expect-exit 0 -- config get name
...
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/cli_cmd.py" --root . run --run "$RUN" --target cli:shopctl --input malformed -- greet ""
...
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/cli_results.py" --root . candidates --run "$RUN" --dir ".deep-qa/runs/20261214-100000-abcd/cli"
...
```

The first run held its expectation. The second printed a Go `panic:` and exited 2: a defect after any input, so `cli_cmd.py` ran the command again in a fresh container and saw the same signature, and `cli_results.py`
made a `crash` candidate on the node `cli:ANY:/greet`. A Python-style trace after a malformed argument would have been expected behaviour and no oracle. Every byte the program printed went through `termtext.clean` first.

## 4. The terminal program

```console
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/tui_cmd.py" --root . up --run "$RUN" --target cli:shopctl --driver auto -- ui
...
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/tui_cmd.py" --root . step --run "$RUN" press Enter
...
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/tui_cmd.py" --root . step --run "$RUN" expect-text "Orders" --timeout 10
...
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/tui_cmd.py" --root . down --run "$RUN"
...
```

`--driver auto` took tui-test because its container stayed up. The steps ran at class `mutate` through the guard; the screen read `Orders`; nothing in the clipboard or the title. No tape was built.

## 5. Fuzz, in deep mode only

```console
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/cli_fuzz.py" --root . corpus --run "$RUN"
...
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/cli_fuzz.py" --root . run --run "$RUN" --target cli:shopctl --lang go --budget 120
...
```

In a standard-mode run the second command would have exited 4: fuzzing refuses unless the mode is `deep`. Here it is deep. The module is vendored (the container has no network), so Go built the harness. The fuzzer found no
new crash in 120 seconds; the seed `greet ""` failed while Go checked the seed corpus, and it reproduced twice with the same crash id, so the candidate is a `fuzz-crash` and says `(not minimized)`: a seed failure is
never shrunk. The seeds were assembled at run time from fragments and the run's nonce; no corpus is stored.

## 6. Verification and regression files

```console
$ python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/codify.py" --root . plan --run "$RUN"
...
$ python3 "${CLAUDE_SKILL_DIR}/../cli-qa/scripts/cli_cmd.py" --root . regress --run "$RUN" --target cli:shopctl
...
```

The verifier ran the recorded argv of the crash twice in fresh containers and counted the reproductions itself. `codify.py plan` wrote `tests/bats/deep-qa/cli-<12 hex>.bats` for the benign run and a `tui-<12 hex>.bats` file
for the passed session; `regress` ran them in the runner with the pinned bats trio, and only the files that passed were copied into the project. Nothing of the trio is vendored: the human sets `BATS_LIB_PATH` in the
project's own CI.
