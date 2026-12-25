# iOS simulator on a Mac (`mac-ssh`)

`device.py up --backend mac-ssh` boots an iOS simulator on a Mac reached over ssh and gives it the sandbox's ports. This chapter was written from documented behaviour and one probe of a Mac (2026-12-12: macOS 26.3.1
arm64, Xcode 26.1.1, runtimes iOS 17.5 to 26.2, 25 iPhone simulators, no password for `sudo`), and then run live on a rented Namespace Mac the same day: the table in the last section says what that run
settled and what it left open (a few items are still unchecked, and the Scaleway Mac mini path is pending). The unit tests use the documented shapes in `tests/fixtures/ios/` and the recordings of that run in `tests/fixtures/*/live/`.

## The Mac

The Mac is a host like the host of `remote-kvm`, with the same ssh model (`kvm.Host`): it comes from `DEEP_QA_MAC_SSH` (a name of your ssh configuration or `login@host`,
never a bare IP address) or from a Mac lease record (`--lease ID`, reached through an alias in a run-private ssh configuration, so that no address is on a command line the guard
reads; `down` removes that file). The same shared ssh options apply (`sshopts.py`), your configuration for `DEEP_QA_MAC_SSH` may not forward ports or run a local command, and the
host, the address and the login are never printed, written to a file of the run or put in the ledger. `device.py` does not rent, prepare or delete the Mac; `down` never deletes a leased one. A Mac is rented, prepared and deleted by
`lease.py` (below).

**A leased Scaleway Mac and the Docker host of a hop take their address and login from the lease's key file in the state home, not from `leases.json`** (the project's file, which the app under test can write). A lease with no key file there, an unusable one, one without an address or login, or one whose address or login differs from the record's is refused with exit 4 (`refused: ...`, no address printed) before any ssh, scp or rsync runs, by `device.py up`, `status` and `down`, the build and Maestro commands that reach the Mac, `hop_up` and the revoke of `down`, as `remote.py` refuses it ([remote.md](../../deep-qa/references/remote.md)); `lease.py create` writes the two lines once the Mac answers ssh. A Namespace Mac has no key file and is reached through the gateway by its instance id, so this check does not cover it. **A Scaleway Mac created before release 1.0.0 has no address in its key file and is refused until it is created again** (its 24-hour minimum is paid either way). When `down` cannot take the hop's key line off the Docker host because the key file does not vouch for that lease, it prints the manual step with the cause "the lease's key file does not vouch for it", not "the machine did not answer".

### A leased Mac

