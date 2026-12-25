"""An APK of the app under test (debug, and release for Expo and React Native), built after a preflight: `build_app.py preflight` and `build_app.py build-android-debug`; and a simulator build of its iOS app on a Mac:
`build_app.py build-ios-simulator`.

The build never touches the owner's tree. `git archive HEAD` is extracted into a fresh mode-0700 folder outside the project (`.deep-qa` is
removed from it before any build step; in a remote session's project copy, which has no git and which `remote.py push` vouches for with a file beside it, `copy_pushed` copies the copy's files instead), the target's own steps run there, and the folder is removed afterwards, on a failure too. The steps
are the target's own scripts with the network open: a local build runs the repository's own build code (`gradlew`, `expo prebuild`, `app.config.js`, a committed `.pnpmfile.cjs` or yarn `yarn-path`; `--ignore-scripts` stops only the dependencies' lifecycle scripts) on this machine as the user, with the user's real home and files, so a repository
you do not trust is built on a lease (`--where lease:ID`), a rented machine that is deleted afterwards. The environment of every step is an
allow-list (`build_env`); the plugin's own secrets never reach it.

- The packages of an `expo` or `react-native` app are installed by the app's own committed lockfile, never by a lockfile made here (`detect_manager`): `pnpm-lock.yaml` runs the pinned `pnpm install --frozen-lockfile --ignore-scripts` (one pnpm pin per major, `select_pin`: the project's own `packageManager` major when it is pinned, else the newest pin that reads the lockfile and whose `node_min` the Node in use meets, the Node read where the build runs; `build.json` records the version, `project-pin` or `fallback`, and `node_version`),
  a `yarn.lock` of yarn classic the pinned `yarn install --frozen-lockfile --ignore-scripts --non-interactive`, `package-lock.json` or `npm-shrinkwrap.json` `npm ci --ignore-scripts`. The step is named `install`, runs in the folder of the lockfile
  (the project's, else the nearest above it) and keeps its store or cache in the scratch folder. A project with no lockfile, with two that its `packageManager` field does not settle, or with a yarn Berry one is refused (exit 4).
- `expo`: the install above, the project's own `node_modules/.bin/expo prebuild --platform android --no-install` (never `npx`; a workspace that hoists it to the lockfile's folder, or one between, is found there once the install ran), then
  `./gradlew assembleRelease` in `android/` (Expo and React Native are built as `release`, signed with the project's debug keystore: a Debug build asks Metro for its JavaScript, which nothing serves to the emulator). `react-native`: the install, then the same Gradle task. `flutter`: `flutter build apk --debug` with the
  `flutter` on PATH (`--suppress-analytics` and `FLUTTER_SUPPRESS_ANALYTICS=true`, for this run only). A native project: Gradle where its wrapper is.
- Each tool of a local build is decided on its own: the user's `ANDROID_HOME` (else `ANDROID_SDK_ROOT`) when set, else the pinned SDK; the user's `JAVA_HOME` only when
  its `release` file says 17 (read, never run), else the pinned JDK; the user's node and npm on `PATH`, else the pinned Node. A lease build uses the pinned tools.
  `build.json` records `sdk`, `jdk` and `node` as `user` or `pinned`. The preflight reads `compileSdk` and the Gradle wrapper from `HEAD`, the commit that is built.
- `--build-var NAME=VALUE` (repeatable, `build-android-debug` and `build-ios-simulator`) gives an Expo or React Native build a public variable (`parse_build_vars`): `EXPO_PUBLIC_` and capitals, no `SECRET`, `TOKEN`, `PASSWORD`, `PRIVATE` or `KEY` in the
  name, a short plain value that is no live credential, and a URL value, or a value that reads as a host (`hosts_in_value`), must be an origin or a host of the app target's `backends` in the scope (exit 4 otherwise). The variables are in the environment of the bundling steps only (`Step.env` of `expo prebuild`, Gradle,
  `xcodebuild`), never of the install step; `build.json` and `ios-build.json` record the names (`build_vars`), never the values.
- `--cleartext-sandbox` (`build-android-debug` only) is a test patch (`manifest_patch.py`): in the scratch copy, after `expo prebuild` and before Gradle, the application element gets
  `android:networkSecurityConfig` and `res/xml/deepqa_network_security_config.xml` allows cleartext for the loopback hosts among the scope's backends (exit 4 when there are none, or when the manifest
  has a config of its own); the owner's tree is never touched, and `build.json` records `test_patches`.
- Nothing is installed, downloaded or accepted: `sdkmanager` and `android` are never run (the preflight only looks for `sdkmanager`), every
  Gradle run gets `android.builder.sdkDownload=false` and no daemon, licences are reported and never accepted.
- The APK is found by glob and must be exactly one. Its package, read with `aapt2 dump badging` (`package_of`), must be the scope's app, or the
  command exits 4 and writes nothing. `runs/<run>/mobile/app.apk` and `build.json` are written only then. `--apk PATH` skips the build and goes
  through the same check.
- A build on a lease ships `git archive HEAD` over ssh into `~/deepqa-build-<run>`, builds there with the pinned SDK, fetches the APK and
  compares its sha256 with the lease's own `sha256sum` (a mismatch is exit 5). Every ssh command line comes from `kvm.Host`, and the host,
  address and login of the lease never reach an output: whatever text comes back from it is masked by value first (`mask_lease`).

- `build-ios-simulator --run R [--where mac|mac:LEASE_ID] [--scheme NAME] [--signing none|adhoc]` builds on the Mac of the run's iOS device (`mac-ssh`), else on the one in `DEEP_QA_MAC_SSH` or a Mac lease; Xcode needs a Mac and
  nothing is built here. `git archive HEAD | ssh mac tar -x` puts the tracked files only into `deepqa-build-<run>` under the login's home (`.deep-qa` is removed from it first), the steps run
  there (`expo`: the same install, the project's own `expo prebuild --platform ios --no-install`, `pod install`; `react-native`: the install, `pod install`; `flutter`:
  `flutter --suppress-analytics build ios --simulator`; a native project: `pod install` when it has a Podfile), then `xcodebuild -workspace W -scheme S -configuration Debug|Release -sdk iphonesimulator
  -derivedDataPath D CODE_SIGNING_ALLOWED=NO` (`--signing adhoc` swaps that one word for the five ad hoc signing words, for an app that uses the Keychain; Flutter signs its own build and refuses the option). The `.app` is found by glob under `Build/Products/<configuration>-iphonesimulator/` and must be exactly one; its `CFBundleIdentifier` (`plutil` on the Mac, then
  `plistlib` on the fetched file) must be the scope's iOS app, or the command exits 4 and writes nothing. `runs/<run>/mobile/app.ipa` (the `.app` zipped as `Payload/<App>.app`, for MobSF; sha256
  compared with the Mac's own `shasum`) and `ios-build.json` are written only then; the `.app` itself stays on the Mac in `deepqa-ios-<run>` for `maestro_cmd.py install`. `ios-build.json` also keeps `steps` (the argv words of every step that ran, no value) and `signing`.

Exit codes: 0 ok, 2 usage, 4 refused (a failed preflight, an APK of another package, a missing tool, a failed build step), 5 bad state or a checksum
mismatch, 124 a step past its time limit.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import glob
import hashlib
import ipaddress
import json
import os
import posixpath
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import unicodedata
import plistlib
import zipfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts", _HERE.parents[1] / "web-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import cmdkit  # noqa: E402
import importkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import paths, read_json, write_json_atomic  # noqa: E402
import devstate  # noqa: E402
from devstate import DeviceStateError  # noqa: E402
from execute import kill_group  # noqa: E402
import kvm  # noqa: E402
import lease  # noqa: E402
import macssh  # noqa: E402
import manifest_patch  # noqa: E402
from masking import MIN_SECRET_LEN, mask_values, plain_text  # noqa: E402
import origins  # noqa: E402
import provision  # noqa: E402
import secrets_scrub  # noqa: E402

SCHEMA = "deep-qa/build@1"
FOLDER = "mobile"
APK_FILE = "app.apk"
RESULT_FILE = "build.json"
SURFACES_FILE = "surfaces.json"

# Free disk: TOOLS 6.5-6.6 name no figure for the build, so a floor of 10 GiB is used on the filesystem of the build folder (the Gradle caches, the
# copy, node_modules and the outputs are what fills it).
MIN_FREE_BYTES = 10 * 1024 ** 3
# Step time limits: TOOLS 6 names none, so these are this plugin's: 20 minutes for the install of the app's packages (`npm ci`, `pnpm install` or `yarn install`), 10 for the prebuild, 60 for Gradle or Flutter.
TIMEOUTS = {"install": 1200.0, "expo prebuild": 600.0, "gradle assembleDebug": 3600.0, "gradle assembleRelease": 3600.0, "flutter build apk": 3600.0}
COPY_TIMEOUT_S = 600.0
COPY_MAX_ENTRIES = 400000                 # a pushed copy of the project (`copy_pushed`): at most this many entries and bytes, and `COPY_TIMEOUT_S`, as the git archive of the other path is held to its time
COPY_MAX_BYTES = 8 * 1024 ** 3
SHORT_TIMEOUT_S = 60.0
FETCH_TIMEOUT_S = 600.0
APK_LIMIT = 1 << 30
LOG_TAIL_BYTES = 3000
LOG_ERROR_LINES = 20                     # a failed step also shows the lines of its log that name an error: the tail alone can end in notes (live run of 2026-12-12)

PASS_THROUGH = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT", "GRADLE_USER_HOME")
GRADLE_PROPERTY = "android.builder.sdkDownload"
FLUTTER_ENV = (("FLUTTER_SUPPRESS_ANALYTICS", "true"),)         # Flutter's telemetry is off for this run only (never the persistent --disable-analytics: that writes the user's settings)
FLUTTER = ("flutter", "--suppress-analytics")
ADDED_ENV = {"CI": "1", "EXPO_NO_TELEMETRY": "1", "DO_NOT_TRACK": "1", "GRADLE_OPTS": "-Dorg.gradle.daemon=false",
             "ORG_GRADLE_PROJECT_" + GRADLE_PROPERTY: "false"}
GRADLE_ARGS = ("assembleDebug", "--no-daemon", "-P%s=false" % GRADLE_PROPERTY)
# Expo and React Native: a Debug build loads its JavaScript from a Metro server, which nothing serves to an emulator on a rented machine (the same red "No script URL provided" screen that an iOS Debug
# build showed), so these two are built as `release`: the bundle is embedded. The default templates of both sign `release` with the project's debug keystore (`signingConfig signingConfigs.debug`);
# a project that gives `release` a keystore of its own leaves an unsigned APK, which `signed_apk` refuses by name. Flutter (its debug build is self-contained) and native projects stay `debug`.
GRADLE_RELEASE_ARGS = ("assembleRelease",) + GRADLE_ARGS[1:]
GRADLE_STEPS = ("gradle assembleDebug", "gradle assembleRelease")
BUILD_TOOLS_PACKAGE = "build-tools-36.0.0"
INSTALL_AAPT2 = "provision.py install --tool android-sdk --packages platform-tools,%s" % BUILD_TOOLS_PACKAGE
FRAMEWORKS = {"expo": "expo", "react-native": "react-native", "flutter": "flutter", "native-android": "native", "native": "native"}
IOS_FRAMEWORKS = {"expo": "expo", "react-native": "react-native", "flutter": "flutter", "native-ios": "native"}
WRAPPER_FILE = "gradle/wrapper/gradle-wrapper.properties"
# Where a framework's debug APK lands, relative to the project folder, and the glob that finds it. The output file name is UNVERIFIED per project
# (TOOLS 6.1-6.2): the glob, with exactly one match, is the contract.
APK_PLACE = {"expo": ("android/app/build/outputs/apk/release", "*.apk"), "react-native": ("android/app/build/outputs/apk/release", "*.apk"),
             "flutter": ("build/app/outputs/flutter-apk", "*debug.apk"), "native": ("build/outputs/apk/debug", "*.apk")}

_BADGING_RE = re.compile(r"^package: name='([^']*)'", re.M)
_SDK_RE = re.compile(r"\bcompileSdk(?:Version)?[ \t]*=?[ \t]*(\d+)\b")
_JAVA_RE = re.compile(r'version "(\d+)(?:\.(\d+))?')
_SUM_RE = re.compile(r"^[ \t]*distributionSha256Sum[ \t]*=[ \t]*[0-9a-fA-F]{64}[ \t]*$", re.M)
_NAME_RE = re.compile(r"[^\x00-\x1f\x7f/]{1,255}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_PLATFORM_RE = re.compile(r"android-(\d+)")
_TAIL_KEEP = ("\n", "\t")

# ---------------------------------------------------------------- the seams (a test never runs a build tool, ssh or the network)

Runner = Callable[..., Tuple[int, str, str]]
RUNNER: Runner = provision.run_command


def _step(argv: Sequence[str], env: Mapping[str, str], cwd: str, timeout: float, log: Path) -> int:
    """One build step: no stdin, its output in `log` (mode 0600), its own process group. Past `timeout` that group, and nothing else, is stopped and the
    result is 124. 127 and 126 are a command that is missing or cannot be executed."""
    fd = os.open(str(log), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            proc = subprocess.Popen(list(argv), env=dict(env), cwd=cwd, stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT, start_new_session=True)
        except (FileNotFoundError, NotADirectoryError):
            return 127
        except PermissionError:
            return 126
    finally:
        os.close(fd)
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        return 124
    except BaseException:
        kill_group(proc)
        raise
    return code if code >= 0 else 128 - code


def _pipe(producer: Sequence[str], consumer: Sequence[str], env: Mapping[str, str], cwd: str, timeout: float) -> Tuple[int, str]:
    """`producer | consumer`, each in its own process group; `(code of the failing end, a short message)`, `(0, "")` when both ended well. What the consumer
    printed is never repeated (it may be an ssh to a lease)."""
    with tempfile.TemporaryFile() as first_err:
        try:
            first = subprocess.Popen(list(producer), cwd=cwd, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=first_err, start_new_session=True)
        except OSError:
            return 127, "the first command could not be started"
        try:
            second = subprocess.Popen(list(consumer), cwd=cwd, env=dict(env), stdin=first.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      start_new_session=True)
        except OSError:
            kill_group(first)
            return 127, "the second command could not be started"
        except BaseException:
            kill_group(first)
            raise
        finally:
            if first.stdout is not None:
                first.stdout.close()
        try:
            second_code = second.wait(timeout=timeout)
            first_code = first.wait(timeout=30)
        except subprocess.TimeoutExpired:
            kill_group(second)
            kill_group(first)
            return 124, "the copy timed out"
        except BaseException:
            kill_group(second)
            kill_group(first)
            raise
        first_err.seek(0)
        said = clean_tail(first_err.read(LOG_TAIL_BYTES).decode("utf-8", "replace")).strip().splitlines()[-1:]
    if first_code > 0:
        return first_code, "the first command failed (exit %d)%s" % (first_code, ": " + said[0] if said else "")
    if second_code != 0:
        return second_code, "the second command failed (exit %d)" % second_code
    if first_code != 0:
        return 128 - first_code, "the first command was stopped"
    return 0, ""


def _fetch(argv: Sequence[str], dest: Path, env: Mapping[str, str], timeout: float) -> int:
    """Run `argv` with its standard output written to the new file `dest` (mode 0600); what it prints on the error stream is dropped."""
    fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            proc = subprocess.Popen(list(argv), env=dict(env), stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            return 127
    finally:
        os.close(fd)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        return 124
    except BaseException:
        kill_group(proc)
        raise


def _free_bytes(path: str) -> int:
    return shutil.disk_usage(path).free


STEP: Callable[[Sequence[str], Mapping[str, str], str, float, Path], int] = _step
PIPE: Callable[[Sequence[str], Sequence[str], Mapping[str, str], str, float], Tuple[int, str]] = _pipe
FETCH: Callable[[Sequence[str], Path, Mapping[str, str], float], int] = _fetch
FREE: Callable[[str], int] = _free_bytes
CLOCK: Callable[[], float] = time.monotonic
WHICH: Callable[..., Optional[str]] = shutil.which


# ---------------------------------------------------------------- small pure helpers

def clean_tail(text: str) -> str:
    """Text from a tool, safe to show: line ends are `\\n`, and every other control, format or separator character (an escape sequence, a bidi override)
    is a `?`."""
    text = text.replace("\r\n", "\n")
    return "".join(c if c in _TAIL_KEEP or unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp") else "?" for c in text)


def mask_lease(text: str, values: Sequence[str]) -> str:
    """`text` with each of `values` (the lease's host, address and login) replaced by `***`. A value of `masking.MIN_SECRET_LEN` characters or more is hidden
    wherever it occurs; a shorter one (a login such as `bob`) only as a word, so that ordinary text around it stays readable."""
    present = [v for v in values if isinstance(v, str) and v]
    text = mask_values(text, present)
    for value in sorted((v for v in present if len(v) < MIN_SECRET_LEN), key=len, reverse=True):
        text = re.sub(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(value), "***", text)
    return text


def compile_sdk(text: str) -> Optional[int]:
    found = _SDK_RE.search(text or "")
    return int(found.group(1)) if found else None


def java_major(text: str) -> Optional[int]:
    """The major version a `java -version` banner names (`1.8.0` is 8), or None."""
    found = _JAVA_RE.search(text or "")
    if found is None:
        return None
    major, minor = int(found.group(1)), found.group(2)
    return int(minor) if major == 1 and minor is not None else major


def wrapper_warning(text: str) -> Optional[str]:
    """A warning when `gradle-wrapper.properties` carries no `distributionSha256Sum` (the build then downloads a distribution that nothing verifies);
    reported, never fixed."""
    if _SUM_RE.search(text or ""):
        return None
    return "gradle-wrapper.properties has no distributionSha256Sum: Gradle downloads a distribution that is not verified (reported, never changed)"


REMOTE_PLUGIN = lease.REMOTE_DIR                                    # where `lease.py prepare` put the plugin, relative to the login's home


def remote_dir(run_id: str) -> str:
    """`deepqa-build-<run>`, the build folder on a lease (under the login's home); ValueError unless `run_id` is exactly a generated run id."""
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return "deepqa-build-" + run_id


def _join(*parts: str) -> str:
    return posixpath.normpath(posixpath.join(*parts))


def _safe_relative(value: object) -> str:
    """A folder of the project as `detect.py` names it, relative and inside it; ValueError for anything else (an absolute path, `..`, a control
    character)."""
    if not isinstance(value, str) or not value or len(value) > 500 or any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value):
        raise ValueError("the project folder is not a plain relative path")
    clean = posixpath.normpath(value)
    if clean.startswith("/") or clean == ".." or clean.startswith("../") or "/../" in clean:
        raise ValueError("the project folder leaves the project")
    return clean


def _read_text(path: Path, limit: int = 200_000) -> str:
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _inside(base: Path, path: Path) -> bool:
    base_real, real = os.path.realpath(str(base)), os.path.realpath(str(path))
    return real == base_real or real.startswith(base_real + os.sep)


def _read_inside(base: Path, path: Path) -> str:
    """The text of `path` when it lies inside `base` once its links are followed (pnpm's isolated layout makes `node_modules/react-native` a link into `node_modules/.pnpm`), else nothing: a link
    that leaves the copy of the project is not read."""
    return _read_text(path) if _inside(base, path) else ""


def _discard(path: Path) -> None:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(str(path), ignore_errors=True)
    except OSError:
        pass


def read_tail(path: Path, limit: int = LOG_TAIL_BYTES) -> str:
    try:
        with open(str(path), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - limit))
            data = handle.read()
    except OSError:
        return ""
    return clean_tail(data.decode("utf-8", "replace"))


