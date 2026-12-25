"""Reading a command line: what to hide in a log line and which targets it names.

Standard library only. `redact_argv` returns a copy of an argument vector that is safe to write down,
`argv_targets` lists every URL or IP literal the vector names (not the value of an `Origin` header, which is data), and the adb server a word names (`tcp:HOST:PORT`), and `guard_recursion` spots a wrapped
call of the guard itself. `qa_guard` re-exports these under their old names.
"""
from __future__ import annotations

import ipaddress
import re
from typing import List, Sequence, Tuple

import tools
from masking import SECRET_FLAGS_LONG, SECRET_FLAGS_SHORT, _NAME_RE, cookie_flag, mask_text

_ASSIGN_RE = re.compile(r"(-{0,2}[A-Za-z_][A-Za-z0-9_.-]*)=(.*)", re.DOTALL)
_URL_START_RE = re.compile(r"(?:https?|wss?)://", re.IGNORECASE)
# Any other scheme (`ftp://`, `sftp://`, `gopher://`, `ldap://`, `smb://`, `file://`) starts a URL too (plan 6: curl and the like speak them). A scheme is a letter and then letters, digits, `+`, `.`
# or `-`, and it starts where no such character stands before it, so the pattern is tried once per run of those characters (linear). A scheme that ends in `http`, `https`, `ws` or `wss`
# (`xhttp://`) is left to `_URL_START_RE`, which finds the start inside it, as before.
_SCHEME_START_RE = re.compile(r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]*)://")
_FILE_SHORT_RE = re.compile(r"(?<![A-Za-z0-9+.-])file:(?!//)(?=.)", re.IGNORECASE)      # `file:/path` and `file:name` are `file:///...` for the programs that read one (`file://` is the generic rule's); a bare `file:` is prose
_GLUED_SCHEME_RE = re.compile(r"-[A-Za-z]([A-Za-z][A-Za-z0-9+.-]*)://")      # a short option with its value glued on: `-xsocks5://proxy`, `-uftp://host`
_HTTP_ENDINGS = ("http", "https", "ws", "wss")
_IP4_PORT_RE = re.compile(r"([0-9]{1,3}(?:\.[0-9]{1,3}){3}):[0-9]{1,5}")
_IP6_PORT_RE = re.compile(r"\[([0-9A-Fa-f:.]+)\]:[0-9]{1,5}")

# A long flag whose name holds one of these stems takes a secret, whatever the tool: the rule is by name, not a list.
_FLAG_STEM_RE = re.compile(r"token|secret|passw|key|auth|cookie|session|bearer", re.IGNORECASE)
_USER_FLAGS = frozenset(("--user", "--proxy-user"))
_CURL_SHORT = frozenset(("-U",))                       # curl's `--proxy-user`; short flags are tool-specific
_WHOLE_WORD_ONLY = frozenset(("-b",))                  # curl's cookie flag; other tools use `-bs`, `-b2` and the like for other things


def _secret_long_flag(name: str) -> bool:
    """Whether the long flag `--name` (without a value) takes a credential."""
    low = name.lower()
    return low in SECRET_FLAGS_LONG or low in _USER_FLAGS or _FLAG_STEM_RE.search(low) is not None


def redact_argv(argv: Sequence[str]) -> List[str]:
    """A copy of `argv` that is safe to write down.

    Hidden: the value of a credential flag (the next word, or the text after `=`), that is `-H`, `-u`, `-b` (as a whole word:
    `-bs` is another tool's flag; curl's `-bNAME=VALUE` too), `-U` for curl, `--user`, `--proxy-user` and every long flag whose name holds a sensitive stem (token,
    secret, passw, key, auth, cookie, session, bearer); a secret-named `NAME=value`; the word after a bare
    `Bearer` or `Basic`. Every other argument goes through the text masker (`masking.mask_text`): URL userinfo,
    `Bearer`/`Basic` credentials, secret-named query values, and the values of secret-sounding names in
    `NAME=value`, `NAME: value` and `"name": "value"` pairs such as a JSON body."""
    args = [str(raw) for raw in argv]
    curl = tools.tool_of(args) == "curl"
    short = SECRET_FLAGS_SHORT | _CURL_SHORT if curl else SECRET_FLAGS_SHORT
    attached = short if curl else short - _WHOLE_WORD_ONLY      # `-bs 5` is no cookie, except as curl's `-bNAME=VALUE`
    shown: List[str] = []
    hide_next = False
    for arg in args:
        if hide_next:
            shown.append("***")
            hide_next = False
        elif (arg in short or (arg.startswith("--") and "=" not in arg and _secret_long_flag(arg))
              or arg.lower() in ("bearer", "basic") or (curl and (cookie_flag(arg) or ("", 0))[0] == "next")):
            shown.append(arg)
            hide_next = True
        else:
            grouped = cookie_flag(arg) if curl else None
            if grouped is not None and grouped[0] == "attached":
                arg = arg[:grouped[1]] + "***"
            elif len(arg) > 2 and arg[:2] in attached and arg[2] not in "-=":
                arg = arg[:2] + "***"            # `-uUSER:PASS`, `-HAuthorization: ...`
            m = _ASSIGN_RE.fullmatch(arg)
            if m is not None:
                name = m.group(1)
                if (name in short or (name.startswith("--") and _secret_long_flag(name))
                        or _NAME_RE.search(name)):
                    arg = name + "=***"
            shown.append(mask_text(arg))
    return shown


