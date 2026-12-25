# Provisioning: the pinned tools

Every external engine of the web, API, security, mobile, MCP, CLI and Telegram surfaces is listed once in `skills/deep-qa/tools.lock.json`.
`scripts/provision.py` is the only script that installs, verifies or locates them. A version, digest or checksum
appears in the lock file and nowhere else.

## Commands

```bash
python3 "${CLAUDE_SKILL_DIR}/scripts/provision.py" status --surface security
python3 "${CLAUDE_SKILL_DIR}/scripts/provision.py" install --tool opengrep
python3 "${CLAUDE_SKILL_DIR}/scripts/provision.py" install --tool opengrep --yes
python3 "${CLAUDE_SKILL_DIR}/scripts/provision.py" which --tool web-node --bin playwright
```

- `install` without `--yes` prints the sources it would fetch and exits 3. Pass `--yes` only after the human agreed.
- `requires`: a pin may declare `requires: ["node"]` (the MCP Inspector, the conformance suite and `mcp-proxy` run on the pinned `node`). `status` then shows the tool as `blocked: node missing` (JSON: `"installed": false`, `"blocked": "node missing"`, and a `requires` list on every row of such a tool) instead of `installed`, and `install --tool inspector` installs the pinned `node` first, each by its own plan: without `--yes` it says so and exits 3, and a prerequisite that fails stops the install with its exit code. The `playwright-chromium` entry keeps its older `requires`, a plain string naming `web-node`.
- **Browser libraries on a Docker host (`playwright-chromium`).** The browser links against Ubuntu shared libraries (`libnss3`, `libgbm1`, the `libatk` family ...) that a fresh leased machine does not have, and their package names differ by series (24.04 renamed several with a `t64` suffix). The lock entry carries `apt`: one pinned list of package names per Ubuntu series (`noble`, `jammy`). Where `lease.py prepare --purpose docker-host` left its marker file (`/usr/local/lib/qa-docker-host`), `install --tool playwright-chromium --yes` first runs `sudo -n apt-get update` and `sudo -n apt-get install -y --no-install-recommends <the list of the machine's series>` (the same non-interactive apt call as `prepare`, a held package-lists lock is retried), and only then `playwright install chromium`; it does this also when the browser is already installed, since the machine may have been prepared later. Without `--yes` the plan names the series and the packages. A series the lock has no list for is refused with exit 2 before anything runs, and a failed apt is exit 4 with no browser installed. On any machine without the marker (this server, a Mac) nothing changes: no series check, no apt. The doctor's `browser_libs` row runs `ldd` on the installed browser and names what is still missing; `ldd` can run the dynamic loader of the binary it is asked about, so it runs only on the browser binaries this plugin pinned and installed, never on a path from a report or a target. Two environment variables move the files that decide whether a machine counts as a Docker host and of which series: `DEEP_QA_DOCKER_HOST_MARKER` (default `/usr/local/lib/qa-docker-host`) and `DEEP_QA_OS_RELEASE` (default `/etc/os-release`). They exist for tests; setting them on a real machine tells the plugin it is a Docker host of that series, so `sudo -n apt-get` runs there, and a refusal for an unknown series names the `ID` the file gave. The package lists are the Chromium lists of Playwright's own `nativeDeps` for each series; the fonts of its `install-deps` are not included.
- `which` exits 4 when the tool is not installed; its other exit codes are the plugin-wide ones (2 usage, 5 integrity).
- Installs land in `DEEP_QA_TOOLS_DIR` (default `$XDG_CACHE_HOME/deep-qa/tools`, else `~/.cache/deep-qa/tools`) as
  `<tools dir>/<name>/<version>`, never in the plugin or the project. Each holds `.installed.json`.
  The package managers' caches (npm, uv, the managed Pythons of uv, `XDG_CACHE_HOME`) are kept in `<tools dir>/.cache/` too, so
  removing the tools folder removes everything an install wrote and no cache of the user's own is touched.
- Telemetry is off: `DO_NOT_TRACK=1` in every tool's environment. An installer sees only an allow-list of the
  caller's environment (path, home, cache, proxy and certificate variables), never a credential.

## What each tool is for

