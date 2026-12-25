"""The app's traffic through an allowlisted proxy, turned into an OpenAPI draft and app-model nodes: `traffic_cmd.py ca-install`, `capture` and `openapi`.

The proxy is the pinned `mitmdump` and it runs where the emulator runs: on this machine for `local-kvm`, on the host for `remote-kvm` (started with the ssh command line
`kvm.Host.command` builds, from the pinned install under the login's home folder), listening on that machine's loopback address and nowhere else. The device reaches it only
through `adb reverse tcp:P tcp:P` and the global proxy `127.0.0.1:P`; the emulator's host alias (`10.0.2.2`) is never used, and the app's traffic leaves from the emulator's
host and never passes through this machine.

- `ca-install` makes the run's CA (one self-signed certificate that mitmproxy loads as its own, `runs/<run>/mobile/traffic/ca/`, mode 0700) and puts it into the system
  trust store of the running emulator with `assets/android/install-system-ca.sh` (it needs `adb root`, so a `google_apis` image: TOOLS 5.6). Everything on the device is a
  guarded adb command at the class it needs (`adbtool.guarded`: `mutate`); the script and the certificate go to random names and are removed afterwards. It then verifies
  the install with one request through the proxy. A failure is a failed note with the hint to use the API 34 image, never an empty capture.
- `capture --seconds N [--flow FILE [--role NAME]]` starts `mitmdump --listen-host 127.0.0.1 -s assets/mitm/allowlist.py` through the guard at class `observe` with the window as its
  limit, makes the reverse and sets the device's proxy (class `mutate`), optionally runs one Maestro flow inside the window, and in `finally` clears the proxy
  (`settings put global http_proxy :0`), removes the reverse, stops the proxy, fetches the raw flows and deletes them on both sides. The allow list comes from the app
  target's `backends` (each covered by a `host` target or a `url` target of the same scheme, host and port, the rule of `origins.build`) and the scope's `third_party`
  origins, and is handed to the addon as a 0600 file by path only; a connection to anything else is killed before the proxy opens one upstream. `strip_har` keeps no body and
  no value of `Authorization`, `Cookie`, `Set-Cookie` or a token-named header, and the result passes `secrets_scrub.scrub_tree` before `runs/<run>/api/device.har` lands. A run in
  which only TLS handshakes failed is reported as pinned, with no entry and no claim.
- `openapi` runs `api_cmd.py har2openapi` on that file with the backend origin that the capture saw most as the prefix, then `app_model.py import-har`: the app's API joins the
  api surface and `role_matrix.py build --spec`.

Exit codes: 0 ok, 2 usage, 4 refused or unavailable (a failed capture, a CA that could not be installed), 5 bad state, 124 to 127 as the guard reports them.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import contextlib
import hashlib
import io
import json
import math
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts", _HERE.parents[1] / "api-qa" / "scripts", _HERE.parents[1] / "web-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

import adbtool  # noqa: E402
import api_cmd  # noqa: E402
import app_model  # noqa: E402
import cmdkit  # noqa: E402
import importkit  # noqa: E402
from cmdkit import Stop  # noqa: E402
import cmdline  # noqa: E402
import common  # noqa: E402
from common import write_json_atomic  # noqa: E402
import devstate  # noqa: E402
from devstate import Device, DeviceStateError  # noqa: E402
import kvm  # noqa: E402
import maestro_cmd  # noqa: E402
from masking import mask_text, plain_text  # noqa: E402
import origins  # noqa: E402
import provision  # noqa: E402
import scope as scope_module  # noqa: E402
import secrets_scrub  # noqa: E402

SURFACE = "android"
TOOL = "traffic"
PROXY_CLASS = "observe"                   # the capture proxy sends nothing of its own: it relays what the app sends, and only to the allow list
DRY_SCHEMA = "deep-qa/traffic-dry-run@1"
ALLOW_SCHEMA = "deep-qa/proxy-allowlist@1"
FOLDER = ("mobile", "traffic")
CA_FOLDER = "ca"
CA_PEM, CA_CERT = "mitmproxy-ca.pem", "mitmproxy-ca-cert.pem"     # the names mitmproxy reads from its configuration folder, and the certificate alone
ACTIVE_FILE = "active.json"
HAR_FILE = "device.har"
RAW_HAR = "raw.har"
RENEW_BEFORE_S = 3600                    # a CA that ends within this many seconds is made again
ASSETS = _HERE.parent / "assets"
ADDON = ASSETS / "mitm" / "allowlist.py"
CA_SCRIPT = ASSETS / "android" / "install-system-ca.sh"
LOOPBACK = kvm.LOOPBACK
MIN_WINDOW_S, MAX_WINDOW_S = 5, 900
SETUP_S = 60.0                            # what the guard's limit on the proxy allows beyond the window: its start and its shutdown
VERIFY_S = 60
LISTEN_TRIES = 3                          # `kvm.check_reverse_listeners` waits ten seconds each time
LISTEN_POLL_S = 0.5
LISTEN_WAIT_S = 30.0
ADB_TIMEOUT_S = 60.0
ROOT_TIMEOUT_S = 120.0
PUSH_TIMEOUT_S = 120.0
SCRIPT_TIMEOUT_S = 180.0
CURL_TIMEOUT_S = 60.0
OPENSSL_TIMEOUT_S = 60.0
RAW_LIMIT = 32 * 1024 ** 2                # the raw flows that are fetched and read at most; a longer capture is a shorter window
LOG_LIMIT = 1024 ** 2
PORT_LOW, PORT_HIGH = 20000, 60000
TOKEN_RE = re.compile(r"[0-9a-f]{12}", re.ASCII)
HASH_RE = re.compile(r"[0-9a-f]{8}", re.ASCII)
LISTEN_RE = re.compile(r"^LISTEN\s+\S+\s+\S+\s+(\S+):(\d+)\s", re.M)
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR")
HINT_API34 = "the system CA could not be installed on this image: use the API 34 google_apis image (device.py up --api 34); the method of TOOLS 5.6 is unverified on API 35"
CA_DONE = "deep-qa-ca: installed"
HANDSHAKE_FAILED = re.compile(r"Client TLS handshake failed", re.I)
BLOCKED_LINE = re.compile(r"deep-qa-blocked (\S{1,253}):(\d{1,5})")
MAX_BLOCKED_SHOWN = 20
# what `strip_har` keeps
MAX_ENTRIES = 5000
MAX_HEADERS = 64
MAX_URL = 2000
MAX_VALUE = 200
CREDENTIAL_HEADER = re.compile(r"auth|cookie|token|secret|key|pass|session|sid|jwt|bearer|credential|csrf|xsrf|sign", re.I)
_URL_SCHEMES = ("http", "https", "ws", "wss")
_NUMBER_LIMIT = 10 ** 9


# ---------------------------------------------------------------- the seams (a test never runs mitmdump, openssl, adb, Maestro or ssh)

def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((LOOPBACK, 0))
        return int(probe.getsockname()[1])


def _run_flow(root: Path, run_id: str, flow: str, role: Optional[str] = None) -> Tuple[int, str]:
    """The Maestro command of this plugin, in this process: `(its exit code, what it printed)`. `role` (`capture --role`) is passed on as `maestro_cmd.py test --role NAME`."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = maestro_cmd.main(["--root", str(root), "test", "--run", run_id, "--flow", flow] + (["--role", role] if role else []))
    return code, out.getvalue()


FREE_LOCAL_PORT: Callable[[], int] = _free_loopback_port
RUN_FLOW: Callable[..., Tuple[int, str]] = _run_flow                     # (root, run_id, flow, role=None)


class Problem(Exception):
    """A capture or an install that did not work, with the reason the note carries (never a value, a host or a path of a leased machine)."""

    def __init__(self, message: str, hint: Optional[str] = None) -> None:
        super().__init__(message)
        self.hint = hint


class TooLarge(Exception):
    """The raw flows are larger than `RAW_LIMIT`."""


# ---------------------------------------------------------------- the allow list

def _covers(entry: Mapping[str, Any], origin: Tuple[str, str, int]) -> bool:
    """The rule of `origins.build` and of the scope: a `host` target (scheme `*`, port `*`) covers any scheme and port of its host, a `url` target the same scheme, host and port."""
    scheme, host, port = origin
    scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    return entry["scheme"] in ("*", scheme) and entry["port"] in ("*", port) and entry["host"] == host


