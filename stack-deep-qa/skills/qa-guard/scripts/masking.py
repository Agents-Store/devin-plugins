"""Masking of credentials in text: one place for the guard and for the deep-qa scripts.

`redact_text` hides URL userinfo, `Bearer`/`Basic` credentials and secret-named query values. `mask_text`
goes further: it also hides the value after a secret flag and the value after a secret-sounding name in
`NAME=value`, `NAME: value` and `"name": "value"` (a quoted value, a token, an object or array, a whole
header line); `true`, `false` and `null` are kept. `mask_text` is a fixed point. The guard writes wrapped
command lines through these (`qa_guard.redact_argv`), `findings.py` masks finding text through them, and
this module imports nothing from the plugin, so the guard never depends on deep-qa.

Every pattern is linear on hostile text of up to a megabyte: it starts only where a run of its characters
starts and a failed scan consumes what it scanned.

Secrets are also masked by value: `secret_values` collects the values behind the `${VAR}` references of a scope's
roles and of its targets' ownership tokens (and their URL-encoded, base64 and JSON-escaped forms), and `mask_values`
hides every occurrence of them in a text. The guard owns the values, so the guard's own ledger fields and the
deep-qa scripts share one definition of what a secret value is.
"""
from __future__ import annotations

import base64
import bisect
import json
import re
import unicodedata
import urllib.parse
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

State = List[int]           # the masker's line state, kept by a caller between calls: bracket entries (`True`, `False`) and the integer levels below (a carried quote 2 or 3, `_CONTINUED`, `_HIDE_REST`, `_SCHEME`, `_PEM`)

SECRET_FLAGS_SHORT = frozenset(("-H", "-u", "-b"))
SECRET_FLAGS_LONG = frozenset(("--header", "--user", "--password", "--pass", "--token", "--api-key",
                               "--secret", "--cookie"))
_SENSITIVE = r"(?:token|secret|passw|key|auth|cookie|session)"
_NAME_RE = re.compile(_SENSITIVE, re.IGNORECASE)
SENSITIVE_NAME_RE = _NAME_RE                  # the public name of the table of sensitive stems, for callers outside this module
_SCHEME_AUTH_RE = re.compile(r"\b(Bearer|Basic)(\s+)((?:\\\r?\n|[^\s\"',;])+)", re.IGNORECASE)    # a backslash-newline continues the credential
# A reference to a value that lives elsewhere: `${NAME}` (environment) or `{{name}}` (template). Only
# `mask_text_keep_refs` leaves one visible, and only when it is the whole value.
_REF = r"(?:\$\{[A-Za-z_][A-Za-z0-9_]*\}|\{\{[A-Za-z_][A-Za-z0-9_.-]*\}\})"
_REF_RE = re.compile(_REF)
_REF_USERINFO_RE = re.compile(r"%s(?::%s)?" % (_REF, _REF))
_REF_VALUE_RE = re.compile(r"(?:(?:bearer|basic|token|digest|jwt)[ \t]+)?%s" % _REF, re.IGNORECASE)
# `redact_text` also runs on agent-written text of up to a megabyte, so every pattern below starts only
# where a run of its characters starts and scans each run once (linear time on hostile input).
# One backslash escape: `\\ ` is a space inside the word, `\\"` a quote, and a backslash before a line break (`\\` then LF or CR LF) continues the word.
_ESC = r"\\(?:\r?\n|[^\n])"
# User-info is read up to the first unescaped `@`: a backslash escapes the next character (an escaped space or `@`, a backslash-newline), which is how a
# shell reads it, so a password with an escaped space does not end the user-info early and leave its tail visible. When no unescaped `@` follows
# (`user:pass\@host`, the password ends in a backslash), the first `@` ends it, as before.
_USERINFO_RE = re.compile(r"(?<![a-z0-9+.-])([a-z0-9+.-]+://)(?:(?:%s|[^/?#\s@\\])*@|[^/?#\s@]*@)" % _ESC, re.IGNORECASE)
_QUERY_NAME_RE = re.compile(r"(?<![^=&#\s])(?=[^=&#\s]*?%s)([^=&#\s]*)=" % _SENSITIVE, re.IGNORECASE)
_QUERY_VALUE_RE = re.compile(r"[^&#\s]*")


_ESCAPED_CATEGORIES = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))
MAX_PLAIN_CHARS = 200


def plain_text(value: object, limit: int = MAX_PLAIN_CHARS) -> str:
    """`value` as one line a human can trust: no character that moves the cursor, breaks the line or reorders text.

    Every character of the Unicode categories Cc, Cf, Cs, Zl and Zp (controls, newlines, bidi and zero-width
    marks, surrogates, line and paragraph separators) is printed as a visible escape (`\\x1b`, `\\u202e`).
    A value longer than `limit` characters is cut and ends with `...[cut]`. For text that comes from a file the
    human did not write, such as a cloned `scope.yml`."""
    text = value if isinstance(value, str) else str(value)
    cut = len(text) > limit
    out = []
    for char in text[:limit]:
        if unicodedata.category(char) in _ESCAPED_CATEGORIES:
            code = ord(char)
            out.append("\\x%02x" % code if code < 0x100 else "\\u%04x" % code if code < 0x10000 else "\\U%08x" % code)
        else:
            out.append(char)
    return "".join(out) + ("...[cut]" if cut else "")


def _redact_query(text: str, refs: bool = False) -> str:
    """Hide the value of every `?name=value`, `&name=value` or `;name=value` whose name holds a sensitive stem."""
    out: List[str] = []
    pos = 0
    for m in _QUERY_NAME_RE.finditer(text):
        if m.start() < pos:
            continue
        run = m.group(1)
        if m.start() > 0 and text[m.start() - 1] == "&":
            tail = run
        else:
            cuts = [i for i in (run.find("?"), run.find(";")) if i >= 0]
            if not cuts:
                continue
            tail = run[min(cuts) + 1:]
        if _NAME_RE.search(tail) is None:
            continue
        value_end = _QUERY_VALUE_RE.match(text, m.end()).end()
        out.append(text[pos:m.end()])
        out.append(text[m.end():value_end] if refs and _is_ref_value(text[m.end():value_end]) else "***")
        pos = value_end
    out.append(text[pos:])
    return "".join(out)


def _is_ref_value(value: str) -> bool:
    """Whether `value` (quotes around it are ignored) is exactly one reference, with an optional scheme word."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return _REF_VALUE_RE.fullmatch(value) is not None


# The text inside a JSON string (`_text_in_string`, `mask_json`) reads the credential after `Bearer`/`Basic` as one word in which a backslash takes the next character with it (`abc\\"` is one word), so that
# masking it never leaves a lone `"` behind. A text line is read with `_SCHEME_AUTH_RE`, as `mask_text` reads it: there an escaped quote ends the word, and the name that follows it stays readable.
_SCHEME_AUTH_STRUCTURED_RE = re.compile(r"\b(Bearer|Basic)(\s+)((?:%s|[^\s\\\"',;])+)" % _ESC, re.IGNORECASE)


def _redact(text: str, refs: bool, json_text: bool = False) -> str:
    def userinfo(m: "re.Match[str]") -> str:
        whole = m.group(0)
        if refs and _REF_USERINFO_RE.fullmatch(whole[len(m.group(1)):-1]):
            return whole
        return m.group(1) + "***@"

    def scheme(m: "re.Match[str]") -> str:
        if refs and _REF_RE.fullmatch(m.group(3)):
            return m.group(0)
        return m.group(1) + m.group(2) + "***"

    text = _USERINFO_RE.sub(userinfo, text)
    text = (_SCHEME_AUTH_STRUCTURED_RE if json_text else _SCHEME_AUTH_RE).sub(scheme, text)
    return _redact_query(text, refs)


def redact_text(text: str) -> str:
    """Hide URL userinfo, `Bearer`/`Basic` credentials and secret-named query values in one string."""
    return _redact(text, False)


# Every pattern here is linear on hostile text of up to MAX_INPUT_BYTES: it starts only where a run of its
# characters starts, and a failed scan consumes what it scanned. Pair names are found by `_STEM_RUN_RE`
# (a run of name characters that holds a sensitive stem), never by a pattern that scans before the stem.
# One shell word: quoted segments (a double-quoted one may hold `\\"`), backslash escapes and bare characters, so a value glued to other text is masked whole.
_FLAG_VALUE = r"""(?:"(?:[^"\\\n]|%s)*"|'[^'\n]*'|%s|\S)+""" % (_ESC, _ESC)
# Header flags carry `Name: value` text that the pair shapes already cover.
_LONG_FLAGS = "|".join(re.escape(f) for f in sorted(SECRET_FLAGS_LONG - {"--header"}))
# `-b` (curl's cookie flag) is a secret flag only as a whole word: `ffuf -bs 5` and `-b2` are other tools' flags. Its value is the next
# word or follows `=`; the other short flags (`-u`) also take a value glued to them (`-uJane:pw`).
_ATTACHED_FLAGS = "|".join(re.escape(f) for f in sorted(SECRET_FLAGS_SHORT - {"-H", "-b"}))
_LONG_FLAG_RE = re.compile(r"(?<![\w-])(%s)([ \t]+|=)(%s)" % (_LONG_FLAGS, _FLAG_VALUE), re.IGNORECASE)
_SHORT_FLAG_RE = re.compile(r"(?<![\w-])(%s)((?:[ \t]*)(?:=[ \t]*)?)(%s)" % (_ATTACHED_FLAGS, _FLAG_VALUE))
# curl also takes the cookie glued to the flag (`-bNAME=VALUE`, `-b"..."`) or grouped with other flags (`-sbNAME=VALUE`): `cookie_flag` reads
# those, one word at a time, and only a value that looks like a cookie counts, so another tool's `-bs 5` and `-b2` stay as they are.
_WORD_FLAG_RE = re.compile(r"(?<![\w-])(-b)((?:[ \t]+(?:=[ \t]*)?)|(?:=[ \t]*))(%s)" % _FLAG_VALUE)
_STEM_RUN_RE = re.compile(r"(?<![\w.-])(?=[\w.-]*?%s)[\w.-]+" % _SENSITIVE, re.IGNORECASE)
_AFTER_NAME_RE = re.compile(r"""(["']?)[ \t]*([:=])[ \t]*""")
_QUOTED_VALUE_RES = {'"': re.compile(r'"(?:[^"\\\n]|%s)*"' % _ESC), "'": re.compile(r"'(?:[^'\\\n]|%s)*'" % _ESC)}
# The text of a header up to the quote that wraps it: an escaped character never ends it, a line break does.
_WRAPPED_RES = {q: re.compile(r"(?:[^%s\\\r\n]|\\[^\r\n])*" % q) for q in "\"'"}
_TOKEN_RE = re.compile(r"""(?:%s|[^\s,;&"'}\]])+""" % _ESC)
# The end of a line of text, where a backslash before the line break continues the line (the value of an unquoted `Name: value` header).
_LINE_RE = re.compile(r"(?:[^\r\n\\]|\\\r?\n|\\[^\r\n]|\\(?![\s\S]))*")
MASK = "***"
KEPT_VALUES = ("true", "false", "null")


