# Guard contract

Global option: `--root DIR` (default: the current directory) goes before the subcommand. `.deep-qa/`
lives under it. Every `--run` must be a generated run id (`YYYYMMDD-HHMMSS-xxxx`) of a run directory
that exists under `.deep-qa/runs/`; only the run-state script creates runs. `--target-id` matches
`[a-z0-9][a-z0-9-]{0,62}`, `--flow` matches `[a-z0-9][a-z0-9._-]{0,62}`, `--surface` is one of `web`,
`android`, `ios`, `api`, `mcp`, `cli`, `telegram`, `security`. A bad value exits 2 before any file or
directory is created.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok, allow, proven, intact |
| 2 | usage: a malformed or unknown argument, an unknown run, a refused `--out` |
| 3 | ask: a human must approve |
| 4 | deny, not proven, unknown target id |
| 5 | integrity: invalid or missing scope where one is required, a broken or unwritable ledger |
| 124 | the wrapped tool ran out of time (`--timeout`) and its process group was stopped |
| 123 | `run`: the wrapped command itself exited with 124, 125, 126 or 127 (see below) |
| 125 | `run` refused to start the tool |
| 126, 127 | the tool was found but is not executable; not found (the ledger's `action.end` has an `error`) |

Codes 124 to 127 are the guard's own answers, and a wrapped command can exit with them too: `docker run` exits 125 when the engine
cannot start the container, 126 and 127 when the container's command cannot be run or is not found, and `timeout` exits 124. So that
a caller never reads such an exit as the guard's, `run` reports a command's own exit of 124 to 127 as **123**. The guard's own
answers are told apart by what the ledger has: a timeout is `action.end` with `timed_out`, 126 and 127 are `action.end` with `error`,
and a refusal is `action.refused` with no `action.start`. A command's own 124 to 127 is `action.end` with `exit_code` the real code, `tool_exit_code`
the same and `reported_exit` 123. Every other code (0 to 122, 128 and up) is the command's, unchanged; a command killed by a signal is 128
plus the signal. A wrapper that reads 124 to 127 as the guard's answers is therefore right, and 123 means "the tool failed".

## Commands

| Command | Result |
|---|---|
| `scope validate [--file PATH]` | JSON `status` (`ok`, `missing`, `invalid`), `errors`, and a `warnings` list when two targets overlap (below); 0, or 5. `--file` reads a `.yml` file inside `.deep-qa/` (a draft, say) in place of `scope.yml` and adds `"file"` (its path relative to the project) to the JSON; a path outside `.deep-qa/` or not ending in `.yml` exits 2 (`a scope file to validate is a .yml file inside the project's .deep-qa folder`). It writes nothing and the file never becomes the scope of `scope confirm`, `run` or `check` |
| `scope show [--format json\|text]` | the normalised scope with its `sha256`: JSON (default) or text for the human to read (targets with `local: yes\|no`, third parties, roles as variable names, never values); 5 when missing or invalid |
| `scope confirm --run R --answer TEXT` | records the human's yes to this scope for this run, bound to the scope's sha256; 2 for blank words or an unknown run, 5 for a missing or invalid scope. Prints `{"confirmed": true, "run_id": ..., "scope_sha256": ...}` |
| `scope draft --surfaces FILE [--out PATH]` | writes the draft, default `.deep-qa/scope.draft.yml` (rewritten on each call); `--out` resolves against the current directory and is refused (2) unless it resolves to a new `.yml` file inside `.deep-qa/`: never `scope.yml`, never into `approvals/`, `runs/` or `cache/`, never an existing file |
| `check --target T --class C [--run R] [--flow F] [--surface S]` | the decision as JSON; with `--run` also an `action.check` entry. `--surface android\|ios` picks the platform of an `app:ID` target (below) |
| `run --target T --class C --run R --surface S [--flow F] [--timeout SEC] -- CMD...` | see below |
| `approve grant --run R --target-id T --class C --flow F --answer TEXT [--ttl-minutes N]` | records an approval; 4 for an unknown target id, 5 for a missing or invalid scope |
| `approve list [--run R]` | approvals as JSON |
| `ownership verify --target-id T [--run R]` | the proof as JSON (it holds the token's sha256, never the token); local targets print `not needed` |
| `backoff --run R --target-id T (--seconds N or --retry-after V or --flood-wait TEXT)` | blocks the target's bucket; an unparseable value exits 2 |
| `ledger append --run R --event E [--surface S] [--model M] [--tokens N] [--usd X] [--eur X] [--count N] [--detail JSON]` | adds an agent event; needs no scope |
| `ledger verify --run R` | JSON `ok`, `entries`, `bad_seq`, `message`; 0 or 5 |
| `doctor` | JSON `deep-qa/guard-doctor@1`; writes nothing under the root |

A decision is `{"verdict": "allow|ask|deny", "reason": ..., "target_id": ..., "env": ...}`. `check` exits
0, 3 or 4 by verdict.

**Several targets on one address.** The strictest verdict of every matching target wins. When that verdict is `class-not-allowed` and more than one target matched, the decision carries a `detail` that lists them,
for example `2 targets match; the strictest verdict wins: device-loopback allows observe, mutate; local-ip allows observe, mutate, active-scan` (the ids come from the scope file and are `[a-z0-9-]`; the
phrase never holds a target's own text); a refusal by a single target has no `detail`. `scope validate` warns of the same overlap before any action runs: a `warnings` line for each pair of `host` or `url`
targets with the same `match`, and of `app` targets with the same `match` and the same platform (or one of them with none), whose class sets differ. A scope with no overlap has no `warnings` key.

**`--surface android|ios` picks the app target of that platform.** For a target `app:ID` a `check` or `run` with `--surface android` (or `ios`) counts only the `app` targets whose `platform` is that surface, or
that have no `platform`; the strictest verdict of those wins, so an iOS target with fewer classes no longer refuses an Android run of the same package or bundle id. With no `--surface`, or any other surface, every
`app` target of the id matches and the strictest wins, as before. A surface with no matching app target is `out-of-scope`. Residual risk: `--surface` is declared by the caller, like the class; it picks which of
the scope's own targets judges the action and widens nothing the scope does not list.

### run

`run` refuses to start the command, exits 125, prints the refusal as one line of JSON on stderr and
writes an `action.refused` entry, when:

- the class is unknown (`unknown-class`);
- the wrapped command runs this guard (a word whose basename is the guard script's name) or holds the
  words `approve` `grant` or `scope` `confirm` one after the other, in any program (`guard-recursion`): an
  approval or a scope confirmation is given by the human's own call, never from inside a wrapped command;
- the command is a shell or runs a command string the guard cannot read (`shell-wrapper`);
- the command is `playwright-cli` with `run-code` or a `--filename` option (`driver-code`): they run a function or a script file in the
  driver's Node process, where `fetch` and `require` exist, so the browser's route list, WebSocket handler and resolver rule do not
  govern what they send;
- the tool needs a higher class than declared (`class-too-low`; the refusal names `required_class`). `adb` is classed by its subcommand
  (`tools.adb_class`), and `observe` is an allow-list of read-only forms: `devices`, `get-state`, `get-serialno`, `version`, `pull`, `logcat` with read flags only
  (`-d -D -g -L -S -B -w -C -s`, `-v -b -t -T -m -e` with a value, `--format= --buffer= --pid= --uid= --tail= --max-count= --regex=`, and filter specs such as `*:S`; `-c`, `-G`, `-f`,
  `-r`, `-n`, `-P`, `-p`, `--clear`, `--buffer-size`, `--file`, `--rotate-kbytes`, `--rotate-count`, `--prune` and any flag not listed are `mutate`), and a plain `shell` or `exec-out`
  of `getprop`, `dumpsys` (a closed list: alone, `-l`, one service of package, activity, window, meminfo, battery, display, input_method, connectivity, wifi, telephony.registry,
  notification, power, usagestats, netstats, procstats, gfxinfo, cpuinfo, diskstats, alarm, location, account, appops, user, batterystats or SurfaceFlinger, a service of package, meminfo,
  gfxinfo or appops with exactly one dotted package name, or one of `activity activities|top|processes`, `window displays|windows`, `package packages`, `battery --checkin`; every
  other argument, `--latency-clear`, `poll`, `flush`, `--new-daily` and `set` included, is `mutate`), `pm list|path|dump`, `settings get`, `wm size|density`, `uiautomator dump`,
  `screencap`, `ps` or `id`; `active-scan` when
  `monkey` is a word of a `shell` string; `mutate` for everything else, an unknown subcommand and a `shell` or `logcat` string with `; | & < > $`, a backtick, a parenthesis, a
  quote, a backslash or a line break. `monkey` (by basename, quote marks dropped) as a word anywhere in an `adb` command is `active-scan`. The options before the command (`-s -t -H -P -L` with their value, `-a -d -e`) are skipped; a word the reader has no row for (an unknown option, `-p`, `--one-device`, `--reply-fd`, a cluster such as `-dH`, an abbreviated long option, a glued `-sX`, an option without its value, `server`, `nodaemon`, `persist`, `fork-server`) is `mutate`, and so is a device-side word (`shell`, `exec-out`, `exec-in`, `emu`, `logcat`) that is not the command itself (`adb devices shell id`), and a host named by `connect`, `disconnect` or `pair`. `maestro` is `mutate`; the emulator (`emulator`, `emulator-headless`, `emulator64-arm`, `qemu-system-...`; not the serial `emulator-5554`) is `observe` only with
  no argument or with the options that print and exit (`-list-avds`, `-version`, `-accel-check`, `-help`, `-help-...`), and `mutate` for anything else, starting an AVD included;
  the mitmproxy family is read by its arguments, as `adb` is (`mitm_class`): `observe` only for the options that print and exit (`--version`, `--help`) and for the plugin's own capture, which is `mitmdump`
  with `--listen-host 127.0.0.1`, an optional `--listen-port N`, `--set` of `confdir` (required), `allowlist_file` and `hardump` (the folder `conf`, the file `allow.json` and the file `raw.har` of one
  session folder), `stream_large_bodies` and `flow_detail`, and `-s` or `--scripts` (once) naming the plugin's own `skills/mobile-qa/assets/mitm/allowlist.py`, found by its real path under the plugin
  root (a file of the same name anywhere else is another addon), with the host and the addon both present. A path is not proof: the session form is `observe` only for the run the guard judges
  (a guarded run with `--run`; the hook has no run and reads it as `mutate`), and only when the folder's real path is exactly `<root>/.deep-qa/runs/<R>/mobile/traffic/session-<12 hex>` (no link, a real
  folder), it holds nothing but `conf`, `allow.json` and `proxy.log` (no `raw.har` yet), `conf` holds only mitmproxy's own CA files (a `config.yaml` there could name an addon), and `allow.json` is the
  builder's document and lists only origins of the scope (the app's `backends` and `third_party`). A folder that does not exist yet reads as the path alone, so the dry run shows the form. The words of
  the guard's `run -- COMMAND` are an argv that nothing splits again, so a project path may hold spaces and shell characters (a control character is refused by `traffic_cmd.py` up front); words cut out
  of a string keep the strict reading. The capture on a leased or named host is one `ssh` command, and only there the paths are the host's: `$HOME/.cache/deep-qa/traffic-<12 hex>/` with `allowlist.py`, `conf`, `allow.json` and `raw.har` in the one folder, and no path
  of this machine reads (`$HOME` outside `ssh` is a substitution). Replay (`-C`, `-S`, `--client-replay`, `--server-replay`), any other addon,
  `--mode`, another listen host, any other option or word, a shell metacharacter, `mitmweb` and `mitmproxy` (their interfaces replay and edit flows), and a bare `mitmdump` (a proxy on every interface) are
  `mutate`; `python -m mitmproxy.tools.web` and the other modules are read as the program they start. A tool name is also read inside a string argument, with its quote marks dropped and glued to a shell metacharacter
  (`true;'adb' shell monkey`): the string is cut at white space and at `; | & < > $`, a backtick, `( )`, a backslash and a line break, and every command of it is read (a
  distinctive scanner name anywhere, `adb` by its subcommand, `emulator` at a command position by its options; an ordinary word such as `cats` inside a string stays prose);
- the MCP, command-line and terminal tools of plan 5 have rows named by the `bin` maps of their pinned packages (`npm view PACKAGE bin`, metadata only): `inspector` and `mcp-inspector`
  (`@modelcontextprotocol/inspector@2.19.0`, which also ships `mcpdo`, an experimental daemon CLI with no reader: `mutate`), `conformance`
  (`@modelcontextprotocol/conformance@0.2.0-alpha.12`: `active-scan`), `mcp-proxy` (`mcp-proxy@6.11.8`: `mutate`, it starts a listener), `bats` (`mutate`), `tmux` and `tui-test` (the release
  archive's command: the npm package has no `bin`). `inspector`, `tmux` and `tui-test` are `observe` in the table, as `adb` is, and their readers raise the class from the words after the program.
  `tools.inspector_class` reads the Inspector the way its launcher does: the mode flag (`--web`, `--cli`, `--tui`) is read from a contiguous prefix of the arguments only, and the default mode is the web
  interface (a local server and a browser; `parse-launcher-argv.js` of the pinned package, read as text). So a command is `mutate` unless `--cli` is the first word after the program, whatever else it says
  (`inspector --method tools/list node server.js`, `inspector node server.js --cli --method tools/list` and `inspector --list-stored-auth` start the web interface and the CLI never runs). With `--cli` first:
  `observe` for `--method` of `initialize`, `tools/list`, `resources/list`, `resources/templates/list`, `prompts/list`, `resources/read` or `prompts/get`, and for `--list-stored-auth`, `--help`, `-h`,
  `--version` and `-V`; `active-scan` when a `--load*` word stands anywhere; `mutate` for `tools/call`, any other method, no method, any flag nobody listed (the CLI forwards an unknown flag to a stdio server and
  exits 0), a value flag with no value, and any word with `; | & < > $`, a backtick, a parenthesis or a line break. Known value flags, skipped with their value: `--transport`, `--server-url`,
  `--protocol-era`, `--format`, `--connect-timeout`, `--method`, `--tool-name`, `--prompt-name`, `--tool-args-json`, `--uri`, `--cursor` (pagination: a paginated `tools/list` stays `observe`), `--event-name`,
  `--log-level`. The variadic flags `--tool-arg`, `--prompt-args`, `--event-arg`, `--metadata`, `--tool-metadata` and `--header` take every word up to the next dash word, so a stdio target's command words
  right after one would be read as its values: a run that is not made of `key=value` pairs (`Name: value` for `--header`) is ambiguous and reads `mutate`. Flags that write or print a token (`--output`,
  `--catalog`, `--relogin`, `--print-handoff`, `--verify`, `--client-secret`) are not listed and read `mutate`. A stdio target's own command words are positional and are not judged.
  `tools.tmux_class`: `observe` for `capture-pane`, `list-sessions`, `list-windows`, `list-panes`, `display-message`, `has-session`, `show-options`, their documented aliases and `-V`; `mutate`
  for everything else (`send-keys`, `new-session`, `pipe-pane`, `source-file`), for `-f`, `-c` and `-C`, and for a command joined by `;`. `tools.tui_test_class`: `observe` for `--version`,
  `agent-context` and `get ...`; `exploit` for `tape` (a tape runs shell commands that are not sandboxed, so no wrapper uses it and no declared class below `exploit` covers it); `mutate` otherwise.
  A `node` or `nodejs` program whose first non-option word is a script named like a row (`.../node_modules/.bin/inspector`, `inspector.js`) or lying inside the package of one is that tool at command
  position (`tools._script_tool`), also as the command of a container (`docker`, `podman` or `nerdctl` `run`, `exec` or `create`, `compose run`, `--entrypoint node IMAGE SCRIPT`); the hook reads the same
  command through its container commands, so the guard and the hook agree on the forms `.../node_modules/.bin/<bin>` and `.../node_modules/<pkg>/...`. A script of the project that only has the name of a tool
  in another path is not, and neither is a tool installed outside `node_modules` under a name that is not a row's (`tool/dist/index.js`): it cannot be told from the project's own file, and the guard reads it
  at the class the caller declares. A package spec (`@scope/inspector@2.19.0`)
  names the tool anywhere. `inspector`, `conformance`, `tmux` and `bats` are also ordinary words (`AMBIGUOUS_NAMES`): they count at a command position and as a whole argv word, and a
  longer string or a path with a trailing slash (`tests/conformance/`) is prose. A wrapper of the plugin never names `mcp-proxy` or `tui-test` as an argument value, because a distinctive name
  counts anywhere;
- the plain HTTP clients (plan 6): `curl`, `wget`, `http`, `https`, `xh`, `xhs` and `httpie` have rows with the floor `observe` (`tools.TOOL_MIN_CLASS`; they are not in the hook's sets, so the hook asks nothing for a plain `curl`),
  and `tools.http_client_class` raises the class from the words after the program. `http`, `https`, `xh`, `xhs` and `httpie` are ordinary words (`AMBIGUOUS_NAMES`): they count at a command position, so `echo http PUT done` is prose.
  `curl` is `mutate` for `-X` or `--request` (also glued, `-XPUT`, or `--request=PUT`, in any case) with a method other than GET, HEAD and OPTIONS; for a body flag (`-d`, `--data*`, `--json`, `-F`, `--form*`, `-T`,
  `--upload-file`, an abbreviated long flag) unless `-G` or `--get` is also given, which turns `-d`, `--data*` and `--json` into a query string and never `-F` or `-T`; for `-K` or `--config` (the file cannot be read);
  and for `-Q`, `--quote` and the mail options. Each `--next` (or `-:`) segment is read alone. For `curl` and `wget` a URL of a scheme other than `http`, `https`, `ftp`, `ftps`, `ws` and `wss` is `mutate` whatever the
  flags say (`gopher://host:6379/_FLUSHALL`, `dict://host/flushall`, `smtp://`, `imap://`, `telnet://`, `tftp://`, `ldap://`, `smb://`, `sftp://` and `file:`): the URL itself carries the payload. Every word is read, the value of an option too (`curl -H -x gopher://host/_x` fetches the gopher URL: `-x` is the header there); only the proxy schemes `socks4`, `socks4a`, `socks5` and
  `socks5h` are let through besides the web ones (`-x socks5://host:1080`), since curl cannot fetch them. The same holds for a value glued to a short option (`-xgopher://host/_x`). `wget` is `mutate` for `--method` other than GET and HEAD, `--post-data`, `--post-file`, `--body-data`, `--body-file`, `--config`
  and an `-e` command that sets one of them. The httpie family is `mutate` for the first word when it is an upper-case method other than GET, HEAD and OPTIONS (a lower-case first word is a method only when a URL follows
  it), for a data item (`name=value`, `name:=json`, `name=@file`, `name@file`, `@file`), for `--raw` and for an option the reader does not know; `name==value` (a query item) and `Header:value` stay `observe`.
  A command with no method word and without `--ignore-stdin` (`-I`, or `--offline`) is `mutate` too: the client sends a body, and so a `POST`, whenever standard input is not a terminal, and a pipe, a file and `/dev/null` are
  not (`http --offline URL < /dev/null` prints `POST` with `Content-Length: 0`, httpie 3). A method that reads (`GET`, `HEAD`, `OPTIONS`) stays `observe`. `run` also starts a command that names one of the family at a
  command position (behind the wrappers, in a container, in a string) with standard input `/dev/null`, so that what the caller pipes is never sent as a body. A command
  the reader cannot read (an option with no value, a lone `\`, a command that a `$`, a backtick or `(` ends inside a string) is `mutate`, never lower. The reader finds the client behind the usual wrappers, inside a string,
  after `find -exec`, `xargs`, `env -S`, as a container image (`curlimages/curl:8.5.0`) or `--entrypoint`. Ruling D1: `observe` therefore refuses a write method or a body over a plain client, and a wrong-method probe
  against a production target needs a class above `observe`, which production refuses without an approval. A declared `load` class does not cover the `observe` floor, so `run --class load -- curl ...` is `class-too-low`;
- the decision is not allow (its own reason, `verdict` ask or deny);
- the command line names a host that an `adb` command reaches, also inside a string argument (`ssh h "adb -H HOST devices"`; every command of the string is read) (`-H HOST` and
  `-HHOST`, `-L tcp:HOST:PORT` and `-Ltcp:HOST:PORT`, a `-s` serial that holds a dot or a colon, the word after `connect`, `disconnect` and `pair`, an inline
  `ANDROID_ADB_SERVER_SOCKET=tcp:HOST:PORT` or `ANDROID_ADB_SERVER_ADDRESS=HOST`) that the scope does not allow for the declared class (`argv-out-of-scope`, like a URL; the host is
  judged as a bare host). Options are read as adb's own `getopt_long` reads them: short options are clusters (the flags `d a e`, the value letters `s t H P L p`; a value letter takes the rest of its word
  or the next word, so `-dH HOST`, `-dsHOST:PORT` and `-daLtcp:HOST:PORT` name a host), long options take `--name=value` or the next word and any unambiguous abbreviation of a name is the name. The
  word after `connect`, `pair` or `disconnect` is a host whatever it starts with (`adb connect -HOST`). The scan runs through the words of an `adb` command up to the first device-side word (`shell`,
  `exec-out`, `exec-in`, `emu`, `logcat`). A value option consumes its value whatever it is called, so `adb --one-device devices -H HOST shell id` reads `HOST`; a device-side word right after a word that holds a letter
  or name nobody listed ends nothing, and `wait-for-*` is a subcommand like any other. Also named: an inline `ANDROID_SERIAL=` (when it holds a dot or a colon) and `ADB_SERVER_SOCKET=tcp:HOST:PORT` (a `tcp:[` value is always a target: everything up to the closing bracket is the host, a zone id such as `%eth0` included, and a value with no closing bracket counts as a target too) (the names
  that adb's own binary holds). Inside a string argument a `-H` value and a `connect`, `disconnect` or `pair` word count only when they read like a host (a dot, a colon, `localhost`, a number of 8 or more digits, a `0x` word), so `--title "adb connect flow"` names none;
- the command line names a URL or an IP literal that scope does not allow for the declared class
  (`argv-out-of-scope`; the refusal names `argument`, redacted, `argument_reason` and, when the reason is `target-unparseable`, `argument_detail`). A URL starts at
  `http://`, `https://`, `ws://` or `wss://`, in any case, anywhere in an argument (`-uhttp://host` too), and since plan 6 at any other `scheme://` that no letter, digit, `+`, `.` or `-` stands before
  (`ftp://`, `sftp://`, `gopher://`, `ldap://`, `smb://`; also glued to a short option, `-xsocks5://host`): such a URL is judged by its host and port, as the `http://` URL with the same host and port
  is (a port the URL does not write is the scheme's own: `ftp://host` is port 21, `sftp://host` and `ssh://host` 22, `telnet://host` 23, `gopher://host` 70, `ldap://host` 389, `smb://host` 445, `ldaps://host` 636 and `ftps://host` 990, so a scope line `http://host` (port 80) does not cover them; a `host` line covers every port), so `curl ftp://other.example.test/a` is `argv-out-of-scope` unless the scope covers `other.example.test`. `file:` (`file:///path`, `file:/path` and `file:name`, found anywhere in a word except directly after a letter, a digit, `+`, `.` or `-`, so `docs/file:x`, `a:file:x`, `--url=file:x` and a word such as `see file:line` are refused too, on purpose: the rule fails closed; `profile:x`, `a.file:x`, `--file:x` and a bare `file:` are not one) is refused whatever the scope says, for every command (`argument_reason` `unsupported-scheme`): any program that reads a URL reads this machine's files.
  Two exceptions: (1) the tool argument of an MCP Inspector call: the value of `--tool-args-json` and the `key=value` words of `--tool-arg` of an `inspector` or `mcp-inspector` command that has `--cli` as its first word and is the program of the command (behind `env`, `sudo`, `timeout` and the like, an `npx` or `pnpm dlx` launcher,
  a container's image command, or `node .../.bin/inspector`; `chromium inspector --cli ...` is an argument of `chromium` and exempts nothing; a container run whose `--entrypoint` is not the Inspector, `docker run --entrypoint chromium IMG inspector --cli ...`, exempts nothing on any route) (`tools.inspector_data_indexes`), where the plugin's MCP path-traversal probe sends a `file://` canary to the server under test; any other flag of the same command (`--uri`, `--header`) and any other program is refused. A program outside the table can still read any file whatever its words say.
  (2) a CORS check's header: an argument that is exactly `Origin: VALUE` (the name in any case, spaces or tabs around the colon, a VALUE with no white space, quote or comma) and is the value of `-H` or `--header`
  (a separate word, glued as `-HOrigin: ...`, or `--header=Origin: ...`) names no network target, because the origin is data the target receives and not an address the command contacts (`cmdline._origin_header_value`).
  Only that header: `Referer`, `Host`, `X-Forwarded-*` and every other header are judged as before, an `Origin` value that holds two URLs is judged, and the request's own URL is judged as always.
  The loosening is the guard no longer refusing `curl -i -H 'Origin: https://other.example' URL` at `observe` when URL is in scope; [security-qa](../../security-qa/SKILL.md#cors-check) has the recipe. A URL with no host (`unix:///path`, `ftp://`) names no network host and is not judged. An IPv6 loopback literal is written in the scope as a `host` target
  with `match: "::1"` (the brackets are optional, `"[::1]"` also works) and is matched by the argument `http://[::1]:PORT/`; without that line the argument is `argv-out-of-scope`;
  a scheme-relative `//host` counts at the start of an argument or right after an `=`. It runs to the
  next white space, quote or comma, or to where the next URL starts, and a candidate that does not
  parse is refused. An IP literal, with or without a port, counts as a whole argument or after an `=`. One URL is never read as a
  target: exactly `http://qa-<run>-egress:3128`, with at most one trailing `/`, where `<run>` is the run id of this guarded run. It is
  the per-run egress proxy that a wrapper started, which a scanner's own proxy option names; another run's proxy, another port,
  `https`, a path, user-info, a query, a fragment, a different case and a guarded run without a run id all stay targets;
- the rate limit would make it wait longer than five minutes (`rate-limited`).

Otherwise it takes a token from the target's bucket (`third-party` at the default rate for a
third-party origin; files in `.deep-qa/cache/buckets/<run>/`, guarded state like the ownership cache), writes `action.start`, runs the command
without a shell in its own process group with `DO_NOT_TRACK=1` added to the environment, passes
stdout, stderr and stdin through, and writes `action.end`. The exit code is the tool's, except 124 to 127, which the guard keeps for
itself (see Exit codes). A tool that
is killed by a signal gives 128 plus the signal. A ledger that cannot be written stops the command
before it starts (exit 5).

Residual risk: bare host names, network ranges, target lists inside files named by an argument, and a URL
that a tool assembles from separate arguments (host and path apart) are not seen. The argv check is a
net, not a sandbox.

Two more limits of the class. The class you declare is a claim about the command: the guard reads the command line and the URLs on it, not the files a program loads or the requests a page or a spec sends
(a spec run under `observe` can send write methods; a browser session is one process). And it does not limit where a tool writes a file: an output option of a request (`curl -o`, `-D`, `--output`, `-w`)
can write a read-only request's answer outside the run folder, so give such an option a path inside it.

## What the hook reads beyond the guard

The PreToolUse hook reads command text only; it is a second layer, not a sandbox. Three decisions of plan 5 are written down here.

- **Text runners.** A heredoc body is text for `cat`, `tee`, `git` and `gh`, and code for anything that can run it. `git -c 'alias.x=!sh' x <<'EOF'`, `git config alias.x '!sh'`, the
  `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_n` and `GIT_CONFIG_VALUE_n` environment form with an `alias.` key or a `!` value, `GIT_CONFIG_PARAMETERS`, `gh alias set x '!sh'` and `gh alias import`
  make `git` or `gh` run a shell, so they count as text runners for the whole command, like `ssh` and `eval`: a paid line in a body asks. An alias set by an earlier call is not seen.
- **A bare backtick pair as the command word.** `` `cat <<'EOF' ... EOF` ``, bare, after `;`, after `&&` or at the end of a pipe, runs what the substitution prints. The tokenizer gives it a word
  of its own, as it gives the `$` of `$(...)`, so the paid reader asks for it as it does for its `$(...)` twin; the same holds right after a leading keyword (`{`, `if`, `then`, `else`, `elif`, `do`, `while`, `until`, `!`, `time`, `coproc`): the pair is a segment of its own, and the words after it stay on the keyword's segment, so `{ `date` nuclei -u x; }` is read as it always was.
  A pair that stands behind a launcher (`env A=1 `cmd``) is still read as an argument: giving it a word would turn a scanner that follows it (`env `date` nuclei`) from a denial into an ask, and a
  hook that decides less than it did is not an acceptable price. That form stays a known gap; its `$(...)` twin asks.
- **`eval` and `source` stay at parity with `lease.py create --yes`.** `eval 'nsc create'` and `source <(...)` are not read as commands today, and neither is `eval 'python3 lease.py create --yes'`
  or the same through a process substitution: the hook reads the text the call is made of, and a string handed to `eval` or a file named by `source` is not a command line of that call. The two
  stay at that parity on purpose. It is a known gap, decided and not chased: closing it needs a shell, and every later change to this reader keeps the paid line and the consent line equal.
- **`remote.py exec` is a launcher.** `remote.py [--root DIR] exec --lease ID [--with-secrets] [--] COMMAND...` runs COMMAND on a leased Docker host. Both readers read COMMAND as if it were typed here (`tools._resolve`, `hooks/guard.py::_peel`): the same tool name at the command position, so `exec -- nuclei`, `exec -- sh -c 'nuclei ...'` and `exec -- python3 -m cats.cli` are what they are typed alone, and the guard's own `run` wrapper behind `exec --` is allowed. `{PLUGIN}` is a plain word to the readers. COMMAND starts at the word after `--`, or at the first word that is no option, as `argparse` takes it; the program is the first word past a leading run of the options of bash's `exec` (`--`, `-c`, `-l`, `-cl`, `-lc`, `-a NAME`, `-aNAME`; `tools._exec_program_start` and `hooks/guard.py::_exec_program_start`, held equal by a test), because a remote shell that was given `exec -c nuclei` runs `nuclei`. `remote.py` now builds `exec -- WORDS`, so no word of COMMAND is an option there, and the readers still read past them. Note that the remote login shell must be bash (`exec --` is not a form dash knows). Any other first word that starts with `-` is no option the readers know: `tool_of` names it and the hook denies it (fail closed). A clustered interpreter flag (`python3 -Im remote`, `-IBm`, `-Imremote`) starts the module in both readers, as in the hook. What the hook said of the segment with `remote.py` as its program is kept besides (a guarded path among the words, text fed to a `python -m remote`, a guard-wrapped `tg_http.py exec`), so reading through never makes an answer weaker. `remote.py secrets ... --yes` is a consent command (`CONSENT`); `push`, `pull` and `status` are silent. The hook does not read the remote machine: a command it runs there is the guard's (that machine's) to judge. An accepted reading: the readers take the words of a `remote.py exec` line as the runner's command, so a container whose entrypoint is a plain HTTP client, followed by a `remote.py exec` call with a `--timeout` option, is read as the remote runner's command and not as arguments of the client. That is safe, because the image's own entrypoint would refuse the option and the line cannot run as the client it names.
- **Shells.** The hook and `tools.SHELLS` know `bash`, `sh`, `zsh`, `dash`, `ksh`, `csh`, `fish`, `pwsh`, `powershell`, `cmd`, `mksh`, `tcsh`, `ash`, `yash` and `rbash`; the guard's `run` command refuses
  each of them as a shell wrapper.

## Reason codes

| Code | Verdict | Meaning |
|---|---|---|
| `allowed` | allow | a target covers the action |
| `third-party-observe` | allow | `observe` on a declared third-party origin |
| `scope-missing` | deny | there is no `scope.yml` |
| `scope-invalid` | deny | `scope.yml` has errors |
| `unknown-class` | deny | not `observe`, `mutate`, `active-scan`, `exploit` or `load` |
| `target-unparseable` | deny | the target string cannot be judged; the decision carries `detail`, the cause as a fixed phrase (an encoded separator `%2f` or `%5c`, a dot segment, a `;`, an encoded percent sign `%25`, an unsupported scheme, an empty or invalid host, an invalid port). Allowing an encoded slash for a traversal check stays refused |
| `out-of-scope` | deny | no target and no third-party origin covers it; the decision carries `detail`, a fixed phrase that names the targets tried (their ids, at most eight, then a count) and the part of each that did not cover the address: `scheme differs`, `host differs`, `port differs`, `the path is outside the target's path`, `the address is outside the range`, `the name differs`, `the platform differs` or `a different kind of target`. For an argument of a command it is `argument_detail` |
| `third-party-observe-only` | deny | a third-party origin allows `observe` only |
| `class-not-allowed` | deny | the target does not list the class; with several matching targets the `detail` names each and the classes it allows |
| `load-on-production` | deny | `load` never runs on production |
| `production-needs-named-host` | deny | `active-scan` or `exploit` on production needs a `url` target or a `host` target without `*` |
| `ownership-unproven` | deny | no valid ownership proof for a non-local target |
| `capability-level` | deny | `exploit` needs `capability_level: L2` |
| `approval-required` | ask | a human must approve this flow on this target |
| `scope-unconfirmed` | ask | with `--run`, an action above `observe` while the human has not confirmed the current scope for that run; `deny` stays `deny`, and without `--run` the scope decision stands alone |
| `class-too-low` | deny | `run`: the tool needs a higher class |
| `shell-wrapper` | deny | `run`: the command hides what it runs |
| `guard-recursion` | deny | `run`: the command runs the guard or grants an approval |
| `driver-code` | deny | `run`: `playwright-cli run-code` or a `--filename` option (Node-side code, outside the browser policy) |
| `argv-out-of-scope` | deny | `run`: a URL or IP in the command is not allowed |
| `rate-limited` | deny | `run`: no token within the wait limit |

## Ledger

`.deep-qa/runs/<run>/ledger.jsonl`, one JSON object per line. Every entry has `seq`, `ts`, `event`,
`prev` and `hash`; the hash covers the previous hash and the entry, so editing or dropping an entry in
the middle is found by `ledger verify`. Cutting entries off the end is not.

| Event | Written by | Main fields |
|---|---|---|
| `action.check` | `check --run` | `verdict`, `reason`, `target` (redacted), `target_id`, `class`, `flow`, `surface` |
| `action.start` | `run` | `tool`, `argv` (redacted), `class`, `target`, `target_id`, `flow`, `approval`, `surface` |
| `action.end` | `run` | `start_seq`, `exit_code`, `duration_s`, `timed_out`, `error` |
| `action.refused` | `run` | `reason`, `class`, `target`, `tool`, `argv`, `flow`, `surface`, refusal details |
| `approval.granted` | `approve grant` | `approval`, `target_id`, `class`, `flow`, `answer`, `expires_at`, `scope_sha256` |
| `scope.confirmed` | `scope confirm` | `scope_sha256`, `answer` (masked) |
| `ownership.verified`, `ownership.failed` | `ownership verify --run` | `target_id`, `method`, `token_sha256`, `detail` |
| `backoff` | `backoff` | `target_id`, `seconds`, `source`, `blocked_until` |

The agent adds only these through `ledger append`: `run.start`, `run.end`, `model.stage`, `actions`,
`blocked_by_policy`, `budget.stop`, `finding.added`, `test.generated`, `lease.created`,
`lease.deleted`, `note`. The optional fields are stored when given: `surface`, `model`, `tokens` and
`count` (non-negative integers), `usd` and `eur` (finite, not negative), `detail` (a JSON object).
The guard's own events are refused by `ledger append`.

## Approval files

`.deep-qa/approvals/apr-<8 hex>.json` holds `id`, `run_id`, `target_id`, `action_class`, `flow`,
`answer`, `granted_at`, `expires_at` and `scope_sha256`. An approval applies to exactly that run,
target, class, flow and scope hash. The default lifetime is 120 minutes, at most 24 hours. Editing
`scope.yml` ends every approval.

## Scope confirmation files

`.deep-qa/approvals/confirm-<run id>-<first 16 hex of the scope sha256>.json` holds `kind`
(`scope-confirmation`), `run_id`, `scope_sha256`, `answer` and `confirmed_at`. It counts only when it is a
plain file of at most 64 KiB, `kind`, `run_id` and the full `scope_sha256` match, and `confirmed_at` is not
earlier than the run's own start time (from its id) and not more than 300 s in the future. Editing
`scope.yml` or starting another run needs a new confirmation. A file that does not count is replaced by the
next real `scope confirm`; one that counts is kept.

## State folders

`.deep-qa` and its `approvals`, `runs` and `cache` folders must be real folders. If one of them is a symlink
or a file, every command exits 5 (`state.py init` too), so that a repository cannot redirect the state.

## Redaction

Nothing below reaches the ledger, a refusal or any output:

- the value of a credential flag, the next word or the text after `=`: `-H`, `-u`, `-b`, `--header`,
  `--user`, `--proxy-user`, `-U` when the tool is `curl`, and every long flag whose name holds one of
  the stems `token`, `secret`, `passw`, `key`, `auth`, `cookie`, `session` or `bearer`, in any case.
  The rule is by name stem, not a list of flags, so `--client-secret` and `--oauth2-bearer` are covered;
- the value of `NAME=value` when NAME contains one of those stems (except `bearer`);
- in every other argument, what the text masker of the guard hides: the credential after `Bearer` or
  `Basic`, secret-named query parameters of a URL, URL userinfo (`https://***@host`), and the value
  after a secret-sounding name in `NAME=value`, `NAME: value` and `"name": "value"` pairs, such as a
  JSON body (`{"password":"***"}`). `true`, `false` and `null` stay.

Masking is by name, not by shape: a name of two words or more that ends in a descriptor word (`name`, `type`, `label`, `kind`, `count`, `size`, `length`, `format`, `algorithm`, `status`, `version`) describes a secret and is
none, so `api_key_name`, `secret_name` and `session_token_type` print their value even when it is a token. The by-value scrub is what hides the run's own values, wherever they stand: the value behind each `${VAR}` of a
role's credential fields and each target's ownership token. An identifier field of a role (`username`, `user`, `login`, `email`, `account`) is not a secret and stays visible unless its value is shaped like a credential
(`masking.IDENTIFIER_FIELDS`, `masking._credential_shaped`). A PEM or PGP private key block is hidden from its `BEGIN` marker to its `END` marker (the PGP armor ends its marker with ` BLOCK`); a public key and a certificate stay.

The scope check sees the real command line; only what is written or printed is redacted.

## Doctor

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/qa_guard.py" doctor
```

The JSON holds `schema` (`deep-qa/guard-doctor@1`), `python`, `scope` (`status` `ok`, `missing` or
`invalid`, `errors`), `runs` (each run's `ledger` state: `intact`, `absent` or `broken`), `dns_tool`
(`dig`, `nslookup` or `none`) and `lock_selftest`. A missing scope exits 0; an invalid scope or a
broken ledger exits 5.
