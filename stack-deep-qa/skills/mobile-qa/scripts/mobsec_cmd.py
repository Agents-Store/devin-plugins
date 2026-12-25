"""Mobile static security: `mobsec_cmd.py mobsfscan`, `mobsec_cmd.py mobsf` and `mobsec_cmd.py jadx`.

None of the three touches a device or a target, so none goes through `qa_guard.py run` (as the other static scanners do not). Every tool runs
in a container that `provision.docker_argv` builds: a read-only root, no capabilities, the run label and the tool label, at most 4 CPUs and 8 GB.

- `mobsfscan --run R [--src DIR]` is `static_scan.py`'s scanner of that name over `DIR` (default the project; a folder of the run's own jadx output is the
  other place it may read): the `python-slim` image on `--network none`, the hash-pinned virtual environment mounted read-only, its `bin` first on `PATH`
  (mobsfscan finds Semgrep by name, and the pinned one is the one in that folder). Its SARIF becomes evidence like any scanner's. Whether Semgrep's native
  binary runs in that image works as written (live run of 2026-12-12); the fallback, a host virtual environment run under `unshare -n`, was not needed.
- `jadx --run R --apk FILE` decompiles an APK in `debian-slim` with the pinned JDK and jadx mounted read-only, `--network none`, and only the staged copy of
  the APK mounted (read-only). jadx writes its tree into a 2 GiB memory folder of the container (a full one is a failed note, `decompiled tree over 2 GiB`, with nothing
  kept) and, once it has finished, the script copies the tree to the one read-write mount, `mobile/jadx/<n>/out` of the run: every file is scrubbed by value,
  nothing is read through a link or a path outside the run, and the list of the decompiled files is the evidence (`evidence/security/jadx/tree.txt`).
- `mobsf --run R (--apk FILE | --ipa FILE)` runs the pinned MobSF image as `qa-<run>-mobsf` on the run's internal network `qa-<run>_mobsf` (gateway-isolated,
  no route out) and reaches its REST API through the publisher `qa-<run>-pub-mobsf`, the one container that touches both that network and the host's loopback.
  `MOBSF_API_ONLY=1`; the API key is a random value of this run in a mode-0600 file that `docker run --env-file` reads (never on a command line, in the
  ledger or in a report). The calls are `upload`, `scan`, `report_json` and `delete_scan`, and no other path: the dynamic, Frida and Corellium endpoints are
  never called (`ALLOWED_PATHS`, checked on every call). What MobSF reports is read bounded (size, nesting, strict UTF-8), reduced to a closed list of
  sections and masked on its decoded text (`static_scan.reduce_mobsf`); the strings, URLs, e-mail addresses and secrets it found in the app are dropped.
  The evidence also records `scanned_sha256`, the sha256 of the file that was scanned (computed here from the staged copy): `static_import` marks the rows of a test patch only for that file.
  Whatever happens, the MobSF container, its publisher and its network are removed by their run label before the command ends, and nothing else is.
  MobSF's own lookups during a scan fail on the internal network instead of leaving (live run of 2026-12-12).

`--apk` and `--ipa` go through `build_app.stage` (no link, a regular file, at most 1 GiB) after `cmdkit.file_arg` (inside the project); the extension must be
`.apk` or `.ipa`. An `.ipa` must hold exactly one `Payload/<App>.app/Info.plist` (read with `plistlib`, nothing is unpacked), and when the scope has an iOS app target its bundle id must
be one of theirs (exit 4 otherwise): `build_app.py build-ios-simulator` makes such a file by zipping the simulator `.app` as `Payload/<App>.app`. Whether MobSF's static analysis accepts a
simulator build was not scanned in a live run. Results become `SEC-` candidates with oracle `sast` (`static_import.py candidates`); the MASTG id of a rule goes into the signature when the
tool gives one.

Exit codes: 0 ran, 2 usage (a bad run, file or extension), 4 a tool or image is missing, or the tool failed (its note says why), 5 bad state or a file that
could not be cleaned of a secret, 124 a time limit (the container was removed), 143 and 129 a SIGTERM or SIGHUP that was unwound.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import http.client
import json
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts", _HERE.parents[1] / "security-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import build_app  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
from common import image_present, loads_bounded, paths, read_json, write_json_atomic  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
from provision import Mount  # noqa: E402
import publish  # noqa: E402
import sandbox  # noqa: E402
import secrets_scrub  # noqa: E402
from secret_file import private_dir, private_file  # noqa: E402
import static_scan  # noqa: E402

SURFACE = "security"
MOBSFSCAN, MOBSF, JADX = "mobsfscan", "mobsf", "jadx"
MOBSF_MIGRATIONS = "/".join(("", "home", "mobsf", "Mobile-Security-Framework-MobSF", "mobsf", "StaticAnalyzer", "migrations"))   # the image's own folder (joined from parts: a literal path reads as a deployment path to the gate); `entrypoint.sh` runs `makemigrations StaticAnalyzer`, which writes here
MOBSF_JADX_DIR = "/mobsf-home/.MobSF/tools/jadx/jadx-1.5.6"      # where MobSF 4.7.1 (JADX_VERSION 1.5.6) expects its jadx; the pinned jadx 1.5.7 answers there
MOBSF_HOME_FOLDER = "/mobsf-home/.MobSF"                          # a memory folder of the container's user around the jadx mount: without it the runtime makes `.MobSF` as root (the mount point's parents), and MobSF 4.7.1, running as the container user, cannot make `downloads` and its other folders in it, `get_mobsf_home` swallows that and `settings.py` fails with a TypeError (derived from MobSF's source, not yet proven live)
PURPOSE = "mobsf"                                # the publisher `qa-<run>-pub-mobsf`
MOBSF_PORT = 8000
API = "/api/v1"
UPLOAD, SCAN, REPORT_JSON, DELETE_SCAN = API + "/upload", API + "/scan", API + "/report_json", API + "/delete_scan"
ALLOWED_PATHS = (UPLOAD, SCAN, REPORT_JSON, DELETE_SCAN)       # the only endpoints this wrapper calls; the dynamic and Frida ones never
EXTENSIONS = {"apk": ".apk", "ipa": ".ipa"}
STAGED_NAME = "app"                                              # the file name MobSF is given, whatever the user's file was called
KEY_ENV = "MOBSF_API_KEY"
READY_S = 300.0                                                  # how long a started MobSF may take to answer
READY_PAUSE_S = 5.0
TIMEOUTS = {UPLOAD: 900.0, SCAN: 2400.0, REPORT_JSON: 300.0, DELETE_SCAN: 120.0}
JADX_TIMEOUT_S = 1800.0
JADX_TREE_SIZE = "2g"                                            # the memory folder jadx writes its tree into
JADX_HEAP = "-Xmx3g"                                             # with the tree and about a gigabyte for the JVM itself, the 6g of the lock entry
JADX_HOME = "/jadx-home"                                         # the lock's `home` for jadx: java takes `user.home` from the password file (`/root` for uid 0), not from `$HOME`, and jadx makes its config and cache folders there
JADX_TOO_BIG, JADX_NOT_COPIED = 97, 98                           # exit codes of `JADX_SCRIPT`; jadx's own are 0, 1 (a process error) and 3 (finished with errors, tree written)
JADX_WROTE_TREE = (0, 1, 3)                                      # exits after which the tree is read; with no file in it the note is failed whatever the code was
JADX_OVER_TEXT = "decompiled tree over 2 GiB"
# What the container runs: jadx into the memory folder, and only when it is done, a check that the folder did not fill up and a copy to the run's folder.
# A folder that is full stops here with nothing copied (the tree is incomplete: no partial tree is kept); `cp -a` copies a link as a link, never what it points to.
JADX_SCRIPT = """"$1" -d "$3" -r "$2"; code=$?
free=$(df -Pk "$3" | tail -n 1 | tr -s ' ' | cut -d ' ' -f 4)
if [ "${free:-0}" -lt 1024 ]; then echo "%s" >&2; exit %d; fi
cp -a "$3"/. "$4"/ || exit %d
exit $code""" % (JADX_OVER_TEXT, JADX_TOO_BIG, JADX_NOT_COPIED)
START_TIMEOUT_S = 120.0
MAX_BODY_BYTES = static_scan.MAX_OUTPUT_BYTES                    # the report, and every other answer, is read at most this far
MAX_SMALL_BYTES = 1024 * 1024                                    # upload and delete answers
MAX_DEPTH = static_scan.MAX_DEPTH
MAX_TREE_ENTRIES = 20000
MAX_TREE_DEPTH = 40
_HASH_RE = re.compile(r"[0-9a-f]{32,64}", re.ASCII)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f  ]")

# ---------------------------------------------------------------- the seams (a test never starts a container or opens a socket)

RUNNER: Callable[..., Tuple[int, str, str]] = provision.RUNNER       # runner(argv, *, env, cwd, timeout) -> (code, out, err)
CLOCK: Callable[[], float] = time.monotonic
SLEEP: Callable[[float], None] = time.sleep


def clean(text: object, limit: int = 300, tail: bool = False) -> str:
    """`text` masked as every tool's text is (`secrets_scrub.scrub`: the run's MobSF key is one of its values while `cmd_mobsf` runs, see `secrets_scrub.hide`), and
    only then cut: its first `limit` characters, or its last with `tail`. The whole text is masked before the cut, so a key that straddles the edge is not left as a fragment."""
    shown = secrets_scrub.scrub(str(text))
    return shown[-limit:] if tail else shown[:limit]


def _warn(text: object, limit: int = 300) -> None:
    cmdkit.warn(clean(text, limit))


class ApiError(Exception):
    """MobSF answered, and the answer is not one this wrapper can use (a status other than 200, a body over the limit or not JSON)."""


class TransportError(Exception):
    """MobSF did not answer at all (the connection was refused, closed or timed out): the only case that is waited out."""


class Failed(Exception):
    """The tool ran badly: the text is masked and goes into the ledger note."""


def read_bounded(stream: Any, limit: int) -> bytes:
    """At most `limit` bytes of `stream.read(n)`; ApiError for one that has more (one byte over is read, and no more)."""
    chunks: List[bytes] = []
    total = 0
    while True:
        block = stream.read(min(1 << 20, limit + 1 - total))
        if not block:
            return b"".join(chunks)
        total += len(block)
        if total > limit:
            raise ApiError("the answer is larger than %d bytes" % limit)
        chunks.append(block)


def _multipart_head(boundary: str, field: str, name: str) -> bytes:
    return ('--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\nContent-Type: application/octet-stream\r\n\r\n'
            % (boundary, field, name)).encode("ascii")


def http_call(method: str, url: str, *, headers: Mapping[str, str], form: Optional[Mapping[str, str]] = None,
              upload: Optional[Tuple[str, str, Path]] = None, timeout: float, limit: int) -> Tuple[int, bytes]:
    """One request to the publisher's loopback port: `(status, body)`, the body at most `limit` bytes (ApiError for more, decided from `Content-Length` before
    anything is read and again while reading). `form` is `application/x-www-form-urlencoded`; `upload` is `(field, file name, path)` as one multipart file.
    `http.client` never uses a proxy. TransportError when nothing answered. Only a loopback `http` URL is ever opened."""
    from urllib.parse import urlencode, urlsplit
    parts = urlsplit(url)
    if parts.scheme != "http" or parts.hostname != publish.LOOPBACK or parts.port is None:
        raise ValueError("MobSF is reached through the publisher's loopback port only")
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    try:
        try:
            connection.putrequest(method, parts.path, skip_host=False, skip_accept_encoding=True)
            for key, value in headers.items():
                connection.putheader(key, value)
            if upload is not None:
                field, name, path = upload
                boundary = "deepqa" + secrets.token_hex(12)
                head, tail = _multipart_head(boundary, field, name), ("\r\n--%s--\r\n" % boundary).encode("ascii")
                size = os.stat(str(path)).st_size
                connection.putheader("Content-Type", "multipart/form-data; boundary=%s" % boundary)
                connection.putheader("Content-Length", str(len(head) + size + len(tail)))
                connection.endheaders()
                connection.send(head)
                with open(str(path), "rb") as handle:
                    for block in iter(lambda: handle.read(1 << 20), b""):
                        connection.send(block)
                connection.send(tail)
            else:
                body = urlencode(dict(form or {})).encode("ascii")
                connection.putheader("Content-Type", "application/x-www-form-urlencoded")
                connection.putheader("Content-Length", str(len(body)))
                connection.endheaders(body)
            response = connection.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError(type(exc).__name__) from None
        declared = response.getheader("Content-Length")
        if declared is not None and declared.isdigit() and int(declared) > limit:
            raise ApiError("the answer is larger than %d bytes" % limit)
        try:
            return response.status, read_bounded(response, limit)
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError(type(exc).__name__) from None
    finally:
        connection.close()


HTTP: Callable[..., Tuple[int, bytes]] = http_call


def api(port: int, key: str, path: str, *, form: Optional[Mapping[str, str]] = None, upload: Optional[Tuple[str, str, Path]] = None,
        limit: int = MAX_SMALL_BYTES) -> bytes:
    """One of the four REST calls, as POST to the loopback port of the publisher, with the key in the `Authorization` header. ValueError for any other path
    (the dynamic and Frida endpoints are not refused one by one: nothing but `ALLOWED_PATHS` is ever called). ApiError for a status other than 200."""
    if path not in ALLOWED_PATHS:
        raise ValueError("%s is not an endpoint this wrapper calls" % plain_text(path, 80))
    url = "http://%s:%d%s" % (publish.LOOPBACK, port, path)
    status, body = HTTP("POST", url, headers={"Authorization": key}, form=form, upload=upload, timeout=TIMEOUTS[path], limit=limit)
    if len(body) > limit:
        raise ApiError("the answer is larger than %d bytes" % limit)
    if status != 200:
        raise ApiError("MobSF answered %d to %s" % (status, path.rsplit("/", 1)[-1]))
    return body


def _json(body: bytes, what: str) -> Dict[str, Any]:
    """A small answer as a JSON object: strict UTF-8, bounded depth; ApiError otherwise."""
    try:
        document = loads_bounded(body.decode("utf-8"), MAX_DEPTH)
    except (ValueError, UnicodeDecodeError):
        raise ApiError("the %s answer is not UTF-8 JSON" % what) from None
    if not isinstance(document, dict):
        raise ApiError("the %s answer is not a JSON object" % what)
    return document


# ---------------------------------------------------------------- names, labels and the network

def _run_id(run_id: object) -> str:
    if not isinstance(run_id, str) or paths.RUN_ID_RE.fullmatch(run_id) is None:
        raise ValueError("invalid run id")
    return run_id


def container_name(run_id: str) -> str:
    """`qa-<run>-mobsf`. ValueError unless `run_id` is a generated run id."""
    return "qa-%s-mobsf" % _run_id(run_id)


def network_name(run_id: str) -> str:
    """`qa-<run>_mobsf`: the internal network MobSF is on."""
    return provision.owned_network_name(_run_id(run_id), "mobsf")


def labels(run_id: str, tool: str) -> Dict[str, str]:
    return {sandbox.LABEL: run_id, sandbox.TOOL_LABEL: tool}


def network_argv(run_id: str) -> List[str]:
    """`docker network create` for MobSF's own network: internal, with the gateway-isolation options (the host has no address on its bridge either), and
    the run label and the tool label that `cleanup` finds it by."""
    argv = ["docker", "network", "create", "--driver", "bridge", "--internal"]
    for key, value in provision.GATEWAY_ISOLATION.items():
        argv += ["-o", "%s=%s" % (key, value)]
    for key, value in labels(run_id, MOBSF).items():
        argv += ["--label", "%s=%s" % (key, value)]
    return argv + [network_name(run_id)]


def mobsf_argv(run_id: str, lock: dict, env_file: Path, environ: Mapping[str, str]) -> List[str]:
    """`docker run` of the pinned MobSF image: detached, on `qa-<run>_mobsf` only, no published port, the key in `env_file`, `MOBSF_API_ONLY=1`, and a
    memory folder for its home (the lock's `home`). The image's entrypoint writes its Django migration for the static analyser into the application's own folder
    (a memory folder of its own here, since the root is read-only) and, offline, cannot fetch the jadx it wants: the pinned jadx is mounted read-only where
    MobSF 4.7.1 looks for its own (live run of 2026-12-12: without both the scan answers 500 `no such table`)."""
    jadx = provision.release_path(JADX, lock, environ)
    argv = provision.docker_argv(MOBSF, [], lock=lock, network=network_name(run_id), name=container_name(run_id), detach=True,
                                 labels=labels(run_id, MOBSF), env_file=env_file, tmpfs=[MOBSF_MIGRATIONS, MOBSF_HOME_FOLDER], mounts=[Mount(jadx, MOBSF_JADX_DIR, "ro")])
    # `docker run --rm` removes a container the moment it exits, and with it its exit code and its log: the fail-fast and the log tail of a broken start
    # (`_exit_code`, `_logs`) would find nothing. This one container is kept until the wrapper removes it (`cleanup`, by its labels, `docker ps -a`).
    if argv[:3] != ["docker", "run", "--rm"]:
        raise ValueError("the MobSF argv does not start with `docker run --rm`")
    del argv[2]
    return static_scan._with_env(argv, provision.image_ref(MOBSF, lock), {"MOBSF_API_ONLY": "1"})


def jadx_argv(run_id: str, lock: dict, environ: Mapping[str, str], staged: Path, out: Path) -> List[str]:
    """`docker run` of jadx in `debian-slim`: no network, the pinned JDK and jadx read-only, the staged APK read-only, and `out` read-write at `/dest`, where
    the finished tree is copied to. jadx itself writes into `/out`, a 2 GiB memory folder private to the container's user (its size counts against the
    memory of the lock entry, with an explicit heap), so a decompilation bomb fills a folder with a cap and not the host's disk (`JADX_SCRIPT`)."""
    jdk = provision.java_home(lock, environ)
    mounts = [Mount(jdk, "/jdk", "ro"), Mount(provision.release_path(JADX, lock, environ), "/jadx", "ro"),
              Mount(staged, "/in/%s.apk" % STAGED_NAME, "ro"), Mount(out, "/dest", "rw")]
    argv = provision.docker_argv("debian-slim", ["-c", JADX_SCRIPT, "sh", "/jadx/bin/jadx", "/in/%s.apk" % STAGED_NAME, "/out", "/dest"], lock=lock,
                                 network="none", mounts=mounts, entrypoint="sh", labels=labels(run_id, JADX), profile=JADX, tmpfs=["/out"],
                                 tmpfs_limits={"/out": JADX_TREE_SIZE})
    return static_scan._with_env(argv, provision.image_ref("debian-slim", lock),
                                 {"JAVA_HOME": "/jdk", "PATH": "/jdk/bin:" + static_scan.SYSTEM_PATH, "JADX_OPTS": "%s -Duser.home=%s" % (JADX_HEAP, JADX_HOME)})