def _kept(value: str) -> bool:
    return value.strip().strip("\"'").lower() in KEPT_VALUES


def _mask_flag(m: "re.Match[str]", refs: bool = False) -> str:
    if _kept(m.group(3)) or (refs and _is_ref_value(m.group(3))):
        return m.group(0)
    return m.group(1) + m.group(2) + MASK


# What structured mode reads: a plain number (`-1`, `12000`, `1.5e3`) is not a secret, a `Bearer ***` that an earlier pass made is done, and `check_name: passed` is a check and its status.
_NUMBER_RE = re.compile(r"-?[0-9]{1,30}(?:\.[0-9]{1,30})?(?:[eE][+-]?[0-9]{1,4})?")
_SCHEME_DONE_RE = re.compile(r"(?:Bearer|Basic)[ \t]+\*\*\*", re.IGNORECASE)
_CHECK_NAME_RE = re.compile(r"[A-Za-z0-9.]+(?:[_-][A-Za-z0-9.]+)+")
STATUS_WORDS = ("pass", "passed", "fail", "failed", "skip", "skipped", "blocked", "pending", "planned", "running", "done", "ok", "error", "unknown", "new", "known", "muted",
                "confirmed", "unconfirmed")
_STATUS_RE = re.compile(r"(?:%s)(?![\w.-])" % "|".join(STATUS_WORDS), re.IGNORECASE)


def _plain_scalar(value: str) -> bool:
    """Whether `value` (a trailing comma or semicolon ignored) is a number, or `true`, `false` or `null` unquoted."""
    value = value.strip().rstrip(",;").strip()
    return bool(value) and (_NUMBER_RE.fullmatch(value) is not None or value in KEPT_VALUES)


# The stems of `_SENSITIVE` that also name what a security check is about: `object_level_authorization`, `broken-authentication`, `session_fixation`, `cookie_flags`, `auth_bypass`. They are taken out of a name before
# it is asked whether it still holds a secret stem (`token`, `secret`, `passw`, `key`): `auth_token`, `db_password`, `api_key` and `session_secret` are never a check, whatever follows the colon.
_CHECK_TOPIC_RE = re.compile(r"auth(?:orization|orisation|entication|enticate)?|cookie|session", re.IGNORECASE)


def _check_status_name(name: str) -> bool:
    """Whether `name` can be a check name whose value is a status: two or more words joined by `_` or `-`, and no secret stem left once the check topics (authorization, session, cookie, ...) are taken out."""
    return _CHECK_NAME_RE.fullmatch(name) is not None and _NAME_RE.search(_CHECK_TOPIC_RE.sub("", name)) is None


_STATUS_TAIL_RE = re.compile(r"[ \t]*\r?(?:\n|\Z)")


def _is_check_status(name: str, text: str, start: int) -> bool:
    """Whether `name` is a check name (`_check_status_name`) and the rest of its line at `start` is one bare word of `STATUS_WORDS`, and blanks at most: anything after the word (`pass Zq1z`, `ok; x`, a backslash that
    continues the line) makes the value a value, because `mask_text` hides all of it and the word is only a prefix."""
    status = _STATUS_RE.match(text, start)
    return status is not None and _check_status_name(name) and _STATUS_TAIL_RE.match(text, status.end()) is not None


def _eol(text: str, start: int) -> int:
    return _LINE_RE.match(text, start).end()           # type: ignore[union-attr]


def _bracket_scan(text: str, j: int) -> Tuple[int, int, str]:
    """`(end, depth, quote)` for the `{` or `[` at `j`: `end` is the index just past the bracket that closes it, or the end of the text when it never closes, `depth` is how many brackets are still open at the end
    of the text (0 when it closed), and `quote` is the quote character (`'` or `"`) that is still open at the end of the text, or "". One forward pass: it counts `{`/`[` against `}`/`]` and skips double- and
    single-quoted strings (a backslash escapes the next character), so a bracket inside a string closes nothing."""
    depth = 0
    i = j
    n = len(text)
    while i < n:
        c = text[i]
        if c in "\"'":
            i += 1
            while i < n and text[i] != c:
                i += 2 if text[i] == "\\" else 1
            if i >= n:
                return n, depth, c
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth == 0:
                return i + 1, 0, ""
        i += 1
    return n, depth, ""


def _bracket_end(text: str, j: int) -> int:
    """The index just past the bracket that closes the `{` or `[` at `j`, or the end of the text when it never closes."""
    return _bracket_scan(text, j)[0]


def _value_span(text: str, j: int, sep: str, quoted_name: bool, wrapper: str,
                header: bool = False, refs: bool = False, structured: bool = False) -> Optional[Tuple[int, str]]:
    """`(end, replacement)` for the value that starts at `j` after a secret name, or None when there is none.

    A quoted value keeps its quotes and loses its content; an object or array value is masked to its matching
    close bracket, across lines, or to the end of the text when it never closes; an unclosed quote and an
    unquoted `Name: value` header value are masked to the end of the line (or to the quote that wraps the
    header, as in `-H 'Cookie: ...'`); any other value is one token. `header` is true for an `Authorization`
    name (`Proxy-Authorization` too): its value is a scheme followed by parameters, so it is masked to the end
    like a `Name: value` header, whichever separator (`:` or `=`) follows the name."""
    if j >= len(text) or text[j] in "\r\n":
        return None
    ch = text[j]
    if refs and _REF_RE.match(text, j):
        # a value that starts with a reference never takes the object-or-token path: a header value runs to the
        # end of the line, any other value to the end of its word, so text glued to the reference is part of it
        if (sep == ":" or header) and not quoted_name:
            return (_WRAPPED_RES[wrapper].match(text, j).end() if wrapper else _eol(text, j)), MASK
        end = _REF_RE.match(text, j).end()
        tail = _TOKEN_RE.match(text, end)
        return (tail.end() if tail else end), MASK
    if ch in "\"'":
        closed = _QUOTED_VALUE_RES[ch].match(text, j)
        if closed is not None:
            return closed.end(), ch + MASK + ch
        return _eol(text, j), ch + MASK
    if ch in "{[":
        return _bracket_end(text, j), MASK
    if (sep == ":" or header) and not quoted_name:
        return (_WRAPPED_RES[wrapper].match(text, j).end() if wrapper else _eol(text, j)), MASK
    token = _TOKEN_RE.match(text, j)
    return (token.end(), MASK) if token else None


def _scheme_done(text: str, name: str, after: "re.Match[str]", start: int) -> bool:
    """Whether the value after `name` is a `Bearer ***` or `Basic ***` that an earlier pass made, with nothing after it: the credential is hidden already and the line is kept as it is. A header value (an `Authorization`
    name, or any name before a colon, unquoted) runs to the end of the line in `mask_text`, so what follows `Bearer ***` on the line (`= x`, `, y`, a second word, a backslash line break) is part of the value and is
    hidden with it: this returns False and the value is masked to the end of the line."""
    done = _SCHEME_DONE_RE.match(text, after.end())
    if done is None:
        return False
    if after.group(1) != "" or not (after.group(2) == ":" or name.lower().endswith("authorization")):
        return True
    wrapper = text[start - 1] if start > 0 and text[start - 1] in "\"'" else ""
    end = _WRAPPED_RES[wrapper].match(text, done.end()).end() if wrapper else _eol(text, done.end())     # type: ignore[union-attr]
    return text[done.end():end].strip(" \t") == ""


# What is not a secret name although a stem is in it. A name is split into words (on anything that is not a letter or a digit, on a change from lower to upper case and on a run of digits: `APIKey` is `API` and `Key`), and whole words are compared, never
# substrings, so `authorization`, `authentication`, `api_key`, `access_token`, `session_id`, `cookie`, `secret_key`, `passwd` and `author_token` stay secret names.
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_ORDINARY_WORDS = frozenset(("author", "authors", "authored", "keyboard", "keyboards", "keyword", "keywords", "monkey", "turkey", "donkey", "hockey", "whiskey", "tokenizer", "tokenizers", "tokenize", "tokenization"))
_DESCRIPTOR_WORDS = frozenset(("name", "type", "label", "kind", "count", "size", "length", "format", "algorithm", "status", "version"))    # the last word of a name of two words or more: the name describes a secret, it is none (`key_name`, `token_type`)
_IDENTITY_WORDS = frozenset(("dedup", "sort", "primary", "foreign", "cache", "partition", "group", "join", "order", "unique", "natural", "composite", "lookup"))     # before a last word `key`: a key of a table, not a credential
_PLURAL_COUNT_WORDS = frozenset(("keys", "tokens", "sessions", "cookies"))
_SMALL_COUNT_RE = re.compile(r"[0-9]{1,4}")