# ---------------------------------------------------------------- the toolchain and the environment

@dataclass
class Toolchain:
    """The tools of a local build, each decided on its own (`toolchain`). `sdk`, `jdk` and `node` are `user`, `pinned` or (a Node, a JDK that this platform
    does not pin) `none`."""
    sdk: str
    jdk: str
    node: str
    env: Dict[str, str]                            # ANDROID_HOME, and JAVA_HOME unless there is no JDK
    node_dir: Optional[Path] = None                # the pinned Node's `bin`, when it is the one in use
    jdk_note: str = ""                             # why the user's JAVA_HOME is not the JDK in use

    @property
    def android_home(self) -> Path:
        return Path(self.env["ANDROID_HOME"])


def jdk_major(home: Path) -> Optional[int]:
    """The major version a JDK's `release` file names (`JAVA_VERSION="17.0.21"`); the file is read, java is never run. None when there is no readable line."""
    found = re.search(r'^JAVA_VERSION="?(\d+)(?:\.(\d+))?', _read_text(home / "release", 20_000), re.M)
    if found is None:
        return None
    major, minor = int(found.group(1)), found.group(2)
    return int(minor) if major == 1 and minor is not None else major


def toolchain(environ: Mapping[str, str], lock: dict) -> Toolchain:
    """Each tool of a local build on its own. The SDK: the user's `ANDROID_HOME` (else `ANDROID_SDK_ROOT`) when set, else the pinned one. The JDK: the user's
    `JAVA_HOME` when set and its `release` file says 17, else the pinned JDK 17 (a user's JDK of another version is not a failure, only not used). Node and npm: the
    user's on `PATH`, else the pinned Node."""
    own_sdk = environ.get("ANDROID_HOME") or environ.get("ANDROID_SDK_ROOT")
    env = {"ANDROID_HOME": own_sdk or str(provision.android_root("android-sdk", lock, environ))}
    jdk, note = "pinned", ""
    own_jdk = environ.get("JAVA_HOME")
    if own_jdk:
        major = jdk_major(Path(own_jdk))
        if major == 17:
            jdk, env["JAVA_HOME"] = "user", own_jdk
        else:
            note = "your JAVA_HOME is %s" % ("JDK %d" % major if major else "not a JDK whose release file can be read")
    if jdk == "pinned":
        try:
            env["JAVA_HOME"] = str(provision.java_home(lock, environ))
        except provision.NotInstalled:
            jdk = "none"
    path = environ.get("PATH", "")
    if WHICH("node", path=path) and WHICH("npm", path=path):
        node, node_dir = "user", None
    else:
        node_dir = pinned_node_dir(lock, environ)
        node = "pinned" if node_dir is not None else "none"
    return Toolchain("user" if own_sdk else "pinned", jdk, node, env, node_dir, note)


def pinned_node_dir(lock: dict, environ: Mapping[str, str]) -> Optional[Path]:
    """The `bin` folder of the pinned Node when it is installed (a file there is all that is looked for), else None."""
    try:
        folder = provision.release_target("node", lock, environ) / "bin"
    except (provision.NotInstalled, ValueError, KeyError, OSError):
        return None
    return folder if (folder / "node").is_file() else None


def build_env(environ: Mapping[str, str], tc: Toolchain, manager_dir: Optional[Path] = None) -> Dict[str, str]:
    """The environment of every command of a local build: the allow-listed part of `environ` (those that are set), the toolchain, the added switches
    and nothing else. No `SCW_*`, no `DEEP_QA_*`: the build runs the target's own scripts. The pinned Node's folder joins `PATH` only when it is the Node in use, and the
    `node_modules/.bin` of the pinned package manager (`manager_dir`, first, so that no other `pnpm` on `PATH` wins) only where the build steps ask for it: the plugin's own commands (git, aapt2) get none."""
    env = {name: environ[name] for name in PASS_THROUGH if environ.get(name)}
    env.update(tc.env)
    front = (([str(manager_dir)] if manager_dir is not None else []) + ([str(Path(env["JAVA_HOME"]) / "bin")] if env.get("JAVA_HOME") else [])
             + ([str(tc.node_dir)] if tc.node_dir is not None else []))
    env["PATH"] = ":".join(front + [env.get("PATH") or os.defpath])
    env.update(ADDED_ENV)
    return env


def find_aapt2(android_home: Optional[Path]) -> Optional[Path]:
    """The `aapt2` of the highest numbered folder of `build-tools` that holds one."""
    if android_home is None:
        return None
    best: Optional[Tuple[Tuple[int, ...], Path]] = None
    try:
        names = os.listdir(str(android_home / "build-tools"))
    except OSError:
        return None
    for name in names:
        if re.fullmatch(r"\d+(?:\.\d+)*", name) is None:
            continue
        candidate = android_home / "build-tools" / name / "aapt2"
        key = tuple(int(part) for part in name.split("."))
        if candidate.is_file() and (best is None or key > best[0]):
            best = (key, candidate)
    return best[1] if best else None


def need_aapt2(tc: Toolchain) -> Path:
    found = find_aapt2(tc.android_home)
    if found is None:
        where = "the build-tools of your SDK" if tc.sdk == "user" else "the pinned build-tools"
        raise Stop(4, "aapt2 is not in %s: it reads the package of an APK, and an APK whose package cannot be read is never accepted. "
                      "Install it with: %s" % (where, INSTALL_AAPT2))
    return found


def package_of(apk: Path, *, runner: Runner, aapt2: Any = "aapt2", env: Optional[Mapping[str, str]] = None) -> str:
    """The package name of `apk`, read with `aapt2 dump badging`; Stop 4 when it cannot be read (an APK whose package is unknown is never accepted)."""
    code, out, _err = runner([str(aapt2), "dump", "badging", str(apk)], env=None if env is None else dict(env), cwd=None, timeout=SHORT_TIMEOUT_S)
    found = _BADGING_RE.search(out) if code == 0 else None
    name = found.group(1) if found else ""
    if devstate.APP_RE.fullmatch(name) is None:
        raise Stop(4, "the package of the APK could not be read with aapt2 (exit %d): it is not accepted" % code)
    return name


# ---------------------------------------------------------------- the project

@dataclass
class Project:
    framework: str                                 # expo, react-native, flutter or native
    rel: str                                       # the project folder, relative to the project root
    gradle_rel: Optional[str]                      # where `./gradlew` runs (None for flutter)

    def wrapper_dirs(self) -> List[str]:
        return [self.gradle_rel] if self.framework == "native" and self.gradle_rel is not None else [_join(self.rel, "android")]

    def sdk_files(self) -> List[str]:
        if self.framework == "native":
            return [_join(self.rel, "build.gradle"), _join(self.rel, "build.gradle.kts")]
        base = _join(self.rel, "android")
        files = [_join(base, "app/build.gradle"), _join(base, "app/build.gradle.kts")]
        return files if self.framework == "flutter" else files + [_join(base, "build.gradle"), _join(base, "build.gradle.kts")]

    def apk_place(self) -> Tuple[str, str]:
        folder, pattern = APK_PLACE[self.framework]
        return _join(self.rel, folder), pattern


def find_project(root: Path, package: str, has_file: Callable[[str], bool], surface: str = "android") -> Project:
    """The Android (or, with `surface="ios"`, the iOS) project of the scope's app, from `.deep-qa/cache/surfaces.json` (`detect.py --write`); Stop 4 when there is none or it cannot be built.
    `has_file(path)` says whether a file is in the commit that is built. An iOS project has no Gradle wrapper: `gradle_rel` is None."""
    ios = surface == "ios"
    what, frameworks, yourself = ("ios", IOS_FRAMEWORKS, "the simulator build yourself") if ios else ("android", FRAMEWORKS, "the APK yourself and pass it with --apk")
    try:
        found = read_json(paths.cache_dir(root) / SURFACES_FILE, None)
    except ValueError:
        found = None
    if not isinstance(found, dict) or not isinstance(found.get("surfaces"), list):
        raise Stop(4, "no project was detected: run detect.py --write first, or build %s" % yourself)
    entries = [e for e in found["surfaces"] if isinstance(e, dict) and e.get("surface") == what]
    named = [e for e in entries if isinstance(e.get("ids"), dict) and e["ids"].get(what) == package]
    chosen = named if named else (entries if len(entries) == 1 else [])
    if len(chosen) != 1:
        raise Stop(4, "detect.py found no single %s project for the scope's app: build %s" % (what, yourself))
    entry = chosen[0]
    framework = frameworks.get(str(entry.get("framework")))
    if framework is None:
        raise Stop(4, "building a %s project is not supported: build %s" % (plain_text(entry.get("framework"), 40), "the debug APK yourself and pass it with --apk" if not ios else yourself))
    try:
        rel = _safe_relative(entry.get("path"))
    except ValueError as exc:
        raise Stop(4, "the detected project folder is not usable: %s" % exc)
    if ios:
        return Project(framework, rel, None)
    gradle_rel: Optional[str] = _join(rel, "android")
    if framework == "flutter":
        gradle_rel = None
    elif framework == "native":
        gradle_rel = _wrapper_above(has_file, rel)
        if gradle_rel is None:
            raise Stop(4, "no gradlew was found in or above the app's folder: build the debug APK yourself and pass it with --apk")
    return Project(framework, rel, gradle_rel)


def _wrapper_above(has_file: Callable[[str], bool], rel: str) -> Optional[str]:
    """The folder of `rel` or the nearest one above it (up to the project root) that holds a `gradlew`."""
    folder = rel
    while True:
        if has_file(_join(folder, "gradlew")):
            return folder
        if folder == ".":
            return None
        folder = posixpath.dirname(folder) or "."


@dataclass(frozen=True)
class Step:
    name: str
    argv: Tuple[str, ...]
    cwd: str                                       # relative to the copy of the project
    timeout: float
    env: Tuple[Tuple[str, str], ...] = ()          # added to the environment of this step alone
    bins: Tuple[str, ...] = ()                     # candidates for `argv[0]`, relative to `cwd`, `argv[0]` the first: the first that is an executable file once the install has run is used (`expo_bins`); empty: `argv[0]` as it is


def android_variant(framework: str) -> str:
    """`release` for Expo and React Native (see `GRADLE_RELEASE_ARGS`), `debug` for Flutter and a native project."""
    return "release" if framework in ("expo", "react-native") else "debug"


# ---------------------------------------------------------------- the package manager of the app

PINNED_MANAGERS = ("pnpm", "yarn")                              # the managers the tools lock pins (`provision.py install --tool pnpm-11`, `--tool yarn`); npm comes with Node
LOCKFILES = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("package-lock.json", "npm"), ("npm-shrinkwrap.json", "npm"))
APK_YOURSELF = "build the APK yourself and pass --apk"
IOS_YOURSELF = "build the simulator app yourself"
NO_LOCKFILE = ("no lockfile in the commit that is built: commit one (the plugin never makes one: it would build other versions than yours)")
MANAGER_ROW = "package manager"
# What keeps a manager from fetching another version of itself or stopping on the project's `packageManager` field, for the install step alone: pnpm 11 downloads the declared pnpm unless `pmOnFail` is
# `ignore` (it reads `pnpm_config_*` variables, not `npm_config_*`); pnpm 10 does the same unless `managePackageManagerVersions` is off and stops on another package manager's name unless
# `packageManagerStrict` is off (it reads both families of variables); yarn classic stops on a field that names another yarn unless `SKIP_YARN_COREPACK_CHECK` is set.
PNPM_11_ENV = (("pnpm_config_pm_on_fail", "ignore"),)
PNPM_10_ENV = (("npm_config_manage_package_manager_versions", "false"), ("pnpm_config_manage_package_manager_versions", "false"),
               ("npm_config_package_manager_strict", "false"), ("pnpm_config_package_manager_strict", "false"))
YARN_ENV = (("SKIP_YARN_COREPACK_CHECK", "1"),)
WHY_PROJECT, WHY_FALLBACK = "project-pin", "fallback"            # recorded in build.json: the project's own `packageManager` major was pinned and used, or the newest pin that reads the lockfile was
# Public build variables (`--build-var`, plan 6 B2): Expo inlines an `EXPO_PUBLIC_*` variable into the JavaScript bundle that every user of the app receives, so the name may hold no word of a secret, the
# value is a short plain string (no shell metacharacter, no space) that is no live credential, and a URL, or any value that reads as a host (`//host/path`, `host:port`, a dotted name), must be an origin or
# a host the scope names as a backend of the app: the build must not teach the app a host this run may not touch.
BUILD_VAR_NAME = re.compile(r"EXPO_PUBLIC_[A-Z0-9_]{1,60}")
BUILD_VAR_SECRET_WORDS = ("SECRET", "TOKEN", "PASSWORD", "PRIVATE", "KEY")
BUILD_VAR_VALUE = re.compile(r"[A-Za-z0-9:/._?=&%@+,;~-]{1,300}")
_URL_START = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
# A special scheme (the ones a WHATWG URL parser gives a host) with no `//`: `https:evil.example.test` and `https:/evil.example.test` are `https://evil.example.test/` to `new URL` and `fetch`.
_SLASHLESS_URL = re.compile(r"(?P<scheme>https?|wss?|ftp):(?!//)/?(?P<rest>[^/?#].*)", re.IGNORECASE | re.DOTALL)
# A value without a scheme that still names a host: `//host/path`, `host:port` and a dotted name or an IPv4 address (optionally with a port and a path). The same backend rule applies to it.
_HOST_PORT = r"(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.?)(?::(?P<port>[0-9]{1,5}))?"
_HOST_FORM = re.compile(_HOST_PORT + r"(?:[/?].*)?")
_AUTHORITY = re.compile(_HOST_PORT)
_PIECE_SPLIT = re.compile(r"[,;&@]")                                                   # a value without `//` may hold several hosts (a list, `host:port@host`); every piece is read on its own
_LOCAL_PART = re.compile(r"[A-Za-z0-9._%+-]+")                                         # the part of an email address before its `@`
_IPV4 = re.compile(r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])(?:\.(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])){3}")
_DOTTED_NAME = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
CLEARTEXT_PATCH = "cleartext-loopback"                  # the name in `build.json`'s `test_patches` of the loopback network security config (`--cleartext-sandbox`)
PATCH_BEFORE = ("gradle assembleDebug", "gradle assembleRelease", "flutter build apk")
_PM_FIELD_RE = re.compile(r"([A-Za-z][A-Za-z0-9._-]{0,30})@([^+\s]{1,40})")
_PNPM_VERSION_RE = re.compile(r"^lockfileVersion:[ \t]*['\"]?([0-9]+(?:\.[0-9]+)?)['\"]?[ \t]*$", re.M)


@dataclass(frozen=True)
class Manager:
    """The package manager of an app, from the lockfile its commit holds: `name` (npm, pnpm or yarn), the `folder` of the lockfile (relative to the project root; the install runs there), its file name,
    pnpm's `lockfileVersion` (else empty) and the `(name, version)` of the project's `packageManager` field (empty strings when there is none). Names and versions only: no file text."""
    name: str
    folder: str
    lockfile: str
    lock_version: str = ""
    declared: Tuple[str, str] = ("", "")
    tool: str = ""                                  # the lock entry that is used (`pnpm-10`, `pnpm-11`, `yarn`); empty for npm, which comes with Node, and before `select_pin`
    version: str = ""                               # the pinned version of that entry
    why: str = ""                                   # `project-pin` or `fallback` (see `select_pin`); empty for npm
    node: str = ""                                  # the Node in use where the build runs, `20.11.0` (read there, `node --version`); empty when it could not be read
    skipped: str = ""                               # a newer pin that reads the lockfile but needs a newer Node than the one in use (`pnpm 11.29.1 needs Node >= 22.13`); empty when none was skipped


_NODE_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+][0-9A-Za-z.+-]*)?\s*$")


def node_version_of(text: str) -> Optional[Tuple[int, int, int]]:
    """`(major, minor, patch)` from the first line of `node --version` (`v20.11.0`; a pre-release or nightly suffix, `v22.13.0-rc.1`, is dropped); None for anything else (an unreadable Node is not held against a pin)."""
    lines = (text or "").strip().splitlines()
    found = _NODE_VERSION_RE.match(lines[0]) if lines else None
    return (int(found.group(1)), int(found.group(2)), int(found.group(3))) if found else None


def _minimum(entry: dict) -> Tuple[int, ...]:
    """The `node_min` of a lock entry (`18.12`) as a tuple; empty when the entry names none (no minimum is held against it)."""
    text = str(entry.get("node_min", ""))
    return tuple(int(part) for part in text.split(".") if part.isdigit()) if re.fullmatch(r"\d+(\.\d+){0,2}", text) else ()


def _meets(node: Optional[Tuple[int, int, int]], entry: dict) -> bool:
    minimum = _minimum(entry)
    return node is None or not minimum or node[:len(minimum)] >= minimum


def _major(version: str) -> Optional[int]:
    head = version.split(".", 1)[0]
    return int(head) if head.isdigit() else None


def pins_of(name: str, lock: dict) -> List[Tuple[int, str, dict]]:
    """The lock entries that pin the manager `name`, `(major, tool name, entry)`, the newest major first: `pnpm-10` and `pnpm-11` for pnpm (one pin per supported major, because a frozen install with another
    major can stop on a lockfile settings mismatch), `yarn` for yarn classic."""
    found = []
    for tool, entry in lock["tools"].items():
        if tool == name or (tool.startswith(name + "-") and tool[len(name) + 1:].isdigit()):
            major = _major(str(entry.get("version", "")))
            if major is not None:
                found.append((major, tool, entry))
    return sorted(found, key=lambda item: item[0], reverse=True)


