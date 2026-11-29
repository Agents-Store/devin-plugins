# -*- coding: utf-8 -*-
"""The `Q` and `C` prefixes in identifiers: the linter reads them the same way as the legacy form.

Run: python3 skills/lint/references/tests/test_id_prefixes.py

The contract (`doc-contracts.json` -> `id_spaces`) accepts two forms of the same
number: `A27` / `QA27` for a question and `CZ-14` / `Z-14` for a case. The migration
(`migrate_ids.py`) rewrites the first form into the second, the v3 parser and the schema accept both
forms, while rules 12.3, 12.4 and 12.6 read only the legacy one: they scanned headings by
`^[AB][0-9]+$` and looked for open items through `startswith('A')`.

The consequence is silent, and that is why the tests compare and do not just look for a finding. After
the migration:

  * `QA5` and another `QA5` (or `~~QA5~~` and a new `QA5`) were not counted as a repeat, while
    "numbers are never reused" rests on exactly this check;
  * a closed `~~QA9~~` in `needs_from_client` did not give 12.6 "the showcase is stale", and
    an open `QA1` that is not in the showcase did not give "the client will not be asked";
  * `blocked_by: QA5` on an existing item gave a FALSE 12.4, an invented error on a
    sound file, exactly the noisy finding that makes people stop reading the linter.

The reference is one and the same project in two spellings. It must give the same findings up to
the prefix, and non-empty ones: a project where nothing is found in either
form would pass the "identical" comparison too.
"""
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import lint_folder as lf                                       # noqa: E402


def write(path, text):
    d = os.path.dirname(path)
    if not os.path.isdir(d):
        os.makedirs(d)
    with io.open(path, 'w', encoding='utf-8') as fh:
        fh.write(text)


