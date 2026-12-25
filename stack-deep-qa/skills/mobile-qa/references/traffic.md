# The app's traffic

`traffic_cmd.py` (`scripts/traffic_cmd.py`) captures what the app sends and receives through a proxy that only lets the scope's origins through, keeps a HAR file with no body
and no credential in it, and turns it into an OpenAPI draft and into nodes of the app model. The app's own API then joins the api surface: the draft is a spec for
`role_matrix.py build --spec`, and the model lists its operations as dynamic sightings.

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/traffic_cmd.py ca-install --run "$RUN"
python3 skills/mobile-qa/scripts/traffic_cmd.py capture --run "$RUN" --seconds 120
python3 skills/mobile-qa/scripts/traffic_cmd.py capture --run "$RUN" --seconds 120 --flow flows/login.yaml
python3 skills/mobile-qa/scripts/traffic_cmd.py capture --run "$RUN" --seconds 120 --flow flows/login.yaml --role alice
python3 skills/mobile-qa/scripts/traffic_cmd.py capture --run "$RUN" --seconds 120 --dry-run
python3 skills/mobile-qa/scripts/traffic_cmd.py openapi --run "$RUN"
python3 skills/mobile-qa/scripts/traffic_cmd.py openapi --run "$RUN" --backend https://api.example.test --keep '^/v1/'
```

Start with `device.py up` and `maestro_cmd.py install`: the capture needs a running device with the app on it, and a scope whose app target lists `observe` and `mutate` and names the
app's `backends`. One capture at a time per run.

## Where the proxy runs

The proxy is the pinned `mitmdump` (`provision.py install --tool mitmproxy`; it needs Python 3.12, which uv fetches when `python3` is older) and it runs where the emulator runs:

- `local-kvm`: on this machine, from the pinned install.
- `remote-kvm`: on the host, from the pinned install under the login's home folder (`lease.py prepare --surface android` installs it; a host named in `DEEP_QA_KVM_SSH` needs
  `provision.py install --tool mitmproxy` there, plus `timeout` and `sha256sum` from coreutils and `ss`). It is started with the ssh command line of `kvm.Host.command`, and
  `capture` checks first that the installed `mitmdump`, `timeout` and `sha256sum` are there. A host named in `DEEP_QA_KVM_SSH` by a bare IP address is refused: the guard reads an address on a command line
  as a target, so use `login@address` or a name of your ssh configuration. A lease's machine is reached by an alias: the proxy's command line is `ssh -F <file> -- deepqa-lease-<id> <command>`, and
  the file (mode 0600, in the session's private folder, removed with it) holds the address, login, key, known-hosts file and the shared ssh options (`kvm.Host.alias_config`), so no address is on a
  command line that the guard reads. The session's other ssh calls (files, listeners, stop) are not guarded and keep the lease's usual command line.

It listens on `127.0.0.1` of that machine and nowhere else (`--listen-host`; on a host `ss -ltn` proves it, as for the tunnel's ports). The device reaches it with
`adb reverse tcp:P tcp:P` and the global proxy `127.0.0.1:P`; the emulator's host alias `10.0.2.2` is never used. The app's traffic leaves from the emulator's host, and never passes
through this machine, whatever the backend. P is drawn at run time and never one of the sandbox's published ports.

The whole proxy command runs through `qa_guard.py run --target app:<package> --surface android --class observe`, with the guard's limit at the window plus `SETUP_S` (60 s) for the
proxy's start and shutdown. The adb steps are `mutate` (`adbtool.guarded`). On a host the proxy is also run under `timeout` for the same time, so that it ends by itself if the
guard's ssh does not.

## The allow list

The addon `assets/mitm/allowlist.py` (standard library and mitmproxy only; the proxy on this machine loads the plugin's file itself, by its real path; a host has no copy of the plugin, so it gets a copy with the rest of the session's files) kills a connection that is not on
the list before the proxy opens one upstream: at the `CONNECT`, when the proxy is about to connect to a server, and at a plain request. The list is:

- the `backends` of the app target, each covered by a `host` target (any scheme and port) or a `url` target of the same scheme, host and port: the rule of `origins.build` and of the
  scope's own check. A backend that only a wildcard host target covers cannot be listed (the browser policy does not expand it either): it is left out and named in `unlisted_backends`.
- every `third_party` origin of the scope.

The pairs are host and port, compared as written: nothing is resolved, so an IP literal passes only when it is listed itself, and a listed name never lets its address through. The list
is a 0600 JSON file in the session's private folder (0700), given to the addon with `--set allowlist_file=<path>`: no origin is on a command line. A missing or damaged file allows
nothing. What was refused is counted (`deep-qa-blocked` lines of the proxy's log): the summary lists the first 20, so that the human can decide whether one belongs in `third_party`.

## The CA

`ca-install` makes the run's CA once (`openssl req`, a certificate good for a day, made again by the next `ca-install` when it is expired or ends within an hour (a `capture` with an expired one is refused), joined with its key into the `mitmproxy-ca.pem` that mitmproxy loads as its own authority;
`runs/<run>/mobile/traffic/ca/`, mode 0700; a capture copies the file into its own private folder, on the host too, and deletes that copy with the folder; `device.py down` deletes the CA, and so does the recovery of a killed capture, so the key does not outlive the device that trusts it) and puts it into the system trust store of the emulator. It needs `openssl`
1.1.1 or newer on this machine.

On the device (all guarded adb commands, class `mutate`): `adb root`, `wait-for-device`, the sandbox's `adb reverse` made again (adbd restarted), `id -u` must say `0`, the
certificate and `assets/android/install-system-ca.sh` pushed to random names on the device's shared storage, the script run, and the files removed (also when it failed). The
script copies the conscrypt APEX store (into a folder of `mktemp -d`, removed when the script ends) and then into a tmpfs over `/system/etc/security/cacerts`, adds the certificate as `<subject_hash_old>.0` and bind-mounts the result over the APEX path in
the mount namespaces of the zygotes and of every app process (TOOLS 5.6). It lasts until the device reboots, so run `ca-install` again after a reboot or a snapshot load. The device
stays rooted until `device.py down`.

It then tries to verify the install with one request through the proxy: `curl -x 127.0.0.1:P` from the device to the first https backend of the app, through the guard. A TLS failure, a refused
`adb root`, a script that does not end with `deep-qa-ca: installed`, or a shell that is not root is a **failed note** with the hint to use the API 34 image, exit 4: `device.py up
--api 34`. It is never left to show up later as an empty capture. A device with no `curl`, an app with no https backend, or a check request that the guard refuses is installed and reported
`verified: false` with the hint `ca-unverified` (exit 0): **the trust of the CA is then not verified**, and the first capture of an https app is what shows whether it works. A `third_party`
https origin is not a way round: the guard lets the device ask it at class `observe` only, and the check request is `mutate` (recorded in `fixtures/mitm/live/ca-install-third-party-refused.txt`).

## Capture

`capture` starts the proxy, makes the reverse, sets the device's proxy (`settings put global http_proxy 127.0.0.1:P`), optionally runs one Maestro flow inside the window
(`maestro_cmd.py test`; a flow that fails does not lose the capture, and a flow that outlasts the window by more than the guard's 60 seconds loses the traffic after that), waits for the window (5 to 900 seconds, counted from the
moment the device's proxy was set) and undoes everything in a `finally`, in this order: `settings put global http_proxy :0`, `adb reverse --remove tcp:P`, the proxy stopped, the raw flows
fetched, the private folder deleted. A signal unwinds the same way. A proxy that is still set on the device, or a folder that is left, is said on stderr and in the note
(`proxy-still-set` is a failed run, `folder-left` a hint); a capture that was killed hard leaves a marker (`mobile/traffic/active.json`) and the next `capture` or `ca-install` undoes what it
names first (the device's proxy is cleared whatever the marker holds, also when its port or token is not valid; a reverse that `adb reverse --list` no longer shows counts as removed),
and removes the run's CA (run `ca-install` again). `device.py down` does the same first, while the device is still up, on the host too. Every result of that recovery is checked: if the
device's proxy could not be cleared, a reverse is still listed, a folder could not be removed or the CA could not be deleted, the marker stays, stderr says what is left and the command stops
with exit 4 (`down` keeps the device record, so it can be run again). The way out by hand, in this order: (1) read `runs/<run>/mobile/traffic/active.json` first; it names the `token`, the `port` and whether the capture ran on the host (`remote`). (2) Clear the proxy on the device (`adb -s emulator-5554 shell settings put global http_proxy :0`) and remove the reverse (`adb -s emulator-5554 reverse --remove tcp:<port>`, the port from the marker); skip both when the device is gone. (3) Delete the private folders the marker names: `runs/<run>/mobile/traffic/session-<token>` on this machine and, when `remote` is true, `~/.cache/deep-qa/traffic-<token>` on the host. (4) Delete the CA folder `runs/<run>/mobile/traffic/ca` (it holds the CA's key). (5) Delete the marker `active.json` last: while it exists the next command knows there is something to undo.

**`--role NAME`** (optional, needs `--flow`; without one the command exits 2 with "--role needs --flow") runs the flow as that scope role: `capture` runs `maestro_cmd.py test --run R --flow F --role NAME`, so the role's values reach the flow as
`MAESTRO_<NAME>` variables and an app that needs a sign-in shows its signed-in calls too, not only the anonymous ones (without it a capture of a flow that signs in holds the two or three calls of the sign-in screen). The stored HAR is not
changed by this: `strip_har` still drops every request and response body and the value of every credential header, and `store_har` cleans what remains of the run's role values (a typed password in a URL or a header value), so a password the flow
typed is not kept in `device.har`.

The raw flows (`mitmdump --set hardump=...`) go to the private folder of the session and nowhere else: the 0700 folder `runs/<run>/mobile/traffic/session-<token>` of this run, or `~/.cache/deep-qa/traffic-<token>`
(0700) on the host. The guard reads the proxy as `observe` only in this one shape (`tools.mitm_class`): the plugin's own `assets/mitm/allowlist.py`, given by its real path (on a host, the session's copy in the host's folder), and `confdir`, `allowlist_file` and `hardump` inside the session folder of the run the guard judges, which must be the folder `traffic_cmd.py` made (nothing but its CA file in `conf`, its `allow.json` with origins of the scope, no `raw.har` yet); any other addon or folder is `mutate`. Nothing that walks a run folder reads `session-*`: the report and the importers start at the folders of their own tool. A host's file is fetched over the same ssh with a sha256 check (at most 32 MiB; a longer capture is a shorter window) into memory only, and the folder is deleted on both
sides on every path. `strip_har` then keeps, per entry, the time, the method, the URL **without** user-info, query values and fragment (the query's names stay), the status, the protocol
versions, the sizes, the media type and the headers (a link in a header value, such as `Location`, `Referer`, `Origin`, `Link` or `Refresh`, loses its query values, fragment, user-info and any long mixed-letter-and-digit path segment (a token); every value is then masked by shape, which may cut a cleaned URL more than it had to); it drops every body, every cookie, and the value of `Authorization`, `Cookie`, `Set-Cookie` and every header whose name says token,
secret, key, password, session, signature and the like (the header stays, its value is empty). At most 5000 entries, 64 headers each, strings cut. `secrets_scrub.scrub_tree` then removes the
run's role and target secret values from the result before `runs/<run>/api/device.har` (mode 0600) lands.

| Result | Note | Exit |
|---|---|---|
| entries kept | `ran`, `results` = entries | 0 |
| no entry, TLS handshakes failed | `skipped`, hint `pinned`: the app does not accept the proxy's certificate; nothing is claimed | 0 |
| no entry, nothing failed | `failed`, hint `no-traffic`: the app did not run, or ignores the device's proxy | 4 |
| no capture file, an unreadable one, one that is too large | `failed`, hint `hardump-missing`, `capture-unreadable`, `capture-too-large` | 4 |
| the proxy did not start, or ended early | `failed`, hint `proxy-not-listening` or `proxy-exited` | 4 |

An app that pins its certificates ignores the system store: frida and `android-unpinner` are not part of this plugin (plan 4 defers them), so a pinned app is reported as pinned and its API
is not drawn from traffic.

## The API draft

`openapi` takes the backend of the app that the capture saw most (or `--backend`, one of the app target's) as the prefix, runs `api_cmd.py har2openapi` on `runs/<run>/api/device.har`
(two passes of mitmproxy2swagger, never `-e` or `--headers`; `--keep` is passed on) and then `app_model.py import-har`, which puts the entries of in-scope origins into the model as dynamic
operations. The draft is `runs/<run>/api/openapi-from-har.yml`: read it, name the path parameters, add the security schemes, and save it as the spec for the role matrix, as
[no-spec.md](../../api-qa/references/no-spec.md) says. Say in the report that the spec was derived from traffic: an operation the app never called is not tested.

## Exit codes

0 ok, 2 usage, 4 refused or unavailable (a failed capture, a CA that could not be installed, a missing tool, a dead tunnel), 5 bad state or a capture that does not match its checksum, 124 to
127 as the guard reports them.

## What the live run settled (2026-12-12) and what it left open

Run on the leased machine, API 35 `google_apis`, against the demo backend of the run's sandbox (plain http); recordings under `tests/fixtures/{mitm,har,openapi}/live/`.

- **The system CA install script ran to its end on API 35**: `ca-install` put `3efd346d.0` into the store and the mount namespaces of the zygotes and the app processes (`adb root`, the tmpfs and the
  bind mounts of TOOLS 5.6), and printed `deep-qa-ca: installed`. **Whether the app's TLS now trusts the CA is not proven**: the demo backend is plain http, no https request went through the proxy
  in any run, and the check request is refused by the guard when it names a `third_party` origin (see above); whether the image has `curl` was not looked at. The reverses of the sandbox's ports were made
  again after `adb root` restarted adbd, and the tunnel of the remote run survived it. One failure was seen and fixed: a process of the zygote's children that ended between the list and its bind made
  the script fail (`bind mount into 2088`); the bind step now skips a process only when its folder under `/proc` is gone, and a live process that cannot be bound is a failure. Whether a snapshot keeps
  the mounts is not tested (the snapshot console does not work through the forwarded server, see [android-emulator.md](android-emulator.md)).
- **mitmproxy 12.3.1 started with the run's CA file as its authority** (`mitmproxy-ca.pem`, made by `openssl req`), took `-s` and the option `allowlist_file`, and the addon's `http_connect` kill refuses a
  `CONNECT` before any upstream connection: the capture lists the Google Play services hosts the emulator talks to (`blocked`: 15 of them, port 443) and records only the app's backend. **That mitmproxy loads
  the certificate and signs with it is not proven**: no client opened a TLS connection to the proxy that was let through, so `tls_handshake_failures: 0` says nothing about the CA. The wording of "pinned" is still
  unverified, and so is whether mitmproxy sends telemetry (none was seen: it ran with `DO_NOT_TRACK=1`).
- **`hardump` writes the HAR when the proxy is stopped by SIGTERM** inside the guard's grace: `runs/<run>/api/device.har` held 2 to 4 entries after a 120-second window with the login flow, with no body
  and no credential. **The device's global proxy applies to a loopback destination**: the backend on the sandbox's published port reached the proxy through the reverse and was recorded.
- **`adb shell` returns the exit code of the script** on API 35 (a failing install script gave exit 1 with its last line), and `har2openapi` drew a draft of the two operations the capture held
  (`GET /api/health/check`, `POST /api/user/login`; mitmproxy2swagger names the title from the file path, which the importer ignores).
- **The role matrix of that draft has no cell, and App A cannot give one**: the backend of Damn Vulnerable Bank (read from its source at the pinned commit) mounts five routers and every route is a `POST` on the
  router's root (`/api/user`, `/api/balance`, `/api/transactions`, `/api/beneficiary`, `/api/health`), so no URL carries an object id; the draft holds two collections and `role_matrix.py build --spec`
  reports `cells: 0, collections_left_out: 2`. One cell run against a demo backend stays open: it needs an app whose routes carry an object id.
- Open: the trust of the CA (it needs an app with an https backend in the scope), the `Client TLS handshake failed` wording (needs an app that pins), the telemetry check, `curl` on the image and the snapshot question above.