def select_pin(manager: Manager, lock: dict, node: Optional[Tuple[int, int, int]] = None) -> Tuple[Manager, str]:
    """Which pinned entry builds the app: `(the manager with tool, version, why and node filled in, "")`, or `(the manager, an error)` when no pin can.
    The project names a major that is pinned (`packageManager` is `pnpm@<M>.…`), that pin reads the lockfile and the Node in use meets its `node_min`: that pin, `project-pin`; a minor or patch difference is a
    warning row, not a stop. A pinned major that the Node in use is too old for is an error naming both versions: the project asked for it, so it is not swapped for another.
    Otherwise (another major, no field, or the pin cannot read the lockfile) the newest pin whose `reads` covers the lockfile's `lockfileVersion` and whose `node_min` the Node meets: `fallback`; none left is an error.
    `node` is None when it could not be read: no minimum is held against a pin. A manager that is not pinned (npm) is returned as it is, with the Node noted."""
    shown = ".".join(str(n) for n in node) if node is not None else ""
    if manager.name not in PINNED_MANAGERS:
        return replace(manager, node=shown), ""
    pins = pins_of(manager.name, lock)
    version = _lock_version(manager.lock_version)
    readers = [pin for pin in pins if "reads" not in pin[2] or version in pin[2]["reads"]]
    named, declared_version = manager.declared
    wanted = _major(declared_version) if named == manager.name else None
    place = manager.lockfile + ("" if manager.folder == "." else " in " + manager.folder)
    chosen, why = next((pin for pin in readers if pin[0] == wanted), None), WHY_PROJECT
    if chosen is not None and not _meets(node, chosen[2]):
        return manager, ("package.json names %s@%s in packageManager, and the pinned %s %s needs Node >= %s, but the Node in use is %s: use a newer Node (provision.py install --tool node --yes), "
                         "or build the app yourself" % (named, declared_version, manager.name, chosen[2]["version"], chosen[2].get("node_min"), shown))
    if chosen is None:
        chosen, why = next((pin for pin in readers if _meets(node, pin[2])), None), WHY_FALLBACK
    if chosen is None:
        if readers:
            needs = "; ".join("%s %s needs Node >= %s" % (manager.name, pin[2]["version"], pin[2].get("node_min")) for pin in readers)
            return manager, ("the Node in use is %s, and no pinned %s that reads %s runs on it (%s): use a newer Node (provision.py install --tool node --yes), or build the app yourself"
                             % (shown, manager.name, place, needs))
        reads = "; ".join("%s %s reads %s" % (manager.name, pin[2]["version"], ", ".join(pin[2].get("reads", []))) for pin in pins)
        return manager, ("%s is lockfileVersion %s, and no pinned %s reads it (%s): commit a lockfile that a pinned %s reads (the plugin never makes one), or build the app yourself"
                         % (place, manager.lock_version or "(none)", manager.name, reads, manager.name))
    skipped = "; ".join("%s %s needs Node >= %s" % (manager.name, pin[2]["version"], pin[2].get("node_min")) for pin in readers if pin[0] > chosen[0] and not _meets(node, pin[2]))
    return replace(manager, tool=chosen[1], version=chosen[2]["version"], why=why, node=shown, skipped=skipped), ""


def manager_env(manager: Optional[Manager]) -> Tuple[Tuple[str, str], ...]:
    """The switches of the install step that keep the manager from fetching another version of itself (`MANAGER`'s notes above)."""
    if manager is None:
        return ()
    if manager.name == "yarn":
        return YARN_ENV
    if manager.name == "pnpm":
        major = _major(manager.version)
        return PNPM_11_ENV if major is None or major >= 11 else PNPM_10_ENV
    return ()


def _backend_key(parsed: Tuple[str, str, int]) -> Tuple[str, str, int]:
    """An origin with `ws` and `wss` read as `http` and `https` (a WebSocket is served from the origin of the page), the way `origins` matches them."""
    return {"ws": "http", "wss": "https"}.get(parsed[0], parsed[0]), parsed[1], parsed[2]


def _one_host(piece: str) -> Optional[Tuple[str, Optional[int]]]:
    """`(host, port)` when one piece (no `,`, `;`, `&` or `@` in it) reads as a host without a scheme: a `host:port` whose host is a name with a letter or an IPv4 address, a dotted name whose last label
    starts with a letter (`api.example.test`), an IPv4 address, `localhost` or a bare IPv6 address, each optionally followed by a path or a query; else None. The host is lower case, without a trailing dot."""
    if ":" in piece and "." not in piece and "/" not in piece:
        try:
            ipaddress.IPv6Address(piece)
        except ValueError:
            pass
        else:
            return piece.lower(), None
    found = _HOST_FORM.fullmatch(piece)
    if found is None:
        return None
    host = found.group("host").rstrip(".")
    port = found.group("port")
    named = host.lower() == "localhost" or _IPV4.fullmatch(host) is not None or _DOTTED_NAME.fullmatch(host) is not None
    if not named and not (port and any(ch.isalpha() for ch in host)):
        return None
    return host.lower(), (int(port) if port else None)


def url_form(value: str) -> Optional[str]:
    """The URL a build-variable value is read as: the value itself when it starts with `scheme://`, and `scheme://rest` for a special scheme (`http`, `https`, `ws`, `wss`, `ftp`) written with one slash or none
    (`https:evil.example.test`, `HTTPS:/evil.example.test`), which a WHATWG URL parser resolves to the same host; the text after the scheme may start with any character but `/`, `?` and `#` (`https:%65vil.example.test`, `https:-evil.example.test`, `https:_evil.example.test`, `https:~evil.example.test`: a parser reads each as a host); None for any other value. A `scheme:` followed by digits only (`http:8080`) names no host and is no URL."""
    if _URL_START.match(value):
        return value
    found = _SLASHLESS_URL.fullmatch(value)
    if found is None or re.fullmatch(r"[0-9]+(?:[/?].*)?", found.group("rest"), re.DOTALL):
        return None
    return "%s://%s" % (found.group("scheme"), found.group("rest"))


def hosts_in_value(value: str) -> List[Tuple[str, Optional[int]]]:
    """Every `(host, port)` that a build-variable value without a scheme names; the list is empty when the value reads as no host. A value that starts with `//` names the host of its whole authority (the text
    up to the first `/` or `?`): a list in it (`,`, `;` or `&`) holds one host per piece, a host that is missing or malformed is `("", None)` (nothing can match it), a login (`@`) is a ValueError (the caller stops 2, as it does for a URL),
    and a second `//` after the authority is a ValueError too (a second host). Any other value is read piece by piece, split on `,`, `;`, `&` and `@`: each piece that reads as a host (`_one_host`) is listed, so
    `192.0.2.7:8080@evil.example.test` and `evil.example.test,x` name `evil.example.test` too. An email address (`jane@example.test`: a local part that is no IPv4 address and no `localhost`, one `@`) is no host.
    A version (`1.2.3`), a time (`12:30`), a word (`staging`) and a path (`/api/v1`) are no host. Ports are None when a piece names none."""
    if value.startswith("//"):
        rest = value[2:]
        cut = re.search(r"[/?]", rest)
        authority, tail = (rest[:cut.start()], rest[cut.start():]) if cut else (rest, "")
        if "@" in authority:
            raise ValueError("the value holds a login (`@` in the authority of a `//host` value): a build variable ends in the bundle that every user of the app receives")
        if "//" in tail:
            raise ValueError("the value holds a second host (a `//` after the authority): one variable names one host, and only that one is checked against the scope's backends")
        found: List[Tuple[str, Optional[int]]] = []
        for piece in re.split(r"[,;&]", authority):
            named = _AUTHORITY.fullmatch(piece)
            found.append((named.group("host").rstrip(".").lower(), int(named.group("port")) if named.group("port") else None) if named else ("", None))
        return found
    if value.count("@") == 1 and "," not in value and ";" not in value and "&" not in value:
        local = value.partition("@")[0]
        if _LOCAL_PART.fullmatch(local) and _IPV4.fullmatch(local) is None and local.lower() != "localhost":
            return []
    hosts = (_one_host(piece) for piece in _PIECE_SPLIT.split(value) if piece)
    return [host for host in hosts if host is not None]


def parse_build_vars(items: Optional[Sequence[str]], root: Path, app: str) -> Tuple[Tuple[str, str], ...]:
    """The `--build-var NAME=VALUE` options as `((name, value), ...)` in the order given. Stop 2 for bad input: no `=`, a name that is not `EXPO_PUBLIC_` and capitals, digits and underscores (at most 60 after
    the prefix) or that holds `SECRET`, `TOKEN`, `PASSWORD`, `PRIVATE` or `KEY`, the same name twice, a value that is empty, longer than 300 characters or outside `BUILD_VAR_VALUE`, that has the shape of a live
    credential (`secrets_scrub.production_shaped`) or is a URL with a login in it. Stop 4 for a value that is a URL whose origin (scheme, host and port) is not one of the `backends` of the scope's target of
    `app` (read as `traffic_cmd.backend_origins` reads them), and for a value without a scheme that reads as a host (`hosts_in_value`: a `//host/path`, a `host:port`, a dotted name or an address) when any host it names (the whole authority of a
    `//` value, every piece of a list split on `,`, `;`, `&` and `@`), with its port when it names one, is not that of a backend. A login (`@`) in the authority of a `//` value, and a second `//` after it, are stop 2. The message names the variable and never its value."""
    found: Dict[str, str] = {}
    for item in items or ():
        name, equals, value = item.partition("=")
        if not equals or BUILD_VAR_NAME.fullmatch(name) is None or any(word in name for word in BUILD_VAR_SECRET_WORDS):
            raise Stop(2, "--build-var takes NAME=VALUE with a name of EXPO_PUBLIC_ and capitals, digits and underscores (at most 60 after the prefix), none of SECRET, TOKEN, PASSWORD, PRIVATE or KEY in it: %s"
                       % plain_text(name, 90))
        if name in found:
            raise Stop(2, "--build-var %s is given twice" % name)
        if BUILD_VAR_VALUE.fullmatch(value) is None:
            raise Stop(2, "--build-var %s: the value is 1 to 300 characters of letters, digits and : / . _ ? = & %% @ + , ; ~ -" % name)
        shape = secrets_scrub.production_shape(value)
        if shape is not None:
            raise Stop(2, "--build-var %s: the value has the shape of a %s: a build variable ends in the bundle that every user of the app receives" % (name, shape))
        lead = _URL_START.match(value)                                                 # a value that starts with a scheme holds that one URL; any other `://` is a second URL
        if "://" in value[lead.end() if lead else 0:]:
            raise Stop(2, "--build-var %s: the value holds a second URL (a `://` after its scheme, or one in a value that does not start with a scheme): one variable names one origin, and only that one is checked against the scope's backends" % name)
        found[name] = value
    hosts_of: Dict[str, List[Tuple[str, Optional[int]]]] = {}
    urls = {name: url_form(value) for name, value in found.items()}
    for name, value in found.items():
        try:
            hosts_of[name] = [] if urls[name] else hosts_in_value(value)
        except ValueError as error:
            raise Stop(2, "--build-var %s: %s" % (name, error))
    if any(urls[name] or hosts_of[name] for name in found):
        import traffic_cmd                                                             # not at the top: traffic_cmd imports maestro_cmd, which imports this module
        backends = {_backend_key(parsed) for parsed, _text in traffic_cmd.backend_origins(cmdkit.need_scope(root), app)}
        for name, value in found.items():
            url = urls[name]
            if url is None:
                if any(not any(host == named[0] and (named[1] is None or named[1] == port) for _scheme, host, port in backends) for named in hosts_of[name]):
                    raise Stop(4, "--build-var %s: the variable points outside the scope's backends: the app would talk to a host this run may not touch (a value that reads as a host, host:port or //host/path must name a host of the `backends` of the app target)" % name)
                continue
            parsed = origins.parse_origin(url)
            if parsed is not None and urlsplit(url).username is not None:
                raise Stop(2, "--build-var %s: the URL holds credentials: a build variable ends in the bundle that every user of the app receives" % name)
            if parsed is None or _backend_key(parsed) not in backends:
                raise Stop(4, "--build-var %s: the variable points outside the scope's backends: the app would talk to a host this run may not touch (the origin must be one of the `backends` of the app target)" % name)
    return tuple(found.items())


def parse_cleartext_hosts(root: Path, app: str) -> Tuple[str, ...]:
    """The loopback hosts (`127.x.y.z`, `::1`, `localhost`) among the `backends` of the scope's target of `app`, in the order the scope lists them, for `--cleartext-sandbox`. Stop 4 ("nothing to
    allow") when there is none: the patch allows cleartext for a loopback backend and for nothing else."""
    import traffic_cmd                                                             # not at the top: traffic_cmd imports maestro_cmd, which imports this module
    hosts = [parsed[1] for parsed, _text in traffic_cmd.backend_origins(cmdkit.need_scope(root), app) if manifest_patch.is_loopback_host(parsed[1])]
    if not hosts:
        raise Stop(4, "--cleartext-sandbox: nothing to allow: no backend of the app target in the scope is a loopback address (127.0.0.1, ::1 or localhost)")
    return tuple(dict.fromkeys(hosts))


def manifest_folder(project: Project) -> str:
    """Where the app's `AndroidManifest.xml` is in the copy: `src/main` of the module for a native project, `android/app/src/main` for the others."""
    return _join(project.rel, "src/main" if project.framework == "native" else "android/app/src/main")


def declared_manager(rel: str, folder: str, read_text: Callable[[str], str]) -> Tuple[str, str]:
    """`(name, version)` of the `packageManager` field of the nearest `package.json` from `rel` up to `folder` (the lockfile's); read, never run (corepack is never started). `("", "")` when there is none."""
    where = rel
    while True:
        text = read_text(_join(where, "package.json"))
        try:
            data = json.loads(text) if text else None
        except ValueError:
            data = None
        field = data.get("packageManager") if isinstance(data, dict) else None
        if isinstance(field, str):
            found = _PM_FIELD_RE.match(field.strip())
            return (found.group(1), found.group(2)) if found else ("", "")
        if where in (folder, "."):
            return ("", "")
        where = posixpath.dirname(where) or "."


def detect_manager(rel: str, has_file: Callable[[str], bool], read_text: Callable[[str], str], yourself: str = APK_YOURSELF) -> Manager:
    """The package manager of the project at `rel`: the lockfile in its folder, else in the nearest folder above it up to the project root (a workspace keeps one lockfile at its root). `has_file(path)` and
    `read_text(path)` read the commit that is built. Stop 4 for no lockfile at all (one is never made: it would build other versions than the owner's), for yarn Berry, and for two lockfiles in one folder
    that the project's `packageManager` field does not settle."""
    folder = rel
    while True:
        present = [(name, manager) for name, manager in LOCKFILES if has_file(_join(folder, name))]
        if present:
            break
        if folder == ".":
            raise Stop(4, NO_LOCKFILE)
        folder = posixpath.dirname(folder) or "."
    names = sorted({manager for _name, manager in present})
    declared = declared_manager(rel, folder, read_text)
    if len(names) > 1:
        if declared[0] not in names:
            raise Stop(4, "two lockfiles in %s (%s): name the one that is used in the packageManager field of package.json, or remove the other"
                       % ("the project root" if folder == "." else folder, " and ".join(name for name, _m in present)))
        chosen = declared[0]
    else:
        chosen = names[0]
    lockfile = next(name for name, manager in present if manager == chosen)
    text = read_text(_join(folder, lockfile)) if chosen in ("yarn", "pnpm") else ""
    version = ""
    if chosen == "yarn":
        if re.search(r"^__metadata:", text, re.M):
            raise Stop(4, "yarn Berry is not supported: %s" % yourself)
        if "# yarn lockfile v1" not in "\n".join(text.splitlines()[:8]):
            raise Stop(4, "yarn.lock is not a yarn classic lockfile (its first lines do not say `# yarn lockfile v1`): %s" % yourself)
    elif chosen == "pnpm":
        found = _PNPM_VERSION_RE.search(text)
        version = found.group(1) if found else ""
    return Manager(chosen, folder, lockfile, version, declared)


def _lock_version(text: str) -> str:
    return text + ".0" if re.fullmatch(r"[0-9]+", text) else text


def manager_rows(manager: Optional[Manager], error: str, *, installed: bool, lock: dict, where: str) -> List[Row]:
    """The preflight rows of the package manager, after `select_pin`: a FAIL for a refused project or a lockfile no pin reads (`error`, naming both versions) and for a pinned manager that is not installed
    (it names the install command of the chosen pin), an `ok` row otherwise, and a WARN when the project's `packageManager` field names another manager, another version of the pinned major, or a major
    that is not pinned (the row names both versions)."""
    if error:
        return [Row(MANAGER_ROW, "FAIL", error)]
    if manager is None:
        return []
    place = manager.lockfile + ("" if manager.folder == "." else " in " + manager.folder)
    rows: List[Row] = []
    if manager.tool and not installed:
        rows.append(Row(MANAGER_ROW, "FAIL", "%s %s is not installed %s: provision.py install --tool %s --yes" % (manager.name, manager.version, where, manager.tool)))
    if not rows:
        reason = {WHY_PROJECT: "the pin of the project's own major", WHY_FALLBACK: "the newest pin that reads the lockfile and runs on your Node"}.get(manager.why)
        rows.append(Row(MANAGER_ROW, "ok", "%s%s (%s%s)" % (manager.name, " " + manager.version if manager.version else "", place, "; " + reason if reason else "")))
    named, version = manager.declared
    if named and named != manager.name:
        rows.append(Row(MANAGER_ROW, "WARN", "package.json names %s@%s in packageManager, and the committed lockfile is %s's (%s): the lockfile decides, the install uses %s"
                        % (named, version, manager.name, place, manager.name)))
    elif named and manager.why == WHY_PROJECT and version != manager.version:
        rows.append(Row(MANAGER_ROW, "WARN", "package.json names %s@%s in packageManager, and the build uses the pinned %s %s of the same major: nothing is fetched at build time"
                        % (named, version, manager.name, manager.version)))
    elif named and manager.why == WHY_FALLBACK:
        majors = ", ".join(str(pin[0]) for pin in sorted(pins_of(manager.name, lock)))
        rows.append(Row(MANAGER_ROW, "WARN", "package.json names %s@%s in packageManager, a major that is not pinned (pinned: %s), or one that cannot read %s: the build uses the pinned %s %s, the newest that reads it%s"
                        % (named, version, majors, place, manager.name, manager.version, _node_clause(manager))))
    elif manager.skipped and manager.why == WHY_FALLBACK:                                     # a pin of the project's own major that was skipped says nothing about the newest pin
        rows.append(Row(MANAGER_ROW, "WARN", "the Node in use is %s, and %s: the build uses the pinned %s %s, the newest that reads %s and runs on it" % (manager.node, manager.skipped, manager.name, manager.version, place)))
    return rows


def _node_clause(manager: Manager) -> str:
    """` and runs on Node X (pnpm 11.29.1 needs Node >= 22.13)` when the Node in use made `select_pin` pass over a newer pin; else nothing."""
    return " and runs on Node %s (%s)" % (manager.node, manager.skipped) if manager.skipped else ""


def manager_bin_dir(manager: Manager, lock: dict, environ: Mapping[str, str]) -> Path:
    """The `node_modules/.bin` of the installed pinned manager (its lock entry `manager.tool`); `provision.NotInstalled` when it is not installed."""
    return provision.bin_path(manager.tool, manager.name, lock, environ).parent


def manager_installed_here(manager: Manager, lock: dict, environ: Mapping[str, str]) -> bool:
    try:
        manager_bin_dir(manager, lock, environ)
    except (provision.NotInstalled, ValueError, KeyError, OSError):
        return False
    return True