| Tool | Source | Pin | Licence | Used for |
|---|---|---|---|---|
| `web-node` | npm lockfile | Playwright Test 1.65.2, axe-core Playwright 4.14.1, Playwright CLI 0.1.25 (pre-release) | Apache-2.0, MPL-2.0 | browser exploration, specs, accessibility checks |
| `playwright-chromium` | Playwright | the Chromium build of Playwright 1.65.2 | Apache-2.0 | the browser itself; needs `web-node` |
| `ast-grep` | npm lockfile | 0.51.3 | MIT | structural code search for the app model; runs in `debian-slim`, never on the host |
| `mitmproxy2swagger` | uv, hashed requirements | 0.15.0 on Python 3.12 | MIT | an OpenAPI draft from a HAR capture; installed with the rest by prepare for the android and ios surfaces |
| `schemathesis` | image digest | 4.34.4 | MIT | property-based API testing, class `active-scan` |
| `noir` | image digest | 1.5.0 | MIT | endpoint discovery from source |
| `osv-scanner` | image digest | 2.7.1 | Apache-2.0 | known-vulnerable dependencies |
| `syft` | image digest | 1.57.2 | Apache-2.0 | software bill of materials |
| `trivy` | image digest | 0.69.3 | Apache-2.0 | dependency, image and configuration scan |
| `zizmor` | image digest | 1.33.1 | MIT | GitHub Actions workflow audit |
| `betterleaks` | image digest | 1.10.1 | MIT | secrets in the working tree and history |
| `trufflehog` | image digest | 3.100.1 | AGPL-3.0 | secrets in a source tree |
| `hurl` | image digest | 8.1.0 | Apache-2.0 | scripted HTTP checks |
| `yq` | image digest | 4.54.3 | MIT | reading and writing YAML |
| `python-slim` | image digest | `python:3.12-slim` | PSF-2.0 | runs the loopback forwarder |
| `debian-slim` | image digest | `debian:trixie-slim` | mixed, DFSG-free | runs release binaries and ast-grep |
| `squid` | image digest | image tag `ubuntu/squid:7.2-26.04` (the binary inside reports Squid 7.7) | GPL-2.0-or-later | the per-run egress allow-list proxy |
| `opengrep` | release binary, sha256 | 2.1.0 | LGPL-2.1 | static rules |
| `cats` | release archive, sha256 | 15.6.0 | Apache-2.0 | API fuzzing, class `active-scan`; its binary needs a CPU with AVX2, BMI1, BMI2 and FMA; `doctor.py` reads the flags (the cpu_features row). On a machine without them it dies at start; use Schemathesis there |
| `android-sdk` | six Google zips, sha256 and sha1 | api35: cmdline-tools 24.0, platform-tools 37.0.3, emulator 37.3.10, platform 35 r02, build-tools 36.0.0, image android-35 `google_apis` x86_64 r09 | Android SDK License Agreement | the Android SDK folder (`ANDROID_HOME`); Linux x86_64 only |
| `android-image-34` | one Google zip, sha256 and sha1 | image android-34 `google_apis` x86_64 r14 | Android SDK License Agreement | the fallback image; unpacked into the folder of `android-sdk`, which must be installed first |
| `android-build` | four Google zips, sha256 and sha1 | platform 37.0, build-tools 37.0.0, NDK 27.1.12297006, CMake 3.22.1 | Android SDK License Agreement | the parts of a current Expo or React Native build; installed on demand by `build_app.py --install-sdk-parts`, never by `lease.py prepare`; the platform, the build-tools, the NDK and CMake get a `package.xml` written by the plugin (the platform's `source.properties` says `ApiLevel=37.0`, which the repository loader cannot read); the NDK's lock entry says `"links": "inside"` (its zip holds 35 relative links, made with the check of a tar link) and its names are compared exactly (two headers differ in case alone) |
| `temurin-jdk` | release archive per platform, sha256 | 17.0.21.1_2 | GPL-2.0 with Classpath Exception | `JAVA_HOME` for Maestro, jadx and Gradle |
| `node` | release archive per platform, sha256 | 24.24.0 (LTS) | MIT | Node for the Expo build of a demo app |
| `maestro` | release zip, sha256 | 2.13.0 | Apache-2.0 | mobile UI flows, class `mutate` |
| `jadx` | release zip, sha256 | 1.5.7 | Apache-2.0 | decompiling an APK |
| `mobsfscan` | uv or venv, hashed requirements | 1.2.0 on Python 3.12 | LGPL-3.0 | mobile source scan (runs Semgrep, which must be first on `PATH`) |
| `mobsf` | image digest | 4.7.1 | GPL-3.0 | mobile static analysis, offline; 6 GB and 2 CPUs |
| `mitmproxy` | uv or venv, hashed requirements | 12.3.1 on Python 3.12 | MIT | capturing an app's traffic, class `observe` |
| `pnpm-10` | npm lockfile, `--ignore-scripts` | 10.34.10 (the newest 10.x: plain JavaScript, no dependencies, no install script) | MIT | the package manager of an app that commits a `pnpm-lock.yaml` and names pnpm 10 in `packageManager`; `build_app.py` runs `pnpm install --frozen-lockfile --ignore-scripts` with it and never makes a lockfile. The lock entry's `reads` names the `lockfileVersion` values this version reads (`9.0`), and `node_min` the minimum Node its version declares (`18.12` for 10, `22.13` for 11, as in the registry's `engines.node`); another lockfile version is refused before any install, and `build_app.py` does not choose a pin the Node in use is too old for. One pnpm is pinned per supported major, because a frozen install with another major can stop on a lockfile settings mismatch. Installed on a build lease and a Mac with the other `android` and `ios` tools |
| `pnpm-11` | npm lockfile, `--ignore-scripts` | 11.29.1 (the 11 line: plain JavaScript; the newest line is a native build whose npm package links its binary in an install script) | MIT | the same for a project that names pnpm 11, and the fallback (the newest pin whose `reads` covers the lockfile) for a project that names another major or none. There is no unversioned `pnpm` tool name: `provision.py install --tool pnpm-11` |
| `yarn` | npm lockfile, `--ignore-scripts` | 1.22.22 (yarn classic) | BSD-2-Clause | the package manager of an app that commits a `yarn.lock` of version 1 (`# yarn lockfile v1`); yarn Berry (a `__metadata:` header) is refused. Same install rules and surfaces as `pnpm-10` and `pnpm-11` |
| `inspector` | npm lockfile, `--ignore-scripts` | 2.19.0 (never the `latest` tag) | Apache-2.0, MIT | the MCP Inspector in `--cli` mode; runs in `debian-slim` under the pinned `node`; class `observe` for the list methods, `mutate` for a call |
| `conformance` | npm lockfile, `--ignore-scripts` | 0.2.0-alpha.12 (an alpha; the `latest` tag is an older line) | Apache-2.0, MIT | the MCP conformance suite, class `active-scan`; same container as the Inspector |
| `mcp-proxy` | npm lockfile, `--ignore-scripts` | 6.11.8 | MIT | the stdio-to-HTTP bridge on the loopback address, class `mutate` |
| `tma-node` | npm lockfile, `--ignore-scripts` | `@tma.js/sdk` 3.3.0, `@tma.js/init-data-node` 2.0.8 | MIT | `mockTelegramEnv` and initData signing for the Mini App layer; libraries with no bin |
| `tui-test` | release archive, sha256 | 0.1.1 (the static musl build; one executable named `tui-test`) | MIT | a terminal program in a pseudo-terminal: screen, clipboard and title; class `observe`, never a tape |
| `bats` | git, one commit | v1.14.0 at `eb7f42f8d608ac693d7a4b67474f6714ea68cfc5` | MIT | the Bash test runner for the CLI regression tests; class `mutate` |
| `bats-support` | git, one commit | v0.3.0 at `24a72e14349690bcbf7c151b9d2d1cdd32d36eb1` | 0BSD | the helper library of `bats-assert` |
| `bats-assert` | git, one commit | v2.2.4 at `f1e9280eaae8f86cbe278a687e6ba755bc802c1a` | CC0-1.0 | the assertions of the generated bats tests |
| `telethon` | pip `--target`, hashed wheels, plus one unpacked source archive | 1.46.0 for the container's Python 3.12 | MIT | the MTProto user-account client of the Telegram test layer; a folder a container mounts read-only |
| `hypothesis` | pip `--target`, hashed wheels | 6.173.2 for the container's Python 3.12 | MPL-2.0 | property-based argument generation for the CLI fuzz layer; only in a container |

