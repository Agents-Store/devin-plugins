# Building the APK (debug, and release for Expo and React Native)

(The iOS simulator build, `build_app.py build-ios-simulator`, runs on a Mac and is described in [ios-mac.md](ios-mac.md).)

`build_app.py` (`scripts/build_app.py`) turns the project into the APK that the device runs (a debug build, except for Expo and React Native: see the table). It does nothing else: it never installs the
APK on a device (the Maestro wrapper does that, and it reads the package again with the same `package_of`), and it never installs, downloads or
accepts anything for the toolchain.

```bash
RUN=<run id>
python3 skills/mobile-qa/scripts/build_app.py preflight --run "$RUN"
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN"
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN" --where lease:LEASE_ID
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN" --build-var EXPO_PUBLIC_API_URL=http://127.0.0.1:8080
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN" --cleartext-sandbox
python3 skills/mobile-qa/scripts/build_app.py build-android-debug --run "$RUN" --apk path/inside/the/project/app-debug.apk
```

`--app TARGET_ID` goes with every command when the scope has several Android app targets, with the same meaning as in `device.py`; when the run
already has a device (`device.json`), its app decides and a different `--app` is exit 2.

## What it writes

`runs/<run>/mobile/app.apk` and `runs/<run>/mobile/build.json`, and only when the package of the APK, read with `aapt2 dump badging`, is the scope's
app. Anything else exits 4 and writes nothing.

```json
{"schema": "deep-qa/build@1", "apk": "mobile/app.apk", "sha256": "...", "package": "com.example.shop", "framework": "expo",
 "where": "local", "dirty": false, "sdk": "pinned", "jdk": "pinned", "node": "user", "variant": "release", "manager": "npm", "warnings": []}
```

