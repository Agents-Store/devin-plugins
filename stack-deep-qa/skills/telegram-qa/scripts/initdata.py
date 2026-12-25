"""Telegram Mini App initData: sign it, verify it, forge it and age it. Pure functions, standard library only; no network, no process, no file.

The algorithm is Telegram's own (https://core.telegram.org/bots/webapps, "Validating data received via the Mini App"):

- the secret key is `HMAC_SHA256(key="WebAppData", message=<bot token>)`: the constant string is the KEY, the token the message;
- the data-check-string is every received field except `hash`, sorted alphabetically, as `key=<value>` lines joined by one line feed (`signature`, when present, is part of it);
- the hash is `hex(HMAC_SHA256(key=secret key, message=data-check-string))`;
- the string a client sends is the fields (`user` as compact JSON) as one `application/x-www-form-urlencoded` query string, `auth_date` and `hash` among them.

`sign(fields, bot_token, auth_date)` builds such a string, `verify(...)` reads one (the hash in constant time; the `auth_date` freshness only when a `max_age` is asked for, which is exactly the choice
an app makes: aiogram's helper and `@tma.js/init-data-node` with `expiresIn: 0` ask for none). `forge_variants(valid, token)` and `stale_variants(token, now)` are what the HTTP cases of `tg_http.py` send:
the variants a correct server rejects, and the one reordering a correct server must accept. Every string is built here at run time from a signed valid one: no payload is stored anywhere.

A signed initData is a working credential for as long as the app accepts its `auth_date` (24 hours is Telegram's advice): treat every string this module returns as a secret. `masked(init_data)` is the
form that evidence keeps (`hash` and `signature` hidden). The bot token is never logged, put in an error message or returned by anything here.

Known answers: Telegram's page gives the algorithm and the shape of the data-check-string but no numeric example, so the committed vector (`tests/fixtures/telegram/initdata-vector.json`) is the output of the
pinned `@tma.js/init-data-node` 2.0.8 for a fixed input and a fake token (see the test and the task report).
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import base64
import hashlib
import hmac
import json
import re
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode

WEBAPP_KEY = b"WebAppData"                  # the constant that keys the secret key's HMAC
WINDOW_SECONDS = 24 * 3600                  # Telegram's advice for how long a string may be accepted
STALE_MARGIN = 3600                         # a string that is this much older than the window must be rejected
FAR_SECONDS = 30 * 24 * 3600
FUTURE_SLACK = 300                          # `verify` tolerates this much clock skew into the future
MAX_INIT_DATA = 16 * 1024
MAX_FIELDS = 64
MAX_TOKEN = 256
DEMO_USER = {"id": 1001, "first_name": "Alice", "last_name": "Demo", "username": "alice_demo", "language_code": "en"}

_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}", re.ASCII)


class Variant(NamedTuple):
    """One initData string a case sends: `expect` is what a correct server does with it (`reject`, or `accept` for a control that must pass)."""
    name: str
    init_data: str
    expect: str
    why: str


class Verdict(NamedTuple):
    ok: bool
    reason: str                      # plain words, never a value
    auth_date: Optional[int]
    age: Optional[int]


# ---------------------------------------------------------------- the algorithm

def _check_token(token: object) -> str:
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError("a bot token is 1 to %d printable characters with no space" % MAX_TOKEN)
    return token


def secret_key(bot_token: str) -> bytes:
    """`HMAC_SHA256(key="WebAppData", message=token)`."""
    return hmac.new(WEBAPP_KEY, _check_token(bot_token).encode("utf-8"), hashlib.sha256).digest()


def data_check_string(pairs: Sequence[Tuple[str, str]]) -> str:
    """The data-check-string of `pairs`: every field except `hash`, sorted by key (then value, for a repeated key), `key=<value>` lines joined by one line feed."""
    return "\n".join("%s=%s" % (k, v) for k, v in sorted(((k, v) for k, v in pairs if k != "hash")))


def hash_of(pairs: Sequence[Tuple[str, str]], bot_token: str) -> str:
    """`hex(HMAC_SHA256(secret key, data-check-string))` of `pairs` (a `hash` among them is ignored)."""
    return hmac.new(secret_key(bot_token), data_check_string(pairs).encode("utf-8"), hashlib.sha256).hexdigest()


def _text(value: Any, key: str) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    raise TypeError("field %s: a string, a number or a JSON value" % key)


def encode(pairs: Sequence[Tuple[str, str]]) -> str:
    """The query string of `pairs`, in their order."""
    return urlencode(list(pairs))


def parse(init_data: str) -> List[Tuple[str, str]]:
    """The `(key, value)` pairs of an initData string, in order, repeated keys kept. ValueError for a string that is not text, is larger than `MAX_INIT_DATA` or holds more than `MAX_FIELDS` fields."""
    if not isinstance(init_data, str) or len(init_data) > MAX_INIT_DATA:
        raise ValueError("initData is a query string of at most %d characters" % MAX_INIT_DATA)
    pairs = parse_qsl(init_data, keep_blank_values=True, max_num_fields=MAX_FIELDS + 1)
    if len(pairs) > MAX_FIELDS:
        raise ValueError("initData has more than %d fields" % MAX_FIELDS)
    return pairs


def sign(fields: Mapping[str, Any], bot_token: str, auth_date: int) -> str:
    """The initData string for `fields` signed with `bot_token`: the fields in their order, then `auth_date`, then `hash`. A value that is a dict or a list (`user`) becomes compact JSON. `hash` and
    `auth_date` are not fields: the first is computed, the second is the argument. ValueError for a bad key or token or an `auth_date` that is not a whole number of seconds, TypeError for a value of another type."""
    if isinstance(auth_date, bool) or not isinstance(auth_date, int) or auth_date < 0:
        raise ValueError("auth_date is a Unix time in whole seconds")
    pairs: List[Tuple[str, str]] = []
    for key, value in fields.items():
        if not isinstance(key, str) or _KEY_RE.fullmatch(key) is None or key in ("hash", "auth_date"):
            raise ValueError("a field name is letters, digits and '_' (not hash or auth_date, which are computed)")
        pairs.append((key, _text(value, key)))
    pairs.append(("auth_date", str(auth_date)))
    pairs.append(("hash", hash_of(pairs, bot_token)))
    return encode(pairs)


def verify(init_data: str, bot_token: str, *, now: Optional[int] = None, max_age: Optional[int] = None) -> Verdict:
    """Whether `init_data` is what `bot_token`'s bot would have been sent. The hash is compared in constant time. A repeated key is invalid (the same query read two ways is the attack). With `max_age` (seconds) and `now`
    the `auth_date` must be a number, not more than `FUTURE_SLACK` seconds ahead of `now` and at most `max_age` old; without them it is not looked at, as in an app that never checks it."""
    try:
        pairs = parse(init_data)
    except ValueError as exc:
        return Verdict(False, str(exc), None, None)
    keys = [k for k, _v in pairs]
    if len(set(keys)) != len(keys):
        return Verdict(False, "a field is repeated", None, None)
    received = dict(pairs)
    given = received.get("hash")
    if given is None:
        return Verdict(False, "no hash", None, None)
    stamp = received.get("auth_date")
    auth: Optional[int] = int(stamp) if isinstance(stamp, str) and re.fullmatch(r"[0-9]{1,12}", stamp) else None
    age = None if auth is None or now is None else now - auth
    if not hmac.compare_digest(hash_of(pairs, bot_token).encode("ascii"), given.encode("utf-8", "replace")):
        return Verdict(False, "the hash does not match", auth, age)
    if max_age is not None:
        if auth is None or now is None:
            return Verdict(False, "auth_date is missing or not a number", auth, age)
        if age is not None and age < -FUTURE_SLACK:
            return Verdict(False, "auth_date is in the future", auth, age)
        if age is not None and age > max_age:
            return Verdict(False, "auth_date is older than the window", auth, age)
    return Verdict(True, "ok", auth, age)


def masked(init_data: str) -> str:
    """The form evidence keeps: the fields as sent, with the value of `hash` and `signature` hidden (a signed string is a credential until its `auth_date` is stale). Text that is not a query string is
    returned as `***`."""
    try:
        pairs = parse(init_data)
    except ValueError:
        return "***"
    return encode([(k, "***" if k in ("hash", "signature") else v) for k, v in pairs])


# ---------------------------------------------------------------- forged variants

def _edited_user(value: Optional[str]) -> str:
    """A `user` JSON that names another account: the id plus one, or a new object when there is none to edit."""
    try:
        user = json.loads(value) if value is not None else None
    except ValueError:
        user = None
    if isinstance(user, dict) and isinstance(user.get("id"), int) and not isinstance(user.get("id"), bool):
        user = dict(user, id=user["id"] + 1)
    else:
        user = {"id": 1002, "first_name": "Mallory"}
    return json.dumps(user, separators=(",", ":"), ensure_ascii=False)


def _other_token(token: str) -> str:
    """A different token, derived (no stored value): what an attacker who guessed wrongly would sign with."""
    return "9" + hashlib.sha256(("other|" + token).encode("utf-8")).hexdigest()[:20]


def _swapped_signature(valid: str) -> str:
    """A base64url value of the length of an Ed25519 signature (64 bytes) that is not the string's own."""
    return base64.urlsafe_b64encode(hashlib.sha512(("swapped|" + valid).encode("utf-8")).digest()).rstrip(b"=").decode("ascii")


