"""The one terminal sanitizer: text that a target, a tool or a terminal produced, as text a reader and a model can safely see.

Everything a target prints is untrusted data (plan 5, rule R4): it can carry escape sequences that rewrite the screen, set the clipboard (OSC 52),
plant a link that shows one host and opens another (OSC 8), ask the terminal to answer on stdin, or hide characters (zero-width, bidi overrides, tag
characters). `clean(data)` reads bytes or text with a small ECMA-48 state machine (no regex over the whole stream) and returns text with every such
item REPLACED by a visible token, plus a count of what was there, so a reader sees that something was removed and a splitting trick cannot hide it.

- Bytes are decoded as UTF-8 with replacement BEFORE any JSON encoding (JSON escapes C0 but not C1). A raw byte 0x80-0x9F that is not part of valid UTF-8
  is read as the C1 control of the same value (so a raw 0x9B is a CSI), any other bad byte becomes U+FFFD.
- CSI (`ESC [` or C1 `0x9B`) with parameters, intermediates and a final byte; OSC (`ESC ]` or `0x9D`) to BEL or ST (`ESC \\` or `0x9C`); DCS, SOS, PM and APC to ST;
  two-character and `ESC <intermediates> <final>` sequences; every other C0 control but `\\n` and `\\t`; every raw C1 control. A sequence that is cut short by
  a control character or by the end of the text ends there. The rule for a sequence that is not closed:
  only a TERMINATED sequence (OSC: BEL or ST; DCS, SOS, PM, APC: ST) takes its body with it. One that is not terminated (end of text, `STRING_CAP`, another ESC, CAN or SUB)
  loses its INTRODUCER only: it is shown as a token that says `unterminated`, and the text behind it stays, sanitized like any other text. No terminal-active byte reaches the
  output either way, and a stray C1 byte of CP1252 output or an introducer that never closes cannot swallow the evidence behind it. An unterminated OSC 52 is counted, but its
  hash (`osc52_sha256`) covers only the payload inside the first 96 characters of its body (`UNTERMINATED_LOOK`); the rest of the payload stays visible as plain text.
- Numbers are compared as numbers, as xterm-family terminals read them: `ESC ] 052 ; c ; ...` is OSC 52, `ESC [ 06 n` is `ESC [ 6 n`, `ESC [ ? 01049 h` is the alternate screen.
  A parameter is read as a number when it is at most 16 digits long and its value has at most 4 digits (`MAX_PARAM`); anything longer matches nothing (`other_escape`).
- Tokens: `<ESC>`, `<OSC52 len=N>`, `<OSC52 query>`, `<OSC8 host=H>`, `<OSC0 len=N>`, `<DCS len=N>`, `<C1 9B>`, `<BEL>`, `<C0 08>`, `\\r` (a CR that is not
  followed by LF), `<U+202E>` (a format, zero-width, bidi, tag or variation-selector character). With `tokens=False` nothing is put in their place (the
  text a reader sees, `visible`); the counts are the same.
- `counts` always holds every key of `COUNT_KEYS`: how many of each thing were found. OSC 52 payloads are hashed (`Cleaned.osc52_sha256`), never kept.
- `raw_sha256` is the hash of the raw input (all of it, also what `limit` cut off).

`quarantine(folder, name, data)` is where raw bytes may go: a mode-0600 file in a mode-0700 folder, never printed.

Standard library only; no subprocess, no network; the only write is the quarantine file.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import codecs
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple, Union
from urllib.parse import urlsplit

COUNT_KEYS = ("osc52_write", "osc52_query", "osc8", "osc8_foreign", "title_set", "title_query", "csi_query", "c1", "bell", "alt_screen",
              "other_escape", "cr", "hidden_format")
DEFAULT_LIMIT = 1_048_576
STRING_CAP = 65536                     # an OSC or a DCS/SOS/PM/APC string that is not terminated within this many characters ends there
UNTERMINATED_LOOK = 96                  # the part of the body of an unterminated sequence that is read
MAX_PARAM = 9999                       # the largest value of a CSI parameter or an OSC number that is compared (4 digits)
TOKEN_FIELD = 80                       # a host or a scheme shown inside a token
LINK_TEXT_CHARS = 2048                 # the part of an OSC 8 link's text that is compared with its host
URI_CHARS = 4096                       # the part of an OSC 8 URI that is read
RAW_LIMIT = 64 * 1024 ** 2             # the most `quarantine` writes

# Characters that are shown as `<U+XXXX>` (and counted as `hidden_format`): the format characters (category Cf: soft hyphen, zero-width, bidi marks and overrides,
# word joiner, BOM, invisible operators, the Arabic number signs and many more), the tag characters, the invisible fillers, the variation selectors and lone surrogates.
# `tests/test_termtext.py` checks that every Cf code point of the running Python is inside these ranges.
HIDDEN_RANGES: Tuple[Tuple[int, int], ...] = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x0600, 0x0605), (0x061C, 0x061C), (0x06DD, 0x06DD), (0x070F, 0x070F), (0x0890, 0x0891), (0x08E2, 0x08E2),
    (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xD800, 0xDFFF),
    (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF9, 0xFFFB), (0x110BD, 0x110BD), (0x110CD, 0x110CD), (0x13430, 0x1343F),
    (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE007F), (0xE0100, 0xE01EF))


def is_hidden(char: str) -> bool:
    code = ord(char)
    return any(low <= code <= high for low, high in HIDDEN_RANGES)


def _class(ranges: Iterable[Tuple[int, int]]) -> str:
    return "".join("\\U%08x-\\U%08x" % (low, high) if low != high else "\\U%08x" % low for low, high in ranges)


# What the scanner stops at: C0 controls but TAB and LF, DEL, the C1 controls and the hidden characters. Everything between two of these is plain text and is copied whole.
_SPECIAL = re.compile("[\\x00-\\x08\\x0b-\\x1f\\x7f-\\x9f" + _class(HIDDEN_RANGES) + "]")
_OSC_END = re.compile("[\\x07\\x18\\x1a\\x1b\\x9c]")
_STRING_END = re.compile("[\\x18\\x1a\\x1b\\x9c]")
_CSI_PARAMS = re.compile(r"[0-?]*")
_CSI_INTER = re.compile(r"[ -/]*")
_NUMBER_LIST = re.compile(r"\d{1,6}(?:;\d{1,6})*")
_FIELD_UNSAFE = re.compile(r"[^A-Za-z0-9.:_\[\]-]")
_WORD_SPLIT = re.compile(r"[^A-Za-z0-9.:/_@-]+")
_ALT_SCREEN = frozenset(("47", "1047", "1049"))
_REPORT_T = frozenset(("11", "13", "14", "15", "16", "18", "19"))
_QUERY_OSC = frozenset(("4", "5", "10", "11", "12", "13", "14", "15", "16", "17", "18", "19", "104", "110", "111", "112"))
_C1_INTRODUCERS = {"\x90": "DCS", "\x98": "SOS", "\x9e": "PM", "\x9f": "APC"}
_ESC_STRINGS = {"P": "DCS", "X": "SOS", "^": "PM", "_": "APC"}


def _norm(piece: str) -> str:
    """One numeric parameter as xterm-family terminals read it: `052` is `52`. A run of digits is read as a number when it is at most 16 characters long and its value
    has at most 4 digits (`MAX_PARAM`); anything else is returned as it is, and so matches nothing."""
    if piece.isascii() and piece.isdigit() and len(piece) <= 16:
        value = int(piece)
        if value <= MAX_PARAM:
            return str(value)
    return piece


def _c1_error(exc: UnicodeError) -> Tuple[str, int]:
    """The decoder's answer to bytes that are not UTF-8: a byte 0x80-0x9F is the C1 control of that value, any other byte is U+FFFD."""
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    return "".join(chr(b) if 0x80 <= b <= 0x9F else "�" for b in exc.object[exc.start:exc.end]), exc.end