AGPL, GPL and LGPL tools (TruffleHog, Opengrep and Squid) run only as downloaded processes or images; Squid only as an image. Nothing of theirs is
committed to the plugin, and the committed asset folders hold lockfiles and requirements files only. MobSF (GPL-3.0) is
an image only; mobsfscan (LGPL-3.0) is a hash-pinned package of a virtual environment that is never committed.

## How each source is installed and checked

- npm: the asset folder is copied to the install folder and `npm ci --no-audit --no-fund --ignore-scripts` runs
  there. A lock entry with `npm_scripts: true` would drop `--ignore-scripts`; none does. Afterwards each package's
  installed `package.json` version must equal the pin, or the install is discarded and exits 5.
- Playwright browser: `playwright install chromium` with `PLAYWRIGHT_BROWSERS_PATH` set to the entry's own install
  folder. The pinned Playwright decides which Chromium build that is.
- Python: `uv venv --no-config --python 3.12`, then `uv pip install --no-config --require-hashes --no-deps --only-binary :all: -r
  <requirements>`; the installed version is read back. The installer asks `uv --version` first: **uv 0.2.30 or newer** (the first release
  with `--no-config`; an older one rejects it) takes this path. With an older uv, or none, when the interpreter that runs `provision.py` is the entry's `python` (major.minor),
  `python3 -m venv` and `pip install --require-hashes --no-deps -r <requirements>` do the same (a leased machine has no uv); with
  another interpreter the install says so, names the minimum uv, and exits 4. Both paths install wheels only (`--only-binary :all:`, so no source build runs and
  no unpinned build requirement is fetched) and read no configuration of the user (`uv --no-config`, `pip --isolated`). The requirement
  sets of the mobile tools come from `uv pip compile --python-version 3.12 --generate-hashes --universal --no-header`; on 2026-12-11
  all three sets (`mobsfscan`, `mitmproxy`, `mitmproxy2swagger`) installed with exactly these flags with uv, and the two mobile sets with pip too, into a scratch
  environment on Linux x86_64, so every pinned package has a wheel there.