def _secret_named(name: str) -> bool:
    """Whether `name` is a secret name: a sensitive stem is left in it once the whole words of `_ORDINARY_WORDS` are taken out (`author`, `keyboard`, `monkey`, `tokenizer`), and a last word `key` that follows one of
    `_IDENTITY_WORDS` (`dedup_key`, `primary_key`). A name of two words or more that ends in one of `_DESCRIPTOR_WORDS` (`key_name`, `token_type`, `session_count`, `api_key_name`) describes a secret and is none. A name with no
    such word is a secret name exactly when `_NAME_RE` finds a stem in it, as before."""
    if _NAME_RE.search(name) is None:
        return False
    words = [(m.group(0).lower(), m.start(), m.end()) for m in _WORD_RE.finditer(name)]
    if len(words) > 1 and words[-1][0] in _DESCRIPTOR_WORDS:
        return False
    dropped = [(a, b) for word, a, b in words if word in _ORDINARY_WORDS]
    if len(words) > 1 and words[-1][0] == "key" and words[-2][0] in _IDENTITY_WORDS:
        dropped.append((words[-1][1], words[-1][2]))
    if not dropped:
        return True
    chars = list(name)
    for a, b in dropped:
        chars[a:b] = "_" * (b - a)
    return _NAME_RE.search("".join(chars)) is not None


def _small_count(name: str, value: str) -> bool:
    """Whether `value` is a plain non-negative integer of at most 4 digits and the last word of `name` is `keys`, `tokens`, `sessions` or `cookies`: a count (`MAX_ACTIVE_KEYS = 5`, `max_tokens: 4096`), not a secret."""
    last = None
    for last in _WORD_RE.finditer(name):
        pass
    return last is not None and last.group(0).lower() in _PLURAL_COUNT_WORDS and _SMALL_COUNT_RE.fullmatch(value.strip().rstrip(",;").strip()) is not None


# The place of a failure (`tests/test_password.py:77`, `auth.spec.ts:12:5`, `test_token.py::test_x`): a file name that holds a stem and is followed by a colon is read as `NAME: value` by the pair shapes below.
_LOCATION_EXT_RE = re.compile(r"\.(?:py|ts|tsx|js|jsx|mjs|cjs|rb|go|java|kt|swift|rs|php|cs|c|h|cpp|yml|yaml|json|toml|md|feature|bats|hurl)\Z", re.IGNORECASE)
_LOCATION_TAIL_RE = re.compile(r"::|:[0-9]+(?::[0-9]+)?(?!\w)")


def _is_location(text: str, run: str, after: "re.Match[str]") -> bool:
    """Whether the name `run` and what follows it (`after`, the match of `_AFTER_NAME_RE` at the end of the run) is a source location and no pair: the run ends in a file extension and the colon is followed by a line number (`:12`, `:12:5`, then a
    character that is no word character, or the end) or by a second colon (a test node id). `secret.json: abc` (a blank), `token.txt:abc` and `password.py:12abc` are pairs."""
    return (after.group(1) == "" and after.group(2) == ":" and after.start() == after.start(2)
            and _LOCATION_EXT_RE.search(run) is not None and _LOCATION_TAIL_RE.match(text, after.start()) is not None)


def _mask_pairs(text: str, refs: bool = False, structured: bool = False, opened: Optional[List[Tuple[int, str]]] = None) -> str:
    """Mask the value after every secret-named `NAME=value`, `NAME: value` and `"name": "value"`. `structured` is the mode of `mask_text_structured`. `opened` (structured mode) collects `(left, quote)` for every
    secret-named `{` or `[` that is masked: `left` is how many brackets are still open at the end of `text` (0 when it closed) and `quote` the quote character that is still open there (or ""): when a bracket
    is left open, the lines that follow belong to it, and a quote left open is carried to them."""
    out: List[str] = []
    pos = 0
    for m in _STEM_RUN_RE.finditer(text):
        if m.start() < pos:
            continue
        after = _AFTER_NAME_RE.match(text, m.end())
        if after is None or _is_location(text, m.group(0), after) or not _secret_named(m.group(0)):
            continue
        if structured and (_scheme_done(text, m.group(0), after, m.start())
                           or (after.group(2) == ":" and _is_check_status(m.group(0), text, after.end()))):
            continue                                       # `Authorization: Bearer ***` has lost its credential already; `check_name: passed` is a name and a status
        wrapper = text[m.start() - 1] if m.start() > 0 and text[m.start() - 1] in "\"'" else ""
        found = _value_span(text, after.end(), after.group(2), after.group(1) != "", wrapper,
                            m.group(0).lower().endswith("authorization"), refs, structured)
        if found is None or _kept(text[after.end():found[0]]):
            continue
        if _small_count(m.group(0), text[after.end():found[0]]):
            continue                                       # a count of keys, tokens, sessions or cookies (`MAX_ACTIVE_KEYS = 5`, `max_tokens: 4096`): at most 4 digits after a plural name
        if structured and after.group(1) == '"' and after.group(2) == ":" and _plain_scalar(text[after.end():found[0]]):
            continue                                       # JSON syntax inside a text line (a quoted key, a colon, a bare number): `"token_budget": 8000`. `TOKEN=12345678901234` and `pin: 123456` are values and are masked
        if refs and _is_ref_value(text[after.end():found[0]]):
            continue
        out.append(text[pos:after.end()])
        out.append(found[1])
        if opened is not None and after.end() < len(text) and text[after.end()] in "{[":
            if found[0] < len(text):
                opened.append((0, ""))                     # a secret-named bracket that closes inside this text
            else:
                _end, left, quote = _bracket_scan(text, after.end())
                opened.append((left, quote if left > 0 else ""))      # one that this text leaves open (and the quote it leaves open): what follows it is inside
        pos = found[0]
    out.append(text[pos:])
    return "".join(out)