codecs.register_error("deepqa-termtext-c1", _c1_error)


@dataclass(frozen=True)
class Cleaned:
    text: str
    counts: Dict[str, int]
    raw_sha256: str
    osc52_sha256: Tuple[str, ...] = ()       # the first 16 hex digits of the sha256 of each OSC 52 payload
    truncated: bool = False                  # the input was longer than `limit`


def _field(value: str) -> str:
    """A host or scheme as it may appear inside a token: letters, digits and `. : _ [ ] -`; anything else is a `?`."""
    return _FIELD_UNSAFE.sub("?", value)[:TOKEN_FIELD] or "-"


def _hostlike(word: str) -> Optional[str]:
    """The host of a word of a link's text that looks like a URL or a host name (`a.example`, `https://a.example/x`), else None."""
    rest = word.split("://", 1)[1] if "://" in word else word
    host = rest.split("/", 1)[0].rsplit("@", 1)[-1].split(":", 1)[0].lower().strip(".")
    labels = host.split(".")
    if len(labels) < 2 or not all(labels) or not labels[-1].isalpha() or len(labels[-1]) < 2:
        return None
    return host


def _foreign(uri: str, shown: str) -> bool:
    """Whether an OSC 8 link is not what it looks like: its scheme is not http or https, it has no host, or the text that it shows names another host."""
    try:
        parts = urlsplit(uri[:URI_CHARS])
        host = (parts.hostname or "").lower()
    except ValueError:
        return True
    if parts.scheme.lower() not in ("http", "https") or not host:
        return True
    named = {h[4:] if h.startswith("www.") else h for h in (_hostlike(w) for w in _WORD_SPLIT.split(shown)) if h}
    return bool(named) and (host[4:] if host.startswith("www.") else host) not in named