def is_ip_literal(text: str) -> bool:
    match = _IP4_PORT_RE.fullmatch(text) or _IP6_PORT_RE.fullmatch(text)
    if match is not None:
        core = match.group(1)
    elif text.startswith("[") and text.endswith("]"):
        core = text[1:-1]
    else:
        core = text
    try:
        ipaddress.ip_address(core)
    except ValueError:
        return False
    return True


_CHUNK_RE = re.compile(r"""[^\s'",]+""")
_RELATIVE_HOST_RE = re.compile(r"//[A-Za-z0-9\[]")
_IP_LITERAL_CHARS = 64          # an IP literal with a port is shorter than this


def candidates(arg: str) -> List[str]:
    """The URLs an argument names, each cut at the next one.

    A URL starts at every `http://`, `https://`, `ws://` or `wss://` (any case) anywhere in the argument, and at every other `scheme://` (`ftp://`, `sftp://`, `file://`, ...) that
    no letter, digit, `+`, `.` or `-` stands before. A
    scheme-relative `//host` counts only at the start of the whole argument or right after its first `=`, and
    only when a letter, a digit or `[` follows the slashes, so `7 // 2` and `--sep=//` name nothing. A URL runs
    to the next white space, quote or comma, or to where the next URL starts, so each character is read once:
    every pattern starts with a literal and the pieces never overlap (linear time on a hostile argument).
    """
    relative = set()
    if _RELATIVE_HOST_RE.match(arg):
        relative.add(0)
    equals = arg.find("=")
    if equals >= 0 and _RELATIVE_HOST_RE.match(arg, equals + 1):
        relative.add(equals + 1)
    found: List[str] = []
    for piece in _CHUNK_RE.finditer(arg):
        chunk = piece.group()
        starts = {m.start() for m in _URL_START_RE.finditer(chunk)}
        starts.update(m.start() for m in _SCHEME_START_RE.finditer(chunk) if not m.group(1).lower().endswith(_HTTP_ENDINGS))
        starts.update(m.start() for m in _FILE_SHORT_RE.finditer(chunk))
        glued = _GLUED_SCHEME_RE.match(chunk)
        if glued is not None and not glued.group(1).lower().endswith(_HTTP_ENDINGS):
            starts.add(2)
        starts.update(at - piece.start() for at in relative if piece.start() <= at < piece.end())
        ordered = sorted(starts)
        for k, start in enumerate(ordered):
            found.append(chunk[start:ordered[k + 1] if k + 1 < len(ordered) else len(chunk)])
    return found


# An adb server named on the command line: `-L tcp:HOST:PORT`, or an inline `ANDROID_ADB_SERVER_ADDRESS=HOST` / `ANDROID_ADB_SERVER_SOCKET=tcp:HOST:PORT`.
_TCP_RE = re.compile(r"tcp:([A-Za-z0-9._-]{1,255}):([0-9]{1,5})")       # the bracket form `tcp:[...]` is read by `_tcp_bracket_target`: whatever the brackets hold is the host
_ADB_SERVER_ENV = ("ANDROID_ADB_SERVER_ADDRESS=", "ANDROID_ADB_SERVER_SOCKET=", "ADB_SERVER_SOCKET=")      # the names adb's own binary holds: ANDROID_ADB_SERVER_ADDRESS, ADB_SERVER_SOCKET
_ADB_SERIAL_ENV = "ANDROID_SERIAL="                                                                              # a serial that holds a dot or a colon is a network device, as for `-s`


