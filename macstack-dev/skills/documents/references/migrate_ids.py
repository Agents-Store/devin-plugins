# -*- coding: utf-8 -*-
"""Moving a project from the old id form to the new one: `C-14` → `CC-14`, `A27` → `QA27`.

## Why

The old form did not say in which file to look for a record, and it reused letters:
`T-19` was a shop team's case, while the `T` in `M15-T11` was a task. The project owner
read the code and could tell neither the file nor the kind of record from it.

The new form puts the file's letter first: `C` is case (`client/USER-CASES.md`),
`Q` is question (`client/OPEN-QUESTIONS.md`). The second letter stays as before and
means the same as before: the role for a case, the addressee for a question.

## Why a blind regex is NOT acceptable here

`^[A-Z]-\\d{2}$` matches more than our cases. In a live project the ids of SOMEONE ELSE'S document
are written in the same form: the customer's German technical specification
(`E-05`, `A-08`, `NF-07`). By renaming them we would have broken a reference to a paper
we do not own, and done it silently.

So the script **first reads the declarations**, the headings in `USER-CASES.md` and
`OPEN-QUESTIONS.md`, and renames exactly the ids declared there.
Everything else, even what matches by form, is not touched.

## What is never touched

`inbox/` and `history/handoffs/` are the customer's material and the packages already sent to him.
Both are immutable by macstack's design: a package given to the client carries
the ids the client read, and rewriting them retroactively means putting
his copy out of sync with ours without a trace.

## How to run

    python3 migrate_ids.py <project root>            # show, change nothing
    python3 migrate_ids.py <project root> --apply     # rewrite

A second run is idempotent: `CC-14` no longer fits the old pattern.
"""
from __future__ import print_function

import io
import os
import re
import sys

MACSTACK = 'macstack'
# Names of DIRECTORIES we do not enter. They are compared as path components at
# any depth, not as a prefix from the root: the immutable lies inside
# `macstack/`, and comparing with the start of the path would silently skip it.
NEVER_DIRS = ('inbox', 'handoffs', 'node_modules', '.git', '.next', 'dist',
              'build', 'coverage', '.turbo', '.claude', '.codex', '.venv',
              '__pycache__')
EXT = ('.md', '.json', '.jsonl', '.ts', '.tsx', '.js', '.jsx', '.html')

CASE_HEADING = re.compile(r'^#{2,6}\s+~*([A-Z]-[0-9]{2})~*\s*[·.]', re.M)
OPEN_HEADING = re.compile(r'^#{2,6}\s+~*([AB][0-9]+)~*\s*[·.—-]', re.M)
# The same headings, already converted. They are needed for the CATCH-UP pass over folders
# that the ordinary run does not touch: by that moment client/ is already in the new form,
# and there is nowhere left to read the old form from.
CASE_DONE = re.compile(r'^#{2,6}\s+~*C([A-Z]-[0-9]{2})~*\s*[·.]', re.M)
OPEN_DONE = re.compile(r'^#{2,6}\s+~*Q([AB][0-9]+)~*\s*[·.—-]', re.M)


def declared(root):
    """-> (cases, open questions): exactly the ids DECLARED by headings."""
    def read(rel):
        p = os.path.join(root, MACSTACK, rel)
        if not os.path.exists(p):
            return ''
        return io.open(p, encoding='utf-8', errors='replace').read()

    uc = read(os.path.join('client', 'USER-CASES.md'))
    oq = read(os.path.join('client', 'OPEN-QUESTIONS.md'))
    cases = set(CASE_HEADING.findall(uc)) or set(CASE_DONE.findall(uc))
    opens = set(OPEN_HEADING.findall(oq)) or set(OPEN_DONE.findall(oq))
    return cases, opens


def rename_map(cases, opens):
    """-> (everywhere, only-in-macstack): two sets, and the split is NOT cosmetic.

    A case carries a hyphen (`C-14`, `T-19`). The form is peculiar enough to
    occur only where it was written, so cases are renamed in
    the whole tree, including test names and comments in code, which must
    remain references to an existing record.

    An open item is a bare letter with digits (`A4`, `B3`), and outside `macstack/` this
    means something quite different. Measured on a live project:

        src/pdf/InvoiceDocument.tsx:441   <Page size="A4" …>
        tests/int/helpers/pdf-text.ts:189 export const A4 = { width: 595.28, … }

    The first is the page size of an issued invoice, the second an exported
    constant referenced by four tests. Renaming either of them
    breaks PDF generation silently: the type does not object, the string simply stops being a
    format Playwright knows. So open items are edited only
    inside `macstack/`, where `A4` means nothing but a question for the customer.
    """
    everywhere = dict((cid, 'C' + cid) for cid in cases)
    macstack_only = dict((oid, 'Q' + oid) for oid in opens)
    return everywhere, macstack_only