# A PEM private-key block (`-----BEGIN [RSA |EC |OPENSSH |ENCRYPTED |...]PRIVATE KEY-----` up to the matching `-----END ... PRIVATE KEY-----`; the armor of a PGP secret key, `-----BEGIN PGP PRIVATE KEY BLOCK-----`, is read the same way) is hidden whole, whatever stands in front of it and however it is written
# (printed bare, as a block scalar, inside a multi-line quote or inside one JSON string). A public key and a certificate are not private and are kept. Each marker is a literal `-----BEGIN ` or `-----END ` and
# words of upper-case letters and digits, each followed by one blank, so a failed scan stops at the first character that does not fit and the scan of the whole text is linear.
_PEM_BEGIN_RE = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_PEM_END_RE = re.compile(r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")


def _pem_hide(text: str, inside: bool = False) -> Tuple[str, bool]:
    """`(masked, inside)`: `text` with every private-key block replaced by `***`, from its BEGIN marker (the text in front of it on the line stays) to its END marker, or to the end of `text` when no END marker follows. `inside` says
    whether `text` starts inside a block (a caller that reads one line at a time); the result says whether it ends inside one. The text after an END marker is read again for the next block."""
    out: List[str] = []
    pos = 0
    while True:
        if inside:
            end = _PEM_END_RE.search(text, pos)
            if end is None:
                return "".join(out), True
            pos = end.end()
            inside = False
        begin = _PEM_BEGIN_RE.search(text, pos)
        if begin is None:
            out.append(text[pos:])
            return "".join(out), False
        out.append(text[pos:begin.start()])
        out.append(MASK)
        pos = begin.end()
        inside = True


MAX_PASSES = 6


def _stable(step: "Callable[[str], str]", text: str) -> str:
    """Re-run `step` until it changes nothing, so the result is a fixed point of `step` and of whatever wraps
    it; each pass is linear, and a text that has not settled after MAX_PASSES becomes the mask alone."""
    for _ in range(MAX_PASSES):
        following = step(text)
        if following == text:
            return text
        text = following
    return MASK


_CLUSTER_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789#")
_FLAG_TOKEN_RE = re.compile(r"(?<![\w-])-[A-Za-z0-9#](?:\\[^\n]|\S)*")
_FLAG_VALUE_RE = re.compile(_FLAG_VALUE)


def cookie_flag(word: str) -> Optional[Tuple[str, int]]:
    """Whether `word` starts with curl's cookie flag, alone or grouped with other short flags: `-b`, `-sb`, `-4sb`, `-LSsvkfsb`, `-#sb` (letters,
    digits and `#` of any number, ending in `b`). `("next", len(word))`: the whole word is a cluster of two or more such letters and the cookie
    is the next word. `("attached", end)`: the cookie is glued to the flag and starts at `end`: after `=` (`-vsb=VALUE`), at a quote (`-b"NAME=VALUE"`,
    `-sb"NAME=VALUE"`), or at the name (`-bNAME=VALUE`, `-sbNAME=VALUE`; the flag ends at the first `b` that has a letter before it, or at a leading
    `b`; the name is anything before the first `=`, whitespace included: curl takes the whole rest of the word as the cookie). None for anything else, such as another tool's `-bs` and a bare `-b`
    (a word of its own). Linear in the length of `word`."""
    n = len(word)
    if n < 3 or word[0] != "-" or word[1] not in _CLUSTER_CHARS:
        return None
    k = 1
    while k < n and word[k] in _CLUSTER_CHARS:
        k += 1
    cluster = word[1:k]
    ends_in_b = cluster.endswith("b")
    if k == n:
        return ("next", n) if ends_in_b else None
    if ends_in_b and word[k] in "\"'":
        return ("attached", k)
    if ends_in_b and len(cluster) >= 2 and word[k] == "=":
        return ("attached", k + 1)
    p = 0 if cluster[0] == "b" else cluster.find("b", 1)
    if p < 0:
        return None
    start = 1 + p + 1
    eq = word.find("=", start)
    if eq <= start:
        return None
    return ("attached", start)


def _cookie_shaped(text: str, pos: int, open_from: int = -1) -> bool:
    """Whether a value starts at `pos` that looks like a cookie: a quote, or a name (anything but whitespace) followed by `=`. `mask_text` reads the name across a backslash line break (`-sb \\` and `a=VALUE` on the next line).
    `open_from` is for a text whose next line is not known (the line by line mode of `mask_text_structured`): it is the index of the line break that ends the text, and a name that runs up to it (a backslash is the last character before it) counts as a cookie,
    because the line that follows may complete it; -1 reads the text as it is."""
    if pos >= len(text):
        return False
    if text[pos] in "\"'":
        return True
    end = pos
    while end < len(text) and text[end] != "=" and not text[end].isspace():
        end += 2 if text[end] == "\\" else 1                    # `a\ b=VALUE`: an escaped space is part of the name
    if open_from >= 0 and end > pos and end >= open_from:
        return True
    return end > pos and end < len(text) and text[end] == "="


def _mask_grouped_cookie_flags(text: str, refs: bool = False, open_end: bool = False) -> str:
    """Mask the cookie of `curl -sb VALUE`, `-sbNAME=VALUE`, `-Lb"NAME=VALUE"` and `-vsb=VALUE` (`cookie_flag`); the next word counts only when it
    looks like a cookie, so `ls -lb x` stays. One pass: each flag token is read once. `open_end`: the text is one line whose next line is not known; when it ends in an unescaped backslash, a cookie that
    runs up to that backslash is masked (`_cookie_shaped`), as the base masks it when the next line completes it."""
    out: List[str] = []
    pos = 0
    tail = text.rstrip("\r\n")
    open_from = len(tail) if open_end and _continues(tail) else -1
    for token in _FLAG_TOKEN_RE.finditer(text):
        if token.start() < pos:
            continue
        found = cookie_flag(token.group(0))
        if found is None:
            continue
        kind, end = found
        if kind == "attached":
            start = token.start() + end
        else:
            start = token.end()
            while start < len(text) and text[start] in " \t":
                start += 1
            if start == token.end() or not _cookie_shaped(text, start, open_from):
                continue
        value = _FLAG_VALUE_RE.match(text, start)
        if value is None or value.end() == start or (refs and _is_ref_value(text[start:value.end()])):
            continue
        out.append(text[pos:start])
        out.append(MASK)
        pos = value.end()
    out.append(text[pos:])
    return "".join(out)


def _first_passes(text: str, refs: bool = False, json_text: bool = False, open_end: bool = False) -> str:
    """The passes of `_mask_once` that read a credential by its own shape and run before any bracket is counted: URL userinfo, `Bearer`/`Basic`, secret query values, secret flags and grouped cookie flags. What they hide
    can hold a `]`, a `}` or a quote (`Bearer x]` is one credential), so a bracket scan that reads their output sees fewer of those characters than the text has."""
    text = _redact(text, refs, json_text)
    text = _LONG_FLAG_RE.sub(lambda m: _mask_flag(m, refs), text)
    text = _SHORT_FLAG_RE.sub(lambda m: _mask_flag(m, refs), text)
    text = _WORD_FLAG_RE.sub(lambda m: _mask_flag(m, refs), text)
    return _mask_grouped_cookie_flags(text, refs, open_end)


def _mask_once(text: str, refs: bool = False, structured: bool = False, opened: Optional[List[Tuple[int, str]]] = None, json_text: bool = False, open_end: bool = False) -> str:
    return _mask_pairs(_first_passes(_pem_hide(text)[0], refs, json_text, open_end), refs, structured, opened)


def mask_text(text: str) -> str:
    """`text` with every credential value replaced by `***`: URL userinfo, `Bearer`/`Basic` credentials,
    secret-named query values, the value after a secret flag, and the value (quoted, a token, an object or
    array, or a whole header line) after a secret-sounding name in `NAME=value`, `NAME: value` and
    `"name": "value"`. `true`, `false` and `null` are kept. The result is a fixed point:
    `mask_text(mask_text(x)) == mask_text(x)`."""
    return _stable(_mask_once, text)


def _mask_once_keep_refs(text: str) -> str:
    return _mask_once(text, True)


def mask_text_keep_refs(text: str) -> str:
    """Like `mask_text`, except that a sensitive value that is exactly one `${NAME}` or `{{name}}` reference stays
    visible: quoted or not, alone or after `Bearer`, `Basic`, `Token` or `Digest`, as a secret flag's value, a
    query value, or URL userinfo made of references. A value that holds a reference and anything else is a secret
    and is masked whole. `mask_text_keep_refs(text) == text` therefore reads "this text holds no secret value":
    credentials in configuration are references, never values. The result is a fixed point."""
    return _stable(_mask_once_keep_refs, text)


# ---------------------------------------------------------------- masking by value

MIN_SECRET_LEN = 6
_VAR_NAME_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
_PERCENT_RE = re.compile(r"%[0-9A-F]{2}")


def _json_forms(text: str) -> Set[str]:
    """`text` as the inside of a JSON string, with and without `\\uXXXX` escapes and with the escaped slash some servers write."""
    forms = {json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1]}
    forms |= {form.replace("/", "\\/") for form in forms if "/" in form}
    return forms


_HTML_SPECIALS = (("&", ("&amp;",)), ("<", ("&lt;",)), (">", ("&gt;",)), ('"', ("&quot;", "&#34;")), ("'", ("&#39;", "&apos;", "&#x27;")))


def _markup_forms(text: str) -> Set[str]:
    """`text` as an XML or HTML attribute or text node may spell it: each of `& < > " '` that it holds raw, or as one of its entities, the same way at every occurrence
    (an attribute escapes the quote, a text node does not). `&` goes first so that the `&` of an entity is never escaped again. At most 96 forms, whatever the length."""
    forms = {text}
    for char, spellings in _HTML_SPECIALS:
        if char in text:
            forms |= {form.replace(char, spelling) for form in forms for spelling in spellings}
    return forms


def value_forms(value: str) -> FrozenSet[str]:
    """Every spelling of one secret value that a target is likely to echo: the value, its URL-encoded forms (`quote`,
    `quote_plus` and the lower-case hex of each), its base64 forms (standard and URL-safe, with and without padding), and
    each of those as the inside of a JSON string, and the value as XML or HTML escapes it (`&amp;`, `&lt;`, `&gt;`, `&quot;`, `&#39;`, `&apos;`: a JUnit file, a
    `uiautomator` dump or a MobSF report spells `P&ss"w` as `P&amp;ss&quot;w`). A value shorter than `MIN_SECRET_LEN` has no forms."""
    if not isinstance(value, str) or len(value) < MIN_SECRET_LEN:
        return frozenset()
    raw = value.encode("utf-8")
    encoded = base64.b64encode(raw).decode("ascii")
    urlsafe = base64.urlsafe_b64encode(raw).decode("ascii")
    quoted = {urllib.parse.quote(value, safe=""), urllib.parse.quote(value), urllib.parse.quote_plus(value)}
    quoted |= {_PERCENT_RE.sub(lambda m: m.group(0).lower(), form) for form in quoted}
    bases = {value, encoded, encoded.rstrip("="), urlsafe, urlsafe.rstrip("=")} | quoted
    forms: Set[str] = set(bases)
    for base in bases:
        forms |= _json_forms(base)
    forms |= _markup_forms(value)
    return frozenset(form for form in forms if len(form) >= MIN_SECRET_LEN and form.strip("*"))


def _referenced(text: object, environ: Mapping[str, str]) -> List[str]:
    """The environment values behind the `${VAR}` references in `text`; a variable that is unset or empty gives none."""
    if not isinstance(text, str):
        return []
    return [environ[name] for name in _VAR_NAME_RE.findall(text) if environ.get(name)]


IDENTIFIER_FIELDS = frozenset(("username", "user", "login", "email", "account"))     # the fields of a role that name who signs in: not credentials
_CREDENTIAL_RUN_RE = re.compile(r"[A-Za-z0-9+/=_-]{20,}")                              # a run of 20 or more characters of the base64 (standard and URL-safe) or hex alphabets


def _credential_shaped(value: str) -> bool:
    """Whether `value` could be a credential even though it stands in an identifier field (an API key used as the user name of a Basic header): the text masker would hide it on its own, or it holds a run of 20 or more characters of the
    base64 or hex alphabets."""
    return mask_text(value) != value or _CREDENTIAL_RUN_RE.search(value) is not None