def manager_record(manager: Optional[Manager]) -> Dict[str, Any]:
    """What `build.json` and `ios-build.json` say of the manager: its name, its pinned version and why that pin (`project-pin` or `fallback`); npm has no pin, so its name only. No path."""
    if manager is None:
        return {"manager": None}
    return {"manager": manager.name, "manager_version": manager.version or None, "manager_why": manager.why or None, "node_version": manager.node or None}


def resolve_manager(ctx: "Context", project: "Project", yourself: str, is_installed: Callable[[Manager], bool], where: str, node_text: str = "") -> Tuple[Optional[Manager], List[Row]]:
    """Detect the manager of the commit that is built, choose its pin and make the preflight rows. `is_installed(manager)` asks the machine that builds (this one, a lease or the Mac);
    `node_text` is the `node --version` answer of that machine (`facts["node_version"]`)."""
    manager: Optional[Manager] = None
    error = ""
    try:
        manager, error = select_pin(detect_in_commit(ctx, project, yourself), ctx.lock, node_version_of(node_text))
    except Stop as exc:
        error = exc.message
    installed = True
    if manager is not None and not error and manager.tool:
        installed = is_installed(manager)
    return manager, manager_rows(manager, error, installed=installed, lock=ctx.lock, where=where)


def detect_in_commit(ctx: "Context", project: "Project", yourself: str = APK_YOURSELF) -> Manager:
    """`detect_manager` over the commit that is built (`git cat-file` and `git show`, relative to the project root)."""
    return detect_manager(project.rel, lambda rel: head_has(ctx, rel), lambda rel: head_text(ctx, rel), yourself)


# ---------------------------------------------------------------- the steps

def install_step(manager: Optional[Manager], project: Project, store_root: str, timeout: float) -> Step:
    """The one `install` step: `npm ci --ignore-scripts` (the default, and what a project with a `package-lock.json` gets), `pnpm install --frozen-lockfile --ignore-scripts --store-dir S` or `yarn install
    --frozen-lockfile --ignore-scripts --non-interactive --cache-folder C`, in the folder of the lockfile. The store and the cache are in `store_root` (the scratch folder, removed afterwards). Nothing here makes a lockfile."""
    name = manager.name if manager is not None else "npm"
    cwd = manager.folder if manager is not None else project.rel
    if name == "pnpm":
        argv: Tuple[str, ...] = ("pnpm", "install", "--frozen-lockfile", "--ignore-scripts", "--store-dir", store_root + "/pnpm-store")
    elif name == "yarn":
        argv = ("yarn", "install", "--frozen-lockfile", "--ignore-scripts", "--non-interactive", "--cache-folder", store_root + "/yarn-cache")
    else:
        argv = ("npm", "ci", "--ignore-scripts")
    return Step("install", argv, cwd, timeout, manager_env(manager))


def expo_bins(project: Project, manager: Optional[Manager]) -> Tuple[str, ...]:
    """Where `expo` may be, as paths relative to the project's folder (the `cwd` of the prebuild step): its own `node_modules/.bin/expo` first (what pnpm links, and what npm and yarn leave when the
    package is not hoisted), then the same under each folder above it up to the lockfile's (a workspace hoists the binary to the root). Which one exists is only known after the install ran."""
    folders = [project.rel]
    where = project.rel
    while manager is not None and where not in (manager.folder, ".", ""):
        where = posixpath.dirname(where) or "."
        folders.append(where)
    return tuple(posixpath.relpath(_join(folder, "node_modules/.bin/expo"), project.rel) for folder in folders)


def prebuild_step(platform_name: str, project: Project, manager: Optional[Manager], timeout: float, build_vars: Sequence[Tuple[str, str]]) -> Step:
    """`expo prebuild --platform P --no-install` with the project's own `expo`; when a workspace may hoist it (more than one place to look, `expo_bins`) the step carries the places and picks one at run time."""
    bins = expo_bins(project, manager)
    return Step("expo prebuild", (bins[0], "prebuild", "--platform", platform_name, "--no-install"), project.rel, timeout, tuple(build_vars), bins if len(bins) > 1 else ())


def pick_bin(step: Step, usable: Callable[[str], bool]) -> Tuple[str, ...]:
    """The argv of `step` with its first usable candidate of `bins` as `argv[0]` (`usable(path)`: an executable file in the copy); the first candidate when none is, so a missing binary fails the way it always did."""
    if not step.bins:
        return step.argv
    return (next((path for path in step.bins if usable(path)), step.bins[0]),) + step.argv[1:]


_REAL = '$(realpath "$%s" 2>/dev/null || readlink -f "$%s" 2>/dev/null)'          # the path with every link followed: `realpath`, or `readlink -f` where there is none (macOS gained both in 12.3 and 13)


def _pick_script(step: Step) -> str:
    """The shell that picks `argv[0]` of a step with `bins` on the machine that builds (`B`): the first candidate that is an executable file whose path, with every link followed, stays below the copy's
    folder (`D`, set by the step's script), else the first. The same rule as the local pick (`_inside`): `node_modules/.bin/expo` is a link by design, and one that leaves the copy is not run. A machine that
    can resolve no path accepts none, so the first candidate is run and fails as it always did. Empty for any other step."""
    if not step.bins:
        return ""
    return ('B=%s; R=%s; for c in %s; do if test -n "$R" && test -f "$c" && test -x "$c"; then r=%s; case "$r" in "$R"/*) B="$c"; break;; esac; fi; done; '
            % (shlex.quote(step.bins[0]), _REAL % ("D", "D"), " ".join(shlex.quote(path) for path in step.bins), _REAL % ("c", "c")))


def _remote_words(step: Step) -> str:
    """The words of a step's command on a lease or a Mac: `"$B"` for a step with `bins` (see `_pick_script`), then its other arguments."""
    words = [_arg_word(a) for a in step.argv]
    if step.bins:
        words[0] = '"$B"'
    return " ".join(words)


def plan(project: Project, manager: Optional[Manager] = None, store_root: str = "", build_vars: Sequence[Tuple[str, str]] = ()) -> List[Step]:
    """The steps of an Android build. `build_vars` (`--build-var`) join the environment of the bundling steps, `expo prebuild` and Gradle, and not of the install step (nor of Flutter's, which reads none)."""
    release = android_variant(project.framework) == "release"
    gradle = ("./gradlew",) + (GRADLE_RELEASE_ARGS if release else GRADLE_ARGS)
    install = install_step(manager, project, store_root, TIMEOUTS["install"])
    if project.framework == "flutter":
        return [Step("flutter build apk", FLUTTER + ("build", "apk", "--debug"), project.rel, TIMEOUTS["flutter build apk"], FLUTTER_ENV)]
    assert project.gradle_rel is not None
    name = "gradle assembleRelease" if release else "gradle assembleDebug"
    build = Step(name, gradle, project.gradle_rel, TIMEOUTS[name], tuple(build_vars))
    if project.framework == "expo":
        prebuild = prebuild_step("android", project, manager, TIMEOUTS["expo prebuild"], build_vars)
        return [install, prebuild, build]
    if project.framework == "react-native":
        return [install, build]
    return [build]


# ---------------------------------------------------------------- the SDK parts a React Native build asks for

RN_CATALOG = "node_modules/react-native/gradle/libs.versions.toml"        # the version catalogue Expo and React Native builds read (`compileSdk`, `buildTools`, `ndkVersion`), present after `npm ci`
CMAKE_FOR_NDK = "cmake;3.22.1"                                              # React Native's native build asks for this CMake wherever it asks for an NDK
PARTS_ENTRY = "android-build"
PARTS_TIMEOUT_S = 3600.0
_CATALOG_RE = re.compile(r'^(compileSdk|buildTools|ndkVersion)\s*=\s*"([0-9][0-9.]*)"\s*$', re.M)


def sdk_asks(catalog: str) -> List[str]:
    """The sdkmanager paths of the parts a build asks for, from the text of the version catalogue: the platform of `compileSdk`, `build-tools;<buildTools>`, `ndk;<ndkVersion>` and, with an NDK,
    CMake. An empty list for a text with none of them (a build that names its own is not judged here)."""
    found = dict(_CATALOG_RE.findall(catalog))
    asks: List[str] = []
    if "compileSdk" in found:
        asks.append("platforms;android-%s" % found["compileSdk"])
    if "buildTools" in found:
        asks.append("build-tools;%s" % found["buildTools"])
    if "ndkVersion" in found:
        asks += ["ndk;%s" % found["ndkVersion"], CMAKE_FOR_NDK]
    return asks


def _plain_platform(path: str) -> str:
    return re.sub(r"^(platforms;android-[0-9]+)\.0$", r"\1", path)


def pinned_parts(asks: Sequence[str], lock: dict) -> Tuple[Dict[str, Tuple[str, str]], List[str]]:
    """`({ask: (lock entry, package name)}, asks that no entry pins)`: the packages of `android-sdk` and `android-build` that answer each ask (a platform `37.0` answers `android-37`)."""
    table: Dict[str, Tuple[str, str]] = {}
    for entry_name in ("android-sdk", PARTS_ENTRY):
        for name, spec in ((lock["tools"].get(entry_name) or {}).get("packages") or {}).items():
            table[_plain_platform(spec["path"])] = (entry_name, name)
    pinned = {ask: table[_plain_platform(ask)] for ask in asks if _plain_platform(ask) in table}
    return pinned, [ask for ask in asks if ask not in pinned]


def parts_script(paths_: Sequence[str]) -> str:
    """The shell text that echoes each sdkmanager path whose folder under `$ANDROID_HOME` holds a `source.properties`."""
    return "for p in %s; do d=$(echo \"$p\" | tr ';' '/'); test -f \"$ANDROID_HOME/$d/source.properties\" && echo \"$p\"; done; true" % " ".join(shlex.quote(p) for p in paths_)


def real_path(ask: str, pinned: Dict[str, Tuple[str, str]], lock: dict) -> str:
    """The folder path the lock gives a pinned ask (`platforms;android-37` is `platforms;android-37.0` on disk): what `provision.py` makes and what AGP looks for."""
    entry, name = pinned[ask]
    return lock["tools"][entry]["packages"][name]["path"]


def parts_message(missing: Sequence[str], command: str) -> str:
    return ("the build asks for SDK parts that are not installed here and that the lock pins (%s): install them with the human's agreement to the Android SDK terms, "
            "`%s`, or run this command again with --install-sdk-parts" % (", ".join(missing), command))


# ---------------------------------------------------------------- the preflight

@dataclass
class Row:
    name: str
    status: str                                    # ok, WARN or FAIL
    detail: str

    def line(self) -> str:
        return "%-4s %s: %s" % (self.status, self.name, self.detail)


def render(rows: Sequence[Row]) -> str:
    return "".join(row.line() + "\n" for row in rows)