A Mac for the tests comes from a lease: `lease.py create --kind namespace-macos --run "$RUN" --shape 6x14 --minutes 90` (a Namespace macOS instance, billed per minute, USD per minute 0.06 prepaid / 0.09 overage for `6x14`
on 2026-12-12; the consent shows the total at the overage price) or `--kind apple-silicon` (a Scaleway Mac mini, with Apple's 24 hour minimum). Both are described in [leases.md](../../deep-qa/references/leases.md), with the
deadline (the server's own `--duration` for Namespace) and the prerequisites: `nsc` on `PATH` and either `nsc login` or a token file named by `NSC_TOKEN_FILE`, made with `nsc token create --user` and instance grants.

```bash
# --yes is the human's consent to the price; delete right after the tests
python3 skills/deep-qa/scripts/lease.py create --kind namespace-macos --run "$RUN" --shape 6x14 --minutes 90 --yes
python3 skills/deep-qa/scripts/lease.py prepare --run "$RUN" --lease "$LEASE" --surface ios
python3 skills/mobile-qa/scripts/device.py up --run "$RUN" --backend mac-ssh --lease "$LEASE"
python3 skills/deep-qa/scripts/lease.py delete --lease "$LEASE"
```

`prepare` runs `assets/lease/prepare-macos.sh`: the Xcode licence and first launch (`sudo -n` on a Namespace Mac; a Scaleway Mac's password goes to `sudo -S` on standard input only), and `xcodebuild -downloadPlatform iOS` **unless an iOS
runtime is present** (it says so when it skips), then the pinned darwin-arm64 JDK and Maestro. A Namespace Mac is reached through its gateway, and **the gateway refuses port forwarding** (`-L` and `-R`; it allows command channels only). So a Namespace lease connects through the Mac's own sshd, which `prepare` enables behind the gateway:
the alias in the run-private ssh configuration carries the hop (`HostKeyAlias`, a `ProxyCommand` through the gateway; `kvm.Host` writes it, and the instance id, the cluster and every path are validated), and the simulator's `-R` tunnel goes through that inner sshd. Namespace bills per minute; make sure your use fits Apple's macOS licence.

The login shell of a Mac is zsh, where an unquoted `$VAR` is not split into words. So nothing relies on word splitting:

- a command is one list of words, each quoted for `/bin/sh` and sent as `/bin/sh -c '<line>'` (the login shell sees three words and one quoted string);
- a script of several lines is sent as `/bin/bash -s` with the text on standard input;
- a path on the Mac is relative to the login's home (the folder an ssh command starts in), so the login's name is never on a command line.

Anything the Mac's own preparation needs as root (`xcodebuild -runFirstLaunch`) goes through `macssh.remote_sudo`: the password is `DEEP_QA_MAC_SUDO_PASSWORD`, sent on standard input only (`sudo -S -p ''`), never in an argument or a
file; unset means `sudo -n`, which fails at once if the Mac asks (the Mac probed on 2026-12-12 asks for none).

`doctor.py --probe` adds the row `mac_ios`: it runs `xcrun simctl list devices available -j` on the Mac and reports only how many iOS runtimes and iPhone simulators it saw. The
`ios` capability lists `mac-ssh` only when `DEEP_QA_MAC_SSH` is set and that row has not failed.

## The simulator

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/device.py up --run "$RUN" --backend mac-ssh
python3 skills/mobile-qa/scripts/device.py status --run "$RUN"
python3 skills/mobile-qa/scripts/device.py screenshot --run "$RUN" --out ".deep-qa/runs/$RUN/evidence/ios/home.png"
python3 skills/mobile-qa/scripts/device.py launch --run "$RUN"
python3 skills/mobile-qa/scripts/device.py reset --run "$RUN"
python3 skills/mobile-qa/scripts/device.py down --run "$RUN"
```

- `up` lists the simulators (`simctl list devices available -j`), takes an existing iPhone of the newest iOS runtime that is shut down (the plain model of the highest number first),
  boots it and waits for it (`simctl boot`, `simctl bootstatus -b`), then opens one `ssh -N` with an `-R 127.0.0.1:P:127.0.0.1:P` for each published sandbox port P. The simulator shares the
  Mac's network, so `localhost` on it is the Mac: there is no `adb reverse`, no adb server and no `-L`. Each port must listen on the Mac's loopback address only (`netstat -an -p tcp`);
  sshd's `GatewayPorts` makes it listen on every address, and then `up` tears the tunnel down, shuts the simulator down and exits 4.
- Nothing is created: no `simctl create` (UNVERIFIED), and a Mac without an iOS runtime, or without an iPhone for it, or whose iPhones are all booted by someone else, is a refusal that names the
  step that fixes it (`xcodebuild -downloadPlatform iOS`, a step of the Mac's preparation that this wrapper never runs).
- `device.json` of a simulator has `backend` `mac-ssh`, no `serial` and no `adb_server`, `udid` (the simulator), `api` (the iOS major version) and `app` (the bundle id of the scope's iOS
  app target, `platform: ios`); `ssh` says where the Mac comes from, never the Mac.
- `screenshot`, `launch` and `reset` act on the app and go through the guard: `qa_guard.py run --target app:<bundle id> --surface ios --class <class> -- ssh ... /bin/sh -c '<xcrun simctl ...>'`.
  The class is the guard's own reading of the `xcrun simctl` command (below), so the wrapper and the gate always agree. `reset` terminates the app and uninstalls it (the data goes with it);
  install it again with `maestro_cmd.py install`. `shell` and `dump` are Android's and exit 2.
- Booting, shutting down, the tunnel and the listener check are the run's infrastructure and are not guarded. `down` shuts the simulator down, stops the tunnel and removes `deepqa-ios-<run>` and
  `deepqa-maestro-<run>-*` from the Mac.

### The guard's table for `xcrun`

| Class | `xcrun` forms |
|---|---|
| `observe` | no word; `simctl list` with only `devices`, `runtimes`, `devicetypes`, `pairs`, `available`, `booted`, `shutdown`, `-j`, `--json`, `-v`, `-e` and UDIDs; `simctl bootstatus UDID` (also `-d`); `simctl io UDID screenshot [--type=T] FILE` |
| `mutate` | `simctl install`, `launch`, `openurl`, `terminate`, `uninstall`, `keychain`, `boot`, `shutdown` and every other subcommand nobody listed; `bootstatus UDID -b` (it boots the device); a simulator named by anything but its UDID (`booted`, `all`, a name); every other program run through `xcrun`; any word cut at a shell metacharacter |

`simctl_argv` (`macssh.py`) builds only the forms of a closed list of subcommands and refuses a missing, `booted`, `all` or name simulator: every call names the UDID. The hook asks, in a
project under test, about an `xcrun` that is not run through the guard, as it does about `adb`.

## The app

```bash
python3 skills/mobile-qa/scripts/build_app.py build-ios-simulator --run "$RUN"
python3 skills/mobile-qa/scripts/build_app.py build-ios-simulator --run "$RUN" --where mac:LEASE_ID --scheme Shop
python3 skills/mobile-qa/scripts/build_app.py build-ios-simulator --run "$RUN" --build-var EXPO_PUBLIC_API_URL=http://127.0.0.1:8080
python3 skills/mobile-qa/scripts/maestro_cmd.py install --run "$RUN"
```

- Xcode needs a Mac, so the build runs there and nowhere else. `--where mac` (the default) is the Mac of the run's iOS device, else `DEEP_QA_MAC_SSH`; `mac:ID` is a Mac lease of the run.
- `git archive HEAD | ssh mac tar -x` puts the tracked files only into `deepqa-build-<run>` on the Mac (`.deep-qa` is removed from the copy first); the owner's tree is never built in, and the folder
  is removed afterwards, on a failure too.

| Framework (from `detect.py --write`) | Steps, in the copy on the Mac |
|---|---|
| `expo` | the `install` step, the project's own `node_modules/.bin/expo prebuild --platform ios --no-install`, `pod install` in `ios/`, `xcodebuild` |
| `react-native` | the `install` step, `pod install` in `ios/`, `xcodebuild` |
| `flutter` | `flutter --suppress-analytics build ios --simulator` (Flutter is not pinned: install it on the Mac) |
| native iOS | `pod install` when the project has a Podfile, `xcodebuild` |

The `install` step is the one of an Android build ([building](building.md), "The install step"): the package manager comes from the lockfile that the commit holds (`npm ci --ignore-scripts`, the pinned
`pnpm install --frozen-lockfile --ignore-scripts` or `yarn install --frozen-lockfile --ignore-scripts --non-interactive`), never from a lockfile made on the Mac, with its store or cache in `~/deepqa-build-<run>-pm`
beside the copy. `lease.py prepare --surface ios` installs the pinned pnpm 10, pnpm 11 and yarn with the other iOS tools, their `node_modules/.bin` goes first on the step's `PATH`, and a Mac without the one the project needs
fails the `package manager` row of the preflight with the `provision.py install --tool` command. yarn Berry and a project with no lockfile exit 4; `ios-build.json` records `"manager"`, `"manager_version"`, `"manager_why"` (`project-pin` or `fallback`) and `"node_version"` (names and versions only). The Mac's Node is read on the Mac (`node --version` with the step's `PATH`) in the same preflight call as its other facts, and the pnpm pin is chosen by it: `lease.py prepare` does not install the pinned Node there, so an older Node on the Mac makes the newest pnpm give way, or fails the `package manager` row when the project's own pinned major needs more.

- `xcodebuild -workspace W -scheme S -configuration Release -sdk iphonesimulator -derivedDataPath deepqa-derived CODE_SIGNING_ALLOWED=NO` (`-project` when there is no workspace). The workspace is the
  one `.xcworkspace` of the folder (`Pods.xcworkspace` never counts), the scheme is its name unless `--scheme` says otherwise. Each step runs under `env -i` with an allow-listed environment
  (`CI=1`, `EXPO_NO_TELEMETRY=1`, `DO_NOT_TRACK=1`, `COCOAPODS_DISABLE_STATS=true`, a UTF-8 locale); no `SCW_*` and no `DEEP_QA_*` reach it. macOS has no `timeout`: the limit is `perl`'s alarm
  (the install step 20 minutes, the prebuild 10, `pod install` 30, `xcodebuild` and Flutter 60), and a step that ran its whole limit also has what it started stopped by the folder's exact name; exit 124.
- **`--signing none|adhoc`** (`build-ios-simulator`, default `none`: the argv above, unchanged). `none` builds unsigned, and a simulator app that uses the Keychain (an Expo app with a secure-store module is one) then shows an error screen at launch and
  never boots: the simulator log of the app holds `SecItem ... -34018` (a missing keychain entitlement). Repeat the build with `--signing adhoc`: the one word `CODE_SIGNING_ALLOWED=NO` becomes `CODE_SIGNING_ALLOWED=YES CODE_SIGN_IDENTITY=- CODE_SIGN_STYLE=Manual DEVELOPMENT_TEAM= PROVISIONING_PROFILE_SPECIFIER=`
  (ad hoc: identity `-`, manual style, no team, no profile). The entitlements of such a build are in the `__TEXT,__entitlements` section of the binary (`otool -s __TEXT __entitlements <binary>` on the Mac); `codesign -d --entitlements -`
  prints an empty dictionary for it. `ios-build.json` records `"signing"` (`none` or `adhoc`). Flutter signs its own simulator build, so `--signing adhoc` with a Flutter project exits 2 and runs no step.
- The `.app` is found by glob under `Build/Products/Release-iphonesimulator/` (Debug for a native project; Flutter: `build/ios/iphonesimulator/`) and must be exactly one. Its `CFBundleIdentifier` is read with `plutil` on the Mac and
  again with `plistlib` on the fetched `.ipa`: it must equal the scope's iOS app, or the command exits 4 and writes nothing.
- `runs/<run>/mobile/app.ipa` is the `.app` zipped as `Payload/<App>.app` (for MobSF), compared by sha256 with the Mac's own `shasum` (a mismatch is exit 5); `ios-build.json` records the bundle id,
  the framework, `where`, `dirty` and `app_on_mac` (`deepqa-ios-<run>/<App>.app`, relative to the login's home: the `.app` that `install` puts on the simulator). No host, address or login is written.
- **Repeating a build.** `down` removes the simulator and, with it, the `.app` and the Mac's build folder; `mobile/app.ipa` and `ios-build.json` stay. `ios-build.json` records `"steps"`: `[{"name": ..., "argv": [...]}]`, the argv words of every step that ran
  on the Mac, in order (the install, the prebuild, `pod install`, `xcodebuild`, or Flutter's one build), and `"signing"`. That is the recipe to repeat or change a build (for example the same `xcodebuild` with `--signing adhoc`). It holds words only: never an
  environment value (a `--build-var` value is not in an argv; its name is in `build_vars`), never the Mac's address or login. `maestro_cmd.py install` needs the `.app` on the Mac again, so after `down` the build is repeated; installing from the kept `.ipa` is not a feature of this plugin yet.
- **No cleartext patch on iOS.** `--cleartext-sandbox` is an Android option (`build-ios-simulator` has none: exit 2). App Transport Security does not apply to a connection to an IP address literal such as `127.0.0.1`, so a
  simulator build that talks to the sandbox needs no exception and no patch.
- `--build-var NAME=VALUE` (repeatable) is the same option as on Android ([building](building.md), "Public build variables"): `EXPO_PUBLIC_*` only, no secret-like name, a URL value must be a backend of the scope. The variables are in the environment
  of `expo prebuild` and `xcodebuild` (the Release bundle is made by an Xcode build phase), each one shell word, and not of the `install` or `pod install` step; `ios-build.json` records the names. A project that is not Expo or React Native exits 4.
- `maestro_cmd.py install` reads the bundle id of that `.app` again on the Mac and runs `simctl install` only when it is the device's app (exit 4 otherwise); `--apk` is refused.

## The flows

```bash
python3 skills/mobile-qa/scripts/maestro_cmd.py test --run "$RUN" --flow flows/login.yaml --where mac
```

- On a simulator Maestro runs on the Mac against the simulator's UDID: `maestro --device <udid> test --format junit --output ... --test-output-dir ... --debug-output ... FLOW`, the pinned
  darwin-arm64 build under `~/.cache/deep-qa/tools` with the pinned JDK 17 (`provision.py install --tool temurin-jdk` and `--tool maestro` on the Mac; the lock pins both for `darwin-arm64` by URL and sha256). `lease.py prepare --surface ios` installs the Mac's tools in this order: `node` (the pinned darwin-arm64 Node, first: the package managers are installed with its `npm`, which a non-interactive login on the Mac image does not have), `temurin-jdk`, `maestro`, `pnpm-10`, `pnpm-11`, `yarn`.
- The flows are read and checked here first, exactly as for Android (the same closed list of commands, no script, no `*WithAI`, `appId` is the scope's app); the checked private copy is shipped to
  `deepqa-maestro-<run>-<n>` on the Mac (mode 0700). A custom-scheme `openLink` is refused on iOS: no Info.plist is imported into the app model, so no deep link can be judged.
- A role's values reach Maestro only through `env.sh` in that folder (written from standard input under `umask 077`, sourced by the run, never on a command line); the folder is removed whatever
  happens, and the report and the artifacts are fetched back as a tar, cut on the Mac at the size limit (`head -c`) and unpacked by `macssh.safe_untar` (regular files and folders only, no link, bounded) into a new folder that joins the run's only when the whole tar was good: an oversized, empty, truncated or damaged tar is a failed run whose warning names the check, and keeps nothing. A flow that typed a role value keeps no image.
- A failed run lists its failed flows: `"failures": [{"flow", "why"}]` in the printed JSON, as on Android ([maestro](maestro.md)). When **every** flow of a run failed, one more line is written to stderr: "every flow failed: if the app does not open,
  read the simulator log of the app (xcrun simctl spawn <udid> log show --last 10m) on the Mac". An app that does not start on the simulator (a Keychain error screen, see `--signing adhoc`) looks like that: six failures with the same cause.
- The results are the same files as on Android (`report.xml`, `artifacts/`), so `mobile_results.py candidates` reads them; a run on a simulator is the surface `ios` and its candidate ids and evidence
  (`evidence/ios/`) are its own. A driver that never started is a failed run with a hint, never a finding. The device-lost marker and the logcat capture are Android's.

## Flow quirks on iOS

What a simulator shows differently from an emulator, seen in the pilots. Each bullet says what goes wrong and the form that works. The flow checker accepts every form below.

- **`back` is Android's key.** On iOS there is no back key: tap the app's own back control (`tapOn: {id: "back-button"}`, or the label its navigation bar shows).
- **`hideKeyboard` can tap a link.** On iOS it taps a point of the page to dismiss the keyboard, and what lies under that point gets the tap. Leave the keyboard alone (the next `tapOn` closes it), or tap a neutral element such as a heading.
- **A text selector matches the first control that holds the word.** `tapOn: "Password"` finds `Forgot password?` before the field. Use an id (`tapOn: {id: "password"}`) or an anchored regex (`tapOn: "^Password$"`).
- **A tab's label includes its position.** The tab bar item is `Account, tab, 2 of 2`, not `Account`. Select it by the whole label, by a regex (`tapOn: "Account.*"`) or by id.
- **An optional "Save Password" sheet** may follow a sign-in, and not on every run. Tap its dismiss choice only when it is on screen, and only on iOS:

  ```yaml
  - runFlow:
      when:
        platform: iOS
        visible: "Demo Sheet Button"
      commands:
        - tapOn: "Demo Sheet Button"
  ```

  (`Demo Sheet Button` stands for the sheet's own dismiss button: read its label off a screenshot of your run; the example only shows the shape.)
- **The strong-password sheet empties the password field.** On a sign-up form the simulator offers "Use Strong Password?" when the password field gets focus; until the sheet is dismissed the field stays empty, so a sign-up flow never completes and the next step fails on a missing value.
  Dismiss it before typing, with the same optional tap: `runFlow` with `when: {platform: iOS, visible: ...}` and the choice that lets the user type their own password. The button's exact text is UNVERIFIED (it was not
  recorded in the pilot, and it depends on the iOS version and language): read it off a screenshot of the sheet and put it in the flow. The plugin does not switch AutoFill off on the simulator.

## Static iOS

```bash
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsfscan --run "$RUN"
python3 skills/mobile-qa/scripts/mobsec_cmd.py mobsf --run "$RUN" --ipa .deep-qa/runs/$RUN/mobile/app.ipa
```

- **A simulator build's entitlements are read from `__TEXT,__entitlements`** (`otool -s __TEXT __entitlements <binary>` on the Mac), not from the signature: `codesign -d --entitlements -` prints an empty dictionary for it, and an empty dictionary there is no sign of a missing entitlement.
- `mobsfscan` reads the project's source (Swift, Objective-C, the Info.plist) and needs no Mac. It runs on the agent's machine, not on the rented Mac: install it there (`provision.py install --tool mobsfscan`); it is not in the Mac's tool list (`lease.py prepare --surface ios` installs the JDK, Maestro and the package managers only). `mobsf --ipa FILE` takes an `.ipa`: it must hold exactly one `Payload/<App>.app/Info.plist` (read, never
  unpacked) and, when the scope names an iOS app, be that app (exit 4 otherwise). MobSF's static analysis of an `.ipa` runs on Linux in the offline container; whether it accepts a simulator build is
  UNVERIFIED.

## The sandbox on a Docker-host lease

When the sandbox runs on a leased Linux machine (`lease.py create --purpose docker-host`, then `remote.py push`, `exec -- ... sandbox.py up`), the simulator reaches it through a hop that **the Mac dials itself**. This machine opens
no tunnel, no `-R` and no `-L`, and nothing listens on it, not even on its loopback:

```bash
python3 skills/mobile-qa/scripts/device.py up --run "$RUN" --backend mac-ssh --lease "$MAC_LEASE" --sandbox-lease "$DOCKER_LEASE" --sandbox-run "$SANDBOX_RUN" --ports 41001,41002
```

- `--sandbox-lease` names the Docker-host lease. `--sandbox-run` is optional: the run whose sandbox runs there (default: `--run`). `--ports` is optional too and lists the sandbox's published ports to forward; without it the ports are the ones that run publishes
  on the lease (`sandbox.py ports --run R --json`, read over the command channel). A port that run does not publish is exit 2 and nothing is changed. `--sandbox-run` and `--ports` need `--sandbox-lease`, which needs `--backend mac-ssh`.
- The order: (0) the lease's host keys are read first (none known yet is exit 4 before the Mac or the lease is touched). (1) the Mac must reach the lease's ssh port (`nc -z`); if it cannot, exit 4 "the Mac cannot reach the Docker host's ssh port" and nothing was authorized (a Mac with no `nc` is named as that, not as an unreachable port). (2) On the Mac, in a folder `deepqa-hop-<run>` (mode 0700), `ssh-keygen`
  makes an ed25519 key; only the public line comes back. (3) `remote.py authorize-hop` appends one restricted line to the lease login's `authorized_keys`:
  `restrict,port-forwarding,permitopen="127.0.0.1:P",...,command="/bin/false" <key> deepqa-hop-<run>-<lease>`. The key's local forwards go to the named loopback ports only, and it has no pty, agent, X11 or command; it may still request remote (`-R`) forwards, which sshd keeps on the lease's loopback (`GatewayPorts no`): a process on the lease that connects to such a listener is carried back to the Mac's side and never to a new place on the lease, so the listener adds no way into the lease, and the lease is deleted after the session. Both scripts that write the file (`authorize-hop` and `revoke-hop`) leave `authorized_keys` at mode 0600 and rewrite it by a rename, so an `authorized_keys` that is a symlink is replaced by a regular file. (4) The lease's host key (from the lease's own known-hosts
  file), its address and its login go into the Mac's folder, never to this machine's output. (5) On the Mac one `ssh -N -f` with a `-L 127.0.0.1:P:127.0.0.1:P` per port starts, with the host key pinned (`StrictHostKeyChecking=yes`), only the hop key and `ExitOnForwardFailure=yes`.
  (6) The same listener check as for the reverse tunnel: every port must listen on the Mac's loopback only, or the hop is torn down and `up` exits 4.
- The scope's app target keeps `backends: [http://127.0.0.1:P]`: on the Mac, `127.0.0.1:P` is now the sandbox.
- `status` shows `hop_alive` (`true`, `false`, or `"unknown"` when the Mac did not answer: that is not the same as a hop that is down). A Mac that answers nothing also gives `simulator_state: "unknown"`; `status` still prints the rest and exits 0. `device.json` holds `hop` with the lease id, the sandbox's run, the ports and `pid: "mac"` (the ssh runs on the Mac), `tunnels` empty, and never an address, a login or a path.
- `down` stops the Mac's ssh (its recorded pid, checked against its command line first), removes the folder with the key, and runs `remote.py revoke-hop`, which removes that one marker line only. If the line cannot be removed
  `down` exits 4, keeps the record and prints the one step to do by hand; the line also goes with the machine when it is deleted.
- The commands that need the sandbox (`launch`, `screenshot`, `reset`, `maestro_cmd.py install` and `test`) stop with exit 4 when the hop is not running.

UNVERIFIED until the first live session: that a rented Mac can open an outbound ssh connection to the lease; that the restricted line works as the OpenSSH manual says on the lease's image; `pgrep`, `ps` and `nc -w` on macOS.

## Current limits

Said plainly, because a run that skips them must say so in its report and not call them passed:

- **Monkey is Android only.** There is no `monkey_cmd.py` for a simulator, and an iOS task for it is skipped with the reason "Android only".
- **The traffic capture is Android only.** `traffic_cmd.py` puts a CA into an emulator's system store and sets its proxy through adb; there is nothing like it for a simulator yet, so the API of an iOS app joins the
  api surface only through a spec, never through a capture.
- **A custom-scheme deep link is refused in an iOS flow.** The app model has no iOS manifest (no Info.plist is imported), so no scheme can be judged against it.
- **Expo and React Native simulator builds are Release.** A Debug build asks a Metro server that the Mac does not have and shows "No script URL provided".
- **A simulator app that uses the Keychain needs `--signing adhoc`.** The default build is unsigned, so the app shows an error screen and the simulator log holds `SecItem ... -34018`; see "The app".
- A Scaleway Mac mini has not run live yet (no stock on 2026-12-12); the Namespace path has.

## The first live session, 2026-12-12

One Namespace Mac (`6x14`, macOS 26.3.1 arm64, Xcode 26.1.1, iOS runtimes 17.5 to 26.2 with 25 iPhone simulators), rented through `lease.py create --kind namespace-macos`, used for six minutes by the last run and destroyed right after
(`nsc list --all --label app=deep-qa -o json` printed `null`). The demo app is the Expo blank template of SDK 54 (MIT; `tests/live/android_targets.json`, `app_b_ios`); its backend ran in the sandbox of the agent's machine and was reached through the nested `-R`.
Recordings (rewritten to demo values): `tests/fixtures/ios/live/`, `namespace/live/`, `maestro/live/report-ios.xml`, `mobsf/live/ipa-run-note.json`.

| Item | Result |
|---|---|
| Maestro over bare ssh, no GUI session (spec section 14, TOOLS 8.5) | **Works.** The iOS driver starts, the flow ran (`launchApp` with `clearState`, `assertVisible`) and passed in 6.5 s of flow time (30 s for the whole `maestro_cmd.py test --where mac`). No autologin, no VNC session and no LaunchAgent were needed |
| `xcodebuild test` over ssh | not reached: the demo app has no test target |
| the gateway steps (`launchctl enable`/`bootstrap`, the key, `nc -z`), `sudo -n`, the inner hop | work as ruled; `prepare` took 26 s with the JDK and Maestro (iOS runtimes were present, so `xcodebuild -downloadPlatform iOS` was skipped and said so) |
| `simctl boot` and `bootstatus -b`, the nested `-R` | `device.py up` took 30 s; the Mac's loopback port answered the sandbox backend (HTTP 200) through the `-R` of the inner sshd, and the listener check (`netstat -an -p tcp`, loopback only) passed |
| `simctl install` and `io screenshot` with a path relative to the ssh command's folder | work |
| the build over `git archive | tar -x --no-same-owner`, `-sdk iphonesimulator` with no `-destination`, the scheme named like the workspace, `expo prebuild --no-install` then `pod install` | work: 118 to 127 s |
| a **Debug** build of an Expo or React Native app | shows a red "No script URL provided" screen (it asks a Metro server that a rented Mac does not have): `build-ios-simulator` now builds **Release** for them. A native project stays Debug |
| an Expo app of SDK 58 on Xcode 26.1.1 | **observed on 2026-12-12, not a rule:** it did not compile (`sending 'slot' risks causing data races` in expo-modules-core), while an SDK 54 app built and ran on the same Mac. Another Xcode or a later SDK patch may build it, so the iOS run used the SDK 54 demo app and no claim is made about either version |
| MobSF on the simulator build's `.ipa` | accepted: the static analysis ran offline in 47 s (exit 0, one result) |
| `simctl create` | stays unused: the Mac has 25 iPhones, and the closed list of subcommands has no `create` |
| the iOS driver left on the simulator after a run | not checked (the simulator is shut down by `down`, and the Mac goes with the lease) |
| `perl`'s `alarm` kills only its child | not checked |
| a Scaleway Mac mini | **pending**: no Apple silicon stock on 2026-12-12; tests ran on Namespace |

What `nsc` printed, for the parsers: `create --output_json_to` and `--cidfile` name the instance and `ingress_domain`; `list -o json` names an instance by `cluster_id`, prints `labels` as an object and `ingress_domain` (`<cluster>.<the vendor's cluster domain>`); `describe -o json` printed `null` for a
running ephemeral instance and for a destroyed one, and `Failed: <id>: does not exist.` for an id that never existed, so the **list** is what shows an instance and a destroy is confirmed by the list lacking it and `describe` finding nothing. `nsc create --ssh_key` takes the **path** of
the public key file, and the label key `deepqa-run` is accepted. `nsc create` returned in about 30 s.
