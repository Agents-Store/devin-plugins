"""A small client of the Scaleway API for `lease.py`: HTTPS to one host, bounded JSON, errors that never carry the key.

`Client(secret_key, opener=None)` has `get`, `post`, `patch` and `delete`; each returns the parsed JSON object (an empty
dict for an empty answer) or raises `ApiError`. What it refuses:

- any host but the API's own (`BASE_URL`), any path outside the four products the plugin uses (Elastic Metal, Apple
  silicon, IAM, the public price catalogue), a path with `..`, `//` or a character a path needs not carry;
- a redirect (the key would travel with it), an answer larger than `MAX_BODY` bytes, an answer that is not a JSON object;
- a key that holds anything but plain token characters (it goes into one header).

The key is sent in the `X-Auth-Token` header and nowhere else. It is never in a URL, a log line or an error message:
every message is cut to a few hundred plain characters and the key is replaced in it.

An error body's `type` (a word of `[a-z0-9_]`, at most 40) and its first three `details` entries (the keys `resource`, `current` and `quota`, with a plain name of at most 40 characters, a number or a boolean as value) are read as well, because a refused
order says why only there: `HTTP 403 quotas_exceeded: quota exceeded (resource elastic_metal_server_type, current 0, quota 0)`. They are on the error as `.type` and `.details` (a value that is not plain, or holds the key, is left out and never printed).

`opener` is the one network seam: `opener(method, url, headers, body, timeout) -> (status, body_bytes)`; it raises
`OSError` (a timeout is one) or an `http.client.HTTPException` when no answer arrived. The default uses `urllib` without redirects. `GET` and `DELETE`
are repeated a few times on a network failure, a 429 or a 5xx; `POST` and `PATCH` are not (a repeated create could
rent a second machine), so a caller that cannot tell whether a `POST` arrived looks for the result itself.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Tuple

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from common import loads_bounded  # noqa: E402
from masking import plain_text  # noqa: E402

BASE_URL = "https://api.scaleway.com"
METAL = "baremetal/v1"
APPLE = "apple-silicon/v1alpha1"       # a constant, not a literal URL path: the publication gate's abs-path rule reads a string path that begins with these letters as a file system path

IAM = "iam/v1alpha1"
CATALOG = "product-catalog/v2alpha1"                  # the public price list: read without the key (`Client.get_public`)
PRODUCTS = tuple("/%s/" % product for product in (METAL, APPLE, IAM, CATALOG))
MAX_BODY = 8 * 1024 * 1024
TIMEOUT = 30.0
ATTEMPTS = 3                                         # for GET and DELETE
BACKOFF = (2.0, 6.0)
RETRY_STATUS = (429, 500, 502, 503, 504)
MAX_MESSAGE = 300
MAX_DETAILS = 3                                      # entries of an error body's `details` that are read
MAX_DETAIL_VALUE = 40                                # characters of one string value of a detail
MAX_DETAIL_CHARS = 160                               # characters of all the details in one message (the first detail is always kept)
DETAIL_KEYS = ("resource", "current", "quota")

_KEY_RE = re.compile(r"[A-Za-z0-9._~-]{8,200}", re.ASCII)
_PATH_RE = re.compile(r"/[A-Za-z0-9_./-]*", re.ASCII)
_TYPE_RE = re.compile(r"[a-z0-9_]{1,40}", re.ASCII)
_DETAIL_TEXT_RE = re.compile(r"[A-Za-z0-9_.:/-]{1,%d}" % MAX_DETAIL_VALUE, re.ASCII)       # a resource name: letters, digits and the few marks of a name
_MAX_DETAIL_NUMBER = 10 ** 15

Opener = Callable[[str, str, Mapping[str, str], Optional[bytes], float], Tuple[int, bytes]]
SLEEP: Callable[[float], None] = time.sleep          # patchable: a test never waits


class ApiError(Exception):
    """The API answered with an error status (`status` 400 and up), or did not answer (`status` 0).

    `message` is safe to print: bounded, plain, without the key. `definite` is True when the API is known to have
    refused the request (a 4xx), so a `POST` that raised it created nothing; a network failure or a 5xx may or may not
    have reached the machine room. `type` is the error body's own type word (`quotas_exceeded`) and `details` the few facts it names
    (dicts of `resource`, `current`, `quota`); both are already in `message`, and are None and empty when the body had none."""

    def __init__(self, status: int, message: str, kind: Optional[str] = None, details: Optional[list] = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.definite = 400 <= status < 500
        self.type = kind
        self.details = list(details) if details else []


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def _urllib_opener(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes], timeout: float) -> Tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read(MAX_BODY + 1)
        finally:
            exc.close()
    except urllib.error.URLError as exc:
        raise OSError(type(exc.reason).__name__ if exc.reason is not None else "URLError") from None


class Client:
    def __init__(self, secret_key: str, *, opener: Optional[Opener] = None, timeout: float = TIMEOUT) -> None:
        if not isinstance(secret_key, str) or _KEY_RE.fullmatch(secret_key) is None:
            raise ValueError("the Scaleway secret key is missing or holds characters a header cannot carry")
        self._key = secret_key
        self._opener: Opener = opener if opener is not None else _urllib_opener
        self._timeout = timeout

    # ------------------------------------------------------------ one request

    def _mask(self, text: object, limit: int = MAX_MESSAGE) -> str:
        return plain_text(str(text).replace(self._key, "<key>"), limit)

    def _error_facts(self, parsed: object) -> Tuple[Optional[str], list]:
        """The `type` and the first `MAX_DETAILS` `details` of an error body that are fit to print: a type of `[a-z0-9_]{1,40}`, and of every detail only the keys `resource`, `current` and `quota`
        whose value is a plain string (`_DETAIL_TEXT_RE`, and never one that holds the key), a finite number of sane size or a boolean. Anything else is left out, never printed, so nothing here needs an escape."""
        if not isinstance(parsed, dict):
            return None, []
        kind = parsed.get("type")
        kind = kind if isinstance(kind, str) and _TYPE_RE.fullmatch(kind) is not None and self._key not in kind else None
        raw = parsed.get("details")
        shown: list = []
        for item in raw[:MAX_DETAILS] if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            fact: dict = {}
            for key in DETAIL_KEYS:
                value = item.get(key)
                if isinstance(value, str):
                    if _DETAIL_TEXT_RE.fullmatch(value) is not None and self._key not in value:
                        fact[key] = self._mask(value, MAX_DETAIL_VALUE)
                elif isinstance(value, bool):
                    fact[key] = value
                elif isinstance(value, (int, float)) and abs(value) < _MAX_DETAIL_NUMBER:      # a float that is nan or inf fails this test too
                    fact[key] = value
            if fact:
                shown.append(fact)
        return kind, shown

    def _error_message(self, status: int, parsed: object) -> Tuple[str, Optional[str], list]:
        """`HTTP 403 quotas_exceeded: <message> (resource R, current C, quota Q)`: the status, the body's type, its message and its details. The whole stays near `MAX_MESSAGE`: the details are kept (at most
        `MAX_DETAIL_CHARS` of them, the first always) and the message gives way, because the details are what says which quota stands at which number."""
        kind, details = self._error_facts(parsed)
        head = "HTTP %d%s" % (status, " " + kind if kind else "")
        parts: list = []
        kept: list = []
        for fact in details:
            part = ", ".join("%s %s" % (key, fact[key]) for key in DETAIL_KEYS if key in fact)
            if kept and len("; ".join(parts + [part])) > MAX_DETAIL_CHARS:
                break
            parts.append(part)
            kept.append(fact)
        tail = " (%s)" % "; ".join(parts) if parts else ""
        message = parsed.get("message") if isinstance(parsed, dict) else None
        text = head
        if isinstance(message, str) and message:
            room = max(MAX_MESSAGE - len(head) - len(tail) - 2, 60)
            shown = self._mask(message, room)
            text += ": " + (shown if len(shown) <= room + 8 else shown[:room] + "...[cut]")          # an escape counts for several characters: the bound holds after them
        return text + tail, kind, kept

    @staticmethod
    def _url(path: str, query: Mapping[str, Any]) -> str:
        if not isinstance(path, str) or _PATH_RE.fullmatch(path) is None or ".." in path or "//" in path \
                or not path.startswith(PRODUCTS):
            raise ValueError("not a path of the Scaleway products this plugin uses")
        pairs = []
        for name, value in sorted(query.items()):
            if value is None:
                continue
            for item in value if isinstance(value, (list, tuple)) else [value]:
                pairs.append((str(name), str(item)))
        return BASE_URL + path + ("?" + urllib.parse.urlencode(pairs) if pairs else "")

    def _once(self, method: str, url: str, body: Optional[bytes], timeout: Optional[float] = None, public: bool = False) -> dict:
        headers = {"Accept": "application/json", "User-Agent": "deep-qa-lease"} if public else \
            {"X-Auth-Token": self._key, "Accept": "application/json", "User-Agent": "deep-qa-lease"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            status, raw = self._opener(method, url, headers, body, self._timeout if timeout is None else timeout)
        except (OSError, http.client.HTTPException) as exc:        # a cut connection or a half answer (IncompleteRead, BadStatusLine) is no answer either
            raise ApiError(0, "no answer from the Scaleway API (%s)" % self._mask(type(exc).__name__)) from None
        if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_BODY:
            raise ApiError(status if isinstance(status, int) else 0, "the Scaleway API answered with more than %d bytes" % MAX_BODY)
        parsed: object = {}
        text = ""
        if raw:
            try:
                text = bytes(raw).decode("utf-8")
                parsed = loads_bounded(text)
            except (ValueError, UnicodeDecodeError):
                if 200 <= status < 300:
                    raise ApiError(status, "the Scaleway API answered with something that is not JSON") from None
                parsed = {}
        if not 200 <= status < 300:
            text, kind, details = self._error_message(status, parsed)
            raise ApiError(status, text, kind, details)
        if not isinstance(parsed, dict):
            raise ApiError(status, "the Scaleway API answered with something that is not a JSON object")
        return parsed

    def request(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None, *, attempts: Optional[int] = None,
                timeout: Optional[float] = None, public: bool = False, **query: Any) -> dict:
        """One request. `attempts` (default 3 for GET and DELETE, 1 for the others) and `timeout` (default `TIMEOUT`) let a caller that has a wall-time
        budget bound the call: `get_once` is one attempt with a short timeout."""
        url = self._url(path, query)
        data = None if body is None else json.dumps(dict(body)).encode("utf-8")
        attempts = (ATTEMPTS if method in ("GET", "DELETE") else 1) if attempts is None else attempts
        if public and (method != "GET" or not path.startswith("/%s/" % CATALOG)):
            raise ValueError("only a GET of the public catalogue is sent without the key")
        for attempt in range(attempts):
            try:
                return self._once(method, url, data, timeout, public)
            except ApiError as exc:
                last = attempt == attempts - 1
                if last or not (exc.status == 0 or exc.status in RETRY_STATUS):
                    raise
                SLEEP(BACKOFF[min(attempt, len(BACKOFF) - 1)])
        raise AssertionError("unreachable")  # pragma: no cover

    # ------------------------------------------------------------ the four verbs

    def get(self, path: str, **query: Any) -> dict:
        return self.request("GET", path, None, **query)

    def get_public(self, path: str, **query: Any) -> dict:
        """A `GET` of the public price catalogue, sent without the key (the list is public; the key has no business there)."""
        return self.request("GET", path, None, public=True, **query)

    def get_once(self, path: str, *, timeout: float, **query: Any) -> dict:
        """A `GET` with one attempt and its own `timeout`: for a loop that must end by the clock, whatever the API does."""
        return self.request("GET", path, None, attempts=1, timeout=timeout, **query)

    def post(self, path: str, body: Optional[Mapping[str, Any]] = None, **query: Any) -> dict:
        return self.request("POST", path, {} if body is None else body, **query)

    def patch(self, path: str, body: Optional[Mapping[str, Any]] = None, **query: Any) -> dict:
        return self.request("PATCH", path, {} if body is None else body, **query)

    def delete(self, path: str, **query: Any) -> dict:
        return self.request("DELETE", path, None, **query)