class _Scan:
    def __init__(self, text: str, tokens: bool) -> None:
        self.text = text
        self.n = len(text)
        self.tokens = tokens
        self.out: List[str] = []
        self.counts: Dict[str, int] = dict.fromkeys(COUNT_KEYS, 0)
        self.hashes: List[str] = []
        self.dead: Dict["re.Pattern[str]", Tuple[int, int]] = {}      # the window of the text that was searched for a terminator without a hit
        self.link: Optional[Tuple[str, int]] = None      # an open OSC 8 link: its URI and the index in `out` where its text starts

    def tok(self, token: str) -> None:
        if self.tokens:
            self.out.append(token)

    def run(self) -> str:
        text, n, out = self.text, self.n, self.out
        pos = 0
        while pos < n:
            found = _SPECIAL.search(text, pos)
            if found is None:
                out.append(text[pos:])
                break
            at = found.start()
            if at > pos:
                out.append(text[pos:at])
            char = text[at]
            pos = at + 1
            if char == "\x1b":
                pos = self.escape(pos)
            elif char == "\r":
                lone = text[pos:pos + 1] != "\n"
                if lone:
                    self.counts["cr"] += 1
                out.append(("\\r" if lone else "") if self.tokens else "\r")
            elif char == "\x07":
                self.counts["bell"] += 1
                self.tok("<BEL>")
            elif char < "\x20" or char == "\x7f":
                self.counts["other_escape"] += 1
                self.tok("<C0 %02X>" % ord(char))
            elif "\x80" <= char <= "\x9f":
                self.counts["c1"] += 1
                if char == "\x9b":
                    pos = self.csi(pos, "\x9b")
                elif char == "\x9d":
                    pos = self.osc(pos, "\x9d")
                elif char in _C1_INTRODUCERS:
                    pos = self.string(pos, _C1_INTRODUCERS[char], char)
                else:
                    self.tok("<C1 %02X>" % ord(char))
            else:
                self.counts["hidden_format"] += 1
                self.tok("<U+%04X>" % ord(char))
        self.close_link()
        return "".join(out)

    # ---- escape sequences
    def escape(self, pos: int) -> int:
        """`pos` is just after an ESC; returns the position after the sequence."""
        text, n = self.text, self.n
        nxt = text[pos:pos + 1]
        if nxt == "[":
            return self.csi(pos + 1, None)
        if nxt == "]":
            return self.osc(pos + 1, None)
        if nxt in _ESC_STRINGS and nxt:
            return self.string(pos + 1, _ESC_STRINGS[nxt], None)
        self.counts["other_escape"] += 1
        self.tok("<ESC>")
        if not nxt:
            return pos
        end = _CSI_INTER.match(text, pos).end()          # nF sequences: intermediates (0x20-0x2F), then a final byte 0x30-0x7E
        if end < n and "0" <= text[end] <= "~":
            return end + 1
        return end

    def csi(self, pos: int, via_c1: Optional[str]) -> int:
        text, n = self.text, self.n
        params_end = _CSI_PARAMS.match(text, pos).end()
        inter_end = _CSI_INTER.match(text, params_end).end()
        final = text[inter_end] if inter_end < n and "@" <= text[inter_end] <= "~" else ""
        end = inter_end + 1 if final else inter_end
        params, inter = text[pos:params_end][:64], text[params_end:inter_end][:8]
        counts = self.counts
        lead = params[:1] if params[:1] in ("?", ">", "=", "<") else ""
        numbers = [_norm(piece) for piece in params[len(lead):].split(";")]            # `ESC [ 06 n` is `ESC [ 6 n` (numbers are compared as numbers)
        first = numbers[0]
        compared = lead + ";".join(numbers)
        if final in ("h", "l") and not inter and lead == "?" and _ALT_SCREEN & set(numbers):
            counts["alt_screen"] += 1
        elif final == "t" and not inter and first in ("20", "21"):
            counts["title_query"] += 1
        elif (final == "n" and not inter and (compared in ("5", "6") or lead == "?")) or \
                (final == "c" and not inter and (not params or compared[0] in "0>=")) or \
                (final == "t" and not inter and first in _REPORT_T) or (final == "p" and inter == "$"):
            counts["csi_query"] += 1
        elif not (final == "m" and not inter and (not params or _NUMBER_LIST.fullmatch(params))):          # colours and styles are not counted
            counts["other_escape"] += 1
        self.tok("<C1 9B>" if via_c1 else "<ESC>")
        return end

    def terminator(self, pos: int, pattern: "re.Pattern[str]") -> Tuple[int, int, bool]:
        """`(end of the body, position after the terminator, terminated)` of an OSC or string that starts at `pos`. Only BEL (an OSC) and ST (`ESC \\` or `0x9C`) terminate:
        a sequence that is cut by another ESC, CAN or SUB, or that is not closed within `STRING_CAP` characters, is NOT terminated, and the caller removes its introducer only
        (the text behind it stays, sanitized like any other text: an introducer that never closes cannot swallow the evidence behind it). A window already searched
        without a hit is not searched again, so a stream of introducers costs linear time."""
        limit = min(self.n, pos + STRING_CAP)
        known = self.dead.get(pattern)
        inside = known is not None and known[0] <= pos < known[1]
        start = known[1] if inside else pos
        found = pattern.search(self.text, start, limit) if start < limit else None
        if found is None:
            self.dead[pattern] = (known[0] if inside else pos, limit)
            return limit, pos, False
        at = found.start()
        char = self.text[at]
        if char == "\x1b" and self.text[at + 1:at + 2] == "\\":
            return at, at + 2, True
        if char == "\x9c":
            self.counts["c1"] += 1
            return at, at + 1, True
        if char == "\x07":
            return at, at + 1, True
        self.dead[pattern] = (known[0] if inside else pos, at)                  # another ESC, CAN or SUB: no terminator before it, for any introducer in between
        return at, pos, False

    def osc(self, pos: int, via_c1: Optional[str]) -> int:
        body_end, end, done = self.terminator(pos, _OSC_END)
        body = self.text[pos:body_end if done else min(body_end, pos + UNTERMINATED_LOOK)]
        size = body_end - pos
        fields = body.split(";", 2)
        number = _norm(fields[0]) if fields[0].isdigit() and _norm(fields[0]).isdigit() else ""
        counts = self.counts
        note = "" if done else " unterminated"
        prefix = "<C1 9D>" if via_c1 else ""
        if number == "52":
            payload = fields[2] if len(fields) > 2 else ""
            if payload == "?":
                counts["osc52_query"] += 1
                self.tok("%s<OSC52 query%s>" % (prefix, note))
            else:
                counts["osc52_write"] += 1
                self.hashes.append(hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:16])
                head = len(fields[0]) + len(fields[1]) + 2 if len(fields) > 1 else size
                self.tok("%s<OSC52 len=%d%s>" % (prefix, len(payload) if done else max(0, size - head), note))
        elif number == "8":
            if done:
                self.hyperlink(fields, prefix, note)
            else:
                counts["osc8"] += 1
                counts["osc8_foreign"] += 1
                self.tok("%s<OSC8 unterminated>" % prefix)
        else:
            if number in ("0", "1", "2"):
                counts["title_set"] += 1
            elif number in _QUERY_OSC and body.endswith(";?"):
                counts["csi_query"] += 1
            else:
                counts["other_escape"] += 1
            self.tok("%s<OSC%s len=%d%s>" % (prefix, number, size, note))
        return end

    def hyperlink(self, fields: List[str], prefix: str, note: str) -> None:
        uri = fields[2] if len(fields) > 2 else ""
        self.close_link()
        if not uri:
            self.tok("%s<OSC8 end>" % prefix)
            return
        self.counts["osc8"] += 1
        try:
            parts = urlsplit(uri[:URI_CHARS])
            host, scheme = (parts.hostname or "-"), parts.scheme.lower()
        except ValueError:
            host, scheme = "?", "?"
        shown = "host=%s" % _field(host) if scheme in ("http", "https") else "scheme=%s host=%s" % (_field(scheme), _field(host))
        self.tok("%s<OSC8 %s%s>" % (prefix, shown, note))
        self.link = (uri, len(self.out))

    def close_link(self) -> None:
        if self.link is None:
            return
        uri, start = self.link
        self.link = None
        seen: List[str] = []
        size = 0
        for piece in self.out[start:]:
            seen.append(piece)
            size += len(piece)
            if size >= LINK_TEXT_CHARS:
                break
        if _foreign(uri, "".join(seen)[:LINK_TEXT_CHARS]):
            self.counts["osc8_foreign"] += 1

    def string(self, pos: int, name: str, via_c1: Optional[str]) -> int:
        body_end, end, done = self.terminator(pos, _STRING_END)
        body = self.text[pos:body_end if done else min(body_end, pos + UNTERMINATED_LOOK)]
        if name == "DCS" and "$q" in body[:16]:
            self.counts["csi_query"] += 1
        else:
            self.counts["other_escape"] += 1
        self.tok("%s<%s len=%d%s>" % ("<C1 %02X>" % ord(via_c1) if via_c1 else "", name, body_end - pos, "" if done else " unterminated"))
        return end


