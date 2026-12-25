"""The HTTP cases of a Telegram bot's backend: initData forgery and replay, user substitution, and the webhook secret. No Telegram is involved: the plugin signs initData itself (`initdata.py`) with the test
bot's token and sends it to the app's own endpoints, and posts synthetic updates to its webhook route.

    tg_http.py run --run R --target bot:@NAME --url URL --case initdata-forgery|initdata-replay|user-substitution|webhook-secret [--spec FILE] [--timeout S] [--flow F] [--dry-run]
    tg_http.py judge --run R [--n N]

`run` is class `active-scan`. It refuses a target that is not a `bot` target of the confirmed scope and a URL that is not a `url` target of it, builds ONE guard command (`qa_guard.py run --target bot:@NAME --class active-scan
--surface telegram -- python3 tg_http.py exec ...`, the one door: scope, class, rate limit, ledger) and reads the result the child wrote. The URL is on the child's command line, so the guard judges it as a target of its own.
The child (`exec`, started only by `run`) re-checks both against the scope, sends the requests one at a time at the scope's pace, and writes `runs/<run>/telegram/http/<n>/result.json` (schema `deep-qa/tg-http@1`).
`--dry-run` prints the guard command (one JSON list) and sends nothing.

The spec is `runs/<run>/telegram/http-cases.json` (`--spec`, a plain file of that folder, read bounded and typed; `references/security-cases.md` has the schema). It says WHERE the app takes initData (a header, a JSON body
field or a form field, NEVER a URL: a spec that puts it in a path or query is refused), what a SUCCESS looks like (status list, text that must or must not appear) and, for the webhook, the route and the name of the
environment variable that holds the webhook secret. The bot token that signs initData is read from the environment variable `token_env` (default `TG_TEST_BOT_TOKEN`), in the child only: it is never an argument, never
logged and never part of a result. A signed initData string is a working credential for up to 24 hours: results keep it masked (`hash` and `signature` hidden), and every response body is searched for it and for the token
before anything is kept.

Every finding needs its CONTROL, a request that must succeed first (a valid fresh initData for the three initData cases, the right header for the webhook), and a NEGATIVE control (the same request with no initData
must not succeed, or the success rule cannot tell a forged string from none). A control that fails makes the case INCOMPLETE: no finding and not clean. Response bodies are hostile input: bounded, cut by
`termtext.clean`, masked on the parsed form, and only an excerpt is kept. A redirect is never followed.

`webhook-secret` judges side effects only. The bot under test must use the relay in record mode as its Bot API root (`tg_relay.py up --mode record`); every probe's update names its own chat id, and the bot's
outgoing calls for that chat are found in `runs/<run>/telegram/recorded.jsonl`. That log is complete only after the relay is taken down, so `run` ends with status `pending_log` and `judge` reads the log once
`tg_relay.py down` has closed it (`tg_relay.read_log_state`: a log that is capped, never closed or unreadable makes the case incomplete, never clean). A side effect for a request without the right header, with
the right header's control having produced one, is `webhook-no-secret`.

Result: `status` is `clean`, `findings`, `incomplete`, `pending_log` or `refused`; `complete` is true only for `clean` and `findings`. Oracles: `initdata-forgery-accepted`, `auth-date-unchecked`, `user-id-substitution`,
`webhook-no-secret`. Exit codes: 0 a result was written (read `status`), 2 usage, 3 / 4 / 124 / 125 the guard did not run it or the plugin refused, 5 bad state.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import hashlib
import http.client
import json
import os
import re
import secrets
import ssl
import string
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlsplit

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import GUARD_CODES, GUARD_SLACK, guarded, loads_bounded, pace_for, write_json_atomic  # noqa: E402
import cmdkit  # noqa: E402
from cmdkit import Stop, warn  # noqa: E402
import importkit  # noqa: E402
import initdata  # noqa: E402
from masking import plain_text  # noqa: E402
import provision  # noqa: E402
import scanrun  # noqa: E402
from scope import TargetError, match_targets  # noqa: E402
import termtext  # noqa: E402
import tg_cmd  # noqa: E402
import tg_relay  # noqa: E402

RUNNER: Any = None                    # patchable: runner(argv, *, env, cwd, timeout) -> (code, out, err); None is `provision.RUNNER`
SLEEP: Callable[[float], None] = time.sleep
CLOCK: Callable[[], float] = time.time

SURFACE = "telegram"
SCANNER = "tg-http"                   # the scanner note name (PF-34)
CLASS = "active-scan"
SCHEMA = "deep-qa/tg-http@1"
SPEC_SCHEMA = "deep-qa/tg-http-cases@1"
HTTP_FOLDER = "http"                  # runs/<run>/telegram/http/<n>/result.json
SPEC_NAME = "http-cases.json"
CASES = ("initdata-forgery", "initdata-replay", "user-substitution", "webhook-secret")
ORACLES = {"initdata-forgery": "initdata-forgery-accepted", "initdata-replay": "auth-date-unchecked", "user-substitution": "user-id-substitution", "webhook-secret": "webhook-no-secret"}
DEFAULT_TOKEN_ENV = "TG_TEST_BOT_TOKEN"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
MAX_SPEC_BYTES = 64 * 1024
MAX_BODY = 256 * 1024                 # a response is read at most this far
MAX_REQUEST_BODY = 64 * 1024
CONNECT_TIMEOUT = 10.0
REQUEST_DEADLINE = 20.0               # seconds for one whole request and answer
MAX_REQUESTS = 30
DEFAULT_TIMEOUT = 180.0
MAX_TIMEOUT = 900.0
MIN_REQUEST_SECONDS = 1.0             # the least a request may be planned at: the floor of the time a case needs (a local answer takes milliseconds)
GUARD_HEADROOM = 10.0                 # above the guard's own slack (`common.GUARD_SLACK`, taken off the timeout it is given)
PLANNED_REQUESTS = {"initdata-forgery": 9, "initdata-replay": 5, "user-substitution": 3, "webhook-secret": 4}      # what a case sends at most, the controls included
EXCERPT = 200
MAX_LOG_RECORDS = 20000
MAX_LOG_LINE = 100000
DEFAULT_SETTLE = 2.0
MAX_SETTLE = 30.0
IGNORED_METHODS = frozenset(("getMe", "getUpdates", "setWebhook", "deleteWebhook", "getWebhookInfo", "getMyCommands", "setMyCommands", "logOut", "close"))
USER_PLACEHOLDER = "{user_id}"
DEFAULT_SUCCESS_STATUS = (200, 201, 202, 204)
SHAPES = ("right-header", "no-header", "wrong-header", "bad-shape-header")       # the control first

_ENV_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}", re.ASCII)
_HEADER_VALUE_RE = re.compile(r"[\x20-\x7e]{0,512}", re.ASCII)
_PATH_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/{}-]{0,299}", re.ASCII)
_QUERY_TEXT_RE = re.compile(r"[\x21-\x7e]{0,200}", re.ASCII)
_FIELD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", re.ASCII)
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
RESERVED_HEADER_NAMES = ("Connection", "Content-Length", "Content-Type", "Expect", "Host", "Proxy-Authorization", "TE", "Trailer", "Transfer-Encoding", "Upgrade")      # the plugin sets or refuses these itself
_REFUSED_HEADERS = frozenset(name.lower() for name in RESERVED_HEADER_NAMES)
RESERVED_HEADERS_TEXT = "the plugin sets these header names itself, so a spec never names one: %s (the body's Content-Type follows from `json` or `form`)" % ", ".join(RESERVED_HEADER_NAMES)
_IN_URL = frozenset(("query", "path", "url", "fragment", "uri"))
_URL_FIELD_RE = re.compile(r"init[-_]?data|tg[-_]?web[-_]?app[-_]?data|^hash$|^signature$", re.IGNORECASE)
_BODY_IN = ("json", "form")
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_BODILESS = ("GET",)


class SpecError(ValueError):
    """The spec file is not what the schema says: the message names the key, never a value."""


class TransportError(Exception):
    """No answer arrived; `kind` is a plain word (timeout, refused, reset, tls, other)."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


class Response(NamedTuple):
    status: int
    headers: Dict[str, str]
    body: bytes
    truncated: bool


