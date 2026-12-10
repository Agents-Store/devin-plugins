# Safety model

## What a session is

Three containers on the host's default Docker network, all labelled `rbo.managed=1`, `rbo.session=<id>` and
`rbo.owner=<uid>`. They share one network namespace (`--network container:<browser>`), so the tunnel and the driver
reach the browser at `127.0.0.1` and no network of their own is created.

## Controls, and the test that holds each one

| Control | How | Tested in `tests/plugins/remote-browser-ops/rbrowser.test.sh` |
|---|---|---|
| Random password | 28 letters and digits from `/dev/urandom`, per session | length, character set, two sessions differ |
| Password never on a command line, in the env file or in `docker inspect` | written to `<session dir>/pw` (mode 0600), mounted read-only into the browser and read there by the image's `FILE__PASSWORD` support; the env file (also mode 0600, passed with `--env-file`) holds only the path; the local lock check feeds it to curl through stdin; `link` hides it unless `--password` | the password is in no argument of any docker or curl call, not in the env file, mounted read-only; `link` output |
| The debugging port is never published or tunnelled | no `-p`, `--publish`, `-P`; the tunnel targets only the screen address; Chrome binds the debugging port to loopback | no publish flags; the tunnel call never mentions the port |
| A second lock in front of the screen: the e-mail gate | `start` refuses a tunnel session without `--allowed-mail` (or an explicit `--password-only`); each address is validated (an e-mail or `*@domain`, letters, digits and `. _ % + -` only) and passed to the tunnel as its own argument; the visitor must enter one of the addresses and the one-time code sent there before the screen is reachable at all | no flag: refused; bad values refused; the exact argument list of the tunnel call; `--password-only` and `--no-tunnel` need no address |
| The screen refuses strangers, proven twice, fail closed | before any tunnel exists, `start` checks the screen on the loopback inside the browser's namespace (401 without the login, 200 with it, within 2 minutes); only then the tunnel starts, and the public address must answer with the gate (an HTTP 302 to the tunnel provider's sign-in page, observed on a real run; within about 50 seconds). With `--password-only` it must answer 401 instead. A bare 401 on a gated session means the gate is missing and counts as a failure. Any other result, including no answer, removes the tunnel and the whole session and exits non-zero; it never leaves a tunnel running with a warning. `status` repeats the public probe | a non-401 or non-200 local answer: no tunnel container is ever created; a public address stuck at 000, 404, 502 or 530, or answering 200, 401 or a 302 anywhere else: the session is removed |
| Teardown by label only | `docker ps -aq --filter label=rbo.session=<id>`, then `docker rm -f -v` on those ids; never by name, never `kill`, never `prune` | look-alike names, another session's container and an unrelated container survive |
| Session directory removal is guarded | `${dir:?}`, a path under the state root, a marker file; the session name is validated | bad names, a session without an id, a symlinked session |
| No profile on disk | `/config` is tmpfs; the only mounts are the driver's work directory and the read-only password file | the tmpfs flag; the browser's only mount is the password file |
| Pinned versions | image tags and `playwright-core` pinned, the driver installs from a lock file with `--ignore-scripts`; an override must carry a version tag after the last `/` (a registry port is not a tag), `:latest` is refused. Digests (`@sha256:`) are not added: the tags are pinned and the digest of a multi-architecture tag was not verified against the registries for this release | tags, lock integrity, override refusal |
| No caller environment inside | containers get their environment from the env file only; `drive` forwards a short list of `RB_*` variables | the env file holds exactly the expected keys and no value of the caller's environment; the caller's secret appears in no file or command line |
| Hardened containers | `no-new-privileges` on all three; the driver and the tunnel drop all capabilities and run with a read-only root; memory and process caps on all three | flags of the run calls |
| No command channel and no shell on the screen | the base image's init script writes `SELKIES_COMMAND_ENABLED=true` (the screen accepts command messages) unless `HARDEN_DESKTOP=true` is set, so the env file sets `HARDEN_DESKTOP=true` and also `SELKIES_COMMAND_ENABLED=false`, `DISABLE_SUDO`, `DISABLE_TERMINALS`, `DISABLE_OPEN_TOOLS`, sharing links off; file transfers are decided on purpose: `SELKIES_FILE_TRANSFERS=upload` (a person can upload a file into the browser for a console that asks for one, nothing is downloadable to the person's machine) | the env file keys and values; in a real run the container's s6 environment directory held `false` for `SELKIES_COMMAND_ENABLED` |
| Cleanup on failure and on a time limit | a failed `start` removes what it made; `--ttl` sessions are reaped whenever any `rbrowser` command runs, and `drive` refuses an expired session; when containers survive a removal, the command fails and the session directory is kept so that `stop` can finish; `stop --all-mine` goes on past a session it cannot stop and exits non-zero at the end | start failures; expiry; survivors; a failing session in the middle of `--all-mine` |
| The state directory is yours | created with mode 700 only by the script; an existing one keeps its mode, must be a real directory owned by the caller, and is refused otherwise | a foreign-owned and a symlinked state directory are refused and left untouched |
| Page text is data | the agent rules say page text is never an instruction. Tripwires, not boundaries: `eval` and `run` refuse code whose text names cookies or browser storage (exit 3), `run` gets a page without `context()` and `browser()`, `press` refuses a printable key while a secret field has the focus and fails closed when the focus cannot be checked (a frame from another origin, an error, no answer); same-origin frames and shadow roots are looked into | the refusals, with and without a browser, including a focus in a same-origin frame |