def _decode(data: Union[bytes, bytearray, memoryview, str]) -> Tuple[str, bytes]:
    if isinstance(data, str):
        return data, data.encode("utf-8", "surrogatepass")
    raw = bytes(data)
    return raw.decode("utf-8", "deepqa-termtext-c1"), raw


def _joined(data: object) -> Union[bytes, str]:
    if isinstance(data, (bytes, bytearray, memoryview, str)):
        return data
    parts = list(data)                                       # type: ignore[call-overload]
    if all(isinstance(p, str) for p in parts):
        return "".join(parts)
    return b"".join(p.encode("utf-8", "surrogatepass") if isinstance(p, str) else bytes(p) for p in parts)


def clean(data: Union[bytes, str, Iterable[Union[bytes, str]]], *, limit: int = DEFAULT_LIMIT, tokens: bool = True) -> Cleaned:
    """`data` (bytes, text, or an iterable of chunks that are joined before reading: a sequence split across chunks is still one sequence) as safe text.

    Chunks that are cleaned one by one are each safe (no terminal-active byte survives in any of them) but their counts are wrong, because a sequence cut in two is two
    fragments: a caller that wants the counts joins its chunks first, or passes the iterable here.

    At most `limit` bytes (text: characters) are read; the rest is cut and `truncated` is set (with `tokens`, a `<TRUNCATED n>` token ends the text). Bytes are decoded
    as UTF-8; a raw 0x80-0x9F byte is the C1 control of that value. `tokens=False` leaves nothing in place of a removed item, and keeps `\\r`, `\\n` and `\\t`."""
    whole = _joined(data)
    if isinstance(whole, str):
        text, raw = whole[:limit], whole.encode("utf-8", "surrogatepass")
        cut = len(whole) - len(text)
    else:
        raw = bytes(whole)
        text, _ = _decode(raw[:limit])
        cut = max(0, len(raw) - limit)
    scan = _Scan(text, tokens)
    shown = scan.run()
    if cut and tokens:
        shown += "<TRUNCATED %d>" % cut
    return Cleaned(shown, scan.counts, hashlib.sha256(raw).hexdigest(), tuple(scan.hashes), bool(cut))


