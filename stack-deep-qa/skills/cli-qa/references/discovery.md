# CLI command discovery

`cli_discover.py` finds every command and flag of the CLI under test and writes `runs/<run>/cli/tree.json` (`schema: deep-qa/cli-tree@1`). `app_model.py import-cli-tree` turns it into the nodes
`cli:ANY:/<command path>`. Every process that runs target code goes through the target runner (`target_run.argv`: read-only root, no capability, `--network none` unless the target says `network: sandbox`, the project read-only, a
non-root user) inside `qa_guard.py run --target cli:NAME --surface cli --class observe`. With `network: sandbox` the program reaches a service by its Compose name (`http://web:8080`), not by `localhost`: a CLI that allows plain
http only to a loopback address cannot talk to the sandbox, and its http part cannot be tested (report that as a limit of the run). A CLI that takes its base URL from a flag or a variable can be given the Compose name with `cli_cmd.py run --env NAME=VALUE`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_discover.py" --root . tree --run "$RUN" --target cli:shopctl --framework cobra
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_discover.py" --root . flags --run "$RUN" --source ./cmd --framework cobra
python3 "${CLAUDE_SKILL_DIR}/scripts/cli_discover.py" --root . show --run "$RUN"
python3 "${CLAUDE_SKILL_DIR}/../deep-qa/scripts/app_model.py" --root . import-cli-tree --file ".deep-qa/runs/$RUN/cli/tree.json"
```

`--framework` is the name `detect.py` gave the CLI (the explorer passes it). `--dry-run` prints the guard commands of the root and runs nothing; `--no-probe` skips the completion probes.

## Order

1. **Shipped artefacts**, read as text and never run: completion scripts (`*.bash`, `*.fish`, files under `completions/`), man pages (`*.1` to `*.8` that start like roff) and the `Usage:` blocks of
   `README.md` and `docs/*cli*`, `*usage*`, `*commands*`, `*reference*`. No link is followed. A zsh or PowerShell script is listed as not read.
2. **The framework's completion protocol**, for the frameworks that have one (table below).
3. **`<path> --help`**, recursively. `-h` is never used, alone or otherwise: it is `--host` in many CLIs.
4. **The parser's source** (`flags`): ast-grep reads the declared flags; `flag_drift` compares them with the flags the help shows.

For each command the probe runs first, then `--help`. The children of a command are what the artefacts, the probe and the help list together. A probed name counts as a command when the help lists it,
or when no help could be read. When the help was read and has no command section, the probed names are the command's arguments (a value list such as `kubectl get`'s resource names) and are dropped
with a note. A command the help does not list is `hidden`.

## Framework table

`detect.CLI_DISCOVERY` is the table; this one is kept equal to it by a test. When one project names several frameworks, `detect.strongest_cli_framework` picks the one whose mode comes first in
`detect.CLI_DISCOVERY_ORDER`: `cobra-complete`, `urfave-completion`, `argcomplete`, `clap-registration`, `help-only`, `tui`.

| Framework | Mode | What is asked |
|---|---|---|
| cobra | cobra-complete | `__complete <path> ""` for the commands and `__complete <path> -` for the flags; the last line is `:<directive>` |
| argcomplete | argcomplete | `_ARGCOMPLETE=1 COMP_LINE=... _ARGCOMPLETE_STDOUT_FILENAME=/scratch/argcomplete.out` |
| urfave-cli | urfave-completion | `<path> --generate-shell-completion` (v3), with `-` before it for the flags |
| clap | clap-registration | `COMPLETE=bash <program>` once, as a check that the application opted in |
| click | help-only | `--help` |
| typer | help-only | `--help` |
| argparse | help-only | `--help` |
| commander | help-only | `--help` |
| yargs | help-only | `--help` |
| python-scripts | help-only | `--help` |
| node-bin | help-only | `--help` |
| ink | tui | `--help` for the commands; the screens are driven by `tui_cmd.py` |
| bubbletea | tui | `--help` for the commands; the screens are driven by `tui_cmd.py` |
| ratatui | tui | `--help` for the commands; the screens are driven by `tui_cmd.py` |
| textual | tui | `--help` for the commands; the screens are driven by `tui_cmd.py` |

Cobra can disable `__complete` (`CompletionOptions.DisableDefaultCmd` removes `completion`, and an application may hide or replace the hidden command): the probe then gets ordinary output, the node says
`probe cobra: the answer is not in the protocol's shape`, and the tree comes from `--help`.

## What each probe needs, and what it cannot do

- **argcomplete**: the program is run with no argument and the question is in its environment: `_ARGCOMPLETE=1`, `COMP_LINE=<program> <path> <word>` (`app config ` for the commands below `config`: plain spaces, the last one trailing),
  `COMP_POINT`, `_ARGCOMPLETE_STDOUT_FILENAME=/scratch/argcomplete.out` and `_ARGCOMPLETE_IFS=%`. The runner's `env` mapping takes letters, digits, plain spaces and `._/:@%+,=-` (`provision._ENV_VALUE_RE`; a tab, a
  newline and any other white space are refused; the value is one argument of `docker run` and meets no shell), so the probe runs. The default IFS, a vertical tab, is not a value the runner passes: `%` is one
  character that no command or flag name holds. argcomplete writes its answer to the file, in the scratch folder, the one writable mount; the host reads it only after the container was removed.
- **clap**: `COMPLETE=bash <program>` prints a registration script when the application opted in (`clap_complete` dynamic completion) and its ordinary output when it did not (`probe clap: not_opted_in`).
  Only the registration is checked; clap's own completion call needs an IFS of a newline, which the runner's `env` does not pass.
- **urfave/cli v3**: whether the bash form prints `name` or `name:description` is **pending** (task 19 had no urfave fixture); both are read. clap's `COMPLETE=bash` output and urfave/cli v2's hidden flag are pending for the
  same reason: no Rust or urfave program was built (the one Go fixture is Cobra).

## What the live run recorded (task 19)

Fixtures: `tests/live/fixtures/cli_clean` and `cli_buggy` (Python argparse with argcomplete 3.9.1) and `cli_go` (Go 1.27.4, Cobra 1.10.2, modules vendored). Recordings: `tests/fixtures/cli/live/`.

- **argcomplete.** `PYTHON_ARGCOMPLETE_OK` is not needed for a direct `_ARGCOMPLETE=1` call: a copy of the program without the marker line answered the same (`-h%--help%--version%greet%echo%config%wait%export%parse` with
  `_ARGCOMPLETE_IFS=%`), and the whole tree came from the probe. The marker matters only to the shell hooks that scan scripts for it.
- **Cobra.** `__complete <path> ""` answers `value<TAB>description` lines and `:4` on stdout, `Completion ended with directive: ShellCompDirectiveNoFileComp` on stderr; `__complete greet -` lists `--help`, `-h` and
  `--shout`. The whole tree (12 commands, `completion` and `help` included) came from the probe in the runner. A program that disables `__complete` is not in the fixture: that case stays covered by the unit fixtures.
- **`argparse` help.** With `add_subparsers(metavar="COMMAND")` the commands are listed one step under the bare `COMMAND` line of `positional arguments:`; the parser read none of them until the live run found it, and the tree held
  the root alone (the probe's six names were dropped as "values, not commands"). Fixed in `parse_help`, with the two recorded help texts as fixtures. A usage with a bare upper-case placeholder (Cobra's `greet NAME`) now yields
  a positional too, which is what lets the fuzz seeds mark `greet` as needing an argument.
- **The code rules** (`argparse-flags.yml`, `cobra-flags.yml`) ran against the real sources with the pinned ast-grep 0.51.3 (recordings `tests/fixtures/astgrep/live/hits-*.jsonl`): the argparse rule found every `add_argument` flag
  of the program, the hidden `--debug-dump` among them (the drift: `in_code_only: ["--debug-dump"]`), and the Cobra rule found `--shout`. Two things the run found wrong, both fixed: the scan read `vendor/`, so a vendored Cobra's own
  `--version`, `-v` and `--no-descriptions` were "flags in code" of the project (the rules now exclude `vendor` and `node_modules` with ast-grep's `--globs '!**/vendor/**'`). The exclusion is by folder name, so a project's OWN `vendor/` or `node_modules/` folder is dropped from the flag rules too: a CLI whose parser lives in one (a monorepo that vendors its own command package) shows no flags from it, and the drift says nothing about them, and `-h` beside `--help` was reported as a flag
  that only the help shows (argparse and Cobra add it; Cobra's `__complete` lists it as an entry of its own). What the rules still cannot read is a flag whose name is a variable: `--no-descriptions` (declared by Cobra's
  completion command through a constant) stays in `in_help_only`. The Commander rule was not run (no TypeScript fixture).
- **`binary:` mode.** A static Go binary built once from the vendored module in the pinned `golang` image with no network (`go build -mod=vendor`, `CGO_ENABLED=0`), copied into the run's own folder and mounted into the pinned
  `debian-slim`, ran (`greet Eve` answered `Hello, Eve (E)!`) and was discovered through `__complete` like the service form.

## The scratch folder

`runs/<run>/cli/scratch` is the only folder a probe may write (mounted at `/scratch`). It is empty before every call (what an earlier call left is never read). After a call the container is removed first
(`docker rm -f` by name), and only when that worked the host reads the one file it expects and empties the folder: every entry is removed relative to a descriptor of the folder opened `O_NOFOLLOW`, never by a
path, so a link that the target planted is unlinked and never followed, and nothing is left behind (no cap on entries; 20 seconds). A container that cannot be removed, or a folder that cannot be emptied, is a
call that is `not_cleaned`: the node says so, the tree is incomplete, and the folder is not touched while a container may still write to it.

## What the sandbox contains and what it does not prevent

A CLI that is lax about `--help` and runs `delete` when it is given `delete --help` is **contained, not prevented**: the call has no network (or only the run's internal sandbox networks, for a target with `network: sandbox`), the project is mounted read-only, the root is read-only, and `/scratch` is the
only writable mount, so such a command can damage nothing the run cares about. It is not detected either.

## Commands that are skipped, and why the tree says so

- A command whose name is a scanner's (`nmap`, `nikto`, `sqlmap`, `adb`, `tmux`, ...) is refused by the guard's own reader at `observe` (`class-too-low`: that word names a tool that needs a higher class). That is one
  word of one command, so the node gets the note and discovery goes on with the next command; such a command is **not read** and the tree is incomplete. Only a refusal of the engine, the start or the scope (a Docker
  error, `out-of-scope`, `rate-limited`) counts toward the three in a row that stop the run.
- A name that is not a plain word (letters, digits, `.`, `_`, `:` and `-`, at most 64 characters, so not `c++`, `foo@bar` or `caf\u00e9`) never becomes an argv word or a path part. It is counted in a note and **the tree is
  incomplete**: commands may be missing from it.
- Output is cleaned of escape sequences and hidden characters, but a name is never repaired: a line in which cleaning changed anything beyond a colour sequence (a bidi mark, a zero-width character, an OSC string) is
  blanked and counted (`N line(s) carried hidden or control characters`), the command on it is not run in its cleaned form, and the tree is incomplete.

## Limits and what incomplete means

Per call 10 seconds and 256 KiB (the process group is stopped and the output cut); depth 6; 300 nodes; 1500 seconds for the whole tree; three guard or engine refusals in a row stop the run. A cap, a
timeout, an answer that is not in the protocol's shape and a text that is not a help text each set `complete: false` and put a note on the node. **An unanswered question is never an empty CLI:** when no
source said anything, the exit is 4 and `tree.json` says so.

Everything the CLI prints is cleaned with `termtext.clean` before it is parsed, the parsed tree is masked on its parsed form (`importkit.mask_parsed`), and a name that is not a plain word
(`[A-Za-z0-9][A-Za-z0-9._:-]{0,63}`) is counted in a note and never becomes an argv word or a path part. The app model checks the names again and hashes any that are not plain
(`cli:ANY:/<sha8>`, the name kept as a fact).

## Flags declared in code

`assets/ast-grep-cli/{argparse,cobra,commander}-flags.yml` run in the pinned `ast-grep` mounted read-only into `debian-slim` (no network, the source read-only). A hit is labelled `confidence: medium`:
the rules cannot say which sub-command owns a flag, and a flag spelled by a variable is not found. Python `argparse` (also behind argcomplete), Cobra `Flags()`, `PersistentFlags()` and `LocalFlags()` calls and
Commander `.option`, `.requiredOption` and `new Option` are read; TypeScript Commander sources need a copy of the rule with `language: typescript`. Every other parser (click, typer, urfave, clap, yargs,
TUI frameworks) is `unsupported` in `flags.json`, which says so. The rules were written to the documented ast-grep output shape and, in task 19, run against real sources (see the section below). `drift.in_code_only` are flags the code declares and the help does not show; `drift.in_help_only` the reverse (`--help` itself is
ignored: the parser adds it).

**No flag parsed is not no flags.** When the rule parsed 0 flags from the source and the help lists any (the parser's own `--help` and `-h` do not count), `flags.json` and the printed JSON say
`complete: false` with `reason: "no flag was parsed: the source may use a parser this rule does not read"` (a hand-written loop over `os.Args` or `sys.argv`, a framework the rule is not for), and a line
goes to standard error. `cli_results.py candidates` then applies its existing rule, "flags not scored when the code was not read completely": no candidate comes from the help-only side. A source in
which no rule can be wrong because it reads nothing (a help with no flag at all) stays complete. `--framework` is checked against the source's manifest (`package.json`, `pyproject.toml` and the other
Python manifests, `go.mod`, `Cargo.toml`, found up to three levels below `--source`, `vendor` and `node_modules` skipped): a framework whose dependency is not named in any of them gives a warning in
`warnings` of `flags.json` and on standard error that names the manifest (`--framework cobra: github.com/spf13/cobra is not in go.mod: the rule may be the wrong one for this source`), and one with no
manifest at all says so. It is a hint, not a stop; `argparse` and the other frameworks that are not a dependency never warn.