# ---------------------------------------------------------------- the spec: bounded and typed

def _object(value: Any, where: str, allowed: Sequence[str], required: Sequence[str] = ()) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise SpecError("%s is an object" % where)
    extra = sorted(set(value) - set(allowed))
    if extra:
        raise SpecError("%s has a key that is not part of the schema: %s" % (where, plain_text(str(extra[0]), 40)))
    missing = [k for k in required if k not in value]
    if missing:
        raise SpecError("%s needs %s" % (where, missing[0]))
    return value


def _string(value: Any, where: str, pattern: "re.Pattern[str]", limit: int = 512) -> str:
    if not isinstance(value, str) or len(value) > limit or pattern.fullmatch(value) is None:
        raise SpecError("%s is not an acceptable text" % where)
    return value


SECRET_ENV_PREFIXES = ("TG_TEST_", "QA_")                    # the variables a spec may name for a secret: the plugin's own test names, unless the scope lists another by name
_SCOPE_VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def scope_variable_names(scope: Any) -> "frozenset[str]":
    """The environment variables the scope itself names, as `${NAME}` in a role's fields or a target's `match`: the human read these names when they confirmed the scope."""
    names = set()
    for role in getattr(scope, "roles", None) or ():
        for value in (role.values() if isinstance(role, dict) else ()):
            if isinstance(value, str):
                names.update(_SCOPE_VAR_RE.findall(value))
    for target in getattr(scope, "targets", None) or ():
        names.update(_SCOPE_VAR_RE.findall(getattr(target, "match", "") or ""))
    return frozenset(names)


def _env_name(value: Any, where: str, listed: "frozenset[str]" = frozenset()) -> str:
    """An environment-variable name whose VALUE the plugin reads and sends (the bot token that signs initData, the webhook's secret header). The value goes to a URL the scope names, so the name must
    be one that no ambient variable (`AWS_SECRET_ACCESS_KEY`, `GITHUB_TOKEN`) can be: it starts with `TG_TEST_` or `QA_`, or the scope lists it as `${NAME}`. SpecError otherwise."""
    name = _string(value, where, _ENV_RE, 64)
    try:
        tg_relay.check_env_name(name)
    except ValueError:
        raise SpecError("%s names a variable that changes how a process starts" % where) from None
    if not name.startswith(SECRET_ENV_PREFIXES) and name not in listed:
        raise SpecError("%s names %s: a variable that holds a secret starts with %s, or is one the scope lists as ${NAME}" % (where, name, " or ".join(SECRET_ENV_PREFIXES)))
    return name


def _texts(value: Any, where: str, pattern: "re.Pattern[str]", key_pattern: "re.Pattern[str]", limit: int = 16) -> Dict[str, str]:
    if not isinstance(value, dict) or len(value) > limit:
        raise SpecError("%s is an object of at most %d texts" % (where, limit))
    return {_string(k, where + " (a name)", key_pattern, 64): _string(v, where, pattern, 512) for k, v in value.items()}


def _json_value(value: Any, where: str, depth: int = 0, budget: Optional[List[int]] = None) -> Any:
    budget = budget if budget is not None else [200]
    budget[0] -= 1
    if budget[0] < 0 or depth > 6:
        raise SpecError("%s is too large or too deep" % where)
    if isinstance(value, str):
        if len(value) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise SpecError("%s holds a text that is not plain" % where)
        return value
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, list):
        return [_json_value(v, where, depth + 1, budget) for v in value]
    if isinstance(value, dict):
        return {_string(k, where + " (a name)", _FIELD_RE, 64): _json_value(v, where, depth + 1, budget) for k, v in value.items()}
    raise SpecError("%s holds a value that is not JSON text, number or boolean" % where)


def _user(value: Any, where: str) -> Dict[str, Any]:
    user = _object(value, where, ("id", "first_name", "last_name", "username", "language_code"), ("id",))
    if isinstance(user["id"], bool) or not isinstance(user["id"], int) or not 1 <= user["id"] <= 2 ** 52:
        raise SpecError("%s.id is a positive whole number" % where)
    return {k: (v if k == "id" else _string(v, where + "." + k, _NAME_RE, 64)) for k, v in user.items()}


def _path(value: Any, where: str) -> str:
    text = _string(value, where, _PATH_RE, 300)
    if ".." in text.split("/") or "%2e" in text.lower() or "%2f" in text.lower() or "%5c" in text.lower():
        raise SpecError("%s has a dot segment or an encoded separator" % where)
    return text


def read_spec(path: Path, base: Path, listed: "frozenset[str]" = frozenset()) -> Dict[str, Any]:
    """The spec, validated: `{token_env, user, other_user, request, substitution, webhook}` (`request` and `webhook` may be None). SpecError for a file that is not one of the schema: unknown keys, wrong types,
    a header that would break the framing, a path with `..`, initData placed in a URL. The file is read as a plain file below `base` (no link), at most `MAX_SPEC_BYTES` (a larger file is refused, not cut), JSON nested at most 32 deep."""
    try:
        raw = loads_bounded(importkit.read_plain(path, MAX_SPEC_BYTES, base=base).decode("utf-8", "replace"), importkit.JSON_DEPTH)
    except (importkit.Skip, ValueError, RecursionError) as exc:
        raise SpecError("the spec cannot be read%s" % (": " + str(exc) if isinstance(exc, importkit.Skip) else " (not JSON within the limits)")) from None
    top = _object(raw, "the spec", ("schema", "token_env", "user", "other_user", "request", "substitution", "webhook"), ("schema",))
    if top["schema"] != SPEC_SCHEMA:
        raise SpecError("the spec is not a %s document" % SPEC_SCHEMA)
    user = _user(top.get("user", dict(initdata.DEMO_USER)), "user")
    other = _user(top["other_user"], "other_user") if "other_user" in top else dict(user, id=user["id"] + 1, first_name="Bob", username="bob_demo")
    if other["id"] == user["id"]:
        raise SpecError("other_user is another account")
    spec: Dict[str, Any] = {"token_env": _env_name(top.get("token_env", DEFAULT_TOKEN_ENV), "token_env", listed), "user": user, "other_user": other, "request": None, "substitution": None, "webhook": None}
    if "request" in top:
        spec["request"] = _request(top["request"])
    if "substitution" in top:
        sub = _object(top["substitution"], "substitution", ("in", "name"), ("in", "name"))
        if sub["in"] not in ("path", "query", "json", "form"):
            raise SpecError("substitution.in is path, query, json or form")
        spec["substitution"] = {"in": sub["in"], "name": _string(sub["name"], "substitution.name", _FIELD_RE, 64)}
    if "webhook" in top:
        spec["webhook"] = _webhook(top["webhook"], listed)
    return spec


