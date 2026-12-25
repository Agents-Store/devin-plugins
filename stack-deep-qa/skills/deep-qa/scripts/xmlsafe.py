"""Bounded XML reading for files that a tool or a project wrote: a JUnit report, an Android manifest, a `uiautomator dump`.

The standard library parses it, and only after the text is known to hold no `<!DOCTYPE` and no `<!ENTITY` outside a comment, a CDATA section or a processing instruction: with no document type declaration
there is no entity to expand and no external subset to fetch. The document is fed to the parser a block at a time, so one that breaks a limit
(nesting deeper than `max_depth`, more than `max_elements` elements) is dropped at the block that shows it, not after it was built. The XML
declaration is cut off first, because the parser takes text, not bytes, and refuses text that names an encoding.

`events` is the one reader; `parse` builds on it and returns the root element for a caller that wants the tree. `XmlRefused` (a ValueError) is
the only exception a bad document raises. The caller reads the file itself (a regular file, no link, bounded size) and passes the text.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import re
import xml.etree.ElementTree as ET
from typing import Iterator, Tuple

DOCTYPE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)", re.I)
DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")
BLOCK = 1 << 16


class XmlRefused(ValueError):
    """A document that is not read: a document type declaration, too deep, too many elements, or not XML."""


_SKIPPED = (("<!--", "-->"), ("<![CDATA[", "]]>"), ("<?", "?>"))


def has_declaration(text: str) -> bool:
    """Whether `text` holds a `<!DOCTYPE` or `<!ENTITY` outside a comment, a CDATA section and a processing instruction. The text is read left to right the way a parser reads it: those three are
    skipped whole, so a declaration that stands inside one of them is text (a failing test's own message can hold one); the first declaration outside them is found. A comment, section or
    instruction that never ends ends the search (the parser refuses such a document as not XML). Linear: every search moves past what it skipped."""
    at, end = 0, len(text)
    while at < end:
        found = text.find("<", at)
        if found < 0:
            return False
        for opening, closing in _SKIPPED:
            if text.startswith(opening, found):
                stop = text.find(closing, found + len(opening))
                if stop < 0:
                    return False
                at = stop + len(closing)
                break
        else:
            if DOCTYPE.match(text, found):
                return True
            at = found + 1
    return False


def events(text: str, *, max_depth: int, max_elements: int) -> Iterator[Tuple[str, ET.Element, int]]:
    """`(event, element, depth)` for every `start` and `end` of the document, `depth` counting the open elements around it (the root has 0).
    XmlRefused for everything the module docstring lists, raised from the iteration."""
    if has_declaration(text):
        raise XmlRefused("a document type declaration is never read")
    parser = ET.XMLPullParser(events=("start", "end"))
    text = DECLARATION.sub("", text, count=1)
    depth = elements = 0
    try:
        for offset in list(range(0, len(text), BLOCK)) + [None]:         # every block, then the end of the document: a truncated one is not XML
            if offset is not None:
                parser.feed(text[offset:offset + BLOCK])
            else:
                parser.close()
            for event, element in parser.read_events():
                if event == "start":
                    elements += 1
                    if depth >= max_depth or elements > max_elements:
                        raise XmlRefused("nested too deeply or too many elements")
                    yield event, element, depth
                    depth += 1
                else:
                    depth -= 1
                    yield event, element, depth
    except ET.ParseError:
        raise XmlRefused("not XML") from None


def parse(text: str, *, max_depth: int, max_elements: int) -> ET.Element:
    """The root element of the document, its tree complete. XmlRefused as `events` raises it, and for a text with no element."""
    root = None
    for _event, element, _depth in events(text, max_depth=max_depth, max_elements=max_elements):
        if root is None:
            root = element
    if root is None:
        raise XmlRefused("not XML")
    return root


def local(tag: object) -> str:
    """The tag of an element without its namespace, `""` for a comment or an instruction."""
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""