def forge_variants(valid: str, token: str) -> List[Variant]:
    """The variants of a valid initData that a correct server rejects, and the one it must accept. `valid` is a string `sign` made; `token` is the token that signed it.

    Rejected: `user-edited-old-hash` (the `user` names another id, the old hash stays); `hash-dropped`; `other-token` (re-signed with a token that is not the bot's); `signature-swapped` (`signature` replaced, or added,
    with the old hash kept); `duplicate-keys-first` and `duplicate-keys-last` (the string holds two `user` fields, the edited one first or last, so a validator that reads one and an app that reads the other
    disagree). Accepted: `reordered` (the same fields in another order: Telegram sends them in no promised order, and a server must sort them).

    The strings are built here from `valid` and `token`, at run time; ValueError when `valid` is not an initData string with a hash."""
    _check_token(token)
    pairs = parse(valid)
    if not any(k == "hash" for k, _v in pairs):
        raise ValueError("the initData to forge from carries a hash")
    body = [(k, v) for k, v in pairs if k != "hash"]
    given = next(v for k, v in pairs if k == "hash")
    user = next((v for k, v in body if k == "user"), None)
    edited = _edited_user(user)
    out: List[Variant] = []
    swapped_user = [(k, edited if k == "user" else v) for k, v in body] if user is not None else body + [("user", edited)]
    out.append(Variant("user-edited-old-hash", encode(swapped_user + [("hash", given)]), "reject",
                       "the user field names another account and the hash is the old one"))
    out.append(Variant("hash-dropped", encode(body), "reject", "no hash at all"))
    other = _other_token(token)
    out.append(Variant("other-token", encode(body + [("hash", hash_of(body, other))]), "reject", "signed with a token that is not the bot's"))
    signature = _swapped_signature(valid)
    replaced = [(k, signature if k == "signature" else v) for k, v in body] if any(k == "signature" for k, _v in body) else body + [("signature", signature)]
    out.append(Variant("signature-swapped", encode(replaced + [("hash", given)]), "reject", "the signature field is not the string's own and the old hash stays"))
    out.append(Variant("duplicate-keys-first", encode([("user", edited)] + body + [("hash", given)]), "reject",
                       "two user fields, the edited one first: a validator and an app may read different ones"))
    out.append(Variant("duplicate-keys-last", encode(body + [("user", edited), ("hash", given)]), "reject",
                       "two user fields, the edited one last: a validator and an app may read different ones"))
    out.append(Variant("reordered", encode([("hash", given)] + list(reversed(body))), "accept",
                       "the same fields in another order: Telegram promises no order, so a correct server sorts them"))
    return out


def stale_variants(token: str, now: int, fields: Optional[Mapping[str, Any]] = None) -> List[Variant]:
    """Validly signed strings whose `auth_date` is too old: `stale-24h-plus-margin` (`WINDOW_SECONDS` + `STALE_MARGIN` seconds) and `stale-30d`. A server that checks the age rejects both; one that accepts the
    second checks nothing, and one that accepts only the first has a window longer than 24 hours. `fields` are the signed fields (default: the demo user)."""
    if isinstance(now, bool) or not isinstance(now, int) or now < FAR_SECONDS:
        raise ValueError("now is a Unix time in whole seconds")
    base: Dict[str, Any] = dict(fields) if fields is not None else {"user": DEMO_USER}
    return [Variant("stale-24h-plus-margin", sign(base, token, now - WINDOW_SECONDS - STALE_MARGIN), "reject",
                    "auth_date is %d seconds old: more than the 24 hours Telegram advises" % (WINDOW_SECONDS + STALE_MARGIN)),
            Variant("stale-30d", sign(base, token, now - FAR_SECONDS), "reject", "auth_date is 30 days old")]