def allow_pairs(scope: Any, app: str) -> Tuple[List[Tuple[str, int]], List[str]]:
    """`(the host and port pairs the proxy lets through, the backends it could not list)`: the app target's `backends` that a `host` or `url` target of the scope covers, and every `third_party`
    origin. A backend that the browser policy of `origins.build` cannot cover (a wildcard host, a name that is not plain ASCII) is left out and named, never guessed."""
    view = scope_module.public_view(scope)
    policy = origins.build(view)
    target = next((t for t in view["targets"] if t["kind"] == "app" and t["match"] == app), None)
    pairs: List[Tuple[str, int]] = []
    left: List[str] = []

    def add(host: str, port: int) -> None:
        if (host, port) not in pairs:
            pairs.append((host, port))

    for text in (target["backends"] if target is not None else []):
        origin = origins.parse_origin(text)
        if origin is not None and any(_covers(entry, origin) for entry in policy["targets"]):
            add(origin[1], origin[2])
        else:
            left.append(plain_text(text, 100))
    for entry in policy["third_party"]:
        add(entry["host"], int(entry["port"]))
    return pairs, left


def backend_origins(scope: Any, app: str) -> List[Tuple[Tuple[str, str, int], str]]:
    """The app target's backends as `((scheme, host, port), the origin as the scope writes it)`."""
    out = []
    for target in scope.targets:
        if target.kind == "app" and target.match == app:
            for text in target.backends:
                parsed = origins.parse_origin(text)
                if parsed is not None:
                    out.append((parsed, text))
    return out


# ---------------------------------------------------------------- what is kept of a capture

def _text(value: object, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _whole(value: object, low: int = -1) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and low <= value < _NUMBER_LIMIT else low


def _seconds(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and 0 <= value < _NUMBER_LIMIT else 0.0


def _url(value: object) -> Tuple[str, List[str]]:
    """`(the URL without user-info, query values or fragment, the names of the query)`; `("", [])` for anything that is not an http(s) or ws(s) URL."""
    text = _text(value, MAX_URL)
    try:
        parts = urlsplit(text)
        host = parts.hostname
    except ValueError:
        return "", []
    if parts.scheme not in _URL_SCHEMES or not host:
        return "", []
    names = [name for name, _value in parse_qsl(parts.query, keep_blank_values=True)][:MAX_HEADERS]
    query = "&".join("%s=" % quote(name, safe="") for name in names)
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, query, "")), names


_QUERY_IN_TEXT = re.compile(r"\?([^\s\"'<>#]*)")
_FRAGMENT_IN_TEXT = re.compile(r"#[^\s\"'<>]*")
_USERINFO_IN_TEXT = re.compile(r"(//)[^/\s\"'<>@]*@")


_TOKEN_SEGMENT = re.compile(r"(?<!/)/([A-Za-z0-9._~-]{24,})(?=$|[/?#\s\"'<>;,])")


def _token_segment(found: "re.Match[str]") -> str:
    """A long path segment of a link that mixes letters and digits, or is a JWT, is a token (`/reset/<token>`): it is not kept."""
    segment = found.group(1)
    token = segment.startswith("eyJ") or (any(c.isdigit() for c in segment) and any(c.isalpha() for c in segment))
    return "/***" if token else found.group(0)


def _links_cleaned(value: str) -> str:
    """`value` with every query value, fragment and user-info that a link in it carries removed (the query's names stay), and every path segment that is a token: a `Location` of an OAuth redirect (`/cb?code=...`), a
    `Referer` or `Origin`, a `Link`, a `Refresh`, whatever the header is called, may be relative, and several links may stand in one value."""
    value = _FRAGMENT_IN_TEXT.sub("", _USERINFO_IN_TEXT.sub(r"\1", value))
    value = _QUERY_IN_TEXT.sub(lambda found: "?" + "&".join(name.partition("=")[0] + "=" for name in found.group(1).split("&") if name), value)
    return _TOKEN_SEGMENT.sub(_token_segment, value)


def _header_value(value: str) -> str:
    """A header value as it is kept: cleaned of what a link in it carries, then masked by shape, always in that order and both: a token in a path, or a `Bearer` credential in the
    same value, is not a query value. A cleaned URL may lose more than it had to (`mask_text` cuts `host:8443/cb?code=` as if it were a secret field): that is accepted."""
    return mask_text(_links_cleaned(value))


def _headers(items: object) -> List[Dict[str, str]]:
    kept: List[Dict[str, str]] = []
    for item in items[:MAX_HEADERS] if isinstance(items, list) else []:
        name = _text(item.get("name"), 100) if isinstance(item, dict) else ""
        if name:
            kept.append({"name": name, "value": "" if CREDENTIAL_HEADER.search(name) else _header_value(_text(item.get("value"), MAX_VALUE))})
    return kept


def strip_har(data: dict) -> dict:
    """A HAR 1.2 document with what a test of the API needs and nothing it should not keep.

    Kept per entry: when and how long, the method, the URL (no user-info, no query value, no fragment) and its query names, the status, the protocol versions, the sizes, the media type
    and the headers. Dropped: every request and response body (`postData`, `content.text`), every cookie, and the value of `Authorization`, `Cookie`, `Set-Cookie` and any header whose
    name says token, secret, key, password, session, signature or the like (the header stays, its value is empty). At most `MAX_ENTRIES` entries, `MAX_HEADERS` headers each, and every
    string is cut. ValueError when `data` is not a HAR file."""
    log = data.get("log") if isinstance(data, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    if not isinstance(entries, list):
        raise ValueError("the capture is not a HAR file")
    kept: List[dict] = []
    for entry in entries:
        request = entry.get("request") if isinstance(entry, dict) else None
        response = entry.get("response") if isinstance(entry, dict) else None
        if not isinstance(request, dict) or not isinstance(response, dict):
            continue
        url, names = _url(request.get("url"))
        method = _text(request.get("method"), 16).upper()
        if not url or re.fullmatch(r"[A-Z]+", method) is None:
            continue
        content = response.get("content") if isinstance(response.get("content"), dict) else {}
        elapsed = _seconds(entry.get("time"))
        kept.append({
            "startedDateTime": _text(entry.get("startedDateTime"), 40), "time": elapsed,
            "request": {"method": method, "url": url, "httpVersion": _text(request.get("httpVersion"), 16), "cookies": [], "headers": _headers(request.get("headers")),
                        "queryString": [{"name": name, "value": ""} for name in names], "headersSize": -1, "bodySize": _whole(request.get("bodySize"))},
            "response": {"status": _whole(response.get("status"), 0), "statusText": _text(response.get("statusText"), 64), "httpVersion": _text(response.get("httpVersion"), 16),
                         "cookies": [], "headers": _headers(response.get("headers")),
                         "content": {"size": _whole(content.get("size")), "mimeType": _text(content.get("mimeType"), 100)},
                         "redirectURL": _url(response.get("redirectURL"))[0], "headersSize": -1, "bodySize": _whole(response.get("bodySize"))},
            "cache": {}, "timings": {"send": 0, "wait": elapsed, "receive": 0}})
        if len(kept) >= MAX_ENTRIES:
            break
    document: Dict[str, Any] = {"version": "1.2", "creator": {"name": "deep-qa-traffic", "version": "1"}, "entries": kept}
    if len(entries) > len(kept) and len(kept) >= MAX_ENTRIES:
        document["comment"] = "the first %d of %d entries" % (len(kept), len(entries))
    return {"log": document}


def store_har(root: Path, run_dir: Path, har: dict) -> Path:
    """`runs/<run>/api/device.har` from an already stripped HAR: written to a private folder of the run, cleaned of the run's secret values (`secrets_scrub.scrub_tree`), and only then
    moved to its name. Stop 5 when a value could not be removed."""
    api = run_dir / "api"
    os.makedirs(str(api), mode=0o755, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".har-", dir=str(api)))
    try:
        staged = staging / HAR_FILE
        write_json_atomic(staged, har)
        report = secrets_scrub.scrub_tree(staging, root)
        if not report.ok:
            raise Stop(5, "the capture held a secret value that could not be removed: nothing was kept")
        if not staged.is_file():
            raise Stop(5, "the capture held a secret value and was removed: nothing was kept")
        target = api / HAR_FILE
        write_json_atomic(target, common.read_json(staged, None))
        os.chmod(str(target), 0o600)
        return target
    finally:
        shutil.rmtree(str(staging), ignore_errors=True)