def walkable(root, sent=False):
    for base, dirs, files in os.walk(root):
        parts = os.path.relpath(base, root).split(os.sep)
        blocked = NEVER_DIRS if not sent else tuple(
            d for d in NEVER_DIRS if d not in ('inbox', 'handoffs'))
        if any(part in blocked for part in parts):
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs
                   if d not in blocked
                   and not os.path.exists(os.path.join(base, d, '.git'))]
        for f in files:
            if f.endswith(EXT):
                yield os.path.join(base, f)


def main():
    argv = [a for a in sys.argv[1:] if not a.startswith('-')]
    apply_ = '--apply' in sys.argv[1:]
    # `history/handoffs/` and `inbox/` are untouchable by default: the first are copies
    # of what the customer HAS ALREADY read, the second his own words. Rewriting
    # them means claiming we sent something other than what we sent. They are opened
    # only by an explicit flag and only by the owner's decision: he may have his own
    # reasons to prefer a single code across the whole tree over a divergence from the archive.
    sent = '--include-sent' in sys.argv[1:]
    if any(a in ('-h', '--help') for a in sys.argv[1:]) or not argv:
        print(__doc__)
        return 0
    root = argv[0]

    docs = [os.path.join(root, MACSTACK, 'client', n)
            for n in ('USER-CASES.md', 'OPEN-QUESTIONS.md')]
    if not any(os.path.exists(d) for d in docs):
        print('в %s нет ни USER-CASES.md, ни OPEN-QUESTIONS.md — это не проект macstack' % root)
        return 1

    cases, opens = declared(root)
    if not cases and not opens:
        # The documents are in place, but there is not one id of the OLD form in the headings. This is a
        # normal outcome of a second run, not a refusal: exit code 1 here
        # would look in the caller's script like a broken migration.
        print('старой формы id в заголовках нет — проект уже переведён, делать нечего')
        return 0
    everywhere, macstack_only = rename_map(cases, opens)

    def build(mapping):
        if not mapping:
            return None
        # Longest first: protection on top of `\b`, not instead of it.
        keys = sorted(mapping, key=len, reverse=True)
        return re.compile(r'\b(' + '|'.join(re.escape(k) for k in keys) + r')\b')

    re_all = build(everywhere)
    re_ms = build(dict(everywhere, **macstack_only))

    # `roles[].cases` in macstack.json are TEMPLATES (`C-*`), not ids, and the id
    # regex does not catch them. Without this fix the lint after migration
    # reports "cases C-* belong to no role" and "glob 'C-*' matches no
    # heading", that is, the role loses its cases.
    letters = sorted({cid.split('-', 1)[0][-1] for cid in cases})
    re_glob = (re.compile(r'\b(' + '|'.join(letters) + r')-\*')
               if letters else None)

    print('объявлено кейсов: %d, вопросов: %d' % (len(cases), len(opens)))
    print('кейсы правятся везде; вопросы — только внутри %s/ (вне её A4 это размер страницы)'
          % MACSTACK)
    ms_root = os.path.join(os.path.abspath(root), MACSTACK)
    touched, total = 0, 0
    for path in walkable(root, sent):
        inside = os.path.abspath(path).startswith(ms_root + os.sep)
        rx = re_ms if inside else re_all
        mapping = dict(everywhere, **macstack_only) if inside else everywhere
        if rx is None:
            continue
        try:
            text = io.open(path, encoding='utf-8', errors='replace').read()
        except IOError:
            continue
        new, n = rx.subn(lambda m: mapping[m.group(1)], text)
        if inside and re_glob is not None:
            new, g = re_glob.subn(lambda m: 'C' + m.group(1) + '-*', new)
            n += g
        if n:
            touched += 1
            total += n
            print('%5d  %s' % (n, os.path.relpath(path, root)))
            if apply_:
                with io.open(path, 'w', encoding='utf-8') as f:
                    f.write(new)

    print('\nфайлов: %d, замен: %d' % (touched, total))
    if total == 0:
        # Zero replacements with a NON-EMPTY map is a normal outcome of a repeat run, not
        # a refusal. It used to be caught by an empty map, but the map is now also built
        # from the new form (for the catch-up pass), so the signal became zero.
        print('старой формы не осталось — проект уже переведён, делать нечего')
        return 0
    if not apply_:
        print('это показ. чтобы переписать — добавьте --apply')
    else:
        print('переписано. дальше: пересобрать generated/ и прогнать линт')
    return 0


if __name__ == '__main__':
    sys.exit(main())
