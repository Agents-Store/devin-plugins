"""The healer check: a healed Playwright spec may differ from the failing one only in locators, waits and timeouts.

`check(before, after)` tokenizes both specs with a small single-pass JavaScript/TypeScript tokenizer (comments are
dropped) and compares them after three normalisations:

1. a statement that only waits is dropped: `[await] page.waitForTimeout(...)`, `.waitForLoadState(...)`,
   `.waitForSelector(...)`, and `<locator>.waitFor(...)`;
2. a `timeout: <number>` property is dropped, and an object literal that this leaves empty goes with it, so
   `.click({ timeout: 10000 })` equals `.click()`;
3. a locator chain (the receiver identifier followed by `.locator`, `.getBy*`, `.frameLocator`, `.nth`, `.first`, `.last`,
   `.filter`, `.and`, `.or` calls) collapses into one token, but only where an interaction or a wait is called on it
   directly (`<chain>.click(...)`, `.fill`, `.type`, `.pressSequentially`, `.press`, `.check`, `.uncheck`,
   `.setChecked`, `.selectOption`, `.setInputFiles`, `.hover`, `.tap`, `.focus`, `.blur`, `.clear`, `.dragTo`,
   `.scrollIntoViewIfNeeded`, `.waitFor`). Every other chain stays verbatim: a declaration's initializer, a function
   argument, a return value, a read whose result can be asserted (`textContent`, `inputValue`, `count`, ...).

An `expect(...)` expression with its whole call chain (`.not`, `.toHaveText(...)`) stays verbatim, so an assertion, its
locator and its expected value cannot change; neither can `test.skip`, `expect.soft` or `.not`. A locator kept in a
variable, or passed to a helper that asserts on it, cannot change either, so a heal of such a locator is refused: write
the locator inline at the action. A spec that binds `expect` to another name (an import `as`, a destructuring, an
assignment, a parameter, `expect.configure(...)`, `test.expect` held in a name) is refused, because the assertions
could then no longer be told apart. The arguments of a
locator call or of a dropped wait may hold plain values only: a banned word (`expect`, `test`, `function`, `eval`, `new`,
`require`, `import`, `await`, `delete`, `yield`, `async`, `class`), an arrow, an assignment, a call that is not itself a
locator call, or a call of a call make the chain or the statement stay verbatim, which then shows up as a difference.
This is a token comparison, not a parser: a spec that a human changed in other ways is simply refused, and a refused
heal becomes a finding candidate, never an edit.

Exit codes: 0 the change is allowed; 4 it is not, or a spec cannot be tokenized; 5 a file cannot be read.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import re
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

_HERE = Path(__file__).resolve().parent
for _folder in (_HERE, _HERE.parents[1] / "deep-qa" / "scripts"):
    if str(_folder) not in sys.path:
        sys.path.insert(0, str(_folder))

from common import paths  # noqa: E402,F401  (puts the guard's scripts on sys.path)
from masking import mask_text  # noqa: E402

MAX_FILE_BYTES = 2097152
Token = Tuple[str, str]

LOC = ("loc", "<LOC>")
WAIT_ALONE = ("waitForTimeout", "waitForLoadState", "waitForSelector")
BANNED_WORDS = frozenset(("expect", "test", "function", "eval", "new", "require", "import", "await", "delete", "yield",
                          "async", "class"))
BANNED_PUNCT = frozenset(("=>", "=", "+=", "-=", "*=", "/=", "%=", "**=", "<<=", ">>=", ">>>=", "&=", "|=", "^=", "&&=",
                          "||=", "??=", "++", "--"))
HEADER_WORDS = frozenset(("if", "for", "while", "with", "switch", "catch"))
KEYWORD_BEFORE_REGEX = frozenset(("return", "typeof", "instanceof", "in", "of", "new", "delete", "void", "throw", "case",
                                  "do", "else", "yield", "await"))
NOT_A_STATEMENT_START = KEYWORD_BEFORE_REGEX | HEADER_WORDS | frozenset(("extends", "export", "default", "async"))
INTERACTIONS = frozenset(("click", "dblclick", "fill", "type", "pressSequentially", "press", "check", "uncheck",
                          "setChecked", "selectOption", "setInputFiles", "hover", "tap", "focus", "blur", "clear",
                          "dragTo", "scrollIntoViewIfNeeded", "waitFor"))
BINARY_WORDS = frozenset(("instanceof", "in", "of", "as", "satisfies"))


class TokenizeError(ValueError):
    """A spec cannot be read: an unterminated string, template, comment or regular expression, or unbalanced brackets."""


class AliasError(TokenizeError):
    """A spec binds `expect` to another name, so its assertions cannot be told apart."""


# ---------------------------------------------------------------- the tokenizer

_OPERATORS = ("...", "===", "!==", "**=", "<<=", ">>=", ">>>", "&&=", "||=", "??=", "=>", "==", "!=", "<=", ">=", "&&",
              "||", "??", "?.", "++", "--", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "**", "<<", ">>")
_SCAN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<line>//[^\n]*)
  | (?P<block>/\*)
  | (?P<str>'(?:[^'\\\n]|\\[\s\S])*'|"(?:[^"\\\n]|\\[\s\S])*")
  | (?P<quote>['"])
  | (?P<tpl>`)
  | (?P<num>0[xX][0-9a-fA-F_]+n?|0[bBoO][0-7_]+n?|(?:\d[\d_]*(?:\.[\d_]*)?|\.\d[\d_]*)(?:[eE][+-]?\d+)?n?)
  | (?P<id>(?:[^\W\d]|\$)(?:\w|\$)*)
  | (?P<op>%s|[\s\S])
""" % "|".join(re.escape(op) for op in _OPERATORS), re.X)
_REGEX = re.compile(r"/(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[A-Za-z]*")
_CHUNK = re.compile(r"(?:[^`\\$]|\\[\s\S]|\$(?!\{))*")


