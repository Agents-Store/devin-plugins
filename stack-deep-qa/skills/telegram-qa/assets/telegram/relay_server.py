"""The Telegram relay: the one container of a run (besides the publisher) with a route out, and it can say only two things.

It runs inside the pinned `python-slim` image as `qa-<run>-tgrelay` and is mounted read-only; the standard library is all it uses. The app under test (a bot) and the test user's
client are hostile peers: every request is bounded, judged on its raw bytes and answered or refused, and nothing a peer sends can change where the relay connects.

1. **Bot API calls on test paths of THE RUN'S TEST BOT** (HTTP, `--http-port`). `GET` and `POST` of exactly `/bot<id>:<token>/test/<method>` (`ROUTE_RE`, judged on the raw request target before any decoding)
   go to `api.telegram.org:443`, and nowhere else: the upstream host, port and SNI are constants, the certificate is verified (`ssl.create_default_context()`, `check_hostname`, `CERT_REQUIRED`),
   the address it resolves to must be a public one, a `Host` header or an absolute-URI request target changes nothing, and an upstream redirect is returned as it came, never followed.
   **Only the run's own token is forwarded** (`BotBinding`): the relay learns the test bot's id and the SHA-256 of its token from a mode-0600 file that the file named by the variable `TG_RELAY_BOT_FILE`
   holds (never from an argument, never the token itself), re-reads it when it changes, and refuses every other `<id>:<token>` with a 403 before anything leaves the machine, so a hostile bot on the
   internal network cannot use the relay to reach a test chat of its own. Until the file holds a bot, forward mode refuses every Bot API path. A refusal is appended, masked, to `--refused-log`.
   `--mode record` answers a fake Bot API instead, appends each call (method, query, payload) to `--record-log` and needs no outbound network (it forwards nothing, so it binds nothing).
2. **TCP to the pinned test data centres** (SOCKS5, `--socks-port`, forward mode only). No authentication, `CONNECT` with an IPv4 address to an address and a port of `test-dcs.json` only;
   `BIND`, `UDP ASSOCIATE`, a domain name and IPv6 are refused with the proper reply codes. The table comes from `test-dcs.json`, read once at the start (`--pins`), and a refused destination is
   appended to `--refused-log` for the human (address, port, time) and never widens it. **SOCKS listens on the relay's own address on the internal network of the driver only** (`--socks-listen auto`:
   the address the container's host name resolves to, which is its first network, `qa-<run>_tg_in`) **and only when that address lies inside `--socks-subnet`**, the subnet of `tg_in` that the wrapper
   read from the engine: otherwise the relay exits 2 and does not start. The bot's network, which the relay joins for the Bot API port alone, has no listener on the SOCKS port.

The bot token never reaches a log, a record, an error message or a command line: the path is always logged through `mask_path`, the forward mode logs no request body, and the record mode
replaces the token inside a recorded payload. What `--record-log` holds is hostile input for every later reader (whatever the bot sent, escaped as JSON): the importer cleans and masks it on
read. A log that reached its cap says so (`{"incomplete": true}`) and the last line of a log that was closed cleanly is `{"end": true, ...}`; a log without that line, or with the first,
is incomplete.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import asyncio
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import signal
import socket
import ssl
import stat
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, FrozenSet, List, NamedTuple, Optional, Sequence, Tuple

UPSTREAM_HOST = "api.telegram.org"        # fixed: no request, header or redirect changes where the relay connects
UPSTREAM_PORT = 443
HTTP_PORT = 8081                          # the relay's own ports inside its container (the override file and the SOCKS proxy of the test user name them)
SOCKS_PORT = 1080
LISTEN_HOSTS = ("0.0.0.0", "127.0.0.1")   # a container listens on all its interfaces; a test on the loopback
MODES = ("forward", "record")
BOT_FILE_VAR = "TG_RELAY_BOT_FILE"        # the variable that names the file of the run's test bot (the wrapper sets it; the file holds no token)
BOT_SCHEMA = "deep-qa/tg-relay-bot@1"
MAX_BOT_FILE_BYTES = 4096

ROUTE_RE = re.compile(r"/bot(\d{1,12}:[A-Za-z0-9_-]{20,})/test/([A-Za-z]{1,64})", re.ASCII)
QUERY_RE = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*", re.ASCII)
METHODS = ("GET", "POST")
MAX_PATH = 512                            # the path part of a request target (a token is about 46 characters)
MAX_QUERY = 8192                          # the query part, 8 KiB
MAX_BODY = 20 * 1024 * 1024               # a request body, 20 MiB
MAX_REQUEST_LINE = MAX_PATH + MAX_QUERY + 64
MAX_HEADER_LINE = 8192
MAX_HEADERS = 64
MAX_HEADER_BYTES = 32768
MAX_CHUNK_TRAILERS = 16
MAX_RESPONSE = 16 * 1024 * 1024           # an upstream answer (Bot API answers are small JSON documents: `/file/` is refused)
MAX_INFLIGHT = 64 * 1024 * 1024           # request and response bytes held in memory at once, over every connection
MAX_HTTP_CONNECTIONS = 32
MAX_SOCKS_CONNECTIONS = 32
HEAD_TIMEOUT = 20.0                       # seconds to read a request line and its headers
BODY_IDLE = 30.0                          # seconds without a byte while reading a body
BODY_TOTAL = 180.0                        # seconds for a whole body
UPSTREAM_TIMEOUT = 90.0                   # seconds for the upstream's answer (a long poll is up to 50)
SOCKS_HANDSHAKE = 10.0
SOCKS_CONNECT = 10.0
IDLE_SECONDS = 300
CHUNK = 65536
RECORD_BODY_CHARS = 65536                 # the part of a recorded payload that is kept
MAX_RECORD_BYTES = 8 * 1024 * 1024        # the record log's cap; the refused log's is `MAX_REFUSED_BYTES`
MAX_RECORD_LINES = 20000
MAX_REFUSED_BYTES = 256 * 1024
MAX_REFUSED_LINES = 1000
RESERVE = 512                             # room kept below a log's cap for its `incomplete` and `end` lines
MAX_PINS_BYTES = 4096
MAX_DCS = 16
MAX_PORTS = 8
WORKERS = 8
FORWARDED_REQUEST_HEADERS = ("content-type", "accept", "user-agent", "accept-language")
RETURNED_RESPONSE_HEADERS = ("content-type", "retry-after", "location")

_HEADER_RE = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}):[ \t]*(.*?)[ \t]*", re.DOTALL)
_REQUEST_LINE_RE = re.compile(rb"([A-Z]{1,16}) ([\x21-\x7e]{1,%d}) HTTP/1\.([01])" % MAX_REQUEST_LINE, re.ASCII)
_CHUNK_SIZE_RE = re.compile(rb"[0-9A-Fa-f]{1,8}")
_LENGTH_RE = re.compile(rb"[0-9]{1,10}")
_PLAIN_VALUE_RE = re.compile(rb"[\x20-\x7e\t]*")
_SECRETISH_RE = re.compile(r"[A-Za-z0-9_%.~+=-]{12,}")
_DOMAIN_RE = re.compile(r"[A-Za-z0-9.-]{1,253}", re.ASCII)
_REASON_RE = re.compile(r"[\x20-\x7e]{0,64}")


class Route(NamedTuple):
    kind: str            # "forward", "record" or "refuse"
    upstream: str        # `api.telegram.org:443` for a forward, empty otherwise: the relay never connects anywhere else
    why: str = ""        # a refusal's reason, plain words (never part of the request)


class Pins(NamedTuple):
    addresses: FrozenSet[str]
    ports: FrozenSet[int]


_PINS: Optional[Pins] = None


# ---------------------------------------------------------------- the pure rules

def route(method: str, path: str, mode: str = "forward") -> Route:
    """The relay's decision for a request line: `path` is the raw request target (path and query, nothing decoded). Only `GET` and `POST` of
    `/bot<id>:<token>/test/<method>` with a plain query of at most 8 KiB are answered (`mode` forward or record); everything else is a refusal:
    another method, an absolute-URI or authority-form target, `/file/...`, a path without `/test/`, `..`, a percent-encoded separator (`%2f`, `%5c`), a doubled slash, a path that is not exactly the
    pattern, a query with a character a query does not need. `mode` is one of `MODES`."""
    if mode not in MODES:
        raise ValueError("mode is forward or record")
    if method not in METHODS:
        return Route("refuse", "", "method not allowed")
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return Route("refuse", "", "not an origin-form request target")
    target, question, query = path.partition("?")
    if len(target) > MAX_PATH or len(query) > MAX_QUERY:
        return Route("refuse", "", "request target too long")
    if ROUTE_RE.fullmatch(target) is None:
        return Route("refuse", "", "not a Bot API test path")
    if question and QUERY_RE.fullmatch(query) is None:
        return Route("refuse", "", "query has characters a query does not need")
    return Route(mode, "%s:%d" % (UPSTREAM_HOST, UPSTREAM_PORT) if mode == "forward" else "")


def token_of(path: str) -> Optional[str]:
    """The bot token in a routed request target, or None."""
    found = ROUTE_RE.fullmatch(path.partition("?")[0]) if isinstance(path, str) else None
    return found.group(1) if found else None


def method_of(path: str) -> str:
    found = ROUTE_RE.fullmatch(path.partition("?")[0]) if isinstance(path, str) else None
    return found.group(2) if found else ""


def mask_path(path: str) -> str:
    """The request target as it may be logged: `/bot<id>:***/test/<method>` for a routed one (the query is dropped); for anything else the path part with every run of twelve or more
    token-like characters replaced by `***` and every character that is not printable ASCII by `?`, at most 120 characters. A token never survives either way."""
    if not isinstance(path, str):
        return "?"
    target = path.partition("?")[0]
    found = ROUTE_RE.fullmatch(target)
    if found is not None:
        return "/bot%s:***/test/%s" % (found.group(1).split(":", 1)[0], found.group(2))
    shown = "".join(c if " " <= c <= "~" else "?" for c in target[:400])
    return _SECRETISH_RE.sub("***", shown)[:120]


def _clean(text: object, limit: int = 200) -> str:
    return "".join(c if " " <= c <= "~" else "?" for c in str(text)[:limit])


def socks_decide(atyp: int, addr: str, port: int, pins: Optional[Pins] = None) -> bool:
    """Whether a SOCKS5 `CONNECT` to this destination may go on: an IPv4 address (`atyp` 1) that is in the pinned table, on a pinned port. A domain name (3), IPv6 (4) and anything else are
    refused, as is every address and port that is not in `test-dcs.json`. `pins` defaults to the table `load_pins` read at the start; with none loaded nothing is allowed."""
    table = pins if pins is not None else _PINS
    if table is None or atyp != 1 or isinstance(port, bool) or not isinstance(port, int) or not isinstance(addr, str):
        return False
    return addr in table.addresses and port in table.ports


def socks_reply_code(cmd: int, atyp: int, addr: str, port: int, pins: Optional[Pins] = None) -> int:
    """The SOCKS5 reply code for a request: 0 succeeded, 7 command not supported (`BIND` and `UDP ASSOCIATE` included), 8 address type not supported (a domain name, IPv6),
    2 connection not allowed by the ruleset (an IPv4 address or port that is not pinned)."""
    if cmd != 1:
        return 7
    if atyp != 1:
        return 8
    return 0 if socks_decide(atyp, addr, port, pins) else 2


def load_pins(path: str) -> Pins:
    """The pinned test-DC addresses and ports of `test-dcs.json` (read once, at most 4 KiB): public IPv4 addresses only, ports from 1 to 65535. ValueError for anything else."""
    with open(path, "rb") as handle:
        data = handle.read(MAX_PINS_BYTES + 1)
    if len(data) > MAX_PINS_BYTES:
        raise ValueError("the DC table is larger than %d bytes" % MAX_PINS_BYTES)
    try:
        table = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ValueError("the DC table is not JSON") from None
    dcs = table.get("dcs") if isinstance(table, dict) else None
    ports = table.get("ports") if isinstance(table, dict) else None
    if not isinstance(dcs, dict) or not 1 <= len(dcs) <= MAX_DCS or not isinstance(ports, list) or not 1 <= len(ports) <= MAX_PORTS:
        raise ValueError("the DC table has `dcs` (an object) and `ports` (a list)")
    addresses = set()
    for value in dcs.values():
        try:
            address = ipaddress.IPv4Address(value)
        except (ValueError, TypeError):
            raise ValueError("a DC address is a dotted IPv4 address") from None
        if not address.is_global or str(address) != value:
            raise ValueError("a DC address is a public IPv4 address in its plain form")
        addresses.add(str(address))
    for value in ports:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
            raise ValueError("a port is a number from 1 to 65535")
    return Pins(frozenset(addresses), frozenset(ports))


def init_pins(path: str) -> Pins:
    global _PINS
    _PINS = load_pins(path)
    return _PINS


# ---------------------------------------------------------------- the run's one test bot

_BOT_ID_RE = re.compile(r"[0-9]{1,12}", re.ASCII)
_SHA256_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)


class BotBinding:
    """The test bot whose token the forward mode relays, and no other. The relay is told by a small file (`TG_RELAY_BOT_FILE`, mounted read-only from a folder the wrapper
    writes; mode 0600, at most 4 KiB) that holds `{"schema": "deep-qa/tg-relay-bot@1", "bot_id": "<digits>", "token_sha256": "<64 hex>"}`: the token's id and the SHA-256 of the whole
    token, never the token. The file is read again on every request (it is tiny, and a bot that is made after the relay is up is picked up without a restart); it is opened with
    `O_NOFOLLOW` and must be a regular file. A missing, unreadable, oversize or malformed file binds nothing, and nothing is relayed until it holds a bot."""

    def __init__(self, path: Optional[str]) -> None:
        self.path = path

    def current(self) -> Optional[Tuple[str, str]]:
        """`(bot id, token sha256)` the file holds now, or None."""
        if not self.path:
            return None
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BOT_FILE_BYTES:
                return None
            data = os.read(fd, MAX_BOT_FILE_BYTES + 1)
        except OSError:
            return None
        finally:
            os.close(fd)
        try:
            document = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return None
        if not isinstance(document, dict) or document.get("schema") != BOT_SCHEMA:
            return None
        bot_id, digest = document.get("bot_id"), document.get("token_sha256")
        if not isinstance(bot_id, str) or _BOT_ID_RE.fullmatch(bot_id) is None or not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
            return None
        return bot_id, digest

    def verdict(self, token: Optional[str]) -> str:
        """`ok` when `token` (`<id>:<secret>`) is the bound bot's, else `no-bot-allowed` (the file binds nothing) or `not-the-runs-bot`. Both parts are compared in constant time."""
        bound = self.current()
        if bound is None:
            return "no-bot-allowed"
        if not isinstance(token, str) or ":" not in token:
            return "not-the-runs-bot"
        same_id = hmac.compare_digest(token.partition(":")[0].encode("ascii", "replace"), bound[0].encode("ascii"))
        same_token = hmac.compare_digest(hashlib.sha256(token.encode("utf-8", "replace")).hexdigest().encode("ascii"), bound[1].encode("ascii"))
        return "ok" if same_id and same_token else "not-the-runs-bot"