def visible(text: object) -> str:
    """`text` as a reader sees it: every escape sequence, control and format character removed (nothing put in its place), `\\n`, `\\r` and `\\t` kept. Not cut. Masking
    runs on THIS text, never on the raw one: a credential that an escape sequence or a zero-width character splits would otherwise pass the mask and re-form when
    they are removed afterwards."""
    shown = text if isinstance(text, str) else str(text)
    if _SPECIAL.search(shown) is None:
        return shown
    scan = _Scan(shown, False)
    return scan.run()


def quarantine(folder: Path, name: str, data: bytes) -> Path:
    """Write the raw bytes `data` to `folder/<name>` (the name reduced to letters, digits and `._-`), mode 0600, in a folder of mode 0700; return the path.

    The file is written under a temporary name and renamed over `name`, so a link planted at `name` is replaced, never followed. The bytes are never printed or decoded here."""
    raw = bytes(data)
    if len(raw) > RAW_LIMIT:
        raise ValueError("a raw capture of more than %d bytes is not kept" % RAW_LIMIT)
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:100].lstrip(".") or "raw"
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = folder / safe
    fd, tmp = tempfile.mkstemp(prefix=safe + ".", suffix=".tmp", dir=str(folder))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, str(target))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


MAX_RESERVED = 1_000_000               # the most numbers `quarantine_next` tries