def _regex_allowed(prev: Optional[Token]) -> bool:
    if prev is None:
        return True
    kind, value = prev
    if kind in ("num", "str", "tpl", "re"):
        return False
    if kind == "id":
        return value in KEYWORD_BEFORE_REGEX
    return value not in (")", "]", "}", "++", "--")


def tokens(text: str) -> List[Token]:
    """The tokens of `text` as `(kind, value)` pairs, kind one of `id`, `num`, `str`, `tpl`, `re`, `p`. Comments are
    dropped. A template literal is a `tpl` token per literal chunk with its `${` ... `}` expressions tokenized between
    them. TokenizeError for an unterminated string, template, comment or regular expression."""
    out: List[Token] = []
    stack: List[int] = []          # one brace depth per open `${`
    i, n = 0, len(text)

    def chunk(start: int) -> int:
        """Read a template chunk from `start`; returns the index after the delimiter that ends it."""
        end = _CHUNK.match(text, start).end()
        out.append(("tpl", text[start:end]))
        if text.startswith("${", end):
            out.append(("p", "${"))
            stack.append(0)
            return end + 2
        if text.startswith("`", end):
            return end + 1
        raise TokenizeError("unterminated template literal")

    while i < n:
        m = _SCAN.match(text, i)
        kind = m.lastgroup
        i = m.end()
        if kind == "ws" or kind == "line":
            continue
        if kind == "block":
            end = text.find("*/", i)
            if end < 0:
                raise TokenizeError("unterminated comment")
            i = end + 2
        elif kind == "str":
            out.append(("str", m.group()))
        elif kind == "quote":
            raise TokenizeError("unterminated string")
        elif kind == "tpl":
            i = chunk(i)
        elif kind == "num":
            out.append(("num", m.group()))
        elif kind == "id":
            out.append(("id", m.group()))
        else:
            op = m.group()
            if op == "/":
                if _regex_allowed(out[-1] if out else None):
                    found = _REGEX.match(text, i - 1)
                    if found is None:
                        raise TokenizeError("unterminated regular expression")
                    out.append(("re", found.group()))
                    i = found.end()
                else:
                    out.append(("p", "/" if not text.startswith("=", i) else "/="))
                    i += 1 if text.startswith("=", i) else 0
            elif stack and op == "}" and stack[-1] == 0:
                stack.pop()
                out.append(("p", "}"))
                i = chunk(i)
            else:
                if stack and op == "{":
                    stack[-1] += 1
                elif stack and op == "}":
                    stack[-1] -= 1
                out.append(("p", op))
    if stack:
        raise TokenizeError("unterminated template expression")
    return out