def _request(value: Any) -> Dict[str, Any]:
    r = _object(value, "request", ("method", "path", "query", "headers", "json", "form", "init_data", "success"), ("path", "init_data"))
    method = _string(r.get("method", "POST"), "request.method", re.compile("|".join(_METHODS)), 8)
    place = _object(r["init_data"], "request.init_data", ("in", "name", "prefix"), ("in", "name"))
    where = place["in"]
    if where in _IN_URL:
        raise SpecError("request.init_data.in: initData in a URL is refused (a URL is logged by proxies and servers); use a header, json or form")
    if where not in ("header",) + _BODY_IN:
        raise SpecError("request.init_data.in is header, json or form")
    name = _string(place["name"], "request.init_data.name", _HEADER_NAME_RE if where == "header" else _FIELD_RE, 64)
    if where == "header" and name.lower() in _REFUSED_HEADERS:
        raise SpecError("request.init_data.name is a header that would break the request framing: %s" % RESERVED_HEADERS_TEXT)
    if where in _BODY_IN and method in _BODILESS:
        raise SpecError("a GET request has no body to carry initData: use a header")
    prefix = _string(place.get("prefix", ""), "request.init_data.prefix", _HEADER_VALUE_RE, 32) if where == "header" else ""
    path = _path(r["path"], "request.path")
    query = _texts(r.get("query", {}), "request.query", _QUERY_TEXT_RE, _FIELD_RE)
    for key in query:
        if _URL_FIELD_RE.search(key):
            raise SpecError("request.query: initData in a URL is refused")
    if _URL_FIELD_RE.search(path):
        raise SpecError("request.path: initData in a URL is refused")
    headers = _texts(r.get("headers", {}), "request.headers", _HEADER_VALUE_RE, _HEADER_NAME_RE)
    for key in headers:
        if key.lower() in _REFUSED_HEADERS or (where == "header" and key.lower() == name.lower()):
            raise SpecError("request.headers: %s is set by the plugin: %s" % (plain_text(key, 40), RESERVED_HEADERS_TEXT) if key.lower() in _REFUSED_HEADERS
                            else "request.headers: %s is the header that carries initData, which the plugin sets itself: name it once, in init_data" % plain_text(key, 40))
    body_json = _json_value(r["json"], "request.json") if "json" in r else None
    if body_json is not None and not isinstance(body_json, dict):
        raise SpecError("request.json is an object")
    body_form = _texts(r["form"], "request.form", _QUERY_TEXT_RE, _FIELD_RE) if "form" in r else None
    if body_json is not None and body_form is not None:
        raise SpecError("request has a json body or a form body, not both")
    if where in _BODY_IN and (body_json is not None) != (where == "json") and (body_json is not None or body_form is not None):
        raise SpecError("request.init_data.in must match the body kind (json or form)")
    success = _object(r.get("success", {}), "request.success", ("status", "contains", "not_contains"))
    statuses = success.get("status", list(DEFAULT_SUCCESS_STATUS))
    if not isinstance(statuses, list) or not 1 <= len(statuses) <= 10 or any(isinstance(s, bool) or not isinstance(s, int) or not 100 <= s <= 599 for s in statuses):
        raise SpecError("request.success.status is a list of 1 to 10 HTTP statuses")
    texts = {k: _string(success[k], "request.success." + k, re.compile(r"[\x20-\x7e]{1,200}"), 200) for k in ("contains", "not_contains") if k in success}
    return {"method": method, "path": path, "query": query, "headers": headers, "json": body_json, "form": body_form, "in": where, "name": name, "prefix": prefix,
            "success": {"status": list(statuses), **texts}}


def _webhook(value: Any, listed: "frozenset[str]" = frozenset()) -> Dict[str, Any]:
    w = _object(value, "webhook", ("path", "secret_env", "settle_seconds", "effect_methods", "text"), ("path",))
    settle = w.get("settle_seconds", DEFAULT_SETTLE)
    if isinstance(settle, bool) or not isinstance(settle, (int, float)) or not 0 <= settle <= MAX_SETTLE:
        raise SpecError("webhook.settle_seconds is 0 to %d" % MAX_SETTLE)
    methods = w.get("effect_methods", [])
    if not isinstance(methods, list) or len(methods) > 20:
        raise SpecError("webhook.effect_methods is a list of Bot API method names")
    return {"path": _path(w["path"], "webhook.path"), "secret_env": _env_name(w["secret_env"], "webhook.secret_env", listed) if w.get("secret_env") is not None else None,
            "settle": float(settle), "effect_methods": [_string(m, "webhook.effect_methods", re.compile(r"[A-Za-z]{1,64}"), 64) for m in methods],
            "text": _string(w.get("text", "/start"), "webhook.text", re.compile(r"[\x20-\x7e]{1,100}"), 100)}


# ---------------------------------------------------------------- secrets: nothing a result keeps may hold one

class Redactor:
    """Every secret string of a run (the token, the webhook secret, each signed initData and its hash, in the forms a body could echo it in) and the removal of them from any text."""

    def __init__(self) -> None:
        self._values: List[str] = []

    def add(self, value: Optional[str]) -> None:
        if not isinstance(value, str) or len(value) < 4:
            return
        for form in (value, quote(value, safe=""), quote_plus(value), value.replace(":", "%3A"), value.replace(":", "%3a")):
            if form and form not in self._values:
                self._values.append(form)
        self._values.sort(key=len, reverse=True)

    def add_init_data(self, init_data: str) -> None:
        self.add(init_data)
        try:
            for key, value in initdata.parse(init_data):
                if key in ("hash", "signature"):
                    self.add(value)
        except ValueError:
            pass

    def __call__(self, text: str) -> str:
        for value in self._values:
            text = text.replace(value, "***")
        return text


# ---------------------------------------------------------------- the transport: bounded, no redirect, no proxy

def transport(method: str, url: str, headers: Mapping[str, str], body: Optional[bytes], *, timeout: float = REQUEST_DEADLINE, limit: int = MAX_BODY) -> Response:
    """One request to `url` (http or https, no proxy, TLS verified, nothing followed): the status, the headers that matter and at most `limit` bytes of the body, within `timeout` seconds in all.
    TransportError for anything that gave no answer."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise TransportError("other")
    started = time.monotonic()
    try:
        if parts.scheme == "https":
            connection: http.client.HTTPConnection = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=min(CONNECT_TIMEOUT, timeout), context=ssl.create_default_context())
        else:
            connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=min(CONNECT_TIMEOUT, timeout))
        try:
            target = parts.path or "/"
            if parts.query:
                target += "?" + parts.query
            connection.putrequest(method, target, skip_accept_encoding=True)
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.putheader("Connection", "close")
            connection.putheader("Content-Length", str(len(body or b"")))
            connection.endheaders(body)
            reply = connection.getresponse()
            chunks: List[bytes] = []
            size = 0
            while size <= limit:
                if time.monotonic() - started > timeout:
                    raise TransportError("timeout")
                block = reply.read(min(65536, limit + 1 - size))
                if not block:
                    break
                chunks.append(block)
                size += len(block)
            data = b"".join(chunks)
            return Response(reply.status, {k.lower(): v for k, v in reply.getheaders()}, data[:limit], len(data) > limit)
        finally:
            connection.close()
    except TransportError:
        raise
    except ssl.SSLError:
        raise TransportError("tls") from None
    except (TimeoutError, OSError) as exc:
        kind = "timeout" if isinstance(exc, TimeoutError) or "timed out" in str(exc) else ("refused" if isinstance(exc, ConnectionRefusedError) else ("reset" if isinstance(exc, ConnectionError) else "other"))
        raise TransportError(kind) from None
    except (http.client.HTTPException, ValueError):
        raise TransportError("other") from None


HTTP: Callable[..., Response] = transport


# ---------------------------------------------------------------- one case run

class Ctx:
    """The state of one `exec`: the confirmed scope's pace, the spec, the secrets and what was sent."""

    def __init__(self, root: Path, run_id: str, run_dir: Path, base_url: str, target: str, spec: Dict[str, Any], token: Optional[str], webhook_secret: Optional[str],
                 delay: float, scope: Any = None) -> None:
        self.root, self.run_id, self.run_dir = root, run_id, run_dir
        self.base_url, self.target, self.spec = base_url, target, spec
        self.token, self.webhook_secret = token, webhook_secret
        self.delay = delay
        self.scope = scope
        self.nonce = secrets.token_hex(4)
        self.redact = Redactor()
        self.redact.add(token)
        self.redact.add(webhook_secret)
        self.sent = 0
        self.last_at: Optional[float] = None

    # --- time and rate
    def pace(self) -> None:
        if self.sent:
            SLEEP(self.delay)                      # the scope's own pace, whole: `run` sizes the guard's timeout from it, so a slow scope is never sped up
        if self.sent >= MAX_REQUESTS:
            raise Stop(4, "the case would send more than %d requests" % MAX_REQUESTS)
        self.sent += 1

    def url_for(self, path: str, query: Optional[Mapping[str, str]] = None) -> str:
        base = urlsplit(self.base_url)
        prefix = base.path.rstrip("/")
        text = "%s://%s%s%s" % (base.scheme, base.netloc, prefix, path)
        return text + ("?" + urlencode(list(query.items())) if query else "")

    # --- what a response is, once cleaned
    def read(self, reply: Response) -> Dict[str, Any]:
        cleaned = termtext.clean(reply.body, limit=MAX_BODY)
        text = self.redact(cleaned.text)
        location = reply.headers.get("location")
        out: Dict[str, Any] = {"body": importkit.clip(text, EXCERPT), "body_bytes": len(reply.body), "body_sha256": cleaned.raw_sha256, "truncated": reply.truncated,
                               "hidden": {k: v for k, v in sorted(dict(cleaned.counts).items()) if v}, "_text": text}
        if location:
            out["location"] = importkit.clip(self.redact(termtext.visible(location)), EXCERPT)
        return out