def secret_values(scope: Any, environ: Mapping[str, str]) -> FrozenSet[str]:
    """The secret values of a scope, as they must be hidden: for every role, the value behind each `${VAR}` of each of its
    credential fields (every field but `name`, and but an identifier field, `IDENTIFIER_FIELDS`: `username`, `user`, `login`,
    `email`, `account`, compared in lower case, unless its value is shaped like a credential, `_credential_shaped`: a role named by its user name would
    otherwise turn every `operator` of the output into `***`); for every target, its `ownership.token` (and the values behind any `${VAR}` in it). Each value comes with its
    `value_forms`; a value shorter than `MIN_SECRET_LEN` is left out. `scope` is read by its `roles` (a sequence of
    mappings) and `targets` (objects with an optional `ownership` that has a `token`), so this module imports nothing
    from the scope code. The result never lists a variable name and holds no value that is not a secret."""
    values: List[str] = []
    for role in getattr(scope, "roles", None) or ():
        if isinstance(role, Mapping):
            for key, field in role.items():
                found = _referenced(field, environ)
                if isinstance(key, str) and key.lower() in IDENTIFIER_FIELDS:
                    found = [value for value in found if _credential_shaped(value)]
                values += found
    for target in getattr(scope, "targets", None) or ():
        token = getattr(getattr(target, "ownership", None), "token", None)
        if isinstance(token, str):
            values += _referenced(token, environ)
            if "${" not in token:
                values.append(token)
    found: Set[str] = set()
    for value in values:
        found |= value_forms(value)
    return frozenset(found)


def mask_values(text: str, values: Iterable[str]) -> str:
    """`text` with every occurrence of each of `values` replaced by `***`, longest value first so that a value inside a
    longer one never leaves the rest of the longer one visible. A value shorter than `MIN_SECRET_LEN` is ignored (it
    would hide ordinary words). The result is a fixed point."""
    if not isinstance(text, str) or not text:
        return text
    present = sorted({v for v in values if isinstance(v, str) and len(v) >= MIN_SECRET_LEN and v in text},
                     key=lambda v: (-len(v), v))
    for value in present:
        text = text.replace(value, MASK)
    return text


def mask_values_deep(node: Any, values: Iterable[str]) -> Any:
    """A copy of a JSON-shaped value (lists, dicts, strings, numbers) with `mask_values` applied to every string and every
    dict key. A number that IS a known value (a PIN, a one-time code: an int or float whose JSON or `str` form is one of
    `values`) becomes `"***"` at any depth, as in `mask_json`; a bool never does, and any other number stays a number. The
    one recursive walk the guard's ledger and the deep-qa scripts share."""
    values = frozenset(values)
    if not values:
        return node

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return mask_values(item, values)
        if isinstance(item, (int, float)) and not isinstance(item, bool) and (json.dumps(item) in values or str(item) in values):
            return MASK
        if isinstance(item, list):
            return [walk(x) for x in item]
        if isinstance(item, dict):
            return {(mask_values(k, values) if isinstance(k, str) else k): walk(v) for k, v in item.items()}
        return item

    return walk(node)


# ---------------------------------------------------------------- structured mode (the output of `remote.py exec`)
#
# `mask_text` reads text as text: after a secret-sounding name it hides a number, an object and the rest of a line, which breaks a JSON document it is run over (`"token_budget": ***,`, `"bearerAuth": ***`,
# a closing quote swallowed after a `route: "..."` that ends in a colon). `mask_text_structured` is the mode for text that may be JSON, line by line (`remote.py exec` prints what a command prints):
#
# - a line that is JSON (strings, numbers, `true`, `false`, `null`, brackets, commas and colons, and nothing else) is read as tokens, and the open brackets are carried from line to line, so a document
#   printed over many lines is read whole. Only the INSIDE of a string is ever changed, so the line is JSON after it as it was before. Every string VALUE of a secret-named key is replaced by `"***"`, and so is
#   every string value inside an array or object that is that key's value, at any depth (`"cookies": [{"name": "sid", "value": "..."}]`); a number, `true`, `false` and `null` are kept. Every other string
#   is masked as text, and falls back to `***` when its masked form is no JSON string.
# - any other line is text: the same rules as `mask_text`, except that a number, `true`, `false` and `null` after a DOUBLE-QUOTED name and a colon (JSON syntax inside a text line) are kept, `Bearer <x>` and `Basic <x>`
#   lose only the credential when they stand in prose (the rest of the line stays; as the value of an `Authorization` header or of any secret-named pair the value runs to the end of the line, as in `mask_text`), and `check_name: status` is a check and its status (`_check_status_name`: two words or more, no secret stem such as `token` or `key` in it, and a
#   bare word of `STATUS_WORDS` after it). `TOKEN=12345678901234`, `pin: 123456` and `TOKEN_BUDGET=8000000` in text are masked as they always were.
#   A secret-named `{` or `[` that a text line opens and does not close (`api_keys: [`, `secret = {`, `"api_keys": [ // secrets`) is pushed on the same stack, so the lines that follow are inside it:
#   a JSON line has its strings hidden, any other line prints only its indent, `***` and its brackets (`_hide_text_line`: every opener counts, whatever the quote or comment; a closer counts only outside a quote and before a `//`, `#` or `/*`; a quote left open at the end of the line is carried to the next line).
#   A quote that the OPENER line itself leaves open (`api_keys: [ it's`, `secret = { "`, `tokens: [ // don't`) is carried the same way, on top of the brackets it opened. A line that ends in an unescaped backslash, when it closes
#   the entry, is hidden text, or ends in a value that `mask_text` masks, hides the next line as well (`mask_text` reads the line break as a continuation of the value). A JSON line that closes a bracket that it did not open
#   keeps no string after the closer. A carried quote and a continuation are entries of the caller's `state` list, like the brackets; the empty piece after the last line break of a call is no line and prints nothing.
#   A line that ends in `Bearer` or `Basic` is followed by a `_SCHEME` entry: the first token of the next line that is not blank is the credential. A line inside a secret-named bracket in which a credential hides a `}`, `]` or quote,
#   a continued line that holds an unclosed double quote after a credential flag or `://` plus userinfo characters up to the backslash, and a JSON line in which a secret-named key follows the closer of the entry and a bracket follows that key,
#   set `_HIDE_REST`; so do a line that leaves a quote open inside a secret-named bracket (or at its opener) and holds a credential flag that runs on over the line break (T5d), a JSON line that opens a secret-named bracket and holds a string with a credential that takes its closer, and `hide_rest(state)`, which `remote.py exec` calls for a line it drops because it is over-long: what such a line opens is not known.
#
# The limit of the base masker that both modes share: after a secret name a quoted value is hidden to the end of the LINE. A quote that is left open on that line (a backslash that continues it over a blank line included) is not carried, so the lines
# that follow print as they are, and so does a multi-line quoted secret that is no PEM block (a stray apostrophe would otherwise hide the rest of the output). A test pins this (`StructuredMode`), and changing it is a decision.
#
# A PEM private-key block (`-----BEGIN [RSA |EC |OPENSSH |ENCRYPTED ]PRIVATE KEY-----` up to `-----END ... PRIVATE KEY-----`) is hidden whole in both modes, wherever it stands: `mask_text` replaces it by `***` from the BEGIN marker to the END marker
# (to the end of the text when none follows; the text in front of the marker on its line, and the name of a `key: |` or `key: "` opener, stay as they were). `mask_text_structured` reads the BEGIN line of a text line as the start of a block and keeps a `_PEM` entry
# on the caller's `state`: every line up to and including the END line prints as its indent and `***`, a block that never ends hides the rest of the output, and a block inside one JSON string becomes `***` inside that string (the line stays JSON).
# A public key and a certificate are kept.
#
# A value the project knows is masked BY VALUE first and again after (`secrets_scrub.scrub(..., structured=True)`), and that does not depend on this mode.

_JSON_TOKEN_RE = re.compile(r'([ \t]+)|"((?:[^"\\\r\n]|\\[^\r\n])*)"|(-?[0-9][0-9.eE+-]*|true|false|null)|([{}\[\],:])')
_STRING, _LITERAL, _PUNCT = 2, 3, 4            # the group of `_JSON_TOKEN_RE` that matched


def _json_tokens(body: str) -> Optional[List[Tuple[int, int, int]]]:
    """`(start, end, kind)` of every token of `body` except blanks, or None when `body` is not JSON text (a character outside the six token shapes, or a string that does not close)."""
    tokens: List[Tuple[int, int, int]] = []
    pos = 0
    n = len(body)
    match = _JSON_TOKEN_RE.match
    while pos < n:
        m = match(body, pos)
        if m is None:
            return None
        if m.lastindex != 1:
            tokens.append((m.start(), m.end(), m.lastindex))
        pos = m.end()
    return tokens


def _json_sequence_ok(body: str, tokens: Sequence[Tuple[int, int, int]]) -> bool:
    """False when two values (or a value and an opener) follow each other with nothing between them, as in `} "x"`, `] 5` or `"a" "b"`: the line lexes as JSON but is not JSON, and inside a secret-named bracket
    it is read as text (nothing of it is printed) because the word after such a closer is not outside the entry."""
    ended = False                                  # the last token ended a value: a string, a literal or a closer
    last_string = False
    for start, _end, kind in tokens:
        char = body[start] if kind == _PUNCT else ""
        if kind == _PUNCT and char == ":":
            if not last_string:
                return False
            ended = last_string = False
        elif kind == _PUNCT and char == ",":
            ended = last_string = False
        elif kind == _PUNCT and char in "}]":
            ended, last_string = True, False
        else:                                      # a string, a literal or an opener
            if ended:
                return False
            ended = kind != _PUNCT
            last_string = kind == _STRING
    return True


def _mask_once_structured(text: str) -> str:
    return _mask_once(text, False, True, None, True)


def _continues(body: str) -> bool:
    """Whether `body` ends in an unescaped backslash: the line break after it continues the line, and `mask_text` hides the next line as part of the same value (`_LINE_RE`). A run of backslashes continues the
    line when its length is odd (the others are escaped pairs)."""
    return (len(body) - len(body.rstrip("\\"))) % 2 == 1