# ---------------------------------------------------------------- the normalisation

def _is(token: Optional[Token], value: str) -> bool:
    return token is not None and token[0] == "p" and token[1] == value


def _chain_method(name: str) -> bool:
    return name in ("locator", "frameLocator", "nth", "first", "last", "filter", "and", "or") or name.startswith("getBy")


def _pairs(toks: List[Token]) -> Tuple[List[int], List[bool]]:
    """The matching `)` of every `(` (-1 elsewhere), and whether a `)` closes the header of `if`/`for`/`while`/...
    TokenizeError for unbalanced parentheses."""
    match = [-1] * len(toks)
    header = [False] * len(toks)
    stack: List[int] = []
    for k, (kind, value) in enumerate(toks):
        if kind != "p":
            continue
        if value == "(":
            stack.append(k)
        elif value == ")":
            if not stack:
                raise TokenizeError("unbalanced parentheses")
            opened = stack.pop()
            match[opened] = k
            before = toks[opened - 1] if opened else None
            header[k] = before is not None and before[0] == "id" and before[1] in HEADER_WORDS
    if stack:
        raise TokenizeError("unbalanced parentheses")
    return match, header


def _bad_prefix(toks: List[Token]) -> List[int]:
    """`prefix[k]` counts the tokens before index k that may not appear in a locator or wait argument."""
    prefix = [0] * (len(toks) + 1)
    for k, (kind, value) in enumerate(toks):
        bad = False
        if kind == "id":
            bad = value in BANNED_WORDS
        elif kind == "p":
            if value in BANNED_PUNCT:
                bad = True
            elif value == "(" and k:
                pk, pv = toks[k - 1]
                if pk == "p":
                    bad = pv in (")", "]")
                elif pk == "id":
                    bad = not (k >= 2 and _is(toks[k - 2], ".") and _chain_method(pv))
                else:
                    bad = True
        prefix[k + 1] = prefix[k] + (1 if bad else 0)
    return prefix


def _expect_aliases(toks: List[Token]) -> Optional[str]:
    """Why a spec binds `expect` to another name, or None. `expect` may be called (`expect(`, `expect.soft(`, `test.expect(`)
    and named in an import list; anything else (`expect as e`, `const { expect } = x`, `const e = expect...`,
    `expect.configure(...)`, a parameter, an argument) is a binding."""
    braces: List[bool] = []                 # whether each open `{` is an import or export list
    for k, (kind, value) in enumerate(toks):
        if kind == "p" and value == "{":
            before = toks[max(0, k - 6):k]
            names = [v for _, v in before]
            braces.append(bool(names) and (names[-1] in ("import", "export") or names[-2:] == ["import", "type"]
                                           or (names[-1] == "," and "import" in names)))
        elif kind == "p" and value == "}":
            if braces:
                braces.pop()
        elif kind == "id" and value == "expect":
            prev = toks[k - 1] if k else None
            nxt = toks[k + 1] if k + 1 < len(toks) else None
            after = toks[k + 2] if k + 2 < len(toks) else None
            if nxt == ("id", "as") or prev == ("id", "as"):
                return "`expect` renamed with `as`"
            if _is(nxt, "("):
                continue
            if _is(prev, "."):
                return "`.expect` is held in a name"
            if _is(nxt, ".") and after == ("id", "configure"):
                return "`expect.configure` returns another `expect`"
            if _is(nxt, ".") and after is not None and after[0] == "id":
                if k + 3 < len(toks) and _is(toks[k + 3], "("):
                    continue
                return "`expect.%s` is held in a name" % after[1]
            if nxt is not None and nxt[0] == "p" and nxt[1] in (",", "}") and braces and braces[-1]:
                continue
            return "`expect` is bound to another name or passed around"
    return None