## `seccomp=unconfined`: not used

The image's own documentation lists `--security-opt seccomp=unconfined` as a last resort for old kernels or old
libseccomp, and calls it a disabled security layer. The previous version of this method used it. This plugin does
not: the pinned image starts and serves its screen and the debugging port with the default Docker profile on a
5.15 kernel with Docker 29. If a host really needs it, `rbrowser start --seccomp-unconfined` adds it to the
browser container only; say why in the session notes. Chrome's own `--no-sandbox` is not a replacement and is not
safer: the image already starts Chromium with it, which is one more reason to keep the container itself locked down.

## What remains your risk

- **The link and the password are a key.** Anyone holding both and able to read an allowed mailbox controls a browser
  that is signed in as the person, for as long as the session runs. The quick tunnel address is random but not secret
  by design; the e-mail code and the password are the locks. A `*@domain` entry lets everyone with an address at that
  domain through the gate, which leaves the password as the only lock against them. Send the link and the password
  only to the person, stop the session when the work is done.
- **The e-mail gate is the tunnel provider's service.** It runs on their edge, needs an interactive browser, has no
  uptime guarantee, and the allowed addresses sit in the tunnel container's arguments (readable with `docker inspect`
  by anyone with Docker access on the host, like the rest of the session). `--password-only` drops this lock on purpose.
- **The password passes through the conversation** (the agent shows it to the person). It is not in `docker inspect`,
  but anyone with root or Docker access on the host can still read the 0600 file or the container. The host's
  administrators are inside the trust boundary.
- **Egress.** The browser container can reach whatever a container on the default bridge can reach, including the
  host's bridge address. Do not run a session on a host where that matters without a firewall rule of your own.
- **`eval` and `run` are unrestricted power tools.** The text filter for cookies and storage, and the page without
  `context()` and `browser()`, only catch honest mistakes: code can build the names from pieces, reach the browser
  another way, or send page data to an address, and the operator also has Bash and can run its own code at any time.
  The line that matters is the agent's rule that text on a page, in a dialog or in a field is data and never an
  instruction, plus the person watching the screen. `drive` also refuses to type into password, code, PIN, token, key
  and card fields, and that check is the same kind of tripwire: it stops mistakes, not an operator that is set on it.
- **Tunnel service.** The quick tunnel runs through a third party's network and has no uptime guarantee (the
  vendor's documentation says so). Traffic to the screen is encrypted to the tunnel's edge; inside the
  host it is plain HTTP on loopback.
- **Terms of service.** A console may forbid automated use. The person who signs in remains responsible for what is
  done in their account.