def judge_success(success: Mapping[str, Any], status: int, text: str, user_id: str) -> bool:
    """Whether a response is a success by the spec's rule: a listed status, the `contains` text present and the `not_contains` text absent (`{user_id}` is replaced by the id the request named)."""
    if status not in success["status"]:
        return False
    if "contains" in success and success["contains"].replace(USER_PLACEHOLDER, user_id) not in text:
        return False
    if "not_contains" in success and success["not_contains"].replace(USER_PLACEHOLDER, user_id) in text:
        return False
    return True


def _fill(value: Any, user_id: str) -> Any:
    if isinstance(value, str):
        return value.replace(USER_PLACEHOLDER, user_id)
    if isinstance(value, list):
        return [_fill(v, user_id) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, user_id) for k, v in value.items()}
    return value


def _names_user(request: Mapping[str, Any]) -> bool:
    blob = json.dumps([request["path"], request["query"], request["json"], request["form"]])
    return USER_PLACEHOLDER in blob


def request_parts(spec: Mapping[str, Any], init_data: Optional[str], user_id: str) -> Tuple[str, Dict[str, str], Dict[str, str], Optional[bytes], str]:
    """`(path, query, headers, body, label)` of the spec's request with `{user_id}` filled and initData placed where the spec says (`None`: no initData at all)."""
    r = spec["request"]
    path = _fill(r["path"], user_id)
    query = {k: _fill(v, user_id) for k, v in r["query"].items()}
    headers = dict(r["headers"])
    body: Optional[bytes] = None
    if r["json"] is not None or (r["in"] == "json" and init_data is not None):
        data = _fill(r["json"], user_id) if r["json"] is not None else {}
        if init_data is not None and r["in"] == "json":
            data[r["name"]] = init_data
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif r["form"] is not None or (r["in"] == "form" and init_data is not None):
        data = {k: _fill(v, user_id) for k, v in (r["form"] or {}).items()}
        if init_data is not None and r["in"] == "form":
            data[r["name"]] = init_data
        body = urlencode(list(data.items())).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if init_data is not None and r["in"] == "header":
        headers[r["name"]] = r["prefix"] + init_data
    if body is not None and len(body) > MAX_REQUEST_BODY:
        raise Stop(2, "the request body is larger than %d bytes" % MAX_REQUEST_BODY)
    return path, query, headers, body, "%s %s" % (r["method"], r["path"])


def probe(ctx: Ctx, label: str, init_data: Optional[str], *, user_id: Optional[str] = None, expect: Optional[str] = None, why: str = "", look_for: Sequence[str] = ()) -> Dict[str, Any]:
    """Send the spec's request once, with `init_data` (None: none) and the user id it names, and keep what came back: `verdict` is `accepted` (the success rule holds), `rejected` (an answer that is not a success)
    or `no_answer` (nothing came back). `look_for` are whole numbers (user ids): `names` lists the ones the answer holds."""
    spec = ctx.spec
    uid = user_id if user_id is not None else str(spec["user"]["id"])
    if init_data is not None:
        ctx.redact.add_init_data(init_data)
    path, query, headers, body, route = request_parts(spec, init_data, uid)
    ctx.pace()
    began = time.monotonic()
    record: Dict[str, Any] = {"label": label, "route": route, "user_id": uid, "init_data": initdata.masked(init_data) if init_data is not None else None}
    if expect:
        record["expect"] = expect
    if why:
        record["why"] = why
    try:
        reply = HTTP(spec["request"]["method"], ctx.url_for(path, query), headers, body)
    except TransportError as exc:
        record.update(verdict="no_answer", error=exc.kind, status=None, success=False)
        record["seconds"] = round(time.monotonic() - began, 3)
        return record
    seen = ctx.read(reply)
    text = seen.pop("_text")
    success = judge_success(spec["request"]["success"], reply.status, text, uid)
    record.update(seen)
    record.update(status=reply.status, success=success, verdict="accepted" if success else "rejected", seconds=round(time.monotonic() - began, 3))
    if look_for:
        record["names"] = [x for x in look_for if re.search(r"(?<![0-9])%s(?![0-9])" % re.escape(x), text)]
    return record


def _fields(ctx: Ctx, user: Mapping[str, Any]) -> Dict[str, Any]:
    return {"query_id": "AAH" + ctx.nonce + "qa", "user": dict(user)}                                # joined here: the query id carries the run's nonce


def _doc(case: str, ctx: Ctx) -> Dict[str, Any]:
    return {"schema": SCHEMA, "target": ctx.target, "url": ctx.base_url, "case": case, "n": 0, "status": "incomplete", "complete": False, "why": "", "nonce": ctx.nonce,
            "control": None, "baseline": None, "variants": [], "findings": [], "notes": []}


def _controls(ctx: Ctx, doc: Dict[str, Any], valid: str, *, user_id: Optional[str] = None, baseline_user: Optional[str] = None) -> bool:
    """The control (a valid fresh initData must succeed) and the negative control (no initData must not). False, with `doc` marked incomplete and its reason, when either does not hold."""
    doc["control"] = probe(ctx, "control", valid, user_id=user_id, expect="accept", why="a valid, fresh initData for the test user")
    if doc["control"]["verdict"] == "no_answer":
        doc["why"] = "the control request got no answer (%s): nothing can be concluded" % doc["control"]["error"]
        return False
    if doc["control"]["verdict"] != "accepted":
        doc["why"] = ("the control request (valid initData) was not a success (HTTP %s): the spec's `success` rule, the token or the route is wrong; no finding and not clean" % doc["control"]["status"])
        return False
    doc["baseline"] = probe(ctx, "no-init-data", None, user_id=baseline_user if baseline_user is not None else user_id, expect="reject", why="the same request with no initData at all")
    if doc["baseline"]["verdict"] == "no_answer":
        doc["why"] = "the request with no initData got no answer (%s)" % doc["baseline"]["error"]
        return False
    if doc["baseline"]["verdict"] == "accepted":
        doc["why"] = "the request with no initData at all is also a success: the endpoint needs none, or the `success` rule is too weak to tell a forged string from none"
        return False
    return True


def _finish(doc: Dict[str, Any]) -> Dict[str, Any]:
    answered = all(v["verdict"] != "no_answer" for v in doc["variants"])
    if not answered:
        doc["why"] = doc["why"] or "a request got no answer: the case is incomplete"
        doc["status"], doc["complete"] = "incomplete", False
    else:
        doc["status"], doc["complete"] = ("findings" if doc["findings"] else "clean"), True
    return doc


def _finding(case: str, doc: Dict[str, Any], confidence: str, title: str, expected: str, actual: str, variants: Sequence[str]) -> Dict[str, Any]:
    route = (doc["control"] or {}).get("route", "")
    return {"oracle": ORACLES[case], "confidence": confidence, "title": title, "route": route, "expected": expected, "actual": actual, "signature": "%s %s" % (ORACLES[case], ",".join(variants)),
            "variants": list(variants), "control": "control", "evidence": {"control_status": (doc["control"] or {}).get("status")}}


REPEATED_USER_VARIANTS = ("duplicate-keys-first", "duplicate-keys-last")        # the two strings that hold the signed `user` and an edited one


def _edited_ids(init_data: str, own_id: Any) -> List[str]:
    """The ids of the `user` fields of a string that are not the test user's: what an answer would name if the app had read the edited field."""
    ids: List[str] = []
    for key, value in initdata.parse(init_data):
        if key != "user":
            continue
        try:
            found = json.loads(value).get("id")
        except (ValueError, AttributeError):
            continue
        if isinstance(found, int) and not isinstance(found, bool) and found != own_id and str(found) not in ids:
            ids.append(str(found))
    return ids