_ENDS_SCHEME_RE = re.compile(r"\b(?:Bearer|Basic)\s*\Z", re.IGNORECASE)
_SWALLOWABLE = frozenset("}]'\"")


def _ends_in_scheme(body: str) -> bool:
    """Whether the line ends in `Bearer` or `Basic` (blanks may follow): `mask_text` takes the credential from the first token of the next line that is not blank, as `\\s+` crosses the line breaks."""
    return _ENDS_SCHEME_RE.search(body) is not None


def _swallows_structure(body: str) -> bool:
    """Whether the passes of `mask_text` that run before any bracket is counted (`_first_passes`) hide a `}`, `]` or quote of `body` inside a credential (`Bearer x]`, `curl --token x]`, `-u user:pass]`). Then
    the base counts the brackets of a line it has changed, and this module cannot tell which of its closers and quotes survive."""
    if not any(c in _SWALLOWABLE for c in body):
        return False
    first = _first_passes(body)
    return first != body and [c for c in first if c in _SWALLOWABLE] != [c for c in body if c in _SWALLOWABLE]


_USERINFO_OPEN_RE = re.compile(r"(?<![a-z0-9+.-])[a-z0-9+.-]+://(?:\\[^\n]|[^/?#\s@\\])*\\\Z", re.IGNORECASE)


def _unclosed_quote(line: str) -> bool:
    """Whether `line` holds an odd number of double quotes that no backslash escapes."""
    count = 0
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "\\":
            i += 2
            continue
        if line[i] == '"':
            count += 1
        i += 1
    return count % 2 == 1


def _reads_into_the_next_line(line: str) -> bool:
    """Whether `line`, which ends in a backslash, holds a credential that can end on the next line and take what stands before it with it: a flag value that opens a double quote the line does not close (`-b a"b \\`,
    the quote closes on the next line and everything between is the value), or userinfo that has no `@` yet (`http://user:pw\\`). Read alone, the line leaves that text visible."""
    if _USERINFO_OPEN_RE.search(line) is not None:
        return True
    return '"' in line and _unclosed_quote(line) and _first_passes(line) != line


def _continues_in_base(body: str) -> bool:
    """Whether the line break after `body` continues a value in `mask_text`: an odd run of backslashes does (`_continues`), and so does an even one when a credential of the line can end in it (`Bearer \\\\`, `--token a\\\\`: the
    scheme and flag value patterns take a backslash and the line break after it as one character, whatever precedes it)."""
    return _continues(body) or (body.endswith("\\") and _first_passes(body) != body)


def _mask_block(block: Sequence[str], stack: State, more: bool = False) -> str:
    """The text lines of `block` masked as text; `more` is true when a line follows the block in the text (its line break is part of what is masked, as in the whole text). A secret-named bracket that the block leaves open is pushed on `stack` (once per bracket still open), so the lines that follow are hidden until it closes; a quote
    that the block leaves open inside it is carried to the next line as an entry of its own on top of those, as `_hide_text_line` carries one. When the last line of the block ends in a backslash and something in the block was masked (`api_keys: [ x ]\\`, `token: abc\\`, `Authorization: Bearer x \\`), the next line is hidden as well: `mask_text` reads it as part of the same value, and where the backslash stays in the output the text masker may still hide the next line. A last line that ends in a backslash after curl's grouped cookie flag (`curl -sb \\`, `-sb value\\`) has the cookie masked on the strength of the next line, which this function does not see (`_cookie_shaped`, `open_from`), and the next line is hidden. A last line that ends in `Bearer` or `Basic` pushes a `_SCHEME` entry. A last line that ends in a backslash and either holds an unclosed double quote that a flag value could take or ends in `://` and userinfo characters hides the rest of the output (`_reads_into_the_next_line`): the credential can end on the next line and take the text before it along."""
    opened: List[Tuple[int, str]] = []
    joined = "\n".join(block) + ("\n" if more else "")
    out = _stable(lambda text: _mask_once(text, False, True, opened, False, True), joined)
    if more and out.endswith("\n"):
        out = out[:-1]                              # the line break between the block and the next line is the caller's
    carried = False
    for left, quote in opened:
        for _ in range(left):
            _push(stack, True)
        if quote:
            _push(stack, _QUOTE_LEVELS[quote])
            carried = True
    last = _last_line(joined)
    if _continues_in_base(last) and (_reads_into_the_next_line(last) or (carried and _first_passes(last, False, False, True) != last)):      # T5d, C2: a quote left open inside the entry and a credential that runs on over the line break: the next line can swallow the quote that closes it
        stack[:] = [_HIDE_REST]
        raw = block[-1]
        return raw[:len(raw) - len(raw.lstrip())] + MASK + ("\r" if raw.endswith("\r") else "")
    if not carried and _last_line(joined).endswith("\\") and out != (joined[:-1] if more else joined):          # a line that ends in a backslash and had a credential hidden: the next line is hidden too
        _push(stack, _CONTINUED)
    if _ends_in_scheme(_last_line(joined)):
        _push(stack, _SCHEME)
    return out


def _last_line(text: str) -> str:
    """`text` without one line break at its end: what `_continues` reads."""
    return (text[:-1] if text.endswith("\n") else text).rstrip("\r")


def _hide_text_line(body: str, stack: State) -> str:
    """A line inside a secret-named bracket that does not lex as JSON (or follows a quote that an earlier line left open), or the line after a backslash: nothing of it is printed but its indent, `***` and the brackets it opens
    or closes. What the tests show of this reading, against `mask_text` at 56fbd048 on the documents they name:
    - every `{` and `[` of the line opens a level, whatever the quote or comment state (an apostrophe in prose, a `#fff`, a URL's `//` and a `/*`);
    - a `}` or `]` closes a level only outside a quote and before a `//`, `#` or `/*`;
    - a quote still open at the end of the line (a comment's apostrophe counts too) is carried to the next line as a stack entry of its own;
    - a line that ends in an unescaped backslash (and leaves no quote open) hides the next line as well (`_CONTINUED`), also after the line that closes the entry, except that a blank (whitespace-only) line after a continued line ends the continuation and prints blank, as `mask_text` does;
    - a line that ends in `Bearer` or `Basic` hides the first token of the next line that is not blank (`_SCHEME`);
    - a line in which a credential hides a `}`, `]` or quote (`Bearer x]`, `curl --token x]`, `-u user:pass]`: `_swallows_structure`) hides the rest of the output (`_HIDE_REST`): the base counts the brackets of the line it has
      changed, and this function does not read that line;
    - from the closer that ends the entry on, the base reads the rest of the line as text, and this function does not know how it splits the value from the rest: a bracket that the line leaves open there, or a quote that
      it opens there and leaves open, hides the rest of the output (`_HIDE_REST`)."""
    if _swallows_structure(body):
        stack[:] = [_HIDE_REST]
        return body[:len(body) - len(body.lstrip())] + MASK
    shown: List[str] = []
    quote = ""
    if stack and stack[-1] in _QUOTE_OF_LEVEL:
        quote = _QUOTE_OF_LEVEL[stack.pop()]
    trusted = bool(stack and stack[-1])             # the line is read from inside a secret-named bracket (a carried quote is inside one by construction)
    quote_trusted = trusted
    floor = len(stack)                              # the depth at which the line stopped being read from inside the entry
    closing = True                                  # closers still count: no comment marker yet
    i = 0
    n = len(body)
    while i < n:
        c = body[i]
        if c in "{[":
            _push(stack, True)
            shown.append(c)
        elif quote:
            if c == "\\":
                i += 1
            elif c == quote:
                quote = ""
        elif c in "\"'":
            quote = c
            quote_trusted = trusted
        elif closing and c in "}]":
            if stack:
                stack.pop()
                shown.append(c)
                if trusted and not (stack and stack[-1]):
                    trusted = False
                    floor = len(stack)
                elif not trusted:
                    floor = min(floor, len(stack))
        elif c == "#" or body.startswith(("//", "/*"), i):
            closing = False
        i += 1
    if (quote and not quote_trusted) or (not trusted and len(stack) > floor) or (quote and _continues_in_base(body) and _first_passes(body, False, False, True) != body):
        stack[:] = [_HIDE_REST]                     # the last case (T5d, C2): a flag whose value runs on over the line break takes the lines that follow with it, quotes and closers included, and where the quote that this line left open ends is not known
    elif quote:
        _push(stack, _QUOTE_LEVELS[quote])
    elif _continues_in_base(body):
        _push(stack, _CONTINUED)
    if stack[:1] != [_HIDE_REST] and _pem_hide(body)[1]:
        _push(stack, _PEM)                          # a private-key block that starts on a hidden line: the lines after it are its body
    if stack[:1] != [_HIDE_REST] and _ends_in_scheme(body):
        _push(stack, _SCHEME)
    return body[:n - len(body.lstrip())] + MASK + "".join(shown)


def _json_string_ok(masked: str) -> bool:
    try:
        json.loads('"%s"' % masked)
    except ValueError:
        return False
    return True


def _text_in_string(raw: str, opens: Optional[List[Tuple[int, str]]] = None) -> str:
    """The inside of a JSON string (as written, escapes and all) masked as text; `***` when what that gives is no JSON string. `opens` collects `(left, quote)` for every secret-named bracket that the inside leaves
    open (`"password: {x"`): the text masker reads that as an entry that runs on into the lines after the string, and a JSON reader does not."""
    if not raw or raw.isalnum():
        return raw
    masked = _stable(lambda text: _mask_once(text, False, True, opens, True), raw) if opens is not None else _stable(_mask_once_structured, raw)
    if masked == raw or _json_string_ok(masked):
        return masked
    return MASK