def _tcp_bracket_target(value: str) -> List[str]:
    """The target of a `tcp:[` value: everything up to the closing `]` is the host, whatever it holds (an IPv6 literal, a zone id such as `%eth0` or `%25eth0`, any other text), and
    `:PORT` follows it when the rest is a colon and digits. A value with no closing bracket is a target too: the text after `tcp:`. Not a bracket form: an empty list. Linear."""
    if not value.startswith("tcp:["):
        return []
    close = value.find("]", 5)
    if close < 0:
        return [value[4:]]
    rest = value[close + 1:]
    port = rest[1:] if rest.startswith(":") and rest[1:].isdigit() and rest[1:].isascii() else ""
    return [value[4:close + 1] + (":" + port if port else "")]


def adb_server_targets(arg: str) -> List[str]:
    """The `HOST:PORT` (or the host alone) of the adb server or device a command-line word names, else an empty list: a whole word `tcp:HOST:PORT`, the value of an inline
    `ADB_SERVER_SOCKET=` or `ANDROID_ADB_SERVER_SOCKET=` (`tcp:HOST:PORT`), of `ANDROID_ADB_SERVER_ADDRESS=` (a host) and of `ANDROID_SERIAL=` (when it holds a dot or a colon).
    Such a host is a bare name that the URL and IP-literal rules do not see."""
    for prefix in ("",) + _ADB_SERVER_ENV:
        if arg.startswith(prefix + "tcp:[") and not (prefix == "ANDROID_ADB_SERVER_ADDRESS="):
            return _tcp_bracket_target(arg[len(prefix):])      # any `tcp:[` value is a target, however long or odd
    if len(arg) > 300 or any(char.isspace() for char in arg):
        return []                                   # a longer text is read by `string_adb_targets`, word by word
    if arg.startswith(_ADB_SERIAL_ENV):
        serial = arg[len(_ADB_SERIAL_ENV):]
        return [serial] if "." in serial or ":" in serial else []
    value = arg
    for prefix in _ADB_SERVER_ENV:
        if arg.startswith(prefix):
            value = arg[len(prefix):]
            if prefix.endswith("ADDRESS=") and value:
                return [value]
            break
    match = _TCP_RE.fullmatch(value)
    return ["%s:%s" % (match.group(1), match.group(2))] if match is not None else []


_NUMBER_HOST_RE = re.compile(r"[0-9]{8,}|0[xX][0-9A-Fa-f]+")


def _host_like(word: str) -> bool:
    """Whether a word of prose reads like a host: it has a dot or a colon (a name with a domain, an IPv4 address, an IPv6 address, `HOST:PORT`), is `localhost`, or is a number of 8 or more
    digits or a `0x` word (the integer and hex spellings of an IPv4 address)."""
    return "." in word or ":" in word or word.lower() == "localhost" or _NUMBER_HOST_RE.fullmatch(word) is not None


def adb_option_targets(cmd: Sequence[str], prose: bool = False) -> List[Tuple[int, str]]:
    """The hosts an `adb` command line reaches, with the index of the word that holds each: every `-H` (also glued, `-HHOST`), the `tcp:HOST:PORT` of every `-L` (also glued),
    every `-s` serial that holds a dot or a colon (a network device: `HOST:PORT`), and the word after `connect`, `disconnect` and `pair`, whatever it starts with. The options are read
    as adb's `getopt_long` reads them (clusters such as `-dH HOST`, abbreviated long options). The scan of an `adb` word runs through the
    words after it up to the first device-side word (`shell`, `exec-out`, `exec-in`, `emu`, `logcat`; `tools.adb_region` has the rules: a value option consumes its value, whatever it is
    called, and a device-side word right after an option nobody listed ends nothing), so a value that spells a subcommand hides no later host. It never reads past the next `adb`
    word, plus one word. With `prose` (the text of a string argument) a `-H` value and a `connect`, `disconnect` or `pair` word count only when it reads like a host
    (`_host_like`: a dot, a colon, or `localhost`), so that `--title "adb connect flow"` names no host. Linear: each word is read once."""
    found: List[Tuple[int, str]] = []
    count = len(cmd)
    starts = [at for at, word in enumerate(cmd) if tools._base(word) == "adb"]
    for n, at in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else count
        words = cmd[at + 1:min(end + 1, count)]            # one word past the next `adb`: it may be the value of the last option, or the host of `connect`
        region = tools.adb_region(words)
        for index, option, value in region.options:
            found.extend((at + 1 + index, target) for target in _adb_option_value(option, value, prose))
        for index in region.network:
            if not prose or _host_like(words[index]):
                found.append((at + 1 + index, words[index]))
    return found