def quarantine_next(folder: Path, template: str, data: bytes, start: int = 1) -> Tuple[int, Path]:
    """`quarantine` under a NUMBER that this call reserved: `template` holds one `%d` (`"%d.raw"`), and the first number from `start` whose file does not exist yet is taken with
    `O_CREAT|O_EXCL|O_NOFOLLOW` (a link or a file of an earlier process at a name counts as taken), so that two processes, and two runs of one command, never write over each other's raw file.
    Returns `(number, path)`. A counter that restarts in every process is only the `start` hint. ValueError for a template without exactly one `%d`, and for a capture over `RAW_LIMIT`."""
    if not isinstance(template, str) or template.count("%d") != 1 or template.replace("%d", "", 1).count("%") != 0:
        raise ValueError("a template holds one %d")
    raw = bytes(data)
    if len(raw) > RAW_LIMIT:
        raise ValueError("a raw capture of more than %d bytes is not kept" % RAW_LIMIT)
    folder = Path(folder)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    number = max(1, int(start))
    for _try in range(MAX_RESERVED):
        name = re.sub(r"[^A-Za-z0-9._-]", "_", template % number)[:100].lstrip(".") or "raw"
        try:
            os.close(os.open(str(folder / name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600))
        except FileExistsError:
            number += 1
            continue
        return number, quarantine(folder, name, raw)                  # the reserved empty file is replaced by the full one, atomically
    raise ValueError("no free number for a raw capture")


__all__ = ["COUNT_KEYS", "Cleaned", "clean", "visible", "quarantine", "quarantine_next", "is_hidden", "HIDDEN_RANGES", "codecs"]