def _key_text(raw: str) -> str:
    if "\\" not in raw:
        return raw
    try:
        return json.loads('"%s"' % raw)
    except ValueError:
        return raw


MAX_OPEN_BRACKETS = 4096
_QUOTE_LEVELS = {"'": 2, '"': 3}                # a stack entry that is no bracket: the quote that a hidden text line left open (`mask_text` carries such a quote across lines too)
_QUOTE_OF_LEVEL = {2: "'", 3: '"'}
_CONTINUED = 4                                  # a stack entry that is no bracket: the line before ended in a backslash, so the next line is hidden (see `_hide_text_line`)
_HIDE_REST = 5                                  # the only entry of the stack: every line that follows is hidden whole, and nothing of it is counted (see `_hide_continued`)
_SCHEME = 6                                    # a stack entry that is no bracket: the line before ended in `Bearer` or `Basic`, so the first token of the next line that is not blank is the credential, whatever it holds (`mask_text` reads it across the line break)
_PEM = 7                                       # a stack entry that is no bracket: a private-key block (`-----BEGIN ... PRIVATE KEY-----`) is open, so every line up to and including its END line prints as its indent and `***` (see `_pem_hide`)


def _push(stack: State, inside: int) -> None:
    """Open a bracket. More than `MAX_OPEN_BRACKETS` open at once is no document: the stack collapses to one entry that hides every string until it is closed."""
    if len(stack) >= MAX_OPEN_BRACKETS:
        stack[:] = [True]
        return
    stack.append(inside)


def _hidden_spans(raw: str, masked: str) -> Optional[Tuple[List[Tuple[int, int]], List[Tuple[int, int]]]]:
    """`(candidates, core)` for `masked`, which is `raw` with some of its spans replaced by `***` (every masker of this module only does that): the spans of `raw` that were hidden. The text between two masks is
    kept text, so `masked.split("***")` gives the kept pieces, and `raw` is the first piece, a hidden span, the next piece, ... up to the last piece. Where a kept piece occurs more than once in `raw`, the split is
    not unique: `candidates` holds the spans of the leftmost and of the rightmost reading, except a span that is `***` itself (one of them or a span between them is the one that was hidden, so a caller that must not miss one tests every candidate), and
    `core` holds the part that every reading hides (a caller that asks whether a span is still printed tests that it is covered by `core`). None when `masked` is no such text (a caller then hides more). Each piece is found
    once, going forward for the leftmost reading and backward for the rightmost one: linear in the length of `raw`."""
    if masked == raw:
        return [], []
    pieces = masked.split(MASK)
    head, tail = pieces[0], pieces[-1]
    n = len(raw)
    if len(pieces) == 1 or len(head) + len(tail) > n or not raw.startswith(head) or not raw.endswith(tail):
        return None
    limit = n - len(tail)
    left_starts: List[int] = []
    left_ends: List[int] = []
    pos = len(head)
    for piece in pieces[1:-1]:
        at = raw.find(piece, pos, limit)
        if at < 0:
            return None
        left_starts.append(pos)
        left_ends.append(at)
        pos = at + len(piece)
    left_starts.append(pos)
    left_ends.append(limit)
    right_starts: List[int] = [0] * len(left_starts)
    right_ends: List[int] = [0] * len(left_starts)
    right_ends[-1] = limit
    stop = limit
    for i in range(len(pieces) - 2, 0, -1):
        piece = pieces[i]
        at = raw.rfind(piece, len(head), stop)
        if at < 0:
            return None
        right_starts[i] = at + len(piece)
        right_ends[i - 1] = at
        stop = at
    right_starts[0] = len(head)
    candidates = sorted({(a, b) for a, b in list(zip(left_starts, left_ends)) + list(zip(right_starts, right_ends)) if b > a and raw[a:b] != MASK})      # a `***` that the text already held is no secret
    core = [(a, b) for a, b in zip(right_starts, left_ends) if b > a]
    return candidates, core


def _merged(spans: Sequence[Tuple[int, int]]) -> Tuple[List[int], List[int]]:
    """`spans` (sorted by start, as `_hidden_spans` gives them) as disjoint runs: the starts and the ends of the runs, one pass."""
    starts: List[int] = []
    ends: List[int] = []
    for a, b in spans:
        if ends and a <= ends[-1]:
            if b > ends[-1]:
                ends[-1] = b
        else:
            starts.append(a)
            ends.append(b)
    return starts, ends


def _covered(runs: Tuple[List[int], List[int]], low: int, high: int) -> bool:
    """Whether every index of `[low, high)` lies in one run of `runs` (from `_merged`): the run that holds `low` is found by bisection, one lookup."""
    starts, ends = runs
    index = bisect.bisect_right(starts, low) - 1
    return index >= 0 and ends[index] >= high


def _net_for_strings(body: str) -> Callable[[int, int, str, str], str]:
    """The safety net of `_mask_json_line`: a function `net(start, end, raw, replacement)` for the string token at `start..end` of `body` (its quotes included), whose `raw` inside is printed as `replacement`. The text
    masker reads a line as text, and the structured one reads it as JSON; they can disagree on which string is a value (`"password": "x":` is a key and a value for the one, and a key and a colon for the other). The net
    asks the text masker about the line on its own: when it hides a span that lies inside this one string and `replacement` still prints it, the whole inside of the string is `***` (the line stays JSON). A line read alone can only hide
    less than the document does, so the net adds hiding and never removes any. A span that the text masker hides across the end of the string (a cookie flag's value runs over the quotes that follow it) is not
    attributed to a string: that is the accepted divergence of the JSON-aware mode (`references/remote.md`, the exec output section). The result is `replacement` or `***`."""
    cache: List[Any] = []

    def spans() -> Optional[List[Tuple[int, int]]]:
        if not cache:
            found = _hidden_spans(body, mask_text(body))
            cache.append(None if found is None else found[0])
        return cache[0]

    def net(start: int, end: int, raw: str, replacement: str) -> str:
        found = spans()
        if found is None:
            return MASK                                                    # what the text masker hid cannot be told: every string is hidden
        low, high = start + 1, end - 1
        index = bisect.bisect_left(found, (low, -1))
        hidden: Any = False
        while index < len(found) and found[index][0] < high:
            a, b = found[index]
            index += 1
            if b <= high:
                if hidden is False:
                    hidden = _hidden_spans(raw, replacement)
                    if hidden is not None:
                        hidden = (hidden[0], _merged(hidden[1]))
                if hidden is None or not _covered(hidden[1], a - low, b - low):
                    return MASK
        return replacement

    return net


def _mask_json_line(body: str, tokens: Sequence[Tuple[int, int, int]], stack: State) -> str:
    """`body` (one line that lexes as JSON) with the inside of its strings masked. `stack` has one entry per bracket that is open, across the lines of a document: whether the bracket (an array or an object)
    is the value of a secret-named key, or lies inside one that is. Every string value inside such a bracket, at any depth, is masked; a number, `true`, `false` and `null` never are. A line that began inside a
    secret-named bracket and closes it keeps nothing of what follows the closer but its numbers, `true`, `false` and `null`: `mask_text` hides the rest of that line (a value `***` after a `Name:` runs to the
    end of the line), so every string after the closer is `***`, keys included."""
    out: List[str] = []
    pos = 0
    pending = False                            # the next value is the one of a secret-named key
    key: Optional[str] = None                  # the key whose value comes next
    began_inside = bool(stack and stack[-1])   # the line starts inside a secret-named bracket
    closed = False                             # the secret-named bracket that the line began in is closed: the rest of the line is hidden
    secret_key_after = False                   # after the closer: the last key is secret-named, so a bracket that follows it is an entry that `mask_text` opens in the text
    reopened = False
    opened_here = False                        # the line opens a secret-named bracket
    n = len(tokens)
    opens: List[Tuple[int, str]] = []          # entries that the inside of a string opens as text
    net = _net_for_strings(body)
    kinds: List[str] = []                      # the brackets that this line opened and has not closed (`{` or `[`): what a string after a comma stands in, when the line itself opened it
    for i, (start, end, kind) in enumerate(tokens):
        if kind == _PUNCT:
            char = body[start]
            if char in "{[":
                kinds.append(char)
                if closed and secret_key_after:
                    reopened = True
                if pending:
                    opened_here = True
                _push(stack, bool(pending or (stack and stack[-1])))
                pending = False
                key = None
            elif char in "}]":
                if kinds:
                    kinds.pop()
                if stack:
                    was_inside = bool(stack[-1])
                    stack.pop()
                    if began_inside and was_inside and not (stack and stack[-1]):
                        closed = True
                pending = False
                key = None
            elif char == ",":
                pending = False
                key = None
            if char != ":":
                secret_key_after = False
            continue
        if kind == _LITERAL:
            secret_key_after = False
            pending = False
            key = None
            continue
        raw = body[start + 1:end - 1]
        following = tokens[i + 1] if i + 1 < n else None
        kept = False                                                                               # a check's status word, kept on purpose
        if closed:                                                                                 # after the closer of the bracket the line began in
            replacement = MASK
            secret_key_after = following is not None and following[2] == _PUNCT and body[following[0]] == ":" and _secret_named(_key_text(raw))
            pending = False
            key = None
        elif following is not None and following[2] == _PUNCT and body[following[0]] == ":":          # a key
            before = body[tokens[i - 1][0]] if i > 0 and tokens[i - 1][2] == _PUNCT else ("" if i == 0 else "x")
            value_of = not (before == "" or before == "{" or (before == "," and kinds[-1:] != ["["]))    # T5d, C1: only the first thing on a line, a string after `{` and one after a comma in an object can be a key; any other string is a value whatever follows it (`"password": "x":`, `"password": ["x":`, `"a" "x":`), and a key as well
            inside = value_of and (pending or (bool(stack) and stack[-1]))
            key = _key_text(raw)
            pending = _secret_named(key)
            text = _text_in_string(raw, opens)                                                     # also read when the string is hidden: the text masker may read an entry in it that the JSON reading does not (`"password//": "secret: [x"`), and `opens` says so
            replacement = MASK if inside else text
        else:                                                                                      # a value
            inside = pending or (bool(stack) and stack[-1])
            status = key is not None and _check_status_name(key) and _STATUS_RE.fullmatch(raw) is not None
            text = _text_in_string(raw, opens)                                                     # as above: read even when the string is hidden
            replacement = MASK if inside and not status else text
            kept = status
            pending = False
            key = None
        if replacement != MASK and not kept:
            replacement = net(start, end, raw, replacement)                                        # T5d: what the text masker hides inside this string is never printed
        if replacement != raw:
            out.append(body[pos:start + 1])
            out.append(replacement)
            pos = end - 1
    out.append(body[pos:])
    if reopened or any(left or quote for left, quote in opens) or (opened_here and _swallows_structure(body)):
        stack[:] = [_HIDE_REST]                     # the text masker opens an entry inside a string that the JSON reading does not: what it hides next is unknown, so the rest is hidden. So when a credential inside a string of the line takes the closer or the quote of an entry that the line opens with it (T5d: `"token": {"a -b k"}`)
    return "".join(out)