# ---------------------------------------------------------------- the CA

def private_folder(run_dir: Path, parts: Sequence[str], create: bool = True) -> Optional[Path]:
    """The folder `run_dir/<parts>`, made with mode 0700 where it is missing, one component at a time with `lstat`: a link at any component (`mobile`, `traffic`, `ca`) is refused
    (Stop 4), the rule of `devstate.forget_authority`, so that a key is never written outside the run through one. The mode of the last component is set after that check.
    With `create=False` nothing is made or changed: a missing component gives None, a link is still refused."""
    here = run_dir
    for part in parts:
        here = here / part
        try:
            mode = os.lstat(str(here)).st_mode
        except FileNotFoundError:
            if not create:
                return None
            os.mkdir(str(here), 0o700)
            continue
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            raise Stop(4, "%s of the run is a link or not a folder: remove it by hand, the capture will not write through it" % "/".join(parts[:parts.index(part) + 1]))
    if create:
        os.chmod(str(here), 0o700)
    return here


CA_KEY = "key.pem"                                   # a name the CA's folder never keeps: openssl writes it into a folder of its own, and a link planted here is refused


def _kind(path: Path) -> Optional[str]:
    """`None` for a path that is not there, `"file"` for a regular file, `"other"` for anything else (a link is never followed: `lstat`)."""
    try:
        mode = os.lstat(str(path)).st_mode
    except FileNotFoundError:
        return None
    return "file" if stat.S_ISREG(mode) else "other"


def _refuse_other(path: Path) -> str:
    kind = _kind(path)
    if kind == "other":
        raise Stop(4, "%s of the run's CA folder is a link or not a regular file: remove it by hand, the key will not be written through it" % path.name)
    return kind or ""


def authority_files(folder: Path) -> bool:
    """Whether the CA's two files are both there as regular files; Stop 4 naming a file that is a link or something else (checked with `lstat`, never followed)."""
    kinds = (_refuse_other(folder / CA_PEM), _refuse_other(folder / CA_CERT))          # both are looked at, so a link at the second is refused too
    return kinds == ("file", "file")


def make_ca(run_dir: Path, environ: Mapping[str, str]) -> Tuple[Path, str]:
    """`(the folder of the run's CA, the file name the system store gives it)`. The CA is made once per run (a later call reuses it, so a capture after a second `ca-install`
    still signs with the certificate the device trusts; `device.py down` and `recover` delete it, so the key does not outlive the device; one that is expired or ends within an hour is made again): `openssl req` writes a
    certificate good for a day and its key into a fresh private folder inside the CA's folder, and the two are joined into the file mitmproxy loads as its own authority and
    placed with `O_EXCL|O_NOFOLLOW`; a link at any of the three names is refused (Stop 4). The name is `<subject_hash_old>.0`. Problem when openssl cannot do it."""
    folder = private_folder(run_dir, FOLDER + (CA_FOLDER,))
    assert folder is not None
    env = kvm.ssh_env(environ)
    cert = folder / CA_CERT
    _refuse_other(folder / CA_KEY)
    have = authority_files(folder)
    if have and not authority_valid(cert, environ, RENEW_BEFORE_S):
        have = False                                                        # expired, or about to: a new one (and `ca-install` puts it on the device)
    if not have:
        for stale in (folder / CA_PEM, cert, folder / CA_KEY):             # a regular file only: `_refuse_other` stopped a link above
            if _kind(stale) == "file":
                os.unlink(str(stale))
        work = Path(tempfile.mkdtemp(prefix=".make-", dir=str(folder)))
        try:
            os.chmod(str(work), 0o700)
            key, made = work / CA_KEY, work / CA_CERT
            argv = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "1", "-subj", "/CN=deep-qa proxy CA",
                    "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(key), "-out", str(made)]
            code, _out, _err = kvm.run(argv, env, OPENSSL_TIMEOUT_S)
            if code != 0 or _kind(key) != "file" or _kind(made) != "file":
                raise Problem("openssl could not make the proxy's CA (exit %d): this machine needs openssl 1.1.1 or newer" % code)
            key_bytes, cert_bytes = _read_regular(key, 1 << 20), _read_regular(made, 1 << 20)
            for target in (folder / CA_PEM, cert):                          # the names were checked above; the open itself refuses a link and anything that exists
                if _kind(target) is not None:
                    raise Stop(4, "%s of the run's CA folder appeared while the CA was made: remove it by hand" % target.name)
            _write_new(folder / CA_PEM, key_bytes + cert_bytes)
            _write_new(cert, cert_bytes)
        finally:
            shutil.rmtree(str(work), ignore_errors=True)
    code, out, _err = kvm.run(["openssl", "x509", "-inform", "PEM", "-subject_hash_old", "-noout", "-in", str(cert)], env, OPENSSL_TIMEOUT_S)
    name = out.strip().splitlines()[0] if out.strip() else ""
    if code != 0 or HASH_RE.fullmatch(name) is None:
        raise Problem("openssl could not name the CA's certificate (exit %d)" % code)
    return folder, name + ".0"


def authority_valid(cert: Path, environ: Mapping[str, str], margin: int) -> bool:
    """Whether the CA's certificate is still good `margin` seconds from now (`openssl x509 -checkend`; exit 0 is yes). An answer that cannot be had counts as no."""
    code, _out, _err = kvm.run(["openssl", "x509", "-checkend", "%d" % margin, "-noout", "-in", str(cert)], kvm.ssh_env(environ), OPENSSL_TIMEOUT_S)
    return code == 0


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(data)


def _write_new(path: Path, data: bytes) -> None:
    """A new 0600 file that must not exist: `O_EXCL` fails on any existing name, a link included, and `O_NOFOLLOW` refuses one in the last place."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(data)


def _read_regular(path: Path, limit: int) -> bytes:
    """The bytes of a regular file of at most `limit` bytes, opened without following a link; TooLarge, or OSError for a file that is not there."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular file")
        if info.st_size > limit:
            raise TooLarge()
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)


# ---------------------------------------------------------------- where the proxy runs

def render(path: str) -> str:
    """`path` as a shell word on the host, its stand-in home folder replaced by the host's `$HOME`."""
    return kvm._render(path)