- Git (`"source": "git"`; `bats`, `bats-support`, `bats-assert`): `git init --template=` into the install folder, `git fetch --depth 1 <repo> <commit>` of the 40-hex
  commit the entry names (a tag or a branch moves; the lock refuses anything but a commit), `git checkout --detach FETCH_HEAD`, then `git rev-parse HEAD` must equal the commit (exit 5 and the folder removed
  otherwise). No script of the repository runs: the commands are git's own, with an empty hooks path and template, `core.symlinks=false` (a link in the tree is written as a small file; a tree that still holds a link
  is refused), `protocol.allow=never` with only `https` allowed, `transfer.fsckObjects`, no tags and no submodules, and an environment without the user's git configuration, credentials or prompts. The `.git` folder is
  removed afterwards, so the install is plain files and the commit is in the marker. An optional `subdir` names the folder of the repository that `bins` and the mount use.
- Python site (`"layout": "site"`; `telethon`, `hypothesis`): wheels unpacked for the **container's** Python, not this machine's: `python -I -m pip install --isolated --target <install>/site --require-hashes --no-deps
  --only-binary :all: --no-compile --python-version 3.12 --implementation cp --abi cp312 --abi abi3 --abi none --platform manylinux2014_<arch> --platform manylinux_2_28_<arch> -r <requirements>`, where `<arch>` is
  `x86_64` or `aarch64` (a Mac installs the same files; a container is Linux). The provisioner reads the requirements file first and refuses (exit 5) anything but `name==version` followed by `--hash=sha256:` values: no range,
  no marker, no address, no option, no requirement without a hash. The site is mounted read-only and used with `PYTHONPATH`. The console scripts pip writes (they name this machine's interpreter) are removed. Hypothesis has
  compiled wheels only, so the hash list holds the cp312 and the cp311 abi3 wheel of each architecture. `unpack` names a pure-Python package that PyPI publishes as a source archive only (Telethon imports `pyaes`
  unconditionally and `pyaes` has no wheel): the archive is downloaded over https from PyPI's own source address (`pypi.org/packages/source/...`, which redirects to the file host), its sha256 is compared with the pin, and only the `.py` files of its package folder and its licence text are copied; a file of any
  other kind refuses the install, and nothing is built or run (`setup.py` is never read).
- Image: `docker pull <image>@<index digest>`, then `docker image inspect` must list that digest in `RepoDigests`
  (exit 5 otherwise). `docker run` always uses `--pull never`, so a missing image fails instead of fetching.
- Release binary: HTTPS only, at most 300 MiB (an entry may raise `max_download_bytes` to 2 GiB and `max_extract_bytes`
  to 8 GiB; Maestro's zip is 350 MB), sha256 compared with the pin. On a mismatch the download and its
  folder are deleted and the install exits 5. A tar.gz goes through `safe_extract`, a zip through `safe_extract_zip`; both refuse
  absolute names, `..`, devices, FIFOs, repeated members and archives over the caps (the zip also counts the bytes it writes). A zip
  keeps the exec bit its archive gives a file only under a folder named in `exec_dirs` (default `bin`), and never accepts a link.
  A tar.gz accepts relative symbolic links only when the entry says `"links": "inside"` (the JDK and Node archives hold some): they
  are made after every file, and one that points outside the folder, resolved on the disk, refuses the archive. A zip without a
  folder of its own unpacks into the folder the asset's `into` names. `darwin-arm64` assets exist only for tools that serve `ios`.
- A rented machine is provisioned by `lease.py prepare --surface android|ios` ([leases](leases.md)), which runs `provision.py install --tool NAME --yes` there for each tool of the surface that is not a container: on a Linux machine the
  pinned JDK, the Android SDK and mitmproxy (the human's `--yes` to `lease.py create` was the consent to the SDK terms, and `prepare` refuses a plan whose licence hash differs from the lock's), on a Mac the `darwin-arm64` JDK and Maestro.
- Android SDK (`android-sdk`, `android-image-34`): the plan, without `--yes`, lists the licence ids, `licence_sha256`, the
  address of the terms (`https://developer.android.com/studio/terms`), where the hashed licence text is (the licence element of Google's repository XML) and one `package:` line each (path, revision, sha256, sha1) and exits 3; `lease.py create` prints it beside
  the price. With `--yes` the installer first fetches Google's repository XML and compares the sha256 of the licence text with
  `licence_sha256` (exit 5, nothing unpacked, when it differs); then, for each package, downloads the zip, compares the sha256
  the lock computed and Google's sha1, unpacks it into a new empty folder, compares `Pkg.Revision` of its `source.properties`
  with the lock, and moves it into the SDK layout (the sdkmanager path with `;` as a folder separator: `cmdline-tools/latest`,
  `platform-tools`, `emulator`, `platforms/android-35`, `build-tools/36.0.0`, `system-images/android-35/google_apis/x86_64`).
  A failure removes what this run put in place.
  `install --tool android-sdk --packages platform-tools --yes` installs a subset of the entry's packages (names as in the lock: `cmdline-tools`,
  `platform-tools`, `emulator`, ...), with the same plan lines for those packages, the same licence check and both checksums. The agent machine of `remote-kvm` needs the
  platform-tools alone. `status` still calls the whole entry missing until every package is there; the doctor row `adb` accepts the subset. `--packages` is for
  an `android-sdk` entry only and an unknown name is exit 2.
- `provision.mobile_env(lock, environ)` gives a mobile tool `ANDROID_HOME`, `JAVA_HOME`, `ANDROID_USER_HOME` and `ANDROID_AVD_HOME`
  inside the tools folder, and every telemetry switch (`DO_NOT_TRACK`, `MAESTRO_CLI_NO_ANALYTICS=1`, `MAESTRO_DISABLE_UPDATE_CHECK`,
  `MAESTRO_CLI_ANALYSIS_NOTIFICATION_DISABLED`, `EXPO_NO_TELEMETRY`, `SEMGREP_SEND_METRICS=off`). Maestro turns analytics off for any value of
  `MAESTRO_CLI_NO_ANALYTICS`, even `0` or `false`, so only `1` is ever written. The user's
  own `ANDROID_HOME` and `JAVA_HOME` pass the install allow-list but `mobile_env` ignores them; `provision.user_toolchain` returns them
  for `build_app` on a `local` target alone, and the doctor row `mobile_toolchain` warns that their versions are not pinned.

Every install of the kinds above that a container may read (npm, Python, git and release; not an image, a browser or the Android SDK) ends with a mode pass: each folder under the install folder, the install folder itself
included, is made `o+rx`, each file `o+r` (and `o+x` when its owner can execute it), so that a container running as the fixed non-root user (65534) when the caller is root can read what it mounts, whatever the caller's umask. Each such
install writes `.installed.json` (name, version and the pin's own proof) in the install folder, which `check_tool_mount` reads with `O_NOFOLLOW` before a Node tool is mounted.

Every installer first calls `_claim`: it makes the tools folder and `<name>` when they are missing, then requires `<name>` (opened with `O_NOFOLLOW`) and `<version>` to be real folders; a link at either is exit 5 before anything is created or written. Every removal of an install folder (a failed install, the wipe of a reinstall, the Android package cleanup) goes through `_remove_below`: the tools folder at its real path, each part opened from the descriptor above with `O_NOFOLLOW`, `shutil.rmtree(<version>, dir_fd=...)` at the end, so a link in the path is refused (exit 5) and a link swapped in during the removal is never followed. An error of the removal is exit 4 naming the folder, except where an error is already on its way: inside a failure path (a checksum or version mismatch, a failed download, an interrupt) the removal error is a warning and the original exit code (5 for integrity) or exception stands, and a cleanup after a complete install (the Android working folder) is a warning with exit 0.

## How a container runs

`docker_argv` is the one place that builds a `docker run` command: `--rm --pull never`, a network from the short
list below, `--read-only --cap-drop ALL --security-opt no-new-privileges`, `--pids-limit 512`, `--cpus 4`,
`--memory 4g --memory-swap 4g` (swap equal to memory, so swap cannot stretch the cap), a `noexec` tmpfs at `/tmp`,
the caller's own `--user`, and `-e DO_NOT_TRACK=1`. The owner's limits are 4 cores and 8 GB: `memory` and `cpus` come
from the call, else from the tool's lock entry, else from those defaults, and a value above the limit is refused.
Optional lock keys per tool: `memory`, `cpus`, `user`, `tmpfs` (container paths, each `rw,noexec,nosuid,size=512m`)
and `home` (a container path that becomes a tmpfs and `HOME`; a caller must not add a second `HOME`, which would win over it). A tool that
runs in another tool's image (mobsfscan in `python-slim`, jadx in `debian-slim`) names its own lock entry as the `profile` of the call: the image is
one's, the limits and the home are the other's. Every tmpfs but the fixed `/tmp` is owned by the container's user
(`uid=` and `gid=` of a numeric `--user`; a user given by name gets `mode=1777`): on Docker 29 a tmpfs over an image folder
otherwise keeps that folder's root owner and mode, and a user that is not root could not write it. Environment variables go by name only (`-e NAME`), so
a value never appears in a command line; `DO_NOT_TRACK` and `HOME` cannot be passed. A mount source is normalised
and may not be the root folder, a Docker socket, or the kernel's and the engine's own folders (the proc, sys, dev,
run, var/run and boot folders at the root) or anything under them. Every container carries the run label (`label=<run label>=<run id>`); a container no run owns, a database
update, carries the value `unscoped`. `sandbox.py down` removes only what the run created: the run's own Compose project and the tool objects (containers, networks) that carry the run label. A foreign Compose project that borrowed the label (a harness's fake staging, say) is not removed by it, and a network that project holds stays until its owner removes it. The network is one of:

- `none`, the default and the only choice of every static scanner;
- `bridge`, only for the `update-db` runs of `trivy` and `osv-scanner` (`provision.BRIDGE_OK`); no scanner and not Hurl, which reaches a
  remote target through the egress proxy (see `environment.md`);
- `container:qa-<run id>-fwd`, to share the loopback forwarder of a run's sandbox, only for `schemathesis`,
  `debian-slim` (the CATS runtime) and `hurl`;
- `qa-<run id>_qa_scan`, the internal network of that run's Compose project, only for the forwarder container
  (`python-slim`, named `qa-<run id>-fwd`). It is created with `internal: true` and the gateway modes `isolated`
  (an engine option that older engines lack; `sandbox.py up` probes it), so the host holds no address on it.

- `qa-<run id>_egress_in`, the internal network of the egress proxy, only for the tools that may share the forwarder's
  namespace (`schemathesis`, `debian-slim`, `hurl`): a scanner that reaches a staging host through the proxy;
- `qa-<run id>_egress_out`, the proxy's outbound network, only for `squid`, only under the name `qa-<run id>-egress`;
- `qa-<run id>_mobsf`, MobSF's own internal, gateway-isolated network, only for `mobsf`, only under the name `qa-<run id>-mobsf`. Nothing else joins it but the
  publisher of purpose `mobsf` (`qa-<run id>-pub-mobsf`), which `publish.start` joins after checking that the network is this run's, internal and
  gateway-isolated.

A container name is only ever `qa-<run id>-fwd`, `qa-<run id>-pub[-<purpose>]` for a publisher, `qa-<run id>-egress` for `squid` or `qa-<run id>-mobsf` for
`mobsf`. Anything else raises `ValueError`.
Squid is GPL-2.0-or-later and runs only as the downloaded image; nothing of it is committed. Its lock entry carries `user`
(`584792:584792`, the image's own unprivileged user: Squid refuses to run as root, and a session may be root) and caps of 1 GB
and 2 cores. It has no `tmpfs` key: the image keeps its service manager's layers in a folder under its `var/lib`, which a memory folder
there would hide, so the proxy starts from the Squid binary directly (`--entrypoint`); with its pid file and core folder in
`/tmp` and its log on the container's output it needs no other writable folder.

## Rulings recorded with the pins

- Trivy stays on 0.69.3. The March 2026 supply-chain advisory (GHSA-69fq-xp46-6x23, CVE-2026-33634) names these as
  compromised: the Trivy 0.69.4 release on every channel (GHCR, Docker Hub, ECR Public, deb, rpm), 19 March 2026,
  about three hours; the Docker Hub images 0.69.5 and 0.69.6, 22 to 23 March 2026; `trivy-action` 0.0.1 to 0.34.2
  and `setup-trivy` 0.2.0 to 0.2.6. Aqua lists 0.69.3 and earlier as not affected, and says an image referenced by
  digest was not touched. 0.69.3 is the last clean release and the owner chose it; it is pinned by index digest, and
  no 0.69.4, 0.69.5 or 0.69.6 may ever be written into the lock. The digest was read from GHCR, Docker Hub and ECR
  Public in December 2026 and the three agree. The advisory publishes no digest to compare with.
- Betterleaks stays on 1.x. The 2.0 line exists only as release candidates; 1.10.1 is the newest stable release.
- A mutable tag is never used. Every image is `name@sha256:<index digest>`; the `tag` field is a label for people.
  The digest is the multi-platform index digest from `docker buildx imagetools inspect <image>:<tag>`, read without
  pulling, and each listed index offers linux/amd64 and linux/arm64.
- `yq` was "the latest stable 4.x at build time": 4.54.3, whose tag `4` and tag `4.54.3` resolve to the same digest.
- `python-slim` and `debian-slim` are labelled by tag but pinned by digest like the rest; they move only by refresh.
- Opengrep and CATS publish no checksum file. Each of the four Linux assets was downloaded once, hashed, and recorded
  (`sha256_source: "recorded"`); the hashes equal the digests GitHub shows for the release assets.
- ast-grep's package has a `postinstall` script, so `npm_scripts` stays `false`. Its executable is the binary inside
  the platform package (`@ast-grep/cli-linux-x64-gnu`, `@ast-grep/cli-linux-arm64-gnu`); the lock's `bins` names the
  path per platform. It runs inside `debian-slim` with no network and is never run on the host.
- `@playwright/cli` 0.1.25 is a pre-release line (`prerelease: true` on `web-node`); it depends on a Playwright
  1.66 alpha that npm installs beside the pinned 1.65.2 runner. The lockfile fixes both.
- The install layout is `<tools dir>/<name>/<version>`, so two versions never share a folder.
- `web-node` records its `packages` map in the lock so the version check needs no extra file.

## The Android command-line tools: never run from this pin

Found on 2026-12-10 by a real run of the pinned `cmdline-tools` 24.0 with the pinned JDK, in a scratch home folder
(`tests/fixtures/android/sdkmanager-*-output.txt` hold what it printed):

- `bin/sdkmanager` is no longer the Java tool. It is a shell shim (its own text: "The SDK Manager CLI tool (sdkmanager) is
  deprecated. Android CLI will be used instead") that runs `bin/android --sdk=<root> sdk ...`. `--licenses` prints "The --licenses
  option is no longer needed" and exits 0: it asks nothing, writes no `licenses/` folder, and there is no prompt to answer.
- Any other call (here `--list_installed`) makes `bin/android` print "Downloading Android CLI...", write a 67 MB binary to
  `~/.android/bin/` (not pinned, not checksummed by the lock; whether it came over the network or out of the 5 MB stub was not
  traced), unpack a bundled JRE under `~/.android/cli/`, print the SDK terms and the notice
  "Google collects usage data for the Android CLI ... Disable Android CLI metrics collection by using the --no-metrics flag", and
  spool a metrics record under `~/.android/cli/analytics/`. The shim text offers no switch that disables the metrics or the
  download; its one environment variable, `ANDROID_CLI_BIN` (lines 93 to 96 and 184 to 186 of the script), only names another
  binary to run instead of `bin/android`.
- `bin/avdmanager` and `bin/apkanalyzer` are the classic start scripts: they `exec` the JVM on `com.android.sdklib.tool.AvdManagerCli`
  and `com.android.tools.apk.analyzer.ApkAnalyzerCli` (lines 165 and 180) and do not go through the shim.
- `sdkmanager --list_installed` does list packages that were unzipped by hand (a `source.properties` is enough): the
  hand-unzip install is recognised.

Found by the live run on 2026-12-12: `avdmanager` (which is not a shim) writes the `package.xml` of every unpacked package from its `source.properties` the first time it loads the repository, except the
**emulator's**: it then refuses the system image whose `Pkg.Dependencies` names the emulator (`"emulator" package must be installed!`). The lock marks the emulator `package_xml: true` and `provision.py install` writes
that one file (the one `sdkmanager` would write: path, revision, display name, the entry's licence id); it writes none for another package, because a generic file for the system image hides its details
(`contains no system images`). A platform whose `source.properties` says `AndroidVersion.ApiLevel=37.0` is not read by that loader either (see [building.md](../../mobile-qa/references/building.md)).

So the plugin never runs `sdkmanager`, `android` or any script of `cmdline-tools/latest/bin` that is a shim, and writes no
`licenses/` file; consent is the human's `--yes` on the plan, recorded in the install's `.installed.json` with the sha256 of the
licence text. A build that needs a part the lock does not pin fails on the missing licence file instead of downloading it. If
that proves too strict, the fallback is hash files for the listed licence ids only, with `android.builder.sdkDownload=false` in
Gradle; it is not built.

## Refreshing a pin

1. Look up the new release: npm or PyPI metadata, the project's release page.
2. For an image: `docker buildx imagetools inspect <image>:<tag>`; copy the index digest. Never `pull` to find it.
3. For a release binary: download it once into an empty folder, hash it, compare with the digest GitHub shows.
4. For npm: change the exact version in the asset `package.json` and run
   `npm install --package-lock-only --save-exact --ignore-scripts` there; commit both files, no `node_modules`. Read the
   package's `bin` map from the downloaded tarball (the lock's `bins` carry the real names) and never pin an npm `latest` tag (the Inspector's is v2 and its `v1-latest` is the old line; the conformance suite's is an older line).
5. For Python: edit the pin in a scratch `requirements.in` and run
   `uv pip compile --python-version 3.12 --generate-hashes --universal --no-header`; commit the output. A `site` entry is not a virtual environment: list the
   wheels PyPI serves for the container's Python and both Linux architectures (download each, hash the bytes, read its `Requires-Dist`), check that every dependency is in the file (or in `unpack`),
   and test the install into a scratch folder with the command above.
6. For a git pin: `git ls-remote <repo> refs/tags/<tag> 'refs/tags/<tag>^{}'` and copy the **peeled** commit (the second line of an annotated tag), never the tag object.
7. Edit `tools.lock.json`, and the table above; run the plugin tests. Never add a Trivy version the advisory names.
