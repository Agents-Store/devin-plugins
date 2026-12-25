r"""A strict YAML subset parser and writer for the human-written .deep-qa/scope.yml.

Standard library only. The parser accepts a small, fully specified subset and refuses
everything else with YamlSubsetError(message, line) naming the 1-based line, so a mistake
in a scope file fails closed instead of being half understood.

Accepted:
  * block mappings (`key: value`), block sequences (`- item`, also at the parent key's
    indentation), nested to any depth, spaces only
  * one-line flow sequences `[a, b]` and flow mappings `{k: v}` holding scalars only
  * double-quoted scalars (escapes \\ \" \/ \n \t \r \uXXXX) and single-quoted scalars ('')
  * plain scalars resolved as YAML 1.2 core: null/~/empty, lowercase true/false, ints, floats;
    everything else (yes, on, ...) is a string
  * `#` comments, one optional leading `---`
Refused: tabs in indentation, anchors, aliases, tags, block scalars, complex keys, multiple
documents, directives, duplicate keys, multi-line scalars, nested flow collections, a plain
scalar starting with `@` or a backtick.
"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, List, Optional, Tuple

__all__ = ["loads", "dumps", "YamlSubsetError"]


class YamlSubsetError(ValueError):
    """The text is not in the supported YAML subset. `line` is 1-based."""

    def __init__(self, message: str, line: int) -> None:
        super().__init__("line %d: %s" % (line, message))
        self.message = message
        self.line = line


_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)[ ]*:(?:[ ]+(.*))?$")
_INT_RE = re.compile(r"^[-+]?[0-9]+$")
_FLOAT_RE = re.compile(r"^[-+]?[0-9]+\.[0-9]+$")
_PLAIN_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_ESCAPES = {"\\": "\\", '"': '"', "/": "/", "n": "\n", "t": "\t", "r": "\r"}
_INDICATORS = {
    "&": "anchors (&) are not supported",
    "*": "aliases (*) are not supported",
    "!": "tags (!) are not supported",
    "|": "block scalars (|) are not supported",
    ">": "block scalars (>) are not supported",
    "@": "a plain scalar cannot start with '@'; quote it",
    "`": "a plain scalar cannot start with a backtick; quote it",
}


# ---------------------------------------------------------------- scalars

def _parse_quoted(text: str, pos: int, line: int) -> Tuple[str, int]:
    """Parse the quoted scalar starting at text[pos]; return (value, position after it)."""
    quote = text[pos]
    i = pos + 1
    out: List[str] = []
    n = len(text)
    while i < n:
        ch = text[i]
        if quote == "'":
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out), i + 1
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            return "".join(out), i + 1
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            break
        esc = text[i + 1]
        if esc in _ESCAPES:
            out.append(_ESCAPES[esc])
            i += 2
        elif esc == "u":
            digits = text[i + 2:i + 6]
            if len(digits) != 4 or not re.match(r"^[0-9A-Fa-f]{4}$", digits):
                raise YamlSubsetError("invalid \\u escape", line)
            code = int(digits, 16)
            if 0xD800 <= code <= 0xDFFF:
                raise YamlSubsetError("a \\u escape cannot be a surrogate", line)
            out.append(chr(code))
            i += 6
        else:
            raise YamlSubsetError("unsupported escape \\%s" % esc, line)
    raise YamlSubsetError("unterminated quoted scalar (multi-line scalars are not supported)", line)


def _resolve_plain(text: str, line: int) -> Any:
    if text in ("", "~", "null"):
        return None
    if text == "true":
        return True
    if text == "false":
        return False
    if _INT_RE.match(text):
        return int(text)
    if _FLOAT_RE.match(text):
        return float(text)
    return text


def _check_plain(text: str, line: int, flow: bool) -> None:
    first = text[:1]
    if first in _INDICATORS:
        raise YamlSubsetError(_INDICATORS[first], line)
    if text == "-" or text.startswith("- "):
        raise YamlSubsetError("a sequence entry is not allowed here", line)
    if ": " in text or text.endswith(":"):
        raise YamlSubsetError("a mapping value is not allowed here; quote the scalar", line)
    if flow and any(c in text for c in "[]{}"):
        raise YamlSubsetError("nested flow collections are not supported", line)


def _skip_spaces(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in " \t":
        pos += 1
    return pos


def _flow_token(text: str, pos: int, line: int, stop: str) -> Tuple[Any, int, bool]:
    """One scalar inside a flow collection. Returns (value, new position, was quoted)."""
    pos = _skip_spaces(text, pos)
    if pos >= len(text):
        raise YamlSubsetError("flow collection must close on the same line", line)
    if text[pos] in "\"'":
        value, pos = _parse_quoted(text, pos, line)
        return value, _skip_spaces(text, pos), True
    if text[pos] in "[{":
        raise YamlSubsetError("nested flow collections are not supported", line)
    start = pos
    while pos < len(text) and text[pos] not in stop:
        if text[pos] in "[{]}":
            raise YamlSubsetError("nested or unbalanced flow collection", line)
        pos += 1
    raw = text[start:pos].strip()
    return raw, pos, False


def _parse_flow(text: str, line: int) -> Any:
    opener = text[0]
    closer = "]" if opener == "[" else "}"
    pos = _skip_spaces(text, 1)
    seq: List[Any] = []
    mapping: dict = {}
    expect_item = True
    while True:
        pos = _skip_spaces(text, pos)
        if pos >= len(text):
            raise YamlSubsetError("flow collection must close on the same line", line)
        if text[pos] == closer:
            pos += 1
            break
        if not expect_item:
            raise YamlSubsetError("expected ',' or '%s' in flow collection" % closer, line)
        if opener == "[":
            raw, pos, quoted = _flow_token(text, pos, line, ",]}")
            if quoted:
                seq.append(raw)
            else:
                if raw == "":
                    raise YamlSubsetError("empty item in flow sequence", line)
                _check_plain(raw, line, True)
                seq.append(_resolve_plain(raw, line))
        else:
            key, pos, quoted = _flow_token(text, pos, line, ":,]}")
            if not quoted and not _PLAIN_KEY_RE.match(key):
                raise YamlSubsetError("invalid key in flow mapping", line)
            if pos >= len(text) or text[pos] != ":":
                raise YamlSubsetError("flow mapping entries must be 'key: value'", line)
            if key in mapping:
                raise YamlSubsetError("duplicate key '%s'" % key, line)
            raw, pos, vq = _flow_token(text, pos + 1, line, ",]}")
            if vq:
                mapping[key] = raw
            else:
                _check_plain(raw, line, True)
                mapping[key] = _resolve_plain(raw, line)
        pos = _skip_spaces(text, pos)
        if pos < len(text) and text[pos] == ",":
            pos += 1
            expect_item = True
        else:
            expect_item = False
    rest = text[pos:].strip()
    if rest and not rest.startswith("#"):
        raise YamlSubsetError("unexpected text after the flow collection", line)
    return seq if opener == "[" else mapping


def _parse_value(rest: str, line: int) -> Any:
    """Parse the value part after `key:` or `- `; `rest` is not empty and not a comment."""
    first = rest[0]
    if first in "\"'":
        value, pos = _parse_quoted(rest, 0, line)
        tail = rest[pos:]
        if tail.strip() and not (tail[0] in " \t" and tail.strip().startswith("#")):
            raise YamlSubsetError("unexpected text after the quoted scalar", line)
        return value
    if first in "[{":
        return _parse_flow(rest, line)
    if first in _INDICATORS:
        raise YamlSubsetError(_INDICATORS[first], line)
    cut = len(rest)
    for marker in (" #", "\t#"):
        found = rest.find(marker)
        if found != -1:
            cut = min(cut, found)
    plain = rest[:cut].strip()
    _check_plain(plain, line, False)
    return _resolve_plain(plain, line)


# ---------------------------------------------------------------- block structure

class _Line(object):
    __slots__ = ("no", "indent", "text")

    def __init__(self, no: int, indent: int, text: str) -> None:
        self.no = no
        self.indent = indent
        self.text = text


def _is_seq(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _split_key(text: str, line: int) -> Optional[Tuple[str, str]]:
    """Return (key, rest) when `text` is a mapping line, else None."""
    if text == "?" or text.startswith("? "):
        raise YamlSubsetError("complex keys (?) are not supported", line)
    if text[0] in "\"'":
        key, pos = _parse_quoted(text, 0, line)
        after = text[pos:].lstrip(" ")
        if not after.startswith(":"):
            return None
        rest = after[1:]
        if rest and rest[0] != " ":
            return None
    else:
        match = _KEY_RE.match(text)
        if match is None:
            return None
        key, rest = match.group(1), match.group(2) or ""
    rest = rest.strip()
    if rest.startswith("#"):
        rest = ""
    return key, rest


class _Parser(object):
    def __init__(self, lines: List[_Line]) -> None:
        self.lines = lines
        self.i = 0

    def _peek(self) -> Optional[_Line]:
        return self.lines[self.i] if self.i < len(self.lines) else None

    def _no_continuation(self, indent: int) -> None:
        nxt = self._peek()
        if nxt is not None and nxt.indent > indent:
            raise YamlSubsetError(
                "indented deeper than any open block (multi-line scalars are not supported)", nxt.no)

    def parse_block(self, nested: bool) -> Any:
        line = self.lines[self.i]
        if _is_seq(line.text):
            return self.parse_seq(line.indent)
        if _split_key(line.text, line.no) is not None:
            return self.parse_map(line.indent)
        value = _parse_value(line.text, line.no)  # raises the specific error for an indicator
        if not nested and line.text[0] in "[{":
            self.i += 1  # a one-line flow collection may be the whole document (`{}`, `[]`)
            return value
        if nested:
            raise YamlSubsetError("a plain scalar on its own line is not supported", line.no)
        raise YamlSubsetError("expected 'key: value' or '- item'", line.no)

    def _nested_or_empty(self, indent: int) -> Any:
        """Value of a key or bare `-` with nothing after it on its line."""
        nxt = self._peek()
        if nxt is not None and nxt.indent > indent:
            return self.parse_block(True)
        return None

    def parse_map(self, indent: int) -> dict:
        result: dict = {}
        while True:
            line = self._peek()
            if line is None or line.indent < indent:
                break
            if line.indent > indent:
                raise YamlSubsetError("inconsistent indentation", line.no)
            if _is_seq(line.text):
                raise YamlSubsetError("a sequence entry is not allowed inside a mapping", line.no)
            split = _split_key(line.text, line.no)
            if split is None:
                raise YamlSubsetError("expected 'key: value'", line.no)
            key, rest = split
            if key in result:
                raise YamlSubsetError("duplicate key '%s'" % key, line.no)
            self.i += 1
            if rest == "":
                nxt = self._peek()
                if nxt is not None and nxt.indent == indent and _is_seq(nxt.text):
                    result[key] = self.parse_seq(indent)
                else:
                    result[key] = self._nested_or_empty(indent)
            else:
                result[key] = _parse_value(rest, line.no)
                self._no_continuation(indent)
        return result

    def parse_seq(self, indent: int) -> list:
        result: list = []
        while True:
            line = self._peek()
            if line is None or line.indent != indent or not _is_seq(line.text):
                if line is not None and line.indent > indent:
                    raise YamlSubsetError("inconsistent indentation", line.no)
                break
            content = line.text[1:]
            stripped = content.lstrip(" ")
            if stripped.startswith("#"):
                stripped = ""
            if stripped == "":
                self.i += 1
                result.append(self._nested_or_empty(indent))
                continue
            offset = indent + 1 + (len(content) - len(content.lstrip(" ")))
            if _is_seq(stripped):
                raise YamlSubsetError("a nested sequence on the same line is not supported", line.no)
            if _split_key(stripped, line.no) is not None:
                line.indent = offset
                line.text = stripped
                result.append(self.parse_map(offset))
                continue
            self.i += 1
            result.append(_parse_value(stripped, line.no))
            self._no_continuation(indent)
        return result


def _content_lines(text: str) -> List[_Line]:
    if text.startswith("\ufeff"):
        text = text[1:]
    lines: List[_Line] = []
    seen_content = False
    for no, raw in enumerate(text.split("\n"), 1):
        if raw.endswith("\r"):
            raw = raw[:-1]
        if any(ord(c) < 0x20 and c != "\t" for c in raw):
            raise YamlSubsetError("control characters are not allowed", no)
        body = raw.lstrip(" \t")
        if body == "" or body.startswith("#"):
            continue
        lead = raw[:len(raw) - len(body)]
        if "\t" in lead:
            raise YamlSubsetError("tabs are not allowed in indentation", no)
        body = body.rstrip()
        indent = len(lead)
        if indent == 0:
            if body == "---" and not seen_content:
                seen_content = True
                continue
            if body == "---" or body.startswith("--- "):
                raise YamlSubsetError("multiple documents are not supported", no)
            if body == "..." or body.startswith("... "):
                raise YamlSubsetError("the document end marker (...) is not supported", no)
            if body.startswith("%"):
                raise YamlSubsetError("directives (%) are not supported", no)
        seen_content = True
        lines.append(_Line(no, indent, body))
    return lines


def loads(text: str) -> object:
    """Parse `text` in the supported subset. An empty document is None."""
    lines = _content_lines(text)
    if not lines:
        return None
    parser = _Parser(lines)
    try:
        value = parser.parse_block(False)
    except RecursionError:
        raise YamlSubsetError("nesting is too deep", lines[min(parser.i, len(lines) - 1)].no)
    leftover = parser._peek()
    if leftover is not None:
        raise YamlSubsetError("inconsistent indentation", leftover.no)
    return value


# ---------------------------------------------------------------- writer

_BOOLISH_RE = re.compile(r"^(yes|no|on|off|y|n|true|false|null)$", re.IGNORECASE)
_LEADING_INDICATORS = set("[]{}&*!|>'\"%@`#,?:-")


def _quote(value: str) -> str:
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or 0x7F <= code <= 0x9F or code in (0x2028, 0x2029):
            out.append("\\u%04x" % code)
        elif 0xD800 <= code <= 0xDFFF:
            raise ValueError("cannot write a lone surrogate")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


class ForcedQuotes(str):
    """A string that `dumps` always writes in double quotes, whatever its characters."""


class FlowMap(dict):
    """A mapping of scalars that `dumps` writes on one line as a value (`rate: {rps: 5, burst: 10}`), as a human writes it."""


def _needs_quotes(value: str, flow: bool) -> bool:
    if isinstance(value, ForcedQuotes):
        return True
    if value == "" or value != value.strip():
        return True
    if value[0] in _LEADING_INDICATORS or value.endswith(":"):
        return True
    if ": " in value or " #" in value or "\t#" in value:
        return True
    if _BOOLISH_RE.match(value) or value == "~":
        return True
    if _INT_RE.match(value) or _FLOAT_RE.match(value):
        return True
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or ord(c) in (0x2028, 0x2029) for c in value):
        return True
    if flow and any(c in value for c in "[]{},"):
        return True
    return False


def _scalar(value: Any, flow: bool) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("cannot write a non-finite float")
        text = format(Decimal(repr(value)), "f")
        return text if "." in text else text + ".0"
    if isinstance(value, str):
        return _quote(value) if _needs_quotes(value, flow) else value
    raise TypeError("cannot write %s" % type(value).__name__)


def _key(key: Any) -> str:
    if not isinstance(key, str):
        raise TypeError("mapping keys must be strings")
    return key if _PLAIN_KEY_RE.match(key) else _quote(key)


def _is_scalar(value: Any) -> bool:
    return not isinstance(value, (dict, list))


def _flow_list(items: list) -> str:
    return "[" + ", ".join(_scalar(item, True) for item in items) + "]"


def _block(value: Any, indent: int) -> List[str]:
    pad = " " * indent
    if isinstance(value, dict):
        lines: List[str] = []
        for key, item in value.items():
            head = pad + _key(key) + ":"
            if isinstance(item, FlowMap) and item and all(_is_scalar(x) for x in item.values()):
                lines.append(head + " {" + ", ".join("%s: %s" % (_key(k), _scalar(v, True)) for k, v in item.items()) + "}")
            elif isinstance(item, dict):
                if item:
                    lines.append(head)
                    lines.extend(_block(item, indent + 2))
                else:
                    lines.append(head + " {}")
            elif isinstance(item, list):
                if not item:
                    lines.append(head + " []")
                elif all(_is_scalar(x) for x in item):
                    lines.append(head + " " + _flow_list(item))
                else:
                    lines.append(head)
                    lines.extend(_block(item, indent + 2))
            else:
                lines.append(head + " " + _scalar(item, False))
        return lines
    lines = []
    for item in value:
        if isinstance(item, dict):
            if not item:
                lines.append(pad + "- {}")
                continue
            inner = _block(item, indent + 2)
            inner[0] = pad + "- " + inner[0][indent + 2:]
            lines.extend(inner)
        elif isinstance(item, list):
            if not item:
                lines.append(pad + "- []")
            elif all(_is_scalar(x) for x in item):
                lines.append(pad + "- " + _flow_list(item))
            else:
                lines.append(pad + "-")
                lines.extend(_block(item, indent + 2))
        else:
            lines.append(pad + "- " + _scalar(item, False))
    return lines


def dumps(data: object) -> str:
    """Write `data` (dicts, lists, scalars) in the subset `loads` reads back unchanged."""
    if isinstance(data, dict):
        if not data:
            return "{}\n"
        return "\n".join(_block(data, 0)) + "\n"
    if isinstance(data, list):
        if not data:
            return "[]\n"
        return "\n".join(_block(data, 0)) + "\n"
    raise TypeError("the top level must be a mapping or a sequence")