def assemble(project: Optional[Project], project_error: str, facts: Mapping[str, Any], *, who: Mapping[str, str], remote: bool, sdk_number: Optional[int],
             aapt2_error: str, wrapper_text: Optional[str], manager_rows: Sequence[Row] = ()) -> List[Row]:
    """The preflight rows, from the facts of the machine that builds (`local_facts` or `Lease.facts`). `who` says whose each tool is (`sdk`, `jdk`, `node`: user or pinned)."""
    where = "on the lease" if remote else "here"
    rows: List[Row] = []
    rows.append(Row("project", "ok", "%s project" % project.framework) if project is not None else Row("project", "FAIL", project_error))
    if not facts["sdkmanager"]:
        rows.append(Row("android sdk", "FAIL", "the SDK %s (%s) has no cmdline-tools/latest/bin/sdkmanager (it is only looked for, never run)%s"
                        % (where, who["sdk"], "" if who["sdk"] == "user" else ": provision.py install --tool android-sdk")))
    else:
        rows.append(Row("android sdk", "ok", "%s SDK: ANDROID_HOME holds cmdline-tools/latest/bin/sdkmanager" % who["sdk"]))
    note = who.get("jdk_note", "")
    if facts["java"] != 17:
        rows.append(Row("jdk", "FAIL", "no JDK 17 %s%s: provision.py install --tool temurin-jdk --yes" % (where, " (%s)" % note if note else "")))
    else:
        rows.append(Row("jdk", "ok", "JDK 17, %s%s" % (who["jdk"], " (%s, so the pinned JDK 17 is used)" % note if note else "")))
    platforms = facts["platforms"]
    if sdk_number is not None:
        rows.append(Row("platform", "ok", "platform android-%d is installed" % sdk_number) if sdk_number in platforms
                    else Row("platform", "FAIL", "platform android-%d (the project's compileSdk) is not installed %s" % (sdk_number, where)))
    else:
        rows.append(Row("platform", "ok", "a platform is installed (the project's compileSdk is not a plain number)") if platforms
                    else Row("platform", "FAIL", "no SDK platform is installed %s (the pinned one is platform-35: provision.py install --tool android-sdk --packages platform-35)" % where))
    rows.append(Row("aapt2", "FAIL", aapt2_error) if aapt2_error else Row("aapt2", "ok", "the build-tools of the SDK in use have an aapt2 on this machine"))
    rows.append(Row("licences", "ok", "licenses/android-sdk-license is on file") if facts["licences"] else
                Row("licences", "WARN", "no licenses/android-sdk-license %s: the pinned install writes none on purpose and this tool never accepts one; "
                                        "if Gradle refuses the build for a licence, accept it yourself" % where))
    if project is not None and project.framework in ("expo", "react-native"):
        rows.append(Row("node", "ok", "node and npm, %s" % who["node"]) if facts["node"] else
                    Row("node", "FAIL", "node and npm are not available %s (provision.py install --tool node --yes)" % where))
        rows.extend(manager_rows)
    if project is not None and project.framework == "flutter":
        rows.append(Row("flutter", "ok", "flutter is on PATH") if facts["flutter"] else
                    Row("flutter", "FAIL", "flutter is not available %s: it is not pinned, install it yourself, or pass an APK with --apk" % where))
    free = facts["free"]
    rows.append(Row("free disk", "ok", "%.1f GiB free" % (free / 1024 ** 3)) if free >= MIN_FREE_BYTES else
                Row("free disk", "FAIL", "%.1f GiB free %s, at least %d GiB is needed" % (free / 1024 ** 3, where, MIN_FREE_BYTES // 1024 ** 3)))
    if project is not None:
        if wrapper_text is None:
            rows.append(Row("gradle wrapper", "ok", "no gradle-wrapper.properties to read before the build (an Expo prebuild makes it): it is checked again right before Gradle runs"))
        else:
            message = wrapper_warning(wrapper_text)
            rows.append(Row("gradle wrapper", "WARN", message) if message else Row("gradle wrapper", "ok", "distributionSha256Sum is set"))
    return rows


def local_facts(tc: Toolchain, env: Mapping[str, str], work_parent: str) -> Dict[str, Any]:
    home = tc.android_home
    java: Optional[int] = None
    if env.get("JAVA_HOME"):
        java = jdk_major(Path(env["JAVA_HOME"]))
        if java is None and tc.jdk == "pinned" and (Path(env["JAVA_HOME"]) / "bin" / "java").is_file():
            java = 17                                                 # the pinned JDK is 17 by the lock, whatever its release file says
    try:
        platforms = {int(m.group(1)) for m in (_PLATFORM_RE.fullmatch(n) for n in os.listdir(str(home / "platforms"))) if m}
    except OSError:
        platforms = set()
    licence = home / "licenses" / "android-sdk-license"
    node_text = ""
    if tc.node != "none":                                             # the Node that the build steps will use (the user's on PATH, else the pinned one: `env` has its folder first)
        try:
            code, out, _err = RUNNER(["node", "--version"], env=dict(env), cwd=work_parent, timeout=SHORT_TIMEOUT_S)
            node_text = out if code == 0 else ""
        except (OSError, ValueError):
            node_text = ""
    return {"sdkmanager": (home / "cmdline-tools/latest/bin/sdkmanager").is_file(), "java": java, "platforms": platforms,
            "licences": licence.is_file() and licence.stat().st_size > 0, "free": FREE(work_parent), "node": tc.node != "none", "node_version": node_text,
            "flutter": WHICH("flutter", path=env.get("PATH", "")) is not None}


# ---------------------------------------------------------------- the lease

def _home_word(path: str) -> str:
    """`path` (with the stand-in home folder of `kvm`) as a shell word that the remote shell fills in."""
    return '"$HOME"'.join(shlex.quote(piece) if piece else "" for piece in path.split(kvm.HOME_MARK))


def _arg_word(arg: str) -> str:
    """One word of a remote command line: a path that starts at the login's home (`kvm.HOME_MARK`) is filled in by the remote shell, anything else is quoted."""
    return _home_word(arg) if kvm.HOME_MARK in arg else shlex.quote(arg)


def _manager_dir_of(name: str, lock: dict) -> str:
    """The `node_modules/.bin` of a pinned manager on a lease or a Mac, as a path under `kvm.HOME_MARK` (where `provision.py install` put it for the login)."""
    return str(provision.install_dir(name, lock, {"HOME": kvm.HOME_MARK}) / "node_modules" / ".bin")


class Lease:
    """A prepared lease that builds: every command goes through `kvm`, and every text that comes back is masked by the lease's host, address and login."""

    def __init__(self, root: Path, run_id: str, lease_id: str, environ: Mapping[str, str], lock: dict) -> None:
        self.rdir = remote_dir(run_id)
        record = lease.get_record(root, lease_id, need_server=True)
        self.host = kvm.host_from_lease(root, run_id, lease_id, environ)
        self.secrets = [str(record.get("ip")), str(record.get("ssh_user")), str(self.host.target)]
        self.environ, self.lock, self.id = environ, lock, lease_id
        self.manager_bin: Optional[str] = None                            # the pinned manager's `node_modules/.bin` (under `kvm.HOME_MARK`), on `PATH` for the build steps alone
        self.shipped = False                                              # set before the copy starts: from then on a folder may exist on the lease
        try:
            node = provision.release_target("node", lock, {"HOME": kvm.HOME_MARK}, kvm.REMOTE_PLATFORM) / "bin"
            self.prefix = "export PATH=%s:\"$PATH\"; " % _home_word(str(node))
        except (provision.NotInstalled, ValueError, KeyError):
            self.prefix = ""

    def mask(self, text: str) -> str:
        return mask_lease(text, self.secrets)

    def run(self, script: str, timeout: float) -> Tuple[int, str]:
        code, out = kvm.remote(self.host, self.lock, self.prefix + script, timeout, environ=self.environ)
        return code, self.mask(out)

    @property
    def store_root(self) -> str:
        """Where a manager's store or cache goes: a folder beside the build folder (never inside the copy of the project), removed with it."""
        return kvm.HOME_MARK + "/" + self.rdir + "-pm"

    def has_manager(self, manager: "Manager") -> bool:
        """Whether the chosen pin's executable is on the lease (`prepare` installs every pin of the surface)."""
        code, _out = self.run('test -x %s/%s' % (_home_word(_manager_dir_of(manager.tool, self.lock)), shlex.quote(manager.name)), SHORT_TIMEOUT_S + 30)
        return code == 0

    def use_manager(self, manager: Optional["Manager"]) -> None:
        self.manager_bin = _manager_dir_of(manager.tool, self.lock) if manager is not None and manager.tool else None

    def env(self) -> Dict[str, str]:
        return kvm.ssh_env(self.environ)

    def facts(self) -> Dict[str, Any]:
        script = ('echo "sdkmanager=$(test -x "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" && echo 1 || echo 0)"; '
                  'echo "java=$("$JAVA_HOME/bin/java" -version 2>&1 | head -n 1)"; '
                  'echo "platforms=$(ls "$ANDROID_HOME/platforms" 2>/dev/null | tr \'\\n\' \' \')"; '
                  'echo "licences=$(test -s "$ANDROID_HOME/licenses/android-sdk-license" && echo 1 || echo 0)"; '
                  'echo "free_kb=$(df -Pk "$HOME" | awk \'NR==2 {print $4}\')"; '
                  'echo "node=$(command -v node >/dev/null 2>&1 && command -v npm >/dev/null 2>&1 && echo 1 || echo 0)"; '
                  'echo "node_version=$(node --version 2>/dev/null | head -n 1)"; '
                  'echo "flutter=$(command -v flutter >/dev/null 2>&1 && echo 1 || echo 0)"')
        code, out = self.run(script, SHORT_TIMEOUT_S + 30)
        if code != 0:
            raise kvm.ssh_failure("the preflight check", code)
        found = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        try:
            free_kb = int(found.get("free_kb", "0").strip())
        except ValueError:
            free_kb = 0
        return {"sdkmanager": found.get("sdkmanager", "0").strip() == "1", "java": java_major(found.get("java", "")),
                "platforms": {int(n) for n in _PLATFORM_RE.findall(found.get("platforms", ""))}, "licences": found.get("licences", "0").strip() == "1",
                "free": free_kb * 1024, "node": found.get("node", "0").strip() == "1", "node_version": found.get("node_version", "").strip(),
                "flutter": found.get("flutter", "0").strip() == "1"}

    def ship(self, root: Path) -> None:
        self.shipped = True
        d = "$HOME/" + self.rdir
        script = ('rm -rf -- "%s" && mkdir -m 0700 -- "%s" && tar -x --no-same-owner -C "%s" && rm -rf -- "%s/.deep-qa" && test ! -e "%s/.deep-qa"' % (d, d, d, d, d))
        code, message = PIPE(["git", "-c", "core.fsmonitor=false", "archive", "HEAD"], self.host.command(script), self.env(), str(root), COPY_TIMEOUT_S)
        if code != 0:
            raise Stop(124 if code == 124 else 4, "copying the project to the lease failed: %s" % self.mask(message))

    def step_script(self, step: Step) -> str:
        words = " ".join(shlex.quote("%s=%s" % item) for item in list(ADDED_ENV.items()) + list(step.env))
        path = '"$PATH"' if self.manager_bin is None else '%s:"$PATH"' % _home_word(self.manager_bin)
        inner = ('env -i HOME="$HOME" PATH=%s JAVA_HOME="$JAVA_HOME" ANDROID_HOME="$ANDROID_HOME" %s %s' % (path, words, _remote_words(step)))
        return ('D="$HOME"/%s; L="$HOME"/%s.log; cd "$D"/%s || exit 97; %stimeout -k 10 %d %s > "$L" 2>&1; c=$?; tail -c %d "$L"; exit $c'
                % (self.rdir, self.rdir, shlex.quote(step.cwd), _pick_script(step), int(step.timeout), inner, LOG_TAIL_BYTES))

    def apk_names(self, folder: str, pattern: str) -> List[str]:
        script = ('cd "$HOME"/%s/%s 2>/dev/null || exit 0; for f in %s; do if [ -f "$f" ] && [ ! -L "$f" ]; then echo "$f"; fi; done'
                  % (self.rdir, shlex.quote(folder), pattern))
        code, out = self.run(script, SHORT_TIMEOUT_S + 30)
        if code != 0:
            raise kvm.ssh_failure("looking for the APK", code)
        return [line for line in out.splitlines() if _NAME_RE.fullmatch(line)]

    def sha256(self, folder: str, name: str) -> str:
        code, out = self.run('cd "$HOME"/%s/%s && sha256sum -- %s' % (self.rdir, shlex.quote(folder), shlex.quote(name)), SHORT_TIMEOUT_S + 30)
        found = out.split()[:1]
        if code != 0 or not found or _SHA_RE.fullmatch(found[0]) is None:
            raise kvm.ssh_failure("the checksum of the APK", code)
        return found[0]

    def fetch(self, folder: str, name: str, dest: Path) -> None:
        script = 'cd "$HOME"/%s/%s && head -c %d -- %s' % (self.rdir, shlex.quote(folder), APK_LIMIT + 1, shlex.quote(name))
        code = FETCH(self.host.command(script), dest, self.env(), FETCH_TIMEOUT_S)
        if code != 0:
            raise Stop(124 if code == 124 else 4, "fetching the APK from the lease failed (exit %d)" % code)
        if dest.stat().st_size > APK_LIMIT:
            raise Stop(4, "the APK is larger than %d bytes" % APK_LIMIT)

    def text(self, relative: str) -> str:
        code, out = self.run('head -c 20000 -- "$HOME"/%s/%s 2>/dev/null' % (self.rdir, shlex.quote(relative)), SHORT_TIMEOUT_S + 30)
        return out if code == 0 else ""

    def _in_folder(self, folder: str) -> str:
        """The start of a script that works in `folder` of the copy: it must exist, and once its links are resolved still be inside the copy."""
        return ('D="$HOME"/%s; cd "$D"/%s || exit 97; R="$(cd "$D" && pwd -P)"; case "$(pwd -P)/" in "$R"/*) ;; *) exit 99;; esac; ' % (self.rdir, shlex.quote(folder)))

    def read_manifest(self, folder: str) -> str:
        """The text of `AndroidManifest.xml` in `folder` of the copy on the lease (a plain file, at most `manifest_patch.LIMIT` bytes), as the lease sent it. PatchRefused when there is none, it is a link,
        the folder is not inside the copy or the file is too large."""
        script = self._in_folder(folder) + ('test -f %s && test ! -L %s || exit 98; head -c %d -- %s' % (manifest_patch.MANIFEST, manifest_patch.MANIFEST, manifest_patch.LIMIT + 1, manifest_patch.MANIFEST))
        code, out = kvm.remote(self.host, self.lock, self.prefix + script, SHORT_TIMEOUT_S + 30, environ=self.environ)
        reasons = {97: "the app's manifest folder (%s) is not in the copy on the lease" % folder, 98: "there is no plain %s in the copy on the lease (missing, or a link)" % manifest_patch.MANIFEST,
                   99: "the app's manifest folder (%s) leaves the copy on the lease" % folder}
        if code in reasons:
            raise manifest_patch.PatchRefused(reasons[code])
        if code != 0:
            raise kvm.ssh_failure("reading the manifest", code)
        if len(out.encode("utf-8")) > manifest_patch.LIMIT:
            raise manifest_patch.PatchRefused("%s is larger than %d bytes" % (manifest_patch.MANIFEST, manifest_patch.LIMIT))
        return out

    def patch_manifest(self, folder: str, hosts: Sequence[str]) -> None:
        """`manifest_patch` on the lease: the manifest is read, patched here (the same text edit, the same refusals) and written back, with the config file, by a script that stays inside the copy,
        follows no link and never overwrites the config file. A failed write removes the config file again."""
        config = manifest_patch.config_xml(hosts)
        patched = manifest_patch.patch_text(self.read_manifest(folder))
        target = "res/xml/" + manifest_patch.CONFIG_NAME + ".xml"
        guard = self._in_folder(folder) + 'test ! -L res && test ! -L res/xml || exit 99; '
        make = guard + ('mkdir -p res/xml || exit 96; set -C; test ! -e %s && test ! -L %s || exit 95; cat > %s' % (target, target, target))      # noclobber: an existing file is never written; 96 is a folder that could not be made
        code, _out = kvm.remote(self.host, self.lock, self.prefix + make, SHORT_TIMEOUT_S + 30, input=config, environ=self.environ)
        if code == 95:
            raise manifest_patch.PatchRefused("%s exists already on the lease: this tool never overwrites it" % target)
        if code == 96:
            raise manifest_patch.PatchRefused("res/xml could not be made in the copy on the lease")
        if code in (97, 99):
            raise manifest_patch.PatchRefused("the app's manifest folder is not inside the copy on the lease, or holds a link")
        if code != 0:
            raise kvm.ssh_failure("writing the network security config", code)
        temp = "." + manifest_patch.MANIFEST + ".deepqa"
        swap = self._in_folder(folder) + ('test -f %s && test ! -L %s || exit 99; test ! -e %s && test ! -L %s || exit 94; set -C; cat > %s && chmod --reference=%s %s && mv -f -- %s %s'
                                          % (manifest_patch.MANIFEST, manifest_patch.MANIFEST, temp, temp, temp, manifest_patch.MANIFEST, temp, temp, manifest_patch.MANIFEST))
        code, _out = kvm.remote(self.host, self.lock, self.prefix + swap, SHORT_TIMEOUT_S + 30, input=patched, environ=self.environ)
        if code != 0:
            cleanup = 'rm -f -- %s' % target + ('' if code in (94, 99) else ' .%s.deepqa' % manifest_patch.MANIFEST)       # 94 and 99 come before the check of the temporary name: it may have been there before, and is not ours to remove
            kvm.remote(self.host, self.lock, self.prefix + self._in_folder(folder) + cleanup, SHORT_TIMEOUT_S + 30, environ=self.environ)
            if code == 94:
                raise manifest_patch.PatchRefused(".%s.deepqa exists already on the lease: this tool never writes through an existing name" % manifest_patch.MANIFEST)
            raise kvm.ssh_failure("writing the patched manifest", code)

    def parts_present(self, paths_: Sequence[str]) -> List[str]:
        """The sdkmanager paths (of `paths_`: the lock's own, `platforms;android-37.0`, not the ask) whose folder on the lease holds a `source.properties`."""
        code, out = self.run(parts_script(paths_), SHORT_TIMEOUT_S + 30)
        if code != 0:
            raise kvm.ssh_failure("looking for the SDK parts", code)
        return [line.strip() for line in out.splitlines() if line.strip() in paths_]

    def install_parts(self, names: Sequence[str]) -> None:
        script = 'cd "$HOME"/%s/deep-qa/scripts && python3 -B provision.py install --tool %s --packages %s --yes' % (REMOTE_PLUGIN, PARTS_ENTRY, ",".join(names))
        code, out = self.run(script, PARTS_TIMEOUT_S)
        if code != 0:
            raise Stop(4, "installing the SDK parts on the lease failed (exit %d): %s" % (code, clean_tail(out)))

    def flutter_version(self) -> Optional[str]:
        code, out = self.run("%s %s --version --machine 2>/dev/null" % (" ".join("%s=%s" % item for item in FLUTTER_ENV), " ".join(FLUTTER)), SHORT_TIMEOUT_S + 30)
        return _flutter_version(out) if code == 0 else None

    def remove(self) -> None:
        code, _out = self.run('rm -rf -- "$HOME"/%s "$HOME"/%s.log "$HOME"/%s-pm' % (self.rdir, self.rdir, self.rdir), SHORT_TIMEOUT_S + 30)
        if code != 0:
            cmdkit.warn("the build folder on the lease could not be removed (exit %d): it goes with the lease" % code)


def _flutter_version(text: str) -> Optional[str]:
    try:
        found = json.loads(text)
    except ValueError:
        return None
    version = found.get("frameworkVersion") if isinstance(found, dict) else None
    return version if isinstance(version, str) and re.fullmatch(r"[0-9A-Za-z.+-]{1,40}", version) else None


# ---------------------------------------------------------------- one command's context

@dataclass
class Context:
    root: Path
    run_id: str
    package: str
    environ: Mapping[str, str]
    lock: dict
    tc: Toolchain
    env: Dict[str, str]
    lease_id: Optional[str] = None
    machine: Optional[Lease] = None
    install_parts: bool = False
    manager: Optional["Manager"] = None                                    # the package manager of the app, set by `collect_rows` (None until then, and for a project with no JavaScript packages)
    build_vars: Tuple[Tuple[str, str], ...] = ()                           # `--build-var`: the public variables of the bundling steps (`parse_build_vars`)
    cleartext_hosts: Tuple[str, ...] = ()                                  # `--cleartext-sandbox`: the loopback hosts to allow (empty: no patch)
    pushed_sha: Optional[str] = None                                       # set when the project is the copy that `remote.py push` made (`use_pushed_copy`): the commit it was pushed from; the copy's files are built, no git is asked
    test_patches: List[str] = field(default_factory=list)                  # the patches made to the copy of the build, by name (`build.json`'s `test_patches`)
    ran_steps: List[Dict[str, Any]] = field(default_factory=list)          # the iOS steps that ran on the Mac, in order: `{"name", "argv"}` (`run_step`), the recipe `ios-build.json` keeps
    warnings: List[str] = field(default_factory=list)

    @property
    def where(self) -> str:
        return "lease:" + self.lease_id if self.lease_id else "local"

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)


def resolve_app(root: Path, run_id: str, choice: Optional[str]) -> str:
    """The package of the scope's Android app. A device of this run decides (`--app` may only repeat it); without one, the scope's single Android target or `--app`. Strict: an iOS target
    is never an Android app, whatever its id, and the device of an iOS run is not an Android device (`resolve_flow_app` is the one that reads both)."""
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None:
        return devstate.android_app(root, choice)
    if dev.backend == "mac-ssh":
        raise Stop(4, "this run's device is an iOS simulator: an Android build and the Android commands need an Android device (device.py down, then up with an Android backend)")
    if choice is not None and devstate.android_app(root, choice) != dev.app:
        raise Stop(2, "--app names another app than the device of this run: run device.py down first")
    return dev.app


def resolve_flow_app(root: Path, run_id: str) -> str:
    """The app a flow is checked against (`maestro_cmd.py check`): the device's app, whatever the platform; without a device, the scope's one Android app, and only when the scope has no Android
    app target at all, its one iOS app (a flow is checked before a simulator is up). Nothing else reads an iOS target through this."""
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is not None:
        return dev.app
    if any(t.kind == "app" and t.platform in (None, "android") for t in cmdkit.need_scope(root).targets):
        return devstate.android_app(root, None)
    return devstate.ios_app(root, None)


def parse_where(value: Optional[str], apk: Optional[str] = None) -> Optional[str]:
    """None for a build here, the lease id for `lease:ID`; Stop 2 for anything else, or for a place named together with `--apk`."""
    if value is not None and apk is not None:
        raise Stop(2, "--apk skips the build: it takes no --where")
    if value in (None, "local"):
        return None
    if value.startswith("lease:") and devstate.LEASE_ID_RE.fullmatch(value[len("lease:"):]):
        return value[len("lease:"):]
    raise Stop(2, "--where is local or lease:ID")


def _context(root: Path, run_id: str, package: str, environ: Mapping[str, str], lease_id: Optional[str]) -> Context:
    lock = cmdkit.lock_or_stop()
    tc = toolchain(environ, lock)
    env = build_env(environ, tc)
    ctx = Context(root, run_id, package, environ, lock, tc, env, lease_id)
    if lease_id is not None:
        ctx.machine = Lease(root, run_id, lease_id, environ, lock)
    return ctx


def _git(ctx: Context, *args: str) -> Tuple[int, str]:
    code, out, _err = RUNNER(["git", "-c", "core.fsmonitor=false", *args], env=dict(ctx.env), cwd=str(ctx.root), timeout=SHORT_TIMEOUT_S)
    return code, out


def is_dirty(ctx: Context) -> bool:
    """True when `git status --porcelain` lists anything but `.deep-qa`."""
    code, out = _git(ctx, "status", "--porcelain", "--", ".", ":(exclude).deep-qa")
    if code != 0:
        raise Stop(4, "git could not read the project's state")
    return bool(out.strip())


def has_commit(ctx: Context) -> bool:
    return _git(ctx, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")[0] == 0


def use_pushed_copy(ctx: Context) -> None:
    """Build the files of the folder, with no git, when it is the copy of a remote session (`lease.pushed_copy_sha`: the evidence `push` wrote beside it, never a file inside it). Not for `--where lease:ID`,
    which ships `git archive HEAD` from a work tree, nor for any other folder: those keep asking git."""
    if ctx.lease_id is None:
        ctx.pushed_sha = lease.pushed_copy_sha(ctx.root)


def copy_file(root: Path, rel: str) -> Optional[Path]:
    """The regular file `rel` of a pushed copy, with no link on the way to it and none at the end (what `git show HEAD:./rel` reads of a commit); None when it is not one."""
    here = root
    parts = [part for part in rel.split("/") if part not in ("", ".")]
    for index, part in enumerate(parts):
        if part == "..":
            return None
        here = here / part
        try:
            mode = os.lstat(str(here)).st_mode
        except (OSError, ValueError):
            return None
        if not (stat.S_ISDIR(mode) if index < len(parts) - 1 else stat.S_ISREG(mode)):
            return None
    return here if parts else None


def head_text(ctx: Context, rel: str) -> str:
    """A file as the commit that is built has it (`git show HEAD:./<path>`, relative to the project folder); empty when it is not there. In a pushed copy: the file of the copy."""
    if ctx.pushed_sha is not None:
        path = copy_file(ctx.root, rel)
        try:
            return importkit.read_plain(path, 200_000, truncate=True).decode("utf-8", "replace") if path is not None else ""
        except importkit.Skip:
            return ""
    code, out = _git(ctx, "show", "HEAD:./" + rel)
    return out[:200_000] if code == 0 else ""


def head_has(ctx: Context, rel: str) -> bool:
    if ctx.pushed_sha is not None:
        return copy_file(ctx.root, rel) is not None
    return _git(ctx, "cat-file", "-e", "HEAD:./" + rel)[0] == 0


def work_parent(environ: Mapping[str, str]) -> str:
    folder = environ.get("TMPDIR") or tempfile.gettempdir()
    return folder if os.path.isdir(folder) else tempfile.gettempdir()


def collect_rows(ctx: Context) -> Tuple[List[Row], Optional[Project], Optional[int]]:
    """The preflight rows, the project and the compileSdk the rows were made for."""
    project: Optional[Project] = None
    error = ""
    if ctx.pushed_sha is None and not has_commit(ctx):
        error = "the project is not a git repository with a commit: commit it (the build is of `git archive HEAD`), or build the APK yourself and pass it with --apk"
    else:
        try:
            project = find_project(ctx.root, ctx.package, lambda rel: head_has(ctx, rel))
        except Stop as exc:
            error = exc.message
    sdk_number: Optional[int] = None
    wrapper_text: Optional[str] = None
    if project is not None:                                              # the commit that is built is what is read, not the working tree
        for rel in project.sdk_files():
            sdk_number = compile_sdk(head_text(ctx, rel))
            if sdk_number is not None:
                break
        if project.framework != "expo":
            wrapper_text = head_text(ctx, _join(project.wrapper_dirs()[0], WRAPPER_FILE)) or None
    aapt2_error = ""
    try:
        need_aapt2(ctx.tc)
    except Stop as exc:
        aapt2_error = exc.message
    facts = ctx.machine.facts() if ctx.machine is not None else local_facts(ctx.tc, ctx.env, work_parent(ctx.environ))
    who = {"sdk": "pinned", "jdk": "pinned", "node": "pinned"} if ctx.machine is not None else {"sdk": ctx.tc.sdk, "jdk": ctx.tc.jdk, "node": ctx.tc.node,
                                                                                             "jdk_note": ctx.tc.jdk_note}
    rows_of_manager: List[Row] = []
    ctx.manager = None
    if project is not None and project.framework in JS_FRAMEWORKS:                     # the packages of the app are installed by its own lockfile, the commit's
        ctx.manager, rows_of_manager = resolve_manager(ctx, project, APK_YOURSELF,
                                                       (lambda manager: ctx.machine.has_manager(manager)) if ctx.machine is not None else
                                                       (lambda manager: manager_installed_here(manager, ctx.lock, ctx.environ)),
                                                       "on the lease" if ctx.machine is not None else "here", str(facts.get("node_version") or ""))
    rows = assemble(project, error, facts, who=who, remote=ctx.machine is not None, sdk_number=sdk_number, aapt2_error=aapt2_error, wrapper_text=wrapper_text,
                    manager_rows=rows_of_manager)
    return rows, project, sdk_number


# ---------------------------------------------------------------- the build

@contextlib.contextmanager
def scratch(environ: Mapping[str, str]) -> Iterator[Path]:
    """A new mode-0700 folder outside the project, removed afterwards, whatever happens."""
    folder = Path(tempfile.mkdtemp(prefix="deepqa-build-", dir=work_parent(environ)))
    try:
        yield folder
    finally:
        shutil.rmtree(str(folder), ignore_errors=True)


def step_failure(step: Step, code: int, tail: str, root: Path, elapsed: float) -> Stop:
    """The Stop of a failed step: its name, its exit code and the tail of its log (text from a lease is masked already, by `Lease.run`). The clock decides what a
    death by signal was: a step that ran its whole time limit timed out (124, whatever its code, 137 after the kill included); a step that died before it
    (137 or any other 128+n, an out-of-memory kill) was killed, exit 4."""
    shown = secrets_scrub.scrub(tail, root).rstrip()
    if elapsed >= step.timeout:
        head, exit_code = "step %s ran past its time limit of %d minutes (exit 124)" % (step.name, int(step.timeout // 60)), 124
    elif 128 < code < 255:
        head, exit_code = "step %s was killed (out of memory or stopped) (exit %d)" % (step.name, code), 4
    else:
        head, exit_code = "step %s failed (exit %d)" % (step.name, code), 4
    return Stop(exit_code, head + ("\n" + shown if shown else ""))


def one_apk(names: Sequence[str], variant: str = "debug") -> str:
    """The one APK a build left. A `release` APK that Gradle did not sign (`app-release-unsigned.apk`, the project's release build type names a keystore this machine does not have) cannot be installed: Stop 4."""
    if len(names) != 1:
        raise Stop(4, "the build left %s: exactly one %s APK is expected" % ("no APK" if not names else "%d APKs" % len(names), variant))
    if variant == "release" and "unsigned" in names[0].lower():
        raise Stop(4, "the release build left an unsigned APK (%s): this project's release build type uses a signing configuration of its own, which a build here does not have. Build the APK "
                      "yourself (a release or debug variant, signed) and pass it with --apk" % plain_text(names[0], 80))
    return names[0]


def ensure_parts(ctx: Context, catalog: str) -> None:
    """Before Gradle: the parts the project's version catalogue asks for are installed here (or on the lease), the pinned ones named when they are missing and installed when the human
    agreed (`--install-sdk-parts`); an ask that no lock entry pins stops the build with its name."""
    asks = sdk_asks(catalog)
    if not asks:
        return
    pinned, unpinned = pinned_parts(asks, ctx.lock)
    if unpinned:
        raise Stop(4, "the build asks for SDK parts the lock does not pin: %s (gradle may not download them: sdkDownload is off)" % ", ".join(unpinned))
    real = {ask: real_path(ask, pinned, ctx.lock) for ask in pinned}
    if ctx.machine is not None:
        found = set(ctx.machine.parts_present(list(real.values())))
        have = {ask for ask in pinned if real[ask] in found}
    else:
        home = ctx.tc.android_home
        have = {ask for ask in pinned if (home.joinpath(*real[ask].split(";")) / "source.properties").is_file()}
    missing = [ask for ask in pinned if ask not in have]
    if not missing:
        return
    entries = {pinned[ask][0] for ask in missing}
    names = [pinned[ask][1] for ask in missing if pinned[ask][0] == PARTS_ENTRY]
    if entries != {PARTS_ENTRY}:
        raise Stop(4, "the build asks for parts of the pinned SDK that are missing (%s): install android-sdk first (provision.py install --tool android-sdk)" % ", ".join(missing))
    command = "provision.py install --tool %s --packages %s --yes" % (PARTS_ENTRY, ",".join(names))
    if not ctx.install_parts:
        raise Stop(4, parts_message(missing, command))
    ctx.warn("SDK parts installed for this build: %s" % ", ".join(missing))
    if ctx.machine is not None:
        ctx.machine.install_parts(names)
    else:
        code = provision.main(["install", "--tool", PARTS_ENTRY, "--packages", ",".join(names), "--yes"], environ=ctx.environ)
        if code != 0:
            raise Stop(4, "installing the SDK parts failed (exit %d)" % code)


def patch_cleartext(ctx: Context, project: Project, src: Optional[Path]) -> None:
    """The `--cleartext-sandbox` patch of the copy of the build, made once, after the prebuild and right before the step that builds the APK. Stop 4, with nothing written, when `manifest_patch` refuses."""
    folder = manifest_folder(project)
    try:
        if ctx.machine is not None:
            ctx.machine.patch_manifest(folder, ctx.cleartext_hosts)
        else:
            assert src is not None
            target = src / folder
            if not target.is_dir() or not _inside(src, target):
                raise manifest_patch.PatchRefused("the app's manifest folder (%s) is not in the copy of the project" % folder)
            manifest_patch.apply(target, ctx.cleartext_hosts)
    except manifest_patch.PatchRefused as exc:
        raise Stop(4, "--cleartext-sandbox: %s: nothing was patched and no APK was built" % plain_text(str(exc), 400))
    ctx.test_patches.append(CLEARTEXT_PATCH)
    ctx.warn("test patch %s: the copy that was built allows cleartext HTTP to %s (res/xml/%s.xml); the owner's tree is unchanged, and findings about cleartext traffic in this APK come from the patch" %
             (CLEARTEXT_PATCH, ", ".join(ctx.cleartext_hosts), manifest_patch.CONFIG_NAME))


def copy_pushed(root: Path, target: Path) -> None:
    """Copy the files of a pushed copy of the project into `target` (the scratch folder), without its state folder: regular files, folders, and a link only when it stays inside the copy. The tree is
    walked once, each entry looked at with `lstat` and a file opened with `O_NOFOLLOW`; nothing is followed. A link that is absolute, leaves the copy (its target is resolved the way the build would,
    through every link on the way) or goes to the state folder, and anything that is not a file, a folder or a link (a pipe, a socket, a device), is `Stop(4)` with the path in the copy. A copy of more than
    `COPY_MAX_ENTRIES` entries or `COPY_MAX_BYTES` bytes, or one that takes longer than `COPY_TIMEOUT_S`, is `Stop(4)` too (the git path is held to the same time)."""
    real_root = os.path.realpath(str(root))
    began, entries_seen, bytes_seen = CLOCK(), 0, 0
    current = "."
    state = os.path.join(real_root, paths.STATE_DIR)
    stack: List[Tuple[Path, Path, str]] = [(root, target, "")]
    try:
        while stack:
            source, folder, rel = stack.pop()
            current = rel.rstrip("/") or "."
            with os.scandir(str(source)) as listing:
                entries = list(listing)
            for entry in entries:
                if not rel and entry.name == paths.STATE_DIR:
                    continue                                                     # the run's state (scope, roles, secrets of a sandbox) never reaches a build
                here, there, shown = source / entry.name, folder / entry.name, rel + entry.name
                current = shown
                found = entry.stat(follow_symlinks=False)
                mode = found.st_mode
                entries_seen += 1
                bytes_seen += found.st_size if stat.S_ISREG(mode) else 0
                if entries_seen > COPY_MAX_ENTRIES or bytes_seen > COPY_MAX_BYTES or CLOCK() - began > COPY_TIMEOUT_S:
                    raise Stop(4, "the copy of the project is too large or took too long to copy: nothing was built")
                if stat.S_ISLNK(mode):
                    resolved = os.path.realpath(str(here))
                    if os.path.isabs(os.readlink(str(here))) or not (resolved == real_root or resolved.startswith(real_root + os.sep)) or resolved == state or resolved.startswith(state + os.sep):
                        raise Stop(4, "the copy of the project holds a link that leaves the copy of the project (%s): nothing was built; remove it, or build the APK yourself and pass it with --apk"
                                   % plain_text(shown, 120))
                    os.symlink(os.readlink(str(here)), str(there))
                elif stat.S_ISDIR(mode):
                    os.mkdir(str(there), 0o700)
                    stack.append((here, there, shown + "/"))
                elif stat.S_ISREG(mode):
                    fd = os.open(str(here), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
                    with os.fdopen(fd, "rb") as handle:
                        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                            raise Stop(4, "the copy of the project changed while it was copied (%s): nothing was built" % plain_text(shown, 120))
                        with open(str(there), "xb") as out:
                            shutil.copyfileobj(handle, out, 1 << 20)
                    os.chmod(str(there), (mode & 0o777) | 0o600)
                else:
                    raise Stop(4, "the copy of the project holds a file that is not a regular file, a folder or a link (%s): nothing was built" % plain_text(shown, 120))
    except OSError as exc:
        raise Stop(4, "the copy of the project could not be read (%s: %s): nothing was built" % (plain_text(current, 120), os.strerror(exc.errno) if exc.errno else "an I/O error")) from None


def build_locally(ctx: Context, project: Project, work: Path) -> Tuple[Path, Optional[str]]:
    """Extract `git archive HEAD` into the scratch folder (a pushed copy: copy its files), run the steps, and return the one APK they left (and Flutter's version)."""
    src = work / "src"
    src.mkdir(mode=0o700)
    if ctx.pushed_sha is not None:
        copy_pushed(ctx.root, src)
    else:
        code, message = PIPE(["git", "-c", "core.fsmonitor=false", "archive", "HEAD"], ["tar", "-x", "--no-same-owner", "-C", str(src)], ctx.env, str(ctx.root), COPY_TIMEOUT_S)
        if code != 0:
            raise Stop(124 if code == 124 else 4, "copying the project failed: %s" % message)
    _discard(src / ".deep-qa")                                           # before any build step: the state folder never reaches the build
    try:
        left = importkit.present(src / ".deep-qa")                       # `_discard` ignores errors; a folder that is still there, or that cannot be checked, is never built over
    except importkit.Skip:
        left = True
    if left:
        raise Stop(4, "the state folder could not be removed from the copy of the project: nothing was built")
    log = work / "step.log"
    version: Optional[str] = None
    if project.framework == "flutter":
        found = RUNNER(list(FLUTTER) + ["--version", "--machine"], env={**ctx.env, **dict(FLUTTER_ENV)}, cwd=str(src), timeout=SHORT_TIMEOUT_S)
        version = _flutter_version(found[1]) if found[0] == 0 else None
    manager_dir: Optional[Path] = None
    if ctx.manager is not None and ctx.manager.name in PINNED_MANAGERS:
        try:
            manager_dir = manager_bin_dir(ctx.manager, ctx.lock, ctx.environ)
        except (provision.NotInstalled, ValueError, KeyError, OSError):
            raise Stop(4, "%s is not installed here: provision.py install --tool %s --yes" % (ctx.manager.name, ctx.manager.tool or ctx.manager.name))
    step_env = build_env(ctx.environ, ctx.tc, manager_dir)                  # the manager's folder is on PATH for the steps, not for git or aapt2
    for step in plan(project, ctx.manager, str(work), ctx.build_vars):
        cwd = src / step.cwd
        if not cwd.is_dir() or not _inside(src, cwd):
            raise Stop(4, "step %s: its folder is not in the copy of the project" % step.name)
        if ctx.cleartext_hosts and step.name in PATCH_BEFORE and CLEARTEXT_PATCH not in ctx.test_patches:
            patch_cleartext(ctx, project, src)
        if step.name in GRADLE_STEPS:
            message = wrapper_warning(_read_text(cwd / WRAPPER_FILE))
            if message:
                ctx.warn("gradle wrapper: " + message)
            ensure_parts(ctx, _read_inside(src, src / project.rel / RN_CATALOG))
        started = CLOCK()
        argv = pick_bin(step, lambda path: os.path.isfile(str(cwd / path)) and os.access(str(cwd / path), os.X_OK) and _inside(src, cwd / path))
        code = STEP(argv, {**step_env, **dict(step.env)}, str(cwd), step.timeout, log)
        if code != 0:
            raise step_failure(step, code, read_tail(log), ctx.root, CLOCK() - started)
    folder, pattern = project.apk_place()
    found_apks = sorted(glob.glob(os.path.join(glob.escape(str(src / folder)), pattern)))
    chosen = Path(one_apk(found_apks, android_variant(project.framework)))
    if chosen.is_symlink() or not chosen.is_file() or not _inside(src, chosen):
        raise Stop(4, "the build's APK is not a plain file inside the copy of the project")
    return chosen, version


def build_remotely(ctx: Context, project: Project, work: Path) -> Tuple[Path, Optional[str]]:
    machine = ctx.machine
    assert machine is not None
    machine.ship(ctx.root)
    machine.use_manager(ctx.manager)
    for step in plan(project, ctx.manager, machine.store_root, ctx.build_vars):
        if ctx.cleartext_hosts and step.name in PATCH_BEFORE and CLEARTEXT_PATCH not in ctx.test_patches:
            patch_cleartext(ctx, project, None)
        if step.name in GRADLE_STEPS:
            message = wrapper_warning(machine.text(_join(step.cwd, WRAPPER_FILE)))
            if message:
                ctx.warn("gradle wrapper: " + message)
            ensure_parts(ctx, machine.text(_join(project.rel, RN_CATALOG)))
        started = CLOCK()
        code, tail = machine.run(machine.step_script(step), step.timeout + 120)
        if code != 0:
            raise step_failure(step, code, clean_tail(tail), ctx.root, CLOCK() - started)
    folder, pattern = project.apk_place()
    name = one_apk(machine.apk_names(folder, pattern), android_variant(project.framework))
    expected = machine.sha256(folder, name)
    dest = work / "fetched.apk"
    machine.fetch(folder, name, dest)
    if _sha256_file(dest) != expected:
        raise Stop(5, "the APK fetched from the lease does not match the checksum the lease computed: nothing was written")
    return dest, machine.flutter_version() if project.framework == "flutter" else None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(str(path), "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def stage(run_dir: Path, source: Path) -> Tuple[Path, str]:
    """A private copy of `source` in the run's `mobile` folder under a new name, and its sha256 (the package is read from the copy, never from a file that
    may change meanwhile)."""
    folder = run_dir / FOLDER
    try:
        os.mkdir(str(folder), 0o700)
    except FileExistsError:
        pass
    if not stat.S_ISDIR(os.lstat(str(folder)).st_mode):
        raise Stop(5, "runs/<run>/%s is not a plain folder" % FOLDER)
    # The source is opened without following a link (a link put at its place after it was checked) and without blocking on a pipe, and what was opened is
    # checked: a plain file, at most `APK_LIMIT` bytes.
    try:
        src_fd = os.open(str(source), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        raise Stop(4, "the APK cannot be opened as a plain file (a link, or gone)") from None
    try:
        info = os.fstat(src_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > APK_LIMIT:
            raise Stop(4, "the APK is not a plain file of at most %d bytes" % APK_LIMIT)
    except BaseException:
        os.close(src_fd)
        raise
    temp = folder / (".app-%s.tmp" % secrets.token_hex(6))
    digest = hashlib.sha256()
    try:
        fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except BaseException:
        os.close(src_fd)
        raise
    try:
        with os.fdopen(fd, "wb") as out, os.fdopen(src_fd, "rb") as handle:
            src_fd = -1
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
                out.write(block)
    except BaseException:
        if src_fd >= 0:
            os.close(src_fd)
        _discard(temp)
        raise
    return temp, digest.hexdigest()


def finish(ctx: Context, run_dir: Path, source: Path, info: Mapping[str, Any]) -> int:
    """Check the package of `source`, then (only then) write `mobile/app.apk` and `mobile/build.json`, tell the ledger and print the result."""
    temp, sha = stage(run_dir, source)
    try:
        found = package_of(temp, runner=RUNNER, aapt2=need_aapt2(ctx.tc), env=ctx.env)
        if found != ctx.package:
            raise Stop(4, "that APK is of package %s, not of the scope's app %s: nothing was written" % (found, ctx.package))
        result: Dict[str, Any] = {"schema": SCHEMA, "apk": "%s/%s" % (FOLDER, APK_FILE), "sha256": sha, "package": found, "framework": info["framework"],
                                  "where": info["where"], "dirty": info["dirty"], "sdk": info["sdk"], "jdk": info["jdk"], "warnings": list(ctx.warnings)}
        if info.get("node"):
            result["node"] = info["node"]
        if info.get("flutter_version"):
            result["flutter_version"] = info["flutter_version"]
        if info.get("variant"):
            result["variant"] = info["variant"]                      # `release` for Expo and React Native (the JavaScript is embedded), `debug` otherwise; an APK given with --apk has none
        if info.get("manager"):
            result["manager"] = info["manager"]                      # the package manager that installed the app's packages (npm, pnpm or yarn), its pinned version and why that pin: `project-pin` or `fallback`
            for key in ("manager_version", "manager_why", "node_version"):
                if info.get(key):
                    result[key] = info[key]
        if info.get("build_vars"):
            result["build_vars"] = list(info["build_vars"])          # the names of the `--build-var` options, never their values
        if info.get("test_patches"):
            result["test_patches"] = list(info["test_patches"])      # the patches made to the copy that was built (`cleartext-loopback`)
        if info.get("source"):
            result["source"] = info["source"]                        # `pushed-copy`: the files of a remote session's copy were built, no git; `project_sha` is the commit `remote.py push` sent. A git build has neither field
            result["project_sha"] = info["project_sha"]
        os.replace(str(temp), str(run_dir / FOLDER / APK_FILE))
        write_json_atomic(run_dir / FOLDER / RESULT_FILE, result)
    finally:
        _discard(temp)
    cmdkit.ledger_note(ctx.root, ctx.run_id, {"build": "android-debug", "where": result["where"], "framework": result["framework"], "package": found,
                                              "sha256": sha, "dirty": result["dirty"], **{k: result[k] for k in ("build_vars", "test_patches", "source", "project_sha") if k in result}}, surface="android")
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0


# ---------------------------------------------------------------- iOS: the simulator build on a Mac

IOS_SCHEMA = "deep-qa/ios-build@1"
IOS_RESULT_FILE = "ios-build.json"
IPA_FILE = "app.ipa"
IOS_TIMEOUTS = {"install": 1200.0, "expo prebuild": 600.0, "pod install": 1800.0, "xcodebuild": 3600.0, "flutter build ios": 3600.0}
IOS_SIGNING = ("none", "adhoc")                                   # `--signing`: `none` builds unsigned (`CODE_SIGNING_ALLOWED=NO`, the default), `adhoc` signs with identity `-`, which a simulator app that uses the Keychain needs
IOS_ADHOC_SIGNING = ("CODE_SIGNING_ALLOWED=YES", "CODE_SIGN_IDENTITY=-", "CODE_SIGN_STYLE=Manual", "DEVELOPMENT_TEAM=", "PROVISIONING_PROFILE_SPECIFIER=")   # ad hoc: no identity, no team, no profile
IOS_DERIVED = "deepqa-derived"                                   # `-derivedDataPath`, relative to the folder `xcodebuild` runs in
JS_FRAMEWORKS = ("expo", "react-native")                                      # their Debug build loads its JavaScript from a Metro server: a simulator on a Mac that has none shows a red "No script URL provided" screen (live run of 2026-12-12)
FLUTTER_PRODUCTS = "build/ios/iphonesimulator"
IOS_ENV = {"CI": "1", "EXPO_NO_TELEMETRY": "1", "DO_NOT_TRACK": "1", "COCOAPODS_DISABLE_STATS": "true", "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
MAC_PATH = ":".join("/" + "/".join(parts) for parts in (("opt", "homebrew", "bin"), ("opt", "homebrew", "sbin"), ("usr", "local", "bin"), ("usr", "bin"), ("bin",), ("usr", "sbin"), ("sbin",)))       # Homebrew's folders, then the system's
IPA_LIMIT = APK_LIMIT
_APP_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,99}\.app")
_SCHEME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,99}")
_ENTRY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+-]{0,99}\.(xcworkspace|xcodeproj)")
_IPA_PLIST_RE = re.compile(r"Payload/([^/]+\.app)/Info\.plist")
PLIST_LIMIT = 1 << 20
MAX_ZIP_ENTRIES = 200_000


def ipa_bundle_id(path: Path) -> str:
    """The `CFBundleIdentifier` of the one app in an `.ipa` (`Payload/<App>.app/Info.plist`, binary or XML), read without unpacking anything; Stop 4 for a file that is no such archive or holds more
    than one app. This is the check that decides whether a simulator build may be kept, installed or scanned."""
    try:
        with zipfile.ZipFile(str(path)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise Stop(4, "the .ipa holds more than %d entries" % MAX_ZIP_ENTRIES)
            found = [info for info in infos if _IPA_PLIST_RE.fullmatch(info.filename)]
            if len(found) != 1:
                raise Stop(4, "the .ipa holds %s: exactly one Payload/<App>.app/Info.plist is expected" % ("no app" if not found else "%d apps" % len(found)))
            if found[0].file_size > PLIST_LIMIT:
                raise Stop(4, "the app's Info.plist is larger than %d bytes" % PLIST_LIMIT)
            data = archive.read(found[0])
        plist = plistlib.loads(data)
    except (zipfile.BadZipFile, plistlib.InvalidFileException, ValueError, OSError, KeyError):
        raise Stop(4, "the file is not an .ipa whose Info.plist can be read") from None
    name = plist.get("CFBundleIdentifier") if isinstance(plist, dict) else None
    if not isinstance(name, str) or devstate.BUNDLE_RE.fullmatch(name) is None:
        raise Stop(4, "the bundle id of the app in the .ipa could not be read")
    return name


def parse_mac_where(value: Optional[str]) -> Optional[str]:
    """`None` for `mac` (the Mac of the run's device, else `DEEP_QA_MAC_SSH`) or no value; the lease id for `mac:ID`; Stop 2 for anything else (`local` and `lease:` are Android's)."""
    if value in (None, "mac"):
        return None
    if value.startswith("mac:") and devstate.LEASE_ID_RE.fullmatch(value[len("mac:"):]):
        return value[len("mac:"):]
    raise Stop(2, "--where is mac or mac:LEASE_ID: Xcode runs on a Mac, never here")


def resolve_ios_app(root: Path, run_id: str, choice: Optional[str]) -> str:
    """The bundle id of the scope's iOS app. A device of this run decides (`--app` may only repeat it); without one, the scope's single iOS target or `--app`."""
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None or dev.backend != "mac-ssh":
        return devstate.ios_app(root, choice)
    if choice is not None and devstate.ios_app(root, choice) != dev.app:
        raise Stop(2, "--app names another app than the device of this run: run device.py down first")
    return dev.app


def ios_steps(project: Project, has_podfile: bool, manager: Optional[Manager] = None, store_root: str = "", build_vars: Sequence[Tuple[str, str]] = ()) -> List[Step]:
    """The steps before `xcodebuild`, in the copy on the Mac (`cwd` relative to it); the install is `install_step`'s, the same as on Android. `build_vars` join the environment of `expo prebuild` only."""
    ios_dir = _join(project.rel, "ios")
    npm = install_step(manager, project, store_root, IOS_TIMEOUTS["install"])
    pods = Step("pod install", ("pod", "install"), ios_dir if project.framework != "native" else project.rel, IOS_TIMEOUTS["pod install"])
    if project.framework == "flutter":
        return [Step("flutter build ios", FLUTTER + ("build", "ios", "--simulator"), project.rel, IOS_TIMEOUTS["flutter build ios"], FLUTTER_ENV)]
    if project.framework == "expo":
        prebuild = prebuild_step("ios", project, manager, IOS_TIMEOUTS["expo prebuild"], build_vars)
        return [npm, prebuild, pods]
    if project.framework == "react-native":
        return [npm, pods]
    return [pods] if has_podfile else []


def ios_configuration(framework: str) -> str:
    """`Release` for Expo and React Native (the JavaScript bundle is embedded in the app: nothing serves it to a simulator on a rented Mac), `Debug` for a native project."""
    return "Release" if framework in JS_FRAMEWORKS else "Debug"


def ios_products(configuration: str) -> str:
    return "%s/Build/Products/%s-iphonesimulator" % (IOS_DERIVED, configuration)


def xcodebuild_step(project: Project, entry: str, scheme: str, build_vars: Sequence[Tuple[str, str]] = (), signing: str = "none") -> Step:
    """`xcodebuild -workspace|-project ENTRY -scheme S -configuration C -sdk iphonesimulator -derivedDataPath D CODE_SIGNING_ALLOWED=NO`, in the folder of the Xcode project (`C` from `ios_configuration`);
    `build_vars` are in its environment (its bundling phase reads them). `signing` `adhoc` (`--signing adhoc`) replaces the one word `CODE_SIGNING_ALLOWED=NO` with `IOS_ADHOC_SIGNING`."""
    flag = "-workspace" if entry.endswith(".xcworkspace") else "-project"
    folder = project.rel if project.framework == "native" else _join(project.rel, "ios")
    argv = ("xcodebuild", flag, entry, "-scheme", scheme, "-configuration", ios_configuration(project.framework), "-sdk", "iphonesimulator", "-derivedDataPath", IOS_DERIVED) + (IOS_ADHOC_SIGNING if signing == "adhoc" else ("CODE_SIGNING_ALLOWED=NO",))
    return Step("xcodebuild", argv, folder, IOS_TIMEOUTS["xcodebuild"], tuple(build_vars))


def pick_entry(names: Sequence[str]) -> str:
    """The workspace (else the project) of a folder listing: exactly one, `Pods.xcworkspace` never. Stop 4 for none or several: the scheme and the workspace are named by the project."""
    found = [n for n in names if _ENTRY_RE.fullmatch(n) and n != "Pods.xcworkspace"]
    spaces = [n for n in found if n.endswith(".xcworkspace")]
    chosen = spaces if spaces else [n for n in found if n.endswith(".xcodeproj")]
    if len(chosen) != 1:
        raise Stop(4, "the folder of the Xcode project holds %s: exactly one .xcworkspace (or .xcodeproj) is expected" % ("none" if not chosen else "%d" % len(chosen)))
    return chosen[0]


def ios_rows(project: Optional[Project], project_error: str, facts: Mapping[str, Any], manager_rows: Sequence[Row] = ()) -> List[Row]:
    """The preflight rows of a Mac, from its facts (`MacMachine.facts`)."""
    rows = [Row("project", "ok", "%s project" % project.framework) if project is not None else Row("project", "FAIL", project_error)]
    rows.append(Row("xcode", "ok", "xcodebuild answers") if facts["xcode"] else Row("xcode", "FAIL", "xcodebuild does not answer on the Mac: Xcode and its command line tools are needed (xcode-select -p, xcodebuild -runFirstLaunch)"))
    rows.append(Row("simulator sdk", "ok", "iOS Simulator SDK %s" % facts["sim_sdk"]) if facts["sim_sdk"] else
                Row("simulator sdk", "FAIL", "xcodebuild -showsdks lists no iOS Simulator SDK on the Mac: the iOS platform is not installed (xcodebuild -downloadPlatform iOS)"))
    framework = project.framework if project is not None else ""
    if framework in ("expo", "react-native"):
        rows.append(Row("node", "ok", "node and npm are on the Mac") if facts["node"] else Row("node", "FAIL", "node and npm are not available on the Mac"))
        rows.extend(manager_rows)
    if framework in ("expo", "react-native", "native"):
        rows.append(Row("cocoapods", "ok", "pod is on the Mac") if facts["pod"] else Row("cocoapods", "FAIL" if framework != "native" else "WARN", "pod is not available on the Mac"))
    if framework == "flutter":
        rows.append(Row("flutter", "ok", "flutter is on the Mac's PATH") if facts["flutter"] else Row("flutter", "FAIL", "flutter is not available on the Mac: it is not pinned, install it there"))
    free = facts["free"]
    rows.append(Row("free disk", "ok", "%.1f GiB free" % (free / 1024 ** 3)) if free >= MIN_FREE_BYTES else
                Row("free disk", "FAIL", "%.1f GiB free on the Mac, at least %d GiB is needed" % (free / 1024 ** 3, MIN_FREE_BYTES // 1024 ** 3)))
    return rows


class MacMachine:
    """A Mac that builds: every command goes through `macssh` (the remote forms of a zsh login shell), and every text that comes back is masked by the Mac's host, address and login. Paths
    are relative to the login's home (`deepqa-build-<run>`); the login's name is on no command line."""

    def __init__(self, root: Path, run_id: str, host: kvm.Host, config: Optional[str], environ: Mapping[str, str], lock: dict, secrets_: Sequence[str]) -> None:
        self.rdir = remote_dir(run_id)
        self.run_id, self.host, self.config, self.environ, self.lock = run_id, host, config, environ, lock
        self.secrets = [v for v in secrets_ if v] + [str(host.target)]
        self.shipped = False
        self.manager_bin: Optional[str] = None                            # the pinned manager's `node_modules/.bin` (under `kvm.HOME_MARK`), on `PATH` for the build steps alone
        try:
            node = provision.release_target("node", lock, {"HOME": kvm.HOME_MARK}, macssh.REMOTE_PLATFORM) / "bin"
            self.node_bin = str(node).replace(kvm.HOME_MARK, "$HOME")
        except (provision.NotInstalled, ValueError, KeyError):
            self.node_bin = ""

    def mask(self, text: str) -> str:
        return mask_lease(text, self.secrets)

    def script(self, text: str, timeout: float) -> Tuple[int, str]:
        code, out = macssh.remote_script(self.host, text, self.environ, timeout, self.config)
        return code, self.mask(out)

    def env(self) -> Dict[str, str]:
        return macssh.ssh_env(self.environ)

    def facts(self) -> Dict[str, Any]:
        text = ('printf "xcode=%s\\n" "$(xcodebuild -version >/dev/null 2>&1 </dev/null && echo 1 || echo 0)"\n'
                'printf "node=%s\\n" "$(PATH=' + self.path_value() + ' command -v node >/dev/null 2>&1 && PATH=' + self.path_value() + ' command -v npm >/dev/null 2>&1 && echo 1 || echo 0)"\n'
                'printf "node_version=%s\\n" "$(PATH=' + self.path_value() + ' node --version 2>/dev/null | head -n 1)"\n'
                'printf "pod=%s\\n" "$(PATH=' + self.path_value() + ' command -v pod >/dev/null 2>&1 && echo 1 || echo 0)"\n'
                'printf "flutter=%s\\n" "$(PATH=' + self.path_value() + ' command -v flutter >/dev/null 2>&1 && echo 1 || echo 0)"\n'
                'printf "free_kb=%s\\n" "$(df -Pk "$HOME" | awk \'NR==2 {print $4}\')"\n')
        code, out = self.script(text, SHORT_TIMEOUT_S + 60)
        if code != 0:
            raise kvm.ssh_failure("the preflight check", code)
        found = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        try:
            free_kb = int(found.get("free_kb", "0").strip())
        except ValueError:
            free_kb = 0
        sdk_code, sdks = macssh.remote_run(self.host, ["xcodebuild", "-showsdks"], self.environ, SHORT_TIMEOUT_S + 60, self.config)
        return {"sim_sdk": macssh.simulator_sdk(self.mask(sdks)) if sdk_code == 0 else None, "xcode": found.get("xcode", "0").strip() == "1", "node": found.get("node", "0").strip() == "1", "pod": found.get("pod", "0").strip() == "1",
                "node_version": found.get("node_version", "").strip(), "flutter": found.get("flutter", "0").strip() == "1", "free": free_kb * 1024}

    def path_value(self) -> str:
        return '"%s"' % ((self.node_bin + ":" if self.node_bin else "") + MAC_PATH)

    @property
    def store_root(self) -> str:
        """Where a manager's store or cache goes: a folder beside the build folder (never inside the copy of the project), removed with it."""
        return kvm.HOME_MARK + "/" + self.rdir + "-pm"

    def has_manager(self, manager: Manager) -> bool:
        """Whether the chosen pin's executable is on the Mac (`lease.py prepare` installs every pin of the iOS surface)."""
        code, _out = self.script('test -x %s/%s\n' % (_home_word(_manager_dir_of(manager.tool, self.lock)), shlex.quote(manager.name)), SHORT_TIMEOUT_S + 30)
        return code == 0

    def use_manager(self, manager: Optional[Manager]) -> None:
        self.manager_bin = _manager_dir_of(manager.tool, self.lock) if manager is not None and manager.tool else None

    def step_path(self) -> str:
        """`PATH` of a build step: the pinned manager's folder (when the app uses one) in front of `path_value`."""
        if self.manager_bin is None:
            return self.path_value()
        return '"%s:%s"' % (self.manager_bin.replace(kvm.HOME_MARK, "$HOME"), self.path_value()[1:-1])

    def ship(self, root: Path) -> None:
        self.shipped = True
        line = "rm -rf -- %s && mkdir -m 0700 -- %s && tar -x --no-same-owner -f - -C %s && rm -rf -- %s/.deep-qa && test ! -e %s/.deep-qa" % ((shlex.quote(self.rdir),) * 5)
        remote = macssh.sh_command(["/bin/sh", "-c", line])
        code, message = PIPE(["git", "-c", "core.fsmonitor=false", "archive", "HEAD"], macssh.ssh_argv(self.host, self.config, remote), self.env(), str(root), COPY_TIMEOUT_S)
        if code != 0:
            raise Stop(124 if code == 124 else 4, "copying the project to the Mac failed: %s" % self.mask(message))

    def step_script(self, step: Step) -> str:
        """The script of one step (it goes to the Mac as `/bin/bash -s`): `env -i` and the allow-listed environment, the time limit by `perl` (macOS has no `timeout`), the log in a file of the build folder,
        its tail on the output. The script is read from the pipe of `bash -s`, so the step's own standard input is `/dev/null`: a child that reads it (a prompt of npm, pod or xcodebuild) would otherwise
        swallow the lines that follow it, the tail and the exit code."""
        words = " ".join(shlex.quote("%s=%s" % item) for item in list(IOS_ENV.items()) + list(step.env))
        run = "/usr/bin/perl -e 'alarm shift; exec @ARGV or exit 127' %d env -i HOME=\"$HOME\" PATH=%s %s %s" % (int(step.timeout), self.step_path(), words, _remote_words(step))
        return ('D="$HOME"/%s\nL="$HOME"/%s.log\ncd "$D"/%s || exit 97\n%s%s > "$L" 2>&1 < /dev/null\nrc=$?\ntail -c %d "$L"\n'
                'if [ "$rc" -ne 0 ]; then echo "--- the lines of the log that name an error"; grep -E "error:|Error:|fatal|failed|not found|No such file|cannot" "$L" < /dev/null | grep -vE "^[[:space:]]*export |^note:" | cut -c1-300 | head -n %d; fi\nexit $rc\n'
                % (self.rdir, self.rdir, shlex.quote(step.cwd), _pick_script(step), run, LOG_TAIL_BYTES, LOG_ERROR_LINES))

    def listing(self, folder: str) -> List[str]:
        code, out = self.script('cd "$HOME"/%s/%s 2>/dev/null && ls -1\n' % (self.rdir, shlex.quote(folder)), SHORT_TIMEOUT_S + 30)
        if code != 0:
            raise kvm.ssh_failure("listing the Xcode project's folder", code)
        return [line for line in out.splitlines() if _NAME_RE.fullmatch(line)]

    def has_file(self, relative: str) -> bool:
        code, _out = self.script('test -f "$HOME"/%s/%s\n' % (self.rdir, shlex.quote(relative)), SHORT_TIMEOUT_S + 30)
        return code == 0

    def app_names(self, folder: str) -> List[str]:
        """The `.app` folders (plain, no link) of `folder`."""
        script = 'cd "$HOME"/%s/%s 2>/dev/null || exit 0\nfor f in *.app; do if [ -d "$f" ] && [ ! -L "$f" ]; then echo "$f"; fi; done\n' % (self.rdir, shlex.quote(folder))
        code, out = self.script(script, SHORT_TIMEOUT_S + 30)
        if code != 0:
            raise kvm.ssh_failure("looking for the .app", code)
        return [line for line in out.splitlines() if _APP_NAME_RE.fullmatch(line)]

    def bundle_id(self, folder: str, app: str) -> str:
        code, out = self.script('plutil -extract CFBundleIdentifier raw -o - "$HOME"/%s/%s/%s/Info.plist </dev/null\n' % (self.rdir, shlex.quote(folder), shlex.quote(app)), SHORT_TIMEOUT_S + 30)
        name = out.strip()
        if code != 0 or devstate.BUNDLE_RE.fullmatch(name) is None:
            raise Stop(4, "the bundle id of the built app could not be read on the Mac (plutil exit %d): it is not accepted" % code)
        return name

    def package(self, folder: str, app: str) -> str:
        """Keep the `.app` where `maestro_cmd.py install` finds it (`deepqa-ios-<run>/<App>.app`) and zip it as `Payload/<App>.app` into the build folder's `app.ipa`; the `.app`'s place relative to the
        login's home."""
        keep = macssh.FOLDER % self.run_id
        text = ('set -e\nD="$HOME"/%s\nK="$HOME"/%s\nrm -rf -- "$K" "$D"/ipa "$D"/%s\nmkdir -m 0700 -- "$K" "$D"/ipa "$D"/ipa/Payload\n'
                'ditto -- "$D"/%s/%s "$K"/%s </dev/null\nditto -- "$D"/%s/%s "$D"/ipa/Payload/%s </dev/null\ncd "$D"/ipa && /usr/bin/zip -qry "$D"/%s Payload </dev/null\n'
                % (self.rdir, shlex.quote(keep), IPA_FILE, shlex.quote(folder), shlex.quote(app), shlex.quote(app), shlex.quote(folder), shlex.quote(app), shlex.quote(app), IPA_FILE))
        code, _out = self.script(text, 600.0)
        if code != 0:
            raise kvm.ssh_failure("zipping the app", code)
        return "%s/%s" % (keep, app)

    def sha256(self) -> str:
        code, out = self.script('cd "$HOME"/%s && shasum -a 256 -- %s </dev/null\n' % (self.rdir, IPA_FILE), SHORT_TIMEOUT_S + 30)
        found = out.split()[:1]
        if code != 0 or not found or _SHA_RE.fullmatch(found[0]) is None:
            raise kvm.ssh_failure("the checksum of the .ipa", code)
        return found[0]

    def fetch(self, dest: Path) -> None:
        remote = macssh.sh_command(["head", "-c", str(IPA_LIMIT + 1), "--", "%s/%s" % (self.rdir, IPA_FILE)])
        code = FETCH(macssh.ssh_argv(self.host, self.config, remote), dest, self.env(), FETCH_TIMEOUT_S)
        if code != 0:
            raise Stop(124 if code == 124 else 4, "fetching the .ipa from the Mac failed (exit %d)" % code)
        if dest.stat().st_size > IPA_LIMIT:
            raise Stop(4, "the .ipa is larger than %d bytes" % IPA_LIMIT)

    def text(self, relative: str) -> str:
        code, out = self.script('head -c 20000 -- "$HOME"/%s/%s 2>/dev/null\n' % (self.rdir, shlex.quote(relative)), SHORT_TIMEOUT_S + 30)
        return out if code == 0 else ""

    def flutter_version(self) -> Optional[str]:
        code, out = self.script("%s=true PATH=%s %s --version --machine 2>/dev/null </dev/null\n" % ("FLUTTER_SUPPRESS_ANALYTICS", self.path_value(), " ".join(FLUTTER)), SHORT_TIMEOUT_S + 30)
        return _flutter_version(out) if code == 0 else None

    def kill_build(self) -> None:
        """After a step that ran past its limit: what still runs from the build folder (the `perl` alarm ends only its own child). Best effort, by the folder's exact name."""
        self.script('pkill -u "$(id -u)" -f -- %s 2>/dev/null </dev/null\nexit 0\n' % shlex.quote("/" + self.rdir + "/"), 60.0)

    def remove(self) -> None:
        code, _out = self.script('rm -rf -- "$HOME"/%s "$HOME"/%s.log "$HOME"/%s-pm\n' % (shlex.quote(self.rdir), shlex.quote(self.rdir), shlex.quote(self.rdir)), SHORT_TIMEOUT_S + 30)
        if code != 0:
            cmdkit.warn("the build folder on the Mac could not be removed (exit %d): it goes with the Mac" % code)


def ios_host(root: Path, run_id: str, lease_id: Optional[str], environ: Mapping[str, str], work: Path) -> Tuple[kvm.Host, Optional[str]]:
    """The Mac that builds: a lease named by `--where mac:ID`, else the Mac of this run's iOS device, else `DEEP_QA_MAC_SSH`."""
    if lease_id is not None:
        host = macssh.host_from_lease(root, run_id, lease_id, environ)
    else:
        try:
            dev = devstate.load(root, run_id)
        except DeviceStateError as exc:
            raise Stop(5, str(exc))
        host = macssh.host_of(root, run_id, dev if dev is not None and dev.backend == "mac-ssh" else None, environ)
    work.mkdir(mode=0o700, exist_ok=True)
    return host, macssh.write_alias_config(host, work)


def one_app(names: Sequence[str]) -> str:
    if len(names) != 1:
        raise Stop(4, "the build left %s: exactly one .app is expected" % ("no .app" if not names else "%d apps" % len(names)))
    return names[0]


def run_step(ctx: Context, machine: MacMachine, step: Step) -> None:
    """One step on the Mac. A step that ran its whole limit also has what it started stopped (`MacMachine.kill_build`); the failure is `step_failure`'s."""
    started = CLOCK()
    code, tail = machine.script(machine.step_script(step), step.timeout + 120)
    if code != 0:
        if CLOCK() - started >= step.timeout:
            machine.kill_build()
        raise step_failure(step, code, clean_tail(tail), ctx.root, CLOCK() - started)
    ctx.ran_steps.append({"name": step.name, "argv": list(step.argv)})       # the words only: no environment value, no folder, no login (the argv is made of constants, the scheme and the entry)


def build_on_mac(ctx: Context, machine: MacMachine, project: Project, scheme: Optional[str], work: Path, signing: str = "none") -> Tuple[Path, str, str, Optional[str]]:
    """Ship `git archive HEAD`, run the steps, find the one `.app`, check its bundle id on the Mac, keep it there and zip it. `(the fetched .ipa, the .app's place on the Mac, its sha256, Flutter's version)`."""
    machine.ship(ctx.root)
    machine.use_manager(ctx.manager)
    version: Optional[str] = machine.flutter_version() if project.framework == "flutter" else None
    for step in ios_steps(project, machine.has_file(_join(project.rel, "Podfile")), ctx.manager, machine.store_root, ctx.build_vars):
        run_step(ctx, machine, step)
    if project.framework == "flutter":
        products = _join(project.rel, FLUTTER_PRODUCTS)
    else:
        entry = pick_entry(machine.listing(project.rel if project.framework == "native" else _join(project.rel, "ios")))
        name = scheme if scheme is not None else entry.rsplit(".", 1)[0]
        if _SCHEME_RE.fullmatch(name) is None:
            raise Stop(2, "--scheme is a plain name")
        build = xcodebuild_step(project, entry, name, ctx.build_vars, signing)
        run_step(ctx, machine, build)
        products = _join(build.cwd, ios_products(ios_configuration(project.framework)))
    app = one_app(machine.app_names(products))
    found = machine.bundle_id(products, app)
    if found != ctx.package:
        raise Stop(4, "that app is of bundle id %s, not of the scope's app %s: nothing was written" % (found, ctx.package))
    place = machine.package(products, app)
    expected = machine.sha256()
    dest = work / "fetched.ipa"
    machine.fetch(dest)
    if _sha256_file(dest) != expected:
        raise Stop(5, "the .ipa fetched from the Mac does not match the checksum the Mac computed: nothing was written")
    return dest, place, expected, version


def finish_ios(ctx: Context, run_dir: Path, source: Path, info: Mapping[str, Any]) -> int:
    """Check the bundle id of `source`, then (only then) write `mobile/app.ipa` and `mobile/ios-build.json`, tell the ledger and print the result."""
    temp, sha = stage(run_dir, source)
    try:
        found = ipa_bundle_id(temp)
        if found != ctx.package:
            raise Stop(4, "that .ipa is of bundle id %s, not of the scope's app %s: nothing was written" % (found, ctx.package))
        result: Dict[str, Any] = {"schema": IOS_SCHEMA, "ipa": "%s/%s" % (FOLDER, IPA_FILE), "sha256": sha, "bundle_id": found, "framework": info["framework"], "where": info["where"],
                                  "dirty": info["dirty"], "app_on_mac": info["app_on_mac"], "warnings": list(ctx.warnings)}
        if info.get("manager"):
            result["manager"] = info["manager"]                      # the package manager that installed the app's packages, its pinned version and why that pin: `project-pin` or `fallback`
            for key in ("manager_version", "manager_why", "node_version"):
                if info.get(key):
                    result[key] = info[key]
        if info.get("flutter_version"):
            result["flutter_version"] = info["flutter_version"]
        if info.get("build_vars"):
            result["build_vars"] = list(info["build_vars"])          # the names of the `--build-var` options, never their values
        if info.get("steps"):
            result["steps"] = [dict(step) for step in info["steps"]]       # `{"name", "argv"}` of every step that ran on the Mac, in order: the recipe to repeat the build once `down` has removed the `.app`
        if info.get("signing"):
            result["signing"] = info["signing"]                      # `none` or `adhoc`: how the xcodebuild step signed the simulator app (absent for Flutter, which signs its own)
        os.replace(str(temp), str(run_dir / FOLDER / IPA_FILE))
        write_json_atomic(run_dir / FOLDER / IOS_RESULT_FILE, result)
    finally:
        _discard(temp)
    cmdkit.ledger_note(ctx.root, ctx.run_id, {"build": "ios-simulator", "where": result["where"], "framework": result["framework"], "bundle_id": found, "sha256": sha,
                                              "dirty": result["dirty"], **({"build_vars": result["build_vars"]} if "build_vars" in result else {})}, surface="ios")
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0


def need_js_for_build_vars(ctx: Context, project: Project) -> None:
    """Stop 4 when `--build-var` was given for a project that reads none: only Expo and React Native bundle `EXPO_PUBLIC_*` into the app."""
    if ctx.build_vars and project.framework not in JS_FRAMEWORKS:
        raise Stop(4, "--build-var is for Expo and React Native projects: this %s project reads no EXPO_PUBLIC_ variable" % project.framework)


def cmd_build_ios(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    bundle = resolve_ios_app(root, args.run, args.app)
    lease_id = parse_mac_where(args.where)
    scheme = args.scheme
    if scheme is not None and _SCHEME_RE.fullmatch(scheme) is None:
        raise Stop(2, "--scheme is a plain name of letters, digits, space, '.', '_', '+' and '-'")
    build_vars = parse_build_vars(args.build_var, root, bundle)
    signing = args.signing
    lock = cmdkit.lock_or_stop()
    host, config = ios_host(root, args.run, lease_id, environ, run_dir / "device")
    record = lease.get_record(root, lease_id, need_server=True) if lease_id is not None else {}
    ctx = Context(root, args.run, bundle, environ, lock, None, macssh.ssh_env(environ), lease_id, build_vars=build_vars)       # type: ignore[arg-type]  (no Android toolchain: the Mac builds)
    machine = MacMachine(root, args.run, host, config, environ, lock, [str(record.get("ip") or ""), str(record.get("ssh_user") or "")])
    try:
        error, project = "", None
        if not has_commit(ctx):
            error = "the project is not a git repository with a commit: commit it (the build is of `git archive HEAD`)"
        else:
            try:
                project = find_project(root, bundle, lambda rel: head_has(ctx, rel), "ios")
            except Stop as exc:
                error = exc.message
        manager_rows_of: List[Row] = []
        facts = machine.facts()
        if project is not None and project.framework in JS_FRAMEWORKS:
            ctx.manager, manager_rows_of = resolve_manager(ctx, project, IOS_YOURSELF, machine.has_manager, "on the Mac", str(facts.get("node_version") or ""))
        rows = ios_rows(project, error, facts, manager_rows_of)
        failed = [row for row in rows if row.status == "FAIL"]
        if failed or project is None:
            sys.stderr.write(render(rows))
            return 4
        need_js_for_build_vars(ctx, project)
        if signing != "none" and project.framework == "flutter":
            raise Stop(2, "--signing applies to xcodebuild builds; Flutter signs its own simulator build")
        for row in rows:
            if row.status == "WARN":
                ctx.warn("%s: %s" % (row.name, row.detail))
                cmdkit.warn("warning: %s: %s" % (row.name, row.detail))
        dirty = is_dirty(ctx)
        with scratch(environ) as work:
            source, place, _sha, version = build_on_mac(ctx, machine, project, scheme, work, signing)
            return finish_ios(ctx, run_dir, source, {"framework": project.framework, "where": "mac" if lease_id is None else "mac:" + lease_id, "dirty": dirty, "app_on_mac": place,
                                                     "flutter_version": version, "build_vars": sorted(name for name, _value in build_vars),
                                                     **({"signing": signing} if project.framework != "flutter" else {}), "steps": ctx.ran_steps, **manager_record(ctx.manager)})
    finally:
        if machine.shipped:
            machine.remove()
        try:
            if devstate.load(root, args.run) is None:                            # no simulator of this run will remove the lease's private ssh configuration: this command does
                macssh.forget_alias_config(run_dir / "device")
        except DeviceStateError:
            pass


# ---------------------------------------------------------------- the commands

def cmd_preflight(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    cmdkit.need_run(root, args.run)
    package = resolve_app(root, args.run, args.app)
    ctx = _context(root, args.run, package, environ, parse_where(args.where))
    use_pushed_copy(ctx)
    rows, _project, _sdk = collect_rows(ctx)
    sys.stdout.write(render(rows))
    return 4 if any(row.status == "FAIL" for row in rows) else 0


def cmd_build(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    package = resolve_app(root, args.run, args.app)
    lease_id = parse_where(args.where, args.apk)
    if args.apk is not None and args.build_var:
        raise Stop(2, "--apk skips the build, so --build-var has nothing to do")
    build_vars = parse_build_vars(args.build_var, root, package)
    if args.apk is not None and args.cleartext_sandbox:
        raise Stop(2, "--apk skips the build, so --cleartext-sandbox has nothing to patch")
    hosts = parse_cleartext_hosts(root, package) if args.cleartext_sandbox else ()
    supplied = cmdkit.file_arg(root, args.apk, "--apk", APK_LIMIT) if args.apk is not None else None
    if supplied is not None and _inside(root / paths.STATE_DIR, supplied):
        raise Stop(2, "--apk is a file of the state folder (%s): that is never an APK" % paths.STATE_DIR)
    ctx = _context(root, args.run, package, environ, lease_id)
    ctx.install_parts = bool(getattr(args, "install_sdk_parts", False))
    ctx.build_vars = build_vars
    ctx.cleartext_hosts = hosts
    if supplied is not None:
        need_aapt2(ctx.tc)
        return finish(ctx, run_dir, supplied, {"framework": None, "where": "supplied", "dirty": None, "sdk": None, "jdk": None})
    use_pushed_copy(ctx)
    try:
        rows, project, _sdk = collect_rows(ctx)
        failed = [row for row in rows if row.status == "FAIL"]
        if failed or project is None:
            sys.stderr.write(render(rows))
            return 4
        need_js_for_build_vars(ctx, project)
        for row in rows:
            if row.status == "WARN":
                ctx.warn("%s: %s" % (row.name, row.detail))
                cmdkit.warn("warning: %s: %s" % (row.name, row.detail))
        dirty = None if ctx.pushed_sha is not None else is_dirty(ctx)             # a pushed copy has no git: there is no tree to compare it with
        with scratch(environ) as work:
            if ctx.machine is not None:
                source, version = build_remotely(ctx, project, work)
            else:
                source, version = build_locally(ctx, project, work)
            local = ctx.machine is None
            return finish(ctx, run_dir, source, {"framework": project.framework, "where": ctx.where, "dirty": dirty, "sdk": ctx.tc.sdk if local else "pinned",
                                                 "jdk": ctx.tc.jdk if local else "pinned", "flutter_version": version,
                                                 "node": (ctx.tc.node if local else "pinned") if project.framework in ("expo", "react-native") else None,
                                                 "variant": android_variant(project.framework), "build_vars": sorted(name for name, _value in build_vars),
                                                 "test_patches": list(ctx.test_patches), **manager_record(ctx.manager),
                                                 **({"source": "pushed-copy", "project_sha": ctx.pushed_sha} if ctx.pushed_sha is not None else {})})
    finally:
        if ctx.machine is not None and ctx.machine.shipped:
            ctx.machine.remove()


BUILD_VAR_HELP = ("a public build variable for the bundling steps (repeatable): EXPO_PUBLIC_<CAPITALS>, no SECRET, TOKEN, PASSWORD, PRIVATE or KEY in the name, a plain value of at most 300 characters, "
                  "and a URL must be an origin of the app's backends in scope.yml (so must the host of a value that reads as a host: host, host:port, //host/path)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="build_app.py", allow_abbrev=False, description="A debug APK of the app under test (preflight, build-android-debug) and its iOS simulator build (build-ios-simulator).")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, func, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.set_defaults(func=func)
        p.add_argument("--run", required=True)
        p.add_argument("--app", metavar="TARGET_ID", help="the scope's app target of the platform, when it has more than one")
        return p

    p = add("preflight", cmd_preflight, "check what a debug build needs, and name what is missing")
    p.add_argument("--where", help="local (default) or lease:ID, a prepared lease of this run")
    p = add("build-android-debug", cmd_build, "build the debug APK (or take one with --apk) and check that it is the scope's app")
    p.add_argument("--install-sdk-parts", action="store_true", help="the human agreed to the Android SDK terms: install the pinned parts a React Native build asks for (platform, build-tools, NDK, CMake) when they are missing")
    p.add_argument("--apk", metavar="PATH", help="an APK you built: skip the build, read its package, and keep it as the run's app (inside the project folder)")
    p.add_argument("--where", help="local (default) or lease:ID, a prepared lease of this run")
    p.add_argument("--build-var", action="append", metavar="NAME=VALUE", help=BUILD_VAR_HELP)
    p.add_argument("--cleartext-sandbox", action="store_true", help="test patch: allow cleartext HTTP to the loopback backends of the scope in the copy that is built (never in your tree); needs a loopback backend")
    p = add("build-ios-simulator", cmd_build_ios, "build the iOS simulator app on a Mac and check that it is the scope's app")
    p.add_argument("--where", help="mac (default: the Mac of this run's iOS device, else DEEP_QA_MAC_SSH) or mac:LEASE_ID, a Mac lease of this run")
    p.add_argument("--scheme", metavar="NAME", help="the Xcode scheme (default: the name of the workspace)")
    p.add_argument("--build-var", action="append", metavar="NAME=VALUE", help=BUILD_VAR_HELP)
    p.add_argument("--signing", choices=IOS_SIGNING, default="none", help="none (default): an unsigned simulator build; adhoc: sign it ad hoc (identity -), for an app that uses the Keychain (xcodebuild builds only, not Flutter)")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {DeviceStateError: 5})


if __name__ == "__main__":
    sys.exit(main())