def _adb_option_value(option: str, value: str, prose: bool = False) -> List[str]:
    if option == "-L":
        return adb_server_targets(value)
    if len(value) > 300:
        return []
    if option == "-H" and value:
        return [value] if not prose or _host_like(value) else []
    if option == "-s" and ("." in value or ":" in value):
        return [value]
    return []


def string_adb_targets(arg: str) -> List[str]:
    """The hosts that the `adb` commands inside one string argument reach (`ssh host "adb -H evil.test devices"`): each command of the string
    (`tools.string_commands`) read like a command line, only a word that reads like a host counting (`adb_option_targets` with `prose`), and every word of it read as a possible
    adb server. Each host once, in the order found. Linear."""
    found: List[str] = []
    seen = set()
    for segment in tools.string_commands(arg):
        targets = [target for _index, target in adb_option_targets(segment, True)]
        for word in segment:
            targets.extend(adb_server_targets(word))
        for target in targets:
            if target not in seen:
                seen.add(target)
                found.append(target)
    return found


_ORIGIN_HEADER_RE = re.compile(r"Origin[ \t]*:[ \t]*[^\s'\",]*", re.IGNORECASE)
_HEADER_OPTIONS = ("-H", "--header")


def _origin_header_value(cmd: Sequence[str], index: int) -> bool:
    """Whether `cmd[index]` is exactly an `Origin: VALUE` header (the name in any case, spaces and tabs around the colon, a VALUE with no white space, quote or comma) given as the value of
    `-H` or `--header`: the next word of a separate `-H`, the rest of a glued `-HOrigin: ...`, or the rest of `--header=Origin: ...`. The origin is data the server receives, not an address
    the command contacts, so it names no target (a CORS check sends a foreign origin on purpose). Only this header: `Referer`, `Host`, `X-Forwarded-*` and every other header stay judged,
    and so does a value with a second URL in it."""
    arg = cmd[index]
    if index > 0 and cmd[index - 1] in _HEADER_OPTIONS:
        value = arg
    elif arg.startswith("-H"):
        value = arg[2:]
    elif arg.startswith("--header="):
        value = arg[len("--header="):]
    else:
        return False
    return _ORIGIN_HEADER_RE.fullmatch(value) is not None


def argv_targets(cmd: Sequence[str]) -> List[Tuple[int, str]]:
    """Every URL or IP literal the command line names, with the index of the argument that holds it.

    URLs: see `candidates`. IP literals: a whole argument, or the text after an `=`; only the last 64
    characters of an argument can hold one, so the check never slices per `=`."""
    found: List[Tuple[int, str]] = []
    seen = set()

    def add(index: int, piece: str) -> None:
        if piece and piece not in seen:
            seen.add(piece)
            found.append((index, piece))

    for index, piece in adb_option_targets(cmd):
        add(index, piece)
    for index, arg in enumerate(cmd):
        if _origin_header_value(cmd, index):
            continue
        lowered = arg.lower() if len(arg) > 3 and not arg.isalnum() else ""
        if lowered and ("adb" in lowered or "android_serial" in lowered):
            for target in string_adb_targets(arg):
                add(index, target)
        for candidate in candidates(arg):
            add(index, candidate)
        for server in adb_server_targets(arg):
            add(index, server)
        tail = arg[-_IP_LITERAL_CHARS:]
        if len(arg) <= _IP_LITERAL_CHARS and is_ip_literal(arg):
            add(index, arg)
        for position, char in enumerate(tail):
            if char == "=" and is_ip_literal(tail[position + 1:]):
                add(index, tail[position + 1:])
    return found


_HUMAN_ONLY = frozenset((("approve", "grant"), ("scope", "confirm")))   # only the human's own call may run these


def guard_recursion(cmd: Sequence[str]) -> bool:
    """Whether the wrapped command runs the guard itself, grants an approval or confirms the scope.

    True when a word, or a white-space-separated word inside an argument, has the basename `qa_guard.py`, or
    when the words `approve` `grant`, or `scope` `confirm`, follow each other. The second rule also catches a
    renamed copy of the guard. A wrapped guard call could write an approval or a confirmation the human never
    gave. Linear.
    """
    pieces = [w for arg in cmd for w in arg.split()]
    if any(tools._base(w) == "qa_guard.py" for w in list(cmd) + pieces):
        return True
    for words in (list(cmd), pieces):
        if any((a, b) in _HUMAN_ONLY for a, b in zip(words, words[1:])):
            return True
    return False