class Folder(unittest.TestCase):
    """A minimal `macstack/` folder: exactly what 12.3, 12.4 and 12.6 read."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='macstack-ids-')

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def spec(self, lifecycle):
        write(os.path.join(self.root, 'macstack.json'),
              json.dumps({'docs': {'language': 'en'}, 'lifecycle': lifecycle}))

    def questions(self, *headings):
        body = ['<!-- macstack:doc=open_questions lang=en version=1.0 -->',
                '# Open questions', '', '## Client inputs', '']
        for h in headings:
            body += ['### %s' % h, '']
        write(os.path.join(self.root, 'client', 'OPEN-QUESTIONS.md'),
              '\n'.join(body))

    def tasks_v2(self, blocked_by):
        """TASKS.md in the form the `blocked_by` branch of rule 12.4 reads.

        The v2 form is still read (`<!-- macstack:task= -->` and a yaml block);
        v3 headings are read by the same branch, see `test_blocked_by_v3.py`. The findings of this
        branch are WARNINGS until the owner decides otherwise (2026-10-04), so
        the checks below ask for them explicitly.
        """
        write(os.path.join(self.root, 'history', 'TASKS.md'),
              '\n'.join([
                  '<!-- macstack:doc=tasks lang=en version=1.0 -->',
                  '# Tasks', '', '## Tasks', '',
                  '<!-- macstack:task=M1-T1 -->',
                  '### M1-T1 · Do the thing', '',
                  '```yaml', 'status: todo', 'blocked_by: [%s]' % blocked_by,
                  '```', '']))

    def lint(self, *rules, **kw):
        found, _ = lf.run(self.root, only=list(rules), warnings=kw.get('warnings', False))
        self.assertIsNotNone(found, 'линтер не смог загрузить папку')
        return found

    def messages(self, *rules):
        return sorted((f.rule, f.message) for f in self.lint(*rules))


def unprefixed(text):
    """`QA5` -> `A5`: brings a finding of the new form to the legacy form."""
    return re.sub(r'\bQ([AB][0-9]+)', r'\1', text)


class SameProjectTwoSpellings(Folder):
    """One project written with a prefix and without: the same findings, non-empty."""

    def build(self, p):
        self.questions('%sA1 · An open question' % p,
                       '~~%sA9~~ · CLOSED D1, 2026-09-02' % p)
        self.spec({
            # a closed A9 in the showcase: "the showcase is stale"; an open A1 is not in it:
            # "the client will not be asked"; A7 does not exist at all: 12.4
            'needs_from_client': [{'id': '%sA9' % p}],
            'open_questions': [{'id': '%sA7' % p}],
        })

    def test_the_legacy_form_produces_the_expected_three(self):
        # The anchor case: without it "the same findings" could turn out to be "no findings".
        self.build('')
        got = self.messages('12.4', '12.6')
        self.assertEqual([r for r, _ in got], ['12.4', '12.6', '12.6'], got)

    def test_the_q_form_produces_the_same_findings(self):
        self.build('')
        legacy = [(r, m) for r, m in self.messages('12.4', '12.6')]
        shutil.rmtree(self.root)
        self.root = tempfile.mkdtemp(prefix='macstack-ids-')
        self.build('Q')
        got = [(r, unprefixed(m)) for r, m in self.messages('12.4', '12.6')]
        self.assertEqual(got, legacy,
                         'после миграции A->QA проект перестал давать находки 12.4/12.6')


class NeverReuseANumber(Folder):
    """12.3: a question number is not reused, whatever form it is written in."""

    def reused(self):
        return [f for f in self.lint('12.3') if 'reused' in f.message]

    def test_two_headings_with_the_same_q_id(self):
        self.questions('QA5 · First', '~~QA5~~ · CLOSED D1, 2026-09-02')
        self.spec({})
        self.assertEqual(len(self.reused()), 1, self.lint('12.3'))

    def test_a_number_reused_across_forms(self):
        # `A5` and `QA5` are one item before and after the migration; both in one file are
        # two definitions of one number.
        self.questions('A5 · Legacy spelling', 'QA5 · Migrated spelling')
        self.spec({})
        self.assertEqual(len(self.reused()), 1, self.lint('12.3'))

    def test_a_struck_q_id_reused_says_why(self):
        self.questions('~~QB3~~ · CLOSED D2, 2026-09-02', 'QB3 · A fresh one')
        self.spec({})
        got = self.reused()
        self.assertEqual(len(got), 1, self.lint('12.3'))
        self.assertIn('never reused after a strike', got[0].message)

    def test_the_legacy_duplicate_is_still_caught(self):
        self.questions('A5 · First', 'A5 · Second')
        self.spec({})
        self.assertEqual(len(self.reused()), 1, self.lint('12.3'))

    def test_different_letters_are_different_numbers(self):
        # The other side: normalisation must not merge QA5 with QB5 or A5 with B5.
        self.questions('QA5 · Owed by the client', 'QB5 · Deferred by the team',
                       'A6 · Legacy client', 'B6 · Legacy team')
        self.spec({})
        self.assertEqual(self.reused(), [], self.lint('12.3'))


class BlockedByAnOpenItem(Folder):
    """12.4: `blocked_by` on a question in the prefixed form is resolved the same way as in legacy."""

    def setUp(self):
        super(BlockedByAnOpenItem, self).setUp()
        self.questions('QA1 · Still open', '~~QA5~~ · CLOSED D1, 2026-09-02')
        self.spec({'needs_from_client': [{'id': 'QA1'}]})

    def test_an_existing_closed_q_item_is_not_a_finding(self):
        self.tasks_v2('QA5')
        self.assertEqual(self.lint('12.4', warnings=True), [])

    def test_an_existing_open_q_item_is_not_a_finding(self):
        self.tasks_v2('QA1')
        self.assertEqual(self.lint('12.4', warnings=True), [])

    def test_a_missing_q_item_is_still_reported(self):
        # The fix must not turn into "accept any QA…". Since 2026-10-04 this is a
        # warning, not an error: the `blocked_by` branch follows "warnings first".
        self.tasks_v2('QA7')
        got = self.lint('12.4', warnings=True)
        self.assertEqual(len(got), 1, got)
        self.assertIn('QA7', got[0].message)
        self.assertEqual(got[0].severity, lf.WARNING)
        self.assertEqual(self.lint('12.4'), [], 'ошибок эта ветка больше не даёт')

    def test_the_legacy_form_is_unchanged(self):
        self.questions('A1 · Still open', '~~A5~~ · CLOSED D1, 2026-09-02')
        self.spec({'needs_from_client': [{'id': 'A1'}]})
        self.tasks_v2('A5')
        self.assertEqual(self.lint('12.4', warnings=True), [])
        self.tasks_v2('A7')
        self.assertEqual(len(self.lint('12.4', warnings=True)), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