class Site:
    """The machine of the emulator and the private folder (mode 0700) that a session keeps its files in: the CA, the allow list and the raw flows (and, on a host, the addon). On
    `local-kvm` it is `runs/<run>/mobile/traffic/session-<token>` of this run, and the proxy loads the plugin's own `assets/mitm/allowlist.py` by its real path (the guard reads the
    capture as `observe` only in that form: `tools.mitm_class`); on `remote-kvm` it is `~/.cache/deep-qa/traffic-<token>` on the host, reached with the ssh command lines of
    `kvm.Host`, with a copy of the addon in it, and the same `session-<token>` folder of the run here holds the proxy's log and the lease's ssh configuration. The token is in the
    name of both, so a leftover can be found again."""

    def __init__(self, dev: Device, root: Path, run_id: str, lock: dict, environ: Mapping[str, str], token: str, traffic: Optional[Path] = None) -> None:
        self.dev, self.lock, self.environ, self.token = dev, lock, environ, token
        self.traffic = traffic if traffic is not None else cmdkit.need_run(root, run_id).joinpath(*FOLDER)
        self.remote = dev.backend == "remote-kvm"
        self.host: Optional[kvm.Host] = None
        if self.remote:
            self.host = kvm.host_from_lease(root, run_id, str(dev.lease), environ) if dev.ssh == "lease" else kvm.host_from_env(root, run_id, environ)
            if self.host.alias is None and cmdline.is_ip_literal(self.host.target):
                raise Stop(4, "the host is named by a bare IP address: the guard reads an address on a command line as a target of its own and refuses it; name the host as "
                              "login@address or by a name of your ssh configuration (DEEP_QA_KVM_SSH). A lease's machine needs no such name: the capture reaches it by an alias")
        self.local_dir: Optional[Path] = None
        self.remote_dir = "%s/.cache/deep-qa/traffic-%s" % (kvm.HOME_MARK, token)       # in the home-folder form `render` takes
        self.made = False
        self.config_file = "ssh_config"                  # the lease's alias configuration, in the private folder here

    # ---- paths as the machine of the proxy writes them
    @property
    def folder(self) -> str:
        return self.remote_dir if self.remote else str(self.local_dir)

    def path(self, name: str) -> str:
        return "%s/%s" % (self.folder, name)

    # ---- the folder
    def session_dir(self) -> Path:
        """This session's folder of the run (the folder is made by `make`; a dry run only shows the path)."""
        return self.traffic / ("session-%s" % self.token)

    def make(self) -> None:
        self.local_dir = self.session_dir()
        self.made = True
        os.mkdir(str(self.local_dir), 0o700)                          # the run's `mobile/traffic` folder is a real private folder here (`private_folder`); an existing one is an error
        if self.remote and self.host is not None and self.host.alias is not None:          # a lease: the guarded command line names an alias, never the address
            _write_private(self.local_dir / self.config_file, self.host.alias_config().encode("utf-8"))
        if self.remote:
            script = "umask 077; mkdir -p \"$HOME\"/.cache/deep-qa && mkdir -m 700 %s && mkdir -m 700 %s" % (render(self.remote_dir), render(self.remote_dir + "/conf"))
            self._remote(script, 60.0, "making the private folder")
        else:
            os.mkdir(str(self.local_dir / "conf"), 0o700)

    def put(self, name: str, data: bytes) -> None:
        if self.remote:
            self._remote("umask 077; cat > %s" % render(self.path(name)), 60.0, "copying a file", input=data.decode("utf-8"))
        else:
            _write_private(self.local_dir / name, data)               # type: ignore[operator]

    def get(self, name: str) -> Optional[bytes]:
        """The bytes of a file of the folder, or None when it is not there. TooLarge past `RAW_LIMIT`; Stop 5 when what came over ssh does not match its sha256."""
        if not self.remote:
            try:
                return _read_regular(self.local_dir / name, RAW_LIMIT)           # type: ignore[operator]
            except FileNotFoundError:
                return None
        target = render(self.path(name))
        script = ("f=%s; [ -f \"$f\" ] || exit 3; n=$(wc -c < \"$f\"); [ \"$n\" -le %d ] || exit 4; echo \"$(sha256sum < \"$f\" | cut -d' ' -f1)\"; cat \"$f\"" % (target, RAW_LIMIT))
        code, out = kvm.remote(self.host, self.lock, script, 300.0, environ=self.environ)       # type: ignore[arg-type]
        if code == 3:
            return None
        if code == 4:
            raise TooLarge()
        if code != 0:
            raise kvm.ssh_failure("fetching the capture", code)
        digest, _newline, body = out.partition("\n")
        data = body.encode("utf-8")
        if hashlib.sha256(data).hexdigest() != digest.strip():
            raise Stop(5, "the capture that came over ssh does not match its sha256: it was not read")
        return data

    def stop_remote_proxy(self) -> int:
        """Stop the proxy on the host: its process id is in the folder, and the process is signalled only when its command line shows this session's addon file."""
        d = render(self.remote_dir)
        marker = shlex.quote("/.cache/deep-qa/traffic-%s/allowlist.py" % self.token)
        script = ("p=$(cat %s/pid 2>/dev/null) || exit 0; ours() { tr '\\0' ' ' < /proc/$p/cmdline 2>/dev/null | grep -q -F -- %s; }; "
                  "if ours; then kill -TERM $p; i=0; while [ $i -lt 20 ] && ours; do sleep 1; i=$((i+1)); done; if ours; then kill -KILL $p; fi; fi" % (d, marker))
        code, _out = kvm.remote(self.host, self.lock, script, 60.0, environ=self.environ)       # type: ignore[arg-type]
        return code

    def remove(self) -> List[str]:
        """Delete the folder on both sides; the names of the sides that could not be cleaned (empty when both are gone)."""
        left: List[str] = []
        if self.remote and self.host is not None:
            try:
                code, _out = kvm.remote(self.host, self.lock, "rm -rf %s; test ! -e %s" % (render(self.remote_dir), render(self.remote_dir)), 60.0, environ=self.environ)
            except Stop:
                code = 1
            if code != 0:
                left.append("the host")
        if self.local_dir is not None:
            shutil.rmtree(str(self.local_dir), ignore_errors=True)
            if self.local_dir.exists():
                left.append("this machine")
        return left

    def _remote(self, script: str, timeout: float, what: str, input: Optional[str] = None) -> None:
        code, _out = kvm.remote(self.host, self.lock, script, timeout, input=input, environ=self.environ)      # type: ignore[arg-type]
        if code != 0:
            raise kvm.ssh_failure(what, code)

    # ---- the proxy
    def remote_host(self) -> kvm.Host:
        """How to reach the host of a remote run."""
        assert self.host is not None
        return self.host

    def mitmdump_path(self, installed: bool = True) -> str:
        """The pinned `mitmdump` on the machine of the proxy, in the form `proxy_words` takes. On this machine it must be installed (Stop 4), unless `installed` is false (a dry run
        shows where it would be); on a host it is where `provision.py` puts it under the login's home folder, and `preflight` checks it."""
        lock = self.lock
        if self.remote:
            return (provision.install_dir("mitmproxy", lock, {"HOME": kvm.HOME_MARK}) / lock["tools"]["mitmproxy"]["bins"]["mitmdump"]).as_posix()
        if not installed:
            return str(provision.install_dir("mitmproxy", lock, self.environ) / lock["tools"]["mitmproxy"]["bins"]["mitmdump"])
        try:
            return str(provision.bin_path("mitmproxy", "mitmdump", lock, self.environ))
        except (provision.NotInstalled, ValueError):
            raise Stop(4, "the pinned mitmproxy is not installed: run provision.py install --tool mitmproxy --yes (it needs Python 3.12; the human must agree)")

    def preflight(self) -> None:
        """On a host: the pinned `mitmdump`, `timeout` and `sha256sum` are there; Stop 4 names the one that is not."""
        if not self.remote:
            return
        code, _out = kvm.remote(self.host, self.lock, "test -x %s || exit 21; command -v timeout >/dev/null 2>&1 || exit 22; command -v sha256sum >/dev/null 2>&1 || exit 23"
                                % render(self.mitmdump_path()), 60.0, environ=self.environ)       # type: ignore[arg-type]
        reason = {21: "the pinned mitmproxy is not installed on the host (lease.py prepare installs it, a host prepared by hand needs provision.py install --tool mitmproxy)",
                  22: "the host has no `timeout` (coreutils)", 23: "the host has no `sha256sum` (coreutils)"}.get(code)
        if reason is not None:
            raise Stop(4, reason)
        if code != 0:
            raise kvm.ssh_failure("checking the host for the proxy", code)

    def proxy_words(self, mitmdump: str, port: int) -> List[str]:
        """The proxy's command line after the program: loopback only, this session's configuration folder, addon, allow list and HAR file, and no per-flow log lines (`flow_detail=0`).
        The addon is the plugin's own file by its real path on this machine, and the session's copy on a host: the only two forms the guard reads as `observe` (`tools.mitm_class`)."""
        addon = self.path("allowlist.py") if self.remote else os.path.realpath(str(ADDON))
        return [mitmdump, "--listen-host", LOOPBACK, "--listen-port", str(port), "--set", "confdir=%s/conf" % self.folder, "-s", addon,
                "--set", "allowlist_file=%s" % self.path("allow.json"), "--set", "hardump=%s" % self.path(RAW_HAR), "--set", "stream_large_bodies=256k",
                "--set", "flow_detail=0"]                          # no line per flow: mitmdump prints the full URL of each request, query string included, and the proxy's log is only for its start and its handshake failures

    def proxy_command(self, words: Sequence[str], seconds: float) -> List[str]:
        """What the guard runs for the proxy: the words themselves here, one ssh call on the host. Whatever the guard's limit does, the proxy on the host also ends
        by itself (`timeout`), and its process id is written to the folder for `stop_remote_proxy`. A lease's machine is reached by the alias of a generated ssh
        configuration in the private folder (`kvm.Host.alias_command`), so that no address is on a command line that the guard reads."""
        if not self.remote:
            return list(words)
        script = "export DO_NOT_TRACK=1; echo $$ > %s; exec timeout --signal=TERM %d %s" % (render(self.path("pid")), int(seconds + SETUP_S), " ".join(render(w) for w in words))
        if self.host.alias is not None:                            # type: ignore[union-attr]
            return self.host.alias_command(str(self.local_dir / self.config_file), script)        # type: ignore[operator]
        return self.host.command(script)                           # type: ignore[union-attr]

    def pick_port(self, avoid: Sequence[int]) -> int:
        reserved = set(avoid) | {kvm.ADB_PORT, kvm.CONSOLE_PORT, kvm.CONSOLE_PORT + 1}
        for _ in range(20):
            port = PORT_LOW + secrets.randbelow(PORT_HIGH - PORT_LOW) if self.remote else FREE_LOCAL_PORT()
            if port in reserved:
                continue
            if self.remote:
                code, out = kvm.remote(self.host, self.lock, "ss -ltn", 30.0, environ=self.environ)          # type: ignore[arg-type]
                if code != 0:
                    raise Stop(4, "the listeners on the host could not be read (ss exit %d): the host needs ss, from iproute2" % code)
                if any(int(found.group(2)) == port for found in LISTEN_RE.finditer(out)):
                    continue
            return port
        raise Stop(4, "no free loopback port for the proxy")


