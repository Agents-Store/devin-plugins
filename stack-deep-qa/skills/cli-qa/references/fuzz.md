# Fuzzing the CLI (deep mode)

Fuzzing sends a great many inputs, so `cli_fuzz.py run` **refuses unless the run's mode is `deep`** (exit 4, the mode is in the message; a run with no readable plan counts as not deep). It runs in the
runner (`--network none`, a read-only root, a wall-clock timeout, the scratch folder as the only writable mount; the project copy in it is private: folders 0700, files 0600, handed by descriptor to the container user when this process is root) inside `qa_guard.py run --class active-scan`. The class is declared by the wrapper; the guard
does not read `go test -fuzz`, `cargo fuzz` or a Python script, so that declaration is its only control, the same trust gap the README states for an agent-declared command.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_discover.py" --root . tree --run "$RUN" --target cli:shopctl
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_fuzz.py" --root . corpus --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_fuzz.py" --root . run --run "$RUN" --target cli:shopctl --lang go --budget 120
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_fuzz.py" --root . run --run "$RUN" --target cli:shopctl --lang go --budget 300 --package cmd/shopctl --entry cobra:rootCmd --minimize 20
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_fuzz.py" --root . run --run "$RUN" --target cli:shopctl --lang python --main src/shop/cli.py --budget 120
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_fuzz.py" --root . run --run "$RUN" --lang go --budget 60 --dry-run
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_results.py" --root . candidates --run "$RUN" --dir ".deep-qa/runs/$RUN/cli"
```

## Seeds

`corpus` reads `runs/<run>/cli/tree.json` and writes `runs/<run>/cli/fuzz/seeds.json` (under `.deep-qa/`, never in the plugin tree; at most 300 seeds and 256 KiB): the bare command (`missing-required`
when the command has a required argument), each flag alone with a typed placeholder, the boundary values of every flag that takes a value and of every positional argument of a command, the others getting a plain word; the positional of the ROOT command gets none, because the root's arguments are the words of the command tree (empty, `0`, `-1`, 2^31, 2^63, a string of 1,000 characters, a path
with `..`), flags whose help says they exclude each other, and one standard-input blob. Every seed is built **at run time from fragments and the run's nonce**: no corpus of attack strings is kept in a file, a
fixture or a test. The standard-input seed is for `cli_cmd.py run --stdin FILE` (the Go and Python harnesses fuzz the command line).

## The harnesses

- **Go** (`--lang go`): a generated `FuzzRun(f *testing.F)` in a copy of the project (never in the project) takes a blob, splits it at NUL into the words of a command line and runs the command object:
  `cobra:NAME` (the one `var NAME = &cobra.Command{` of the package, found by the harness) or `--entry func:NAME` (`func(args []string)`), `func-int:NAME`, `func-err:NAME`. The run is
  `go test -mod=vendor -run=^$ -fuzz=FuzzRun -fuzztime=<budget>s -fuzzminimizetime=<minimize>s -timeout=<budget + minimize + 60>s` with the caches in the scratch folder (without `-timeout` Go stops at 10 minutes, whatever the budget). The seeds are corpus files whose every byte is a `\xNN` escape.
  `unsupported` when the module is not vendored (`vendor/modules.txt`: the container has no network, so `go mod vendor` and commit it), when the target is a `binary` (the pinned `debian-slim` has no Go) and
  when the image has no `go` (the probe exits 126 or 127; an engine or image failure, 123, a guard refusal or a timeout is an incomplete result, never "no go").
- **Python** (`--lang python --main FILE`): `python_harness_text(main_path)` is a Hypothesis test, `@given(st.lists(st.text()))`, over the project's `main(argv)`. `SystemExit` (what an argument parser
  does with a usage error or `--help`) and `argparse.ArgumentError` are allowed; every other exception is a crash. The pinned Hypothesis site is mounted read-only under the runner's tool folder and put on `PYTHONPATH`.
  `unsupported` unless the image has Python 3.12 (the pinned wheels). The input of a Python crash is its argv as a list (an empty word, a NUL inside a word and an empty list all survive the replay); a Go input is the NUL-joined blob the harness splits.
- **Not supported here**: Rust (`cargo fuzz`), JavaScript fuzzers, Atheris, and Hypothesis outside a container.

## A crash is two identical reproductions; minimized when the tool's output shows it shrank the input

A crash counts when the failing input, run again **twice, each in a fresh container with a freshly staged copy**, crashes both times with the same `crash_id(input_sha, signal_text, first_frame)`. The signal
text is the first `panic:` line (or the exception type), numbers and ids written as `N`; the first frame is the first project file in the trace. The oracle is `fuzz-crash` (level 1, high). A crash that
reproduced fewer than twice is listed in `other`, is not a candidate, and **makes the run incomplete**: Go and Hypothesis stop at the first failure, so a crash that does not reproduce means the budget
was not spent (a forged line in the output of the target, a flaky crash, a real Go test timeout all end here, never as a complete run). The note "reproduced N of 2" stays.

`minimized` is a **label on the finding, never a gate**, and it is **what the tool was seen to do**: the Go driver printed `fuzz: minimizing ...` (within `--minimize` seconds), or the Hypothesis harness
failed at least twice (the shrunk example is run again at the end; a seed that failed at once is never shrunk). Otherwise it is false, the evidence of the finding says "the input was not seen being
minimized", and the finding is still a candidate: the seeds are the inputs most likely to crash a program, and a worker that dies (a fatal error, `os.Exit`) has nothing to shrink.

A **seed that fails while Go checks the seed corpus** (`failure while testing seed corpus entry: FuzzRun/deepqa-seed-NNN` and no `Failing input written to` line) is a crash too: the harness wrote the
seeds in order as `deepqa-seed-%03d`, so the name maps to the NNN-th seed, and only that exact name, with ASCII digits, maps (`deepqa-seed-7`, `-0007`, `seed#3` and a non-ASCII digit do not; the harness
writes no `f.Add` seeds). It is replayed like any crash and is `minimized: false`. **More than one distinct seed name, or more than one failing-input name, in the output is incomplete and the note names them**:
the output of the target is mixed into what is read, so none is picked silently. A seed name that is not one of the harness's, or a failure with no readable `panic:` or worker line, is an incomplete result,
never a build failure that hides it and never clean.

