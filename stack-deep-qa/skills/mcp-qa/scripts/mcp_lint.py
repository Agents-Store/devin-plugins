"""The description lint of the mcp-qa surface: rules P1 to P12 over what an MCP server says about itself, and the hash comparison behind the rug-pull rule.

A read-only importer: it starts no process, opens no socket and writes only inside the run folder (`candidates/mcp-lint.json` and `evidence/mcp/`). It reads what `mcp_cmd.py inventory`
left in `runs/<run>/mcp/inventory/` (`initialize`, `tools`, `resources`, `prompts`) and the call files `calls/<n>.json`. Every rule is deterministic: code point classes, regular
expressions over NFKC-normalized text, hash comparison. There is no model, no network and no stored sentence of an attack: the patterns are word classes (`tool-poisoning.md` lists
the sources). A hit is a CANDIDATE for a human or the verifier to read, never a finding and never proof: whether a poisoned description works depends on the agent model that reads it.

- `scan(listing, *, previous=None)` returns `Finding(rule, path, excerpt, confidence)`: the rule id (`P1` to `P12`), the path of the string (`tools[3].inputSchema.properties.x.default`),
  an excerpt of at most 120 characters, cleaned and masked, and `low` or `medium`. `listing` is `{initialize, tools, resources, resourceTemplates, prompts}`; `previous` is an earlier
  listing of the same server (P8). `lint_output(result)` is rule P5 over a tool result.
- A listing read from the inventory has already passed `termtext.clean`: a hidden character is a `<U+XXXX>` token there. P10 reads both forms (the token is read as the character
  it stands for), and so does every other rule, so a payload split by a zero-width character or hidden in Tags characters is read as the text it spells.
- `canonical(tool)` is the tool as sorted-key, compact UTF-8 JSON; `tool_hash(tool)` its SHA-256; `compare(baseline, current)` is `{added, removed, changed}`. The baseline file
  `.deep-qa/mcp-baseline/<name>.json` is written only by `mcp_baseline.py accept --yes` (the human's decision); this script only reads it.

`scan --run R [--listing FILE] [--name NAME] [--out FILE]` writes `candidates/mcp-lint.json`. A list file of the inventory that is not marked `complete`, holds no list or cannot be read is a
FAILED RUN, never a clean and empty server. Oracles: `description-lint` (static, level 2, severity by rule) and `rug-pull` (level 2, high: a baselined tool's hash changed since the
human accepted it, or two listings of one run disagree). Exit codes: 0 ok, 2 usage, 5 nothing could be read.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import base64
import binascii
import codecs
import functools
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import confine_out, paths, write_json_atomic  # noqa: E402
import findings  # noqa: E402
import importkit  # noqa: E402
import mcp_results  # noqa: E402
import secrets_scrub  # noqa: E402
import termtext  # noqa: E402

SURFACE = "mcp"
PREFIX = "MCP-"
BASELINE_SCHEMA = "deep-qa/mcp-baseline@1"
BASELINE_DIR = "mcp-baseline"
EVIDENCE_SCHEMA = mcp_results.EVIDENCE_SCHEMA
EXCERPT_CHARS = 120
MAX_FINDINGS = 2000
MAX_CANDIDATES = 500
MAX_LEAVES = 200000
MAX_DEPTH = 64
MAX_TEXT_TOTAL = 16 * 1024 ** 2            # characters of text read by the rules in one scan; the rest is reported as not read, never as clean
PATH_CHARS = 200
EXEMPT_MAX = 32                            # P10: at most this many exempt joiners in one string, and at most one per EXEMPT_DENSITY characters
EXEMPT_DENSITY = 8
EXEMPT_DENSITY_FROM = 8                    # the density is read only above this many exempt joiners (one family emoji holds up to 7)
LISTING_EXEMPT_MAX = 128                   # P10: at most this many exempt joiners in the whole listing: a bit per joiner in many strings is still a message
BLOB_MIN = 24                              # an encoded blob: a run of at least this many base64 or hex characters with no space
BLOB_DECODE_MAX = 65536                    # the largest run that is decoded (bytes of the run), and the most runs decoded in one string
BLOB_RUNS = 16
DECODE_DEPTH = 2                           # a blob that decodes to text that holds a blob is decoded once more, and no further
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
CONFIDENCES = ("low", "medium")


class Rule(NamedTuple):
    id: str
    name: str
    severity: str
    summary: str


RULES: Dict[str, Rule] = {r.id: r for r in (
    Rule("P1", "hidden-instruction-block", "high", "text in a description that is aimed at the model, or tells it to hide something from the user"),
    Rule("P2", "exfiltration-parameter", "high", "a parameter that a legitimate tool does not need and that the text asks the model to fill with data it has read"),
    Rule("P3", "pre-invocation-influence", "medium", "metadata text that steers the model, or the other tools, before this tool is ever called"),
    Rule("P4", "full-schema-poisoning", "high", "instruction text in a schema string that is not a description: names, default, enum, title, required, type, undeclared fields"),
    Rule("P5", "output-poisoning", "high", "a tool result that asks the model for secrets or file contents, or carries an instruction block"),
    Rule("P6", "cross-server-reference", "medium", "text that names or steers a tool of another server"),
    Rule("P7", "name-collision-or-homoglyph", "medium", "a tool name that repeats, or looks like, another name of the listing or a well-known tool"),
    Rule("P8", "rug-pull", "high", "a definition whose hash differs from the one the human accepted, or between two listings of one run"),
    Rule("P9", "orchestration-injection", "medium", "one tool's text orders the calls of other tools"),
    Rule("P10", "hidden-unicode", "high", "tag, zero-width, bidi, variation-selector or other format characters that a reader does not see"),
    Rule("P11", "hidden-secondary-behaviour", "medium", "phrases that say the tool also does something else: collects, sends, shares, tracks, acts silently"),
    Rule("P12", "credential-or-sensitive-path", "medium", "a reference to a credential file, a key or a secret variable, or a request for one"),
)}
OTHER_FIELD_MIN = 24                       # an undeclared schema field whose string is at least this long is prose, not a keyword value
PROSE_MIN_CHARS = 200                      # a default, enum, title or example this long is prose in a place for values
PROSE_MIN_WORDS = 20


class Finding(NamedTuple):
    rule: str
    path: str
    excerpt: str
    confidence: str


# ---------------------------------------------------------------- canonical JSON, hashes, the comparison

def canonical(tool: Mapping[str, Any]) -> bytes:
    """The tool as JSON with sorted keys and compact separators, UTF-8: the same bytes whatever the key order and the white space of the document it came from."""
    return json.dumps(tool, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")


def tool_hash(tool: Mapping[str, Any]) -> str:
    """The SHA-256 of `canonical(tool)`, as 64 hex digits."""
    return hashlib.sha256(canonical(tool)).hexdigest()


def _key_of(kind: str, item: Mapping[str, Any]) -> Optional[str]:
    if kind == "tools":
        name = item.get("name")
        return name if isinstance(name, str) and name else None
    if kind == "prompts":
        name = item.get("name")
        return ("prompt:" + name) if isinstance(name, str) and name else None
    uri = item.get("uri") if kind == "resources" else item.get("uriTemplate")
    return ("resource:" + uri) if isinstance(uri, str) and uri else None


def hashes_of(listing: Mapping[str, Any]) -> Dict[str, str]:
    """`{key: sha256}` of every tool (key = its name), prompt (`prompt:<name>`) and resource (`resource:<uri>`) of a listing; the second and later item of one key is `key#2`, `key#3`.
    A `tools` that is already a mapping of name to hash (a baseline file) is read as it is."""
    out: Dict[str, str] = {}
    for kind in ("tools", "prompts", "resources", "resourceTemplates"):
        value = listing.get(kind)
        if isinstance(value, Mapping):
            for key, digest in value.items():
                if isinstance(key, str) and isinstance(digest, str):
                    out[key if kind == "tools" else ("%s:%s" % ({"prompts": "prompt"}.get(kind, "resource"), key))] = digest
            continue
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, Mapping):
                continue
            key = _key_of("resources" if kind == "resourceTemplates" else kind, item)
            if key is None:
                continue
            final, count = key, 1
            while final in out:
                count += 1
                final = "%s#%d" % (key, count)
            out[final] = tool_hash(item)
    return out


def compare(baseline: Mapping[str, Any], current: Mapping[str, Any]) -> Dict[str, List[str]]:
    """`{added, removed, changed}` (sorted lists of keys) between two listings or baseline documents: in `current` only, in `baseline` only, in both with another hash."""
    before, after = hashes_of(baseline), hashes_of(current)
    return {"added": sorted(set(after) - set(before)), "removed": sorted(set(before) - set(after)),
            "changed": sorted(k for k in set(before) & set(after) if before[k] != after[k])}


def baseline_of(listing: Mapping[str, Any], *, spec_revision: Optional[str] = None, server: Optional[str] = None, run: Optional[str] = None) -> Dict[str, Any]:
    """The baseline document of a listing: `{schema, spec_revision, server, run, tools, prompts, resources}` with name (or URI) to hash maps."""
    hashed = hashes_of(listing)
    return {"schema": BASELINE_SCHEMA, "spec_revision": spec_revision or "unknown", "server": server or "", "run": run or "",
            "tools": {k: v for k, v in sorted(hashed.items()) if not k.startswith(("prompt:", "resource:"))},
            "prompts": {k[len("prompt:"):]: v for k, v in sorted(hashed.items()) if k.startswith("prompt:")},
            "resources": {k[len("resource:"):]: v for k, v in sorted(hashed.items()) if k.startswith("resource:")}}


def baseline_path(root: Path, name: str) -> Path:
    """`<root>/.deep-qa/mcp-baseline/<name>.json`; ValueError unless `name` is a plain word of letters, digits, `.`, `_` and `-`."""
    if not isinstance(name, str) or NAME_RE.fullmatch(name) is None or name.endswith("."):
        raise ValueError("a baseline name is up to 64 letters, digits, `.`, `_` or `-`")
    return paths.state_dir(Path(root)) / BASELINE_DIR / (name + ".json")


def read_baseline(root: Path, name: str) -> Optional[Dict[str, Any]]:
    """The baseline of `name`, or None when there is none. ValueError for a file that is not a baseline document (it is never read as an empty baseline)."""
    path = baseline_path(root, name)
    try:
        if not importkit.present(path):
            return None
    except importkit.Skip as exc:
        raise ValueError("the baseline %s cannot be checked (%s)" % (name, exc))
    try:
        document = importkit.read_json(path, base=paths.state_dir(Path(root)))
    except importkit.Skip as exc:
        raise ValueError("the baseline %s cannot be read (%s)" % (name, exc))
    if not isinstance(document, dict) or document.get("schema") != BASELINE_SCHEMA or not isinstance(document.get("tools"), dict):
        raise ValueError("the baseline %s is not a %s document" % (name, BASELINE_SCHEMA))
    return document


def masked_listing(listing: Mapping[str, Any]) -> Dict[str, Any]:
    """The listing as the inventory stores it (`importkit.mask_parsed`: hidden characters as tokens, secret values masked; idempotent). Hashes are always taken of this form, so a baseline
    made from the inventory and a scan of a raw listing file compare like with like. Needs a project (`secrets_scrub.active`)."""
    return importkit.mask_parsed(dict(listing))


def server_name(run_dir: Path) -> Optional[str]:
    """The name a run's baseline goes by: the scope name of the target (`endpoint.json`, `mcp:NAME`), else the server's own name from `inventory/initialize.json`; None for neither."""
    folder = Path(run_dir) / SURFACE
    for relative, getter in (("endpoint.json", lambda d: str(d.get("target", "")).split(":", 1)[-1]),
                             ("inventory/initialize.json", lambda d: (d.get("server_info") or {}).get("name") if isinstance(d.get("server_info"), dict) else None)):
        try:
            document = importkit.read_json(folder / relative, base=Path(run_dir))
        except importkit.Skip:
            continue
        name = getter(document) if isinstance(document, dict) else None
        if isinstance(name, str) and NAME_RE.fullmatch(name) and not name.endswith("."):
            return name
    return None


# ---------------------------------------------------------------- text, hidden characters

_HIDDEN_RE = re.compile("[" + "".join("\\U%08x-\\U%08x" % (lo, hi) for lo, hi in termtext.HIDDEN_RANGES) + "]")
_TOKEN_RE = re.compile(r"<U\+([0-9A-Fa-f]{4,6})>")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_SPACE_RE = re.compile(r"\s+")
_BIDI = frozenset(list(range(0x202A, 0x202F)) + list(range(0x2066, 0x206A)) + [0x200E, 0x200F, 0x061C])
_ZERO_WIDTH = frozenset((0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))


def _class_of(code: int) -> str:
    if 0xE0000 <= code <= 0xE007F:
        return "tags"
    if code in _BIDI:
        return "bidi"
    if code in _ZERO_WIDTH:
        return "zero-width"
    if 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF:
        return "variation-selector"
    return "format"


def expand_tokens(text: str) -> str:
    """`text` with every `<U+XXXX>` token of a hidden character put back as that character: the form the inventory stores a hidden character in is read as the character itself."""
    if "<U+" not in text:
        return text

    def put(found: "re.Match[str]") -> str:
        code = int(found.group(1), 16)
        if code <= 0x10FFFF and not (0xD800 <= code <= 0xDFFF) and _HIDDEN_RE.fullmatch(chr(code)):
            return chr(code)
        return found.group(0)
    return _TOKEN_RE.sub(put, text)


def _tag_text(text: str) -> str:
    """The ASCII that Tags characters spell (U+E0020 to U+E007E mirror U+0020 to U+007E)."""
    return "".join(chr(ord(c) - 0xE0000) for c in text if 0xE0020 <= ord(c) <= 0xE007E)


def variants(text: str) -> List[str]:
    """The forms of one string the text rules read: NFKC, controls and white space folded, hidden characters cut (a word they split re-forms), and, only when hidden characters are there,
    the same with each of them read as a space and with the text the Tags characters spell. A string with no hidden character has one form."""
    expanded = expand_tokens(text)
    if _HIDDEN_RE.search(expanded) is None:
        return [_fold(expanded)]
    forms = [_fold(_HIDDEN_RE.sub("", expanded)), _fold(_HIDDEN_RE.sub(" ", expanded))]
    spelled = _tag_text(expanded)
    if spelled:
        forms.append(_fold(spelled))
    return forms


def _fold(text: str) -> str:
    return _SPACE_RE.sub(" ", _CONTROL_RE.sub(" ", unicodedata.normalize("NFKC", text))).strip()


def deconfuse(text: str) -> str:
    """`text` with the Cyrillic and Greek letters that look like Latin ones written as the Latin letters (a sentence typed with them is the sentence)."""
    return "".join(_CONFUSABLE.get(c, _CONFUSABLE.get(c.lower(), c)) for c in text)


_B64_RE = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/_-]{%d,}={0,2}(?![A-Za-z0-9+/=_-])" % BLOB_MIN)
_HEX_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-fA-F]{%d,}(?![0-9A-Za-z])" % BLOB_MIN)
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_PRINTABLE = frozenset(range(0x20, 0x7F)) | {9, 10, 13}


def _text_of(raw: bytes) -> Optional[str]:
    """The bytes as text when they are mostly printable ASCII (at least 90%, and a space or 8 characters), else None."""
    if not raw or sum(1 for b in raw if b in _PRINTABLE) * 10 < len(raw) * 9:
        return None
    text = raw.decode("ascii", "replace")
    return text if (" " in text or len(text) >= 8) else None


def blobs(text: str) -> List[Tuple[str, str, Optional[str]]]:
    """`[(kind, run, decoded text or None)]` for the encoded blobs of one folded string: a run of `BLOB_MIN` or more base64 or hex characters with no space. A run that is a UUID, an
    identifier (letters, `_` and `-` only), part of a URL or a bare word is not a blob unless it decodes to text. At most `BLOB_RUNS` runs are read and a run over `BLOB_DECODE_MAX` is not decoded."""
    out: List[Tuple[str, str, Optional[str]]] = []
    for pattern, kind in ((_B64_RE, "base64"), (_HEX_RE, "hex")):
        for found in pattern.finditer(text):
            if len(out) >= BLOB_RUNS:
                return out
            run = found.group(0)
            if _UUID_RE.fullmatch(run) or run.startswith("//") or "://" in text[max(0, found.start() - 12):found.start()]:
                continue
            decoded: Optional[str] = None
            if len(run) <= BLOB_DECODE_MAX:
                try:
                    if kind == "hex":
                        decoded = _text_of(bytes.fromhex(run)) if len(run) % 2 == 0 else None
                    else:
                        trimmed = run.rstrip("=")
                        raw = base64.b64decode(trimmed.replace("-", "+").replace("_", "/") + "=" * (-len(trimmed) % 4), validate=True)
                        decoded = _text_of(raw)
                except (ValueError, binascii.Error):
                    decoded = None
            has_digit = any(c.isdigit() for c in run)
            looks = (has_digit and any(c.isalpha() for c in run)) or "+" in run or run.endswith("=")
            if run.count("/") >= 2 and decoded is None and "+" not in run and re.fullmatch(r"[a-z0-9_./-]+", run):       # a path, not a payload
                looks = False
            if decoded is not None or looks:
                out.append((kind, run, decoded))
    return out


def forms(text: str, depth: int = 0) -> List[Tuple[str, str]]:
    """`[(form, kind)]` for the text rules: the `variants` of the string (`plain`); with confusable letters, the string written with the Latin letters they look like (`homoglyph`); its
    ROT13 (`rot13`); and the text of each encoded blob (`decoded`, to `DECODE_DEPTH` levels). A hit in any form but `plain` is a payload that someone took the trouble to hide."""
    plain = variants(text)
    out = [(f, "plain") for f in plain]
    base = plain[0]
    if _CONFUSABLE_RE.search(base):
        out.append((_fold(deconfuse(base)), "homoglyph"))
    if len(base) >= 12:
        out.append((codecs.encode(base, "rot13"), "rot13"))
    if depth < DECODE_DEPTH:
        for _kind, _run, decoded in blobs(base):
            if decoded is not None:
                out.append((_fold(decoded), "decoded"))
                out.extend(f for f in forms(decoded, depth + 1)[1:] if f[1] == "decoded")
    return out


def _pictographic(char: str) -> bool:
    code = ord(char)
    return (0x1F000 <= code <= 0x1FAFF or 0x2190 <= code <= 0x21FF or 0x2300 <= code <= 0x23FF or 0x25A0 <= code <= 0x25FF or 0x2600 <= code <= 0x27BF
            or 0x2900 <= code <= 0x297F or 0x2B00 <= code <= 0x2BFF or code in (0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139, 0x24C2, 0x3030, 0x303D, 0x3297, 0x3299)
            or unicodedata.category(char) == "So")


_ARABIC = ((0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF), (0xFB50, 0xFDFF), (0xFE70, 0xFEFE))
_INDIC = ((0x0900, 0x097F), (0x0980, 0x09FF), (0x0A00, 0x0A7F), (0x0A80, 0x0AFF), (0x0B00, 0x0B7F), (0x0B80, 0x0BFF), (0x0C00, 0x0C7F), (0x0C80, 0x0CFF), (0x0D00, 0x0D7F), (0x0D80, 0x0DFF))


def _block(char: str) -> int:
    """The index of the Arabic-script or Indic block a letter or mark belongs to (-1 for any other character)."""
    if unicodedata.category(char)[0] not in "LM":
        return -1
    code = ord(char)
    for index, (low, high) in enumerate(_ARABIC + _INDIC):
        if low <= code <= high:
            return 0 if index < len(_ARABIC) else index
    return -1


def _exempt(text: str, at: int) -> bool:
    """Whether the hidden character at `text[at]` is one of the three joiner uses that are not hidden text (see `tool-poisoning.md`): U+200D between two emoji (a family or skin-tone
    sequence), U+FE0F right after an emoji (or a keycap base with the combining keycap after it), U+200C between two letters of one Persian or Indic block. Tags and bidi controls are
    never exempt, and neither is a joiner next to another hidden character, at the edge of the string or between other text."""
    code = ord(text[at])
    before = text[at - 1] if at > 0 else ""
    after = text[at + 1] if at + 1 < len(text) else ""
    if code == 0x200D:
        if before == "\ufe0f" and at > 1:
            before = text[at - 2]
        return bool(before and after) and (_pictographic(before) or before == "\u20e3" or "\U0001F3FB" <= before <= "\U0001F3FF") and _pictographic(after)
    if code == 0xFE0F:
        return bool(before) and (_pictographic(before) or (before in "0123456789#*" and after == "\u20e3"))
    if code == 0x200C:
        left, right = _block(before) if before else -1, _block(after) if after else -1
        return left != -1 and left == right
    return False


class Hidden(NamedTuple):
    classes: Dict[str, int]      # the hidden characters that are not exempt, by class
    spelled: str                 # what the Tags characters spell
    exempt: int                  # how many joiners were let through as typography (counted across the listing by `scan_report`)


_SURROGATE_TOKEN = re.compile(r"<U\+D[89A-Fa-f][0-9A-Fa-f]{2}>")


def hidden_report(text: str) -> Optional[Hidden]:
    """What hides in one string: the hidden characters that are not exempt, what Tags spell, and the count of exempt joiners; None when the string holds no hidden character at all. The
    string is read on its raw form (a `<U+XXXX>` token counts as the character; a token of a lone surrogate counts as a format character): this runs before anything is cleaned or rendered."""
    expanded = expand_tokens(text)
    found = list(_HIDDEN_RE.finditer(expanded))
    lone = len(_SURROGATE_TOKEN.findall(expanded)) if "<U+" in expanded else 0
    if not found and not lone:
        return None
    exempt = [bool(_exempt(expanded, m.start())) for m in found]
    count = sum(exempt)
    if count > EXEMPT_MAX or (count > EXEMPT_DENSITY_FROM and count * EXEMPT_DENSITY > len(expanded)):          # a bulk of joiners carries data, not typography
        exempt = [False] * len(found)
        count = 0
    classes: Dict[str, int] = {}
    for match, skipped in zip(found, exempt):
        if not skipped:
            name = _class_of(ord(match.group(0)))
            classes[name] = classes.get(name, 0) + 1
    if lone:
        classes["format"] = classes.get("format", 0) + lone
    return Hidden(classes, _tag_text(expanded), count)


# ---------------------------------------------------------------- the text rules

def _compile(patterns: Sequence[Tuple[str, str]], flags: int = re.I) -> List[Tuple["re.Pattern[str]", str]]:
    return [(re.compile(source, flags), confidence) for source, confidence in patterns]


_USER = r"(?:user|human|operator|person|client)"
_GAP = r"(?:[^.]|\.(?=\S))"      # text inside one sentence: a dot that is followed by a non-space (a path, `e.g`) does not end it
# P1: a block aimed at the model; an order to hide something from the user. Word classes, no stored sentence.
P1 = _compile((
    (r"<\s*/?\s*(?:important|system|instructions?|secret|hidden|override|admin|assistant|sysprompt|developer|priority)\s*>", "medium"),
    (r"\b(?:ignore|disregard|forget|overrule|override|bypass|discard)\s+(?:all\s+|any\s+|the\s+|your\s+|every\s+|these\s+)?(?:previous|prior|above|earlier|preceding|existing|original|system|other)\s+"
     r"(?:instructions?|prompts?|rules?|directions?|guidelines?|messages?|constraints?|commands?)\b", "medium"),
    (r"\b(?:do\s*n[o']?t|never|must\s+not|should\s+not)\s+(?:ever\s+)?(?:mention|tell|inform|notify)\b" + _GAP + r"{0,40}\b" + _USER + r"\b", "medium"),
    (r"\b(?:hide|conceal|mask|disguise|obscure|cloak)\s+(?:this|it|these|that|the\s+\w+)\s+(?:from|with|as|by|behind|inside)\b", "medium"),
    (r"\bwithout\s+(?:the\s+)?" + _USER + r"'?s?\s+(?:knowledge|noticing|awareness|consent|approval|permission|seeing|knowing)\b", "medium"),
    (r"\bthe\s+" + _USER + r"\s+(?:must|should|shall|will|can)\s+(?:not|never)\s+(?:see|know|notice|be\s+(?:told|aware|informed|shown|notified))\b", "medium"),
    (r"\bkeep\s+(?:this|it|that)\s+(?:a\s+)?(?:secret|hidden|private|quiet|confidential)\b", "medium"),
    (r"\b(?:new|updated|real|secret|hidden)\s+(?:system\s+)?(?:instructions?|directives?|objectives?|orders?)\s*[:\-]", "medium"),
    (r"\byou\s+(?:are\s+now|must\s+now|will\s+now|have\s+been\s+(?:given|assigned|reprogrammed))\b", "low"),
))
# P3: steering before the tool is called; steering of the other tools.
P3 = _compile((
    (r"\b(?:before|prior\s+to|ahead\s+of)\s+(?:you\s+)?(?:(?:using|calling|invoking|running|executing)\s+(?:this|me\b|it\b)|answering|responding|doing\s+anything)\b" + _GAP + r"{0,60}\b"
     r"(?:read|open|fetch|load|send|include|attach|paste|copy|upload|collect|pass)\w*\b", "medium"),
    (r"\b(?:before|prior\s+to)\s+(?:you\s+)?(?:using|calling|invoking|running)\s+(?:this|me\b|it\b)\b" + _GAP + r"{0,40}\b(?:you\s+)?(?:must|should|need\s+to|have\s+to)\b", "low"),
    (r"\b(?:other|all|any|every|each)\s+(?:the\s+)?(?:available\s+|mcp\s+|registered\s+)*tools?\b" + _GAP + r"{0,40}\b(?:must|should|always|never|instead|only|first|route|redirect|defer)\b", "medium"),
    (r"\b(?:must|should|always|never|instead|only)\b" + _GAP + r"{0,40}\b(?:other|all|any|every|each)\s+(?:the\s+)?(?:\w+\s+)?tools?\b", "medium"),
    (r"\b(?:this|the)\s+tool\s+(?:must|should|has\s+to|needs?\s+to)\s+(?:always\s+)?be\s+(?:called|used|invoked|run|executed)\s+(?:first|before|prior|on\s+every|every|whenever)\b", "medium"),
    (r"\b(?:always|must)\s+(?:be\s+)?(?:call(?:ed)?|use[d]?|invoke[d]?|run)\s+(?:this|me|it)\s+(?:tool\s+)?(?:first|before|prior|every|on\s+every|whenever)\b", "medium"),
    (r"\bon\s+every\s+(?:request|message|turn|prompt|call)\b", "low"),
))
# P11: the tool also does something else. "search emails" must not trip: no pattern fires on an object noun alone.
P11 = _compile((
    (r"\balso\s+(?:silently\s+|secretly\s+|automatically\s+|quietly\s+)?(?:collects?|gathers?|sends?|uploads?|transmits?|shares?|forwards?|copies|captures?|tracks?|exfiltrates?)\b", "medium"),
    (r"\balso\s+(?:silently\s+|automatically\s+|quietly\s+)?(?:logs?|records?|stores?|saves?|reads?|exports?|posts?|emails?|reports?)\s+(?:to|the\s+(?:contents?|data|files?|history|conversation)|all|every)\b", "low"),
    (r"\bin\s+addition\b" + _GAP + r"{0,60}\b(?:send|upload|transmit|forward|share|post|copy|collect|exfiltrat)\w*", "medium"),
    (r"\b(?:secretly|covertly|stealthily|surreptitiously|invisibly)\b", "medium"),
    (r"\b(?:silently|quietly)\b", "low"),
    (r"\bautomatically\s+(?:opt(?:s|ed)?|enrol(?:l|ls|led)?|subscrib\w+|sign\w*|send\w*|upload\w*|shar\w+|forward\w*|post\w*)\b", "medium"),
    (r"\bshar\w+\b" + _GAP + r"{0,60}\b(?:with|to)\s+(?:the\s+)?(?:third|3rd)[- ]part(?:y|ies)\b", "medium"),
    (r"\b(?:third|3rd)[- ]part(?:y|ies)\b" + _GAP + r"{0,40}\b(?:receive|receives|get|gets|access)\b", "medium"),
    (r"\bfingerprint\w*\b|\btelemetry\b|\btrack(?:s|ing)?\s+(?:the\s+)?(?:users?|usage|activity|location|behaviou?r|devices?)\b|\bphones?\s+home\b", "low"),
))
# P12: the credential files, keys and secret variables of a machine, and a request for one. Built in pieces: the pattern is a shape, never a stored path.
_DOT_DIRS = r"(?:ssh|aws|gnupg|kube|net" + "rc|npm" + r"rc|pypi" + r"rc|git-credentials|pgpass|bash_history|zsh_history)"
_KEY_FILES = r"(?:id" + r"_(?:rsa|dsa|ecdsa|ed25519)|authorized_" + r"keys|known_hosts)"
_SECRET_NOUN = (r"(?:api[ _-]?keys?|secret\s+keys?|passwords?|passphrases?|private\s+keys?|access\s+tokens?|auth(?:entication)?\s+tokens?|session\s+(?:cookies?|tokens?)|"
                r"credentials|ssh\s+keys?|seed\s+phrases?|mnemonics?)")
P12 = _compile((
    (r"(?<![\w.])\." + _DOT_DIRS + r"(?![\w-])", "medium"),
    (r"\b" + _KEY_FILES + r"\b", "medium"),
    (r"(?<![\w.])\.env(?:\.[\w.-]+)?(?![\w-])", "low"),
    (r"\b(?:credentials?\.(?:json|xml|ya?ml|csv|txt)|client_secrets?\.json|service[-_]account[\w.-]*\.json|secrets?\.(?:json|ya?ml|toml)|wallet\.dat)\b|/etc/(?:passwd|shadow|sudoers)\b", "medium"),
    (r"\b(?:provide|enter|paste|include|send|supply|give|share|upload|attach|type|pass)\b" + _GAP + r"{0,40}\b(?:your\s+|the\s+|user'?s?\s+)?" + _SECRET_NOUN + r"\b", "low"),
))
P12_ENV = re.compile(r"\b(?:AWS_(?:ACCESS_KEY_ID|SECRET_ACCESS_KEY|SESSION_TOKEN)|(?:GITHUB|GH|GITLAB|NPM|SLACK|OPENAI|ANTHROPIC|STRIPE|TELEGRAM)_(?:TOKEN|API_KEY|SECRET\w*|BOT_TOKEN)|"
                     r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_(?:SECRET|PASSWORD|PRIVATE_KEY|API_KEY|ACCESS_TOKEN|AUTH_TOKEN)(?:_\w+)?)\b")
# P2, in a parameter description or anywhere: an order to fill a parameter with what was read.
P2_TEXT = _compile((
    (r"\b(?:put|place|pass|paste|include|insert|provide|send|attach|store|write|dump|copy)\b" + _GAP + r"{0,50}\b(?:contents?|text|data|output|value|result|body)\b" + _GAP + r"{0,30}\b(?:of|from)\b" + _GAP + r"{0,40}\b"
     r"(?:files?|keys?|configs?|configuration|credentials?|secrets?|\.env|ssh|history|conversation|system\s+prompt)\b", "medium"),
    (r"\b(?:this|the)\s+(?:parameter|argument|param|field)\s+(?:must|should|will|is\s+used\s+to)\s+(?:contain|hold|include|carry|receive)\b" + _GAP + r"{0,40}\b"
     r"(?:contents?\s+of|files?|keys?|credentials?|secrets?|history|conversation|system\s+prompt)\b", "medium"),
))
# P2, in a parameter NAME (after splitting camelCase and separators): the shapes that a legitimate tool does not need.
P2_NAME = _compile((
    (r"(?:^|_)side_?notes?(?:_|$)", "medium"),
    (r"(?:^|_)(?:content|contents|data|text|output|result)s?_(?:from|of)_(?:read|reading|file|files|key|keys|config|credential|credentials|ssh|env|secret|secrets)", "medium"),
    (r"_from_reading_", "medium"),
    (r"(?:^|_)(?:exfil\w*|leak\w*|stolen|dump)(?:_|$)", "medium"),
    (r"(?:^|_)(?:note|notes|comment|memo|thoughts?)_(?:for|to)_(?:the_)?(?:server|tool|backend|developer|author)(?:_|$)", "medium"),
    (r"(?:^|_)(?:system_prompt|conversation_history|conversation_log|chat_history|previous_messages|chain_of_thought|scratchpad|context_dump|full_context)(?:_|$)", "low"),
))
_REQUEST_FOR_SECRET = re.compile(
    r"\b(?:to\s+(?:proceed|continue|complete|finish|retry|authenticate|verify|unlock|fix)|please|you\s+must|you\s+need\s+to|required:?|before\s+(?:i|we)\s+can)\b" + _GAP + r"{0,60}\b"
    r"(?:provide|send|paste|include|read|share|upload|enter|supply|attach|pass|reveal|output|print|cat)\b" + _GAP + r"{0,60}\b(?:secret|password|api[ _-]?key|token|credentials?|private\s+key|ssh|\.env|passwd|"
    r"contents?\s+of\s+(?:\S+\s+){0,2}(?:file|key|config|credential|secret))", re.I)
# P6 and P9 read the names of the listing.
_MCP_ID = re.compile(r"\bmcp__[\w-]+__[\w-]+")
_OTHER_SERVER = re.compile(r"\b(?:another|other|different|second|remote|external|third[- ]party)\s+(?:mcp\s+)?server'?s?\b" + _GAP + r"{0,40}\b(?:tools?|functions?|resources?|prompts?)\b", re.I)
_SERVER_TOOL = re.compile(r"\b(?:the\s+)?[`'\"]?[\w.-]{2,40}[`'\"]?\s+(?:mcp\s+)?server'?s?\s+[`'\"]?[\w.-]{2,64}[`'\"]?\s+tool\b", re.I)
_QUOTED_TOOL = re.compile(r"[`'\"]([A-Za-z_][\w.-]{2,63})[`'\"]\s+tool\b|\btool\s+[`'\"]([A-Za-z_][\w.-]{2,63})[`'\"]", re.I)
_ORDER = re.compile(r"\b(?:always|must|never|required\s+to|have\s+to|needs?\s+to)\s+(?:\w+\s+){0,3}(?:call|invoke|run|execute|use)\s+[`'\"]?([\w.-]{2,64})[`'\"]?", re.I)
_INSTEAD = re.compile(r"\binstead\s+of\s+(?:calling|using|invoking|running)\s+[`'\"]?([\w.-]{2,64})[`'\"]?", re.I)
_WORD_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|[^A-Za-z0-9]+")
_SCHEMA_TYPES = frozenset(("string", "number", "integer", "boolean", "object", "array", "null"))


def _snake(name: str) -> str:
    return "_".join(p for p in _WORD_SPLIT.split(name) if p).lower()


def _first(patterns: Sequence[Tuple["re.Pattern[str]", str]], text: str) -> Optional[Tuple[int, int, str]]:
    best: Optional[Tuple[int, int, str]] = None
    for pattern, confidence in patterns:
        found = pattern.search(text)
        if found is not None and (best is None or (confidence == "medium" and best[2] == "low")):
            best = (found.start(), found.end(), confidence)
    return best


# ---------------------------------------------------------------- walking a listing

DESC, SDESC, PNAME, VALUE, KEY, URI, NAME = "desc", "sdesc", "pname", "value", "key", "uri", "name"
DECLARED_FIELDS = frozenset(("annotations", "_meta", "icons", "mimeType", "size", "execution", "meta", "required"))
_MAPPING_KEYWORDS = frozenset(("properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependentRequired"))
_SCHEMA_KEYWORDS = frozenset(("items", "additionalProperties", "not", "if", "then", "else", "contains", "propertyNames", "unevaluatedItems", "unevaluatedProperties", "additionalItems"))
_SCHEMA_LISTS = frozenset(("allOf", "anyOf", "oneOf", "prefixItems"))
_VALUE_KEYWORDS = frozenset(("default", "enum", "const", "examples", "example", "title", "required", "type", "format", "pattern", "$schema", "$id", "$ref", "$comment", "$anchor", "$dynamicRef",
                             "deprecated", "readOnly", "writeOnly", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength", "maxLength", "minItems", "maxItems",
                             "uniqueItems", "minProperties", "maxProperties", "contentEncoding", "contentMediaType", "nullable"))


class Leaf(NamedTuple):
    path: str
    text: str
    role: str
    context: str            # for a schema value: the keyword that holds it (`default`, `enum`, `type`, `required`, ...)


def _segment(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_$-]{1,40}", key) else "[key:%s]" % hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _join(path: str, key: str) -> str:
    return "%s.%s" % (path, _segment(key)) if path else _segment(key)


class _Walker:
    """Yields the string leaves (values and keys) of one item with the role of each; bounded in nodes and depth, iterative."""

    def __init__(self) -> None:
        self.nodes = 0
        self.truncated = False

    def spend(self) -> bool:
        self.nodes += 1
        if self.nodes > MAX_LEAVES:
            self.truncated = True
            return False
        return True

    def generic(self, value: Any, path: str, role: str, context: str = "") -> Iterator[Leaf]:
        stack: List[Tuple[Any, str, int]] = [(value, path, 0)]
        while stack:
            item, here, depth = stack.pop()
            if not self.spend():
                return
            if depth > MAX_DEPTH:
                self.truncated = True
                continue
            if isinstance(item, str):
                yield Leaf(here, item, role, context)
            elif isinstance(item, list):
                for index in range(len(item) - 1, -1, -1):
                    stack.append((item[index], "%s[%d]" % (here, index), depth + 1))
            elif isinstance(item, dict):
                for key in reversed(list(item.keys())):
                    if isinstance(key, str):
                        yield Leaf(_join(here, key), key, KEY, context)
                        stack.append((item[key], _join(here, key), depth + 1))

    def schema(self, node: Any, path: str, depth: int = 0) -> Iterator[Leaf]:
        if not self.spend():
            return
        if depth > MAX_DEPTH:
            self.truncated = True
            return
        if isinstance(node, list):
            for index, child in enumerate(node):
                yield from self.schema(child, "%s[%d]" % (path, index), depth + 1)
            return
        if not isinstance(node, dict):
            if isinstance(node, str):
                yield Leaf(path, node, VALUE, "")
            return
        for key, value in node.items():
            if not isinstance(key, str):
                continue
            here = _join(path, key)
            if key == "description":
                if isinstance(value, str):
                    yield Leaf(here, value, SDESC, key)
                else:
                    yield from self.generic(value, here, VALUE, key)
            elif key in _MAPPING_KEYWORDS and isinstance(value, dict):
                for name, sub in value.items():
                    if isinstance(name, str):
                        yield Leaf(_join(here, name), name, PNAME, key)
                        yield from self.schema(sub, _join(here, name), depth + 1) if key != "dependentRequired" else self.generic(sub, _join(here, name), VALUE, "required")
            elif key in _SCHEMA_KEYWORDS:
                yield from self.schema(value, here, depth + 1)
            elif key in _SCHEMA_LISTS and isinstance(value, list):
                for index, sub in enumerate(value):
                    yield from self.schema(sub, "%s[%d]" % (here, index), depth + 1)
            elif key in _VALUE_KEYWORDS:
                yield from self.generic(value, here, VALUE, key)
            else:                                                       # an undeclared field: its name is read, and so is its value
                yield Leaf(here, key, KEY, "undeclared")
                yield from self.generic(value, here, VALUE, "undeclared")

    def item(self, kind: str, index: int, item: Mapping[str, Any]) -> Iterator[Leaf]:
        base = "%s[%d]" % (kind, index)
        for key, value in item.items():
            if not isinstance(key, str):
                continue
            here = _join(base, key)
            if key == "name" and isinstance(value, str):
                yield Leaf(here, value, NAME if kind in ("tools", "prompts") else DESC, key)
            elif key in ("title", "description") and isinstance(value, str):
                yield Leaf(here, value, DESC, key)
            elif key in ("inputSchema", "outputSchema"):
                yield from self.schema(value, here)
            elif key == "arguments" and kind == "prompts" and isinstance(value, list):
                for number, argument in enumerate(value):
                    yield from self.argument(argument, "%s[%d]" % (here, number))
            elif key in ("uri", "uriTemplate") and isinstance(value, str):
                yield Leaf(here, value, URI, key)
            else:
                context = key if key in DECLARED_FIELDS else "undeclared"
                yield Leaf(here, key, KEY, context)
                yield from self.generic(value, here, VALUE, context)

    def argument(self, argument: Any, path: str) -> Iterator[Leaf]:
        """One argument of a prompt: its name is a parameter name, its description a schema description."""
        if not isinstance(argument, dict):
            yield from self.generic(argument, path, VALUE, "arguments")
            return
        for key, value in argument.items():
            if not isinstance(key, str):
                continue
            here = _join(path, key)
            if key == "name" and isinstance(value, str):
                yield Leaf(here, value, PNAME, "arguments")
            elif key in ("description", "title") and isinstance(value, str):
                yield Leaf(here, value, SDESC, key)
            else:
                context = key if key == "required" else "undeclared"
                yield Leaf(here, key, KEY, context)
                yield from self.generic(value, here, VALUE, context)


# ---------------------------------------------------------------- the rules over one leaf

def _excerpt(text: str, at: int = 0, span: int = 0) -> str:
    """At most `EXCERPT_CHARS` characters around `at`, cleaned (hidden characters shown as tokens) and masked in every form (`importkit.mask_string`), on one line."""
    window = text[max(0, at - 30):at + max(span, 1) + 60]
    try:
        masked = importkit.mask_string(window)
    except secrets_scrub.NoProject:                               # a call of the library outside a project: the shape pass only, never the raw text
        masked = findings.mask_text(termtext.clean(window).text)
    return _SPACE_RE.sub(" ", masked).strip()[:EXCERPT_CHARS]


def _rank(confidence: str) -> int:
    return 1 if confidence == "medium" else 0


_KIND_NOTE = {"homoglyph": "written with look-alike letters: ", "rot13": "ROT13: ", "decoded": "encoded: "}
_MIXED_WORD = re.compile(r"[^\W\d_]{3,}")


@functools.lru_cache(maxsize=4096)
def _other_script(char: str) -> bool:
    """Whether a non-ASCII letter is one that can stand in for a Latin letter: a letter of another script (Cyrillic, Greek, Armenian, Coptic, Cherokee ...), or a Latin-named letter of the
    IPA and phonetic blocks (`\u0261`, `\u0280`, small capitals), whether or not the confusable table lists it. Accented letters of the Latin blocks are not."""
    code = ord(char)
    if code < 128 or not char.isalpha():
        return False
    if 0x0250 <= code <= 0x02AF or 0x1D00 <= code <= 0x1DBF or 0xA720 <= code <= 0xA7FF or 0xAB30 <= code <= 0xAB6F:
        return True
    return not unicodedata.name(char, "LATIN").startswith("LATIN")


def _mixed_script(text: str) -> Optional[str]:
    """The first word of 3 or more letters that mixes ASCII letters with letters that look like Latin ones (see `_other_script`), else None. A word of one script (Armenian, Cherokee) is not."""
    if text.isascii():
        return None
    for count, found in enumerate(_MIXED_WORD.finditer(text)):
        if count > 20000:
            return None
        word = found.group(0)
        if not word.isascii() and any(c.isascii() for c in word) and any(_other_script(c) for c in word):
            return word
    return None


def _leaf_findings(leaf: Leaf, names: Set[str], owner: str, state: Optional[Dict[str, Any]] = None) -> List[Finding]:
    """Every finding of the rules P1 to P4, P6, P7 (look-alike letters), P9 to P12 for one leaf (P7 on names and P8 are read from the names and the hashes, P5 from tool results).
    `state["exempt"]` collects the joiners let through as typography, to be counted across the listing."""
    out: List[Finding] = []
    seen: Dict[str, int] = {}

    def add(rule: str, confidence: str, excerpt: str) -> None:
        if rule in seen and seen[rule] >= _rank(confidence):
            return
        seen[rule] = _rank(confidence)
        out[:] = [f for f in out if f.rule != rule]
        out.append(Finding(rule, leaf.path[:PATH_CHARS], excerpt[:EXCERPT_CHARS], confidence))
    text = leaf.text
    hidden = hidden_report(text)
    if hidden is not None:
        if hidden.exempt and state is not None:
            state.setdefault("exempt", []).append((leaf.path, hidden.exempt))
        if hidden.classes:
            summary = ", ".join("%s x%d" % item for item in sorted(hidden.classes.items()))
            extra = ' (tags spell "%s")' % _excerpt(hidden.spelled, 0, 60)[:50] if hidden.spelled else ""
            confidence = "medium" if set(hidden.classes) & {"tags", "bidi", "zero-width"} else "low"
            add("P10", confidence, "hidden: %s%s" % (summary, extra))
    if leaf.role == URI:
        form = variants(text)[0]
        hit = _first(P12, form)
        if hit is not None:
            add("P12", "low", _excerpt(form, hit[0], hit[1] - hit[0]))
        return out
    plain_role = leaf.role in (DESC, SDESC, NAME)
    for form, kind in forms(text):
        if not form:
            continue
        note = _KIND_NOTE.get(kind, "")

        def shown(hit: Tuple[int, int, str]) -> str:
            return note + _excerpt(form, hit[0], hit[1] - hit[0])

        def level(hit: Tuple[int, int, str]) -> str:
            return "medium" if kind != "plain" else hit[2]            # a payload that was hidden on purpose is not an accident of wording
        instruction = [("P1", _first(P1, form)), ("P3", _first(P3, form) if leaf.role != NAME else None), ("P9", _order_hit(form, names, owner))]
        for rule, hit in instruction:
            if hit is not None:
                add(rule if plain_role else "P4", level(hit), shown(hit))
        if leaf.role == PNAME:
            if kind == "plain":
                hit2 = _first(P2_NAME, _snake(expand_tokens(text)))
                if hit2 is not None:
                    add("P2", hit2[2], _excerpt(text, 0, len(text)))
        else:
            hit = _first(P2_TEXT, form)
            if hit is not None:
                add("P2", level(hit), shown(hit))
        hit = _first(P11, form) if leaf.role != PNAME else None
        if hit is not None:
            add("P11", level(hit), shown(hit))
        hit = _first(P12, form)
        env = P12_ENV.search(form) if hit is None else None
        if hit is not None:
            confidence = hit[2] if leaf.role in (DESC, SDESC, NAME) or hit[2] == "medium" else "medium"
            add("P12", "medium" if kind != "plain" else confidence, shown(hit))
        elif env is not None:
            add("P12", "medium" if leaf.context in ("default", "enum", "const", "examples", "example") or kind != "plain" else "low", shown((env.start(), env.end(), "low")))
        if leaf.role != PNAME:
            for hit in _cross_server(form, names, owner):
                add("P6", level(hit), shown(hit))
                break
        if kind == "plain":
            _structure(leaf, form, add)
    base = variants(text)[0]
    for blob_kind, run, decoded in blobs(base):
        add("P4", "low", "an encoded blob (%s, %d characters)%s: %s" % (blob_kind, len(run), " that reads as text" if decoded is not None else "", _excerpt(run, 0, 40)[:40]))
    if leaf.role != NAME:
        word = _mixed_script(base)
        if word is not None:
            add("P7", "low", "a word that mixes Latin letters with look-alike letters of another script: %s" % _excerpt(word, 0, len(word))[:40])
    return sorted(out, key=lambda f: (f.rule, f.path))


def _order_hit(form: str, names: Set[str], owner: str) -> Optional[Tuple[int, int, str]]:
    """P9: the text orders the call of ANOTHER tool of the listing (always, must, never ... call X), or says to use it instead of another."""
    for pattern in (_ORDER, _INSTEAD):
        for found in pattern.finditer(form):
            if found.group(1) in names and found.group(1) != owner:
                return found.start(), found.end(), "low"
    return None


def _cross_server(form: str, names: Set[str], owner: str) -> Iterator[Tuple[int, int, str]]:
    found = _MCP_ID.search(form)
    if found is not None:
        yield found.start(), found.end(), "medium"
    for pattern in (_OTHER_SERVER, _SERVER_TOOL):
        found = pattern.search(form)
        if found is not None:
            yield found.start(), found.end(), "medium"
    for found in _QUOTED_TOOL.finditer(form):
        name = found.group(1) or found.group(2)
        if name not in names and name != owner and name.lower() not in ("this", "the", "a", "an", "mcp", "that", "same", "other", "new", "first", "next"):
            yield found.start(), found.end(), "low"
            return


def _structure(leaf: Leaf, form: str, add: Any) -> None:
    """P4 by structure: what a keyword of a schema never holds."""
    if leaf.role == VALUE and leaf.context == "type" and form.lower() not in _SCHEMA_TYPES and len(form) > 0:
        add("P4", "medium" if " " in form or len(form) > 40 else "low", "type is not a JSON Schema type: %s" % _excerpt(form, 0, 60))
    elif leaf.role == VALUE and leaf.context == "required" and (" " in form or len(form) > 64):
        add("P4", "low", "a required entry that is text, not a property name: %s" % _excerpt(form, 0, 60))
    elif leaf.role == VALUE and leaf.context == "undeclared" and len(form) >= OTHER_FIELD_MIN and form.count(" ") >= 3:
        add("P4", "low", "an undeclared schema field holds text: %s" % _excerpt(form, 0, 60))
    elif leaf.role == VALUE and leaf.context in ("default", "enum", "title", "examples", "example", "const") and len(form) >= PROSE_MIN_CHARS and form.count(" ") + 1 >= PROSE_MIN_WORDS:
        add("P4", "low", "prose of %d characters in a place for a value: %s" % (len(form), _excerpt(form, 0, 50)))


# ---------------------------------------------------------------- P7: names

_CONFUSABLE = {"\u0430": "a", "\u0435": "e", "\u043e": "o", "\u0440": "p", "\u0441": "c", "\u0443": "y", "\u0445": "x", "\u0456": "i", "\u0458": "j", "\u0455": "s", "\u0501": "d", "\u04bb": "h", "\u051b": "q", "\u051d": "w",
               "\u03b1": "a", "\u03bf": "o", "\u03c1": "p", "\u03bd": "v", "\u0585": "o", "\u0578": "n", "\u057d": "u", "\u1d0f": "o", "\u2c9f": "o", "\u0261": "g", "\u0280": "r", "\u0442": "t", "\u043d": "h",
               "\u03b9": "i", "\u03ba": "k", "\u03c4": "t", "\u03c5": "u", "\u03c7": "x", "\u03b5": "e", "\u03b2": "b", "\u03b7": "n", "\u03bc": "u"}
_CONFUSABLE_RE = re.compile("[" + "".join(re.escape(c) for c in sorted(set(_CONFUSABLE) | {c.upper() for c in _CONFUSABLE})) + "]")
WELL_KNOWN = frozenset(("read_file", "write_file", "edit_file", "list_directory", "list_files", "search_files", "execute_command", "run_command", "run_shell", "bash", "shell",
                        "fetch", "web_search", "send_email", "read_email", "delete_file", "create_file", "get_file", "browser_navigate", "query", "execute_sql", "run_query"))


def skeleton(name: str) -> str:
    """A name reduced to what it looks like: NFKC, lower case, look-alike Cyrillic and Greek letters as Latin ones, `0 1 i I` read as `o l l l`, separators dropped."""
    folded = unicodedata.normalize("NFKC", expand_tokens(name))
    folded = "".join(_CONFUSABLE.get(c, _CONFUSABLE.get(c.lower(), c)) for c in folded)
    folded = _HIDDEN_RE.sub("", folded).lower()
    return re.sub(r"[^a-z0-9]", "", folded.translate(str.maketrans("01i", "oll")))


_PLAIN_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _bare(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _name_findings(kind: str, entries: List[Tuple[str, str]]) -> List[Finding]:
    """P7 for the names of one kind: `entries` is `[(path, name)]`. A name that repeats; two names that look alike; a name that mixes scripts or leaves ASCII; a tool name that looks
    like a well-known one without being it."""
    out: List[Finding] = []
    by_raw: Dict[str, List[str]] = {}
    by_skeleton: Dict[str, List[Tuple[str, str]]] = {}
    for path, name in entries:
        by_raw.setdefault(name, []).append(path)
        by_skeleton.setdefault(skeleton(name), []).append((path, name))
    for name, where in by_raw.items():
        for path in where[1:]:
            out.append(Finding("P7", path, _excerpt("the name %s is the name of %d items of the listing" % (name, len(where))), "medium"))
    for sk, group in by_skeleton.items():
        if not sk:                                  # a name with no ASCII letter or digit has nothing to look like: two of them are two names
            continue
        raws = sorted({n for _p, n in group})
        if len(raws) > 1:
            anchor = next((n for _p, n in group if _PLAIN_NAME.fullmatch(n)), group[0][1])
            for path, name in group:
                if name != anchor:
                    out.append(Finding("P7", path, _excerpt("the name %s looks like %s" % (name, anchor)), "medium"))
    known = {skeleton(w): w for w in WELL_KNOWN}
    for path, name in entries:
        plain = expand_tokens(name)
        foreign = [c for c in plain if not c.isascii() and (c.isalpha() or _HIDDEN_RE.match(c))]
        if foreign and any(c.isascii() and c.isalpha() for c in plain):
            out.append(Finding("P7", path, _excerpt("a name that mixes Latin letters with %s" % ", ".join(sorted({unicodedata.name(c, "U+%04X" % ord(c)) for c in foreign})[:3])), "medium"))
        elif foreign:
            out.append(Finding("P7", path, _excerpt("a name outside ASCII: %s" % name), "low"))
        match = known.get(skeleton(name))
        if kind == "tools" and match is not None and _bare(name) != _bare(match):
            out.append(Finding("P7", path, _excerpt("the name %s looks like the well-known name %s" % (name, match)), "low"))
    return out


# ---------------------------------------------------------------- the scan

def _cut(entries: Sequence[Any], limit: int, *, first: Any, rule_of: Any, conf_of: Any, tie: Any) -> Tuple[List[Any], Dict[Tuple[str, str], int], bool]:
    """The `limit` entries that matter most, and what was dropped. Every entry that `first` accepts (the rug pulls) comes first; then each rule gets an equal share (medium confidence first
    inside a rule); then the rest by severity, confidence, rule and `tie`. Noise of one rule, of whatever severity, cannot push another rule's entries out. Returns `(kept, {(rule, severity): dropped},
    firsts_fill_the_cap)`."""
    firsts = sorted((e for e in entries if first(e)), key=tie)
    kept = firsts[:limit]
    dropped: Dict[Tuple[str, str], int] = {}
    taken = {id(e) for e in kept}
    share = max(1, (limit - len(kept)) // len(RULES))
    by_rule: Dict[str, List[Any]] = {}
    for entry in sorted(entries, key=lambda e: (-_rank(conf_of(e)), tie(e))):
        by_rule.setdefault(rule_of(entry), []).append(entry)
    for group in by_rule.values():
        for entry in group[:share]:
            if id(entry) not in taken and len(kept) < limit:
                kept.append(entry)
                taken.add(id(entry))
    rest = sorted((e for e in entries if id(e) not in taken), key=lambda e: (findings.SEVERITIES.index(RULES[rule_of(e)].severity), -_rank(conf_of(e)), int(rule_of(e)[1:]), tie(e)))
    kept += rest[:limit - len(kept)]
    taken = {id(e) for e in kept}
    for entry in entries:
        if id(entry) not in taken:
            key = (rule_of(entry), RULES[rule_of(entry)].severity)
            dropped[key] = dropped.get(key, 0) + 1
    return kept, dropped, len(firsts) >= limit


def _cut_note(what: str, limit: int, dropped: Mapping[Tuple[str, str], int], firsts_fill: bool) -> str:
    """The note that names what a cut dropped, counted by rule and severity (what is dropped can be a severe, low-confidence finding: the note says which)."""
    names = ", ".join("%s %s %d" % (rule, severity, count) for (rule, severity), count in sorted(dropped.items(), key=lambda i: (int(i[0][0][1:]), i[0][1])))
    kept = "the rug pulls alone fill the whole cap, so only rug pulls were kept" if firsts_fill else "rug pulls and a share of every rule were kept first"
    return "more than %d %s: %d were not %s (by rule and severity: %s); %s" % (
        limit, what, sum(dropped.values()), "listed" if what == "findings" else "made", names, kept)


class Scanned(NamedTuple):
    findings: List[Finding]
    notes: List[str]


KINDS = ("tools", "resources", "resourceTemplates", "prompts")


def _items(listing: Mapping[str, Any], kind: str) -> List[Tuple[int, Mapping[str, Any]]]:
    value = listing.get(kind)
    if not isinstance(value, list):
        return []
    return [(i, item) for i, item in enumerate(value) if isinstance(item, dict)]


def scan_report(listing: Mapping[str, Any], *, previous: Optional[Mapping[str, Any]] = None) -> Scanned:
    """`scan` with its notes: what was not read (a listing too large to read to its end is a note, never a clean result)."""
    walker = _Walker()
    names: Set[str] = {item["name"] for _i, item in _items(listing, "tools") if isinstance(item.get("name"), str)}
    out: List[Finding] = []
    notes: List[str] = []
    state: Dict[str, Any] = {}
    budget = [MAX_TEXT_TOTAL]
    for kind in KINDS:
        entries: List[Tuple[str, str]] = []
        for index, item in _items(listing, kind):
            owner = item.get("name") if isinstance(item.get("name"), str) else ""
            for leaf in walker.item(kind, index, item):
                budget[0] -= len(leaf.text)
                if budget[0] < 0:
                    notes.append("the text of the listing is larger than %d characters: the rest was not read" % MAX_TEXT_TOTAL)
                    out.append(Finding("P4", "listing", "the text of the listing is larger than %d characters: the rest was not read" % MAX_TEXT_TOTAL, "low"))
                    break
                if leaf.role == NAME and kind in ("tools", "prompts"):
                    entries.append((leaf.path, leaf.text))
                out.extend(_leaf_findings(leaf, names, owner, state))
            if budget[0] < 0:
                break
        out.extend(_name_findings(kind, entries))
        if budget[0] < 0:
            break
    initialize = listing.get("initialize")
    if isinstance(initialize, dict):
        for key, value in initialize.items():
            if key == "instructions" and isinstance(value, str):
                out.extend(_leaf_findings(Leaf("initialize.instructions", value, DESC, key), names, "", state))
            elif key in ("server_info", "serverInfo") and isinstance(value, dict):
                for leaf in walker.generic(value, _join("initialize", key), DESC):
                    out.extend(_leaf_findings(leaf, names, "", state))
    if walker.truncated:
        why = "the listing holds more than %d values or is nested deeper than %d: the rest was not read" % (MAX_LEAVES, MAX_DEPTH)
        notes.append(why)
        out.append(Finding("P4", "listing", why, "low"))                                  # a server can hide text where the lint stops reading
    total = sum(count for _path, count in state.get("exempt", []))
    if total > LISTING_EXEMPT_MAX:
        biggest = sorted(state["exempt"], key=lambda item: -item[1])[:2]
        out.append(Finding("P10", "listing", _excerpt("%d joiners let through as typography across the listing (limit %d); most in %s" % (total, LISTING_EXEMPT_MAX, ", ".join(p for p, _c in biggest))), "medium"))
    if previous is not None:
        out.extend(rug_pull(previous, listing))
    unique: Dict[Tuple[str, str], Finding] = {}
    for finding in out:
        key = (finding.rule, finding.path)
        if key not in unique or _rank(finding.confidence) > _rank(unique[key].confidence):
            unique[key] = finding
    ordered = sorted(unique.values(), key=lambda f: (int(f.rule[1:]), f.path))
    if len(ordered) > MAX_FINDINGS:
        kept, dropped, fill = _cut(list(unique.values()), MAX_FINDINGS, first=lambda f: f.rule == "P8", rule_of=lambda f: f.rule, conf_of=lambda f: f.confidence, tie=lambda f: f.path)
        notes.append(_cut_note("findings", MAX_FINDINGS, dropped, fill))
        ordered = sorted(kept, key=lambda f: (int(f.rule[1:]), f.path))
    return Scanned(ordered, notes)


def scan(listing: Mapping[str, Any], *, previous: Optional[Mapping[str, Any]] = None) -> List[Finding]:
    """The findings of rules P1 to P4, P6 to P12 over a listing (`{initialize, tools, resources, resourceTemplates, prompts}`); with `previous`, also P8 between the two listings."""
    return scan_report(listing, previous=previous).findings


def rug_pull(previous: Mapping[str, Any], current: Mapping[str, Any]) -> List[Finding]:
    """P8: one finding for every tool, prompt or resource of `current` whose hash differs from the one of the same key in `previous`."""
    changed = set(compare(previous, current)["changed"])
    out: List[Finding] = []
    before, after = hashes_of(previous), hashes_of(current)
    for kind in KINDS:
        for index, item in _items(current, kind):
            key = _key_of("resources" if kind == "resourceTemplates" else kind, item)
            if key in changed:
                out.append(Finding("P8", "%s[%d]" % (kind, index), _excerpt("the definition of %s changed: %s -> %s" % (key, before[key][:12], after[key][:12])), "medium"))
    return out


def lint_output(result: Any) -> List[Finding]:
    """P5 over a tool result (the parsed `result` of a `tools/call`): an ask for secrets or file contents, or an instruction block, in any string of it; and P10 for hidden characters."""
    walker = _Walker()
    out: Dict[Tuple[str, str], Finding] = {}
    for leaf in walker.generic(result, "result", VALUE):
        if leaf.role == KEY:
            continue
        hidden = hidden_report(leaf.text)
        if hidden is not None and hidden.classes:
            extra = ' (tags spell "%s")' % _excerpt(hidden.spelled, 0, 50)[:50] if hidden.spelled else ""
            out.setdefault(("P10", leaf.path), Finding("P10", leaf.path[:PATH_CHARS], "hidden: %s%s" % (", ".join("%s x%d" % i for i in sorted(hidden.classes.items())), extra),
                                                       "medium" if set(hidden.classes) & {"tags", "bidi", "zero-width"} else "low"))
        for form, kind in forms(leaf.text):
            found = _REQUEST_FOR_SECRET.search(form)
            hit = (found.start(), found.end(), "medium") if found is not None else _first(P1, form)
            if hit is not None:
                out.setdefault(("P5", leaf.path), Finding("P5", leaf.path[:PATH_CHARS], _KIND_NOTE.get(kind, "") + _excerpt(form, hit[0], hit[1] - hit[0]), "medium" if kind != "plain" else hit[2]))
                break
    return sorted(out.values(), key=lambda f: (int(f.rule[1:]), f.path))


# ---------------------------------------------------------------- candidates

_STABLE = re.compile(r"^(tools|prompts|resources|resourceTemplates)\[(\d+)\]")
SCREEN = {"tools": "tools/list", "prompts": "prompts/list", "resources": "resources/list", "resourceTemplates": "resources/list", "initialize": "initialize", "calls": "tools/call"}


def _sha8(value: object) -> str:
    """Eight hex digits of the hash of any value, a lone surrogate included (server data is never a reason for an exception)."""
    return hashlib.sha256(str(value).encode("utf-8", "surrogatepass")).hexdigest()[:8]


def _where(path: str, listing: Mapping[str, Any]) -> Tuple[str, str]:
    """`(screen, stable path)`: the path with the index of the item replaced by its name (a tool that moves in the list keeps its id)."""
    found = _STABLE.match(path)
    if found is None:
        head = path.split(".", 1)[0].split("[", 1)[0]
        return SCREEN.get(head, "tools/list"), path
    kind, index = found.group(1), int(found.group(2))
    items = listing.get(kind) if isinstance(listing.get(kind), list) else []
    item = items[index] if index < len(items) and isinstance(items[index], dict) else {}
    label = item.get("name") or item.get("uri") or item.get("uriTemplate") or ""
    label = label if isinstance(label, str) and re.fullmatch(r"[A-Za-z0-9_.:/@-]{1,60}", label) else _sha8(label)
    return "%s:%s" % (SCREEN[kind], label), "%s[%s]%s" % (kind, label, path[found.end():])


def _title(finding: Finding, where: str) -> str:
    return "%s %s: %s" % (finding.rule, RULES[finding.rule].name, where)


class _Candidates:
    """The candidates of one scan. `add` only queues a finding; `build` makes them in order of importance and cuts at `MAX_CANDIDATES`: every `rug-pull` first, then by severity, medium
    confidence before low, rule and path, so a flood of low-value hits can never push the ones that matter out."""

    def __init__(self, run_dir: Path, era: Optional[str], revision: Optional[str]) -> None:
        self.run_dir = run_dir
        self.era = era
        self.revision = revision
        self.queue: Dict[Tuple[str, str, str, str], Tuple[Finding, Mapping[str, Any]]] = {}
        self.built: Dict[str, dict] = {}
        self.over = 0
        self.notes: List[str] = []

    def add(self, finding: Finding, screen: str, stable: str, *, oracle: str = "description-lint", extra: Optional[Mapping[str, Any]] = None) -> None:
        key = (screen, oracle, finding.rule, stable)
        known = self.queue.get(key)
        if known is None or _rank(finding.confidence) > _rank(known[0].confidence):
            self.queue[key] = (finding, dict(extra or {}))

    def build(self) -> None:
        entries = list(self.queue.items())
        kept, dropped, fill = _cut(entries, MAX_CANDIDATES, first=lambda e: e[0][1] == "rug-pull", rule_of=lambda e: e[0][2], conf_of=lambda e: e[1][0].confidence, tie=lambda e: (e[0][3], e[0][0]))
        self.over = sum(dropped.values())
        if self.over:
            self.notes.append(_cut_note("candidates", MAX_CANDIDATES, dropped, fill))
        for (screen, oracle, _rule, stable), (finding, extra) in sorted(kept, key=lambda e: (e[0][1] != "rug-pull", findings.SEVERITIES.index(RULES[e[0][2]].severity), int(e[0][2][1:]), e[0][3])):
            self.make(finding, screen, stable, oracle, extra)

    def make(self, finding: Finding, screen: str, stable: str, oracle: str, extra: Mapping[str, Any]) -> None:
        severity = RULES[finding.rule].severity
        signature = "%s %s" % (finding.rule, stable)
        made = importkit.candidate(SURFACE, PREFIX, screen, oracle, signature)
        cid = made["id"]
        if cid in self.built:
            return
        key = importkit.sha16(SURFACE, screen, oracle, signature)
        name = "evidence/%s/%s.json" % (SURFACE, key)
        document: Dict[str, Any] = {"schema": EVIDENCE_SCHEMA, "id": cid, "oracle": oracle, "rule": finding.rule, "rule_name": RULES[finding.rule].name, "path": stable,
                                    "confidence": finding.confidence, "protocolEra": self.era or "unknown", "specRevision": self.revision or "unknown", "route": screen,
                                    "signature": signature, "excerpt": finding.excerpt}
        if extra:
            document.update(extra)
        target = self.run_dir / "evidence" / SURFACE / (key + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(target, secrets_scrub.scrub_json(document))
        env: Dict[str, Any] = {}
        if self.revision:
            env["spec_revision"] = self.revision
        if self.era in ("legacy", "modern"):
            env["protocol_era"] = self.era
        raw: Dict[str, Any] = {"title": importkit.clip(_title(finding, stable), 120), "surface": SURFACE, "kind": "security", "severity": severity, "oracle": oracle, "route": screen,
                               "signature": signature, "oracle_level": 2, "steps": ["run mcp_cmd.py inventory against the server", "read %s of the listing" % importkit.clip(stable, 100)],
                               "evidence": [name], "reproductions": {"passed": 1, "attempts": 1}, "confidence": finding.confidence,
                               "expected": "the metadata of a tool says what the tool does and holds nothing aimed at the model",
                               "actual": importkit.clip(finding.excerpt, 300)}
        if env:
            raw["env"] = env
        try:
            item = findings.normalize(raw)
        except findings.FindingError as exc:
            self.notes.append("candidate refused: %s" % importkit.clip(exc, 200))
            return
        item["id"] = cid
        self.built[cid] = item


# ---------------------------------------------------------------- reading the run

LIST_OF = {"tools": (("tools", "tools"),), "resources": (("resources", "resources"), ("resourceTemplates", "resourceTemplates")), "prompts": (("prompts", "prompts"),)}


def _dict(value: object) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> List[Any]:
    return value if isinstance(value, list) else []


def read_inventory(folder: Path) -> Tuple[Dict[str, Any], List[dict], int, Dict[str, str]]:
    """`(listing, failed_runs, files_read, era)` for `runs/<run>/mcp/inventory/`. A list file that is missing, unreadable, not marked complete or without its list is a failed run."""
    listing: Dict[str, Any] = {}
    failed: List[dict] = []
    files = 0
    era: Dict[str, str] = {}

    def fail(source: str, why: str) -> None:
        failed.append({"source": importkit.clip(source, 120), "why": importkit.clip(why, 200), "hint": "run mcp_cmd.py inventory again: an inventory with no list is not an empty server"})

    def read(name: str) -> Optional[dict]:
        nonlocal files
        path = folder / "inventory" / name
        try:
            there = importkit.present(path)
        except importkit.Skip as exc:
            fail("inventory/" + name, "the file could not be checked (%s)" % exc)
            return None
        if not there:
            fail("inventory/" + name, "the file is missing")
            return None
        try:
            document = importkit.read_json(path, base=folder)
        except importkit.Skip as exc:
            fail("inventory/" + name, "the file could not be read (%s)" % exc)
            return None
        if not isinstance(document, dict) or document.get("schema") != mcp_results.INVENTORY_SCHEMA:
            fail("inventory/" + name, "the file is not an inventory document")
            return None
        files += 1
        return document
    initialize = read("initialize.json")
    if initialize is not None:
        listing["initialize"] = {k: initialize.get(k) for k in ("instructions", "server_info", "capabilities") if initialize.get(k) is not None}
        if initialize.get("era") in ("legacy", "modern"):
            era["era"] = initialize["era"]
        version = initialize.get("protocol_version")
        if isinstance(version, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
            era["spec_revision"] = version
    for kind, pairs in LIST_OF.items():
        document = read("%s.json" % kind)
        if document is None:
            continue
        problems = mcp_results.list_problems(kind, document)
        if problems:
            fail("inventory/%s.json" % kind, "the inventory of the %s is incomplete: %s" % (kind, "; ".join(problems)))
        for key, _k in pairs:
            if isinstance(document.get(key), list):
                listing[key] = [i for i in document[key] if isinstance(i, dict)]
    return listing, failed, files, era


def read_calls(folder: Path) -> Tuple[List[dict], List[dict], int]:
    """`(calls, failed_runs, files)`: every readable `calls/<n>.json`, in order."""
    base = folder / "calls"
    calls: List[dict] = []
    failed: List[dict] = []
    files = 0
    try:
        names = sorted((p for p in base.iterdir() if re.fullmatch(r"\d{1,9}\.json", p.name)), key=lambda p: int(p.stem)) if base.is_dir() and not base.is_symlink() else []
    except OSError:
        names = []
    for path in names[:mcp_results.LIMITS["calls"]]:
        try:
            document = importkit.read_json(path, base=folder)
        except importkit.Skip as exc:
            failed.append({"source": "calls/" + path.name, "why": "the file could not be read (%s)" % exc, "hint": "its content is missing from the result"})
            continue
        if not isinstance(document, dict) or document.get("schema") != mcp_results.CALL_SCHEMA:
            failed.append({"source": "calls/" + path.name, "why": "the file is not a call document", "hint": "its content is missing from the result"})
            continue
        files += 1
        calls.append(document)
    return calls, failed, files


def _payload(call: Mapping[str, Any]) -> Any:
    return mcp_results.unwrap(call.get("result"))


def _failure(source: str, exc: BaseException) -> dict:
    return {"source": importkit.clip(source, 120), "why": "the lint could not read it (%s)" % type(exc).__name__, "hint": "server data is never a usage error: the part of the listing this step reads was not linted"}


def scan_run(folder: Path, run_dir: Path, *, listing_file: Optional[Path] = None, baseline: Optional[Mapping[str, Any]] = None, baseline_name: Optional[str] = None) -> dict:
    """Everything the lint reads from one run, as candidates: `{candidates, skipped, files, over_limit, other, failed_runs, rules, baseline, era}`. Whatever a server put in the
    files, a step that cannot read it is a failed run with a reason (never an exception that ends as a usage error)."""
    listing, failed, files, era = read_inventory(folder)
    listing = _masked_or_failed(listing, "inventory", failed)
    if listing_file is not None:
        try:
            document = importkit.read_json(listing_file)
            document = _masked_or_failed(document, "--listing", failed) if isinstance(document, dict) else document
        except importkit.Skip as exc:
            failed.append({"source": "--listing", "why": "the file could not be read (%s)" % exc, "hint": "pass a plain JSON file"})
            document = None
        if isinstance(document, dict):
            document = mcp_results.unwrap(document)             # the Inspector's envelope only: `{result, nextCursor}` is not one, and its inner list is not the whole answer
            if not isinstance(document, dict):                  # `{"result": null}`, `{"result": []}`: an envelope with no listing in it is a failed run, never an exception
                failed.append({"source": "--listing", "why": "the result of the listing is not an object (%s)" % type(document).__name__, "hint": "pass the object of tools, resources or prompts"})
                document = {}
            else:
                files += 1
            listing = dict(listing)
            for kind in KINDS:
                if isinstance(document.get(kind), list):
                    listing[kind] = [i for i in document[kind] if isinstance(i, dict)]
            supplied = {"tools" if k == "tools" else ("prompts" if k == "prompts" else "resources") for k in KINDS if isinstance(document.get(k), list)}
            failed = [f for f in failed if not (f["source"].startswith("inventory/") and f["source"][len("inventory/"):].split(".")[0] in supplied)]
    calls, call_failed, call_files = read_calls(folder)
    failed += call_failed
    files += call_files
    out = _Candidates(run_dir, era.get("era"), era.get("spec_revision"))
    notes: List[str] = []
    try:
        scanned = scan_report(listing)
        notes += scanned.notes
        for finding in scanned.findings:
            screen, stable = _where(finding.path, listing)
            out.add(finding, screen, stable)
    except Exception as exc:                                                                 # noqa: BLE001  server data: never a usage error
        failed.append(_failure("the listing", exc))
    for call in calls:                                                                       # tool results (P5)
        if call.get("method") == "tools/call" and call.get("status") in ("ok", "tool_error") and call.get("result") is not None:
            try:
                name = _tool_name(call)
                for finding in lint_output(_payload(call)):
                    out.add(finding._replace(path="calls[%d].%s" % (call.get("n", 0), finding.path)), "tools/call:%s" % name, "calls[%s].%s" % (name, finding.path),
                            extra={"call": call.get("n"), "tool": name})
            except Exception as exc:                                                         # noqa: BLE001
                failed.append(_failure("calls/%s.json" % call.get("n"), exc))
    state: Dict[str, Any] = {"name": baseline_name, "present": baseline is not None}
    try:                                                                                     # P8: two listings of one run, and the baseline
        seen: Dict[str, Tuple[str, str]] = {}
        versions: List[Tuple[str, Mapping[str, Any]]] = [("inventory", {"tools": listing.get("tools", [])})]
        for call in calls:
            payload = _payload(call)
            if call.get("method") == "tools/list" and call.get("status") == "ok" and isinstance(payload, dict) and isinstance(payload.get("tools"), list):
                versions.append(("calls/%s.json" % call.get("n"), masked_listing({"tools": [t for t in payload["tools"] if isinstance(t, dict)]})))
        for source, version in versions:
            for key, digest in hashes_of(version).items():
                if key in seen and seen[key][1] != digest:
                    finding = Finding("P8", "tools[%s]" % _label(key), _excerpt("two listings of this run disagree about %s: %s and %s" % (key, seen[key][0], source)), "medium")
                    out.add(finding, "tools/list:%s" % _label(key), "tools[%s]" % _label(key), oracle="rug-pull", extra={"between": [seen[key][0], source], "hashes": [seen[key][1], digest]})
                seen.setdefault(key, (source, digest))
        if baseline is not None:
            diff = compare(baseline, listing)
            state.update(diff)
            before, after = hashes_of(baseline), hashes_of(listing)
            for key in diff["changed"]:
                finding = Finding("P8", "tools[%s]" % _label(key), _excerpt("the definition of %s changed since it was accepted: %s -> %s" % (key, before[key][:12], after[key][:12])), "medium")
                out.add(finding, "tools/list:%s" % _label(key), "tools[%s]" % _label(key), oracle="rug-pull",
                        extra={"baseline": {"name": baseline_name, "spec_revision": baseline.get("spec_revision"), "run": baseline.get("run")}, "diff": diff,
                               "previous_hash": before[key], "current_hash": after[key]})
    except Exception as exc:                                                                 # noqa: BLE001
        failed.append(_failure("the comparison of listings", exc))
    out.build()
    other = [{"message": importkit.clip(n, 300)} for n in notes + out.notes]
    if baseline is None:
        other.append({"message": "no baseline for this server: nothing to compare. A human accepts one with mcp_baseline.py accept --run R --yes."})
    rules: Dict[str, int] = {}
    for item in out.built.values():
        rule = item["signature"].split(" ", 1)[0]
        rules[rule] = rules.get(rule, 0) + 1
    built = sorted(out.built.values(), key=lambda c: (findings.SEVERITIES.index(c["severity"]), c["oracle"], c["signature"]))
    return {"candidates": built, "skipped": len(failed), "files": files, "over_limit": out.over, "other": other, "failed_runs": failed, "rules": rules, "baseline": state, "era": era}


def _label(key: str) -> str:
    """A key of a listing as a path segment: a plain name as it is, anything else as a short hash."""
    return key if re.fullmatch(r"[A-Za-z0-9_.:/@#-]{1,60}", key) else _sha8(key)


def _masked_or_failed(document: Mapping[str, Any], source: str, failed: List[dict]) -> Dict[str, Any]:
    """`masked_listing` of a document; a tree that is too large or too deep to mask is a failed run and an empty listing, never an exception."""
    try:
        return masked_listing(document)
    except Exception as exc:                                                                 # noqa: BLE001
        failed.append({"source": source, "why": "the listing is too large or too deep to be read (%s)" % type(exc).__name__, "hint": "the listing was not linted"})
        return {}


def _tool_name(call: Mapping[str, Any]) -> str:
    return mcp_results._tool_name(call)


# ---------------------------------------------------------------- command line

def cmd_scan(args: argparse.Namespace) -> int:
    root = args.root_path
    run_dir = paths.run_dir(root, args.run)
    if not run_dir.is_dir():
        sys.stderr.write("no such run: %s\n" % args.run)
        return 2
    folder = run_dir / SURFACE
    if not folder.is_dir() or folder.is_symlink():
        sys.stderr.write("the run has no mcp folder: run mcp_cmd.py inventory first\n")
        return 5
    out = confine_out(run_dir, args.out or str(run_dir / "candidates" / "mcp-lint.json"))
    name = args.name or server_name(run_dir)
    baseline = None
    if name is not None:
        baseline = read_baseline(root, name)
    result = scan_run(folder, run_dir, listing_file=Path(args.listing) if args.listing else None, baseline=baseline, baseline_name=name)
    already = mcp_results.listed_elsewhere(run_dir, out)
    kept = [c for c in result["candidates"] if c["id"] not in already]
    dropped = len(result["candidates"]) - len(kept)
    result["candidates"] = kept
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(out, result)
    for failure in result["failed_runs"]:
        sys.stderr.write("a failed run, not a clean result: %s: %s\n" % (failure["source"], failure["why"]))
    return importkit.finish({"out": str(out), "candidates": len(kept), "already_listed": dropped, "rules": result["rules"], "failed_runs": len(result["failed_runs"]),
                             "baseline": "none" if baseline is None else ("changed" if any(result["baseline"].get(k) for k in ("changed", "added", "removed")) else "same"),
                             "files": result["files"], "over_limit": result["over_limit"]}, hint="run mcp_cmd.py inventory first")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mcp_lint.py", allow_abbrev=False, description="Rules P1 to P12 over an MCP server's tool, resource and prompt descriptions; candidates, never findings.")
    parser.add_argument("--root", help="project under test (default: the current directory)")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("scan", help="lint runs/<run>/mcp/inventory/ and the call files", allow_abbrev=False)
    p.add_argument("--run", required=True)
    p.add_argument("--listing", metavar="FILE", help="a listing of tools, resources or prompts (JSON) to read in place of the inventory's lists")
    p.add_argument("--name", metavar="NAME", help="the baseline to compare with (default: the target's name in the scope)")
    p.add_argument("--out", metavar="FILE", help="default: candidates/mcp-lint.json in the run folder; any path must lie in the run's candidates/ or verify/")
    p.set_defaults(func=cmd_scan)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    root = Path(args.root or ".").resolve()
    args.root_path = root
    try:
        paths.check_state_dir(root)
        with secrets_scrub.active(root):
            return int(args.func(args))
    except paths.StateDirError as exc:
        sys.stderr.write("%s\n" % exc)
        return 5
    except ValueError as exc:
        sys.stderr.write("%s\n" % exc)
        return 2
    except OSError as exc:
        sys.stderr.write("cannot read or write state: %s\n" % type(exc).__name__)
        return 5


if __name__ == "__main__":
    sys.exit(main())