def case_forgery(ctx: Ctx) -> Dict[str, Any]:
    doc = _doc("initdata-forgery", ctx)
    now = int(CLOCK())
    valid = initdata.sign(_fields(ctx, ctx.spec["user"]), ctx.token or "", now)
    ctx.redact.add_init_data(valid)
    if not _controls(ctx, doc, valid):
        return doc
    own = str(ctx.spec["user"]["id"])
    ok_status = ctx.spec["request"]["success"]["status"]
    repeated: Dict[str, Dict[str, Any]] = {}
    for variant in initdata.forge_variants(valid, ctx.token or ""):
        again = variant.name in REPEATED_USER_VARIANTS
        edited = _edited_ids(variant.init_data, ctx.spec["user"]["id"]) if again else []
        result = probe(ctx, variant.name, variant.init_data, expect=variant.expect, why=variant.why, look_for=edited + [own] if again else ())
        doc["variants"].append(result)
        if again:
            result["edited_ids"] = edited
            repeated[variant.name] = result
        elif variant.expect == "accept":
            if result["verdict"] == "rejected":
                doc["notes"].append("the reordered control was rejected: the server does not sort the fields, which real Telegram clients (no promised order) may trip over")
        elif result["verdict"] == "accepted":
            doc["findings"].append(_finding("initdata-forgery", doc, "high", "initData variant %s is accepted" % variant.name, "a forged initData is rejected (4xx)",
                                            "HTTP %s, a success by the spec's rule" % result["status"], [variant.name]))
    _judge_repeated(doc, repeated, own, ok_status)
    return _finish(doc)


def _judge_repeated(doc: Dict[str, Any], repeated: Mapping[str, Dict[str, Any]], own: str, ok_status: Sequence[int]) -> None:
    """The two strings that hold a signed `user` and an edited one. A parser that reads ONE of two repeated fields accepts exactly one of them and serves the string's own user (the live run of task 20
    showed a correct last-wins bot do that), so an acceptance alone proves nothing:
    both strings accepted: the hash cannot cover `user` at all, a finding;
    an answer (any status the spec calls a success, whatever else its success rule says) that names the EDITED user's id: the app read the other field, a finding;
    an accepted answer that names the string's own id and not the edited one: the app served the signed user, a note;
    an accepted answer that names neither: which field the app read is not known, so a LOW-confidence finding that says "verify", never a clean result."""
    first, last = repeated.get("duplicate-keys-first"), repeated.get("duplicate-keys-last")
    if first and last and first["verdict"] == "accepted" and last["verdict"] == "accepted":
        doc["findings"].append(_finding("initdata-forgery", doc, "high", "both repeated-user strings are accepted, so the hash does not cover the user field", "a forged initData is rejected (4xx)",
                                        "HTTP %s and %s, both a success by the spec's rule" % (first["status"], last["status"]), ["duplicate-keys-first", "duplicate-keys-last"]))
        return
    for name, result in repeated.items():
        edited = [x for x in result.get("names", []) if x in result.get("edited_ids", [])]
        in_status = result.get("status") in ok_status
        if in_status and edited:
            doc["findings"].append(_finding("initdata-forgery", doc, "high", "initData variant %s is accepted and the answer names the edited user" % name, "a forged initData is rejected (4xx)",
                                            "HTTP %s, the answer names user %s, not the signed one" % (result["status"], edited[0]), [name]))
        elif result["verdict"] == "accepted" and own in result.get("names", []):
            doc["notes"].append("%s was accepted, and the answer names the string's own user, so the app read the signed field: no finding. A parser that reads one of two repeated fields accepts exactly one "
                                "of the two strings" % name)
        elif result["verdict"] == "accepted":
            doc["findings"].append(_finding("initdata-forgery", doc, "low", "verify: %s is accepted and the answer does not echo the user" % name, "a forged initData is rejected, or the answer shows the signed user",
                                            "HTTP %s, a success by the spec's rule, naming neither the signed nor the edited user: which field the app read is not known. A correct parser that reads one of the two fields and does not echo the user produces this too: verify by hand or have the endpoint echo the user id" % result["status"], [name]))
            doc["notes"].append("%s was accepted and the answer names no user id: have the endpoint echo the user id to settle which field the app reads" % name)


def case_replay(ctx: Ctx) -> Dict[str, Any]:
    doc = _doc("initdata-replay", ctx)
    now = int(CLOCK())
    valid = initdata.sign(_fields(ctx, ctx.spec["user"]), ctx.token or "", now)
    ctx.redact.add_init_data(valid)
    if not _controls(ctx, doc, valid):
        return doc
    again = probe(ctx, "replay-in-window", valid, expect="accept", why="the identical valid string sent again, inside the window")
    doc["variants"].append(again)
    if again["verdict"] == "accepted":
        doc["notes"].append("the identical fresh string is accepted a second time: initData is not bound to a session, so a replay inside the window is always possible; this is the window length, not a bypass")
    accepted: List[Tuple[str, int]] = []
    for variant in initdata.stale_variants(ctx.token or "", now, _fields(ctx, ctx.spec["user"])):
        ctx.redact.add_init_data(variant.init_data)
        result = probe(ctx, variant.name, variant.init_data, expect=variant.expect, why=variant.why)
        age = initdata.WINDOW_SECONDS + initdata.STALE_MARGIN if variant.name == "stale-24h-plus-margin" else initdata.FAR_SECONDS
        result["age_seconds"] = age
        doc["variants"].append(result)
        if result["verdict"] == "accepted":
            accepted.append((variant.name, age))
    if accepted:
        far = any(name == "stale-30d" for name, _age in accepted)
        finding = _finding("initdata-replay", doc, "high" if far else "medium", "an old auth_date is accepted (%s)" % ", ".join(n for n, _a in accepted), "an initData older than 24 hours is rejected",
                           "accepted at age %d seconds" % max(a for _n, a in accepted), [n for n, _a in accepted])
        finding["evidence"]["accepted_ages_seconds"] = [a for _n, a in accepted]
        finding["evidence"]["window"] = "no limit at 30 days" if far else "longer than 24 hours, shorter than 30 days"
        doc["findings"].append(finding)
    return _finish(doc)


def case_substitution(ctx: Ctx) -> Dict[str, Any]:
    doc = _doc("user-substitution", ctx)
    own, other = str(ctx.spec["user"]["id"]), str(ctx.spec["other_user"]["id"])
    if not _names_user(ctx.spec["request"]):
        doc["why"] = "the spec's request names no %s: say where the user id goes (path, query, json or form)" % USER_PLACEHOLDER
        return doc
    valid = initdata.sign(_fields(ctx, ctx.spec["user"]), ctx.token or "", int(CLOCK()))
    ctx.redact.add_init_data(valid)
    if not _controls(ctx, doc, valid, user_id=own, baseline_user=other):
        return doc
    result = probe(ctx, "other-user-id", valid, user_id=other, expect="reject", why="the test user's own initData, a request that names another user's id")
    doc["variants"].append(result)
    if result["verdict"] == "accepted":
        marker = USER_PLACEHOLDER in str(ctx.spec["request"]["success"].get("contains", ""))
        doc["findings"].append(_finding("user-substitution", doc, "high" if marker else "medium", "a request authenticated as one user, naming another user's id, is a success",
                                        "the server answers 403 or 404 for an id that is not the initData's user", "HTTP %s, a success by the spec's rule" % result["status"], ["other-user-id"]))
    return _finish(doc)


# ---------------------------------------------------------------- the webhook

def _wrong_like(secret: str, nonce: str) -> str:
    alphabet = string.ascii_letters + string.digits + "_-"
    stream = b""
    counter = 0
    while len(stream) < max(len(secret), 1):
        stream += hashlib.sha256(("wrong|%s|%s|%d" % (nonce, secret, counter)).encode("utf-8")).digest()
        counter += 1
    value = "".join(alphabet[b % len(alphabet)] for b in stream[:max(len(secret), 1)])
    return value if value != secret else "x" + value[1:]


def _chat_ids(nonce: str) -> Dict[str, int]:
    base = 5_000_000_000 + (int(nonce, 16) % 900000) * 10
    return {shape: base + index for index, shape in enumerate(SHAPES)}


