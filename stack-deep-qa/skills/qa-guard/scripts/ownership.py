"""Proof that the person running the scan controls the target.

Two methods, both declared per target in `scope.yml`: `well-known` serves the target's token on
one line of `/.well-known/deep-qa.txt`, `dns` publishes it in a TXT record of `_deep-qa.<host>`.
A proof is cached in `.deep-qa/cache/ownership.json` keyed by target id; it is only valid for
the same target id, match, method and token, and for a day. Wildcards, network ranges and
non-network targets cannot be proven. `check` never raises for a target it cannot prove: the
reason is in `Proof.detail`.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import urljoin, urlsplit

from locking import locked
from paths import ID_RE
from scope import Target

WELL_KNOWN_PATH = "/.well-known/deep-qa.txt"
DNS_LABEL = "_deep-qa"
PROOF_MAX_AGE_S = 86400
MAX_CACHE_BYTES = 1048576
_DEFAULT_PORTS = {"http": 80, "https": 443}
_SCHEME_MAP = {"http": "http", "https": "https", "ws": "http", "wss": "https"}
_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_FIELDS = ("target_id", "method", "ok", "checked_at", "match", "token_sha256", "detail")


class OwnershipUnavailable(RuntimeError):
    """The proof cannot be attempted here (for example no DNS tool on PATH)."""


@dataclass(frozen=True)
class Proof:
    target_id: str
    method: str
    ok: bool
    checked_at: float
    match: str
    token_sha256: str
    detail: str

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: object) -> "Proof":
        """Build a proof from parsed JSON; ValueError unless it is complete and well-typed."""
        if not isinstance(data, dict):
            raise ValueError("a proof is a JSON object")
        for name in _FIELDS:
            if name not in data:
                raise ValueError("missing field %s" % name)
        if not isinstance(data["ok"], bool):
            raise ValueError("ok must be true or false")
        checked = data["checked_at"]
        if isinstance(checked, bool) or not isinstance(checked, (int, float)):
            raise ValueError("checked_at must be a finite number")
        try:
            checked = float(checked)
            finite = math.isfinite(checked)
        except OverflowError:              # an integer too large for a float
            finite = False
        if not finite:
            raise ValueError("checked_at must be a finite number")
        for name in ("target_id", "method", "match", "token_sha256", "detail"):
            if not isinstance(data[name], str):
                raise ValueError("%s must be a string" % name)
        return cls(data["target_id"], data["method"], data["ok"], checked, data["match"],
                   data["token_sha256"], data["detail"])


# ---------------------------------------------------------------- origins

def _host_text(host: str) -> Optional[str]:
    """Lower-case ASCII host for a URL authority; IPv6 literals in brackets; None if unusable."""
    host = host.strip("[]") if host.startswith("[") else host
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        return "[%s]" % ip if ip.version == 6 else str(ip)
    host = host.lower().rstrip(".")
    if not host:
        return None
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def origin_of(target: Target) -> Optional[str]:
    """`scheme://host[:port]` a client would reach for a url or plain host target; else None.

    ws maps to http and wss to https; the default port of the scheme is dropped. A wildcard,
    a cidr range and the non-network kinds give None.
    """
    if target.kind == "host":
        if target.match.startswith("*."):
            return None
        host = _host_text(target.match)
        return None if host is None else "https://" + host
    if target.kind != "url":
        return None
    try:
        parts = urlsplit(target.match)
        port = parts.port
        hostname = parts.hostname
    except ValueError:
        return None
    scheme = _SCHEME_MAP.get(parts.scheme.lower())
    if scheme is None or not hostname or "*" in hostname:
        return None
    host = _host_text(hostname)
    if host is None:
        return None
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host += ":%d" % port
    return "%s://%s" % (scheme, host)


# ---------------------------------------------------------------- network

def _origin_key(url: str) -> tuple:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return (scheme, (parts.hostname or "").lower(), parts.port or _DEFAULT_PORTS.get(scheme))


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only while it stays on the origin of the original request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        target = urljoin(req.full_url, newurl)
        if _origin_key(target) != _origin_key(req.full_url):
            raise urllib.error.URLError("redirect to another scheme, host or port refused")
        return super().redirect_request(req, fp, code, msg, headers, target)


def fetch_url(url: str, *, timeout: float = 10.0, limit: int = 65536) -> bytes:
    """GET `url` (http or https only) and return at most `limit` bytes; every failure is an OSError."""
    try:
        if urlsplit(url).scheme.lower() not in ("http", "https"):
            raise urllib.error.URLError("only http and https URLs are fetched")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SameOriginRedirects)      # no proxy of the environment: a name that a project's text put there must not see the check
        request = urllib.request.Request(url, headers={"User-Agent": "deep-qa-ownership-check"})
        with opener.open(request, timeout=timeout) as response:
            return response.read(limit)
    except (http.client.HTTPException, ValueError) as exc:   # a malformed URL or a garbled reply
        raise urllib.error.URLError("%s: %s" % (type(exc).__name__, exc))


def _txt_strings(output: str, marker: Optional[str]) -> List[str]:
    records = []
    for line in output.splitlines():
        if marker is not None:
            if marker not in line:
                continue
            line = line.split(marker, 1)[1]
        pieces = _QUOTED_RE.findall(line)
        records.append("".join(pieces) if pieces else line.strip())
    return [r for r in records if r]


def resolve_txt(name: str) -> List[str]:
    """TXT records of `name` through `dig`, else `nslookup`; OwnershipUnavailable without either."""
    if shutil.which("dig"):
        argv, marker = ["dig", "+short", "TXT", name], None
    elif shutil.which("nslookup"):
        argv, marker = ["nslookup", "-type=TXT", name], "text ="
    else:
        raise OwnershipUnavailable("neither dig nor nslookup is on PATH")
    try:
        done = subprocess.run(argv, capture_output=True, timeout=10, check=False)
    except subprocess.TimeoutExpired:
        raise OwnershipUnavailable("DNS lookup timed out")
    if done.returncode != 0:
        raise OwnershipUnavailable("%s failed with exit code %d" % (argv[0], done.returncode))
    return _txt_strings(done.stdout.decode("utf-8", "replace"), marker)


# ---------------------------------------------------------------- proof

def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check(target: Target, *, fetch: Callable[..., bytes] = fetch_url,
          resolve_txt: Callable[[str], List[str]] = resolve_txt, clock: Callable[[], float] = time.time) -> Proof:
    """Try to prove ownership of `target`; the result says whether it worked and why not."""
    now = clock()
    owner = target.ownership

    def result(method: str, ok: bool, detail: str, token_hash: str = "") -> Proof:
        return Proof(target.id, method, ok, now, target.match, token_hash, detail)

    if owner is None:
        return result("none", False, "the target declares no ownership method")
    token_hash = _sha256(owner.token)

    def fail(detail: str) -> Proof:
        return result(owner.method, False, detail, token_hash)

    origin = origin_of(target)
    if origin is None:
        return fail("cannot prove ownership of a wildcard or network range")
    try:
        if owner.method == "well-known":
            url = origin + WELL_KNOWN_PATH
            lines = [line.strip() for line in fetch(url).decode("utf-8").splitlines()]
            if owner.token in lines:
                return result(owner.method, True, "token found at " + url, token_hash)
            return fail("token not found at " + url)
        if owner.method == "dns":
            host = (urlsplit(origin).hostname or "")
            try:
                ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                return fail("a DNS proof needs a host name, not an IP address")
            name = "%s.%s" % (DNS_LABEL, host)
            if owner.token in [r.strip() for r in resolve_txt(name)]:
                return result(owner.method, True, "token found in TXT of " + name, token_hash)
            return fail("token not found in TXT of " + name)
    except (OSError, OwnershipUnavailable, UnicodeDecodeError) as exc:
        return fail(str(exc) or type(exc).__name__)
    return fail("unknown ownership method")


def proof_valid(proof: Optional[Proof], target: Target, *, now: float, max_age_s: int = PROOF_MAX_AGE_S) -> bool:
    """True for a successful proof of exactly this target, match, method and token, at most `max_age_s` old."""
    owner = target.ownership
    if proof is None or owner is None or not proof.ok:
        return False
    if (proof.target_id, proof.match, proof.method, proof.token_sha256) != (
            target.id, target.match, owner.method, _sha256(owner.token)):
        return False
    return 0 <= now - proof.checked_at <= max_age_s


# ---------------------------------------------------------------- cache

def load_proofs(path: Path) -> Dict[str, Proof]:
    """Proofs by target id; a missing, oversized or malformed cache is empty, bad entries are skipped."""
    try:
        with open(str(path), "rb") as fh:
            raw = fh.read(MAX_CACHE_BYTES + 1)
        if len(raw) > MAX_CACHE_BYTES:
            return {}
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):   # includes UnicodeDecodeError
        return {}
    if not isinstance(data, dict):
        return {}
    proofs: Dict[str, Proof] = {}
    for key, entry in data.items():
        if not isinstance(key, str) or ID_RE.fullmatch(key) is None:
            continue
        try:
            proof = Proof.from_json(entry)
        except ValueError:
            continue
        if proof.target_id == key:
            proofs[key] = proof
    return proofs


def save_proof(path: Path, proof: Proof) -> None:
    """Add or replace one proof in the cache file: read-modify-write under a lock, then an atomic rename."""
    if ID_RE.fullmatch(proof.target_id) is None:
        raise ValueError("invalid target id")
    path = Path(path)
    with locked(path):
        data = {key: value.to_json() for key, value in load_proofs(path).items()}
        data[proof.target_id] = proof.to_json()
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, sort_keys=True, indent=2, allow_nan=False)
            os.replace(tmp, str(path))
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