def _drop_timeouts(toks: List[Token]) -> List[Token]:
    """Remove `timeout: <number>` properties, and the object literal that this leaves empty."""
    out: List[Token] = []
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        if (t == ("id", "timeout") and i + 3 < n + 1 and i + 2 < n and _is(toks[i + 1], ":") and toks[i + 2][0] == "num"
                and out and out[-1][0] == "p" and out[-1][1] in ("{", ",")
                and i + 3 < n and toks[i + 3][0] == "p" and toks[i + 3][1] in (",", "}")):
            i += 3
            if _is(toks[i], ","):
                i += 1
            elif out[-1][1] == ",":
                out.pop()
            if (out and _is(out[-1], "{") and i < n and _is(toks[i], "}") and len(out) >= 2
                    and out[-2][0] == "p" and out[-2][1] in ("(", ",") and i + 1 < n
                    and toks[i + 1][0] == "p" and toks[i + 1][1] in (")", ",")):
                out.pop()
                i += 1
                if _is(toks[i], ","):
                    i += 1
                elif out[-1][1] == ",":
                    out.pop()
            continue
        out.append(t)
        i += 1
    return out


class _Normalizer:
    def __init__(self, toks: List[Token]) -> None:
        self.t = toks
        self.n = len(toks)
        self.match, self.header = _pairs(toks)
        self.bad = _bad_prefix(toks)
        self.out: List[Token] = []
        self.last_header = False

    def clean(self, open_index: int) -> bool:
        """Whether the argument list that opens at `open_index` holds plain values only."""
        close = self.match[open_index]
        return self.bad[close] - self.bad[open_index + 1] == 0

    def emit(self, token: Token, header: bool = False) -> None:
        self.out.append(token)
        self.last_header = header

    def at_statement_start(self) -> bool:
        if not self.out:
            return True
        kind, value = self.out[-1]
        if kind == "p":
            if value == ")":
                return not self.last_header
            return value in (";", "{", "}", "]")
        if kind == "id":
            return value not in NOT_A_STATEMENT_START
        return True

    def expect_end(self, i: int) -> int:
        """The end of the call chain that starts at the `expect` identifier at `i`."""
        j = i + 1
        while j < self.n:
            t = self.t[j]
            if t[0] == "p" and t[1] in (".", "?.") and j + 1 < self.n and self.t[j + 1][0] == "id":
                j += 2
            elif _is(t, "("):
                j = self.match[j] + 1
            else:
                break
        return j

    def chain_end(self, i: int) -> int:
        """The end of the clean locator calls that follow the identifier at `i`; `i` itself when there are none."""
        j = i + 1
        while (j + 2 < self.n and _is(self.t[j], ".") and self.t[j + 1][0] == "id" and _chain_method(self.t[j + 1][1])
               and _is(self.t[j + 2], "(") and self.clean(j + 2)):
            j = self.match[j + 2] + 1
        return j

    def interaction_at(self, j: int) -> bool:
        """Whether an interaction or a wait is called at `j`: `.click(`, `.fill(`, `.waitFor(` ..."""
        t = self.t
        return (j + 2 < self.n and _is(t[j], ".") and t[j + 1][0] == "id" and t[j + 1][1] in INTERACTIONS
                and _is(t[j + 2], "("))

    def wait_end(self, i: int) -> int:
        """The end of a statement that only waits and starts at `i`, or -1."""
        t, n = self.t, self.n
        j = i + 1 if t[i] == ("id", "await") else i
        if j >= n or t[j][0] != "id":
            return -1
        j += 1
        calls = False
        while j + 1 < n and _is(t[j], ".") and t[j + 1][0] == "id":
            name = t[j + 1][1]
            if j + 2 < n and _is(t[j + 2], "("):
                if not self.clean(j + 2):
                    return -1
                close = self.match[j + 2]
                if name == "waitFor" or (name in WAIT_ALONE and not calls):
                    return self._statement_end(close + 1)
                if not _chain_method(name):
                    return -1
                calls = True
                j = close + 1
            elif calls:
                return -1
            else:
                j += 2
        return -1

    def _statement_end(self, j: int) -> int:
        t = self.t
        if j >= self.n:
            return j
        kind, value = t[j]
        if kind == "p":
            if value == ";":
                return j + 1
            return j if value in ("}", "{") else -1
        if kind == "id" and value in BINARY_WORDS:
            return -1
        return j

    def run(self) -> List[Token]:
        t, n = self.t, self.n
        i = 0
        while i < n:
            token = t[i]
            if token == ("id", "expect"):
                j = self.expect_end(i)
                self.out.extend(t[i:j])
                self.last_header = self.header[j - 1]
                i = j
                continue
            if token[0] == "id" and self.at_statement_start():
                j = self.wait_end(i)
                if j >= 0:
                    i = j
                    continue
            if token[0] == "id":
                j = self.chain_end(i)
                if j > i + 1 and self.interaction_at(j):
                    self.emit(token)
                    self.emit(LOC)
                    i = j
                    continue
            self.emit(token, self.header[i])
            i += 1
        return self.out