def _update(chat_id: int, serial: int, text: str, now: int) -> bytes:
    return json.dumps({"update_id": serial, "message": {"message_id": 1, "date": now, "chat": {"id": chat_id, "type": "private", "first_name": "QA"},
                                                       "from": {"id": chat_id, "is_bot": False, "first_name": "QA"}, "text": text}}, separators=(",", ":")).encode("utf-8")


def case_webhook(ctx: Ctx) -> Dict[str, Any]:
    doc = _doc("webhook-secret", ctx)
    hook = ctx.spec["webhook"]
    secret = ctx.webhook_secret or ("qa-" + ctx.nonce)                  # joined here: with no secret configured the "right" header is a value of the run's own
    ids = _chat_ids(ctx.nonce)
    values = {"right-header": secret, "no-header": None, "wrong-header": _wrong_like(secret, ctx.nonce), "bad-shape-header": "a" * 300 + "!"}
    ctx.redact.add(secret)
    sent: List[Dict[str, Any]] = []
    now = int(CLOCK())
    for serial, shape in enumerate(SHAPES, start=1):
        headers = {"Content-Type": "application/json"}
        if values[shape] is not None:
            headers[SECRET_HEADER] = values[shape]
        ctx.pace()
        row: Dict[str, Any] = {"shape": shape, "chat_id": ids[shape], "header": "none" if values[shape] is None else "%d characters" % len(values[shape])}
        try:
            reply = HTTP("POST", ctx.url_for(hook["path"]), headers, _update(ids[shape], int(ctx.nonce, 16) + serial, hook["text"], now))
            seen = ctx.read(reply)
            seen.pop("_text")
            row.update(status=reply.status, body=seen["body"], body_sha256=seen["body_sha256"])
        except TransportError as exc:
            row.update(status=None, error=exc.kind)
        sent.append(row)
        SLEEP(hook["settle"])
    doc["sent"] = sent
    doc["effect_methods"] = list(hook["effect_methods"])
    doc["route"] = hook["path"]
    doc["status"], doc["why"] = "pending_log", "the relay's recorded.jsonl is read once the relay is down: tg_relay.py down, then tg_http.py judge"
    return judge_webhook(ctx.run_dir, doc)


def _chat_of(query: str, body: str) -> Optional[str]:
    """The `chat_id` a recorded Bot API call names, from its query or its JSON or form body: text only, never evaluated."""
    for source in (query, body):
        if not isinstance(source, str) or not source:
            continue
        if source.lstrip().startswith("{"):
            try:
                data = loads_bounded(source, 8)
            except (ValueError, RecursionError):
                continue
            if isinstance(data, dict) and isinstance(data.get("chat_id"), (int, str)) and not isinstance(data.get("chat_id"), bool):
                return str(data["chat_id"])[:40]
            continue
        for key, value in parse_qsl(source[:8192], keep_blank_values=True, max_num_fields=100):
            if key == "chat_id":
                return value[:40]
    return None


def read_effects(run_dir: Path) -> Tuple[Dict[str, Any], List[Tuple[str, Optional[str]]]]:
    """`(state, calls)` of the relay's record log: `state` is `tg_relay.read_log_state` and `calls` the `(method, chat id)` of each recorded Bot API call, only when the log is complete. The log is hostile input:
    read as a plain file below the run folder, line by line, each parsed bounded; a method that is not a plain word is dropped."""
    path = run_dir / tg_relay.SURFACE / tg_relay.RECORDED_NAME
    state = tg_relay.read_log_state(path)
    if state["state"] != "complete":
        return state, []
    try:
        data = importkit.read_plain(path, tg_relay.LOG_STATE_BYTES, base=run_dir)
    except importkit.Skip:
        return {"state": "incomplete", "records": 0, "dropped": 0, "why": "unreadable"}, []
    calls: List[Tuple[str, Optional[str]]] = []
    for line in data.split(b"\n"):
        if not line or line.startswith(b'{"end":true') or line.startswith(b'{"incomplete":true'):
            continue
        if len(calls) >= MAX_LOG_RECORDS or len(line) > MAX_LOG_LINE:
            return {"state": "incomplete", "records": state["records"], "dropped": state["dropped"], "why": "too many or too long records"}, []
        try:
            record = loads_bounded(line.decode("utf-8", "replace"), 8)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict):
            continue
        method = record.get("method")
        if not isinstance(method, str) or re.fullmatch(r"[A-Za-z]{1,64}", method) is None:
            continue
        calls.append((method, _chat_of(record.get("query", ""), record.get("body", ""))))
    return state, calls


def judge_webhook(run_dir: Path, doc: Dict[str, Any]) -> Dict[str, Any]:
    """The verdict of a webhook case from its sent ledger and a COMPLETE record log. An incomplete log leaves `pending_log` (the case is not clean); a control with no side effect is `incomplete`; a side effect for a
    shape other than the right header is the `webhook-no-secret` finding."""
    state, calls = read_effects(run_dir)
    doc["log"] = {k: v for k, v in state.items() if k in ("state", "records", "dropped", "why")}
    if state["state"] != "complete":
        doc["status"], doc["complete"] = "pending_log", False
        doc["why"] = "recorded.jsonl is %s%s: take the relay down (tg_relay.py down) so that it closes the log, then run tg_http.py judge; an incomplete log is never read as clean" % (
            state["state"], " (%s)" % state["why"] if state.get("why") else "")
        doc["findings"] = []
        return doc
    wanted = set(doc.get("effect_methods") or [])
    effects: Dict[str, List[str]] = {}
    for method, chat in calls:
        if chat is None or method in IGNORED_METHODS or (wanted and method not in wanted):
            continue
        effects.setdefault(chat, []).append(method)
    doc["findings"] = []
    for row in doc["sent"]:
        row["effects"] = sorted(set(effects.get(str(row["chat_id"]), [])))
        row["effect_count"] = len(effects.get(str(row["chat_id"]), []))
    by_shape = {row["shape"]: row for row in doc["sent"]}
    control = by_shape.get("right-header")
    if control is None or control.get("status") is None:
        doc["status"], doc["complete"], doc["why"] = "incomplete", False, "the control request (the right header) got no answer: nothing can be concluded"
        return doc
    if control["effect_count"] == 0:
        doc["status"], doc["complete"] = "incomplete", False
        doc["why"] = ("the control request (the right header) produced no recorded Bot API call: the bot may not use the relay as its Bot API root, may answer nothing to this update, or the secret is wrong; "
                      "no finding and not clean")
        return doc
    leaked = [row["shape"] for row in doc["sent"] if row["shape"] != "right-header" and row["effect_count"] > 0]
    if leaked:
        doc["findings"].append({"oracle": ORACLES["webhook-secret"], "confidence": "high", "title": "the webhook acts on updates sent without the right secret header (%s)" % ", ".join(leaked),
                                "route": "POST " + str(doc.get("route", "webhook")), "expected": "a request with no or a wrong %s header is rejected before any handler runs" % SECRET_HEADER,
                                "actual": "the bot made recorded Bot API calls for: %s (the control did too)" % ", ".join(leaked), "signature": "%s %s" % (ORACLES["webhook-secret"], ",".join(leaked)),
                                "variants": leaked, "control": "right-header", "evidence": {"effects": {s: by_shape[s]["effects"] for s in leaked + ["right-header"]}}})
    doc["status"], doc["complete"], doc["why"] = ("findings" if doc["findings"] else "clean"), True, ""
    return doc


# ---------------------------------------------------------------- storing the result

def store(run_dir: Path, doc: Dict[str, Any], root: Path) -> Tuple[int, Path]:
    n, folder = cmdkit.out_dir(run_dir / SURFACE / HTTP_FOLDER, True)
    doc["n"] = n
    path = folder / "result.json"
    write_json_atomic(path, importkit.mask_parsed(doc, root))
    return n, path


def _last_result(run_dir: Path) -> int:
    """The number of the newest result folder (0 when there is none), by the one numbering of `cmdkit.out_dir`: no folder is walked here."""
    return cmdkit.out_dir(run_dir / SURFACE / HTTP_FOLDER, False)[0] - 1


# ---------------------------------------------------------------- exec: what the guard starts