# ---------------------------------------------------------------- the run, the device and its adb commands

@dataclass
class Ctx:
    root: Path
    run_id: str
    run_dir: Path
    dev: Device
    lock: dict
    environ: Mapping[str, str]
    scope: Any

    def adb(self, args: Sequence[str], timeout: float) -> Tuple[int, str, str]:
        """One guarded adb command on the run's device: `(exit code, stdout, stderr)`."""
        argv = adbtool.guarded(self.root, self.run_id, self.dev, args, timeout=timeout)
        return kvm.run(argv, kvm.local_env(self.lock, self.environ), timeout)

    def reverse_present(self, port: int) -> Optional[bool]:
        """Whether the device lists a reverse of `tcp:<port>` (`adb reverse --list`, which the guard reads as `mutate` like every `reverse`); None when it cannot say."""
        code, out, _err = self.adb(["reverse", "--list"], ADB_TIMEOUT_S)
        if code != 0:
            return None
        return any(len(words) >= 3 and words[1] == "tcp:%d" % port for words in (line.split() for line in out.splitlines()))

    def remove_reverse(self, port: int, listed_first: bool = False) -> None:
        """Take the reverse of `port` away. A listener that is already gone (a restarted device, a `down` and an `up`) counts as removed: `adb reverse --remove` fails for it.
        Problem when it is still there, or cannot be told to be gone."""
        if listed_first and self.reverse_present(port) is False:
            return
        code, _out, err = self.adb(["reverse", "--remove", "tcp:%d" % port], ADB_TIMEOUT_S)
        if code != 0 and self.reverse_present(port) is not False:
            raise Problem("removing the reverse failed (exit %d)%s" % (code, _guard_tail(code, err)))

    def dry(self, args: Sequence[str], timeout: float) -> List[str]:
        return adbtool.guarded(self.root, self.run_id, self.dev, args, timeout=timeout)

    def traffic_dir(self) -> Path:
        return self.run_dir.joinpath(*FOLDER)


def _context(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> Ctx:
    run_dir = cmdkit.need_run(root, args.run)
    try:
        dev = devstate.load(root, args.run)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None:
        raise Stop(4, "this run has no device: run device.py up first")
    if dev.backend == "mac-ssh":                                              # before any certificate is made or any command is built: a simulator has no system store and no adb proxy
        raise Stop(4, "the traffic capture is Android only: this run's device is an iOS simulator, and the task is skipped with the reason \"Android only\" (nothing was made)")
    return Ctx(root, args.run, run_dir, dev, cmdkit.lock_or_stop(), environ, cmdkit.need_scope(root))


def _need_tunnel(dev: Device) -> None:
    if dev.backend == "remote-kvm" and not kvm.tunnel_alive(dev.tunnels):
        raise Stop(4, "the ssh tunnel to the host is not running: without it adb would reach a server of its own here; run device.py down, then up again")


def _dry(commands: List[List[str]]) -> int:
    sys.stdout.write(json.dumps({"schema": DRY_SCHEMA, "commands": commands}, indent=2) + "\n")
    return 0


def _note(ctx: Ctx, detail: Mapping[str, object]) -> None:
    cmdkit.ledger_note(ctx.root, ctx.run_id, {"scanner": TOOL, **detail}, surface=SURFACE)


def _proxy_env(environ: Mapping[str, str]) -> Dict[str, str]:
    env = {name: environ[name] for name in ENV_KEEP if environ.get(name)}
    env["DO_NOT_TRACK"] = "1"
    return env


def _tail(path: Path, limit: int) -> str:
    try:
        with open(str(path), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - limit))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _guard_tail(code: int, err: str) -> str:
    return ": " + plain_text(secrets_scrub.scrub(err.strip()[-200:]), 200) if code in common.GUARD_CODES and err.strip() else ""


# ---------------------------------------------------------------- one proxy session