A failure the Python harness saw is recorded in `crash.json` as it happens, so it reaches the replay whatever Hypothesis raises at the end (`Flaky`, a deadline or a health check): a recorded failure is a
crash; a Hypothesis error with no recorded failure is `finished: false`, an incomplete run. A `crash.json` with no `result.json` (an `os._exit`, an OOM kill, the wall clock after the failure) is replayed too: the
run stays incomplete, and two identical reproductions still make the candidate.

**The Python harness runs in the process of the target.** The target shares that process and the scratch folder with the harness, so a hostile target can forge `result.json`, `crash.json` and the failure count;
the two replays in fresh containers, the exact-name seed rule and the incomplete-unless-reproduced rule limit what such a forgery can claim, and nothing here is a sandbox between the harness and the code it fuzzes.

The title of a candidate for an input that was not seen being minimized ends with `(not minimized)`, so the report tables and SARIF show the label; the id does not depend on it.

## Incomplete is not clean

A fuzz run that did not finish (a timeout, a build that failed, no execution count, an output that cannot be read, a container that was not confirmed gone, an output over 400 KiB) is
`incomplete` or `not_cleaned`, exit 4, and a failed run in the importer; it is never "no crash". `unsupported` is a note, not a pass.

## What the result keeps

`runs/<run>/cli/fuzz/results/<n>/result.json` (`deep-qa/cli-fuzz@1`): status, budget, executions, and for a crash its id, signal, first frame, the SHA-256, the first 1 KiB as hex and the cleaned words of the
input, whether it was minimized and how often it reproduced. The output of the container is untrusted: it goes through `termtext.clean`, the document is masked on its parsed form, and the raw bytes
go only to `quarantine/fuzz-<n>.raw` (mode 0600).

## Recorded live (task 19)

Go 1.27.4 on the vendored Cobra fixture (`tests/fixtures/cli/live/go-fuzz-output.txt`, `go-replay-recovered-panic.txt`): the driver's lines are `fuzz: elapsed: Ns, gathering baseline coverage: 0/29 completed`,
`fuzz: elapsed: Ns, execs: N (N/sec), new interesting: N (total: N)`, then `--- FAIL: FuzzRun`, a `testing.go:N: panic: ...` line inside it, the stack and `Failing input written to testdata/fuzz/FuzzRun/<hash>`. `go test` ran in a
read-only root with the caches in the scratch folder, no network and the vendored modules (`-mod=vendor`). Without a boundary seed for the positional argument the crash `greet ""` was found by the fuzzer itself in one run
of four (4,000 to 90,000 executions, 4 to 8 seconds, `Failing input written to testdata/fuzz/FuzzRun/<hash>`); with the seed (`greet ""` is a boundary seed of that fixture) the same run showed two shapes: Go failed the seed while gathering the baseline,
`failure while testing seed corpus entry: FuzzRun/deepqa-seed-036`, the name the harness wrote (three ASCII digits), `gathering baseline coverage: 37/64 completed` (`go-fuzz-output-seed-failure.txt`), or the baseline
completed and the crash came out of the first second of fuzzing with `Failing input written to testdata/fuzz/FuzzRun/<hash>` (`go-fuzz-output-failing-input.txt`). Both are read. Either way the crash was confirmed 2 of 2 and the candidate is `fuzz-crash`. **A replay of the stored input goes through `testing.tRunner`, and Go 1.27.4 then writes
`panic: ... [recovered, repanicked]`**: the two reproductions were compared with the original by signature and "crashed differently", so no crash was ever confirmed until `go_signal` cut that suffix. No
`minimizing` line appeared (a seed failure is never shrunk), so `minimized` stayed false.
The Python harness (Hypothesis 6.173.2 on `main(argv)`) found the crash of a program with no other defect (`greet ""`, from the boundary seed of its positional argument), and a program that hangs inside `main` leaves the run `incomplete`, never clean: the
budget is checked between examples, not inside one, and the wall-clock limit of the call ended it (`no exit within 320 seconds`).
Still pending: the scratch disk use of a one-hour Go fuzz cache, Go's `-timeout` for budgets over 600 seconds, and Hypothesis' behaviour on a
failing explicit example or a `Flaky` ending.