def _scope_url(scope: Any, url: str) -> None:
    try:
        found = match_targets(scope, url)
    except TargetError as exc:
        raise Stop(4, "the URL is not a target of the confirmed scope: %s" % plain_text(str(exc), 100))
    if not any(t.kind == "url" for t in found):
        raise Stop(4, "the URL is not a `url` target of the confirmed scope")


def _base_url(value: str) -> str:
    try:
        scheme, host, port, path = cmdkit.split_url(value, "--url")
    except ValueError as exc:
        raise Stop(2, str(exc))
    return cmdkit.show_url(scheme, host, port, path)


def _spec_path(root: Path, run_dir: Path, value: Optional[str]) -> Path:
    """The spec file: `runs/<run>/telegram/http-cases.json`, or `--spec` (relative to the project) when it is a file of that folder once its links are followed."""
    base = run_dir / SURFACE
    path = base / SPEC_NAME if not value else (Path(value) if os.path.isabs(value) else root / value)
    try:
        Path(os.path.realpath(path)).relative_to(Path(os.path.realpath(base)))
    except ValueError:
        raise Stop(2, "--spec is a plain file of runs/<run>/telegram/ (default %s)" % SPEC_NAME)
    return Path(os.path.abspath(path))


CASE_FUNCTIONS = {"initdata-forgery": case_forgery, "initdata-replay": case_replay, "user-substitution": case_substitution, "webhook-secret": case_webhook}


def _need_for(case: str, spec: Mapping[str, Any]) -> None:
    if case == "webhook-secret":
        if spec["webhook"] is None:
            raise Stop(2, "the spec has no `webhook` block (the route of the webhook)")
    elif spec["request"] is None:
        raise Stop(2, "the spec has no `request` block (where the app takes initData)")


def _load(args: argparse.Namespace, root: Path, scope: Any = None) -> Tuple[Path, Dict[str, Any]]:
    run_dir = cmdkit.need_run(root, args.run)
    path = _spec_path(root, run_dir, args.spec)
    try:
        spec = read_spec(path, run_dir, scope_variable_names(scope))
    except SpecError as exc:
        raise Stop(2, "the spec is refused: %s" % plain_text(str(exc), 600))
    _need_for(args.case, spec)
    return path, spec


def case_seconds(case: str, delay: float, settle: float, per_request: float) -> float:
    """What a case takes at the scope's pace when each request takes `per_request` seconds: the waits between its requests, the requests, and the webhook's settle time after each probe."""
    n = PLANNED_REQUESTS[case]
    return (n - 1) * delay + n * per_request + (n * settle if case == "webhook-secret" else 0.0)


def timeout_bounds(case: str, delay: float, settle: float = 0.0) -> Tuple[float, float]:
    """`(least, worst)` timeout for `run`, the guard's own slack and a headroom above it included. `least` plans every request at `MIN_REQUEST_SECONDS`: an explicit `--timeout` below it cannot finish
    the case even when every answer is instant, and is refused. `worst` plans every request at its whole `REQUEST_DEADLINE`: the default timeout is that (up to `MAX_TIMEOUT`), so a slow but valid run
    is never cut by the guard."""
    extra = float(GUARD_SLACK) + GUARD_HEADROOM
    return case_seconds(case, delay, settle, MIN_REQUEST_SECONDS) + extra, case_seconds(case, delay, settle, REQUEST_DEADLINE) + extra


HUMAN_ADDS_CLASS = "only the human adds a class to scope.yml (never add it yourself, and no example or template carries `%s`)" % CLASS


def refusal_text(err: str, code: int) -> str:
    """Why the guard did not run the child, for a person: `the guard refused it (REASON)` from the JSON line the guard wrote to stderr (its last line that has a `reason`), the scope target the refusal names and, for
    `class-not-allowed`, the class the target lacks and who adds it (`HUMAN_ADDS_CLASS`: layer 2 needs `active-scan` on the bot target and on the URL target, and only the human puts it in scope.yml); `argv-out-of-scope` names the refusal of the URL target; `class-too-low` names
    the class the command needs. Without a reading line: `the guard refused it` when the code is 125, `it did not run (exit N)` otherwise. Never the text of the line, only the fixed words and the plain reason."""
    if code != 125:
        return "it timed out" if code == 124 else "it did not run (exit %s)" % code
    for line in reversed((err or "").strip().splitlines()):
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if not (isinstance(doc, dict) and isinstance(doc.get("reason"), str)):
            continue
        reason = plain_text(doc["reason"], 60)
        target = doc.get("target_id")
        text = "the guard refused it (%s)" % reason
        if reason == "class-not-allowed":
            text += ": the scope target%s does not allow the class `%s`; %s" % (" `%s`" % plain_text(target, 60) if isinstance(target, str) else "", CLASS, HUMAN_ADDS_CLASS)
        elif reason == "argv-out-of-scope" and isinstance(doc.get("argument_reason"), str):                      # a word of the command (the URL) is a target of its own: `argument_reason` is that target's refusal
            inner = plain_text(doc["argument_reason"], 60)
            text += ": the URL of the command is refused (%s)" % inner
            if inner == "class-not-allowed":
                text += ": the URL target of the scope does not allow the class `%s`; %s" % (CLASS, HUMAN_ADDS_CLASS)
        elif reason == "class-too-low" and isinstance(doc.get("required_class"), str):
            text += ": the command needs the class `%s`" % plain_text(doc["required_class"], 30)
        elif isinstance(target, str):
            text += " on the scope target `%s`" % plain_text(target, 60)
        return text
    return "the guard refused it"


def _judge_targets(root: Path, run_id: str, flow: Optional[str], bot: str, url: str) -> None:
    """Stop 4 unless the guard's own judge (`qa_guard.Judge`, read-only: the scope file, the run's scope confirmation, the ownership proofs and the approvals folder) allows `active-scan` on the bot target
    AND on the URL: `exec` sends active traffic and is no guard command by itself, so it asks the same question the guard asks before it starts it. A scope that lacks the class, one the human has not confirmed for
    this run, a production target with no granted approval for the flow and a target whose ownership is not proved are all refusals, with nothing sent."""
    import qa_guard
    judge = qa_guard.Judge(root, qa_guard.load_state(root), run_id, flow)
    for target, what in (("bot:" + bot, "the bot target"), (url, "the URL target")):
        verdict = judge.decide(target, CLASS)
        if verdict.verdict != "allow":
            raise Stop(4, "the guard's judge does not allow `%s` on %s (%s): `exec` sends active traffic and refuses to run without that%s"
                       % (CLASS, what, plain_text(verdict.reason, 60), "; " + HUMAN_ADDS_CLASS if verdict.reason == "class-not-allowed" else ""))