class Session:
    """The proxy, its private folder and the device's settings for one window. `start` raises `Problem` (or `Stop`) when a step fails; `close` undoes whatever was done, step by step,
    and never raises: what it could not undo is in `problems`, and the hint codes in `hints`. It must be called in a `finally`, also after a failed `start`."""

    def __init__(self, ctx: Ctx, window: float) -> None:
        self.ctx, self.window = ctx, window
        self.token = secrets.token_hex(6)
        self.site = Site(ctx.dev, ctx.root, ctx.run_id, ctx.lock, ctx.environ, self.token, ctx.traffic_dir())
        self.port: Optional[int] = None
        self.pid: Optional[int] = None
        self.reversed = self.proxied = False
        self.live_at = 0.0
        self.problems: List[str] = []
        self.hints: List[str] = []
        self.raw: Optional[bytes] = None
        self.too_large = False
        self.log = ""
        self.unlisted: List[str] = []

    # ---- what identifies the proxy's process
    def is_ours(self, words: Sequence[str]) -> bool:
        return any(os.path.basename(w) == "qa_guard.py" for w in words) and any(self.token in w for w in words)

    def alive(self) -> bool:
        return self.pid is not None and kvm.process_state(self.pid, self.is_ours) == "ours"

    # ---- the marker that lets a later command undo what a killed one left
    def _mark(self) -> None:
        write_json_atomic(self.ctx.traffic_dir() / ACTIVE_FILE, {"token": self.token, "port": self.port, "remote": self.site.remote})

    def _unmark(self) -> None:
        try:
            os.unlink(str(self.ctx.traffic_dir() / ACTIVE_FILE))
        except OSError:
            pass

    # ---- start
    def start(self) -> None:
        c = self.ctx
        device = c.dev
        pairs, self.unlisted = allow_pairs(c.scope, device.app)
        if not pairs:
            raise Stop(4, "the scope names no backend of the app and no third-party origin: the proxy would refuse everything (add `backends` to the app target in scope.yml)")
        ca_folder = private_folder(c.run_dir, FOLDER + (CA_FOLDER,), create=False)        # a link at `mobile`, `traffic` or `ca` is refused before anything is read or made
        if ca_folder is None or not authority_files(ca_folder):
            raise Stop(4, "this run has no CA: run traffic_cmd.py ca-install first")
        authority = ca_folder / CA_PEM
        if not authority_valid(authority.with_name(CA_CERT), c.environ, 0):
            raise Stop(4, "the run's CA has expired (it is good for a day): run traffic_cmd.py ca-install again")
        site = self.site
        mitmdump = site.mitmdump_path()
        site.preflight()
        if re.search(r"[\x00-\x1f\x7f]", str(site.session_dir())):
            raise Stop(4, "the path of this project holds a control character (a line break, a tab): the guard cannot read the proxy's command line as the plugin's own capture; move the project to a path without one")
        private_folder(c.run_dir, FOLDER)
        self._mark()
        site.make()
        if site.remote:
            site.put("allowlist.py", ADDON.read_bytes())               # a host has no copy of the plugin: it runs the session's copy; this machine runs the plugin's own file
        site.put("allow.json", json.dumps({"schema": ALLOW_SCHEMA, "allow": [[host, port] for host, port in pairs]}).encode("utf-8"))
        site.put("conf/" + CA_PEM, _read_regular(authority, 1 << 20))
        self.port = site.pick_port(device.ports)
        self._mark()
        command = site.proxy_command(site.proxy_words(mitmdump, self.port), self.window)
        guarded = common.guarded(c.root, "app:" + device.app, PROXY_CLASS, c.run_id, SURFACE, self.window + SETUP_S + common.GUARD_SLACK, command)
        log = site.local_dir / "proxy.log"                    # type: ignore[operator]
        _write_private(log, b"")
        self.pid = kvm.SPAWN(guarded, env=_proxy_env(c.environ), log=log)
        self._listening()
        self.reversed = True
        self._step("adb reverse", ["reverse", "tcp:%d" % self.port, "tcp:%d" % self.port])
        self.proxied = True
        self._step("setting the device's proxy", ["shell", "settings", "put", "global", "http_proxy", "%s:%d" % (LOOPBACK, self.port)])
        self.live_at = kvm.CLOCK()

    def _step(self, what: str, args: Sequence[str]) -> None:
        code, _out, err = self.ctx.adb(args, ADB_TIMEOUT_S)
        if code != 0:
            raise Problem("%s failed (exit %d)%s" % (what, code, _guard_tail(code, err)))

    def _listening(self) -> None:
        c = self.ctx

        def ended() -> Problem:
            said = _tail(self.site.local_dir / "proxy.log", 300).strip() if not self.site.remote else ""         # type: ignore[operator]
            return Problem("the proxy ended before it listened%s" % (": " + plain_text(secrets_scrub.scrub(said), 300) if said else ""), "proxy-exited")
        if not self.site.remote:
            deadline = kvm.CLOCK() + LISTEN_WAIT_S
            while kvm.PORT_FREE(self.port):                                           # type: ignore[arg-type]
                if not self.alive():
                    raise ended()
                if kvm.CLOCK() >= deadline:
                    raise Problem("the proxy did not start listening in %d seconds" % LISTEN_WAIT_S, "proxy-not-listening")
                kvm.SLEEP(LISTEN_POLL_S)
            return
        for _ in range(LISTEN_TRIES):
            if not self.alive():
                raise ended()
            try:
                kvm.check_reverse_listeners(self.site.remote_host(), [self.port], c.lock, c.environ)
                return
            except Stop as exc:
                if "is not listening" not in exc.message:
                    raise                                                               # a port that listens beyond the loopback address, or no `ss`: never waited for
        raise Problem("the proxy did not start listening on the host", "proxy-not-listening")

    def wait_window(self) -> None:
        """Wait until the window is over, counted from the moment the device's proxy was set. Problem when the proxy ends first."""
        deadline = self.live_at + self.window
        while kvm.CLOCK() < deadline:
            if not self.alive():
                raise Problem("the proxy ended before the window was over", "proxy-exited")
            kvm.SLEEP(min(1.0, max(0.0, deadline - kvm.CLOCK())))

    # ---- close
    def close(self, fetch: bool) -> None:
        if self.proxied:
            self._undo("the device's proxy could not be cleared (settings put global http_proxy :0 by hand)", "proxy-still-set",
                       lambda: self._step("clearing the device's proxy", ["shell", "settings", "put", "global", "http_proxy", ":0"]))
        if self.reversed:
            self._undo("the reverse of the proxy's port could not be removed", "reverse-left",
                       lambda: self.ctx.remove_reverse(self.port))                                  # type: ignore[arg-type]
        if self.pid is not None:
            self._undo("the proxy could not be stopped", "proxy-still-running", self._stop_proxy)
        if fetch and self.site.made:
            try:
                self.raw = self.site.get(RAW_HAR)
            except TooLarge:
                self.too_large = True
            except (Stop, OSError) as exc:
                self.problems.append("the capture could not be fetched: %s" % plain_text(getattr(exc, "message", None) or type(exc).__name__, 120))
        if self.site.local_dir is not None:
            self.log = secrets_scrub.scrub(_tail(self.site.local_dir / "proxy.log", LOG_LIMIT))       # what remains of the log is masked before anything reads it
        left = self.site.remove() if self.site.made else []
        if left:
            self.problems.append("a private folder is left on %s: remove session-%s by hand" % (" and ".join(left), self.token))
            self.hints.append("folder-left")
        else:
            self._unmark()

    def _undo(self, problem: str, hint: str, action: Callable[[], None]) -> None:
        try:
            action()
        except (Problem, Stop, OSError):
            self.problems.append(problem)
            self.hints.append(hint)

    def _stop_proxy(self) -> None:
        problem = None
        if self.site.remote and self.site.made and self.site.stop_remote_proxy() != 0:
            problem = "the proxy on the host could not be asked to stop (it ends by itself at its time limit)"
        if not kvm.stop_process(self.pid, self.is_ours):                       # type: ignore[arg-type]
            problem = "the proxy could not be stopped"
        if problem is not None:
            raise Problem(problem)


def recover(ctx: Ctx) -> None:
    """Undo what a capture that was killed without cleaning up left: the device's proxy, the reverse, the private folders, and the run's CA (a killed capture may have left its
    key in a folder that could not be removed, so the next `ca-install` makes a new one). A marker names them; nothing else is touched. The device's proxy is cleared whatever the
    marker holds, also when its port or token is not valid (it names no reverse and no folder then, and says so). A reverse that is no longer listed counts as removed. Every result is
    checked: unless the device is restored and nothing is left, the marker stays, and the command that called this stops (Stop 4) naming what is left: a new session would overwrite
    the marker and lose what it names. By hand: clear the proxy on the device
    (`settings put global http_proxy :0`) and delete `runs/<run>/mobile/traffic/active.json`."""
    marker = ctx.traffic_dir() / ACTIVE_FILE
    try:
        marked = importkit.present(marker)
    except importkit.Skip as exc:                      # a marker that cannot be checked may name a proxy that is still set: not read as "no marker"
        raise Stop(4, "the marker of a killed capture cannot be checked (%s): nothing is undone, and nothing is said to be clean" % plain_text(str(exc), 120))
    if not marked:
        return
    try:
        data = common.read_json(marker, None)
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    token, port = data.get("token"), data.get("port")
    token = token if isinstance(token, str) and TOKEN_RE.fullmatch(token) else None
    port = port if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536 else None
    left: List[str] = []
    try:
        cleared = ctx.adb(["shell", "settings", "put", "global", "http_proxy", ":0"], ADB_TIMEOUT_S)[0] == 0
    except Stop:
        cleared = False
    if not cleared:
        left.append("the device's proxy is still set")
    if port is not None:
        try:
            ctx.remove_reverse(port, listed_first=True)
        except (Problem, Stop):
            left.append("the reverse of the proxy's port is still there")
    if token is not None:
        site = Site(ctx.dev, ctx.root, ctx.run_id, ctx.lock, ctx.environ, token, ctx.traffic_dir())
        try:
            site.local_dir = site.session_dir() if importkit.present(site.session_dir()) else None
        except importkit.Skip:                         # a folder that cannot be checked may hold the key: `remove` tries it and says what is left
            site.local_dir = site.session_dir()
        left += ["a private folder is left on %s (session-%s)" % (side, token) for side in site.remove()]
    if not devstate.forget_authority(ctx.root, ctx.run_id):
        left.append("the CA of the run could not be removed")
    if left:
        raise Stop(4, "a capture that was killed left something that could not be undone: %s; fix it and run the command again (by hand: read mobile/traffic/active.json of the run first, "
                      "undo the device's proxy and the reverse it names (skip them when the device is gone), delete the folders it names and mobile/traffic/ca, delete the marker last; "
                      "references/traffic.md has the steps)" % "; ".join(left))
    unknown = "" if token is not None and port is not None else " (its marker named no valid %s)" % ("port or token" if token is None and port is None else "token" if token is None else "port")
    cmdkit.warn("a capture that was killed was cleaned up%s, and the run's CA was removed: run traffic_cmd.py ca-install again" % unknown)
    try:
        os.unlink(str(marker))
    except OSError:
        pass


def recover_run(root: Path, run_id: str, environ: Mapping[str, str]) -> None:
    """`recover` for a command that has no scope to read (`device.py down`): the run's device, and what a killed capture left, if it left a marker."""
    run_dir = cmdkit.need_run(root, run_id)
    try:
        dev = devstate.load(root, run_id)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    if dev is None:
        return
    recover(Ctx(root, run_id, run_dir, dev, cmdkit.lock_or_stop(), environ, None))


# ---------------------------------------------------------------- capture