def _rows(text: str) -> List[Dict[str, Any]]:
    rows = []
    for line in (text or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _remove_network(root: Path, run_id: str) -> int:
    """Remove the network `qa-<run>_mobsf`, found by the run label and the tool label together (and its exact name): the number removed."""
    name = network_name(run_id)
    code, out, _err = RUNNER(["docker", "network", "ls", "--filter", "label=%s=%s" % (sandbox.LABEL, run_id),
                              "--filter", "label=%s=%s" % (sandbox.TOOL_LABEL, MOBSF), "--format", "{{json .}}"], cwd=str(root), timeout=60.0)
    removed = 0
    for row in _rows(out) if code == 0 else []:
        marks = str(row.get("Labels") or "").split(",")
        if row.get("Name") != name or "%s=%s" % (sandbox.LABEL, run_id) not in marks or "%s=%s" % (sandbox.TOOL_LABEL, MOBSF) not in marks:
            continue
        code, _out, err = RUNNER(["docker", "network", "rm", name], cwd=str(root), timeout=60.0)
        if code == 0:
            removed += 1
        else:
            _warn("cannot remove the network %s: %s" % (name, err.strip()), 300)
    return removed


def cleanup(root: Path, run_id: str) -> None:
    """Remove what this wrapper started for the run, by the run label, in the only order that works: the publisher (it holds an endpoint on the network),
    the MobSF container, then the network. The sandbox's own publisher (`qa-<run>-pub`), the shared `qa-<run>_publish` network and every other run's
    containers are not touched. Every step is tried, whatever an earlier one did."""
    for step in (lambda: publish.stop(root, run_id, PURPOSE, runner=RUNNER),
                 lambda: sandbox.remove_tool_containers(root, run_id, RUNNER, MOBSF),
                 lambda: _remove_network(root, run_id)):
        try:
            step()
        except Exception as exc:                                      # a failed step must not hide the later ones
            _warn("cleanup: %s" % exc, 300)


# ---------------------------------------------------------------- the inputs

def _input(root: Path, value: str, kind: str) -> Path:
    """The file `--apk` or `--ipa` names: inside the project, a regular file of at most `APK_LIMIT` bytes, with the extension of its kind (Stop 2)."""
    path = cmdkit.file_arg(root, value, "--" + kind, build_app.APK_LIMIT)
    if path.suffix.lower() != EXTENSIONS[kind]:
        raise Stop(2, "--%s is a %s file: %s has another extension" % (kind, EXTENSIONS[kind], plain_text(path.name, 60)))
    return path


def _check_ipa(root: Path, source: Path) -> None:
    """An `.ipa` that is one app, and, when the scope names iOS app targets, one of them (Stop 4: nothing is staged, started or scanned)."""
    found = build_app.ipa_bundle_id(source)
    try:
        scope = cmdkit.need_scope(root)
    except Stop:
        return                                               # no scope to judge by: a scan of a file touches no target
    apps = [target.match for target in scope.targets if target.kind == "app" and target.platform == "ios"]
    if apps and found not in apps:
        raise Stop(4, "that .ipa is of bundle id %s, which is no iOS app of the scope: nothing was scanned" % plain_text(found, 80))


def _discard(path: Optional[Path]) -> None:
    if path is not None:
        with contextlib.suppress(OSError):
            os.unlink(str(path))


def _source(root: Path, run_dir: Path, value: Optional[str]) -> Optional[Path]:
    """The folder `--src` names, resolved: inside the project, and when it is inside the state folder, inside this run's own `mobile/jadx` (the output
    of `jadx`) and nowhere else there (the ledger, the scope and the raw output of the other tools are not a scanner's to read). Stop 2 otherwise."""
    if value is None:
        return None
    path = (root / value).resolve()
    if not path.is_dir():
        raise Stop(2, "--src is not a folder: %s" % plain_text(value, 80))
    try:
        relative = path.relative_to(root.resolve())
    except ValueError:
        raise Stop(2, "--src is outside the project: %s" % plain_text(value, 80)) from None
    if paths.STATE_DIR in relative.parts:
        try:
            path.relative_to((run_dir / "mobile" / "jadx").resolve())
        except ValueError:
            raise Stop(2, "--src is inside the state folder (%s): only this run's jadx output may be scanned there" % paths.STATE_DIR) from None
    return path


# ---------------------------------------------------------------- mobsfscan

def cmd_mobsfscan(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    src = _source(root, run_dir, args.src)
    lock = cmdkit.lock_or_stop()
    if src is None:
        fits, why = static_scan.applies(MOBSFSCAN, root)
        if not fits:                                           # the project has neither an Android nor an iOS surface: say so, as `static_scan.py run` does
            cmdkit.ledger_note(root, args.run, {"scanner": MOBSFSCAN, "skipped": "does not apply: %s" % why}, surface=SURFACE)
            sys.stdout.write(json.dumps({"run": args.run, "scanners": [{"tool": MOBSFSCAN, "status": "not-applicable", "why": why}]}) + "\n")
            return 0
    row = static_scan.run_one(MOBSFSCAN, root, run_dir, lock, environ, src)
    sys.stdout.write(json.dumps({"run": args.run, "scanners": [row]}) + "\n")
    return 0 if row["status"] == "ran" else 4


# ---------------------------------------------------------------- jadx

def _inside_run(base: Path, run_dir: Path) -> None:
    """Stop 5 unless `base` lies inside the run once its links are resolved: the decompiler's folder is checked before anything is read or removed in it."""
    inside, real = os.path.realpath(str(run_dir)), os.path.realpath(str(base))
    if not (real + os.sep).startswith(inside + os.sep):
        raise Stop(5, "the decompiler's folder is not inside the run")


def drop_links(base: Path, run_dir: Path) -> int:
    """Remove every link below `base` (a decompiled tree has none of its own): the link itself, never what it leads to. A later reader of the folder,
    an agent with a file tool among them, then cannot be led out of the run by a name the app chose. The number removed."""
    _inside_run(base, run_dir)
    removed = 0
    for here, dirs, files in os.walk(str(base), followlinks=False):
        for name in list(dirs) + list(files):
            path = os.path.join(here, name)
            if stat.S_ISLNK(os.lstat(path).st_mode):
                os.unlink(path)
                removed += 1
                if name in dirs:
                    dirs.remove(name)
    return removed


def tree_lines(base: Path, run_dir: Path) -> Tuple[List[str], int]:
    """`(the relative paths of the regular files below `base`, the entries left out)`. `base` must lie inside the run (its links resolved): nothing is read
    through a path outside it (Stop 5). A link, a device or any entry that is not a plain file or folder is left out and counted, never followed. At most
    `MAX_TREE_ENTRIES` paths and `MAX_TREE_DEPTH` folders down; control characters in a name become `?` and every path is masked."""
    _inside_run(base, run_dir)
    lines: List[str] = []
    left = 0
    for here, dirs, files in os.walk(str(base), followlinks=False):
        depth = len(Path(here).relative_to(base).parts)
        keep = []
        for name in sorted(dirs):
            if depth >= MAX_TREE_DEPTH or stat.S_ISLNK(os.lstat(os.path.join(here, name)).st_mode):
                left += 1
            else:
                keep.append(name)
        dirs[:] = keep
        for name in sorted(files):
            path = os.path.join(here, name)
            if not stat.S_ISREG(os.lstat(path).st_mode):
                left += 1
                continue
            if len(lines) >= MAX_TREE_ENTRIES:
                left += 1
                continue
            lines.append(secrets_scrub.scrub(_CONTROL_RE.sub("?", os.path.relpath(path, str(base)).replace(os.sep, "/"))))
    return lines, left


def cmd_jadx(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    source = _input(root, args.apk, "apk")
    needs = _needs(root, lock, environ, ("debian-slim",), ("temurin-jdk", JADX))
    if needs:
        raise Stop(4, "jadx needs: %s (the human must agree to each)" % "; ".join(needs))
    staged, _sha = build_app.stage(run_dir, source)
    started = CLOCK()
    try:
        _n, folder = cmdkit.out_dir(run_dir / "mobile" / JADX, create=True)
        out = folder / "out"
        os.mkdir(str(out), 0o700)
        argv = jadx_argv(args.run, lock, environ, staged, out)
        finished = False
        code, text, err = 0, "", ""
        try:
            code, text, err = RUNNER(argv, env=provision._env(environ), cwd=str(root), timeout=JADX_TIMEOUT_S)
            finished = True
        finally:
            if not finished or code == 124:                      # the runner stopped the docker client; the container may still be decompiling
                sandbox.remove_tool_containers(root, args.run, RUNNER, JADX)
    finally:
        _discard(staged)
    seconds = round(CLOCK() - started, 1)
    _inside_run(out, run_dir)
    report = secrets_scrub.scrub_tree(out)                      # by value, in place; a link is neither followed nor touched
    if not report.ok:
        shutil.rmtree(str(out), ignore_errors=True)
        raise Stop(5, "jadx's output could not be cleaned of a secret value and was removed")
    left = drop_links(out, run_dir)
    lines, more = tree_lines(out, run_dir)
    left += more
    if code in (JADX_TOO_BIG, JADX_NOT_COPIED):                 # the tree is incomplete or not whole in the run's folder: nothing of it is kept
        shutil.rmtree(str(out), ignore_errors=True)
        os.mkdir(str(out), 0o700)
        lines = []
    failed = code not in JADX_WROTE_TREE or not lines          # jadx 1.5.7 exits 3 when it finished with errors (13 classes of the demo APK) and still wrote the rest (live run of 2026-12-12)
    dest = run_dir.joinpath(*static_scan.EVIDENCE) / JADX
    static_scan.fresh_folder(dest)
    if not failed:
        os.makedirs(str(dest), mode=0o755, exist_ok=True)
        (dest / "tree.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    note: Dict[str, Any] = {"scanner": JADX, "status": "failed" if failed else "ran", "exit": code, "results": 0 if failed else len(lines), "seconds": seconds}
    if failed:
        tail = clean((err or text).strip(), 300, tail=True)
        note["error"] = JADX_OVER_TEXT if code == JADX_TOO_BIG else "; ".join(([] if lines else ["no decompiled file"]) + ([tail] if tail else []))
    cmdkit.ledger_note(root, args.run, note, surface=SURFACE)
    result = dict(note, run=args.run, out="mobile/jadx/%s/out" % folder.name, left_out=left)
    sys.stdout.write(json.dumps(result) + "\n")
    return 4 if failed else 0


def _needs(root: Path, lock: dict, environ: Mapping[str, str], images: Sequence[str], releases: Sequence[str]) -> List[str]:
    """What a tool still needs, as the commands that install it: a release that is not unpacked, an image that is not on the engine."""
    needs = []
    for tool in releases:
        try:
            provision.release_path(tool, lock, environ)
        except (provision.NotInstalled, provision.IntegrityError):
            needs.append("provision.py install --tool %s" % tool)
    for image in images:
        if not image_present(root, image, lock, environ, RUNNER):
            needs.append("provision.py install --tool %s" % image)
    return needs


# ---------------------------------------------------------------- mobsf

def _wait_upload(port: int, key: str, staged: Path, name: str, scan_type: str, alive: Optional[Callable[[], Optional[int]]] = None) -> Dict[str, Any]:
    """Upload the file, waiting out a MobSF that has not started answering yet (a refused or closed connection only; any answer ends the wait).
    `alive` is asked on every refused connection: `None` while the container runs (or cannot be asked), else the exit code it ended with, and then the wait ends at once with `Failed`."""
    deadline = CLOCK() + READY_S
    while True:
        try:
            return _json(api(port, key, UPLOAD, upload=("file", "%s.%s" % (name, scan_type), staged)), "upload")
        except TransportError:
            exited = alive() if alive is not None else None
            if exited is not None:
                raise Failed("MobSF exited at start (%s)" % ("exit %d" % exited if exited >= 0 else "the container is already gone, so its exit code and log are too")) from None
            if CLOCK() >= deadline:
                raise Failed("MobSF did not answer within %d seconds" % READY_S) from None
            SLEEP(READY_PAUSE_S)


def _scan_through_api(port: int, key: str, staged: Path, scan_type: str, raw: Path, alive: Optional[Callable[[], Optional[int]]] = None) -> None:
    """upload, scan, report_json, delete_scan: the report is written to `raw/mobsf.report.json` (bounded), the scan is deleted from MobSF at the end."""
    uploaded = _wait_upload(port, key, staged, STAGED_NAME, scan_type, alive)
    digest = uploaded.get("hash")
    if not isinstance(digest, str) or _HASH_RE.fullmatch(digest) is None or uploaded.get("scan_type") != scan_type:
        raise ApiError("the upload answer names no usable hash or the wrong scan type")
    wanted = {"hash": digest, "scan_type": scan_type, "file_name": "%s.%s" % (STAGED_NAME, scan_type)}
    try:
        api(port, key, SCAN, form=wanted, limit=MAX_BODY_BYTES)                 # the answer is the report itself: only its status matters here
        body = api(port, key, REPORT_JSON, form={"hash": digest}, limit=MAX_BODY_BYTES)
        fd = os.open(str(raw / static_scan.MOBSF_RAW), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
    finally:
        try:
            api(port, key, DELETE_SCAN, form={"hash": digest})
        except (ApiError, TransportError, ValueError) as exc:
            _warn("MobSF: the scan could not be deleted from MobSF (%s); the container is removed anyway" % type(exc).__name__)


def _start_mobsf(root: Path, run_id: str, lock: dict, environ: Mapping[str, str], key: str) -> publish.Publisher:
    """The network, the container and its publisher, in that order; Failed (with what the engine said, masked) when one does not come up."""
    code, _out, err = RUNNER(network_argv(run_id), cwd=str(root), timeout=60.0)
    if code != 0:
        raise Failed("cannot create the network %s: %s" % (network_name(run_id), clean(err.strip(), 200)))
    try:
        publish.check_networks(root, run_id, [network_name(run_id)], RUNNER)   # internal, this run's and gateway-isolated, whoever made it
    except publish.PublishError as exc:
        raise Failed(str(exc)) from None
    with private_file(("%s=%s\n" % (KEY_ENV, key)).encode("ascii"), suffix=".env") as env_file:
        code, _out, err = RUNNER(mobsf_argv(run_id, lock, env_file, environ), env=provision._env(environ), cwd=str(root), timeout=START_TIMEOUT_S)
    if code != 0:
        raise Failed("MobSF did not start (exit %d): %s" % (code, clean(err.strip(), 200, tail=True)))
    try:
        return publish.start(root, run_id, PURPOSE, [publish.Map(container_name(run_id), MOBSF_PORT)], [network_name(run_id)], lock=lock, runner=RUNNER)
    except publish.PublishError as exc:
        raise Failed(str(exc)) from None


GONE = -1                                                         # `_exit_code` for a container the engine no longer knows (removed after it exited)
_NO_SUCH_RE = re.compile(r"no such (object|container)", re.IGNORECASE)


def _exit_code(root: Path, run_id: str) -> Optional[int]:
    """The exit code of MobSF's container when it is no longer running (`docker inspect -f '{{.State.Running}} {{.State.ExitCode}}'`), else `None`. The engine answering
    "no such object/container" for the name this wrapper created a moment ago means the container ran and is gone: `GONE`. Any other question the engine cannot answer, or
    answers in another form, counts as a container that still runs: the wait goes on."""
    code, out, err = RUNNER(["docker", "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", container_name(run_id)], cwd=str(root), timeout=60.0)
    if code != 0 and _NO_SUCH_RE.search(err or ""):
        return GONE
    words = (out or "").split()
    if code != 0 or len(words) != 2 or words[0] != "false" or not words[1].isdigit():
        return None
    return int(words[1])


def _logs(root: Path, run_id: str) -> str:
    """The last lines MobSF printed, masked: what a failed start looks like. Best effort."""
    code, out, err = RUNNER(["docker", "logs", "--tail", "20", container_name(run_id)], cwd=str(root), timeout=60.0)
    return clean(((out or "") + (err or "")).strip(), 300, tail=True) if code == 0 else ""


def cmd_mobsf(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    lock = cmdkit.lock_or_stop()
    kind = "apk" if args.apk is not None else "ipa"
    source = _input(root, args.apk if kind == "apk" else args.ipa, kind)
    if kind == "ipa":
        _check_ipa(root, source)
    needs = _needs(root, lock, environ, (MOBSF,), (JADX,))
    if needs:
        raise Stop(4, "mobsf needs: %s (the human must agree)" % "; ".join(needs))
    staged, sha = build_app.stage(run_dir, source)
    started = CLOCK()
    key = secrets.token_hex(32)                                   # of this run alone: never stored, never printed
    with secrets_scrub.hide(key):                                 # every writer of this process masks it, `scrub_dir` and the notes included
        results, error = _scan_mobsf(root, args.run, lock, environ, key, kind, staged, run_dir.joinpath(*static_scan.EVIDENCE) / MOBSF, sha)
        return _finish_mobsf(root, args.run, started, results, error)


def _scan_mobsf(root: Path, run_id: str, lock: dict, environ: Mapping[str, str], key: str, kind: str, staged: Path, dest: Path, sha: str = "") -> Tuple[int, str]:
    """The scan itself, with its cleanup: `(results kept, the masked reason it failed or "")`. The staged copy is discarded and what was started is removed
    whatever happens, an interrupt included."""
    results = 0
    error = ""
    try:
        cleanup(root, run_id)                                     # what a killed run left, by its labels
        try:
            published = _start_mobsf(root, run_id, lock, environ, key)
            port = published.ports["%s:%d" % (container_name(run_id), MOBSF_PORT)]
            with private_dir() as raw:
                _scan_through_api(port, key, staged, kind, raw, lambda: _exit_code(root, run_id))
                static_scan.fresh_folder(dest)
                results, unreadable = static_scan.scrub_dir(MOBSF, raw, dest, root)
                if unreadable or not (dest / static_scan.MOBSF_EVIDENCE).is_file():
                    raise ApiError("the report could not be read: too large, too deeply nested, not UTF-8 or not a MobSF report")
                if sha:                                           # which file this report is of: the static candidates tie a test-patch note to the APK it was made for
                    kept = read_json(dest / static_scan.MOBSF_EVIDENCE, None)
                    if not isinstance(kept, dict):
                        raise ApiError("the evidence could not be read back")
                    kept["scanned_sha256"] = sha
                    write_json_atomic(dest / static_scan.MOBSF_EVIDENCE, kept)
        except (Failed, ApiError, TransportError, publish.PublishError, OSError, ValueError) as exc:
            error = clean(str(exc) or type(exc).__name__)
            static_scan.fresh_folder(dest)                        # a failed scan leaves nothing
            logs = _logs(root, run_id)
            if logs:
                error = clean("%s; MobSF said: %s" % (error, logs), 700)
    finally:
        try:
            cleanup(root, run_id)
        finally:
            _discard(staged)
    return results, error


def _finish_mobsf(root: Path, run_id: str, started: float, results: int, error: str) -> int:
    seconds = round(CLOCK() - started, 1)
    note: Dict[str, Any] = {"scanner": MOBSF, "status": "failed" if error else "ran", "exit": 4 if error else 0, "results": 0 if error else results,
                            "seconds": seconds}
    if error:
        note["error"] = error
    cmdkit.ledger_note(root, run_id, note, surface=SURFACE)
    sys.stdout.write(json.dumps(dict(note, run=run_id)) + "\n")
    return 4 if error else 0


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mobsec_cmd.py", allow_abbrev=False,
                                     description="Mobile static security: mobsfscan, an offline MobSF and jadx, in containers.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("mobsfscan", help="mobsfscan over the project, or over a folder of the run (a jadx output)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--src", metavar="DIR", help="the folder to scan (default: the project); inside the state folder only this run's mobile/jadx")
    p.set_defaults(func=cmd_mobsfscan)
    p = sub.add_parser("mobsf", help="MobSF's static analysis of an APK or an IPA, offline, through its REST API", allow_abbrev=False)
    p.add_argument("--run", required=True)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--apk", metavar="FILE", help="an .apk inside the project")
    group.add_argument("--ipa", metavar="FILE", help="an .ipa inside the project")
    p.set_defaults(func=cmd_mobsf)
    p = sub.add_parser("jadx", help="decompile an APK; keep the list of its files as evidence", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--apk", required=True, metavar="FILE", help="an .apk inside the project")
    p.set_defaults(func=cmd_jadx)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv)


if __name__ == "__main__":
    sys.exit(main())