_CONTINUED_STRUCTURE = frozenset("{[}]'\"")


def _hide_continued(body: str, stack: State) -> str:
    """The line after a line that ended in a backslash (the `_CONTINUED` entry is already off `stack`): `mask_text` hides it as part of the value before it, and what it holds of brackets and quotes may or may not
    count in the base: the value masking of the line before can swallow it before the bracket scan reads it, or leave it. So this line changes no state of brackets or quotes. When it holds a character that would
    (`{` or `[` outside a secret-named bracket, where it could open an entry; a bracket or a quote inside one, where it could close the entry or move the quote parity), the output that follows is hidden whole
    (`_HIDE_REST`). Any backslash at its end, an odd run or an even one, continues the chain: the base keeps hiding through it. Nothing of the line is printed but its indent and `***`."""
    inside = bool(stack and stack[-1])
    if any(c in _CONTINUED_STRUCTURE for c in body) if inside else ("{" in body or "[" in body):
        stack[:] = [_HIDE_REST]
    elif _pem_hide(body)[1]:
        _push(stack, _PEM)                                            # a private-key block starts on this line: the lines after it are its body
    elif body.endswith("\\"):
        _push(stack, _CONTINUED)
    elif _ends_in_scheme(body):
        _push(stack, _SCHEME)
    return body[:len(body) - len(body.lstrip())] + MASK


def hide_rest(state: State) -> None:
    """Put `state` (the list that `mask_text_structured` keeps between calls) in the state in which every line that follows is hidden whole. A caller that drops a line without masking it calls this: what the line opened is unknown."""
    state[:] = [_HIDE_REST]


def mask_text_structured(text: str, state: Optional[State] = None) -> str:
    """`text` with credentials hidden, for output that may be JSON (see the notes above): the same shapes as `mask_text`, but a line that is JSON stays JSON. The result is a fixed point, and the
    time is linear in the length of `text`. `state` is the list of open brackets (see `_mask_json_line`); a caller that masks one document in several pieces (`remote.py exec` prints it line by line)
    passes the same empty list every time, and a document that was opened in an earlier piece is still read as one. A carried quote, a line that ended in a backslash and `_HIDE_REST` are entries of that list too.
    Every line is read on its own, with the state the lines before it left: a text that is cut only at line breaks gives the same bytes whole and one, two or three lines per call (the tests feed it so). A piece that ends in the middle of a line
    is not that case: `remote.py exec` reads whole lines and never passes one."""
    if not text:
        return text
    parts: List[str] = []
    stack: State = state if state is not None else []                  # the open brackets of the lines so far (see `_mask_json_line`): a document printed over many lines is read as one
    pieces = text.split("\n")
    last = len(pieces) - 1
    for index, line in enumerate(pieces):
        body = line[:-1] if line.endswith("\r") else line
        if stack and stack[0] == _HIDE_REST:                                  # the state of the base is unknown from here on: nothing that follows is printed
            parts.append(body[:len(body) - len(body.lstrip())] + MASK + line[len(body):] if body.strip() else line)
            continue
        top = stack[-1] if stack else False
        if top == _PEM:
            if not body.strip():
                parts.append(line)                                        # a blank line prints as a blank and does not end the block (and the empty piece after the last line break is no line)
                continue
            stack.pop()
            _rest, still = _pem_hide(body, True)                          # the line that holds the END marker is hidden whole, and a block that opens after the marker on the same line stays open
            if still:
                _push(stack, _PEM)
            parts.append(body[:len(body) - len(body.lstrip())] + MASK + line[len(body):])
            continue
        if top == _SCHEME:
            if not body.strip():
                parts.append(line)                                        # blank lines do not end the wait: `\\s+` crosses them
                continue
            stack.pop()                                                   # the credential's first token is on this line: it is hidden whole, as a continued line is
            parts.append(_hide_continued(body, stack) + line[len(body):])
            continue
        tokens = _json_tokens(body)
        strings = tokens is not None and any(kind == _STRING for _start, _end, kind in tokens)
        if top is True or top in _QUOTE_OF_LEVEL:
            if _swallows_structure(body):                                 # inside a secret-named bracket: a credential that the base hides may take the closer or the quote with it
                stack[:] = [_HIDE_REST]
                parts.append(body[:len(body) - len(body.lstrip())] + MASK + line[len(body):] if body.strip() else line)
                continue
        if index == last and not body and (top in _QUOTE_OF_LEVEL or top == _CONTINUED):
            parts.append(line)                                            # the empty piece after the last line break (a caller feeds `line + "\n"`) is no line: it prints nothing and changes nothing
            continue
        if top == _CONTINUED:
            stack.pop()                                                   # the line before ended in a backslash: this line is hidden as well
            if not body.strip():
                parts.append(line)                                        # unless it is blank: `mask_text` takes it as the end of the value and prints what follows, so the blank prints as a blank and ends the wait (a line that holds anything is hidden)
                continue
            parts.append(_hide_continued(body, stack) + line[len(body):])
            continue
        if tokens is not None and top and (top in _QUOTE_OF_LEVEL or not _json_sequence_ok(body, tokens)):
            tokens = None                                                 # inside a secret-named bracket, a line that follows an open quote or is no JSON (`} "x"`) is text
        if tokens is None:
            if top:
                parts.append(_hide_text_line(body, stack) + line[len(body):])      # inside a secret-named bracket: no string and no word of it is printed
            else:
                shown, in_block = _pem_hide(body)                         # a private-key block that starts on this line: what follows its marker is hidden, and the lines after it up to the END line
                parts.append(_mask_block([shown + line[len(body):]], stack, index < last))    # a text line: masked as text; it may leave an entry open (and a quote, and a backslash)
                if in_block and stack[:1] != [_HIDE_REST]:
                    _push(stack, _PEM)
            continue
        if not strings:                                                   # brackets, commas, numbers and blanks only: nothing to mask, but the brackets are counted
            for start, _end, kind in tokens:
                if kind == _PUNCT and body[start] in "{[":
                    _push(stack, bool(stack and stack[-1]))
                elif kind == _PUNCT and body[start] in "}]" and stack:
                    stack.pop()
            parts.append(line)
            continue
        parts.append(_mask_json_line(body, tokens, stack) + line[len(body):])
    return "\n".join(parts)


def mask_json(node: Any, values: Iterable[str] = ()) -> Any:
    """A copy of a parsed JSON value with credentials masked on the parsed form, for a document that is printed or written after masking: a string is masked on its own (the known `values` first and last,
    then its shapes as text), a `true`, `false`, `null` or number is kept, and the shape of the document is the one it had. Every string under a secret-named key is `***`, at any depth (a list, an object, a list
    of objects); a check name and a bare status word are kept. A number that is a known value (a PIN, a one-time code) is `***` too. Keys are masked as strings. A tree deeper than 64 levels has its deeper part
    replaced by `***`. It is a fixed point."""
    known = frozenset(values)

    def text(item: str) -> str:
        if known:
            item = mask_values(item, known)
        item = _stable(_mask_once_structured, item)
        return mask_values(item, known) if known else item

    def walk(item: Any, secret: bool, depth: int) -> Any:
        if depth > 64:
            return MASK
        if isinstance(item, str):
            return MASK if secret else text(item)
        if isinstance(item, list):
            return [walk(x, secret, depth + 1) for x in item]
        if isinstance(item, dict):
            made: Dict[Any, Any] = {}
            for name, child in item.items():
                shown = text(name) if isinstance(name, str) else name
                while shown in made:
                    shown = "%s~" % shown
                inside = secret or (isinstance(name, str) and _secret_named(name))
                if inside and isinstance(name, str) and isinstance(child, str) and _check_status_name(name) and _STATUS_RE.fullmatch(child) is not None:
                    inside = False                                        # a check and its status
                made[shown] = walk(child, inside, depth + 1)
            return made
        if known and isinstance(item, (int, float)) and not isinstance(item, bool) and (json.dumps(item) in known or str(item) in known):
            return MASK                                                   # a number that IS a known value (a PIN, a one-time code): never a plain number
        return item

    return walk(node, False, 0)