def capture_commands(ctx: Ctx, window: float) -> List[List[str]]:
    """The guarded commands of one capture, as `--dry-run` shows them (a port and a token that a real run would draw are drawn here too)."""
    session = Session(ctx, window)
    site, device = session.site, ctx.dev
    session.port = site.pick_port(device.ports) if not site.remote else PORT_LOW + secrets.randbelow(PORT_HIGH - PORT_LOW)
    site.local_dir = site.session_dir()
    proxy = site.proxy_command(site.proxy_words(site.mitmdump_path(installed=False), session.port), window)
    port = "tcp:%d" % session.port
    return [common.guarded(ctx.root, "app:" + device.app, PROXY_CLASS, ctx.run_id, SURFACE, window + SETUP_S + common.GUARD_SLACK, proxy),
            ctx.dry(["reverse", port, port], ADB_TIMEOUT_S),
            ctx.dry(["shell", "settings", "put", "global", "http_proxy", "%s:%d" % (LOOPBACK, session.port)], ADB_TIMEOUT_S),
            ctx.dry(["shell", "settings", "put", "global", "http_proxy", ":0"], ADB_TIMEOUT_S),
            ctx.dry(["reverse", "--remove", port], ADB_TIMEOUT_S)]


def _blocked(log: str) -> List[str]:
    found: List[str] = []
    for match in BLOCKED_LINE.finditer(log):
        pair = "%s:%s" % (plain_text(match.group(1), 253), match.group(2))
        if pair not in found:
            found.append(pair)
    return found