`where` is `local`, `lease:<id>` or `supplied` (`--apk`). `dirty` is true when `git status --porcelain` lists anything but `.deep-qa`: the build is of
`git archive HEAD`, so uncommitted changes are not in it. `sdk`, `jdk` and `node` (only when a Node step ran) are each `user` or `pinned`, never a path. `build_vars` (only when `--build-var` was used) lists the names of the public build variables, never their values. `test_patches` (only when `--cleartext-sandbox` was used) is `["cleartext-loopback"]`. `source` (`pushed-copy`) and `project_sha` appear only for a build inside a remote session's project copy (see "Where to build"), and then `dirty` is `null`. `manager` (Expo and React Native only) is the name of the package manager that installed the app's packages: `npm`, `pnpm` or `yarn`; for pnpm and yarn `manager_version` is the pinned version used and `manager_why` is `project-pin` (the project's own `packageManager` major is pinned and was used) or `fallback` (the newest pin that reads the lockfile and runs on the Node in use); `node_version` is the Node the build used, read where it runs (`node --version`: the Node on `PATH` locally, the lease's or the Mac's own there), left out when it could not be read; never a path. `variant` is `release` for Expo and React Native and `debug` for the others (an APK given with `--apk` has none). Flutter adds `flutter_version`. `warnings` holds
the preflight's warnings and the Gradle wrapper warning. No host, address, login or path of a lease is ever written.

## The copy, and what runs in it

The owner's tree is never built in. `git archive HEAD` is extracted into a new mode-0700 folder under `TMPDIR` (outside the project), `.deep-qa` is
removed from it before any step, and the folder is removed afterwards, on a failure too. `expo prebuild` deletes and recreates `android/` and
`ios/`: that happens in the copy only. git runs with `-c core.fsmonitor=false`.

| Framework (from `detect.py --write`) | Steps, in the copy |
|---|---|
| `expo` | the `install` step (below), `node_modules/.bin/expo prebuild --platform android --no-install` (the project's own `expo`, never `npx`; a workspace that hoists it to the lockfile's folder or a folder between is found there once the install ran; a place counts only when its path, with every link followed, stays inside the copy, on a lease and a Mac as on this machine; a lease or Mac with neither `realpath` nor `readlink -f`, such as macOS before 12.3, accepts no hoisted candidate and runs the project's own `node_modules/.bin/expo`), `./gradlew assembleRelease` in `android/` |
| `react-native` | the `install` step (below), `./gradlew assembleRelease` in `android/` |
| `flutter` | `flutter --suppress-analytics build apk --debug`, with the `flutter` on `PATH` (not pinned; its version is recorded) |
| native Android | `./gradlew assembleDebug` where the project's `gradlew` is |

### The install step: the project's own lockfile and package manager

The packages of an Expo or React Native app are installed from the lockfile that the commit holds, with the manager that wrote it. The plugin **never makes a lockfile at build time**: a lockfile made
here would build other versions than the ones the owner tested. The manager is found from the project's folder up to the project root (a workspace keeps one lockfile at its root), the nearest folder
that holds a lockfile deciding:

| Lockfile (in the commit) | Manager | The `install` step (name `install`, 20 minutes) |
|---|---|---|
| `pnpm-lock.yaml` | pinned pnpm (the project's major, else the newest) | `pnpm install --frozen-lockfile --ignore-scripts --store-dir <scratch>/pnpm-store` |
| `yarn.lock` whose first lines say `# yarn lockfile v1` | pinned yarn classic | `yarn install --frozen-lockfile --ignore-scripts --non-interactive --cache-folder <scratch>/yarn-cache` |
| `package-lock.json` or `npm-shrinkwrap.json` | npm (comes with Node) | `npm ci --ignore-scripts` |

**What `--ignore-scripts` covers, and what it does not.** The flag stops the lifecycle scripts of the *dependencies* (`postinstall` and the like). It does not stop project code that the package manager or the build loads by itself: a committed `.pnpmfile.cjs` (pnpm runs it at install), a `.yarnrc` with `yarn-path` (the yarn launcher runs that file), `app.config.js`, `babel.config.js`, `metro.config.js`, the Gradle wrapper and the project's own Gradle scripts all run during the install or the build. So the install step is **not inert**: a local build executes the repository's own build code (see "Local or on a lease").

The step runs in the folder that holds the lockfile; the `expo prebuild` and Gradle steps keep the project's folder. The store and the cache are in the scratch folder, which is removed afterwards, on a
failure too (on a lease and on a Mac, a folder `~/deepqa-build-<run>-pm` beside the copy, removed with it).

- **No lockfile** exits 4: "no lockfile in the commit that is built: commit one (the plugin never makes one: it would build other versions than yours)". Nothing is installed or made.
- **yarn Berry** (a `yarn.lock` with a `__metadata:` line) exits 4: "yarn Berry is not supported: build the APK yourself and pass --apk" (on the Mac: "...build the simulator app yourself"). Only yarn classic is pinned.
- **Two lockfiles in one folder** exit 4 unless the project's `packageManager` field of `package.json` names one of the two managers. The field is read, never run. A field that names another manager than
  the lockfile's is a `WARN` row naming both; the lockfile decides.
- **The managers are pinned tools** (`provision.py install --tool pnpm-10`, `--tool pnpm-11`, `--tool yarn`; one pnpm is pinned per supported major, because a frozen install with another major can stop on a lockfile settings mismatch; both read lockfile version `9.0`; there is no unversioned `pnpm` tool name). They are installed
  like every npm tool, `lease.py prepare` installs them on a lease and on a Mac, and their `node_modules/.bin` is put first on `PATH` for the build steps (not for `git` or `aapt2`). Nothing is fetched at build time: no `corepack`, no `npx`; pnpm
  is told not to download the version `packageManager` names (pnpm 11: `pnpm_config_pm_on_fail=ignore`; pnpm 10: `manage-package-manager-versions` and `package-manager-strict` off, as `npm_config_*` and `pnpm_config_*` variables) and yarn is told not to stop on it (`SKIP_YARN_COREPACK_CHECK=1`), for the install step only.
- **Which pnpm.** `packageManager` names `pnpm@<M>.…` and major M is pinned: that pin (`manager_why` `project-pin`); another minor or patch is a `WARN` row, not a stop. It names another major, another manager or nothing: the newest pinned major whose `reads` covers the lockfile's `lockfileVersion` and whose `node_min` (the minimum Node its version declares, in the lock entry) the Node in use meets (`fallback`), with a `WARN` row naming both versions when a field was there, or when the Node made the newest pin give way (pnpm 11 needs Node >= 22.13, pnpm 10 >= 18.12). A project's own pinned major that the Node is too old for is a `FAIL` row naming both versions, exit 4: it is not swapped for another. A Node that no pin that reads the lockfile runs on is the same `FAIL`. A Node whose version cannot be read is not held against any pin. No pinned major reads the lockfile: exit 4, the row names the lockfile's version and what each pin reads.
- **Preflight rows** (`package manager`): `FAIL` for a refusal above; `FAIL` when the chosen pin is not installed (the row names its own command, for example `provision.py install --tool pnpm-10`); `FAIL` when a pnpm lockfile is a
  `lockfileVersion` no pinned pnpm reads (the row names both versions); `WARN` when `packageManager` names a version other than the pin of its major, or a major that is not pinned (nothing is fetched to match it).
- pnpm's `node_modules/react-native` is a link into `node_modules/.pnpm`: the version catalogue is read through it, and a link that leaves the copy of the project is not read.

**Expo and React Native are built as `release`.** A Debug build of these two asks a Metro server for its JavaScript, and nothing serves one to an emulator on a rented machine: it shows the red "No script URL provided"
screen that an iOS Debug build showed on the Mac. The release variant embeds the bundle. It is signed with the project's debug keystore, because the default templates of both frameworks give `release` the debug
signing configuration (`signingConfig signingConfigs.debug`). **The limit:** a project whose `release` build type names a keystore of its own leaves `app-release-unsigned.apk`; the build stops with exit 4 and
says so, and the APK is then built by the user (signed, release or debug) and passed in with `--apk`. Flutter's debug build is self-contained and a native project has no Metro, so both stay debug.
**Proven live, for one case:** the live class `tests/live/test_live_expo_release.py` ran on one short lease at `15967a64` and passed all three tests: the Expo blank template (one SDK) was built with `assembleRelease` on the lease in 513 s,
the signed APK was installed and launched, and one Maestro flow that asserts the first screen passed on the first try, with no "No script URL provided" in logcat. Only that SDK and that template were tried:
a React Native project without Expo, Capacitor and other JavaScript frameworks are unproven (Flutter's debug build is self-contained and a native project has no Metro).

Every Gradle run gets `--no-daemon` and `-Pandroid.builder.sdkDownload=false` (Flutter's through `GRADLE_OPTS` and
`ORG_GRADLE_PROJECT_android.builder.sdkDownload=false`), so Gradle cannot fetch SDK packages. `sdkmanager` and `android` are never run; the
preflight only checks that `cmdline-tools/latest/bin/sdkmanager` exists. The APK is found by glob (`android/app/build/outputs/apk/release/*.apk` for Expo and React Native,
`build/app/outputs/flutter-apk/*debug.apk`, `<module>/build/outputs/apk/debug/*.apk`) and there must be exactly one.

Flutter's telemetry is switched off for the run only: every Flutter call gets `--suppress-analytics` (the version probe too) and every Flutter step gets
`FLUTTER_SUPPRESS_ANALYTICS=true`, locally and on a lease. The persistent `flutter --disable-analytics` is never used, because it writes the user's own settings.

The time limits are this plugin's: the install step (`npm ci`, `pnpm install` or `yarn install`) 20 minutes, the prebuild 10, Gradle or Flutter 60. A step past its limit is stopped with its own process
group and nothing else, and the command exits 124. The clock decides, not the exit code: a step that ran its whole limit timed out (on a lease, `timeout -k` may
end it with 137 after the limit, which is still a timeout); a step that dies by a signal before its limit (137 from an out-of-memory kill, or any other 128+n) is
exit 4, "killed (out of memory or stopped)", with the step's name. The preflight wants 10 GiB free on the filesystem of the build folder (TOOLS names no figure).

## The environment is an allow-list

A step sees `PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR`, `JAVA_HOME`, `ANDROID_HOME`, `ANDROID_SDK_ROOT` and `GRADLE_USER_HOME` (those that are set) and `CI=1`,
`EXPO_NO_TELEMETRY=1`, `DO_NOT_TRACK=1`, `GRADLE_OPTS=-Dorg.gradle.daemon=false` and the Gradle property above. Nothing else: no `SCW_*`, no
`DEEP_QA_*`, no token of the user's shell. A debug build that needs a secret (a signing key, a registry token) is therefore built by the user and
passed in with `--apk`. The one addition is the public build variables below, and only in the steps that bundle.

## Public build variables: `--build-var NAME=VALUE`

An Expo or React Native app reads its server address at build time from an `EXPO_PUBLIC_*` variable (`EXPO_PUBLIC_API_URL`), which the bundler writes into the JavaScript that ships. The sandbox's port changes
from one run to the next, so the build needs a way to be given the address without a commit to the app's repository. `--build-var` (repeatable; `build-android-debug` and `build-ios-simulator`) is that way, with limits
that keep it from becoming a second environment:

- **The name** is `EXPO_PUBLIC_` and 1 to 60 capitals, digits or underscores, and holds none of `SECRET`, `TOKEN`, `PASSWORD`, `PRIVATE` or `KEY`. Any other name is exit 2. The prefix is the one Expo inlines into the bundle that
  every user of the app receives, so a secret in such a variable is a leak by definition, and a variable of any other name (`NODE_OPTIONS`, `PATH`) would change how the build runs. The same name twice is exit 2.
- **The value** is 1 to 300 characters of letters, digits and `: / . _ ? = & % @ + , ; ~ -`, and is not shaped like a live credential (`secrets_scrub.production_shaped`, the test that `remote.py secrets` uses); anything else is exit 2.
  The value is never repeated in a message, a ledger note or `build.json`.
- **A URL value must be a backend of the scope.** A value that starts with `http://`, `https://`, `ws://` or `wss://` (any other `scheme://` is refused too) must have a scheme, host and port that the `backends` of the scope's
  app target list (`ws` counts as `http` and `wss` as `https`), the way `traffic_cmd.py` reads them; otherwise exit 4: "the variable points outside the scope's backends: the app would talk to a host this run may not
  touch". The reason is the one of the whole plugin: a build must not teach the app a host that this run is not allowed to touch. A URL with a login in it (`http://user@host`) is exit 2. A value holds **one** origin: a `://` anywhere after the scheme is exit 2 (`http://127.0.0.1:8080/a,http://other.test/`, `http://127.0.0.1:8080?u=http://other.test`), also in a value that does not start with a scheme (`x,http://other.test/`), because the app could split the value and talk to the second host. Only URLs are checked.
  Besides the one-origin rule above, **a value without a scheme that reads as a host is checked too.** A value that starts with `//` (`//host/path`), a `host:port`, a dotted name (`api.example.test`, `192.0.2.7`, also followed by a path or a query), `localhost` and a bare IPv6 address must name the host of a backend of the app target (and its port, when the value gives one), or it is exit 4 with the same message: a bare host can be baked into the bundle as easily as a URL. **Every host the value names is checked, not only the first:** the whole authority of a `//` value, and each piece of any other value split on `,`, `;`, `&` and `@` (`127.0.0.1:8080,evil.example.test` and `127.0.0.1:8080@evil.example.test` are exit 4 when `evil.example.test` is no backend). A `//` value with a login in its authority (`//user@host`) or a second `//` after it is exit 2, as a URL with a login is. A version (`1.2.3`), a time (`12:30`), a plain word (`staging`), a path (`/api/v1`), an email address (`jane@example.test`: a local part that is no IP address, one `@`) and `a%3A%2F%2Fb` are no host and pass unchecked. A dotted value that is really a file name (`logo.png`) reads as a host too: pass it without the dot, or not as a build variable. **A special scheme written without `//` is a URL:** `https:evil.example.test` and `https:/evil.example.test` (also `http`, `ws`, `wss`, `ftp`, in any case) are `https://evil.example.test/` to a WHATWG URL parser (`new URL`, `fetch`), and so is any other text after the scheme that does not start with `/`, `?` or `#` and is not digits only (`https:%65vil.example.test`, `https:-evil.example.test`), so the host is checked as a `https://` value is (exit 4 when it is no backend, exit 2 for a login). **Two limits of this check are kept on purpose:** an email-shaped value (`name@domain`) is not checked, so a support address works; a numeric or hex host (`3232235777`, `0x7f000001`) is not read as a host, so a build number works.
- **Where they go.** The variables join the environment of the bundling steps only: `expo prebuild` and Gradle on Android (a React Native app's JavaScript is bundled inside Gradle), `expo prebuild` and `xcodebuild` on the
  Mac, locally and on a lease. The `install` step, which runs the project's packages, never sees them, and the environment stays an allow-list: the given names are the only additions. On a lease and on a Mac each is one
  shell word (`shlex.quote`), so a value with `&` or `;` is passed whole. Flutter and a native project read no `EXPO_PUBLIC_*` variable: `--build-var` for one is exit 4.
- **`--apk`** skips the build, so `--apk` with `--build-var` is exit 2.
- **`build.json`** (and `ios-build.json`) gets `"build_vars": ["EXPO_PUBLIC_API_URL"]`: the sorted names. The values are not recorded. Without the option nothing changes.
- **What it does not cover.** The variables are read at build time: a native module that reads `EXPO_PUBLIC_*` only at run time is not reached. An app that builds its address from something else (a setting, a flow that types it) does not need the option.

## A test patch: `--cleartext-sandbox`

The sandbox speaks plain HTTP on a loopback address, and Android 9 (API 28) and later refuse cleartext HTTP unless the app's network security config allows it. An app whose own config does not is not built
for the sandbox, and the owner's repository is not where this tool edits. `--cleartext-sandbox` (`build-android-debug` only; there is none on iOS, see [ios-mac.md](ios-mac.md)) makes the exception in the
**scratch copy** that is built, with `manifest_patch.py`, after `expo prebuild` (or right after the copy for React Native, Flutter and native projects) and right before Gradle (or `flutter build apk`):

- it needs a loopback backend: the loopback hosts (`127.x.y.z`, `::1`, `localhost`) among the `backends` of the app target in the scope. None is exit 4 ("nothing to allow"), before anything is copied.
- it writes `res/xml/deepqa_network_security_config.xml` next to the manifest (`android/app/src/main` of an Expo, React Native or Flutter app, `src/main` of the module of a native one): one `domain-config` with
  `cleartextTrafficPermitted="true"` and one `domain` (`includeSubdomains="false"`) for each of those hosts. There is no `base-config`: every other host keeps the platform default for the app's target API level.
- it adds `android:networkSecurityConfig="@xml/deepqa_network_security_config"` to the application element, as a text edit right after `<application`: the prefix the manifest uses, its comments, its other
  namespaces and every other attribute stay as they were. On a lease the manifest is read, patched here and written back, by scripts that stay inside the copy and follow no link.
- it stops (exit 4, nothing written, no APK built) when the manifest already has an `android:networkSecurityConfig` (named; there is no merge: build that app yourself and pass it with `--apk`), when the config
  file exists, when there is no application element or more than one, when the manifest is missing, a link, over 1 MiB or not UTF-8, or when a `res` folder on the way is a link. On a lease the patch also refuses, and removes nothing of the repository's, when the temporary file `.AndroidManifest.xml.deepqa` or the config file exists already (a file or a link): both are created with `set -C` after a `test ! -e` and `test ! -L`, so a planted link is never written through.
- **the owner's tree is never touched**: it is only a `git archive HEAD` copy that is edited, and nothing is committed anywhere. `build.json` gets `"test_patches": ["cleartext-loopback"]` and a warning, so a
  finding about cleartext traffic in that APK is read as the patch's: the static candidates writer marks it (see [mobile-security.md](mobile-security.md)).
- an explicit `android:usesCleartextTraffic="false"` in the manifest is left as it is, and a network security config overrides it on API 24 and later. An app that targets an API level below 28 allows cleartext
  by default, and the patch changes nothing there that matters.

## Where to build: local, on a lease, or inside a remote session

| Setup | Build with | The APK ends up |
|---|---|---|
| The emulator is on this machine and the project is a git work tree | `build-android-debug` (local) | in this run's `mobile/`, built from `git archive HEAD` |
| The project is not trusted, or this machine has no Android tools | `build-android-debug --where lease:ID` (a prepared lease; the lease only builds) | fetched into this run's `mobile/` here |
| The sandbox and the emulator are on one rented Docker host (a remote session, [remote](../../deep-qa/references/remote.md)) | `remote.py exec --lease ID -- python3 {PLUGIN}/skills/mobile-qa/scripts/build_app.py --root . build-android-debug --run "$REMOTE_RUN"` | in the run folder **on that lease**, where `device.py up --backend local-kvm` runs; `pull` brings it back |

`--where lease:ID` run on your own machine does not reach a remote session: the APK comes back to the local run, and `device.py` of a `local-kvm` device runs on the lease. Inside a remote session the project is the copy that `remote.py push` made (`git archive HEAD`, no `.git`), and `build_app.py` builds that copy's files when `push`'s evidence stands beside it (`pushed.json`, outside the project; a marker inside the project counts for nothing, and a folder without the evidence is refused as before: `the project is not a git repository with a commit`). The scratch copy, the environment, the pinned tools, the step caps, `--build-var`, `--cleartext-sandbox`, the APK check and `mobile/app.apk` are the same; `.deep-qa/` is never copied; a link is copied only when it stays inside the copy, and a link that leaves it or a pipe, socket or device stops the build (exit 4). `build.json` and the ledger line then say `"source": "pushed-copy"` and `"project_sha"` (the commit that was pushed), and `dirty` is `null`.

## Local or on a lease

A local build runs the repository's own build code on this machine (the controller host), as the user, with the user's real home folder and the network open: the committed package-manager hook files
and config files named above, `gradlew` and the project's Gradle scripts, and `expo prebuild`, whatever `--ignore-scripts` says. That code can read the user's files (`~/.ssh`, `~/.claude`, the workspace `.env`) and send them out;
the environment of the steps is an allow-list, but the folders it can reach are not limited. Nothing in the plugin stops a local build of a repository you did not write, so the choice is yours: a
repository you do not trust is built on a lease: `--where lease:ID` ships `git archive HEAD` over ssh into `~/deepqa-build-<run>` on the prepared
lease, builds there with the pinned SDK, fetches the APK, compares its sha256 with the lease's own `sha256sum` (a mismatch is exit 5) and removes the
folder. The lease's host, address and login never reach the output, `build.json` or the ledger. `aapt2` is needed on this machine too, because the
fetched APK is read here.

A local build decides each tool on its own, and a lease build always uses the pinned tools:

- SDK: your `ANDROID_HOME` (else `ANDROID_SDK_ROOT`) when set, else the pinned SDK.
- JDK: your `JAVA_HOME` when set and its `release` file says `JAVA_VERSION` 17 (the file is read, java is not run), else the pinned JDK 17. A JDK of
  another version is not a failure and not used: the preflight row says why.
- Node and npm: yours on `PATH` when both are there, else the pinned Node (its folder is put on `PATH` only then).
- pnpm and yarn classic: always the pinned ones (`provision.py install --tool pnpm-10`, `--tool pnpm-11` or `--tool yarn`), and only when the app's lockfile is theirs.

## aapt2 and the preflight

`aapt2` comes with the build-tools of the SDK in use (yours, or the pinned `build-tools-36.0.0`). A build on a lease needs it on this machine too, because the
fetched APK is read here. Without it both `--apk` and the build exit 4, because an APK whose package cannot be read is never accepted; `doctor.py` has an
`aapt2` row that warns and names the same install:

```bash
python3 -B skills/deep-qa/scripts/provision.py install --tool android-sdk --packages platform-tools,build-tools-36.0.0
```

`preflight` prints one row per check (`ok`, `WARN` or `FAIL`) and exits 4 when any is a `FAIL`; `build-android-debug` runs it first. The rows: the
project (a git repository with a commit, a detected Android project), the SDK (`ANDROID_HOME` with `sdkmanager`), JDK 17, the platform for the
project's `compileSdk`, `aapt2`, licences, `node` or `flutter`, the package manager of an Expo or React Native app, free disk and the Gradle wrapper. `compileSdk` and the wrapper are read from the commit
that is built (`git show HEAD:<path>`), not from the working tree; `dirty` still says when the tree differs. Two rows only warn:

- licences: the pinned install writes no `licenses/` files on purpose, and this tool never accepts one. If Gradle refuses the build for a licence,
  accept it yourself.
- gradle wrapper: a `gradle-wrapper.properties` without `distributionSha256Sum` means Gradle downloads a distribution that nothing verifies. It is
  reported and never changed.

## Exit codes

| Exit | Case |
|---|---|
| 0 | built (or `--apk` accepted), or a preflight with no `FAIL` |
| 2 | usage: a bad option, a bad `--build-var` (name, value, a login in a URL, a second URL in a value, the same name twice), `--apk` with `--where`, `--build-var` or `--cleartext-sandbox`, an unknown lease, `--app` that disagrees with the device, an `--apk` that is not a plain file of the project (a folder, a link that leaves it, a file of `.deep-qa`, over 1 GiB) |
| 4 | a failed preflight, a `--build-var` URL that is no backend of the scope (or `--build-var` for a project that is not Expo or React Native), `--cleartext-sandbox` with no loopback backend or against a manifest it will not patch, an APK of another package, no or several APKs, a step killed before its limit, a missing `flutter`, `node`, `aapt2` or pinned package manager, no lockfile, yarn Berry, two lockfiles that `packageManager` does not settle, a failed build step |
| 5 | bad state, or the checksum of the fetched APK does not match |
| 124 | a step past its time limit |

## What the live run settled (2026-12-12) and what it left open

The Expo blank template of the pins (`expo@58.1.2`, `expo-template-blank@58.0.39`, a lockfile made with `npm install --package-lock-only --ignore-scripts`, one commit) was built on a prepared lease
with `--where lease:ID`.

- **`expo prebuild` is clean by default** in the pinned `@expo/cli`: `npm ci --ignore-scripts` and `expo prebuild --platform android --no-install` ran in the copy, `android/` was made there and the
  project had none afterwards (the live test asserts it).
- **The first pinned SDK could not build a current Expo app, and the second try stopped earlier than planned.** Gradle (AGP 9, Gradle 9.4.1) reached the configuration of `:app` and stopped: first
  `NDK not configured ... Preferred NDK version is '28.2.13676358'`. React Native 0.88's version catalog asks for `compileSdk 37` (the package `platforms;android-37.0`), `buildTools 37.0.0`,
  `ndkVersion 27.1.12297006` and CMake 3.22.1, and `sdkDownload=false` forbids Gradle to fetch them. With those four unpacked by hand on the lease, AGP still did not find the target (`Failed to find target
  with hash string 'android-37.0'`): that platform's `source.properties` says `AndroidVersion.ApiLevel=37.0`, which the repository loader that writes `package.xml` for the other packages cannot read.
  The lock now pins the four pieces as the entry **`android-build`** (sha256 read on the lease, sha1 of Google's repository, `Pkg.Revision`, the licence plan; never installed by `lease.py prepare`), the platform's
  `package.xml` is written by `provision.py` with `api-level 37.0` (checked with `avdmanager` on a scratch SDK), and `build_app.py` reads `compileSdk`, `buildTools` and `ndkVersion` from the project's version
  catalogue before Gradle: it names the missing pinned parts and the command (live: `fixtures/android/live/build-preflight.txt`), and **`--install-sdk-parts`** (the human's agreement to Google's SDK terms; the
  live test gives it, the owner having ruled so for rented machines) installs them on the lease first. A part that no lock entry pins stops the build with its name.
  **The acceptance build passed in the third session.** The second session's install of the parts had stopped with `provision.py` exit 5: the NDK zip holds 35 relative symbolic links (all inside its own folder) and
  two header files that differ in case alone (`xt_CONNMARK.h` and `xt_connmark.h`), and the extractor refused the links and compared names case-folded. The lock entry of the NDK now says `"links": "inside"` and
  `"exact_names": true`; the extractor makes such links with the check of a tar link (resolved by the file system when made, and every link resolved again once the last one is made), and compares names
  exactly for the packages the lock flags (the others keep the case-fold guarantee). Then, on a prepared lease: the preflight named the four parts (`fixtures/android/live/build-preflight.txt`),
  `--install-sdk-parts` installed them, and `npm ci`, `expo prebuild`, `./gradlew assembleDebug` built the Expo blank app in **390 seconds in all** (the lease has no `licenses/` folder: AGP did not ask for one). The result is
  `build.json` (recorded, `fixtures/android/live/build.json`): package `com.example.expoblank`, `mobile/app.apk`, sha256, `sdk`, `jdk` and `node` `pinned`. The APK was found by the glob `*.apk` in
  `android/app/build/outputs/apk/debug` (exactly one matched; that this is the folder Gradle writes for Expo 58 is inferred from that, the folder itself was not listed); **Gradle's own file name was not recorded** (the plugin copies the APK to `mobile/app.apk`, the build folder is
  removed). The build warned that `gradle-wrapper.properties` has no `distributionSha256Sum` (reported, never changed).
- Open: the output name of Gradle's APK and the names of Flutter's (the Expo build's own file name was not recorded), the dotted `ORG_GRADLE_PROJECT_android.builder.sdkDownload` through Expo's wrapper,
  Flutter's analytics switch, `git archive` on a repository with `export-ignore`, and AGP's default build-tools version (the project asked for its own: 37.0.0).
- The `aapt2` transcript is recorded now (`tests/fixtures/android/live/aapt2-badging.txt`, build-tools 36.0.0 on the demo APK) and `package_of` reads it.