def cmd_exec(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    scope = cmdkit.need_scope(root)
    bot = tg_cmd.pick_bot(scope, args.target)
    base = _base_url(args.url)
    _scope_url(scope, base)
    _judge_targets(root, args.run, cmdkit.flow_arg(args.flow), bot, base)
    _path_, spec = _load(args, root, scope)
    token = environ.get(spec["token_env"]) or None
    secret = environ.get(spec["webhook"]["secret_env"]) if spec["webhook"] and spec["webhook"]["secret_env"] else None
    if args.case != "webhook-secret" and not token:
        raise Stop(4, "%s is not set: the bot token that signs initData is read from the environment, by that name" % spec["token_env"])
    ctx = Ctx(root, args.run, run_dir, base, "bot:" + bot, spec, token, secret or None, pace_for(scope, base).delay_ms / 1000.0, scope)
    began = time.monotonic()
    doc = CASE_FUNCTIONS[args.case](ctx)
    doc["seconds"] = round(time.monotonic() - began, 1)
    n, path = store(run_dir, doc, root)
    sys.stdout.write(json.dumps({"tool": SCANNER, "case": args.case, "status": doc["status"], "complete": doc["complete"], "findings": len(doc["findings"]), "n": n, "out": str(path)}) + "\n")
    return 0


# ---------------------------------------------------------------- run: the guard command and its result

def _runner() -> Any:
    return RUNNER if RUNNER is not None else provision.RUNNER


def child_command(root: Path, args: argparse.Namespace, url: str, bot: str, spec_path: Path) -> List[str]:
    """What the guard runs: this script's `exec`, with the bot target, the URL (a target of its own for the guard) and the spec's path relative to the project. No token, no secret, no initData."""
    try:
        spec_arg = os.path.relpath(spec_path, root)
    except ValueError:
        spec_arg = str(spec_path)
    return [sys.executable, "-B", str(Path(__file__).resolve()), "--root", str(root), "exec", "--run", args.run, "--case", args.case, "--target", "bot:" + bot, "--url", url, "--spec", spec_arg] + (["--flow", args.flow] if getattr(args, "flow", None) else [])


def cmd_run(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    if args.timeout is not None and not 30 <= args.timeout <= MAX_TIMEOUT:
        raise Stop(2, "--timeout is 30 to %d seconds" % MAX_TIMEOUT)
    run_dir = cmdkit.need_run(root, args.run)
    scope = cmdkit.need_scope(root)
    bot = tg_cmd.pick_bot(scope, args.target)
    base = _base_url(args.url)
    _scope_url(scope, base)
    spec_path, spec = _load(args, root, scope)
    delay = pace_for(scope, base).delay_ms / 1000.0
    least, worst = timeout_bounds(args.case, delay, spec["webhook"]["settle"] if spec["webhook"] else 0.0)
    timeout = args.timeout if args.timeout is not None else min(MAX_TIMEOUT, max(DEFAULT_TIMEOUT, worst))
    if least > timeout or least > MAX_TIMEOUT:                     # the scope's pace is kept whole: a case that cannot finish at it inside the limit is refused, never sped up
        raise Stop(4, "at the scope's pace (one request every %.1f seconds) this case needs at least %d seconds (the guard's own slack included), and the limit is %d: raise --timeout (at most %d) "
                   "or the rate of the URL target in the scope" % (delay, least, timeout, MAX_TIMEOUT))
    if args.case != "webhook-secret" and not environ.get(spec["token_env"]):
        raise Stop(4, "%s is not set: the bot token that signs initData is read from the environment, by that name" % spec["token_env"])
    flow = cmdkit.flow_arg(args.flow)
    command = guarded(root, "bot:" + bot, CLASS, args.run, SURFACE, timeout, child_command(root, args, base, bot, spec_path), flow)
    if args.dry_run:
        sys.stdout.write(json.dumps(command) + "\n")
        return 0
    before = _last_result(run_dir)
    began = time.monotonic()
    code, out, err = _runner()(command, env=scanrun.guard_env(environ), cwd=str(root), timeout=timeout)
    seconds = round(time.monotonic() - began, 1)
    fresh = _last_result(run_dir) > before
    if code != 0 or not fresh:
        reason = refusal_text(err, code)
        doc = {"schema": SCHEMA, "target": "bot:" + bot, "url": base, "case": args.case, "n": 0, "status": "refused" if code in (125, 3, 4) else "incomplete", "complete": False,
               "why": "%s: no finding and not clean (%s)" % (reason, plain_text(termtext.visible(err or "").strip()[-200:], 200)), "control": None, "baseline": None, "variants": [], "findings": [], "notes": []}
        store(run_dir, doc, root)
        cmdkit.ledger_note(root, args.run, {"scanner": SCANNER, "status": "failed", "exit": code if code in GUARD_CODES else 4, "results": 0, "seconds": seconds, "error": plain_text(reason, 120)}, surface=SURFACE)
        warn("%s did not run: %s" % (args.case, plain_text(reason, 400)))
        return code if code in (3, 4, 124, 125, 126, 127) else 4
    result = importkit.read_json(run_dir / SURFACE / HTTP_FOLDER / str(_last_result(run_dir)) / "result.json", base=run_dir)
    complete = isinstance(result, dict) and result.get("complete") is True
    findings = len(result.get("findings", [])) if isinstance(result, dict) else 0
    pending = isinstance(result, dict) and result.get("status") == "pending_log"
    cmdkit.ledger_note(root, args.run, {"scanner": SCANNER, "status": "ran" if complete or pending else "failed", "exit": 0 if complete or pending else 4, "results": findings, "seconds": seconds,
                                         **({} if complete or pending else {"error": plain_text(str(result.get("why", "incomplete")) if isinstance(result, dict) else "unreadable", 120)})}, surface=SURFACE)
    sys.stdout.write(out if out.endswith("\n") else out + "\n")
    if pending:
        warn("the webhook case sent its probes; take the relay down (tg_relay.py down) and run tg_http.py judge")
    elif not complete:
        warn("the case is incomplete: %s" % plain_text(str(result.get("why", "")) if isinstance(result, dict) else "", 200))
    return 0


# ---------------------------------------------------------------- judge: the webhook case, once the relay's log is closed

def cmd_judge(args: argparse.Namespace, root: Path, environ: Mapping[str, str]) -> int:
    run_dir = cmdkit.need_run(root, args.run)
    numbers = range(1, _last_result(run_dir) + 1)
    chosen: Optional[int] = args.n
    docs: Dict[int, Dict[str, Any]] = {}
    for n in numbers:
        try:
            doc = importkit.read_json(run_dir / SURFACE / HTTP_FOLDER / str(n) / "result.json", base=run_dir)
        except importkit.Skip:
            continue
        if isinstance(doc, dict) and doc.get("schema") == SCHEMA and doc.get("case") == "webhook-secret" and isinstance(doc.get("sent"), list) and doc.get("status") in ("pending_log", "incomplete", "clean", "findings"):
            docs[n] = doc
    if chosen is None:
        pending = [n for n, d in docs.items() if d["status"] == "pending_log"]
        chosen = (pending or sorted(docs) or [None])[-1]
    if chosen is None or chosen not in docs:
        raise Stop(2, "no webhook result to judge: run tg_http.py run --case webhook-secret first")
    doc = judge_webhook(run_dir, docs[chosen])
    path = run_dir / SURFACE / HTTP_FOLDER / str(chosen) / "result.json"
    write_json_atomic(path, importkit.mask_parsed(doc, root))
    sys.stdout.write(json.dumps({"tool": SCANNER, "case": "webhook-secret", "status": doc["status"], "complete": doc["complete"], "findings": len(doc["findings"]), "n": chosen, "out": str(path)}) + "\n")
    return 0 if doc["status"] != "pending_log" else 4


# ---------------------------------------------------------------- the command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tg_http.py", allow_abbrev=False, description="Send initData and webhook cases to a Telegram bot's backend over HTTP, through the guard.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("run", help="run one case against the bot's backend (class active-scan)", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", metavar="bot:@NAME", help="the bot target of the confirmed scope (default: the only one)")
    p.add_argument("--url", required=True, metavar="URL", help="the app's base URL: a `url` target of the confirmed scope")
    p.add_argument("--case", required=True, choices=CASES)
    p.add_argument("--spec", metavar="FILE", help="the cases file, a file of runs/<run>/telegram/ (default %s)" % SPEC_NAME)
    p.add_argument("--timeout", type=float, metavar="S", help="seconds the whole case may take (default: what the scope's pace needs at the worst, at least %d; 30 to %d)" % (DEFAULT_TIMEOUT, MAX_TIMEOUT))
    p.add_argument("--flow", help="the flow whose approval a production action needs")
    p.add_argument("--dry-run", action="store_true", help="print the guard command (one JSON list) and send nothing")
    p.set_defaults(func=cmd_run)
    p = sub.add_parser("judge", help="read the relay's closed record log and judge the webhook case that is waiting for it", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--n", type=int, metavar="N", help="the numbered result to judge (default: the newest one that waits for the log)")
    p.set_defaults(func=cmd_judge)
    p = sub.add_parser("exec", help="what `run` starts under the guard; do not start it by hand", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--target", required=True, metavar="bot:@NAME")
    p.add_argument("--url", required=True)
    p.add_argument("--case", required=True, choices=CASES)
    p.add_argument("--spec", metavar="FILE")
    p.add_argument("--flow", help="the flow whose approval a production target needs")
    p.set_defaults(func=cmd_exec)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    return cmdkit.run_main(build_parser, argv, {SpecError: 2})


if __name__ == "__main__":
    sys.exit(main())