def own_address(hostname: Optional[Callable[[], str]] = None, resolver: Optional[Callable[[str], str]] = None) -> str:
    """The relay's own IPv4 address on the first network its container joined (`qa-<run>_tg_in`): the address its host name resolves to, which Docker writes into `/etc/hosts` when it
    creates the container and does not change when the container joins another network later. ValueError for an answer that is not a private, non-loopback IPv4 address."""
    name = (hostname or socket.gethostname)()
    found = (resolver or socket.gethostbyname)(name)
    try:
        address = ipaddress.IPv4Address(found)
    except ValueError:
        raise ValueError("the container's own address is not an IPv4 address") from None
    if address.is_loopback or address.is_unspecified or not address.is_private:
        raise ValueError("the container's own address is not a private one: its host name does not resolve to its network")
    return str(address)


def socks_address(listen: str, subnet: Optional[str], hostname: Optional[Callable[[], str]] = None, resolver: Optional[Callable[[str], str]] = None) -> str:
    """The address SOCKS listens on, judged against the subnet of the driver's network (`qa-<run>_tg_in`, which the wrapper reads from the engine and passes as `--socks-subnet`):
    `listen` is `auto` (`own_address`) or an IPv4 address, and the result must lie INSIDE `subnet`. An address that is private and not loopback is not enough: the first network the
    container joined is the driver's only while Docker keeps its word, and an address on the bot's network would put SOCKS where the bot can reach it. No subnet, a subnet that is
    not a private IPv4 network, or an address outside it is ValueError: the relay does not start and falls back to nothing."""
    if not isinstance(subnet, str) or not subnet:
        raise ValueError("the SOCKS subnet (the driver's network) is not given: SOCKS has nowhere it may listen")
    try:
        network = ipaddress.IPv4Network(subnet, strict=True)
    except (ValueError, TypeError):
        raise ValueError("the SOCKS subnet is a dotted IPv4 network in its network form") from None
    if network.is_loopback or network.is_unspecified or network.is_multicast or network.prefixlen < 8 or network.prefixlen > 30:
        raise ValueError("the SOCKS subnet is not a network a container of a run can have")
    address = own_address(hostname, resolver) if listen == "auto" else check_socks_listen(listen)
    if ipaddress.IPv4Address(address) not in network:
        raise ValueError("the SOCKS address is not inside the driver's network: SOCKS never listens elsewhere")
    return address


