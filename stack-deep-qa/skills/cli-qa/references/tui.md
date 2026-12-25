# Terminal programs (TUI)

`tui_cmd.py` starts a full-screen program of the CLI under test in a terminal that the runner owns, types into it, reads its screen and stops it. One container per session, `qa-<run>-tui`, started by
`target_run.argv` (read-only root, no capability, `--network none`, a non-root user, a PTY, `runs/<run>/cli/tui-scratch` as the only writable mount) inside
`qa_guard.py run --target cli:NAME --surface cli --class mutate`. `down` removes it by name and by label; a session that is killed halfway removes its container in the `finally` of `up`.

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . up --run "$RUN" --target cli:shopctl --driver auto -- ui
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . step --run "$RUN" type "orders"
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . step --run "$RUN" press Enter
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . step --run "$RUN" expect-text "Orders" --timeout 10
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . snapshot --run "$RUN" --name orders
python3 "${CLAUDE_SKILL_DIR}/scripts/tui_cmd.py" --root . down --run "$RUN"
```

State is `runs/<run>/cli/tui/`: `session.json` (`deep-qa/tui-session@1`), `steps/<n>.json` and `snapshots/<name>.json` (`deep-qa/tui-snapshot@1`). Steps are `type TEXT` (1 to 256 characters, no control
character; a text that starts with `-` goes after `--` on the command line: `step --run R type -- -x`), `press KEY` (`Enter`, `Up`, `C-c`, `Ctrl+C`), `expect-text TEXT`, `wait-exit` and `expect-exit N`
(tui-test only; the tmux driver has `type` and `press`, and refuses the others with a usage error). Typed text is data for the program and goes through the guard like any word: a URL in it is
judged against the scope. With tmux it is sent as hex bytes (`send-keys -H`), so no character of it is tmux syntax (a trailing `;` is a command separator for tmux, and `send-keys -l` lost it). For the same reason the tmux driver refuses a program word that is or ends with `;`; the tui-test driver carries such a word as an ordinary argument. **The `tape` command of tui-test is never built** (a tape runs shell commands that are not sandboxed).

## Drivers

`--driver auto` (the default) takes tui-test when it is installed and its container stays up, else tmux, else stops with the reason of each.

- **tui-test** (Microsoft's, the pinned release archive, mounted read-only into the container; 0.1.1, a static musl binary that ran on `debian-slim` and on the fixture's `python-slim` with `--network none`, a read-only root and a
  tmpfs `HOME`, with nothing else installed). Settled live (task 19, recordings in `tests/fixtures/tui/live/`):
  - **`run` spawns the session and returns.** The terminal lives in a daemon the first command starts (its pid lock and recording are under `HOME/.tui-test/`). The container's main process is therefore a plain `sleep`
    (`KEEP_ALIVE`), the program is started by `docker exec ... tui-test --session <run> run --cols 120 --rows 40 -- <program>`, and later commands are `docker exec` of one command each.
  - **The words** (`TUI_COMMANDS`, checked against `agent-context`): `type TEXT`, `key press KEY...`, `expect text TEXT [--timeout MS]`, `text` (the screen, `{"ok":true,"data":{"text":"..."}}`), `state` (`exited`,
    `exit_signal`, the cursor, the modes and the text), `get clipboard` and `get title` (`{"data":{"value":...}}`, `null` when nothing was set), `wait exit [--timeout MS]`, `close`. `get viewport` is only the scroll
    position and `expect exit-code` fails for a program started with `run` (`no command exit code tracked yet`): the screen is `text`, and **the exit code is `exited` of `state`** (`exit_signal` for a signal).
    A failure answers `{"ok":false,"message":...,"kind":"assertion"}` and exit 1; no session answers exit 3.
  - **A value that starts with `-` is data only after `--`, and every flag goes before it**: `type --json -- -x` works, `type -x --json` and `type -- -x --json` are usage errors. The program words of `run` after `--` keep their dashes.
  - **OSC 52 and the other terminal queries are answered by the emulator.** A program that writes an OSC 52 clipboard write finds it in `get clipboard`; one that writes an OSC 52 read query gets `ESC ] 52 ; c ; BEL`
    back on its input (the clipboard's content, empty here), and a colour query, a cursor position report and a device attributes request are answered too
    (`tests/fixtures/tui/live`, `tests/fixtures/cli/live/tui-test-query-answers.txt`). A program that sets the clipboard can therefore read it back; nothing outside the container's own pty sees any of it. The driver
    writes none of it to its own output: the live run checked that no escape sequence reached the plugin's stdout or stderr.
  - **No signature** for the archives: the release of 0.1.1 (listed through the GitHub API on 2026-12-16) carries a `.sha256` sidecar only for its `tui-test-native-*` archives, none for the pinned
    `tui-test-x86_64-unknown-linux-musl.tar.gz`, and no `.sig`, `.minisig` or attestation file for any asset: the lock's sha256 is the pin. tui-test made no network call that `--network none` showed as an error
    (it ran offline); a call that fails silently would not show, and the binary has no switch for telemetry (`--help` and `agent-context` list none).
- **tmux** (fallback). Only when `tmux -V` in the image says 3.1 or later, else `unsupported: no tmux >= 3.1 in the image`. A private socket (`-L deepqa`), `-f /dev/null`, `set-clipboard off`,
  `allow-passthrough off`, `remain-on-exit on`, and `pipe-pane` writing the program's raw bytes to the scratch folder from its first output. tmux interprets what the program prints, so the raw capture is the
  only way to see that an OSC 52 was sent. Settled live on tmux 3.5a (Debian trixie's package, installed in the fixture image): `capture-pane -p -J` works; `pipe-pane -o` kept the OSC 52 sequence the program
  wrote as its very first output (the first snapshot counts it); `allow-passthrough` is `off` by default in 3.5a as well as set off by the driver. The capture is taken with `-S -20` and the pane's status is read before it:
  tmux's own `Pane is dead` line scrolls the first line of a crash trace out of the window, so a capture of the 40 rows alone lost `Traceback (most recent call last):` and no `tui-crash` was seen. The 3.1 floor
  of `capture-pane -J`, `pipe-pane` and `resize-window` could not be tried: no image here has tmux 3.1 (pending).

## Evidence

- `hostile-output`: with tui-test, a clipboard that holds something after the run is an OSC 52 write the emulator took (`get clipboard`), and the title is read with the same sanitizer; with tmux, the raw
  capture is counted by `termtext` (the first megabyte). The counts are kept in `session.json`, the bytes in `quarantine/tui-raw.bin` (mode 0600). Text typed by a step that carried the same kind of
  sequence makes the output an echo (informational, no candidate).
- `tui-crash` (1, high): the program ended in a crash signal, or ended with a panic or an uncaught trace on its last screen, whether or not a step (`wait-exit`, `expect-exit`) asked for the exit (`expected` in `session.json` only says the code is the one `expect-exit` asked for). One session carries one
  reproduction: the verifier replays `steps/`.
- `tui-snapshot-diff` (2, low): a snapshot differs from the baseline a human accepted. The baseline is the file `.deep-qa/snapshots/<target>/<name>.json` (the same schema as a snapshot, trailing blanks
  ignored); the plugin never writes there, and the hook asks before any hand-made change to that folder (like `.deep-qa/mcp-baseline/`): a human copies the snapshot they accept. A snapshot with no baseline is not compared, and the result says so.

A driver answer that cannot be read is an incomplete snapshot or step (`complete: false` in the session, exit 4), never an empty screen.

`down` reads the raw capture only after `docker rm -f` of the container is confirmed. When it is not, the session stays `up` with `complete: false` and the reason, `down` exits 4, and a second `down` tries again and restores the session if it works. Text to type must be valid UTF-8 (an argument with a byte that is not is a usage error).
