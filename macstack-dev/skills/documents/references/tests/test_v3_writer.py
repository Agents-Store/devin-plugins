#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The three properties that define the v3 writer, plus the two regressions
the cardinality census exists to hold.

Run: python3 skills/documents/references/tests/test_v3_writer.py

Why unittest and not pytest: this plugin ships with no dependencies, and a test
suite that cannot run on the machine it validates is not a test suite.

P1  identity          — load_doc(p).text() is the file, byte for byte.
P2  idempotent write  — writing a field its current value changes nothing.
P3  emit determinism  — same arguments, same bytes.

P1 is nearly free and only guards the reader. P2 is the one that can break, and
it is the property that makes `sync --write` safe: 75% of a live client document
is prose no model represents, so a writer that re-renders destroys it. The
comparison is on the PARSED value, never on bytes — 'kritichno' and 'Kritichno.' (Russian "critical")
are the same priority, and a cron the human wrote bare must not gain backticks.
"""
import glob, io, os, sys, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import v3

# The corpus the tests run on: its OWN, lying next to them.
#
# Here stood an absolute path to someone else's working project, with a user name
# and a client name, in a public repository. It broke the test in two ways
# at once, and both were measured 2026-08-27:
#
#   on that machine   15 tests, one red: the census numbers were taken from LIVE
#                     documents, and they legitimately grow (triggers went to 61
#                     from 57, questions 28 from 26, screens 39 from 37).
#                     A test that goes red from normal work stops being
#                     read;
#   on any other      there is no directory, the glob is empty, DOCS is empty, and twelve tests
#                     of fifteen ARE SIMPLY NOT CREATED, because they are
#                     generated from the documents. The run prints
#                     `Ran 3 tests ... OK`. Green, and nothing checked.
#
# The second is worse than the first: the test did not fail for someone else, it silently ceased to exist.
# Exactly the class this plugin's LEARNINGS.md warns about: an empty
# result taken for "there is nothing there" instead of "I could not read it".
#
# `corpus/` is an invented bicycle rental, six documents, minimal but
# of the real shape: they hold all THREE kinds of pointer binding for which the
# census exists (identity, container, absence). MACSTACK_FIXTURE
# still works, so the tests can be run against a real project,
# but by default the plugin checks itself on its own.
CORPUS = os.path.join(HERE, 'corpus')
CLIENT = os.environ.get('MACSTACK_FIXTURE') or CORPUS

# The README.md next to the corpus is an explanation for a human, not a v3 document, and
# `*.md` picks it up. Caught by the `assert` below the same minute the
# README was written: that is what the assert is for.
DOCS = sorted(d for d in glob.glob(os.path.join(CLIENT, '*.md'))
              if os.path.basename(d) != 'README.md')

if not DOCS:
    raise SystemExit('нет документов в %s — прогон остановлен.\n'
                     'Пустой корпус даёт три зелёных теста вместо пятнадцати, '
                     'и это выглядит как успех.' % CLIENT)

# The census was taken from corpus/. A change here is never a reason to weaken the test:
# it means the pointer binding shifted, and quietly that happens in exactly
# one way: someone invented an entry in the spec to satisfy a lint
# rule.
#
#   identity    AUTOMATION, OVERVIEW, USER-CASES   heading id == pointer id
#   container   UX-UI                              3 screens -> 2 areas
#   absence     OPEN-QUESTIONS                     1 struck-through item without a pointer
CENSUS = {
    'AUTOMATION.md':     dict(headings=4, pointers=4, targets=4, same=4, none=0),
    'HANDBOOK.md':       dict(headings=0, pointers=0, targets=0, same=0, none=0),
    'OPEN-QUESTIONS.md': dict(headings=3, pointers=2, targets=2, same=2, none=1),
    'OVERVIEW.md':       dict(headings=2, pointers=2, targets=2, same=2, none=0),
    'USER-CASES.md':     dict(headings=3, pointers=3, targets=3, same=3, none=0),
    'UX-UI.md':          dict(headings=3, pointers=3, targets=2, same=0, none=0),
}

# The corpus must STAY complete: if somebody's edit drops a document from it, the
# corresponding tests will vanish as quietly as they did with an empty path.
assert sorted(os.path.basename(d) for d in glob.glob(os.path.join(CORPUS, '*.md'))
              if os.path.basename(d) != 'README.md') == sorted(CENSUS), \
    'corpus/ и CENSUS разошлись по составу документов'


def read(p):
    return io.open(p, encoding='utf-8').read()


class P1Identity(unittest.TestCase):
    """The document is its lines. Reading then writing changes nothing."""


class P2IdempotentWrite(unittest.TestCase):
    """Writing a field the value it already holds must not touch the file."""


class P3EmitDeterminism(unittest.TestCase):
    def test_emit_entity_is_deterministic(self):
        a = v3.emit_entity('case', 'C-16', u'Проверка',
                           fields={'priority': 'important', 'screens': ['a', 'b']},
                           lang='ru')
        b = v3.emit_entity('case', 'C-16', u'Проверка',
                           fields={'priority': 'important', 'screens': ['a', 'b']},
                           lang='ru')
        self.assertEqual(a, b)


class LabelsDeclared(unittest.TestCase):
    """Every bullet label in the corpus reverses to a field key.

    Measured before the fix: 103 of 430 labels did not — 66 in AUTOMATION.md
    alone, where the table said 'chto trebuetsya ot cheloveka' and all 33 live
    bullets say 'chto ot cheloveka trebuetsya' (Russian, the same words in another order). Each one became a raw Cyrillic
    dict key that no consumer reads, and nothing reported it.
    """

    def test_no_unmapped_labels(self):
        bad = []
        for p in DOCS:
            txt = read(p)
            lang = v3.header(txt).get('lang', 'ru')
            tbl = v3.LABELS.get(lang) or v3.LABELS['en']
            for n, line in enumerate(txt.splitlines(), 1):
                m = v3.BULLET.match(line)
                if m and m.group(1).strip().lower() not in tbl:
                    bad.append('%s:%d %s' % (os.path.basename(p), n, m.group(1)))
        self.assertEqual(bad, [], '%d unmapped labels\n%s'
                         % (len(bad), '\n'.join(bad[:12])))


class CardinalityCensus(unittest.TestCase):
    """Pointer binding is not one relation, and this is the proof.

    identity  AUTOMATION, OVERVIEW, USER-CASES   heading id == pointer id
    container UX-UI                              37 headings -> 9 interfaces[]
    none      4 closed open items                struck through, no longer owed

    Schema rev 13 changed two of these on purpose. Before it there was no cases[] to
    point at, so a case pointed at the ROLE that owned it — membership in the glob
    'C-*' — and the 27 cross-cutting cases and prohibitions, which belong to no role,
    carried no pointer at all. Now every case names its own record, and the member
    binding has no user left in this corpus. It stays in the contract because the
    relation is real; a project whose documents predate rev 13 will still use it.

    The eight processes that OVERVIEW.md used to head are now a list: the heading and
    the id were duplicated verbatim in two documents, which is one rename away from a
    disagreement nobody would notice.
    """

    def test_census_unchanged(self):
        import re
        # The census describes its OWN corpus. When the tests are pointed at someone else's through
        # MACSTACK_FIXTURE, it must be skipped, not turned red: the other
        # fourteen check the reader and the writer and make sense on any
        # documents, while this one does not.
        if CLIENT != CORPUS:
            self.skipTest('перепись снята с corpus/; запущено на %s' % CLIENT)
        for p in DOCS:
            name = os.path.basename(p)
            if name not in CENSUS:
                continue
            items = v3.load(p)
            ids = [i.id for i in items if i.id]
            ptr = [(i.id, i.ref) for i in items if i.id and i.ref]
            last = []
            for _id, q in ptr:
                m = re.findall(r'\[id=([^\]]+)\]', q or '')
                last.append(m[-1] if m else None)
            got = dict(headings=len(ids), pointers=len(ptr),
                       targets=len(set(x for x in last if x)),
                       same=sum(1 for (i, _), l in zip(ptr, last) if i == l),
                       none=len(ids) - len(ptr))
            self.assertEqual(got, CENSUS[name], name)


def _bind(cls, name, fn):
    setattr(cls, name, fn)


for _p in DOCS:
    _n = os.path.basename(_p).replace('.', '_').replace('-', '_').lower()

    def _p1(self, p=_p):
        self.assertEqual(v3.load_doc(p).text(), read(p))
    _bind(P1Identity, 'test_identity_' + _n, _p1)

    def _p2(self, p=_p):
        doc = v3.load_doc(p)
        for it in doc.items:
            for k, v in list(it.fields.items()):
                self.assertIs(v3.set_field(doc, it, k, v), False,
                              '%s %s.%s rewrote an unchanged value' %
                              (os.path.basename(p), it.id, k))
        self.assertFalse(doc.dirty)
        self.assertEqual(doc.text(), read(p))
    _bind(P2IdempotentWrite, 'test_idempotent_' + _n, _p2)


class ValueSplitting(unittest.TestCase):
    """When a comma splits a value into a list, and when it stays a comma.

    The `_value` rule: a list results only if EVERY part looks like an
    identifier; naive splitting cut the cron `0 6 1,16 * *` in half. The field
    `docs` (3.1.0) carries PATHS, and `IDENT` does not know `/`, so two documents
    were glued into one string with backticks inside, while the neighbouring `screens`
    honestly became a list. Both halves are pinned here: that
    a path is now split, and that a cron still is not.
    """

    def _field(self, bullet, lang='ru'):
        doc = ('<!-- macstack:doc=tasks lang=%s version=1.5 -->\n# T\n\n'
               '### M1-T1 · X\n\n%s\n' % (lang, bullet))
        return dict([i for i in v3.read(doc, lang=lang) if i.id][0].fields)

    def test_several_paths_become_a_clean_list(self):
        self.assertEqual(
            self._field('- **Документы:** `a/b.md`, `c/d.pdf`'),
            {'docs': ['a/b.md', 'c/d.pdf']})

    def test_one_path_stays_scalar(self):
        # The convention of the whole document: one value is a scalar, several are a list;
        # consumers coerce to a list themselves (`ARRAY_FIELDS`, `_as_list`).
        self.assertEqual(
            self._field('- **Документы:** `docs/plans/m16.md`'),
            {'docs': 'docs/plans/m16.md'})

    def test_ids_still_split(self):
        self.assertEqual(
            self._field('- **Экраны:** `my-orders`, `customer-portal`'),
            {'screens': ['my-orders', 'customer-portal']})

    def test_cron_with_a_comma_is_not_a_list(self):
        # The regression the predicate exists for.
        self.assertEqual(
            self._field('- **Как часто:** 0 6 1,16 * *'),
            {'frequency': '0 6 1,16 * *'})

    def test_plan_label_is_read_as_docs(self):
        # The alias is read but not written: an already written "- **Plan:**" (in Russian)
        # must parse as a field, otherwise it silently becomes prose.
        self.assertEqual(
            self._field('- **План:** `docs/plans/m16.md`'),
            {'docs': 'docs/plans/m16.md'})

    def test_writer_emits_the_canonical_label(self):
        self.assertEqual(v3.emit_field('docs', ['a/b.md', 'c/d.pdf'], 'ru'),
                         '- **Документы:** `a/b.md`, `c/d.pdf`')


if __name__ == '__main__':
    unittest.main(verbosity=2)