def check_socks_listen(value: str) -> str:
    """The address SOCKS listens on: an IPv4 address that is not `0.0.0.0` (the relay never listens on every interface for SOCKS: a network it joins later would reach it). ValueError otherwise."""
    try:
        address = ipaddress.IPv4Address(value)
    except (ValueError, TypeError):
        raise ValueError("the SOCKS address is `auto` or a dotted IPv4 address") from None
    if address.is_unspecified or address.is_multicast or str(address) != value:
        raise ValueError("SOCKS never listens on 0.0.0.0, a multicast address or a non-plain form")
    return value


# ---------------------------------------------------------------- logs

class JsonlLog:
    """An append-only JSON-lines log with a cap. The file is opened `O_APPEND|O_NOFOLLOW`, one `write` per line. A line that would pass the cap is not written: one `{"incomplete": true}` line is
    (once, from the room kept for it) and the later lines are only counted, so the log reads as incomplete and never as complete. `close` writes `{"end": true, "records": n, "dropped": d}`."""

    def __init__(self, path: Optional[str], max_bytes: int, max_lines: int) -> None:
        self.max_bytes = max_bytes
        self.max_lines = max_lines
        self.records = 0
        self.dropped = 0
        self.full = False
        self.closed = False
        self.fd: Optional[int] = None
        self.size = 0
        if path is not None:
            self.fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            self.size = os.fstat(self.fd).st_size

    def _put(self, document: Dict[str, Any]) -> int:
        line = (json.dumps(document, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
        if self.fd is not None:
            view = memoryview(line)
            while view:
                view = view[os.write(self.fd, view):]
        self.size += len(line)
        return len(line)

    def append(self, document: Dict[str, Any]) -> bool:
        """True when the line was written; False (counted as dropped) once the log is full or closed."""
        if self.closed:
            return False
        line = json.dumps(document, ensure_ascii=True, separators=(",", ":")) + "\n"
        if not self.full and (self.size + len(line) + RESERVE > self.max_bytes or self.records + 1 > self.max_lines):
            self.full = True
            self._put({"incomplete": True, "reason": "the log reached its cap", "records": self.records})
        if self.full:
            self.dropped += 1
            return False
        self._put(document)
        self.records += 1
        return True

    def close(self) -> None:
        if self.closed:
            return
        self._put({"end": True, "records": self.records, "dropped": self.dropped})
        self.closed = True
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def log(text: str) -> None:
    """One line on stderr (the container's log), printable ASCII only. Callers pass masked paths and no body."""
    sys.stderr.write("relay: %s\n" % _clean(text, 300))
    sys.stderr.flush()


# ---------------------------------------------------------------- the upstream

class UpstreamResponse(NamedTuple):
    status: int
    reason: str
    headers: Tuple[Tuple[str, str], ...]
    body: bytes


class _VerifiedConnection(http.client.HTTPSConnection):
    """The one HTTPS connection the relay makes: the host name is the constant, the address it resolves to must be public, and the certificate is verified for that name (SNI too)."""

    def connect(self) -> None:
        last: Optional[BaseException] = None
        for family, kind, proto, _canon, address in socket.getaddrinfo(UPSTREAM_HOST, UPSTREAM_PORT, type=socket.SOCK_STREAM):        # the constants, whatever the connection was built with
            if family not in (socket.AF_INET, socket.AF_INET6) or not ipaddress.ip_address(address[0]).is_global:
                continue
            try:
                raw = socket.socket(family, kind, proto)
                raw.settimeout(self.timeout)
                raw.connect(address)
            except OSError as exc:
                last = exc
                continue
            self.sock = self._context.wrap_socket(raw, server_hostname=UPSTREAM_HOST)
            return
        raise OSError("no public address of the upstream could be reached") from last


def make_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


def https_upstream(method: str, target: str, headers: Sequence[Tuple[str, str]], body: bytes) -> UpstreamResponse:
    """The default upstream: one HTTPS request to the constant host, no redirect followed, the answer read up to `MAX_RESPONSE` (OSError beyond it)."""
    connection = _VerifiedConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=UPSTREAM_TIMEOUT, context=make_ssl_context())
    try:
        connection.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        connection.putheader("Host", UPSTREAM_HOST)
        connection.putheader("Connection", "close")
        for name, value in headers:
            connection.putheader(name, value)
        if method == "POST" or body:
            connection.putheader("Content-Length", str(len(body)))
        connection.endheaders(body if body else None)
        answer = connection.getresponse()
        data = answer.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise OSError("the upstream's answer is too large")
        reason = answer.reason if isinstance(answer.reason, str) and _REASON_RE.fullmatch(answer.reason) else ""
        return UpstreamResponse(answer.status, reason, tuple(answer.getheaders()), data)
    finally:
        connection.close()


# ---------------------------------------------------------------- the HTTP side

class Refused(Exception):
    def __init__(self, status: int, why: str) -> None:
        super().__init__(why)
        self.status = status
        self.why = why


class Request(NamedTuple):
    method: str
    target: str
    headers: Tuple[Tuple[str, str], ...]
    body: bytes


class Budget:
    """The bytes the relay holds in memory for requests and answers at once."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0

    def take(self, count: int) -> bool:
        if self.used + count > self.limit:
            return False
        self.used += count
        return True

    def give(self, count: int) -> None:
        self.used = max(0, self.used - count)


async def _line(reader: asyncio.StreamReader, limit: int, deadline: float) -> bytes:
    """One CRLF-terminated line without its terminator; Refused for a line that is too long, ends in a bare LF or is cut off."""
    remaining = max(0.1, deadline - time.monotonic())
    try:
        raw = await asyncio.wait_for(reader.readuntil(b"\n"), timeout=remaining)
    except asyncio.LimitOverrunError:
        raise Refused(431, "a line is too long") from None
    except asyncio.IncompleteReadError:
        raise Refused(400, "the request ended early") from None
    except asyncio.TimeoutError:
        raise Refused(408, "the request was too slow") from None
    if len(raw) > limit + 2 or not raw.endswith(b"\r\n"):
        raise Refused(431 if len(raw) > limit + 2 else 400, "a line is too long or does not end in CRLF")
    return raw[:-2]


async def read_request(reader: asyncio.StreamReader, budget: Budget) -> Tuple[Request, int]:
    """Read one request: the request line, the headers and the body, every part bounded. Returns the request and the bytes it holds in `budget` (the caller gives them back).
    Refused (with the status to answer) for anything that is not a plain, small HTTP/1.x request: a header value with a CR, LF, NUL or other control character, an obsolete folded line,
    more than 64 headers, a body over 20 MiB, two lengths, a transfer coding other than `chunked`, a chunk extension."""
    deadline = time.monotonic() + HEAD_TIMEOUT
    first = await _line(reader, MAX_REQUEST_LINE, deadline)
    found = _REQUEST_LINE_RE.fullmatch(first)
    if found is None:
        raise Refused(400, "not a request line")
    method, target = found.group(1).decode("ascii"), found.group(2).decode("ascii")
    headers: List[Tuple[str, str]] = []
    total = 0
    while True:
        line = await _line(reader, MAX_HEADER_LINE, deadline)
        if not line:
            break
        total += len(line) + 2
        if len(headers) >= MAX_HEADERS or total > MAX_HEADER_BYTES:
            raise Refused(431, "too many or too large headers")
        if line[:1] in (b" ", b"\t"):
            raise Refused(400, "a folded header line")
        parsed = _HEADER_RE.fullmatch(line)
        if parsed is None:
            raise Refused(400, "a malformed header line")
        value = parsed.group(2)
        if any(c < 0x20 and c != 0x09 or c == 0x7F for c in value):         # CR, LF, NUL and the other control characters: no header injects a second request
            raise Refused(400, "a control character in a header value")
        if _PLAIN_VALUE_RE.fullmatch(value) is not None:
            headers.append((parsed.group(1).decode("ascii").lower(), value.decode("ascii")))
        else:
            headers.append((parsed.group(1).decode("ascii").lower(), ""))        # non-ASCII text in a header: kept as a name only, never forwarded
    lengths = [v for k, v in headers if k == "content-length"]
    codings = [v.lower() for k, v in headers if k == "transfer-encoding"]
    if lengths and codings or len(lengths) > 1 or len(codings) > 1:
        raise Refused(400, "two ways to give the length of a body")
    held = 0
    body = b""
    try:
        if codings:
            if codings[0] != "chunked":
                raise Refused(501, "a transfer coding other than chunked")
            body, held = await _read_chunked(reader, budget)
        elif lengths:
            if _LENGTH_RE.fullmatch(lengths[0].encode("ascii")) is None or int(lengths[0]) > MAX_BODY:
                raise Refused(413, "the body is too large or its length is not a number")
            size = int(lengths[0])
            if not budget.take(size):
                raise Refused(503, "the relay is busy")
            held = size
            body = await _read_exactly(reader, size)
    except BaseException:
        budget.give(held)
        raise
    return Request(method, target, tuple(headers), body), held


async def _read_exactly(reader: asyncio.StreamReader, size: int) -> bytes:
    parts: List[bytes] = []
    left = size
    started = time.monotonic()
    while left > 0:
        if time.monotonic() - started > BODY_TOTAL:
            raise Refused(408, "the body was too slow")
        try:
            data = await asyncio.wait_for(reader.read(min(CHUNK, left)), timeout=BODY_IDLE)
        except asyncio.TimeoutError:
            raise Refused(408, "the body stalled") from None
        if not data:
            raise Refused(400, "the body ended early")
        parts.append(data)
        left -= len(data)
    return b"".join(parts)


async def _read_chunked(reader: asyncio.StreamReader, budget: Budget) -> Tuple[bytes, int]:
    parts: List[bytes] = []
    held = 0
    started = time.monotonic()
    try:
        while True:
            if time.monotonic() - started > BODY_TOTAL:
                raise Refused(408, "the body was too slow")
            line = await _line(reader, 16, time.monotonic() + BODY_IDLE)       # an idle time per line, `BODY_TOTAL` is the total
            if _CHUNK_SIZE_RE.fullmatch(line) is None:
                raise Refused(400, "a malformed chunk size (extensions are not accepted)")
            size = int(line, 16)
            if size == 0:
                break
            if held + size > MAX_BODY:
                raise Refused(413, "the body is too large")
            if not budget.take(size):
                raise Refused(503, "the relay is busy")
            held += size
            parts.append(await _read_exactly(reader, size))
            if await _line(reader, 0, time.monotonic() + BODY_IDLE) != b"":
                raise Refused(400, "a chunk is not followed by CRLF")
            if time.monotonic() - started > BODY_TOTAL:
                raise Refused(408, "the body was too slow")
        for _ in range(MAX_CHUNK_TRAILERS + 1):             # trailers are read and dropped
            if await _line(reader, MAX_HEADER_LINE, time.monotonic() + BODY_IDLE) == b"":
                return b"".join(parts), held
        raise Refused(431, "too many trailers")
    except BaseException:
        budget.give(held)
        raise


def _response(status: int, body: bytes, headers: Sequence[Tuple[str, str]] = (), reason: str = "") -> bytes:
    text = reason if _REASON_RE.fullmatch(reason or "") else ""
    head = ["HTTP/1.1 %d %s" % (status, text or http.client.responses.get(status, "Status")), "Content-Length: %d" % len(body), "Connection: close"]
    head += ["%s: %s" % (name, value) for name, value in headers]
    return ("\r\n".join(head) + "\r\n\r\n").encode("ascii", "replace") + body


def _error_body(status: int, why: str) -> bytes:
    return json.dumps({"ok": False, "error_code": status, "description": "relay: %s" % _clean(why, 120)}).encode("ascii")


def _returned_headers(pairs: Sequence[Tuple[str, str]]) -> List[Tuple[str, str]]:
    kept: List[Tuple[str, str]] = []
    for name, value in pairs:
        if name.lower() in RETURNED_RESPONSE_HEADERS and isinstance(value, str) and _PLAIN_VALUE_RE.fullmatch(value.encode("utf-8", "replace")) is not None:
            kept.append((name.title(), value))
    return kept


# `getMe` of Bot API 10.5 answers every flag below, and aiogram 3.34.0 requires all of them (the live run of task 20: with only the first three the bot's own `get_me` raised ClientDecodeError and the
# call was repeated for a minute). Each flag is false: this bot can do nothing.
FAKE_BOT = {"id": 424242, "is_bot": True, "first_name": "QA relay", "username": "qa_record_bot", "can_join_groups": True,
            "can_read_all_group_messages": False, "supports_guest_queries": False, "supports_inline_queries": False, "needs_inline_query_location": False,
            "can_connect_to_business": False, "has_main_web_app": False, "has_topics_enabled": False, "allows_users_to_create_topics": False,
            "has_topic_sidebar": False, "can_manage_bots": False, "supports_join_request_queries": False}


def fake_answer(method: str, query: str, counter: int) -> Dict[str, Any]:
    """The fake Bot API of the record mode: `getMe` names a bot, `getUpdates` is empty, a `send...` call returns a message, everything else is `true`."""
    if method == "getMe":
        return {"ok": True, "result": FAKE_BOT}
    if method == "getUpdates":
        return {"ok": True, "result": []}
    if method.startswith("send") or method.startswith("edit") or method.startswith("forward") or method.startswith("copy"):
        return {"ok": True, "result": {"message_id": counter, "date": int(time.time()), "chat": {"id": 1, "type": "private"}, "from": FAKE_BOT, "text": ""}}
    return {"ok": True, "result": True}


def _redact(text: str, token: Optional[str]) -> str:
    if not token:
        return text
    for form in (token, token.replace(":", "%3A"), token.replace(":", "%3a"), token.partition(":")[2]):
        if form:
            text = text.replace(form, "***")
    return text


class Relay:
    """The relay's state and handlers. `upstream` and `open_target` are the seams a test replaces; `record_log` and `refused_log` are `JsonlLog`s."""

    def __init__(self, mode: str, *, pins: Optional[Pins] = None, record_log: Optional[JsonlLog] = None, refused_log: Optional[JsonlLog] = None,
                 upstream: Optional[Callable[..., UpstreamResponse]] = None, open_target: Optional[Callable[..., Any]] = None,
                 listen: str = "0.0.0.0", http_port: int = HTTP_PORT, socks_port: int = SOCKS_PORT, record_sleep_max: float = 2.0,
                 bot_file: Optional[str] = None, socks_listen: Optional[str] = None, socks_subnet: Optional[str] = None) -> None:
        if mode not in MODES:
            raise ValueError("mode is forward or record")
        if listen not in LISTEN_HOSTS:
            raise ValueError("listen is 0.0.0.0 or 127.0.0.1")
        self.mode = mode
        self.pins = pins if pins is not None else _PINS
        self.record_log = record_log if record_log is not None else JsonlLog(None, MAX_RECORD_BYTES, MAX_RECORD_LINES)
        self.refused_log = refused_log if refused_log is not None else JsonlLog(None, MAX_REFUSED_BYTES, MAX_REFUSED_LINES)
        self.upstream = upstream if upstream is not None else https_upstream
        self.open_target = open_target if open_target is not None else _open_target
        self.listen = listen
        self.socks_listen = check_socks_listen(socks_listen if socks_listen is not None else ("127.0.0.1" if listen == "0.0.0.0" else listen))     # no address given: the loopback, never every interface
        if socks_subnet is not None:                           # a subnet that is given binds the address, whoever chose it
            socks_address(self.socks_listen, socks_subnet)
        self.binding = BotBinding(bot_file)
        self.http_port = http_port
        self.socks_port = socks_port
        self.record_sleep_max = record_sleep_max
        self.budget = Budget(MAX_INFLIGHT)
        self.http_live = 0
        self.socks_live = 0
        self.calls = 0
        self.refused_seen: set = set()
        self.executor = ThreadPoolExecutor(max_workers=WORKERS)

    # ---- HTTP
    async def handle_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.http_live >= MAX_HTTP_CONNECTIONS:
            await _finish(writer, _response(503, _error_body(503, "the relay is busy")))
            await _close(writer)
            return
        self.http_live += 1
        held = 0
        try:
            try:
                request, held = await read_request(reader, self.budget)
                answer = await self.answer(request)
            except Refused as exc:
                log("refused %d: %s" % (exc.status, exc.why))
                answer = _response(exc.status, _error_body(exc.status, exc.why))
            except (ConnectionError, OSError):
                return
            await _finish(writer, answer)
        finally:
            self.budget.give(held)
            self.http_live -= 1
            await _close(writer)

    async def answer(self, request: Request) -> bytes:
        decision = route(request.method, request.target, self.mode)
        shown = mask_path(request.target)
        if decision.kind == "refuse":
            log("refused %s %s: %s" % (request.method, shown, decision.why))
            status = 404 if request.method in METHODS else 405
            return _response(status, _error_body(status, decision.why))
        if decision.kind == "record":
            return await self.record(request)
        token = token_of(request.target)
        verdict = self.binding.verdict(token)
        if verdict != "ok":                               # a token that is not the run's test bot's goes nowhere, whoever on the internal network sent it
            self._log_bot_refused(token, method_of(request.target), verdict)
            log("refused %s %s: %s" % (request.method, shown, verdict))
            return _response(403, _error_body(403, "the relay forwards the run's test bot only"))
        headers = [(k, v) for k, v in request.headers if k in FORWARDED_REQUEST_HEADERS and v]
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(self.executor, self.upstream, request.method, request.target, headers, request.body)
        except Exception as exc:                          # the class only: an exception's text may hold the request
            log("upstream failed for %s %s: %s" % (request.method, shown, type(exc).__name__))
            return _response(502, _error_body(502, "the upstream is unavailable"))
        if not self.budget.take(len(result.body)):
            return _response(503, _error_body(503, "the relay is busy"))
        try:
            log("forward %s %s -> %d (%d bytes)" % (request.method, shown, result.status, len(result.body)))
            return _response(result.status, result.body, _returned_headers(result.headers), result.reason)
        finally:
            self.budget.give(len(result.body))

    async def record(self, request: Request) -> bytes:
        self.calls += 1
        token = token_of(request.target)
        method = method_of(request.target)
        query = request.target.partition("?")[2]
        content_type = next((v for k, v in request.headers if k == "content-type"), "")
        text = request.body.decode("utf-8", errors="replace")
        self.record_log.append({
            "t": _now(), "http": request.method, "method": method, "path": mask_path(request.target), "query": _redact(query, token)[:MAX_QUERY],
            "content_type": _clean(content_type, 100), "body_bytes": len(request.body), "body": _redact(text, token)[:RECORD_BODY_CHARS],
            "body_clipped": len(text) > RECORD_BODY_CHARS})
        log("record %s %s" % (request.method, mask_path(request.target)))
        if method == "getUpdates":
            wait = re.search(r"(?:^|&)timeout=([0-9]{1,3})(?:&|$)", query)
            await asyncio.sleep(min(float(wait.group(1)) if wait else 0.0, self.record_sleep_max))
        return _response(200, json.dumps(fake_answer(method, query, self.calls)).encode("ascii"), [("Content-Type", "application/json")])

    # ---- SOCKS5
    async def handle_socks(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.socks_live >= MAX_SOCKS_CONNECTIONS:
            await _close(writer)
            return
        self.socks_live += 1
        try:
            try:
                up = await asyncio.wait_for(self._socks_handshake(reader, writer), timeout=SOCKS_HANDSHAKE)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
                return
            if up is None:
                return
            await self._pipe(reader, writer, up[0], up[1])
        finally:
            self.socks_live -= 1
            await _close(writer)

    async def _socks_handshake(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> Optional[Tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
        head = await reader.readexactly(2)
        if head[0] != 5 or head[1] == 0:
            return None
        methods = await reader.readexactly(head[1])
        if 0 not in methods:
            writer.write(b"\x05\xff")
            await writer.drain()
            return None
        writer.write(b"\x05\x00")
        await writer.drain()
        request = await reader.readexactly(4)
        version, cmd, reserved, atyp = request
        if version != 5 or reserved != 0:
            await self._reply(writer, 1)
            return None
        address, port, shown = "", 0, ""
        if atyp == 1:
            raw = await reader.readexactly(6)
            address, port = socket.inet_ntoa(raw[:4]), struct.unpack("!H", raw[4:])[0]
            shown = address
        elif atyp == 3:
            size = (await reader.readexactly(1))[0]
            raw = await reader.readexactly(size + 2)
            text = raw[:size].decode("ascii", "replace")
            shown = text if _DOMAIN_RE.fullmatch(text) else "<invalid>"
            port = struct.unpack("!H", raw[size:])[0]
        elif atyp == 4:
            raw = await reader.readexactly(18)
            shown = str(ipaddress.IPv6Address(raw[:16]))
            port = struct.unpack("!H", raw[16:])[0]
        else:
            shown = "<atyp %d>" % atyp
        code = socks_reply_code(cmd, atyp, address, port, self.pins)
        if code != 0:
            self._log_refused(cmd, atyp, shown, port, code)
            await self._reply(writer, code)
            return None
        try:
            up = await asyncio.wait_for(self.open_target(address, port), timeout=SOCKS_CONNECT)
        except (OSError, asyncio.TimeoutError):
            await self._reply(writer, 5)
            return None
        await self._reply(writer, 0)
        return up

    def _log_bot_refused(self, token: Optional[str], method: str, why: str) -> None:
        """One line per distinct (bot id, method, reason) in the refused log: the id of the bot is public, the secret part of the token never reaches the line."""
        bot_id = token.partition(":")[0] if isinstance(token, str) else ""
        key = ("bot-token", bot_id, method, why)
        if key in self.refused_seen or len(self.refused_seen) >= MAX_REFUSED_LINES:
            return
        self.refused_seen.add(key)
        self.refused_log.append({"t": _now(), "kind": "bot-token", "why": why, "bot_id": _clean(bot_id, 12), "method": _clean(method, 64), "reply": 403})

    def _log_refused(self, cmd: int, atyp: int, shown: str, port: int, code: int) -> None:
        key = (cmd, atyp, shown, port)
        if key in self.refused_seen or len(self.refused_seen) >= MAX_REFUSED_LINES:
            return
        self.refused_seen.add(key)
        self.refused_log.append({"t": _now(), "addr": _clean(shown, 64), "port": port, "atyp": atyp, "cmd": cmd, "reply": code})
        log("socks refused: command %d address type %d, reply %d" % (cmd, atyp, code))

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, code: int) -> None:
        writer.write(bytes([5, code, 0, 1]) + b"\x00\x00\x00\x00\x00\x00")
        await writer.drain()

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, up_reader: asyncio.StreamReader, up_writer: asyncio.StreamWriter) -> None:
        activity = [time.monotonic()]
        tasks = [asyncio.ensure_future(_pump(reader, up_writer, activity)), asyncio.ensure_future(_pump(up_reader, writer, activity))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await _close(up_writer)

    # ---- running
    async def start(self) -> Tuple[List[asyncio.AbstractServer], Dict[str, int]]:
        servers = [await asyncio.start_server(self.handle_http, self.listen, self.http_port, limit=2 * MAX_HEADER_LINE)]
        ports = {"http": servers[0].sockets[0].getsockname()[1]}
        if self.mode == "forward":
            servers.append(await asyncio.start_server(self.handle_socks, self.socks_listen, self.socks_port))
            ports["socks"] = servers[1].sockets[0].getsockname()[1]
        return servers, ports

    def close(self) -> None:
        self.record_log.close()
        self.refused_log.close()
        self.executor.shutdown(wait=False)


async def _open_target(address: str, port: int) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(address, port)


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, activity: List[float]) -> None:
    try:
        while True:
            try:
                data = await asyncio.wait_for(reader.read(CHUNK), timeout=IDLE_SECONDS)
            except asyncio.TimeoutError:
                if time.monotonic() - activity[0] >= IDLE_SECONDS:
                    return
                continue
            if not data:
                return
            activity[0] = time.monotonic()
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        return


async def _finish(writer: asyncio.StreamWriter, data: bytes) -> None:
    try:
        writer.write(data)
        await writer.drain()
    except (ConnectionError, OSError):
        pass


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except (ConnectionError, OSError):
        pass


async def _serve(relay: Relay, ready: Optional[threading.Event], stop: Optional[threading.Event], ports: Optional[Dict[str, int]]) -> None:
    servers, found = await relay.start()
    try:
        if ports is not None:
            ports.update(found)
        if ready is not None:
            ready.set()
        while stop is None or not stop.is_set():
            await asyncio.sleep(0.1)
    finally:
        for server in servers:
            server.close()
        for server in servers:
            await server.wait_closed()
        relay.close()


def serve(relay: Relay, *, ready: Optional[threading.Event] = None, stop: Optional[threading.Event] = None, ports: Optional[Dict[str, int]] = None) -> None:
    """Run the relay until `stop` is set (or forever without it). `ready` is set once every listener is bound and `ports` holds the ports they got."""
    asyncio.run(_serve(relay, ready, stop, ports))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="relay_server.py", description="The Telegram relay: test-path Bot API calls and SOCKS5 to the pinned test data centres.")
    parser.add_argument("--mode", choices=MODES, default="forward", help="forward: relay to the Bot API and the test data centres; record: answer a fake Bot API, no outbound network")
    parser.add_argument("--listen", choices=LISTEN_HOSTS, default="0.0.0.0", help="where the Bot API port listens (the bot's network needs it)")
    parser.add_argument("--socks-listen", default="auto", help="where SOCKS5 listens: `auto` (the relay's own address on the first network of its container, the driver's) or an IPv4 address; never 0.0.0.0")
    parser.add_argument("--socks-subnet", default=None, help="the subnet of the driver's network: forward mode starts only when the SOCKS address lies inside it (exit 2 otherwise)")
    parser.add_argument("--http-port", type=int, default=HTTP_PORT)
    parser.add_argument("--socks-port", type=int, default=SOCKS_PORT)
    parser.add_argument("--pins", default="/relay/test-dcs.json", help="the pinned test-DC table (read once)")
    parser.add_argument("--record-log", default=None, help="the record mode's JSON-lines log")
    parser.add_argument("--refused-log", default=None, help="the JSON-lines log of refused SOCKS destinations")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    for port in (args.http_port, args.socks_port):
        if not 1 <= port <= 65535:
            sys.stderr.write("relay: a port is a number from 1 to 65535\n")
            return 2
    try:
        pins = init_pins(args.pins) if args.mode == "forward" else None
        socks_listen = None
        if args.mode == "forward":
            socks_listen = socks_address(args.socks_listen, args.socks_subnet)
        record_log = JsonlLog(args.record_log, MAX_RECORD_BYTES, MAX_RECORD_LINES)
        refused_log = JsonlLog(args.refused_log, MAX_REFUSED_BYTES, MAX_REFUSED_LINES)
    except (OSError, ValueError) as exc:
        sys.stderr.write("relay: cannot start: %s\n" % _clean(type(exc).__name__ if isinstance(exc, OSError) else exc, 120))
        return 2
    relay = Relay(args.mode, pins=pins, record_log=record_log, refused_log=refused_log, listen=args.listen, http_port=args.http_port, socks_port=args.socks_port,
                  bot_file=os.environ.get(BOT_FILE_VAR) or None, socks_listen=socks_listen, socks_subnet=args.socks_subnet if args.mode == "forward" else None)
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    ready = threading.Event()
    try:
        serve(relay, ready=ready, stop=stop)
    except OSError as exc:
        sys.stderr.write("relay: cannot listen: %s\n" % _clean(exc.strerror or type(exc).__name__, 80))
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