def cmd_capture(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if args.role and not args.flow:
        raise Stop(2, "--role needs --flow")
    ctx = _context(args, root, environ)
    window = args.seconds
    if args.dry_run:
        return _dry(capture_commands(ctx, window))
    _need_tunnel(ctx.dev)
    recover(ctx)
    began = kvm.CLOCK()
    session = Session(ctx, window)
    failure: Optional[Problem] = None
    flow_exit: Optional[int] = None
    try:
        try:
            session.start()
            if args.flow:
                flow_exit, _text = RUN_FLOW(root, args.run, args.flow, args.role)
            session.wait_window()
        except Problem as exc:
            failure = exc
    finally:
        session.close(fetch=failure is None)
    seconds = round(kvm.CLOCK() - began, 1)
    return _finish_capture(ctx, session, failure, flow_exit, seconds)


def _read_capture(ctx: Ctx, session: Session, hints: List[str]) -> Tuple[int, Optional[Path], Optional[str]]:
    """`(the number of entries kept, the HAR file or None, why it failed or None)` for the raw flows a closed session fetched."""
    if "proxy-still-set" in hints:
        return 0, None, "the device's proxy is still set"
    if session.too_large:
        hints.append("capture-too-large")
        return 0, None, "the capture is larger than %d MiB: use a shorter window" % (RAW_LIMIT >> 20)
    if session.raw is None:
        hints.append("hardump-missing")
        return 0, None, "the proxy left no capture file (the `hardump` option of mitmproxy is unverified: see references/traffic.md)"
    try:
        stripped = strip_har(json.loads(session.raw.decode("utf-8")))
    except ValueError:
        hints.append("capture-unreadable")
        return 0, None, "the capture is not a HAR file"
    entries = len(stripped["log"]["entries"])
    return entries, (store_har(ctx.root, ctx.run_dir, stripped) if entries else None), None


def _finish_capture(ctx: Ctx, session: Session, failure: Optional[Problem], flow_exit: Optional[int], seconds: float) -> int:
    handshakes = len(HANDSHAKE_FAILED.findall(session.log))
    blocked = _blocked(session.log)
    hints = list(dict.fromkeys(session.hints))
    entries, har = 0, None
    if failure is not None:
        error: Optional[str] = str(failure)
        hints += [failure.hint] if failure.hint else []
    else:
        entries, har, error = _read_capture(ctx, session, hints)
    pinned = error is None and entries == 0 and handshakes > 0
    if error is None and entries == 0 and not pinned:
        error = "no request went through the proxy (the app did not run, or it ignores the device's proxy)"
        hints.append("no-traffic")
    for problem in session.problems:
        cmdkit.warn(problem)
    base: Dict[str, object] = {"seconds": seconds, "results": entries}
    for name, value in (("blocked", len(blocked)), ("tls_handshake_failures", handshakes), ("unlisted_backends", len(session.unlisted))):
        if value:
            base[name] = value
    hints = list(dict.fromkeys(hints))
    summary: Dict[str, object] = {"tool": TOOL, "entries": entries, "tls_handshake_failures": handshakes, "blocked": blocked[:MAX_BLOCKED_SHOWN], "hints": hints,
                                  **({"flow_exit": flow_exit} if flow_exit is not None else {}), **({"problems": session.problems} if session.problems else {}),
                                  **({"unlisted_backends": session.unlisted} if session.unlisted else {})}
    if error is not None:
        error = secrets_scrub.scrub(error + ("" if "proxy-still-set" not in hints else ": settings put global http_proxy :0 on the device by hand"))
        cmdkit.warn(error)
        _note(ctx, {"status": "failed", "exit": 4, **base, "results": 0, "error": error, **({"hint": hints[0]} if hints else {})})
        sys.stdout.write(json.dumps({**summary, "status": "failed", "error": error}) + "\n")
        return 4
    if pinned:
        reason = ("%d TLS handshakes failed and no request was captured: the app does not accept the proxy's certificate (it pins its certificates, or the system CA is not in place); "
                  "nothing was captured and nothing is claimed" % handshakes)
        cmdkit.warn(reason)
        _note(ctx, {"skipped": reason, **base, "hint": "pinned"})
        sys.stdout.write(json.dumps({**summary, "status": "pinned", "hints": hints + ["pinned"]}) + "\n")
        return 0
    _note(ctx, {"status": "ran", "exit": 0, **base, **({"hint": hints[0]} if hints else {})})
    sys.stdout.write(json.dumps({**summary, "status": "ran", "out": str(har)}) + "\n")
    return 0


# ---------------------------------------------------------------- ca-install

def _device_names() -> Tuple[str, str]:
    """Random names for the certificate and the script on the device's shared storage (`device.py` names its screen files the same way)."""
    stem = "/sdcard/deepqa-%s" % secrets.token_hex(6)
    return stem + ".pem", stem + ".sh"


def ca_commands(ctx: Ctx, cert_file: str, name: str) -> List[List[str]]:
    cert, script = _device_names()
    return [ctx.dry(["root"], ROOT_TIMEOUT_S), ctx.dry(["wait-for-device"], ROOT_TIMEOUT_S), ctx.dry(["shell", "id", "-u"], ADB_TIMEOUT_S),
            ctx.dry(["push", cert_file, cert], PUSH_TIMEOUT_S), ctx.dry(["push", str(CA_SCRIPT), script], PUSH_TIMEOUT_S),
            ctx.dry(["shell", "sh", script, cert, name], SCRIPT_TIMEOUT_S), ctx.dry(["shell", "rm", "-rf", cert, script], ADB_TIMEOUT_S)]


def _install_ca(ctx: Ctx, folder: Path, name: str) -> None:
    """The steps on the device. Problem, with the hint to use the API 34 image, for every one that says this image does not take the CA."""
    cert, script = _device_names()
    code, out, err = ctx.adb(["root"], ROOT_TIMEOUT_S)
    if code != 0 or "cannot run as root" in (out + err):
        raise Problem("adb root was refused (exit %d)%s: %s" % (code, _guard_tail(code, err), HINT_API34))
    code, _out, err = ctx.adb(["wait-for-device"], ROOT_TIMEOUT_S)
    if code != 0:
        raise Problem("the device did not come back after adb root (exit %d)%s" % (code, _guard_tail(code, err)))
    try:
        kvm.reverse_ports(ctx.dev.ports, kvm.local_env(ctx.lock, ctx.environ), ctx.dev.serial)         # adbd restarted: the reverses of the sandbox's ports are made again
    except Stop as exc:
        raise Problem(exc.message)
    code, out, _err = ctx.adb(["shell", "id", "-u"], ADB_TIMEOUT_S)
    if code != 0 or out.strip() != "0":
        raise Problem("the shell on the device is not root after adb root: %s" % HINT_API34)
    try:
        for source, target in ((folder / CA_CERT, cert), (CA_SCRIPT, script)):
            code, _out, err = ctx.adb(["push", str(source), target], PUSH_TIMEOUT_S)
            if code != 0:
                raise Problem("adb push failed (exit %d)%s" % (code, _guard_tail(code, err)))
        code, out, err = ctx.adb(["shell", "sh", script, cert, name], SCRIPT_TIMEOUT_S)
        last = (out.strip().splitlines() or [""])[-1]
        if code != 0 or last != CA_DONE:
            raise Problem("the install script did not finish (exit %d, %s): %s" % (code, plain_text(secrets_scrub.scrub(last), 100) or "no output", HINT_API34))
    finally:
        try:
            ctx.adb(["shell", "rm", "-rf", cert, script], ADB_TIMEOUT_S)
        except Stop:
            cmdkit.warn("the files of the install could not be removed from the device")


def _verify_ca(ctx: Ctx) -> Tuple[bool, Optional[str]]:
    """`(verified, why not)`: one request through the proxy, from the device, to an https backend of the app. A TLS failure is a Problem; a device with no `curl`, or an app with
    no https backend, is `(False, why)` and not a failure."""
    device = ctx.dev
    secure = [text for parsed, text in backend_origins(ctx.scope, device.app) if parsed[0] in ("https", "wss")]
    if not secure:                                       # an https `third_party` origin is no way out: the guard answers a request to it from the device at class `observe` only (live run)
        return False, "the app target lists no https backend to ask through the proxy"
    session = Session(ctx, VERIFY_S)
    try:
        session.start()
        url = secure[0].replace("wss://", "https://", 1).rstrip("/") + "/"
        code, out, err = ctx.adb(["shell", "curl", "-sS", "-o", "/dev/null", "-m", "20", "-x", "%s:%d" % (LOOPBACK, session.port), "-w", "%{http_code}", url], CURL_TIMEOUT_S)
    finally:
        session.close(fetch=False)
    if session.problems:
        raise Problem("the verification left something undone: %s" % "; ".join(session.problems))
    if code == 127:
        return False, "the device has no curl to ask through the proxy"
    if code in common.GUARD_CODES and "deny" in err:         # the guard refused the request itself (a verdict, not a handshake): nothing was asked, so nothing is known about the CA
        return False, "the guard refused the check request%s" % _guard_tail(code, err)
    if code != 0 or re.fullmatch(r"[1-5][0-9][0-9]", out.strip()) is None:
        raise Problem("a request through the proxy failed (curl exit %d)%s: %s" % (code, _guard_tail(code, err), HINT_API34))
    return True, None


def cmd_ca_install(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    ctx = _context(args, root, environ)
    if args.dry_run:
        return _dry(ca_commands(ctx, str(ctx.traffic_dir() / CA_FOLDER / CA_CERT), "00000000.0"))
    _need_tunnel(ctx.dev)
    recover(ctx)
    began = kvm.CLOCK()
    verified: bool = False
    why: Optional[str] = None
    try:
        folder, name = make_ca(ctx.run_dir, environ)
        _install_ca(ctx, folder, name)
        try:
            verified, why = _verify_ca(ctx)
        except Stop as exc:                                                     # the proxy could not even be started: the CA is in, and nothing proves it
            verified, why = False, exc.message
    except Problem as exc:
        seconds = round(kvm.CLOCK() - began, 1)
        error = secrets_scrub.scrub(str(exc))
        cmdkit.warn(error)
        _note(ctx, {"status": "failed", "exit": 4, "results": 0, "seconds": seconds, "error": error, "hint": exc.hint or ("system-ca" if "API 34" in error else "ca-install")})
        sys.stdout.write(json.dumps({"tool": TOOL, "status": "failed", "error": error}) + "\n")
        return 4
    seconds = round(kvm.CLOCK() - began, 1)
    if not verified:
        cmdkit.warn("the CA is installed but was not verified: %s" % why)
    _note(ctx, {"status": "ran", "exit": 0, "results": 1, "seconds": seconds, "ca": name, "verified": verified, **({} if verified else {"hint": "ca-unverified", "unverified": why})})
    sys.stdout.write(json.dumps({"tool": TOOL, "status": "ran", "ca": name, "verified": verified, **({} if verified else {"unverified": why})}) + "\n")
    return 0


# ---------------------------------------------------------------- openapi

def _origin_counts(har: dict, known: Sequence[Tuple[Tuple[str, str, int], str]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for entry in (har.get("log") or {}).get("entries") or []:
        request = entry.get("request") if isinstance(entry, dict) else None
        url = request.get("url") if isinstance(request, dict) else None
        parsed = origins.parse_origin(url) if isinstance(url, str) else None
        if parsed is None:
            continue
        for backend, text in known:
            if (backend[1], backend[2]) == (parsed[1], parsed[2]):
                counts[text] = counts.get(text, 0) + 1
    return counts


def _call(main: Callable[[List[str]], int], argv: List[str]) -> Tuple[int, Any]:
    """Run another command of the plugin in this process: `(its exit code, its printed JSON or None)`."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(argv)
    try:
        return code, json.loads(out.getvalue().strip().splitlines()[-1])
    except (ValueError, IndexError):
        return code, None


def cmd_openapi(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    har = run_dir / "api" / HAR_FILE
    if not har.is_file():
        raise Stop(4, "this run has no capture: run traffic_cmd.py capture first")
    scope = cmdkit.need_scope(root)
    try:
        dev = devstate.load(root, args.run)
    except DeviceStateError as exc:
        raise Stop(5, str(exc))
    app = dev.app if dev is not None else devstate.android_app(root, None)
    known = backend_origins(scope, app)
    try:
        data = common.read_bounded_json(har)
    except (ValueError, OSError):
        raise Stop(5, "api/device.har cannot be read")
    counts = _origin_counts(data, known)
    if args.backend is not None:
        choice = args.backend.rstrip("/")
        if choice not in [text for _parsed, text in known]:
            raise Stop(2, "--backend names no backend of the app target in scope.yml")
    elif counts:
        choice = max(sorted(counts), key=lambda origin: counts[origin])
    else:
        raise Stop(4, "the capture holds no request to a backend of the app: there is nothing to draw an API from")
    prefix = ["--keep", args.keep] if args.keep is not None else []
    code, draft = _call(api_cmd.main, ["--root", str(root), "har2openapi", "--run", args.run, "--har", str(har.relative_to(root)), "--prefix", choice] + prefix)
    if code != 0:
        return code
    code, imported = _call(app_model.main, ["--root", str(root), "import-har", str(har), "--run", args.run])
    if code != 0:
        return code
    sys.stdout.write(json.dumps({"tool": TOOL, "prefix": choice, "draft": draft, "model": imported, "entries": counts.get(choice, 0)}) + "\n")
    return 0


# ---------------------------------------------------------------- command line

def _window(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not a whole number" % text) from None
    if not MIN_WINDOW_S <= value <= MAX_WINDOW_S:
        raise argparse.ArgumentTypeError("the window is %d to %d seconds" % (MIN_WINDOW_S, MAX_WINDOW_S))
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="traffic_cmd.py", allow_abbrev=False,
                                     description="The app's traffic through an allowlisted proxy on the emulator's host, turned into an OpenAPI draft and app-model nodes.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name: str, func: Callable[..., int], text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text, allow_abbrev=False)
        p.set_defaults(func=func)
        p.add_argument("--run", required=True)
        return p

    p = add("ca-install", cmd_ca_install, "put the run's CA into the emulator's system trust store (adb root, a google_apis image) and verify it through the proxy")
    p.add_argument("--dry-run", action="store_true", help="print the guarded commands and run none")
    p = add("capture", cmd_capture, "capture the app's traffic for a window and keep it as runs/<run>/api/device.har")
    p.add_argument("--seconds", required=True, type=_window, metavar="N", help="the window, %d to %d seconds" % (MIN_WINDOW_S, MAX_WINDOW_S))
    p.add_argument("--flow", metavar="FILE", help="one Maestro flow to run inside the window (maestro_cmd.py test)")
    p.add_argument("--role", metavar="NAME", help="run the flow as this scope role (maestro_cmd.py test --role): its values reach the flow as MAESTRO_<NAME> variables; needs --flow")
    p.add_argument("--dry-run", action="store_true", help="print the guarded commands and run none")
    p = add("openapi", cmd_openapi, "draw an OpenAPI draft from the capture and put its operations into the app model")
    p.add_argument("--backend", metavar="ORIGIN", help="the backend whose requests become the draft (default: the one the capture saw most)")
    p.add_argument("--keep", metavar="REGEX", help="the paths of the draft that are kept (api_cmd.py har2openapi --keep)")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {DeviceStateError: 5, Problem: 4})


if __name__ == "__main__":
    sys.exit(main())