def normalized(text: str) -> List[str]:
    """The comparison form of a spec: its tokens, with waits, timeouts and locators normalised. TokenizeError when the
    spec cannot be read."""
    raw = tokens(text)
    alias = _expect_aliases(raw)
    if alias is not None:
        raise AliasError(alias)
    toks = _drop_timeouts(raw)
    return [value if kind not in ("tpl",) else "`%s`" % value for kind, value in _Normalizer(toks).run()]


# ---------------------------------------------------------------- the check

def _show(items: Sequence[str]) -> str:
    return mask_text(" ".join(items))[:160]


def check(before: str, after: str) -> Tuple[bool, str]:
    """`(True, why)` when `after` differs from `before` only in locators, waits, timeouts and comments; else
    `(False, reason)` naming the first difference, masked. A spec that cannot be tokenized is never allowed."""
    try:
        old = normalized(before)
        new = normalized(after)
    except AliasError as exc:
        return False, "a spec binds `expect` to another name (%s): the healer cannot tell its assertions apart" % mask_text(str(exc))
    except TokenizeError as exc:
        return False, "a spec cannot be read: %s" % mask_text(str(exc))
    if old == new:
        return True, "only locators, waits, timeouts or comments changed"
    k = 0
    for k, (a, b) in enumerate(zip(old, new)):
        if a != b:
            break
    else:
        k = min(len(old), len(new))
    start = max(0, k - 3)
    return False, ("the specs differ beyond locators, waits and timeouts at token %d: before `%s`, after `%s`"
                   % (k, _show(old[start:k + 4]) or "(end)", _show(new[start:k + 4]) or "(end)"))


# ---------------------------------------------------------------- command line

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="heal_check.py", description="Accept a healed spec only when it changed "
                                     "locators, waits or timeouts (exit 0), else exit 4.")
    parser.add_argument("--before", required=True, metavar="FILE", help="the spec that failed")
    parser.add_argument("--after", required=True, metavar="FILE", help="the healed spec")
    return parser


def _read(path: str) -> str:
    with open(path, "rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("%s is larger than %d bytes" % (Path(path).name, MAX_FILE_BYTES))
    return data.decode("utf-8", "replace")


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        args = build_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    try:
        before, after = _read(args.before), _read(args.after)
    except (OSError, ValueError) as exc:
        sys.stderr.write("cannot read a spec: %s\n" % (exc if isinstance(exc, ValueError) else type(exc).__name__))
        return 5
    ok, reason = check(before, after)
    sys.stdout.write("%s\n" % reason) if ok else sys.stderr.write("%s\n" % reason)
    return 0 if ok else 4


if __name__ == "__main__":
    sys.exit(main())
